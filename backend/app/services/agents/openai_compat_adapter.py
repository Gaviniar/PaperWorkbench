"""OpenAI-compatible API revision provider with live /v1/models discovery, multimodal vision support,
privacy path stripping, and session token accounting."""
from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

import httpx

from app.models.schemas import (
    ProviderInfo,
    ProviderModelOption,
    ProviderQuota,
    ReasoningEffortOption,
)
from app.services.agents.base import EventCallback, ProviderAdapter, ProviderTurnResult
from app.services.attachments import MAX_ATTACHMENT_BYTES, MAX_ATTACHMENTS_PER_TURN, detect_image_magic
from app.services.project import atomic_write_text
from app.services.settings_store import SettingsStore

_SYSTEM_PROMPT = """You are a precise scientific LaTeX paper editor operating on an isolated staging copy.
You MUST respond with a single valid JSON object matching this schema:
{
  "summary": "Concise explanation of your answer or changes",
  "edits": [
    {
      "file": "relative/path/to/file.tex",
      "search": "exact unique snippet from the target file to replace (must match verbatim)",
      "replace": "replacement LaTeX snippet"
    }
  ]
}
Rules:
- If MODE = ASK, set "edits": [] and put the answer in "summary".
- For MODE = EDIT, produce minimal, verbatim search/replace edits preserving \\label, \\cite, and custom macros.
- Output JSON ONLY without extra prose outside the JSON block."""

_TEXT_ONLY_MODEL_RE = re.compile(
    r"(?:^|[/:-])(?:deepseek-(?:chat|reasoner|coder|v\d|r\d)|qwen[\d.]*-coder|o1-mini|o3-mini|codestral|starcoder|text-embedding)(?:$|[/:-])",
    re.IGNORECASE,
)
_VISION_MODEL_RE = re.compile(
    r"(?:^|[/:-])(?:gpt-4o|gpt-4\.1|gpt-4\.5|gpt-5|gpt-4-turbo|gpt-4-vision|o1|o3|o4-mini|"
    r"claude-3|claude-4|claude-(?:sonnet|opus|haiku)|gemini-|qwen[\d.]*-?vl|qvq|glm-4v|"
    r"pixtral|llava|internvl|minicpm-v|step-1v|kimi-vl|vision|vl)(?:$|[/._:-]|\d)",
    re.IGNORECASE,
)
_MAX_TOTAL_REMOTE_IMAGES = MAX_ATTACHMENTS_PER_TURN + 4


def model_supports_vision(model_id: str, model_meta: Optional[Dict[str, Any]] = None) -> bool:
    """Conservatively classify whether an OpenAI-compatible model supports image_url multimodal blocks."""
    if isinstance(model_meta, dict):
        caps = model_meta.get("capabilities")
        if isinstance(caps, dict) and isinstance(caps.get("vision"), bool):
            return bool(caps["vision"])
        arch = model_meta.get("architecture")
        if isinstance(arch, dict):
            modalities = arch.get("input_modalities") or arch.get("modality") or ""
            if isinstance(modalities, list) and any(str(m).lower() == "image" for m in modalities):
                return True
            if isinstance(modalities, str) and "image" in modalities.lower():
                return True
        if isinstance(model_meta.get("vision"), bool):
            return bool(model_meta["vision"])

    mid = (model_id or "").strip().lower()
    if not mid:
        return False
    if _TEXT_ONLY_MODEL_RE.search(mid):
        return False
    if _VISION_MODEL_RE.search(mid):
        return True
    return False


def _sanitize_remote_text(
    text: str,
    *,
    cwd: Path,
    orig_root_dir: Optional[Path] = None,
) -> str:
    """Strip local absolute paths, usernames, and staging directories before sending text to remote HTTP APIs."""
    if not text:
        return ""
    cleaned = text
    roots: List[Tuple[Path, str]] = []
    if cwd is not None:
        roots.append((cwd.resolve(), ""))
    if orig_root_dir is not None:
        orig_res = orig_root_dir.resolve()
        roots.append((orig_res / ".paper-workbench" / "attachments", "attachments"))
        roots.append((orig_res / ".paper-workbench" / "mark_thumbs", "mark_thumbs"))
        roots.append((orig_res / ".paper-workbench", ".paper-workbench"))
        roots.append((orig_res, ""))
    # Longest prefixes first so staging/subpaths strip before orig_root_dir
    roots.sort(key=lambda pair: len(str(pair[0])), reverse=True)
    for root_path, replacement in roots:
        for variant in (str(root_path), root_path.as_posix()):
            if not variant:
                continue
            for sep in ("\\", "/"):
                pref = variant.rstrip("\\/") + sep
                cleaned = re.sub(
                    re.escape(pref),
                    f"{replacement}/" if replacement else "",
                    cleaned,
                    flags=re.IGNORECASE,
                )
            cleaned = re.sub(
                re.escape(variant),
                replacement or "<workspace>",
                cleaned,
                flags=re.IGNORECASE,
            )

    home = Path.home().resolve()
    for variant in (str(home), home.as_posix()):
        if variant and len(variant) > 3:
            cleaned = re.sub(re.escape(variant), "~", cleaned, flags=re.IGNORECASE)
    return cleaned


def _encode_validated_remote_images(
    image_paths: Sequence[Path],
    *,
    cwd: Path,
    orig_root_dir: Optional[Path] = None,
    max_images: int = _MAX_TOTAL_REMOTE_IMAGES,
) -> List[Dict[str, Any]]:
    """Validate path boundaries, magic bytes, and size limits, then build OpenAI image_url blocks."""
    allowed_dirs: List[Path] = []
    for base in (orig_root_dir, cwd):
        if base is None:
            continue
        wb = (base.resolve() / ".paper-workbench").resolve()
        allowed_dirs.append((wb / "attachments").resolve())
        allowed_dirs.append((wb / "mark_thumbs").resolve())

    blocks: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for raw_p in image_paths:
        if len(blocks) >= max_images:
            break
        try:
            p = Path(raw_p).resolve()
        except OSError:
            continue
        key = str(p).lower()
        if key in seen or not p.exists() or not p.is_file():
            continue
        if allowed_dirs and not any(ad in p.parents for ad in allowed_dirs):
            continue
        try:
            if p.stat().st_size > MAX_ATTACHMENT_BYTES:
                continue
            raw_bytes = p.read_bytes()
        except OSError:
            continue
        if not raw_bytes or len(raw_bytes) > MAX_ATTACHMENT_BYTES:
            continue
        try:
            mime, _ext = detect_image_magic(raw_bytes)
        except ValueError:
            continue
        seen.add(key)
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        blocks.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:{mime};base64,{b64}"},
            }
        )
    return blocks


def _encode_request_images(explicit: Sequence[Path], thumbs: Sequence[Path], *,
                           cwd: Path, orig_root_dir: Optional[Path]) -> List[Dict[str, Any]]:
    # An optional thumbnail must never mask a missing or invalid user attachment.
    required = list(dict.fromkeys(explicit))
    if len(required) > MAX_ATTACHMENTS_PER_TURN:
        raise ValueError(f"单次最多附带 {MAX_ATTACHMENTS_PER_TURN} 张图片。")
    blocks = _encode_validated_remote_images(required, cwd=cwd, orig_root_dir=orig_root_dir)
    if len(blocks) != len(required):
        raise ValueError("图片附件校验失败，请检查图片是否存在、格式是否正确且未超过 8 MiB。")
    blocks.extend(_encode_validated_remote_images(
        [p for p in thumbs if p not in required], cwd=cwd, orig_root_dir=orig_root_dir,
        max_images=_MAX_TOTAL_REMOTE_IMAGES - len(blocks),
    ))
    return blocks


def _extract_json_object(text: str) -> Dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{[\s\S]*\}", cleaned)
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    return {"summary": cleaned, "edits": []}


class OpenAICompatibleAdapter(ProviderAdapter):
    """Fallback / custom API editing provider using DeepSeek or any OpenAI-compatible endpoint."""

    provider_id = "openai-compat"
    display_name = "自定义 API (DeepSeek / OpenAI-Compat)"
    protocol = "openai-compatible-http"

    def __init__(self, settings_store: SettingsStore) -> None:
        self._store = settings_store
        self._cancelled: set[str] = set()
        self._active_steers: Dict[str, Callable[..., Awaitable[bool]]] = {}
        self._cached_models: List[ProviderModelOption] = []
        self._cached_model_meta: Dict[str, Dict[str, Any]] = {}
        self._cached_models_ts: float = 0.0
        self.session_input_tokens: int = 0
        self.session_output_tokens: int = 0

    def _endpoint(self) -> tuple[str, Optional[str], str]:
        p = self._store.settings.providers
        t = self._store.settings.translation
        base_url = (p.custom_api_base_url or t.base_url or "https://api.deepseek.com").rstrip("/")
        api_key = self._store.resolve_custom_provider_api_key()
        default_model = p.custom_api_model or t.model or "deepseek-chat"
        return base_url, api_key, default_model

    async def _fetch_remote_models(self, base_url: str, api_key: str) -> List[ProviderModelOption]:
        url = f"{base_url}/models" if base_url.endswith("/v1") else f"{base_url}/v1/models"
        is_local = base_url.startswith(("http://127.0.0.1", "http://localhost"))
        async with httpx.AsyncClient(timeout=8.0, trust_env=not is_local) as client:
            resp = await client.get(url, headers={"Authorization": f"Bearer {api_key}"})
            resp.raise_for_status()
            data = resp.json().get("data") or []
        efforts = [
            ReasoningEffortOption(effort="low", label="轻量 (Low)"),
            ReasoningEffortOption(effort="medium", label="均衡 (Medium)"),
            ReasoningEffortOption(effort="high", label="深度 (High)"),
        ]
        out: List[ProviderModelOption] = []
        meta_map: Dict[str, Dict[str, Any]] = {}
        for item in data[:40]:
            if isinstance(item, dict) and item.get("id"):
                mid = str(item["id"])
                meta_map[mid] = item
                out.append(
                    ProviderModelOption(
                        id=mid,
                        label=mid,
                        description=str(item.get("owned_by") or "OpenAI-Compatible"),
                        default_effort="medium",
                        supported_efforts=efforts,
                        context_window=128000,
                    )
                )
        self._cached_model_meta = meta_map
        return out

    async def probe(self, force_refresh: bool = False) -> ProviderInfo:
        base_url, api_key, default_model = self._endpoint()
        now = time.monotonic()

        models: List[ProviderModelOption] = []
        if api_key:
            if not force_refresh and self._cached_models and (now - self._cached_models_ts) < 60.0:
                models = list(self._cached_models)
            else:
                try:
                    models = await self._fetch_remote_models(base_url, api_key)
                    self._cached_models = list(models)
                    self._cached_models_ts = now
                except Exception:
                    models = list(self._cached_models)

        if not any(m.id == default_model for m in models):
            efforts = [
                ReasoningEffortOption(effort="low", label="轻量 (Low)"),
                ReasoningEffortOption(effort="medium", label="均衡 (Medium)"),
                ReasoningEffortOption(effort="high", label="深度 (High)"),
            ]
            models.insert(
                0,
                ProviderModelOption(
                    id=default_model,
                    label=default_model,
                    description="当前配置的自定义模型",
                    is_default=True,
                    default_effort="medium",
                    supported_efforts=efforts,
                    context_window=128000,
                ),
            )
        else:
            for m in models:
                m.is_default = m.id == default_model

        return ProviderInfo(
            id=self.provider_id,
            name=self.display_name,
            protocol=self.protocol,
            available=True,
            authenticated=bool(api_key),
            status_message=(
                f"已就绪（{base_url}）"
                if api_key
                else f"未配置专属 API Key（{base_url} 与翻译服务不同域名时不自动复用翻译密钥）"
            ),
            models=models,
            default_model=default_model,
            supports_login=False,
            supports_quota=True,
        )

    async def get_quota(self, force_refresh: bool = False) -> ProviderQuota:
        total = self.session_input_tokens + self.session_output_tokens
        return ProviderQuota(
            provider_id=self.provider_id,
            supported=True,
            plan_type="api",
            session_input_tokens=self.session_input_tokens,
            session_output_tokens=self.session_output_tokens,
            summary=f"本会话 {self.session_input_tokens:,} in / {self.session_output_tokens:,} out ({total:,} tok)",
            fetched_at=datetime.now(timezone.utc).isoformat(),
        )

    async def interrupt(self, turn_id: str) -> None:
        self._cancelled.add(turn_id)

    async def steer(
        self,
        turn_id: str,
        prompt: str,
        image_paths: Sequence[Path] = (),
        *,
        explicit_image_paths: Optional[Sequence[Path]] = None,
        mark_thumb_paths: Optional[Sequence[Path]] = None,
    ) -> bool:
        fn = self._active_steers.get(turn_id)
        if fn is None:
            return False
        return await fn(
            prompt,
            image_paths,
            explicit_image_paths=explicit_image_paths,
            mark_thumb_paths=mark_thumb_paths,
        )

    @staticmethod
    def _split_legacy_images(
        image_paths: Optional[Sequence[Path]],
        explicit_image_paths: Optional[Sequence[Path]],
        mark_thumb_paths: Optional[Sequence[Path]],
    ) -> Tuple[List[Path], List[Path]]:
        if explicit_image_paths is not None or mark_thumb_paths is not None:
            return list(explicit_image_paths or ()), list(mark_thumb_paths or ())
        explicit: List[Path] = []
        thumbs: List[Path] = []
        for raw_p in image_paths or ():
            p = Path(raw_p)
            parts_low = [part.lower() for part in p.parts]
            if "mark_thumbs" in parts_low:
                thumbs.append(p)
            else:
                explicit.append(p)
        return explicit, thumbs

    async def run_turn(
        self,
        *,
        turn_id: str,
        cwd: Path,
        prompt: str,
        model: str = "",
        effort: str = "medium",
        session_id: Optional[str] = None,
        read_only: bool = False,
        image_paths: Optional[Sequence[Path]] = None,
        explicit_image_paths: Optional[Sequence[Path]] = None,
        mark_thumb_paths: Optional[Sequence[Path]] = None,
        orig_root_dir: Optional[Path] = None,
        emit: EventCallback,
    ) -> ProviderTurnResult:
        self._cancelled.discard(turn_id)
        base_url, api_key, default_model = self._endpoint()
        if not api_key:
            return ProviderTurnResult(
                ok=False,
                error="未配置自定义 API Key（请在设置 → Providers 与认证 中填写，或配置 DEEPSEEK_API_KEY）。",
                stop_reason="error",
            )

        chosen_model = model or default_model
        supports_vision = model_supports_vision(chosen_model, self._cached_model_meta.get(chosen_model))
        explicit_imgs, thumb_imgs = self._split_legacy_images(
            image_paths, explicit_image_paths, mark_thumb_paths
        )

        if explicit_imgs and not supports_vision:
            return ProviderTurnResult(
                ok=False,
                error=(
                    f"当前自定义模型 `{chosen_model}` 不支持视觉输入，无法处理附带的图片附件；"
                    "请切换支持视觉的多模态模型（如 gpt-4o / claude-sonnet / gemini）或移除图片附件后重试。"
                ),
                stop_reason="error",
            )

        encoded_image_blocks: List[Dict[str, Any]] = []
        if explicit_imgs or thumb_imgs:
            if supports_vision:
                try:
                    encoded_image_blocks = _encode_request_images(
                        explicit_imgs, thumb_imgs, cwd=cwd, orig_root_dir=orig_root_dir,
                    )
                except ValueError as exc:
                    return ProviderTurnResult(ok=False, error=str(exc), stop_reason="error")
            elif thumb_imgs:
                await emit(
                    "tool_result",
                    {
                        "name": "multimodal_notice",
                        "kind": "other",
                        "status": "done",
                        "detail": f"当前纯文本模型 {chosen_model} 已自动省略 PDF 批注缩略图，将仅基于 LaTeX 源码上下文处理批注。",
                    },
                )

        url = f"{base_url}/chat/completions" if base_url.endswith("/v1") else f"{base_url}/v1/chat/completions"

        file_refs = sorted(set(re.findall(r"File:\s*`?([^\s`\n]+\.(?:tex|bib))`?", prompt)))
        attached_files: List[str] = []
        for rel in file_refs[:3]:
            p = (cwd / rel).resolve()
            if p.exists() and p.is_file() and cwd.resolve() in p.parents:
                content = p.read_text(encoding="utf-8")
                if len(content) <= 24000:
                    attached_files.append(f"=== FULL FILE {rel} ===\n{content}")

        full_user_prompt = prompt
        if attached_files:
            full_user_prompt += "\n\n[Staging File Snapshots]\n" + "\n\n".join(attached_files)

        full_user_prompt = _sanitize_remote_text(full_user_prompt, cwd=cwd, orig_root_dir=orig_root_dir)
        await emit("tool_call", {"name": "openai_compat_call", "detail": f"请求 {chosen_model} 生成精准改稿补丁..."})

        user_content: Any = (
            [{"type": "text", "text": full_user_prompt}, *encoded_image_blocks]
            if encoded_image_blocks
            else full_user_prompt
        )
        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ]
        steer_queue: asyncio.Queue[Tuple[str, List[Dict[str, Any]]]] = asyncio.Queue()
        active_req_task: List[Optional[asyncio.Task[Any]]] = [None]

        # Each continuation re-sends earlier messages, including their images.
        image_count = len(encoded_image_blocks)

        async def _do_steer(
            steer_prompt: str,
            steer_imgs: Sequence[Path] = (),
            *,
            explicit_image_paths: Optional[Sequence[Path]] = None,
            mark_thumb_paths: Optional[Sequence[Path]] = None,
        ) -> bool:
            nonlocal image_count
            if turn_id in self._cancelled:
                return False
            s_explicit, s_thumbs = self._split_legacy_images(
                steer_imgs, explicit_image_paths, mark_thumb_paths
            )
            if s_explicit and not supports_vision:
                raise ValueError(
                    f"当前自定义模型 `{chosen_model}` 不支持视觉输入，无法在实时引导中附带图片附件。"
                )
            s_blocks: List[Dict[str, Any]] = []
            if supports_vision and (s_explicit or s_thumbs):
                s_blocks = _encode_request_images(s_explicit, s_thumbs, cwd=cwd, orig_root_dir=orig_root_dir)
                if image_count + len(s_blocks) > _MAX_TOTAL_REMOTE_IMAGES:
                    raise ValueError(f"本轮累计最多 {_MAX_TOTAL_REMOTE_IMAGES} 张图片，本次引导未发送，请另起一轮。")
                image_count += len(s_blocks)
            sanitized_steer = _sanitize_remote_text(steer_prompt, cwd=cwd, orig_root_dir=orig_root_dir)
            await steer_queue.put((sanitized_steer, s_blocks))
            cur = active_req_task[0]
            if cur is not None and not cur.done():
                cur.cancel()
            return True

        self._active_steers[turn_id] = _do_steer

        def _drain_steer_message() -> Optional[Dict[str, Any]]:
            steered_parts: List[str] = []
            steered_img_blocks: List[Dict[str, Any]] = []
            while not steer_queue.empty():
                s_txt, s_imgs = steer_queue.get_nowait()
                if s_txt.strip():
                    steered_parts.append(s_txt.strip())
                steered_img_blocks.extend(s_imgs)
            if not steered_parts and not steered_img_blocks:
                return None
            text_body = "[Mid-turn Steer Guidance]\n" + ("\n\n".join(steered_parts) or "请结合附带截图调整修改。")
            if steered_img_blocks:
                return {
                    "role": "user",
                    "content": [{"type": "text", "text": text_body}, *steered_img_blocks],
                }
            return {"role": "user", "content": text_body}

        in_tok = 0
        out_tok = 0
        summaries: List[str] = []
        applied_count = 0
        failed_notes: List[str] = []
        try:
            is_local = base_url.startswith(("http://127.0.0.1", "http://localhost"))
            async with httpx.AsyncClient(timeout=120.0, trust_env=not is_local) as client:
                while True:
                    if turn_id in self._cancelled:
                        return ProviderTurnResult(ok=False, error="用户已取消", stop_reason="cancelled")

                    async def _do_post() -> Dict[str, Any]:
                        resp = await client.post(
                            url,
                            headers={
                                "Authorization": f"Bearer {api_key}",
                                "Content-Type": "application/json",
                            },
                            json={
                                "model": chosen_model,
                                "temperature": 0.15,
                                "messages": messages,
                            },
                        )
                        resp.raise_for_status()
                        return resp.json()

                    req_task = asyncio.create_task(_do_post())
                    active_req_task[0] = req_task
                    raw_reply = ""
                    try:
                        data = await req_task
                        raw_reply = str(data["choices"][0]["message"]["content"] or "")
                        usage = data.get("usage") or {}
                        step_in = int(usage.get("prompt_tokens") or 0)
                        step_out = int(usage.get("completion_tokens") or 0)
                        in_tok += step_in
                        out_tok += step_out
                        self.session_input_tokens += step_in
                        self.session_output_tokens += step_out
                        await emit(
                            "usage_updated",
                            {
                                "provider_id": self.provider_id,
                                "input_tokens": in_tok,
                                "output_tokens": out_tok,
                                "context_used_tokens": step_in,
                                "session_input_tokens": self.session_input_tokens,
                                "session_output_tokens": self.session_output_tokens,
                            },
                        )
                    except asyncio.CancelledError:
                        if turn_id in self._cancelled or steer_queue.empty():
                            raise
                        steer_msg = _drain_steer_message()
                        if steer_msg is not None:
                            messages.append(steer_msg)
                            await emit("tool_call", {"name": "steer", "detail": "已注入实时引导，重新生成改稿补丁..."})
                        continue
                    finally:
                        active_req_task[0] = None

                    if turn_id in self._cancelled:
                        return ProviderTurnResult(ok=False, error="用户已取消", stop_reason="cancelled")

                    parsed = _extract_json_object(raw_reply)
                    step_summary = str(parsed.get("summary") or "").strip()
                    edits = parsed.get("edits") or []

                    if not read_only and isinstance(edits, list):
                        for edit in edits:
                            if not isinstance(edit, dict):
                                continue
                            rel_file = str(edit.get("file") or "").strip()
                            search = str(edit.get("search") or "")
                            replace = str(edit.get("replace") or "")
                            if not rel_file:
                                continue
                            target = (cwd / rel_file).resolve()
                            if cwd.resolve() not in target.parents:
                                failed_notes.append(f"跳过越界路径 {rel_file}")
                                continue
                            if not target.exists():
                                atomic_write_text(target, replace)
                                applied_count += 1
                                continue
                            old_text = target.read_text(encoding="utf-8")
                            if search and search in old_text:
                                new_text = old_text.replace(search, replace, 1)
                                atomic_write_text(target, new_text)
                                applied_count += 1
                                await emit("tool_result", {"name": "patch_staging", "status": f"已修改 {rel_file}"})
                            else:
                                failed_notes.append(f"{rel_file} 未匹配到精确片段")

                    if step_summary:
                        summaries.append(step_summary)
                        await emit("message_delta", {"delta": step_summary + ("\n\n" if not steer_queue.empty() else "")})

                    if steer_queue.empty():
                        break

                    # Preserve completed step in conversation and continue with steered guidance
                    messages.append({"role": "assistant", "content": raw_reply})
                    steer_msg = _drain_steer_message()
                    if steer_msg is None:
                        break
                    messages.append(steer_msg)
                    await emit("tool_call", {"name": "steer", "detail": "已注入实时引导，继续在当前轮次补充修改..."})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            err_msg = str(exc).strip() or f"自定义 API 调用异常（{type(exc).__name__}）"
            return ProviderTurnResult(ok=False, error=err_msg, stop_reason="error")
        finally:
            self._active_steers.pop(turn_id, None)

        summary = "\n\n".join(summaries).strip()
        if failed_notes:
            summary = (summary + "\n" if summary else "") + "提示：" + "；".join(failed_notes)
        if not summary:
            summary = f"已完成分析（应用 {applied_count} 处修改）。"
            await emit("message_delta", {"delta": summary})
        return ProviderTurnResult(
            ok=True,
            final_message=summary,
            session_id=session_id or f"api_{turn_id}",
            stop_reason="completed",
            input_tokens=in_tok,
            output_tokens=out_tok,
        )

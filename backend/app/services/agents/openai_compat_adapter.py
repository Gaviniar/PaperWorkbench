"""OpenAI-compatible API revision provider with live /v1/models discovery and session token accounting."""
from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence

import httpx

from app.models.schemas import (
    ProviderInfo,
    ProviderModelOption,
    ProviderQuota,
    ReasoningEffortOption,
)
from app.services.agents.base import EventCallback, ProviderAdapter, ProviderTurnResult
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
        self._active_steers: Dict[str, Callable[[str, Sequence[Path]], Awaitable[bool]]] = {}
        self._cached_models: List[ProviderModelOption] = []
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
        for item in data[:40]:
            if isinstance(item, dict) and item.get("id"):
                mid = str(item["id"])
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
    ) -> bool:
        fn = self._active_steers.get(turn_id)
        if fn is None:
            return False
        return await fn(prompt, image_paths)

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

        await emit("tool_call", {"name": "openai_compat_call", "detail": f"请求 {chosen_model} 生成精准改稿补丁..."})

        messages: List[Dict[str, str]] = [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": full_user_prompt},
        ]
        steer_queue: asyncio.Queue[str] = asyncio.Queue()
        active_req_task: List[Optional[asyncio.Task[Any]]] = [None]

        async def _do_steer(steer_prompt: str, _imgs: Sequence[Path]) -> bool:
            if turn_id in self._cancelled:
                return False
            await steer_queue.put(steer_prompt)
            cur = active_req_task[0]
            if cur is not None and not cur.done():
                cur.cancel()
            return True

        self._active_steers[turn_id] = _do_steer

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
                                "session_input_tokens": self.session_input_tokens,
                                "session_output_tokens": self.session_output_tokens,
                            },
                        )
                    except asyncio.CancelledError:
                        if turn_id in self._cancelled or steer_queue.empty():
                            raise
                        # Interrupted cleanly by steer(): drain guidance and re-request seamlessly
                        steered_parts: List[str] = []
                        while not steer_queue.empty():
                            s_txt = steer_queue.get_nowait().strip()
                            if s_txt:
                                steered_parts.append(s_txt)
                        if steered_parts:
                            messages.append(
                                {
                                    "role": "user",
                                    "content": "[Mid-turn Steer Guidance]\n" + "\n\n".join(steered_parts),
                                }
                            )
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
                    steered_parts = []
                    while not steer_queue.empty():
                        s_txt = steer_queue.get_nowait().strip()
                        if s_txt:
                            steered_parts.append(s_txt)
                    if not steered_parts:
                        break
                    messages.append(
                        {
                            "role": "user",
                            "content": "[Mid-turn Steer Guidance]\n" + "\n\n".join(steered_parts),
                        }
                    )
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

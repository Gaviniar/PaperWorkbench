"""T3 Code-style native Codex adapter with live `model/list`, `account/rateLimits/read`, and arbitrary reasoning effort."""
from __future__ import annotations

import asyncio
import json
import re
import shlex
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from app.models.schemas import (
    ProviderInfo,
    ProviderModelOption,
    ProviderQuota,
    QuotaWindow,
    ReasoningEffortOption,
)
from app.services.agents.base import EventCallback, ProviderAdapter, ProviderTurnResult
from app.services.process_utils import build_clean_env, decode_process_output, resolve_command

_EFFORT_LABELS = {
    "none": "关闭",
    "minimal": "极速",
    "low": "轻量 (Low)",
    "medium": "均衡 (Medium)",
    "high": "深度 (High)",
    "xhigh": "超深 (XHigh)",
    "max": "极限 (Max)",
    "ultra": "Ultra",
    "persistent": "持久 (Persistent)",
}


def _format_window_label(mins: int) -> str:
    if mins <= 0:
        return "窗口"
    if mins % (24 * 60) == 0:
        days = mins // (24 * 60)
        return "周" if days == 7 else f"{days}d"
    if mins % 60 == 0:
        return f"{mins // 60}h"
    return f"{mins}m"


def _parse_rate_limits_payload(provider_id: str, result: Dict[str, Any]) -> ProviderQuota:
    rl = result.get("rateLimits") or {}
    if not rl and isinstance(result.get("rateLimitsByLimitId"), dict):
        rl = result["rateLimitsByLimitId"].get("codex") or next(
            iter(result["rateLimitsByLimitId"].values()), {}
        )

    plan_type = str(rl.get("planType") or "")
    primary_obj = rl.get("primary")
    secondary_obj = rl.get("secondary")
    credits_obj = rl.get("credits") or {}

    primary = None
    if isinstance(primary_obj, dict):
        w_mins = int(primary_obj.get("windowDurationMins") or 300)
        primary = QuotaWindow(
            label=_format_window_label(w_mins),
            used_percent=float(primary_obj.get("usedPercent") or 0),
            window_mins=w_mins,
            resets_at=int(primary_obj["resetsAt"]) if primary_obj.get("resetsAt") is not None else None,
        )

    secondary = None
    if isinstance(secondary_obj, dict):
        w_mins = int(secondary_obj.get("windowDurationMins") or 10080)
        secondary = QuotaWindow(
            label=_format_window_label(w_mins),
            used_percent=float(secondary_obj.get("usedPercent") or 0),
            window_mins=w_mins,
            resets_at=int(secondary_obj["resetsAt"]) if secondary_obj.get("resetsAt") is not None else None,
        )

    credits_balance: Optional[str] = None
    unlimited = bool(credits_obj.get("unlimited", False))
    if credits_obj.get("hasCredits") and credits_obj.get("balance") is not None:
        credits_balance = str(credits_obj.get("balance"))

    parts: List[str] = []
    if primary:
        parts.append(f"{primary.label}: {primary.used_percent:.0f}%")
    if secondary:
        parts.append(f"{secondary.label}: {secondary.used_percent:.0f}%")

    return ProviderQuota(
        provider_id=provider_id,
        supported=bool(primary or secondary),
        plan_type=plan_type,
        primary=primary,
        secondary=secondary,
        credits_balance=credits_balance,
        unlimited=unlimited,
        summary=" · ".join(parts),
        fetched_at=datetime.now(timezone.utc).isoformat(),
    )


def _parse_models_payload(result: Dict[str, Any]) -> Tuple[List[ProviderModelOption], str]:
    data = result.get("data") or []
    models: List[ProviderModelOption] = []
    default_id = ""
    for item in data:
        if not isinstance(item, dict):
            continue
        if item.get("hidden") is True:
            continue
        mid = str(item.get("id") or item.get("model") or "").strip()
        if not mid:
            continue
        display = str(item.get("displayName") or mid)
        desc = str(item.get("description") or "")
        is_default = bool(item.get("isDefault", False))
        default_effort = str(item.get("defaultReasoningEffort") or "medium")
        efforts_raw = item.get("supportedReasoningEfforts") or []
        efforts: List[ReasoningEffortOption] = []
        for ef in efforts_raw:
            if isinstance(ef, dict) and ef.get("reasoningEffort"):
                ev = str(ef["reasoningEffort"])
                efforts.append(
                    ReasoningEffortOption(
                        effort=ev,
                        label=_EFFORT_LABELS.get(ev, ev),
                        description=str(ef.get("description") or ""),
                    )
                )
        if not efforts:
            for ev in ("low", "medium", "high"):
                efforts.append(ReasoningEffortOption(effort=ev, label=_EFFORT_LABELS[ev]))
        if is_default and not default_id:
            default_id = mid
        models.append(
            ProviderModelOption(
                id=mid,
                label=display,
                description=desc,
                is_default=is_default,
                default_effort=default_effort,
                supported_efforts=efforts,
                context_window=int(item.get("contextWindow") or 200000),
            )
        )
    if not default_id and models:
        default_id = models[0].id
    return models, default_id


_CODEX_WIN_ABS_RE = re.compile(r"[A-Za-z]:[\\/][^\s\"'`]+")
_CODEX_POSIX_ABS_RE = re.compile(r"(?:^|[\s\"'=])(/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]*)")
_CODEX_PARENT_ESC_RE = re.compile(r"(?:^|[\\/])\.\.(?:[\\/]|$)")
_CODEX_SAFE_READONLY_CMDS = {"ls", "dir", "cat", "type", "head", "tail", "wc", "rg", "grep", "find", "pwd"}
_CODEX_DANGEROUS_CMD_TOKENS = (
    "curl",
    "wget",
    "invoke-webrequest",
    "irm ",
    "iwr ",
    "ssh",
    "scp",
    "git ",
    "rm ",
    "del ",
    "rmdir",
    "sudo",
    "chmod",
    "chown",
    "powershell",
    "pwsh",
    "cmd.exe",
    "bash",
    "sh ",
    "python",
    "node",
    "perl",
    "latexmk",
    "pdflatex",
    "xelatex",
    "lualatex",
)


def _codex_path_inside_cwd(raw_path: str, cwd: Path) -> bool:
    cleaned = (raw_path or "").strip()
    if cleaned.startswith("file://"):
        cleaned = cleaned[7:]
        if re.match(r"^/[A-Za-z]:", cleaned):
            cleaned = cleaned[1:]
    if not cleaned:
        return True
    cwd_res = cwd.resolve()
    try:
        p = Path(cleaned)
        resolved = p.resolve() if p.is_absolute() else (cwd_res / p).resolve()
    except OSError:
        return False
    return resolved == cwd_res or cwd_res in resolved.parents


def _collect_codex_paths(obj: Any, key_hint: str = "") -> List[str]:
    paths: List[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in ("changes", "files") and isinstance(v, dict):
                # Map of {file_path: patch_info}
                for fpath in v.keys():
                    if isinstance(fpath, str) and fpath.strip():
                        paths.append(fpath.strip())
                for sub_v in v.values():
                    paths.extend(_collect_codex_paths(sub_v, kl))
            else:
                paths.extend(_collect_codex_paths(v, kl))
    elif isinstance(obj, list):
        for item in obj:
            paths.extend(_collect_codex_paths(item, key_hint))
    elif isinstance(obj, str):
        s = obj.strip()
        if not s:
            return paths
        if any(tok in key_hint for tok in ("path", "file", "dir", "cwd", "root", "target", "dest", "src")):
            paths.append(s)
        else:
            for m in _CODEX_WIN_ABS_RE.finditer(s):
                paths.append(m.group(0))
            for m in _CODEX_POSIX_ABS_RE.finditer(s):
                paths.append(m.group(1))
            if _CODEX_PARENT_ESC_RE.search(s):
                for tok in re.split(r"[\s\"'`]+", s):
                    if ".." in tok:
                        paths.append(tok)
    return paths


def select_codex_approval_decision(
    method: str,
    params: Dict[str, Any],
    *,
    cwd: Path,
    read_only: bool,
) -> Tuple[str, str]:
    """Sandbox-verify Codex `requestApproval` payloads; returns ('accept' | 'decline', reason).

    - read_only=True: always declines.
    - read_only=False:
      * Rejects any path escaping staging cwd (including '..', orig_root_dir, or external absolute paths).
      * Rejects command/exec approvals unless strictly safe read-only commands scoped inside cwd.
      * Requires at least one verified in-cwd target path for file-modification approvals.
    """
    if read_only:
        return "decline", "blocked_read_only"

    method_l = (method or "").lower()
    params = params or {}
    cand_paths = _collect_codex_paths(params)

    # First check: ANY path escaping staging cwd is immediately declined
    for p in cand_paths:
        if not _codex_path_inside_cwd(p, cwd):
            return "decline", f"blocked_escaping_path:{p}"

    # Check if this is a command / shell execution approval
    raw_cmd = params.get("command") or params.get("parsedCmd") or params.get("cmd")
    is_exec_approval = (
        any(tok in method_l for tok in ("command", "exec", "shell", "terminal"))
        or raw_cmd is not None
    )
    if is_exec_approval:
        if isinstance(raw_cmd, list):
            cmd_tokens = [str(x) for x in raw_cmd if str(x).strip()]
            cmd_str = " ".join(cmd_tokens)
        else:
            cmd_str = str(raw_cmd or "").strip()
            try:
                cmd_tokens = shlex.split(cmd_str, posix=False) if cmd_str else []
            except ValueError:
                return "decline", "blocked_unparseable_command"
        cmd_lower = cmd_str.lower()
        if not cmd_tokens:
            return "decline", "blocked_empty_command"
        # Disallow shell chaining/redirection, parent escapes, or external/dangerous commands
        if any(op in cmd_str for op in ("&&", "||", ";", "|", "`", "$(", ">", "<")):
            return "decline", "blocked_shell_metacharacters"
        if _CODEX_PARENT_ESC_RE.search(cmd_str):
            return "decline", "blocked_parent_traversal_command"
        if any(tok in cmd_lower for tok in _CODEX_DANGEROUS_CMD_TOKENS):
            return "decline", "blocked_external_or_dangerous_command"
        base_cmd = Path(cmd_tokens[0].strip("\"'")).name.lower()
        if base_cmd not in _CODEX_SAFE_READONLY_CMDS:
            return "decline", f"blocked_disallowed_command:{base_cmd}"
        # Verify every path-like argument stays inside staging cwd
        for arg in cmd_tokens[1:]:
            clean_arg = arg.strip("\"'")
            if clean_arg.startswith("-"):
                continue
            if not _codex_path_inside_cwd(clean_arg, cwd):
                return "decline", f"blocked_command_escaping_arg:{clean_arg}"
        return "accept", "approved_safe_readonly_cmd_in_staging"

    # File modification / patch approval MUST explicitly identify target path(s) inside staging cwd
    if not cand_paths:
        return "decline", "blocked_pathless_approval"

    return "accept", "approved_in_staging"


class CodexAppServerAdapter(ProviderAdapter):
    """Wraps local `codex app-server` using ChatGPT subscription auth (strips OPENAI_API_KEY)."""

    provider_id = "codex"
    display_name = "Codex (ChatGPT Subscription)"
    protocol = "codex-app-server"

    def __init__(self, binary_getter: Optional[Callable[[], str]] = None) -> None:
        self._binary_getter = binary_getter or (lambda: "codex")
        self._active_procs: Dict[str, asyncio.subprocess.Process] = {}
        self._active_threads: Dict[str, tuple[str, str]] = {}
        self._cached_info: Optional[ProviderInfo] = None
        self._cached_info_ts: float = 0.0
        self._cached_quota: Optional[ProviderQuota] = None
        self._cached_quota_ts: float = 0.0
        self._cache_ttl = 60.0

    def _binary(self) -> str:
        return self._binary_getter()

    def _clean_env(self) -> Dict[str, str]:
        # Strictly strip OPENAI_API_KEY so local ChatGPT subscription login is never overridden.
        return build_clean_env(strip_keys=("OPENAI_API_KEY",))

    async def _rpc_query_models_and_quota(self) -> Tuple[List[ProviderModelOption], str, ProviderQuota]:
        argv = resolve_command(self._binary(), ["app-server"])
        proc = await asyncio.create_subprocess_exec(
            *argv,
            env=self._clean_env(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert proc.stdin is not None and proc.stdout is not None

        async def _send(obj: Dict[str, Any]) -> None:
            assert proc.stdin is not None
            proc.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
            await proc.stdin.drain()

        async def _recv_id(target_id: int, timeout: float = 12.0) -> Dict[str, Any]:
            assert proc.stdout is not None
            deadline = time.monotonic() + timeout
            while True:
                rem = max(0.1, deadline - time.monotonic())
                raw = await asyncio.wait_for(proc.stdout.readline(), timeout=rem)
                if not raw:
                    raise RuntimeError("codex app-server closed stdout")
                line = decode_process_output(raw).strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if msg.get("id") == target_id:
                    if msg.get("error"):
                        raise RuntimeError(str(msg["error"]))
                    return msg.get("result") or {}

        try:
            await _send(
                {
                    "id": 1,
                    "method": "initialize",
                    "params": {"clientInfo": {"name": "paper-workbench", "version": "0.2.0"}},
                }
            )
            await _recv_id(1)
            await _send({"method": "initialized", "params": {}})

            await _send({"id": 2, "method": "model/list", "params": {}})
            models_result = await _recv_id(2)

            await _send({"id": 3, "method": "account/rateLimits/read", "params": {}})
            quota_result = await _recv_id(3)

            models, default_id = _parse_models_payload(models_result)
            quota = _parse_rate_limits_payload(self.provider_id, quota_result)
            return models, default_id, quota
        finally:
            if proc.returncode is None:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=2.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

    async def probe(self, force_refresh: bool = False) -> ProviderInfo:
        now = time.monotonic()
        if not force_refresh and self._cached_info and (now - self._cached_info_ts) < self._cache_ttl:
            return self._cached_info

        codex_bin = self._binary()
        if not (shutil.which(codex_bin) or Path(codex_bin).exists()):
            info = ProviderInfo(
                id=self.provider_id,
                name=self.display_name,
                protocol=self.protocol,
                available=False,
                authenticated=False,
                status_message=f"未检测到 {codex_bin} CLI（可在设置中指定路径）",
                models=[],
                default_model="",
                supports_login=False,
                supports_quota=True,
            )
            self._cached_info = info
            self._cached_info_ts = now
            return info

        authed = False
        status_text = ""
        try:
            argv = resolve_command(codex_bin, ["login", "status"])
            proc = await asyncio.create_subprocess_exec(
                *argv,
                env=self._clean_env(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=8.0)
            status_text = (decode_process_output(out_b) + " " + decode_process_output(err_b)).strip()
            authed = proc.returncode == 0 and ("logged in" in status_text.lower())
        except Exception as exc:
            status_text = f"探测失败: {exc}"

        models: List[ProviderModelOption] = []
        default_id = ""
        if authed:
            try:
                models, default_id, quota = await self._rpc_query_models_and_quota()
                self._cached_quota = quota
                self._cached_quota_ts = now
            except Exception as exc:
                status_text = f"{status_text}（动态拉取模型失败: {exc}）"

        info = ProviderInfo(
            id=self.provider_id,
            name=self.display_name,
            protocol=self.protocol,
            available=True,
            authenticated=authed,
            status_message=status_text or ("已登录" if authed else "未登录，请点击浏览器登录"),
            models=models,
            default_model=default_id,
            supports_login=True,
            supports_quota=True,
        )
        self._cached_info = info
        self._cached_info_ts = now
        return info

    async def get_quota(self, force_refresh: bool = False) -> ProviderQuota:
        now = time.monotonic()
        if not force_refresh and self._cached_quota and (now - self._cached_quota_ts) < 20.0:
            return self._cached_quota

        codex_bin = self._binary()
        if not (shutil.which(codex_bin) or Path(codex_bin).exists()):
            return ProviderQuota(provider_id=self.provider_id, supported=False, error="codex CLI 未安装")

        try:
            models, default_id, quota = await self._rpc_query_models_and_quota()
            self._cached_quota = quota
            self._cached_quota_ts = now
            if self._cached_info and models:
                self._cached_info.models = models
                self._cached_info.default_model = default_id
            return quota
        except Exception as exc:
            return ProviderQuota(
                provider_id=self.provider_id,
                supported=True,
                error=str(exc)[:220],
                fetched_at=datetime.now(timezone.utc).isoformat(),
            )

    async def trigger_login(self) -> Dict[str, Any]:
        codex_bin = self._binary()
        if not (shutil.which(codex_bin) or Path(codex_bin).exists()):
            return {"ok": False, "message": f"未找到 {codex_bin}"}
        try:
            argv = resolve_command(codex_bin, ["login"])
            await asyncio.create_subprocess_exec(
                *argv,
                env=self._clean_env(),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            self._cached_info = None
            return {"ok": True, "message": "已拉起浏览器登录 ChatGPT，完成授权后点击刷新即可生效。"}
        except Exception as exc:
            return {"ok": False, "message": f"拉起登录失败: {exc}"}

    async def interrupt(self, turn_id: str) -> None:
        proc = self._active_procs.get(turn_id)
        info = self._active_threads.get(turn_id)
        if proc and proc.stdin and info:
            thread_id, codex_turn_id = info
            try:
                req = {
                    "id": 9999,
                    "method": "turn/interrupt",
                    "params": {"threadId": thread_id, "turnId": codex_turn_id},
                }
                proc.stdin.write((json.dumps(req) + "\n").encode("utf-8"))
                await proc.stdin.drain()
            except Exception:
                pass
        if proc and proc.returncode is None:
            try:
                proc.terminate()
            except Exception:
                pass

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
        argv = resolve_command(self._binary(), ["app-server"])
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            env=self._clean_env(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._active_procs[turn_id] = proc
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

        req_seq = 0
        pending: Dict[int, asyncio.Future[Dict[str, Any]]] = {}
        turn_done_event = asyncio.Event()
        final_chunks: List[str] = []
        turn_error = ""
        stop_reason = "completed"
        stderr_lines: List[str] = []
        reported_in_tokens = 0
        reported_out_tokens = 0

        async def _send_json(obj: Dict[str, Any]) -> None:
            assert proc.stdin is not None
            proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
            await proc.stdin.drain()

        async def _request(method: str, params: Dict[str, Any], timeout: float = 30.0) -> Dict[str, Any]:
            nonlocal req_seq
            req_seq += 1
            rid = req_seq
            fut: asyncio.Future[Dict[str, Any]] = asyncio.get_running_loop().create_future()
            pending[rid] = fut
            await _send_json({"id": rid, "method": method, "params": params})
            return await asyncio.wait_for(fut, timeout=timeout)

        async def _drain_stderr() -> None:
            assert proc.stderr is not None
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                text = decode_process_output(line).strip()
                if text:
                    stderr_lines.append(text)

        async def _read_stdout() -> None:
            nonlocal turn_error, stop_reason, reported_in_tokens, reported_out_tokens
            assert proc.stdout is not None
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                line = decode_process_output(raw).strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue

                if "id" in msg and "method" not in msg:
                    rid = msg["id"]
                    fut = pending.pop(rid, None)
                    if fut and not fut.done():
                        if "error" in msg and msg["error"]:
                            fut.set_exception(RuntimeError(str(msg["error"])))
                        else:
                            fut.set_result(msg.get("result", {}))
                    continue

                if "id" in msg and "method" in msg:
                    method = msg["method"]
                    rid = msg["id"]
                    params_req = msg.get("params", {}) or {}
                    if "Approval" in method or "requestApproval" in method:
                        decision, reason = select_codex_approval_decision(
                            method,
                            params_req,
                            cwd=cwd,
                            read_only=read_only,
                        )
                        await emit("tool_call", {"name": method, "status": reason})
                        await _send_json({"id": rid, "result": {"decision": decision}})
                    else:
                        await _send_json(
                            {"id": rid, "error": {"code": -32601, "message": f"Unsupported request: {method}"}}
                        )
                    continue

                method = msg.get("method", "")
                params = msg.get("params", {}) or {}

                if method == "account/rateLimits/updated":
                    quota = _parse_rate_limits_payload(self.provider_id, params)
                    self._cached_quota = quota
                    self._cached_quota_ts = time.monotonic()
                    await emit("quota_updated", quota.model_dump())
                elif "tokenUsage" in method or "usage" in method.lower():
                    tu = params.get("tokenUsage") or params.get("usage") or params
                    if isinstance(tu, dict):
                        last = tu.get("last") or tu.get("total") or tu
                        if isinstance(last, dict):
                            in_t = int(last.get("inputTokens") or last.get("input_tokens") or last.get("totalTokens") or 0)
                            out_t = int(last.get("outputTokens") or last.get("output_tokens") or 0)
                            if in_t or out_t:
                                reported_in_tokens = max(reported_in_tokens, in_t)
                                reported_out_tokens = max(reported_out_tokens, out_t)
                                await emit(
                                    "usage_updated",
                                    {
                                        "provider_id": self.provider_id,
                                        "input_tokens": reported_in_tokens,
                                        "output_tokens": reported_out_tokens,
                                        "context_window": int(tu.get("modelContextWindow") or 0),
                                    },
                                )
                elif method == "item/agentMessage/delta":
                    delta = str(params.get("delta", ""))
                    if delta:
                        final_chunks.append(delta)
                        await emit("message_delta", {"delta": delta})
                elif "reasoning" in method.lower() and "delta" in params:
                    delta = str(params.get("delta", ""))
                    if delta:
                        await emit("thought", {"delta": delta})
                elif method == "item/started":
                    item = params.get("item", {}) or {}
                    itype = item.get("type", "step")
                    if itype not in ("agentMessage", "userMessage"):
                        summary = item.get("command") or item.get("path") or item.get("toolName") or itype
                        await emit("tool_call", {"name": str(itype), "detail": str(summary)[:160]})
                elif method == "item/completed":
                    item = params.get("item", {}) or {}
                    itype = item.get("type", "")
                    if params.get("contentTokenCount"):
                        reported_out_tokens += int(params["contentTokenCount"])
                    if itype == "agentMessage" and not final_chunks:
                        text = item.get("text") or ""
                        if text:
                            final_chunks.append(text)
                            await emit("message_delta", {"delta": text})
                    elif itype not in ("agentMessage", "userMessage", ""):
                        await emit("tool_result", {"name": str(itype), "status": str(item.get("status", "done"))})
                elif method == "turn/completed":
                    turn_obj = params.get("turn", {}) or {}
                    stop_reason = str(turn_obj.get("status", "completed"))
                    if turn_obj.get("error"):
                        turn_error = str(turn_obj["error"])
                    turn_done_event.set()
                elif method == "error":
                    turn_error = str(params.get("message") or params)
                    await emit("error", {"message": turn_error})

            for fut in pending.values():
                if not fut.done():
                    fut.set_exception(RuntimeError("codex app-server exited prematurely"))
            turn_done_event.set()

        reader_task = asyncio.create_task(_read_stdout())
        stderr_task = asyncio.create_task(_drain_stderr())

        try:
            await _request(
                "initialize",
                {"clientInfo": {"name": "paper-workbench", "version": "0.2.0"}},
            )
            await _send_json({"method": "initialized", "params": {}})

            thread_params: Dict[str, Any] = {
                "cwd": str(cwd),
                "approvalPolicy": "never",
                "sandbox": "read-only" if read_only else "workspace-write",
                "ephemeral": True,
            }
            if model:
                thread_params["model"] = model

            thread_res = await _request("thread/start", thread_params)
            thread_id = thread_res["thread"]["id"]

            turn_input: List[Dict[str, Any]] = [{"type": "text", "text": prompt}]
            for img in image_paths or []:
                img_path = Path(img).resolve()
                if img_path.exists() and img_path.is_file():
                    turn_input.append({"type": "localImage", "path": str(img_path)})

            turn_params: Dict[str, Any] = {
                "threadId": thread_id,
                "cwd": str(cwd),
                "approvalPolicy": "never",
                "input": turn_input,
            }
            # Allow any model-supported reasoning effort (low/medium/high/xhigh/max/ultra/persistent...)
            if effort and effort.strip():
                turn_params["effort"] = effort.strip()
            if model:
                turn_params["model"] = model

            turn_res = await _request("turn/start", turn_params)
            codex_turn_id = turn_res["turn"]["id"]
            self._active_threads[turn_id] = (thread_id, codex_turn_id)

            await asyncio.wait_for(turn_done_event.wait(), timeout=240.0)
            # Invalidate quota cache after turn so UI fetches fresh usage
            self._cached_quota_ts = 0.0
            ok = (not turn_error) and stop_reason in ("completed", "done", "")
            return ProviderTurnResult(
                ok=ok,
                final_message="".join(final_chunks).strip(),
                session_id=thread_id,
                stop_reason=stop_reason,
                error=turn_error or ("" if ok else "; ".join(stderr_lines[-5:])),
                input_tokens=reported_in_tokens,
                output_tokens=reported_out_tokens,
            )
        except Exception as exc:
            err_detail = f"{exc}"
            if stderr_lines:
                err_detail += " | " + " ; ".join(stderr_lines[-4:])
            return ProviderTurnResult(ok=False, error=err_detail, stop_reason="error")
        finally:
            self._active_procs.pop(turn_id, None)
            self._active_threads.pop(turn_id, None)
            if proc.returncode is None:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            reader_task.cancel()
            stderr_task.cancel()

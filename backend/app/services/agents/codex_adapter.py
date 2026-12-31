"""T3 Code-style native Codex adapter with live `model/list`, `account/rateLimits/read`, and arbitrary reasoning effort."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import re
import shlex
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

from app.models.schemas import (
    ProviderInfo,
    ProviderModelOption,
    ProviderQuota,
    QuotaWindow,
    ReasoningEffortOption,
)
from app.services.agents.base import (
    EventCallback,
    PermissionRequestCallback,
    ProviderAdapter,
    ProviderTurnResult,
    classify_tool_kind,
    clean_tool_display,
    extract_relative_tool_file,
    extract_tool_exit_code,
    extract_tool_failure_detail,
)
from app.services.updater import get_current_version
from app.services.permissions import (
    permission_denial_reason,
    command_paths,
    PermissionRecovery,
    ExecutionBudgetTracker,
    NormalizedPermissionRequest,
    PermissionCapability,
    canonicalize_target_paths,
    evaluate_permission,
    fingerprint_raw_params,
    parse_command_tokens,
    redact_sensitive_text,
)
from app.services.process_utils import (
    build_clean_env,
    decode_process_output,
    iter_stream_lines,
    normalize_agent_path,
    resolve_command,
)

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
    cleaned = normalize_agent_path(raw_path)
    if not cleaned:
        return True
    cwd_res = cwd.resolve()
    try:
        p = Path(cleaned)
        resolved = p.resolve() if p.is_absolute() else (cwd_res / p).resolve()
    except OSError:
        return False
    return resolved == cwd_res or cwd_res in resolved.parents


_CODEX_PATH_KEYS = {
    "path",
    "file",
    "filename",
    "filepath",
    "dirpath",
    "directory",
    "directorypath",
    "cwd",
    "workdir",
    "workingdirectory",
    "rootdir",
    "targetfile",
    "targetpath",
    "sourcefile",
    "sourcepath",
    "destpath",
    "destinationpath",
    "searchpath",
    "uri",
}

_CODEX_SKIP_CONTENT_KEYS = {
    "target",
    "replacement",
    "content",
    "newstring",
    "oldstring",
    "text",
    "patch",
    "diff",
    "edits",
    "prompt",
    "query",
    "pattern",
}


def _norm_codex_key(key: Any) -> str:
    return str(key or "").replace("_", "").strip().lower()


def _collect_codex_paths(obj: Any, key_hint: str = "", skip_regex: bool = False) -> List[str]:
    paths: List[str] = []
    nk = _norm_codex_key(key_hint)
    if isinstance(obj, dict):
        for k, v in obj.items():
            cnk = _norm_codex_key(k)
            if cnk in ("changes", "files") and isinstance(v, dict):
                # Map of {file_path: patch_info}
                for fpath in v.keys():
                    if isinstance(fpath, str) and fpath.strip():
                        paths.append(fpath.strip())
                for sub_v in v.values():
                    paths.extend(_collect_codex_paths(sub_v, str(k), skip_regex=True))
            else:
                paths.extend(
                    _collect_codex_paths(
                        v,
                        str(k),
                        skip_regex=skip_regex or (cnk in _CODEX_SKIP_CONTENT_KEYS),
                    )
                )
    elif isinstance(obj, list):
        for item in obj:
            paths.extend(_collect_codex_paths(item, key_hint, skip_regex=skip_regex))
    elif isinstance(obj, str):
        s = obj.strip()
        if not s:
            return paths
        if nk in _CODEX_PATH_KEYS:
            paths.append(s)
            return paths
        if skip_regex or nk in _CODEX_SKIP_CONTENT_KEYS:
            return paths
        paths.extend(command_paths(s))
        if _CODEX_PARENT_ESC_RE.search(s):
            for tok in re.split(r"[\s\"'`]+", s):
                if ".." in tok:
                    paths.append(tok)
    return paths


def _format_codex_exception(exc: Exception, last_tool_status: str, stderr_lines: Sequence[str]) -> str:
    msg = str(exc).strip()
    if not msg:
        if isinstance(exc, asyncio.TimeoutError):
            msg = "Codex (codex app-server) 响应超时（未收到预期 RPC 返回）"
        else:
            msg = f"Codex (codex app-server) 执行异常中断（{type(exc).__name__}）"
    parts = [msg]
    if last_tool_status:
        parts.append(f"最近工具状态: {last_tool_status}")
    if stderr_lines:
        parts.append("stderr 摘要: " + " ; ".join(stderr_lines[-4:]))
    return " | ".join(parts)


def _is_codex_file_read_approval(method: str, params: Dict[str, Any]) -> bool:
    method_l = (method or "").lower()
    if any(tok in method_l for tok in ("filechange", "write", "edit", "patch", "delete", "command", "exec", "shell", "terminal")):
        return False
    if params.get("command") or params.get("parsedCmd") or params.get("cmd"):
        return False
    return any(tok in method_l for tok in ("fileread", "read", "view", "inspect"))


def _normalize_codex_permission_request(
    method: str,
    params: Dict[str, Any],
    *,
    cwd: Path,
    read_only: bool,
    workspace_id: str = "",
    session_id: str = "",
    turn_id: str = "",
    permission_mode: str = "strict-auto",
) -> NormalizedPermissionRequest:
    method_l = (method or "").lower()
    params = params or {}
    cand_paths = tuple(_collect_codex_paths(params))
    target_paths = canonicalize_target_paths(cand_paths, cwd)
    raw_cmd = params.get("command") or params.get("parsedCmd") or params.get("cmd")
    cmd_str, cmd_argv = parse_command_tokens(raw_cmd)
    is_file_read = _is_codex_file_read_approval(method, params)
    is_exec = (
        any(tok in method_l for tok in ("command", "exec", "shell", "terminal"))
        or raw_cmd is not None
    )
    capability: PermissionCapability
    if is_exec:
        capability = "execute"
    elif is_file_read:
        capability = "read"
    else:
        capability = "edit"

    rel_file = extract_relative_tool_file(cand_paths, cwd)
    if cmd_str:
        full_detail = cmd_str
    elif target_paths:
        full_detail = "\n".join(target_paths)
    else:
        try:
            full_detail = json.dumps(params, ensure_ascii=False, indent=2) if params else method
        except Exception:
            full_detail = method

    return NormalizedPermissionRequest(
        workspace_id=workspace_id,
        session_id=session_id,
        turn_id=turn_id,
        provider="codex",
        permission_mode=permission_mode,
        read_only=read_only,
        capability=capability,
        tool_name=method or "requestApproval",
        cwd=cwd.resolve(),
        raw_paths=cand_paths,
        target_paths=target_paths,
        command=cmd_str,
        command_argv=cmd_argv,
        raw_params_fingerprint=fingerprint_raw_params({k: v for k, v in params.items() if k not in ("turnId", "itemId", "callId", "approvalId")}),
        supported_decisions=("allow_once", "allow_session", "reject"),
        only_permanent_allow=False,
        display_detail=full_detail,
        display_file=rel_file or (target_paths[0] if target_paths else ""),
    )


def select_codex_approval_decision(
    method: str,
    params: Dict[str, Any],
    *,
    cwd: Path,
    read_only: bool,
    orig_root_dir: Optional[Path] = None,
    home_dir: Optional[Path] = None,
) -> Tuple[str, str]:
    """Sandbox-verify Codex `requestApproval` payloads via unified permission policy."""
    norm_req = _normalize_codex_permission_request(
        method,
        params,
        cwd=cwd,
        read_only=read_only,
        permission_mode="strict-auto",
    )
    ev = evaluate_permission(norm_req, orig_root_dir=orig_root_dir, home_dir=home_dir)
    if ev.disposition == "allow":
        return "accept", ev.reason
    return "decline", ev.reason


@dataclass
class _WarmCodexProcess:
    proc: asyncio.subprocess.Process
    process_cwd: Path
    reader_task: asyncio.Task[Any]
    stderr_task: asyncio.Task[Any]
    pending: Dict[int, asyncio.Future[Dict[str, Any]]] = field(default_factory=dict)
    stderr_lines: List[str] = field(default_factory=list)
    req_seq: int = 0
    initialized: bool = False
    busy: bool = False
    last_used_at: float = field(default_factory=time.monotonic)
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    on_notification: Optional[Callable[[str, Dict[str, Any]], Awaitable[None]]] = None
    on_approval: Optional[Callable[[int, str, Dict[str, Any]], Awaitable[None]]] = None
    on_activity: Optional[Callable[[], None]] = None
    on_eof: Optional[Callable[[Exception], None]] = None

    async def send_json(self, obj: Dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        async with self.write_lock:
            self.proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
            await self.proc.stdin.drain()

    async def request(self, method: str, params: Dict[str, Any], timeout: float = 30.0) -> Dict[str, Any]:
        self.req_seq += 1
        rid = self.req_seq
        fut: asyncio.Future[Dict[str, Any]] = asyncio.get_running_loop().create_future()
        self.pending[rid] = fut
        await self.send_json({"id": rid, "method": method, "params": params})
        return await asyncio.wait_for(fut, timeout=timeout)

    async def close(self) -> None:
        self.on_notification = None
        self.on_approval = None
        self.on_activity = None
        self.on_eof = None
        if self.proc.returncode is None:
            try:
                self.proc.terminate()
                await asyncio.wait_for(self.proc.wait(), timeout=3.0)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        self.reader_task.cancel()
        self.stderr_task.cancel()
        for fut in list(self.pending.values()):
            if not fut.done():
                fut.cancel()
        self.pending.clear()


class CodexAppServerAdapter(ProviderAdapter):
    """Wraps local `codex app-server` using ChatGPT subscription auth (strips OPENAI_API_KEY) with warm process pool."""

    provider_id = "codex"
    display_name = "Codex (ChatGPT Subscription)"
    protocol = "codex-app-server"
    supports_native_resume = True
    # Aligned with T3 Code's CodexAdapterV2: no short inactivity or total-turn kill switches on active turns.
    # Lifecycle is governed by `turn/completed`, server errors, process EOF, and user interrupt.
    idle_timeout_sec: Optional[float] = None
    active_tool_timeout_sec: Optional[float] = None
    total_timeout_sec: Optional[float] = None
    warm_idle_ttl_sec: float = 900.0
    max_warm_sessions: int = 4

    def __init__(self, binary_getter: Optional[Callable[[], str]] = None) -> None:
        self._binary_getter = binary_getter or (lambda: "codex")
        self._active_procs: Dict[str, asyncio.subprocess.Process] = {}
        self._active_threads: Dict[str, tuple[str, str]] = {}
        self._active_steers: Dict[str, Callable[[str, Sequence[Path]], Awaitable[bool]]] = {}
        self._warm_processes: Dict[str, _WarmCodexProcess] = {}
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

    async def close_session(self, session_id: str) -> None:
        if not session_id:
            return
        warm = self._warm_processes.pop(session_id, None)
        if warm is not None:
            await warm.close()

    async def close_all_sessions(self) -> None:
        items = list(self._warm_processes.values())
        self._warm_processes.clear()
        for warm in items:
            await warm.close()

    async def _evict_stale_warm_processes(self) -> None:
        now = time.monotonic()
        stale_keys = [
            sid
            for sid, ws in list(self._warm_processes.items())
            if not ws.busy and (ws.proc.returncode is not None or (now - ws.last_used_at) > self.warm_idle_ttl_sec)
        ]
        for sid in stale_keys:
            ws = self._warm_processes.pop(sid, None)
            if ws is not None:
                await ws.close()
        idle_items = sorted(
            [(sid, ws) for sid, ws in self._warm_processes.items() if not ws.busy],
            key=lambda item: item[1].last_used_at,
        )
        while len(idle_items) > self.max_warm_sessions:
            sid, ws = idle_items.pop(0)
            self._warm_processes.pop(sid, None)
            await ws.close()

    async def _spawn_codex_process(self, process_cwd: Path) -> _WarmCodexProcess:
        argv = resolve_command(self._binary(), ["app-server"])
        os_cwd = process_cwd.resolve()
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(os_cwd),
            env=self._clean_env(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

        holder: List[Optional[_WarmCodexProcess]] = [None]
        perm_tasks: Dict[Any, asyncio.Task[Any]] = {}

        def forget_request(request_id: Any, task: asyncio.Task[Any]) -> None:
            if perm_tasks.get(request_id) is task:
                perm_tasks.pop(request_id, None)

        async def _drain_stderr() -> None:
            assert proc.stderr is not None
            try:
                async for line in iter_stream_lines(proc.stderr):
                    text = decode_process_output(line).strip()
                    ws = holder[0]
                    if text and ws is not None:
                        ws.stderr_lines.append(text)
                        if len(ws.stderr_lines) > 40:
                            ws.stderr_lines = ws.stderr_lines[-40:]
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                ws = holder[0]
                if ws is not None:
                    ws.stderr_lines.append(f"[stderr reader error] {exc}")

        async def _read_stdout() -> None:
            assert proc.stdout is not None
            reader_exc: Optional[BaseException] = None
            try:
                async for raw in iter_stream_lines(proc.stdout):
                    ws = holder[0]
                    if ws is not None and ws.on_activity is not None:
                        ws.on_activity()
                    line = decode_process_output(raw).strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if ws is None:
                        continue

                    if "id" in msg and "method" not in msg:
                        rid = msg["id"]
                        fut = ws.pending.pop(rid, None)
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
                        if ("Approval" in method or "requestApproval" in method) and ws.on_approval is not None:
                            handler = ws.on_approval

                            async def _run_approval(
                                _h: Callable[[int, str, Dict[str, Any]], Awaitable[None]] = handler,
                                _rid: int = rid,
                                _method: str = method,
                                _params: Dict[str, Any] = params_req,
                            ) -> None:
                                try:
                                    await _h(_rid, _method, _params)
                                except asyncio.CancelledError:
                                    raise
                                except Exception:
                                    try:
                                        await ws.send_json({"id": _rid, "result": {"decision": "decline"}})
                                    except Exception:
                                        pass

                            t = asyncio.create_task(_run_approval())
                            perm_tasks[rid] = t
                            t.add_done_callback(lambda task, key=rid: forget_request(key, task))
                        else:
                            await ws.send_json(
                                {"id": rid, "error": {"code": -32601, "message": f"Unsupported request: {method}"}}
                            )
                        continue

                    method = msg.get("method", "")
                    params = msg.get("params", {}) or {}
                    if method == "serverRequest/resolved":
                        task = perm_tasks.pop(params.get("requestId"), None)
                        if task and not task.done():
                            task.cancel()
                    if ws.on_notification is not None:
                        await ws.on_notification(method, params)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                reader_exc = exc
            finally:
                for t in list(perm_tasks.values()):
                    if not t.done():
                        t.cancel()
                perm_tasks.clear()
                ws = holder[0]
                if ws is not None:
                    err_msg = (
                        f"codex app-server stdout stream error: {reader_exc}"
                        if reader_exc is not None
                        else "codex app-server exited prematurely"
                    )
                    err = RuntimeError(err_msg)
                    for fut in list(ws.pending.values()):
                        if not fut.done():
                            fut.set_exception(err)
                    ws.pending.clear()
                    if ws.on_eof is not None:
                        ws.on_eof(err)

        reader_task = asyncio.create_task(_read_stdout())
        stderr_task = asyncio.create_task(_drain_stderr())
        warm = _WarmCodexProcess(
            proc=proc,
            process_cwd=os_cwd,
            reader_task=reader_task,
            stderr_task=stderr_task,
        )
        holder[0] = warm
        return warm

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
        stdout_iter = iter_stream_lines(proc.stdout).__aiter__()

        async def _send(obj: Dict[str, Any]) -> None:
            assert proc.stdin is not None
            proc.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
            await proc.stdin.drain()

        async def _recv_id(target_id: int, timeout: float = 12.0) -> Dict[str, Any]:
            deadline = time.monotonic() + timeout
            while True:
                rem = max(0.1, deadline - time.monotonic())
                try:
                    raw = await asyncio.wait_for(stdout_iter.__anext__(), timeout=rem)
                except StopAsyncIteration as exc:
                    raise RuntimeError("codex app-server closed stdout") from exc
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
        provider_session_id: Optional[str] = None,
        fallback_prompt: Optional[str] = None,
        read_only: bool = False,
        image_paths: Optional[Sequence[Path]] = None,
        process_cwd: Optional[Path] = None,
        orig_root_dir: Optional[Path] = None,
        workspace_id: str = "",
        permission_mode: str = "workspace-auto",
        request_permission: Optional[PermissionRequestCallback] = None,
        emit: EventCallback,
    ) -> ProviderTurnResult:
        await self._evict_stale_warm_processes()
        cwd_res = cwd.resolve()
        os_cwd = (process_cwd or cwd_res).resolve()
        warm: Optional[_WarmCodexProcess] = None

        if session_id:
            existing = self._warm_processes.get(session_id)
            if (
                existing is not None
                and not existing.busy
                and existing.proc.returncode is None
                and existing.process_cwd == os_cwd
            ):
                warm = existing
            elif existing is not None:
                self._warm_processes.pop(session_id, None)
                await existing.close()

        if warm is None:
            warm = await self._spawn_codex_process(os_cwd)

        warm.busy = True
        self._active_procs[turn_id] = warm.proc

        turn_done_event = asyncio.Event()
        final_chunks: List[str] = []
        turn_error = ""
        stop_reason = "completed"
        reported_in_tokens = 0
        reported_out_tokens = 0
        reported_context_used: Optional[int] = None
        reported_context_window = 0
        budget = ExecutionBudgetTracker()
        recovery = PermissionRecovery()
        last_tool_status = ""
        native_resumed = False
        tool_meta: Dict[str, Tuple[float, str, str, str]] = {}
        tool_seq = 0

        def _touch_activity() -> None:
            budget.touch_activity()

        def _on_eof(exc: Exception) -> None:
            nonlocal turn_error, stop_reason
            if not turn_done_event.is_set():
                turn_error = str(exc) or "codex app-server exited prematurely"
                stop_reason = "error"
                turn_done_event.set()

        async def _handle_approval(rid: int, method: str, params_req: Dict[str, Any]) -> None:
            nonlocal last_tool_status
            _touch_activity()
            norm_req = _normalize_codex_permission_request(
                method,
                params_req,
                cwd=cwd_res,
                read_only=read_only,
                workspace_id=workspace_id,
                session_id=session_id or "",
                turn_id=turn_id,
                permission_mode=permission_mode,
            )
            ev = evaluate_permission(norm_req, orig_root_dir=orig_root_dir)
            call_id = str(params_req.get("itemId") or params_req.get("callId") or f"codex_perm_{rid}")
            rel_file = extract_relative_tool_file(norm_req.raw_paths, cwd_res)

            reason = ev.reason
            user_interacted = False
            wait_ms = 0
            if ev.disposition == "allow":
                decision = "accept"
            elif ev.disposition == "ask" and request_permission is not None:
                user_interacted = True
                user_choice, wait_ms = await budget.wait_for_approval(
                    request_permission(norm_req, reason), call_id, tool_meta
                )

                if user_choice in ("allow_once", "allow_session"):
                    decision = "accept"
                    reason = f"approved by user ({user_choice})"
                else:
                    decision = "decline"
                    reason = permission_denial_reason(user_choice)
            else:
                decision = "decline"

            if decision == "decline":
                recovery.declined(
                    ev.code,
                    current_text_len=sum(len(c) for c in final_chunks),
                    reason=redact_sensitive_text(reason)[0],
                )
            safe_reason, _ = redact_sensitive_text(reason)
            last_tool_status = f"{method} -> {decision} ({safe_reason})"
            should_emit_perm_row = (decision != "accept") or user_interacted or (call_id not in tool_meta)
            perm_call_id = f"{call_id}:perm" if call_id in tool_meta else call_id
            if decision == "decline":
                tool_meta.pop(call_id, None)
            if should_emit_perm_row:
                await emit(
                    "tool_call",
                    {
                        "call_id": perm_call_id,
                        "name": method,
                        "kind": "permission",
                        "detail": safe_reason,
                        "file": rel_file,
                    },
                )
                await emit(
                    "tool_result",
                    {
                        "call_id": perm_call_id,
                        "name": method,
                        "kind": "permission",
                        "status": "done" if decision == "accept" else "declined",
                        "detail": safe_reason,
                        "file": rel_file,
                        "duration_ms": wait_ms,
                    },
                )
            await warm.send_json({"id": rid, "result": {"decision": decision}})

        async def _handle_notification(method: str, params: Dict[str, Any]) -> None:
            nonlocal turn_error, stop_reason, reported_in_tokens, reported_out_tokens, reported_context_used, reported_context_window, last_tool_status, tool_seq
            if method == "account/rateLimits/updated":
                quota = _parse_rate_limits_payload(self.provider_id, params)
                self._cached_quota = quota
                self._cached_quota_ts = time.monotonic()
                await emit("quota_updated", quota.model_dump())
            elif "tokenUsage" in method or "usage" in method.lower():
                tu = params.get("tokenUsage") or params.get("usage") or params
                if isinstance(tu, dict):
                    last = tu.get("last") if isinstance(tu.get("last"), dict) else None
                    total = tu.get("total") if isinstance(tu.get("total"), dict) else None
                    # Aligned with T3 Code codexProviderTurnTokenUsage:
                    # `last.totalTokens` is real-time context occupancy; never fall back to cumulative `total`.
                    if last is not None:
                        last_used = int(
                            last.get("totalTokens")
                            or last.get("total_tokens")
                            or last.get("inputTokens")
                            or last.get("input_tokens")
                            or 0
                        )
                        reported_context_used = max(0, last_used)
                    billing_src = total or last or tu
                    in_t = int(
                        billing_src.get("inputTokens")
                        or billing_src.get("input_tokens")
                        or billing_src.get("totalTokens")
                        or 0
                    )
                    out_t = int(billing_src.get("outputTokens") or billing_src.get("output_tokens") or 0)
                    ctx_w = int(tu.get("modelContextWindow") or tu.get("contextWindow") or 0)
                    if in_t:
                        reported_in_tokens = max(reported_in_tokens, in_t)
                    if out_t:
                        reported_out_tokens = max(reported_out_tokens, out_t)
                    if ctx_w:
                        reported_context_window = ctx_w
                    if reported_in_tokens or reported_out_tokens or reported_context_used is not None:
                        payload_u: Dict[str, Any] = {
                            "provider_id": self.provider_id,
                            "input_tokens": reported_in_tokens,
                            "output_tokens": reported_out_tokens,
                            "context_window": reported_context_window,
                        }
                        if reported_context_used is not None:
                            payload_u["context_used_tokens"] = reported_context_used
                        await emit("usage_updated", payload_u)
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
                itype = str(item.get("type") or "step")
                if itype not in ("agentMessage", "userMessage"):
                    tool_seq += 1
                    call_id = str(item.get("id") or item.get("callId") or f"codex_item_{tool_seq}")
                    summary = item.get("command") or item.get("path") or item.get("file") or item.get("toolName") or itype
                    rel_file = extract_relative_tool_file(_collect_codex_paths(item), cwd_res)
                    summary = parse_command_tokens(summary)[0] if isinstance(summary, list) else str(summary)
                    clean_name, clean_detail = clean_tool_display(itype, summary, rel_file, cwd_res)
                    clean_detail = clean_detail[:160]
                    kind = classify_tool_kind(clean_name, str(summary), "")
                    tool_meta[call_id] = (time.monotonic(), clean_name, kind, rel_file)
                    last_tool_status = f"{clean_name}: {clean_detail[:120]}"
                    await emit(
                        "tool_call",
                        {
                            "call_id": call_id,
                            "name": clean_name,
                            "kind": kind,
                            "detail": clean_detail,
                            "file": rel_file,
                        },
                    )
            elif method == "item/completed":
                item = params.get("item", {}) or {}
                itype = str(item.get("type") or "")
                if params.get("contentTokenCount"):
                    reported_out_tokens += int(params["contentTokenCount"])
                if itype == "agentMessage" and not final_chunks:
                    text = item.get("text") or ""
                    if text:
                        final_chunks.append(text)
                        await emit("message_delta", {"delta": text})
                elif itype not in ("agentMessage", "userMessage", ""):
                    call_id = str(item.get("id") or item.get("callId") or "")
                    meta = tool_meta.pop(call_id, None) if call_id else None
                    tstatus = str(item.get("status", "done"))
                    exit_code = extract_tool_exit_code(item)
                    if (
                        tstatus.lower() in ("completed", "done")
                        and itype.lower() == "commandexecution"
                        and exit_code is not None
                        and exit_code != 0
                    ):
                        tstatus = "failed"
                    recovery.record_tool_outcome(tstatus)
                    rel_file = extract_relative_tool_file(_collect_codex_paths(item), cwd_res) or (
                        meta[3] if meta else ""
                    )
                    kind = meta[2] if meta else classify_tool_kind(itype, "", "")
                    is_error = tstatus.lower() in ("error", "failed", "declined", "cancelled", "canceled")
                    failure_detail = extract_tool_failure_detail(item) if is_error else ""
                    duration_ms = int(round((time.monotonic() - meta[0]) * 1000)) if meta else None
                    last_tool_status = (
                        f"{itype} [{tstatus}]: {failure_detail[:120]}" if failure_detail else f"{itype} [{tstatus}]"
                    )
                    res_payload: Dict[str, Any] = {
                        "call_id": call_id,
                        "name": meta[1] if meta else itype,
                        "kind": kind,
                        "status": tstatus,
                        "file": rel_file,
                    }
                    if failure_detail:
                        res_payload["detail"] = failure_detail
                    if duration_ms is not None:
                        res_payload["duration_ms"] = max(0, duration_ms)
                    await emit("tool_result", res_payload)
            elif method == "turn/completed":
                turn_obj = params.get("turn", {}) or {}
                stop_reason = str(turn_obj.get("status", "completed"))
                if turn_obj.get("error"):
                    turn_error = str(turn_obj["error"])
                turn_done_event.set()
            elif method == "error":
                turn_error = str(params.get("message") or params)
                await emit("error", {"message": turn_error})

        warm.on_activity = _touch_activity
        warm.on_approval = _handle_approval
        warm.on_notification = _handle_notification
        warm.on_eof = _on_eof

        def _build_turn_input(text: str, imgs: Optional[Sequence[Path]]) -> List[Dict[str, Any]]:
            items: List[Dict[str, Any]] = [{"type": "text", "text": text}]
            for img in imgs or []:
                img_path = Path(img).resolve()
                if img_path.exists() and img_path.is_file():
                    items.append({"type": "localImage", "path": str(img_path)})
            return items

        keep_warm_after_turn = False
        try:
            if not warm.initialized:
                await warm.request(
                    "initialize",
                    {"clientInfo": {"name": "paper-workbench", "version": get_current_version()}},
                )
                await warm.send_json({"method": "initialized", "params": {}})
                warm.initialized = True

            thread_id = ""
            if read_only:
                sandbox_mode = "read-only"
                approval_policy = (
                    "on-request"
                    if (permission_mode == "workspace-auto" and request_permission is not None)
                    else "never"
                )
            elif permission_mode == "full-access":
                sandbox_mode = "danger-full-access"
                approval_policy = "never"
            else:
                sandbox_mode = "workspace-write"
                approval_policy = (
                    "on-request"
                    if (permission_mode == "workspace-auto" and request_permission is not None)
                    else "never"
                )
            if provider_session_id:
                resume_params: Dict[str, Any] = {
                    "threadId": provider_session_id,
                    "cwd": str(cwd_res),
                    "sandbox": sandbox_mode,
                    "approvalPolicy": approval_policy,
                    "excludeTurns": True,
                }
                if model:
                    resume_params["model"] = model
                try:
                    resumed = await warm.request("thread/resume", resume_params, timeout=20.0)
                    thread_id = str((resumed.get("thread") or {}).get("id") or provider_session_id)
                    native_resumed = bool(thread_id)
                except Exception:
                    thread_id = ""
                    native_resumed = False

            if not thread_id:
                thread_params: Dict[str, Any] = {
                    "cwd": str(cwd_res),
                    "approvalPolicy": approval_policy,
                    "sandbox": sandbox_mode,
                    "ephemeral": False,
                }
                if model:
                    thread_params["model"] = model
                thread_res = await warm.request("thread/start", thread_params)
                thread_id = thread_res["thread"]["id"]

            effective_prompt = prompt if native_resumed else (fallback_prompt or prompt)
            turn_params: Dict[str, Any] = {
                "threadId": thread_id,
                "cwd": str(cwd_res),
                "approvalPolicy": approval_policy,
                "input": _build_turn_input(effective_prompt, image_paths),
            }
            if effort and effort.strip():
                turn_params["effort"] = effort.strip()
            if model:
                turn_params["model"] = model

            turn_res = await warm.request("turn/start", turn_params)
            codex_turn_id = turn_res["turn"]["id"]
            self._active_threads[turn_id] = (thread_id, codex_turn_id)

            async def _do_steer(steer_prompt: str, steer_imgs: Sequence[Path]) -> bool:
                nonlocal codex_turn_id
                if warm.proc.returncode is not None or not warm.proc.stdin or turn_done_event.is_set():
                    return False
                _touch_activity()
                try:
                    steer_res = await warm.request(
                        "turn/steer",
                        {
                            "threadId": thread_id,
                            "expectedTurnId": codex_turn_id,
                            "input": _build_turn_input(steer_prompt, steer_imgs),
                        },
                        timeout=15.0,
                    )
                    new_tid = (steer_res.get("turn") or {}).get("id") or steer_res.get("turnId")
                    if new_tid:
                        codex_turn_id = str(new_tid)
                        self._active_threads[turn_id] = (thread_id, codex_turn_id)
                    return True
                except Exception:
                    return False

            self._active_steers[turn_id] = _do_steer

            # Idle activity watchdog & active execution budget (both paused during approval waits;
            # normal idle timeout also pauses while active tools/commands are still running).
            idle_lim = max(0.05, float(self.idle_timeout_sec)) if self.idle_timeout_sec is not None else None
            tool_lim = (
                max(0.05, float(self.active_tool_timeout_sec))
                if self.active_tool_timeout_sec is not None
                else None
            )
            total_lim = max(0.05, float(self.total_timeout_sec)) if self.total_timeout_sec is not None else None
            limits = [lim for lim in (idle_lim, tool_lim, total_lim) if lim is not None]
            step = min(1.0, max(0.05, min(limits) / 4.0)) if limits else 1.0
            while True:
                while not turn_done_event.is_set():
                    if budget.is_waiting:
                        try:
                            await asyncio.wait_for(turn_done_event.wait(), timeout=step)
                        except asyncio.TimeoutError:
                            continue
                        continue
                    active_elapsed = budget.active_elapsed_sec()
                    if total_lim is not None and active_elapsed >= total_lim:
                        raise asyncio.TimeoutError(
                            f"Codex (codex app-server) 单轮有效执行时长超过上限（{total_lim:.0f} 秒）"
                        )
                    has_active_tools = bool(tool_meta)
                    eff_idle_lim = tool_lim if has_active_tools else idle_lim
                    idle_elapsed = budget.idle_elapsed_sec()
                    if eff_idle_lim is not None and idle_elapsed >= eff_idle_lim:
                        if has_active_tools:
                            active_names = ", ".join(m[1] for m in list(tool_meta.values())[:3])
                            raise asyncio.TimeoutError(
                                f"Codex (codex app-server) 运行中工具（{active_names}）连续 {idle_elapsed:.1f} 秒无事件，"
                                f"超过活跃工具等待上限（{eff_idle_lim:.0f} 秒）"
                            )
                        raise asyncio.TimeoutError(
                            f"Codex (codex app-server) 空闲超时（连续 {idle_elapsed:.1f} 秒未收到任何流式事件，上限 {eff_idle_lim:.0f} 秒）"
                        )
                    wait_candidates = [step]
                    if eff_idle_lim is not None:
                        wait_candidates.append(max(0.02, eff_idle_lim - idle_elapsed))
                    if total_lim is not None:
                        wait_candidates.append(max(0.02, total_lim - active_elapsed))
                    wait_slice = min(wait_candidates)
                    try:
                        await asyncio.wait_for(turn_done_event.wait(), timeout=wait_slice)
                    except asyncio.TimeoutError:
                        continue

                if turn_error or stop_reason not in ("completed", "done", "", "cancelled", "canceled"):
                    break
                hint = recovery.follow_up(final_chunks, stop_reason=stop_reason)
                if not hint:
                    break
                if final_chunks and not final_chunks[-1].endswith("\n"):
                    final_chunks.append("\n\n")
                    await emit("message_delta", {"delta": "\n\n"})
                turn_done_event.clear()
                continued = await warm.request("turn/start", {**turn_params, "input": _build_turn_input(hint, None)})
                codex_turn_id = continued["turn"]["id"]
                self._active_threads[turn_id] = (thread_id, codex_turn_id)

            self._cached_quota_ts = 0.0
            interrupted_err = recovery.unrecovered_interruption_error(final_chunks, stop_reason=stop_reason)
            ok = (not turn_error) and (not interrupted_err) and stop_reason in ("completed", "done", "")
            effective_error = turn_error or interrupted_err or ("" if ok else f"Agent 提前结束（{stop_reason}）")
            effective_stop = "interrupted_by_permission" if (interrupted_err and not turn_error) else stop_reason
            # Keep warm process alive across BOTH ask AND edit turns when OS process cwd is persistent (.paper-workbench)
            keep_warm_after_turn = bool(
                ok
                and session_id
                and warm.proc.returncode is None
                and (read_only or (process_cwd is not None and os_cwd != cwd_res))
            )
            warm.last_used_at = time.monotonic()
            return ProviderTurnResult(
                ok=ok,
                final_message="".join(final_chunks).strip(),
                session_id=thread_id,
                stop_reason=effective_stop,
                error=effective_error or ("" if ok else "; ".join(warm.stderr_lines[-5:])),
                input_tokens=reported_in_tokens,
                output_tokens=reported_out_tokens,
                session_resumed=native_resumed,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            err_detail = _format_codex_exception(exc, last_tool_status, warm.stderr_lines)
            return ProviderTurnResult(ok=False, error=err_detail, stop_reason="error")
        finally:
            self._active_procs.pop(turn_id, None)
            self._active_threads.pop(turn_id, None)
            self._active_steers.pop(turn_id, None)
            warm.on_activity = None
            warm.on_approval = None
            warm.on_notification = None
            warm.on_eof = None
            warm.busy = False
            if keep_warm_after_turn and session_id:
                self._warm_processes[session_id] = warm
            else:
                if session_id and self._warm_processes.get(session_id) is warm:
                    self._warm_processes.pop(session_id, None)
                await warm.close()

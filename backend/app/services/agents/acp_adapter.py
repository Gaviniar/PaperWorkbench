"""T3 Code-style universal ACP adapter for Antigravity (agy acp) with dynamic models, quota, and login."""
from __future__ import annotations

import asyncio
import base64
import json
import math
import re
import shutil
import time
from dataclasses import dataclass, field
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
    ProviderAdapter,
    ProviderTurnResult,
    classify_tool_kind,
    extract_relative_tool_file,
)
from app.services.process_utils import build_clean_env, decode_process_output, resolve_command


def _reset_seconds(value: Any) -> Optional[int]:
    try:
        if isinstance(value, str) and not value.isdigit():
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return int(stamp.timestamp()) if stamp.tzinfo else None
        seconds = int(value)
        return seconds // 1000 if seconds >= 10**12 else seconds
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _agy_window(bucket: Any, group: str) -> Optional[QuotaWindow]:
    if not isinstance(bucket, dict):
        return None
    for key in ("remaining_fraction", "remainingFraction", "remainingPercent", "usedPercent", "percentUsed"):
        raw = bucket.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        try:
            n = float(raw)
        except (TypeError, ValueError, OverflowError):
            continue
        fraction = key in ("remaining_fraction", "remainingFraction")
        if not math.isfinite(n) or not 0 <= n <= (1 if fraction else 100):
            continue
        used = 100 - n * (100 if fraction else 1) if key.startswith("remaining") else n
        label = str(bucket.get("label") or bucket.get("window") or bucket.get("name") or "窗口")
        return QuotaWindow(
            group=group, label={"5h": "5 小时", "weekly": "每周"}.get(label, label),
            used_percent=round(used, 6),
            resets_at=_reset_seconds(bucket.get("reset_time") or bucket.get("resetsAt")),
        )
    return None


def _parse_agy_quota(payload: dict, provider_id: str = "agy") -> ProviderQuota:
    # agy 1.6.x nests quotas under command.data. Top-level usage counts tokens.
    command = payload.get("command") or {}
    data = command.get("data") or payload
    windows = []
    groups = data.get("groups") or [data]
    for group in groups:
        if not isinstance(group, dict):
            continue
        name = str(group.get("name") or "") if group is not data else ""
        buckets = group.get("buckets") or group.get("windows") or group.get("quotas") or []
        for bucket in buckets:
            win = _agy_window(bucket, name)
            if win:
                windows.append(win)
    return ProviderQuota(
        provider_id=provider_id, supported=True,
        plan_type=str(data.get("plan") or data.get("planName") or data.get("tier") or ""),
        windows=windows, primary=windows[0] if windows else None,
        secondary=windows[1] if len(windows) > 1 else None,
        summary=" · ".join(f"{w.group} {w.label} 剩余 {100 - w.used_percent:.0f}%".strip() for w in windows),
        error="" if windows else "agy 未返回可识别的配额数据，请刷新或运行 agy usage 查看。",
        fetched_at=datetime.now(timezone.utc).isoformat(),
    )


def _gemini4_fallback_models() -> List[ProviderModelOption]:
    """Latest Gemini 4 lineup fallback when agy CLI is not yet signed in."""
    e_low = ReasoningEffortOption(effort="low", label="轻量 (Low)")
    e_med = ReasoningEffortOption(effort="medium", label="均衡 (Medium)")
    e_high = ReasoningEffortOption(effort="high", label="深度 (High)")
    e_xhigh = ReasoningEffortOption(effort="xhigh", label="超深 (XHigh)")
    return [
        ProviderModelOption(
            id="Gemini 4 Neon",
            label="Gemini 4 Neon",
            description="旗舰 Gemini 推理模型（Pro/Ultra 付费计划）",
            is_default=True,
            default_effort="high",
            supported_efforts=[e_low, e_med, e_high, e_xhigh],
            context_window=1000000,
        ),
        ProviderModelOption(
            id="Gemini 4 Carbon",
            label="Gemini 4 Carbon",
            description="前沿均衡写作与编码模型",
            default_effort="high",
            supported_efforts=[e_low, e_med, e_high],
            context_window=1000000,
        ),
        ProviderModelOption(
            id="Gemini 4 Hydrogen",
            label="Gemini 4 Hydrogen",
            description="轻量高速模型（全计划可用）",
            default_effort="medium",
            supported_efforts=[e_low, e_med, e_high],
            context_window=1000000,
        ),
        ProviderModelOption(
            id="Orchestrator",
            label="Orchestrator",
            description="规划模型 + 高速执行模型协同",
            default_effort="medium",
            supported_efforts=[e_low, e_med, e_high],
            context_window=1000000,
        ),
    ]


_ACP_EFFORT_LABELS = {
    "none": "关闭",
    "minimal": "极速",
    "low": "轻量 (Low)",
    "medium": "均衡 (Medium)",
    "high": "深度 (High)",
    "xhigh": "超深 (XHigh)",
    "max": "极限 (Max)",
    "ultra": "Ultra",
}


def _parse_acp_models_and_config(
    sess_res: Dict[str, Any],
) -> Tuple[List[ProviderModelOption], Optional[str], Dict[str, str]]:
    """Parse ACP `session/new` models.availableModels and thinking/effort configOptions."""
    config_options = sess_res.get("configOptions") or []
    effort_cfg_id: Optional[str] = None
    effort_value_map: Dict[str, str] = {}
    discovered_efforts: List[ReasoningEffortOption] = []
    discovered_default_effort = "medium"

    if isinstance(config_options, list):
        for cfg in config_options:
            if not isinstance(cfg, dict):
                continue
            cid = str(cfg.get("id") or cfg.get("configId") or "").strip()
            cat = str(cfg.get("category") or "").strip().lower()
            cname = str(cfg.get("name") or "").strip().lower()
            combined = f"{cid.lower()} {cat} {cname}"
            if not cid or not any(tok in combined for tok in ("effort", "thinking", "reasoning", "thought")):
                continue
            raw_opts = cfg.get("options") or []
            if not isinstance(raw_opts, list) or not raw_opts:
                continue
            effort_cfg_id = cid
            cur_val = str(cfg.get("currentValue") or "").strip()
            for opt in raw_opts:
                if isinstance(opt, dict):
                    val = str(opt.get("value") or opt.get("id") or "").strip()
                    label = str(opt.get("name") or opt.get("label") or _ACP_EFFORT_LABELS.get(val.lower(), val)).strip()
                    desc = str(opt.get("description") or "").strip()
                elif isinstance(opt, str):
                    val = opt.strip()
                    label = _ACP_EFFORT_LABELS.get(val.lower(), val)
                    desc = ""
                else:
                    continue
                if not val:
                    continue
                effort_value_map[val.lower()] = val
                effort_value_map[label.lower()] = val
                discovered_efforts.append(
                    ReasoningEffortOption(effort=val, label=label, description=desc)
                )
            if cur_val and cur_val.lower() in effort_value_map:
                discovered_default_effort = effort_value_map[cur_val.lower()]
            elif discovered_efforts:
                discovered_default_effort = discovered_efforts[0].effort
            break

    models_obj = sess_res.get("models") or {}
    raw_models = models_obj.get("availableModels") if isinstance(models_obj, dict) else []
    current_model_id = str(models_obj.get("currentModelId") or "").strip() if isinstance(models_obj, dict) else ""

    models: List[ProviderModelOption] = []
    if isinstance(raw_models, list):
        for idx, item in enumerate(raw_models):
            if not isinstance(item, dict):
                continue
            mid = str(item.get("modelId") or item.get("id") or "").strip()
            if not mid:
                continue
            label = str(item.get("name") or item.get("displayName") or item.get("label") or mid).strip()
            desc = str(item.get("description") or "").strip()
            if discovered_efforts:
                efforts = list(discovered_efforts)
                def_eff = discovered_default_effort
            else:
                efforts = [
                    ReasoningEffortOption(effort="low", label="轻量 (Low)"),
                    ReasoningEffortOption(effort="medium", label="均衡 (Medium)"),
                    ReasoningEffortOption(effort="high", label="深度 (High)"),
                ]
                if "neon" in mid.lower() or "neon" in label.lower():
                    efforts.append(ReasoningEffortOption(effort="xhigh", label="超深 (XHigh)"))
                def_eff = "high" if ("neon" in mid.lower() or "neon" in label.lower()) else "medium"
            is_def = (mid == current_model_id) if current_model_id else (idx == 0)
            models.append(
                ProviderModelOption(
                    id=mid,
                    label=label,
                    description=desc,
                    is_default=is_def,
                    default_effort=def_eff,
                    supported_efforts=efforts,
                    context_window=int(item.get("contextWindow") or 1000000),
                )
            )
    return models, effort_cfg_id, effort_value_map


def _build_acp_prompt_blocks(text: str, image_paths: Optional[Sequence[Path]] = None) -> List[Dict[str, Any]]:
    blocks: List[Dict[str, Any]] = [{"type": "text", "text": text}]
    for img in image_paths or []:
        try:
            p = Path(img).resolve()
            if not p.exists() or not p.is_file():
                continue
            ext = p.suffix.lower()
            mime = "image/jpeg" if ext in (".jpg", ".jpeg") else ("image/webp" if ext == ".webp" else "image/png")
            data_b64 = base64.b64encode(p.read_bytes()).decode("ascii")
            blocks.append({"type": "image", "mimeType": mime, "data": data_b64})
        except OSError:
            continue
    return blocks


def _format_acp_exception(exc: Exception, last_tool_status: str, stderr_lines: Sequence[str]) -> str:
    msg = str(exc).strip()
    if not msg:
        if isinstance(exc, asyncio.TimeoutError):
            msg = "Antigravity (agy acp) 响应超时（未收到预期 RPC 返回）"
        else:
            msg = f"Antigravity (agy acp) 执行异常中断（{type(exc).__name__}）"
    parts = [msg]
    if last_tool_status:
        parts.append(f"最近工具状态: {last_tool_status}")
    if stderr_lines:
        parts.append("stderr 摘要: " + " ; ".join(stderr_lines[-4:]))
    return " | ".join(parts)


_WIN_ABS_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s\"'`]+")
_POSIX_ABS_PATH_RE = re.compile(r"(?:^|[\s\"'=])(/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]*)")
_PARENT_ESCAPE_RE = re.compile(r"(?:^|[\\/])\.\.(?:[\\/]|$)")

_ACP_PATH_KEYS = {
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

_ACP_SKIP_CONTENT_KEYS = {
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
    "regex",
    "search",
    "needle",
    "match",
    "glob",
}


def _norm_field_key(key: Any) -> str:
    return str(key or "").replace("_", "").strip().lower()


def _extract_candidate_paths(tool_call: Dict[str, Any]) -> List[str]:
    """Collect file/directory paths referenced in an ACP permission toolCall payload.

    Uses an exact normalized key whitelist and explicitly skips regex scanning inside
    text content fields (e.g. `Target`, `Replacement`, `Content`) so multi-line LaTeX
    snippets with backslashes/braces are never misclassified as escaping paths.
    """
    paths: List[str] = []
    if not isinstance(tool_call, dict):
        return paths

    locations = tool_call.get("locations")
    if isinstance(locations, list):
        for loc in locations:
            if isinstance(loc, dict):
                for key in ("path", "file", "filePath", "uri"):
                    val = loc.get(key)
                    if isinstance(val, str) and val.strip():
                        paths.append(val.strip())

    def _walk_value(val: Any, key_hint: str = "", skip_regex: bool = False) -> None:
        nk = _norm_field_key(key_hint)
        if isinstance(val, dict):
            for k, v in val.items():
                cnk = _norm_field_key(k)
                _walk_value(v, str(k), skip_regex=skip_regex or (cnk in _ACP_SKIP_CONTENT_KEYS))
        elif isinstance(val, list):
            for item in val:
                _walk_value(item, key_hint, skip_regex=skip_regex)
        elif isinstance(val, str):
            s = val.strip()
            if not s:
                return
            if nk in _ACP_PATH_KEYS:
                paths.append(s)
                return
            if skip_regex or nk in _ACP_SKIP_CONTENT_KEYS:
                return
            for m in _WIN_ABS_PATH_RE.finditer(s):
                paths.append(m.group(0))
            for m in _POSIX_ABS_PATH_RE.finditer(s):
                paths.append(m.group(1))
            if _PARENT_ESCAPE_RE.search(s):
                for tok in re.split(r"[\s\"'`]+", s):
                    if ".." in tok:
                        paths.append(tok)

    _walk_value(tool_call.get("rawInput"))
    _walk_value(tool_call.get("title"), "title")
    _walk_value(tool_call.get("command"), "command")
    return paths


def _is_path_inside_cwd(raw_path: str, cwd: Path) -> bool:
    """Verify raw_path stays strictly inside cwd (staging_dir)."""
    cleaned = raw_path.strip()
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


_DANGEROUS_ACP_KEYWORDS = (
    "shell",
    "terminal",
    "bash",
    "powershell",
    "pwsh",
    "cmd",
    "exec",
    "execute",
    "command",
    "run",
    "network",
    "fetch",
    "http",
    "https",
    "curl",
    "wget",
    "web",
    "browser",
    "delete",
    "remove",
    "rm ",
)
_SAFE_PATHLESS_ACP_KINDS = {"read", "search", "list", "grep", "inspect", "view"}
_SAFE_PATHED_ACP_KINDS = {"read", "write", "edit", "patch", "modify", "create", "search", "list", "grep", "file"}


def _has_unsafe_pathless_input(obj: Any, key_hint: str = "", skip_content: bool = False) -> bool:
    """Detect real path traversal (`..` segment) or URLs only in non-search-content fields.

    Prevents full-text `grep` queries for ellipsis `...` or paper URLs (`https://arxiv.org/...`)
    inside `query`/`pattern`/`text` fields from being falsely rejected while still blocking
    traversal or URLs in scope/path/endpoint fields.
    """
    nk = _norm_field_key(key_hint)
    if skip_content or nk in _ACP_SKIP_CONTENT_KEYS:
        return False
    if isinstance(obj, dict):
        for k, v in obj.items():
            cnk = _norm_field_key(k)
            if cnk in _ACP_SKIP_CONTENT_KEYS:
                continue
            if _has_unsafe_pathless_input(v, str(k), skip_content=False):
                return True
        return False
    if isinstance(obj, list):
        return any(_has_unsafe_pathless_input(item, key_hint, skip_content=skip_content) for item in obj)
    if isinstance(obj, str):
        s = obj.strip()
        if not s:
            return False
        low = s.lower()
        if any(proto in low for proto in ("http://", "https://", "ws://", "wss://")):
            return True
        if _PARENT_ESCAPE_RE.search(s):
            return True
    return False


def select_acp_permission_decision(
    params: Dict[str, Any],
    *,
    cwd: Path,
    read_only: bool,
) -> Tuple[str, Optional[str], str]:
    """Choose a hardened ACP permission response: (outcome_type, option_id, reason).

    - read_only=True: strictly rejects all write/shell/edit permission requests.
    - read_only=False:
      * Rejects any toolCall touching paths outside cwd (staging_dir).
      * Rejects shell/terminal/command/network or arbitrary pathless permission requests.
      * Strictly prefers `allow_once` over permanent `allow_always`.
    """
    options = params.get("options", []) or []
    tool_call = params.get("toolCall", {}) or {}

    def _pick_reject() -> Tuple[str, Optional[str]]:
        for opt in options:
            kind = str(opt.get("kind", "")).lower()
            if kind == "reject_once" or ("reject" in kind and "once" in kind):
                return "selected", opt.get("optionId")
        for opt in options:
            kind = str(opt.get("kind", "")).lower()
            if "reject" in kind or "deny" in kind:
                return "selected", opt.get("optionId")
        return "cancelled", None

    if read_only:
        outcome, opt_id = _pick_reject()
        return outcome, opt_id, "read-only mode rejects modification/execution permission"

    tc_kind = str(tool_call.get("kind") or "").strip().lower()
    tc_title = str(tool_call.get("title") or "").strip().lower()
    raw_input = tool_call.get("rawInput")
    raw_input_str = json.dumps(raw_input, ensure_ascii=False).lower() if raw_input is not None else ""
    has_command_field = bool(tool_call.get("command")) or (
        isinstance(raw_input, dict)
        and any(
            (k.lower() in ("command", "cmd", "script", "shell", "url"))
            or (
                k.lower() == "uri"
                and isinstance(v, str)
                and v.strip().lower().startswith(("http://", "https://", "ws://", "wss://"))
            )
            for k, v in raw_input.items()
        )
    )

    # Reject shell / terminal / execution / network tool requests even if no path was extracted
    if has_command_field or any(tok in tc_kind for tok in _DANGEROUS_ACP_KEYWORDS) or any(
        tok in tc_title for tok in ("shell", "terminal", "bash", "powershell", "cmd", "curl", "wget", "http://", "https://", "exec")
    ):
        outcome, opt_id = _pick_reject()
        return outcome, opt_id, f"blocked shell/command/network permission ({tc_kind or tc_title or 'command'})"

    cand_paths = _extract_candidate_paths(tool_call)
    if cand_paths:
        for cand in cand_paths:
            if not _is_path_inside_cwd(cand, cwd):
                outcome, opt_id = _pick_reject()
                return outcome, opt_id, f"blocked path escaping staging workspace: {cand}"
    else:
        # Pathless request: NEVER blindly allow; permit ONLY explicitly safe in-staging read/search kinds
        # and inspect only non-search-content fields for traversal/network targets.
        if tc_kind not in _SAFE_PATHLESS_ACP_KINDS or _has_unsafe_pathless_input(raw_input):
            outcome, opt_id = _pick_reject()
            return outcome, opt_id, f"blocked pathless non-read permission ({tc_kind or tc_title or 'unknown'})"

    # Strictly prefer `allow_once` (never auto-select permanent `allow_always`)
    for opt in options:
        kind = str(opt.get("kind", "")).lower()
        if kind == "allow_once" or ("allow" in kind and "once" in kind):
            return "selected", opt.get("optionId"), "allow_once within staging"
    for opt in options:
        kind = str(opt.get("kind", "")).lower()
        if "allow" in kind and "always" not in kind:
            return "selected", opt.get("optionId"), "scoped allow within staging"

    # Refuse permanent allow_always if no scoped allow option exists
    outcome, opt_id = _pick_reject()
    return outcome, opt_id, "declined permanent allow_always permission"


@dataclass
class _WarmAcpSession:
    proc: asyncio.subprocess.Process
    cwd: Path
    acp_session_id: str
    reader_task: asyncio.Task[Any]
    stderr_task: asyncio.Task[Any]
    pending: Dict[int, asyncio.Future[Dict[str, Any]]] = field(default_factory=dict)
    stderr_lines: List[str] = field(default_factory=list)
    req_seq: int = 0
    effort_config_id: Optional[str] = None
    effort_value_map: Dict[str, str] = field(default_factory=dict)
    busy: bool = False
    # Per-turn dynamically attached handlers
    on_update: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None
    on_permission: Optional[Callable[[int, Dict[str, Any]], Awaitable[None]]] = None
    on_activity: Optional[Callable[[], None]] = None

    async def send_json(self, obj: Dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        await self.proc.stdin.drain()

    async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = 30.0) -> Dict[str, Any]:
        self.req_seq += 1
        rid = self.req_seq
        fut: asyncio.Future[Dict[str, Any]] = asyncio.get_running_loop().create_future()
        self.pending[rid] = fut
        await self.send_json({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        if timeout is None:
            return await fut
        return await asyncio.wait_for(fut, timeout=timeout)

    def create_request_future(self, method: str, params: Dict[str, Any]) -> Tuple[int, asyncio.Future[Dict[str, Any]], Dict[str, Any]]:
        self.req_seq += 1
        rid = self.req_seq
        fut: asyncio.Future[Dict[str, Any]] = asyncio.get_running_loop().create_future()
        self.pending[rid] = fut
        return rid, fut, {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}

    async def close(self) -> None:
        self.on_update = None
        self.on_permission = None
        self.on_activity = None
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


class AcpAdapter(ProviderAdapter):
    """Generic ACP stdio JSON-RPC 2.0 adapter supporting `agy acp` with warm sessions, steer, and idle watchdog."""

    supports_native_resume: bool = True
    idle_timeout_sec: float = 120.0
    total_timeout_sec: float = 1200.0

    def __init__(
        self,
        *,
        provider_id: str,
        display_name: str,
        binary: str,
        binary_getter: Optional[Callable[[], str]] = None,
        app_data_dir_getter: Optional[Callable[[], str]] = None,
    ) -> None:
        self.provider_id = provider_id
        self.display_name = display_name
        self.protocol = "acp-jsonrpc-2.0"
        self.binary = binary
        self._binary_getter = binary_getter or (lambda: self.binary)
        # Empty string by default => use standard `agy` CLI config directory so login/usage/acp share credentials.
        self._app_data_dir_getter = app_data_dir_getter or (lambda: "")
        self._active_procs: Dict[str, asyncio.subprocess.Process] = {}
        self._active_sessions: Dict[str, str] = {}
        self._active_steers: Dict[str, Callable[[str, Sequence[Path]], Awaitable[bool]]] = {}
        self._warm_sessions: Dict[str, _WarmAcpSession] = {}
        self._effort_config_id: Optional[str] = None
        self._effort_value_map: Dict[str, str] = {}
        self._cached_info: Optional[ProviderInfo] = None
        self._cached_info_ts: float = 0.0
        self._cached_quota: Optional[ProviderQuota] = None
        self._cached_quota_ts: float = 0.0
        self._cache_ttl = 60.0

    def _custom_app_data_dir(self) -> str:
        d = (self._app_data_dir_getter() or "").strip()
        if d:
            Path(d).mkdir(parents=True, exist_ok=True)
        return d

    async def _spawn_acp_process(self, cwd: Path) -> _WarmAcpSession:
        custom_dir = self._custom_app_data_dir()
        acp_args = ["acp", "--app-data-dir", custom_dir] if custom_dir else ["acp"]
        argv = resolve_command(self._binary_getter(), acp_args)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            env=build_clean_env(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

        holder: List[Optional[_WarmAcpSession]] = [None]

        async def _drain_stderr() -> None:
            assert proc.stderr is not None
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                t = decode_process_output(line).strip()
                ws = holder[0]
                if t and ws is not None:
                    ws.stderr_lines.append(t)
                    if len(ws.stderr_lines) > 40:
                        ws.stderr_lines = ws.stderr_lines[-40:]

        async def _read_stdout() -> None:
            assert proc.stdout is not None
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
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
                    params = msg.get("params", {}) or {}
                    if method == "session/request_permission" and ws.on_permission is not None:
                        await ws.on_permission(rid, params)
                    else:
                        await ws.send_json(
                            {
                                "jsonrpc": "2.0",
                                "id": rid,
                                "error": {"code": -32601, "message": f"Unsupported client method: {method}"},
                            }
                        )
                    continue

                method = msg.get("method", "")
                params = msg.get("params", {}) or {}
                if method == "session/update" and ws.on_update is not None:
                    await ws.on_update(params)

            ws = holder[0]
            if ws is not None:
                for fut in list(ws.pending.values()):
                    if not fut.done():
                        fut.set_exception(RuntimeError(f"{self.binary} acp exited prematurely"))

        reader_task = asyncio.create_task(_read_stdout())
        stderr_task = asyncio.create_task(_drain_stderr())
        warm = _WarmAcpSession(
            proc=proc,
            cwd=cwd.resolve(),
            acp_session_id="",
            reader_task=reader_task,
            stderr_task=stderr_task,
        )
        holder[0] = warm
        return warm

    async def _probe_acp_models(self) -> Tuple[List[ProviderModelOption], Optional[str], Dict[str, str]]:
        """Run short-lived `agy acp` (initialize -> session/new) to discover real models & configOptions."""
        warm: Optional[_WarmAcpSession] = None
        try:
            warm = await self._spawn_acp_process(Path.cwd())
            await warm.request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "paper-workbench", "version": "0.0.4"},
                },
                timeout=10.0,
            )
            sess_res = await warm.request("session/new", {"cwd": str(Path.cwd()), "mcpServers": []}, timeout=12.0)
            return _parse_acp_models_and_config(sess_res)
        except Exception:
            return [], None, {}
        finally:
            if warm is not None:
                await warm.close()

    async def close_session(self, session_id: str) -> None:
        if not session_id:
            return
        warm = self._warm_sessions.pop(session_id, None)
        if warm is not None:
            await warm.close()

    async def close_all_sessions(self) -> None:
        items = list(self._warm_sessions.values())
        self._warm_sessions.clear()
        for warm in items:
            await warm.close()

    async def _run_cli(self, args: Sequence[str], timeout: float = 8.0) -> tuple[int, str]:
        argv = resolve_command(self._binary_getter(), args)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            env=build_clean_env(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            raise
        if proc.returncode == 0 and "--json" in args:
            return 0, decode_process_output(out_b).strip()
        combined = (decode_process_output(out_b) + "\n" + decode_process_output(err_b)).strip()
        return int(proc.returncode or 0), combined

    async def probe(self, force_refresh: bool = False) -> ProviderInfo:
        now = time.monotonic()
        if not force_refresh and self._cached_info and (now - self._cached_info_ts) < self._cache_ttl:
            return self._cached_info

        binary = self._binary_getter()
        fallback_models = _gemini4_fallback_models()
        if not (shutil.which(binary) or Path(binary).exists()):
            info = ProviderInfo(
                id=self.provider_id,
                name=self.display_name,
                protocol=self.protocol,
                available=False,
                authenticated=False,
                status_message=f"未检测到 {binary} CLI（可在设置中指定路径）",
                models=fallback_models,
                default_model=fallback_models[0].id,
                supports_login=False,
                supports_quota=True,
            )
            self._cached_info = info
            self._cached_info_ts = now
            return info

        custom_dir = self._custom_app_data_dir()

        # Strictly trust `agy login --status` exit code (0 = signed in, non-zero = not signed in)
        authed = False
        status_detail = ""
        try:
            rc, status_out = await self._run_cli(["login", "--status"], timeout=6.0)
            authed = rc == 0
            status_detail = status_out.splitlines()[0].strip() if status_out else ""
        except Exception as exc:
            authed = False
            status_detail = str(exc)

        models: List[ProviderModelOption] = []
        if authed:
            try:
                models, eff_cfg_id, eff_map = await self._probe_acp_models()
                if eff_cfg_id:
                    self._effort_config_id = eff_cfg_id
                    self._effort_value_map = eff_map
            except Exception:
                models = []
        if not models:
            models = fallback_models

        default_model = next((m.id for m in models if m.is_default), models[0].id if models else "")
        if authed:
            status_msg = (
                f"已通过 agy CLI 登录（自定义目录: {custom_dir}）"
                if custom_dir
                else "已通过标准 agy CLI 登录（通过 agy acp 同步实时模型与配额）"
            )
        else:
            status_msg = "未登录 agy CLI，请点击「浏览器登录」或在终端运行: agy login"
            if status_detail and "not signed in" not in status_detail.lower():
                status_msg = f"{status_msg}（{status_detail[:100]}）"
        info = ProviderInfo(
            id=self.provider_id,
            name=self.display_name,
            protocol=self.protocol,
            available=True,
            authenticated=authed,
            status_message=status_msg,
            models=models,
            default_model=default_model,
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

        binary = self._binary_getter()
        if not (shutil.which(binary) or Path(binary).exists()):
            return ProviderQuota(provider_id=self.provider_id, supported=False, error="agy CLI 未安装")

        try:
            rc, out = await self._run_cli(["usage", "--json"], timeout=8.0)
            if rc != 0:
                quota = ProviderQuota(
                    provider_id=self.provider_id,
                    supported=True,
                    error="agy 配额查询失败，请检查登录及网络状态后刷新。",
                    fetched_at=datetime.now(timezone.utc).isoformat(),
                )
                self._cached_quota = quota
                self._cached_quota_ts = now
                return quota

            quota = _parse_agy_quota(json.loads(out), self.provider_id)
            self._cached_quota = quota
            self._cached_quota_ts = now
            return quota
        except (ValueError, TypeError, AttributeError, OSError, asyncio.TimeoutError) as exc:
            return ProviderQuota(
                provider_id=self.provider_id, supported=True,
                error="agy 查询配额超时，请重试。" if isinstance(exc, asyncio.TimeoutError)
                else "无法读取 agy 配额，请检查 CLI 版本和输出格式。",
                fetched_at=datetime.now(timezone.utc).isoformat(),
            )

    async def trigger_login(self) -> Dict[str, Any]:
        binary = self._binary_getter()
        if not (shutil.which(binary) or Path(binary).exists()):
            return {"ok": False, "message": f"未找到 {binary}"}
        try:
            argv = resolve_command(binary, ["login"])
            await asyncio.create_subprocess_exec(
                *argv,
                env=build_clean_env(),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            self._cached_info = None
            self._cached_info_ts = 0.0
            self._cached_quota = None
            return {
                "ok": True,
                "message": "已调用 `agy login` 拉起 Google 浏览器登录，完成授权后点击刷新即可生效。",
            }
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
        sid = self._active_sessions.get(turn_id)
        if proc and proc.stdin and sid:
            try:
                msg = {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": sid}}
                proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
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
        emit: EventCallback,
    ) -> ProviderTurnResult:
        cwd_res = cwd.resolve()
        warm: Optional[_WarmAcpSession] = None
        reused_warm_proc = False
        native_resumed = False

        if session_id:
            existing = self._warm_sessions.get(session_id)
            if (
                existing is not None
                and not existing.busy
                and existing.proc.returncode is None
                and existing.cwd == cwd_res
                and existing.acp_session_id
            ):
                warm = existing
                reused_warm_proc = True
                native_resumed = True
            elif existing is not None:
                self._warm_sessions.pop(session_id, None)
                await existing.close()

        if warm is None:
            warm = await self._spawn_acp_process(cwd_res)

        warm.busy = True
        self._active_procs[turn_id] = warm.proc

        final_chunks: List[str] = []
        last_activity = time.monotonic()
        turn_started = last_activity
        last_tool_status = ""
        steer_queue: asyncio.Queue[Tuple[str, List[Path]]] = asyncio.Queue()
        tool_meta: Dict[str, Tuple[float, str, str, str]] = {}
        tool_seq = 0

        def _touch_activity() -> None:
            nonlocal last_activity
            last_activity = time.monotonic()

        async def _handle_permission(rid: int, params: Dict[str, Any]) -> None:
            nonlocal last_tool_status
            _touch_activity()
            options = params.get("options", []) or []
            outcome_type, chosen, reason = select_acp_permission_decision(
                params,
                cwd=cwd_res,
                read_only=read_only,
            )
            tc = params.get("toolCall") or {}
            title = str(tc.get("title") or tc.get("kind") or "permission")
            call_id = str(tc.get("toolCallId") or tc.get("id") or f"acp_perm_{rid}")
            rel_file = extract_relative_tool_file(_extract_candidate_paths(tc), cwd_res)
            chosen_kind = ""
            for opt in options:
                if opt.get("optionId") == chosen:
                    chosen_kind = str(opt.get("kind") or "").lower()
                    break
            is_declined = (
                outcome_type != "selected"
                or not chosen
                or "reject" in chosen_kind
                or "deny" in chosen_kind
            )
            last_tool_status = f"permission:{title} -> {'declined' if is_declined else 'allowed'} ({reason})"
            await emit(
                "tool_call",
                {
                    "call_id": call_id,
                    "name": title,
                    "kind": "permission",
                    "detail": f"{title} ({reason})",
                    "file": rel_file,
                },
            )
            await emit(
                "tool_result",
                {
                    "call_id": call_id,
                    "name": title,
                    "kind": "permission",
                    "status": "declined" if is_declined else "done",
                    "detail": reason,
                    "file": rel_file,
                    "duration_ms": 0,
                },
            )
            if outcome_type == "selected" and chosen:
                await warm.send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "result": {"outcome": {"outcome": "selected", "optionId": chosen}},
                    }
                )
            else:
                await warm.send_json(
                    {"jsonrpc": "2.0", "id": rid, "result": {"outcome": {"outcome": "cancelled"}}}
                )

        async def _handle_update(params: Dict[str, Any]) -> None:
            nonlocal last_tool_status, tool_seq
            _touch_activity()
            update = params.get("update", {}) or {}
            utype = update.get("sessionUpdate") or update.get("type") or ""
            content = update.get("content", {}) or {}
            text = content.get("text", "") if isinstance(content, dict) else ""

            if utype in ("agent_message_chunk", "agent_message"):
                if text:
                    final_chunks.append(text)
                    await emit("message_delta", {"delta": text})
            elif utype in ("agent_thought_chunk", "agent_thought"):
                if text:
                    await emit("thought", {"delta": text})
            elif utype == "tool_call":
                tool_seq += 1
                call_id = str(
                    update.get("toolCallId") or update.get("callId") or update.get("id") or f"acp_tc_{tool_seq}"
                )
                tname = str(update.get("title") or update.get("kind") or "tool")
                tdetail = str(update.get("title") or "")[:160]
                rel_file = extract_relative_tool_file(_extract_candidate_paths(update), cwd_res)
                kind = classify_tool_kind(tname, tdetail, str(update.get("kind") or ""))
                tool_meta[call_id] = (time.monotonic(), tname, kind, rel_file)
                last_tool_status = f"{tname}: {tdetail}"
                await emit(
                    "tool_call",
                    {
                        "call_id": call_id,
                        "name": tname,
                        "kind": kind,
                        "detail": tdetail,
                        "file": rel_file,
                    },
                )
            elif utype == "tool_call_update":
                call_id = str(update.get("toolCallId") or update.get("callId") or update.get("id") or "")
                tstatus = str(update.get("status") or "updated")
                is_terminal = tstatus.lower() in (
                    "completed",
                    "done",
                    "ok",
                    "succeeded",
                    "success",
                    "error",
                    "failed",
                    "declined",
                    "cancelled",
                )
                meta = tool_meta.pop(call_id, None) if (call_id and is_terminal) else tool_meta.get(call_id)
                tname = str(update.get("title") or (meta[1] if meta else "tool"))
                rel_file = extract_relative_tool_file(_extract_candidate_paths(update), cwd_res) or (
                    meta[3] if meta else ""
                )
                kind = classify_tool_kind(tname, str(update.get("title") or ""), str(update.get("kind") or (meta[2] if meta else "")))
                duration_ms = int(round((time.monotonic() - meta[0]) * 1000)) if (meta and is_terminal) else None
                last_tool_status = f"{tname} [{tstatus}]"
                payload_out: Dict[str, Any] = {
                    "call_id": call_id,
                    "name": tname,
                    "kind": kind,
                    "status": tstatus,
                    "file": rel_file,
                }
                if update.get("title"):
                    payload_out["detail"] = str(update.get("title"))[:160]
                if duration_ms is not None:
                    payload_out["duration_ms"] = max(0, duration_ms)
                await emit("tool_result", payload_out)

        warm.on_activity = _touch_activity
        warm.on_permission = _handle_permission
        warm.on_update = _handle_update

        async def _await_with_watchdog(fut: asyncio.Future[Dict[str, Any]]) -> Dict[str, Any]:
            idle_lim = max(0.05, float(self.idle_timeout_sec))
            total_lim = max(idle_lim, float(self.total_timeout_sec))
            step = min(1.0, max(0.05, idle_lim / 4.0))
            while not fut.done():
                now = time.monotonic()
                if now - turn_started >= total_lim:
                    fut.cancel()
                    raise asyncio.TimeoutError(
                        f"Antigravity (agy acp) 单轮总执行时长超过上限（{total_lim:.0f} 秒）"
                    )
                idle_elapsed = now - last_activity
                if idle_elapsed >= idle_lim:
                    fut.cancel()
                    raise asyncio.TimeoutError(
                        f"Antigravity (agy acp) 空闲超时（连续 {idle_elapsed:.1f} 秒未收到任何流式事件，上限 {idle_lim:.0f} 秒）"
                    )
                wait_slice = min(step, max(0.02, idle_lim - idle_elapsed), max(0.02, total_lim - (now - turn_started)))
                try:
                    return await asyncio.wait_for(asyncio.shield(fut), timeout=wait_slice)
                except asyncio.TimeoutError:
                    continue
            return fut.result()

        keep_warm_after_turn = False
        try:
            if not reused_warm_proc:
                await warm.request(
                    "initialize",
                    {
                        "protocolVersion": 1,
                        "clientCapabilities": {},
                        "clientInfo": {"name": "paper-workbench", "version": "0.0.4"},
                    },
                    timeout=20.0,
                )

                sess_res: Optional[Dict[str, Any]] = None
                if provider_session_id:
                    try:
                        sess_res = await warm.request(
                            "session/resume",
                            {"sessionId": provider_session_id, "cwd": str(cwd_res), "mcpServers": []},
                            timeout=20.0,
                        )
                        native_resumed = True
                    except Exception:
                        sess_res = None
                        native_resumed = False

                if sess_res is None:
                    sess_res = await warm.request(
                        "session/new",
                        {"cwd": str(cwd_res), "mcpServers": []},
                        timeout=25.0,
                    )
                    native_resumed = False

                warm.acp_session_id = str(sess_res.get("sessionId") or provider_session_id or "")
                _, eff_cfg_id, eff_map = _parse_acp_models_and_config(sess_res)
                if eff_cfg_id:
                    warm.effort_config_id = eff_cfg_id
                    warm.effort_value_map = eff_map
                    self._effort_config_id = eff_cfg_id
                    self._effort_value_map = eff_map

            acp_session_id = warm.acp_session_id
            self._active_sessions[turn_id] = acp_session_id

            if model:
                try:
                    await warm.request(
                        "session/set_model",
                        {"sessionId": acp_session_id, "modelId": model},
                        timeout=10.0,
                    )
                except Exception:
                    pass

            eff_cfg_id = warm.effort_config_id or self._effort_config_id
            eff_map = warm.effort_value_map or self._effort_value_map
            if effort and effort.strip() and eff_cfg_id:
                matched_val = eff_map.get(effort.strip().lower())
                if matched_val:
                    try:
                        await warm.request(
                            "session/set_config_option",
                            {
                                "sessionId": acp_session_id,
                                "configId": eff_cfg_id,
                                "value": matched_val,
                            },
                            timeout=10.0,
                        )
                    except Exception:
                        pass

            async def _do_steer(steer_prompt: str, steer_imgs: Sequence[Path]) -> bool:
                if warm.proc.returncode is not None or not warm.proc.stdin or not acp_session_id:
                    return False
                await steer_queue.put((steer_prompt, list(steer_imgs)))
                _touch_activity()
                try:
                    await warm.send_json(
                        {
                            "jsonrpc": "2.0",
                            "method": "session/cancel",
                            "params": {"sessionId": acp_session_id},
                        }
                    )
                    return True
                except Exception:
                    return False

            self._active_steers[turn_id] = _do_steer

            effective_prompt = prompt if native_resumed else (fallback_prompt or prompt)
            current_blocks = _build_acp_prompt_blocks(effective_prompt, image_paths)
            stop_reason = "end_turn"

            while True:
                _rid, fut, payload = warm.create_request_future(
                    "session/prompt",
                    {"sessionId": acp_session_id, "prompt": current_blocks},
                )
                await warm.send_json(payload)
                _touch_activity()
                try:
                    prompt_res = await _await_with_watchdog(fut)
                    stop_reason = str(prompt_res.get("stopReason", "end_turn"))
                except Exception:
                    if not steer_queue.empty() and warm.proc.returncode is None:
                        stop_reason = "steered"
                    else:
                        raise

                if steer_queue.empty():
                    break

                steered_texts: List[str] = []
                steered_imgs: List[Path] = []
                while not steer_queue.empty():
                    st_text, st_imgs = steer_queue.get_nowait()
                    if st_text.strip():
                        steered_texts.append(st_text.strip())
                    steered_imgs.extend(st_imgs)
                if not steered_texts and not steered_imgs:
                    break
                if final_chunks and not final_chunks[-1].endswith("\n"):
                    final_chunks.append("\n\n")
                    await emit("message_delta", {"delta": "\n\n"})
                current_blocks = _build_acp_prompt_blocks("\n\n".join(steered_texts), steered_imgs)

            self._cached_quota_ts = 0.0
            # Keep warm process alive ONLY for read-only / non-staging sessions so temporary staging_dirs
            # are never file-locked on Windows during accept/reject/supersede cleanup.
            keep_warm_after_turn = bool(read_only and session_id and warm.proc.returncode is None)
            return ProviderTurnResult(
                ok=True,
                final_message="".join(final_chunks).strip(),
                session_id=acp_session_id,
                stop_reason=stop_reason,
                session_resumed=native_resumed,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            err_detail = _format_acp_exception(exc, last_tool_status, warm.stderr_lines)
            return ProviderTurnResult(ok=False, error=err_detail, stop_reason="error")
        finally:
            self._active_procs.pop(turn_id, None)
            self._active_sessions.pop(turn_id, None)
            self._active_steers.pop(turn_id, None)
            warm.on_activity = None
            warm.on_permission = None
            warm.on_update = None
            warm.busy = False
            if keep_warm_after_turn and session_id:
                self._warm_sessions[session_id] = warm
            else:
                if session_id and self._warm_sessions.get(session_id) is warm:
                    self._warm_sessions.pop(session_id, None)
                await warm.close()


def create_agy_adapter(
    binary_getter: Optional[Callable[[], str]] = None,
    app_data_dir_getter: Optional[Callable[[], str]] = None,
) -> AcpAdapter:
    return AcpAdapter(
        provider_id="agy",
        display_name="Antigravity (agy acp)",
        binary="agy",
        binary_getter=binary_getter,
        app_data_dir_getter=app_data_dir_getter,
    )

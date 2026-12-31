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
    inspect_acp_permission_options,
    is_path_inside_cwd,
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
    return [
        ProviderModelOption(
            id="Gemini 4 Neon",
            label="Gemini 4 Neon",
            description="旗舰 Gemini 推理模型（Pro/Ultra 付费计划）",
            is_default=True,
            default_effort="",
            supported_efforts=[],
            context_window=1000000,
        ),
        ProviderModelOption(
            id="Gemini 4 Carbon",
            label="Gemini 4 Carbon",
            description="前沿均衡写作与编码模型",
            default_effort="",
            supported_efforts=[],
            context_window=1000000,
        ),
        ProviderModelOption(
            id="Gemini 4 Hydrogen",
            label="Gemini 4 Hydrogen",
            description="轻量高速模型（全计划可用）",
            default_effort="",
            supported_efforts=[],
            context_window=1000000,
        ),
        ProviderModelOption(
            id="Orchestrator",
            label="Orchestrator",
            description="规划模型 + 高速执行模型协同",
            default_effort="",
            supported_efforts=[],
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


def _select_options(options: Any) -> List[Any]:
    flat: List[Any] = []
    if isinstance(options, list):
        for opt in options:
            if isinstance(opt, dict) and isinstance(opt.get("options"), list):
                flat.extend(opt["options"])
            else:
                flat.append(opt)
    return flat


def _fixed_effort(model: str) -> bool:
    return bool(re.search(r"(?:[-_]|\()(?:low|medium|high|xhigh)\)?$", model, re.I))


def _parse_acp_models_and_config(
    sess_res: Dict[str, Any],
) -> Tuple[List[ProviderModelOption], Optional[str], Dict[str, str]]:
    """Parse ACP `session/new` models.availableModels and thinking/effort configOptions."""
    config_options = sess_res.get("configOptions") or []
    effort_cfg_id: Optional[str] = None
    effort_value_map: Dict[str, str] = {}
    discovered_efforts: List[ReasoningEffortOption] = []
    discovered_default_effort = ""
    model_cfg: Dict[str, Any] = {}

    if isinstance(config_options, list):
        for cfg in config_options:
            if not isinstance(cfg, dict):
                continue
            cid = str(cfg.get("id") or cfg.get("configId") or "").strip()
            cat = str(cfg.get("category") or "").strip().lower()
            cname = str(cfg.get("name") or "").strip().lower()
            if cat == "model" or cid.lower() == "model":
                model_cfg = cfg
                continue
            if discovered_efforts:
                continue
            combined = f"{cid.lower()} {cat} {cname}"
            if not cid or not any(tok in combined for tok in ("effort", "thinking", "reasoning", "thought")):
                continue
            raw_opts = _select_options(cfg.get("options"))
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

    models_obj = sess_res.get("models") or {}
    raw_models = models_obj.get("availableModels") if isinstance(models_obj, dict) else []
    current_model_id = str(models_obj.get("currentModelId") or "").strip() if isinstance(models_obj, dict) else ""

    if not raw_models and model_cfg:
        raw_models = _select_options(model_cfg.get("options"))
        current_model_id = str(model_cfg.get("currentValue") or "")

    models: List[ProviderModelOption] = []
    if isinstance(raw_models, list):
        has_variants = any(
            isinstance(m, dict) and _fixed_effort(str(m.get("modelId") or "")) for m in raw_models
        )
        for idx, item in enumerate(raw_models):
            if not isinstance(item, dict):
                continue
            mid = str(item.get("modelId") or item.get("value") or item.get("id") or "").strip()
            if not mid:
                continue
            label = str(item.get("name") or item.get("displayName") or item.get("label") or mid).strip()
            desc = str(item.get("description") or "").strip()
            # When a server lists concrete model+tier IDs its thought_level
            # belongs to the current model only (other families may lack it).
            fixed = has_variants or _fixed_effort(mid) or _fixed_effort(label)
            efforts = [] if fixed else list(discovered_efforts)
            def_eff = discovered_default_effort if efforts else ""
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
            paths.extend(command_paths(s))
            if _PARENT_ESCAPE_RE.search(s):
                for tok in re.split(r"[\s\"'`]+", s):
                    if ".." in tok:
                        paths.append(tok)

    _walk_value(tool_call.get("rawInput"))
    _walk_value(tool_call.get("title"), "title")
    _walk_value(tool_call.get("command"), "command")
    return paths


def _extract_acp_model_config_id(sess_res: Dict[str, Any]) -> Optional[str]:
    """Return ACP session configOption ID for model selection when advertised (T3 Code Antigravity alignment)."""
    config_options = sess_res.get("configOptions") or []
    if not isinstance(config_options, list):
        return None
    for cfg in config_options:
        if not isinstance(cfg, dict):
            continue
        cid = str(cfg.get("id") or cfg.get("configId") or "").strip()
        cat = str(cfg.get("category") or "").strip().lower()
        if cid and (cat == "model" or cid.lower() == "model"):
            return cid
    return None


def _extract_acp_usage_snapshot(
    payload: Dict[str, Any],
) -> Optional[Tuple[int, int, Optional[int], int]]:
    """Extract (turn_input_tokens, turn_output_tokens, context_used_tokens, context_window).

    Strictly separates two distinct ACP telemetry concepts (aligned with T3 Code):
    1. ``context_used_tokens`` / ``context_window``: real-time context window occupancy from
       ``usage_update`` (``used`` / ``size``). Never populated from cumulative turn billing.
    2. ``turn_input_tokens`` / ``turn_output_tokens``: cumulative per-turn usage from
       ``_meta.antigravity.turnUsage`` or ``usage`` (``inputTokens + cachedReadTokens``, ``outputTokens``).
    """
    if not isinstance(payload, dict):
        return None

    def _int_val(obj: Dict[str, Any], *keys: str, allow_zero: bool = False) -> Optional[int]:
        for k in keys:
            raw = obj.get(k)
            if raw is None or isinstance(raw, bool):
                continue
            try:
                v = int(raw)
                if v > 0 or (allow_zero and v == 0):
                    return v
            except (TypeError, ValueError):
                continue
        return None

    meta = payload.get("_meta") if isinstance(payload.get("_meta"), dict) else {}
    ag_meta = meta.get("antigravity") if isinstance(meta.get("antigravity"), dict) else {}
    turn_usage_sources: List[Dict[str, Any]] = []
    for cand in (
        ag_meta.get("turnUsage"),
        ag_meta.get("usage"),
        meta.get("turnUsage"),
        meta.get("usage"),
        payload.get("turnUsage"),
        payload.get("usage"),
    ):
        if isinstance(cand, dict):
            turn_usage_sources.append(cand)

    in_tokens = 0
    cached_read = 0
    out_tokens = 0
    for src in turn_usage_sources:
        if not in_tokens:
            in_tokens = _int_val(src, "inputTokens", "input_tokens", "promptTokens", "prompt_tokens") or 0
        if not cached_read:
            cached_read = (
                _int_val(src, "cachedReadTokens", "cached_read_tokens", "cachedInputTokens", "cached_input_tokens")
                or 0
            )
        if not out_tokens:
            out_tokens = _int_val(src, "outputTokens", "output_tokens", "completionTokens", "completion_tokens") or 0

    turn_in = (in_tokens + cached_read) if (in_tokens or cached_read) else 0

    # Real-time context window occupancy comes strictly from ACP `usage_update` (`used` / `size`),
    # never from cumulative turn billing `inputTokens` / `totalTokens`.
    context_used: Optional[int] = None
    utype = str(payload.get("sessionUpdate") or payload.get("type") or "")
    if utype == "usage_update" or any(k in payload for k in ("used", "usedTokens", "used_tokens")):
        context_used = _int_val(payload, "used", "usedTokens", "used_tokens", allow_zero=True)

    ctx_window = 0
    for src in (payload, *turn_usage_sources):
        if not ctx_window:
            ctx_window = _int_val(src, "size", "maxTokens", "max_tokens", "contextWindow", "context_window") or 0

    if not turn_in and not out_tokens and context_used is None and not ctx_window:
        return None
    return turn_in, out_tokens, context_used, ctx_window


def _is_path_inside_cwd(raw_path: str, cwd: Path) -> bool:
    """Verify raw_path stays strictly inside cwd (staging_dir) after normalizing URI & leading-slash Windows paths."""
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
_MUTATING_ACP_KEYWORDS = (
    "write",
    "edit",
    "patch",
    "modify",
    "create",
    "delete",
    "remove",
    "move",
    "rename",
    "replace",
    "apply",
    "save",
    "rm ",
)
_SAFE_PATHLESS_ACP_KINDS = {"read", "search", "list", "grep", "inspect", "view"}
_SAFE_READONLY_TITLE_VERBS = (
    "read",
    "view",
    "open",
    "cat",
    "list",
    "ls",
    "find",
    "glob",
    "grep",
    "search",
    "inspect",
    "file",
)
_SAFE_PATHED_ACP_KINDS = {"read", "write", "edit", "patch", "modify", "create", "search", "list", "grep", "file"}


def _has_command_or_network_field(tool_call: Dict[str, Any]) -> bool:
    raw_input = tool_call.get("rawInput")
    return bool(tool_call.get("command")) or (
        isinstance(raw_input, dict)
        and any(
            (k.lower() in ("command", "commandline", "command_line", "cmd", "script", "shell", "url"))
            or (
                k.lower() == "uri"
                and isinstance(v, str)
                and v.strip().lower().startswith(("http://", "https://", "ws://", "wss://"))
            )
            for k, v in raw_input.items()
        )
    )


def _strip_agy_run_prefix(title: str) -> str:
    return re.sub(r"^(?:running|run)\s+", "", (title or "").strip().lower()).strip()


def _is_acp_pure_readonly_request(tool_call: Dict[str, Any]) -> bool:
    """True ONLY for pure read/search/list/grep/inspect/view operations with zero mutation/exec/network signals."""
    if not isinstance(tool_call, dict):
        return False
    if _has_command_or_network_field(tool_call):
        return False
    tc_kind = str(tool_call.get("kind") or "").strip().lower()
    tc_title_clean = _strip_agy_run_prefix(str(tool_call.get("title") or ""))
    for tok in (*_DANGEROUS_ACP_KEYWORDS, *_MUTATING_ACP_KEYWORDS):
        if tok in tc_kind:
            return False
        if tok != "run" and tok in tc_title_clean:
            return False
    if tc_kind in _SAFE_PATHLESS_ACP_KINDS:
        return True
    if tc_kind in ("", "other") and tc_title_clean:
        first_tok = re.split(r"[\s:/_.-]+", tc_title_clean, maxsplit=1)[0]
        if first_tok in _SAFE_READONLY_TITLE_VERBS and not any(
            tok in tc_title_clean for tok in _MUTATING_ACP_KEYWORDS
        ):
            return True
    return False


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


def _extract_acp_command(tool_call: Dict[str, Any]) -> Any:
    raw_in = tool_call.get("rawInput")
    if isinstance(raw_in, dict):
        for ck in ("CommandLine", "command_line", "commandLine", "command", "cmd", "script"):
            val = raw_in.get(ck)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, list) and val:
                return val
    cmd = tool_call.get("command")
    if isinstance(cmd, str) and cmd.strip():
        return cmd.strip()
    if isinstance(cmd, list):
        return cmd
    return ""


def _classify_acp_capability(tool_call: Dict[str, Any]) -> PermissionCapability:
    tc_kind = str(tool_call.get("kind") or "").strip().lower()
    tc_title_clean = _strip_agy_run_prefix(str(tool_call.get("title") or ""))
    raw_input = tool_call.get("rawInput")
    cmd_str = _extract_acp_command(tool_call)

    is_net = (
        any(tok in tc_kind for tok in ("network", "fetch", "http", "https", "web", "browser"))
        or any(tok in tc_title_clean for tok in ("http://", "https://", "curl", "wget", "fetch", "web", "browser"))
        or (
            isinstance(raw_input, dict)
            and any(
                k.lower() == "url"
                or (
                    k.lower() == "uri"
                    and isinstance(v, str)
                    and v.strip().lower().startswith(("http://", "https://", "ws://", "wss://"))
                )
                for k, v in raw_input.items()
            )
        )
    )
    if is_net:
        return "network"

    is_exec = (
        bool(cmd_str)
        or any(tok in tc_kind for tok in ("shell", "terminal", "bash", "powershell", "pwsh", "cmd", "exec", "execute", "command"))
        or any(tok in tc_title_clean for tok in ("shell", "terminal", "bash", "powershell", "pwsh", "cmd", "exec"))
    )
    if is_exec:
        return "execute"

    if _is_acp_pure_readonly_request(tool_call):
        return "read"

    if any(tok in tc_kind for tok in (*_MUTATING_ACP_KEYWORDS, "file")) or any(
        tok in tc_title_clean for tok in _MUTATING_ACP_KEYWORDS
    ):
        return "edit"

    return "other"


def _normalize_acp_permission_request(
    params: Dict[str, Any],
    *,
    cwd: Path,
    read_only: bool,
    workspace_id: str = "",
    session_id: str = "",
    turn_id: str = "",
    provider: str = "agy",
    permission_mode: str = "strict-auto",
) -> Tuple[NormalizedPermissionRequest, Any]:
    options = params.get("options", []) or []
    tool_call = params.get("toolCall", {}) or {}
    opt_info = inspect_acp_permission_options(options)
    capability = _classify_acp_capability(tool_call)
    tc_kind = str(tool_call.get("kind") or "").strip().lower()
    raw_title = str(tool_call.get("title") or tc_kind or "permission")
    raw_tool_name = str(tool_call.get("name") or tool_call.get("toolName") or tc_kind or raw_title).strip()
    cand_paths = tuple(_extract_candidate_paths(tool_call))
    target_paths = canonicalize_target_paths(cand_paths, cwd)
    cmd_str, cmd_argv = parse_command_tokens(_extract_acp_command(tool_call))
    raw_input = tool_call.get("rawInput")
    rel_file = extract_relative_tool_file(cand_paths, cwd)

    if cmd_str:
        full_detail = cmd_str
    elif target_paths:
        full_detail = "\n".join(target_paths)
    elif raw_input is not None:
        try:
            full_detail = json.dumps(raw_input, ensure_ascii=False, indent=2)
        except Exception:
            full_detail = str(raw_input)
    else:
        full_detail = raw_title

    req = NormalizedPermissionRequest(
        workspace_id=workspace_id,
        session_id=session_id,
        turn_id=turn_id,
        provider=provider,
        permission_mode=permission_mode,
        read_only=read_only,
        capability=capability,
        tool_name=raw_tool_name,
        cwd=cwd.resolve(),
        raw_paths=cand_paths,
        target_paths=target_paths,
        command=cmd_str,
        command_argv=cmd_argv,
        raw_params_fingerprint=fingerprint_raw_params(
            {k: v for k, v in tool_call.items() if k not in ("toolCallId", "status")}
        ),
        pathless_safe_search=(tc_kind in _SAFE_PATHLESS_ACP_KINDS),
        has_unsafe_pathless_input=_has_unsafe_pathless_input(raw_input),
        supported_decisions=opt_info.supported_decisions,
        only_permanent_allow=opt_info.only_permanent_allow,
        display_detail=full_detail,
        display_file=rel_file or (target_paths[0] if target_paths else ""),
    )
    return req, opt_info


def select_acp_permission_decision(
    params: Dict[str, Any],
    *,
    cwd: Path,
    read_only: bool,
    orig_root_dir: Optional[Path] = None,
    home_dir: Optional[Path] = None,
) -> Tuple[str, Optional[str], str]:
    """Choose a hardened non-interactive ACP permission response: (outcome_type, option_id, reason)."""
    norm_req, opt_info = _normalize_acp_permission_request(
        params,
        cwd=cwd,
        read_only=read_only,
        permission_mode="strict-auto",
    )
    ev = evaluate_permission(norm_req, orig_root_dir=orig_root_dir, home_dir=home_dir)
    if ev.disposition == "allow" and opt_info.allow_once_id:
        return "selected", opt_info.allow_once_id, ev.reason
    if opt_info.reject_id:
        return "selected", opt_info.reject_id, ev.reason
    return "cancelled", None, ev.reason


@dataclass
class _WarmAcpSession:
    proc: asyncio.subprocess.Process
    process_cwd: Path
    rpc_cwd: Path
    acp_session_id: str
    reader_task: asyncio.Task[Any]
    stderr_task: asyncio.Task[Any]
    pending: Dict[int, asyncio.Future[Dict[str, Any]]] = field(default_factory=dict)
    stderr_lines: List[str] = field(default_factory=list)
    req_seq: int = 0
    initialized: bool = False
    fixed_effort_models: set[str] = field(default_factory=set)
    model_config_id: Optional[str] = None
    effort_config_id: Optional[str] = None
    effort_value_map: Dict[str, str] = field(default_factory=dict)
    busy: bool = False
    last_used_at: float = field(default_factory=time.monotonic)
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Per-turn dynamically attached handlers
    on_update: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None
    on_permission: Optional[Callable[[int, Dict[str, Any]], Awaitable[None]]] = None
    on_activity: Optional[Callable[[], None]] = None
    on_eof: Optional[Callable[[Exception], None]] = None

    async def send_json(self, obj: Dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        async with self.write_lock:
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


class AcpAdapter(ProviderAdapter):
    """Generic ACP stdio JSON-RPC 2.0 adapter supporting `agy acp` with warm sessions, steer, and T3-aligned watchdog."""

    supports_native_resume: bool = True
    # Aligned with T3 Code's Antigravity ACP flavor: 15m idle when no tools are running,
    # 30m hold while background/running tools are active, and no arbitrary total turn cap.
    idle_timeout_sec: Optional[float] = 900.0
    active_tool_timeout_sec: Optional[float] = 1800.0
    total_timeout_sec: Optional[float] = None
    warm_idle_ttl_sec: float = 900.0
    max_warm_sessions: int = 4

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
        self._user_cancelled_turns: set[str] = set()
        self._warm_sessions: Dict[str, _WarmAcpSession] = {}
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

    async def _evict_stale_warm_sessions(self) -> None:
        now = time.monotonic()
        stale_keys = [
            sid
            for sid, ws in list(self._warm_sessions.items())
            if not ws.busy and (ws.proc.returncode is not None or (now - ws.last_used_at) > self.warm_idle_ttl_sec)
        ]
        for sid in stale_keys:
            ws = self._warm_sessions.pop(sid, None)
            if ws is not None:
                await ws.close()
        idle_items = sorted(
            [(sid, ws) for sid, ws in self._warm_sessions.items() if not ws.busy],
            key=lambda item: item[1].last_used_at,
        )
        while len(idle_items) > self.max_warm_sessions:
            sid, ws = idle_items.pop(0)
            self._warm_sessions.pop(sid, None)
            await ws.close()

    async def _spawn_acp_process(self, process_cwd: Path) -> _WarmAcpSession:
        custom_dir = self._custom_app_data_dir()
        acp_args = ["acp", "--app-data-dir", custom_dir] if custom_dir else ["acp"]
        argv = resolve_command(self._binary_getter(), acp_args)
        os_cwd = process_cwd.resolve()
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(os_cwd),
            env=build_clean_env(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

        holder: List[Optional[_WarmAcpSession]] = [None]
        perm_tasks: set[asyncio.Task[Any]] = set()

        async def _drain_stderr() -> None:
            assert proc.stderr is not None
            try:
                async for line in iter_stream_lines(proc.stderr):
                    t = decode_process_output(line).strip()
                    ws = holder[0]
                    if t and ws is not None:
                        ws.stderr_lines.append(t)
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
                        params = msg.get("params", {}) or {}
                        if method == "session/request_permission" and ws.on_permission is not None:
                            handler = ws.on_permission

                            async def _run_perm(
                                _h: Callable[[int, Dict[str, Any]], Awaitable[None]] = handler,
                                _rid: int = rid,
                                _params: Dict[str, Any] = params,
                            ) -> None:
                                try:
                                    await _h(_rid, _params)
                                except asyncio.CancelledError:
                                    raise
                                except Exception:
                                    try:
                                        await ws.send_json(
                                            {
                                                "jsonrpc": "2.0",
                                                "id": _rid,
                                                "result": {"outcome": {"outcome": "cancelled"}},
                                            }
                                        )
                                    except Exception:
                                        pass

                            t = asyncio.create_task(_run_perm())
                            perm_tasks.add(t)
                            t.add_done_callback(perm_tasks.discard)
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
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                reader_exc = exc
            finally:
                for t in list(perm_tasks):
                    if not t.done():
                        t.cancel()
                perm_tasks.clear()
                ws = holder[0]
                if ws is not None:
                    err_msg = (
                        f"{self.binary} acp stdout stream error: {reader_exc}"
                        if reader_exc is not None
                        else f"{self.binary} acp exited prematurely"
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
        warm = _WarmAcpSession(
            proc=proc,
            process_cwd=os_cwd,
            rpc_cwd=os_cwd,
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
                    "clientCapabilities": {
                        "fs": {"readTextFile": False, "writeTextFile": False},
                        "terminal": False,
                    },
                    "clientInfo": {"name": "paper-workbench", "title": "Paper Workbench", "version": get_current_version()},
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
                models, _, _ = await self._probe_acp_models()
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
        self._user_cancelled_turns.add(turn_id)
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
        process_cwd: Optional[Path] = None,
        orig_root_dir: Optional[Path] = None,
        workspace_id: str = "",
        permission_mode: str = "workspace-auto",
        request_permission: Optional[PermissionRequestCallback] = None,
        emit: EventCallback,
    ) -> ProviderTurnResult:
        await self._evict_stale_warm_sessions()
        cwd_res = cwd.resolve()
        os_cwd = (process_cwd or cwd_res).resolve()
        warm: Optional[_WarmAcpSession] = None
        reused_warm_proc = False
        reused_same_session = False
        native_resumed = False

        if session_id:
            existing = self._warm_sessions.get(session_id)
            if (
                existing is not None
                and not existing.busy
                and existing.proc.returncode is None
                and existing.process_cwd == os_cwd
            ):
                warm = existing
                reused_warm_proc = True
            elif existing is not None:
                self._warm_sessions.pop(session_id, None)
                await existing.close()

        if warm is None:
            warm = await self._spawn_acp_process(os_cwd)

        warm.busy = True
        self._active_procs[turn_id] = warm.proc

        final_chunks: List[str] = []
        budget = ExecutionBudgetTracker()
        recovery = PermissionRecovery()
        last_tool_status = ""
        steer_queue: asyncio.Queue[Tuple[str, List[Path]]] = asyncio.Queue()
        tool_meta: Dict[str, Tuple[float, str, str, str]] = {}
        tool_seq = 0
        reported_in_tokens = 0
        reported_out_tokens = 0
        reported_context_used: Optional[int] = None
        reported_context_window = 0

        def _touch_activity() -> None:
            budget.touch_activity()

        async def _emit_usage_snapshot() -> None:
            payload_u: Dict[str, Any] = {
                "provider_id": self.provider_id,
                "input_tokens": reported_in_tokens,
                "output_tokens": reported_out_tokens,
                "context_window": reported_context_window,
            }
            if reported_context_used is not None:
                payload_u["context_used_tokens"] = reported_context_used
            await emit("usage_updated", payload_u)

        async def _maybe_emit_usage(payload: Dict[str, Any]) -> None:
            nonlocal reported_in_tokens, reported_out_tokens, reported_context_used, reported_context_window
            snap = _extract_acp_usage_snapshot(payload)
            if snap is None:
                return
            in_t, out_t, ctx_used, ctx_w = snap
            if in_t:
                reported_in_tokens = max(reported_in_tokens, in_t)
            if out_t:
                reported_out_tokens = max(reported_out_tokens, out_t)
            if ctx_used is not None:
                # Overwrite with latest real-time context window occupancy (can shrink after compaction)
                reported_context_used = max(0, ctx_used)
            if ctx_w:
                reported_context_window = ctx_w
            if reported_in_tokens or reported_out_tokens or reported_context_used is not None:
                await _emit_usage_snapshot()

        async def _handle_permission(rid: int, params: Dict[str, Any]) -> None:
            nonlocal last_tool_status
            _touch_activity()
            norm_req, opt_info = _normalize_acp_permission_request(
                params,
                cwd=cwd_res,
                read_only=read_only,
                workspace_id=workspace_id,
                session_id=session_id or "",
                turn_id=turn_id,
                provider=self.provider_id,
                permission_mode=permission_mode,
            )
            ev = evaluate_permission(norm_req, orig_root_dir=orig_root_dir)
            tc = params.get("toolCall") or {}
            raw_title = str(tc.get("title") or tc.get("kind") or "permission")
            call_id = str(tc.get("toolCallId") or tc.get("id") or f"acp_perm_{rid}")
            rel_file = extract_relative_tool_file(norm_req.raw_paths, cwd_res)
            title, _ = clean_tool_display(raw_title, "", rel_file, cwd_res)

            reason = ev.reason
            outcome_type = "cancelled"
            chosen: Optional[str] = None
            is_declined = True
            user_interacted = False
            wait_ms = 0

            if ev.disposition == "allow" and opt_info.allow_once_id:
                outcome_type = "selected"
                chosen = opt_info.allow_once_id
                is_declined = False
            elif ev.disposition == "ask" and request_permission is not None and opt_info.allow_once_id:
                user_interacted = True
                decision, wait_ms = await budget.wait_for_approval(
                    request_permission(norm_req, reason), call_id, tool_meta
                )

                # Strict P1-1 anti-escalation: NEVER fall back to allow_always!
                if decision in ("allow_once", "allow_session") and opt_info.allow_once_id:
                    outcome_type = "selected"
                    chosen = opt_info.allow_once_id
                    is_declined = False
                    reason = f"approved by user ({decision})"
                else:
                    outcome_type = "selected" if opt_info.reject_id else "cancelled"
                    chosen = opt_info.reject_id
                    is_declined = True
                    if decision == "cancelled":
                        outcome_type = "cancelled"
                    reason = permission_denial_reason(decision)
            else:
                outcome_type = "selected" if opt_info.reject_id else "cancelled"
                chosen = opt_info.reject_id
                is_declined = True

            if is_declined:
                recovery.declined(
                    ev.code,
                    current_text_len=sum(len(c) for c in final_chunks),
                    reason=redact_sensitive_text(reason)[0],
                )
            safe_reason, _ = redact_sensitive_text(reason)
            last_tool_status = f"permission:{title} -> {'declined' if is_declined else 'allowed'} ({safe_reason})"

            # Avoid duplicate permission rows when an already-tracked toolCall is auto-allowed
            should_emit_perm_row = is_declined or user_interacted or (call_id not in tool_meta)
            perm_call_id = f"{call_id}:perm" if call_id in tool_meta else call_id
            if is_declined:
                tool_meta.pop(call_id, None)
            if should_emit_perm_row:
                await emit(
                    "tool_call",
                    {
                        "call_id": perm_call_id,
                        "name": title,
                        "kind": "permission",
                        "detail": safe_reason if (is_declined or user_interacted) else f"{title} ({safe_reason})",
                        "file": rel_file,
                    },
                )
                await emit(
                    "tool_result",
                    {
                        "call_id": perm_call_id,
                        "name": title,
                        "kind": "permission",
                        "status": "declined" if is_declined else "done",
                        "detail": safe_reason,
                        "file": rel_file,
                        "duration_ms": wait_ms,
                    },
                )
            if outcome_type == "selected" and chosen:
                resp_result: Dict[str, Any] = {
                    "outcome": {"outcome": "selected", "optionId": chosen},
                }
            else:
                resp_result = {"outcome": {"outcome": "cancelled"}}
            if is_declined and ev.code in ("hard_redline_orig_root", "stale_staging_path"):
                resp_result["_meta"] = {"reason": reason}
            await warm.send_json({"jsonrpc": "2.0", "id": rid, "result": resp_result})

        async def _handle_update(params: Dict[str, Any]) -> None:
            nonlocal last_tool_status, tool_seq, reported_context_used
            _touch_activity()
            update = params.get("update", {}) or {}
            utype = update.get("sessionUpdate") or update.get("type") or ""
            content = update.get("content", {}) or {}
            text = content.get("text", "") if isinstance(content, dict) else ""

            if utype == "usage_update":
                await _maybe_emit_usage(update)
                return

            if utype == "compaction_update":
                cstatus = str(update.get("status") or "").strip().lower()
                if cstatus == "completed":
                    reported_context_used = 0
                    await _emit_usage_snapshot()
                return

            if isinstance(update.get("_meta"), dict):
                await _maybe_emit_usage(update)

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
                raw_name = str(update.get("title") or update.get("kind") or "tool")
                raw_detail = redact_sensitive_text(str(update.get("title") or ""))[0][:160]
                rel_file = extract_relative_tool_file(_extract_candidate_paths(update), cwd_res)
                tname, tdetail = clean_tool_display(raw_name, raw_detail, rel_file, cwd_res)
                kind = classify_tool_kind(tname, raw_detail, str(update.get("kind") or ""))
                tool_meta[call_id] = (time.monotonic(), tname, kind, rel_file)
                last_tool_status = f"{tname}: {tdetail or rel_file}"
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
                exit_code = extract_tool_exit_code(update)
                raw_kind = str(update.get("kind") or "")
                if (
                    tstatus.lower() == "completed"
                    and raw_kind.lower() == "execute"
                    and exit_code is not None
                    and exit_code != 0
                ):
                    tstatus = "failed"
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
                    "canceled",
                )
                is_error = tstatus.lower() in ("error", "failed", "declined", "cancelled", "canceled")
                if is_terminal:
                    recovery.record_tool_outcome(tstatus)
                meta = tool_meta.pop(call_id, None) if (call_id and is_terminal) else tool_meta.get(call_id)
                raw_name = str(update.get("title") or (meta[1] if meta else "tool"))
                rel_file = extract_relative_tool_file(_extract_candidate_paths(update), cwd_res) or (
                    meta[3] if meta else ""
                )
                tname, tdetail = clean_tool_display(raw_name, str(update.get("title") or ""), rel_file, cwd_res)
                kind = classify_tool_kind(tname, raw_name, raw_kind or (meta[2] if meta else ""))
                if call_id and not is_terminal and call_id not in tool_meta:
                    tool_meta[call_id] = (time.monotonic(), tname, kind, rel_file)
                failure_detail = extract_tool_failure_detail(update) if is_error else ""
                if failure_detail:
                    tdetail = failure_detail
                duration_ms = int(round((time.monotonic() - meta[0]) * 1000)) if (meta and is_terminal) else None
                last_tool_status = (
                    f"{tname} [{tstatus}]: {failure_detail[:120]}" if failure_detail else f"{tname} [{tstatus}]"
                )
                payload_out: Dict[str, Any] = {
                    "call_id": call_id,
                    "name": tname,
                    "kind": kind,
                    "status": tstatus,
                    "file": rel_file,
                }
                if tdetail:
                    payload_out["detail"] = tdetail
                if duration_ms is not None:
                    payload_out["duration_ms"] = max(0, duration_ms)
                await emit("tool_result", payload_out)

        warm.on_activity = _touch_activity
        warm.on_permission = _handle_permission
        warm.on_update = _handle_update

        async def _await_with_watchdog(fut: asyncio.Future[Dict[str, Any]]) -> Dict[str, Any]:
            idle_lim = max(0.05, float(self.idle_timeout_sec)) if self.idle_timeout_sec is not None else None
            tool_lim = (
                max(0.05, float(self.active_tool_timeout_sec))
                if self.active_tool_timeout_sec is not None
                else None
            )
            total_lim = max(0.05, float(self.total_timeout_sec)) if self.total_timeout_sec is not None else None
            limits = [lim for lim in (idle_lim, tool_lim, total_lim) if lim is not None]
            step = min(1.0, max(0.05, min(limits) / 4.0)) if limits else 1.0
            while not fut.done():
                if budget.is_waiting:
                    try:
                        return await asyncio.wait_for(asyncio.shield(fut), timeout=step)
                    except asyncio.TimeoutError:
                        continue
                active_elapsed = budget.active_elapsed_sec()
                if total_lim is not None and active_elapsed >= total_lim:
                    fut.cancel()
                    raise asyncio.TimeoutError(
                        f"Antigravity (agy acp) 单轮有效执行时长超过上限（{total_lim:.0f} 秒）"
                    )
                has_active_tools = bool(tool_meta)
                eff_idle_lim = tool_lim if has_active_tools else idle_lim
                idle_elapsed = budget.idle_elapsed_sec()
                if eff_idle_lim is not None and idle_elapsed >= eff_idle_lim:
                    fut.cancel()
                    if has_active_tools:
                        active_names = ", ".join(m[1] for m in list(tool_meta.values())[:3])
                        raise asyncio.TimeoutError(
                            f"Antigravity (agy acp) 运行中工具（{active_names}）连续 {idle_elapsed:.1f} 秒无事件，"
                            f"超过活跃工具等待上限（{eff_idle_lim:.0f} 秒）"
                        )
                    raise asyncio.TimeoutError(
                        f"Antigravity (agy acp) 空闲超时（连续 {idle_elapsed:.1f} 秒未收到任何流式事件，上限 {eff_idle_lim:.0f} 秒）"
                    )
                wait_candidates = [step]
                if eff_idle_lim is not None:
                    wait_candidates.append(max(0.02, eff_idle_lim - idle_elapsed))
                if total_lim is not None:
                    wait_candidates.append(max(0.02, total_lim - active_elapsed))
                wait_slice = min(wait_candidates)
                try:
                    return await asyncio.wait_for(asyncio.shield(fut), timeout=wait_slice)
                except asyncio.TimeoutError:
                    continue
            return fut.result()

        keep_warm_after_turn = False
        try:
            if not warm.initialized:
                await warm.request(
                    "initialize",
                    {
                        "protocolVersion": 1,
                        "clientCapabilities": {
                            "fs": {"readTextFile": False, "writeTextFile": False},
                            "terminal": False,
                        },
                        "clientInfo": {"name": "paper-workbench", "title": "Paper Workbench", "version": get_current_version()},
                    },
                    timeout=20.0,
                )
                warm.initialized = True

            if reused_warm_proc and warm.acp_session_id and warm.rpc_cwd == cwd_res:
                reused_same_session = True
                native_resumed = True
            else:
                sess_res: Optional[Dict[str, Any]] = None
                resume_target = warm.acp_session_id or provider_session_id or ""
                if reused_warm_proc and warm.acp_session_id and warm.rpc_cwd != cwd_res:
                    try:
                        await warm.request(
                            "session/close",
                            {"sessionId": warm.acp_session_id},
                            timeout=5.0,
                        )
                    except Exception:
                        pass
                if resume_target:
                    try:
                        sess_res = await warm.request(
                            "session/resume",
                            {"sessionId": resume_target, "cwd": str(cwd_res), "mcpServers": []},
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

                warm.acp_session_id = str(sess_res.get("sessionId") or resume_target or "")
                warm.rpc_cwd = cwd_res
                warm.model_config_id = _extract_acp_model_config_id(sess_res)
                models, warm.effort_config_id, warm.effort_value_map = _parse_acp_models_and_config(sess_res)
                warm.fixed_effort_models = {m.id for m in models if _fixed_effort(m.label)}

            acp_session_id = warm.acp_session_id
            self._active_sessions[turn_id] = acp_session_id

            if model:
                if warm.model_config_id:
                    updated = await warm.request(
                        "session/set_config_option",
                        {"sessionId": acp_session_id, "configId": warm.model_config_id, "value": model},
                        timeout=10.0,
                    )
                else:
                    updated = await warm.request(
                        "session/set_model", {"sessionId": acp_session_id, "modelId": model}, timeout=10.0,
                    )
                if isinstance(updated, dict) and isinstance(updated.get("configOptions"), list):
                    _, warm.effort_config_id, warm.effort_value_map = _parse_acp_models_and_config(updated)

            if effort and warm.effort_config_id and not (_fixed_effort(model) or model in warm.fixed_effort_models):
                matched_val = warm.effort_value_map.get(effort.strip().lower())
                if not matched_val:
                    raise ValueError("当前模型不支持所选推理强度，请刷新模型列表。")
                await warm.request(
                    "session/set_config_option",
                    {"sessionId": acp_session_id, "configId": warm.effort_config_id, "value": matched_val},
                    timeout=10.0,
                )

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
                    await _maybe_emit_usage(prompt_res)
                except Exception:
                    if not steer_queue.empty() and warm.proc.returncode is None:
                        stop_reason = "steered"
                    else:
                        raise

                if steer_queue.empty():
                    user_cancelled = turn_id in self._user_cancelled_turns
                    hint = (
                        recovery.follow_up(final_chunks, stop_reason=stop_reason)
                        if not user_cancelled
                        else ""
                    )
                    if hint:
                        if final_chunks and not final_chunks[-1].endswith("\n"):
                            final_chunks.append("\n\n")
                            await emit("message_delta", {"delta": "\n\n"})
                        current_blocks = _build_acp_prompt_blocks(hint)
                        continue
                    break
                recovery.closed = True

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
            user_cancelled = turn_id in self._user_cancelled_turns
            interrupted_err = (
                ""
                if user_cancelled
                else recovery.unrecovered_interruption_error(final_chunks, stop_reason=stop_reason)
            )
            ok = (stop_reason == "end_turn") and (not interrupted_err)
            effective_error = (
                interrupted_err
                if interrupted_err
                else ("" if ok else f"Agent 提前结束（{stop_reason}）")
            )
            effective_stop = "interrupted_by_permission" if (interrupted_err and stop_reason == "end_turn") else stop_reason
            # Keep warm process alive across BOTH ask AND edit turns whenever the OS process cwd
            # is not the ephemeral staging_dir (e.g., process_cwd=.paper-workbench), preventing Windows locks.
            keep_warm_after_turn = bool(
                session_id
                and warm.proc.returncode is None
                and (read_only or (process_cwd is not None and os_cwd != cwd_res))
            )
            warm.last_used_at = time.monotonic()
            return ProviderTurnResult(
                ok=ok,
                error=effective_error,
                final_message="".join(final_chunks).strip(),
                session_id=acp_session_id,
                stop_reason=effective_stop,
                input_tokens=reported_in_tokens,
                output_tokens=reported_out_tokens,
                session_resumed=native_resumed or reused_same_session,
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
            self._user_cancelled_turns.discard(turn_id)
            warm.on_activity = None
            warm.on_permission = None
            warm.on_update = None
            warm.on_eof = None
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

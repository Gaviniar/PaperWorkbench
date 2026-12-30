"""T3 Code-style universal ACP adapter for Antigravity (agy acp) with dynamic models, quota, and login."""
from __future__ import annotations

import asyncio
import json
import math
import re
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


def _parse_agy_models_output(text: str) -> List[ProviderModelOption]:
    """Best-effort parser for `agy models` plain text or JSON output."""
    text = text.strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
        arr = parsed if isinstance(parsed, list) else parsed.get("models") or parsed.get("data") or []
        out: List[ProviderModelOption] = []
        for idx, item in enumerate(arr):
            if isinstance(item, dict):
                mid = str(item.get("id") or item.get("name") or "").strip()
                if not mid:
                    continue
                efforts = [
                    ReasoningEffortOption(effort=e, label=e)
                    for e in (item.get("efforts") or ["low", "medium", "high", "xhigh"])
                ]
                out.append(
                    ProviderModelOption(
                        id=mid,
                        label=str(item.get("displayName") or item.get("label") or mid),
                        description=str(item.get("description") or ""),
                        is_default=bool(item.get("isDefault", idx == 0)),
                        default_effort="medium",
                        supported_efforts=efforts,
                        context_window=int(item.get("contextWindow") or 1000000),
                    )
                )
        if out:
            return out
    except json.JSONDecodeError:
        pass

    # Line-based table parser (skips header/info lines)
    out = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.lower().startswith(("fetching", "available", "error", "usage", "---", "model ")):
            continue
        m = re.match(r"^[*\-\s]*([A-Za-z0-9][A-Za-z0-9 ._\-()/]+?)(?:\s{2,}(.*))?$", line)
        if m:
            name = m.group(1).strip()
            desc = (m.group(2) or "").strip()
            if len(name) >= 3 and "sign in" not in name.lower():
                efforts = [
                    ReasoningEffortOption(effort="low", label="轻量 (Low)"),
                    ReasoningEffortOption(effort="medium", label="均衡 (Medium)"),
                    ReasoningEffortOption(effort="high", label="深度 (High)"),
                ]
                if "neon" in name.lower():
                    efforts.append(ReasoningEffortOption(effort="xhigh", label="超深 (XHigh)"))
                out.append(
                    ProviderModelOption(
                        id=name,
                        label=name,
                        description=desc,
                        is_default=len(out) == 0,
                        default_effort="high" if "neon" in name.lower() else "medium",
                        supported_efforts=efforts,
                        context_window=1000000,
                    )
                )
    return out


_WIN_ABS_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s\"'`]+")
_POSIX_ABS_PATH_RE = re.compile(r"(?:^|[\s\"'=])(/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]*)")
_PARENT_ESCAPE_RE = re.compile(r"(?:^|[\\/])\.\.(?:[\\/]|$)")


def _extract_candidate_paths(tool_call: Dict[str, Any]) -> List[str]:
    """Collect any file or directory paths referenced in an ACP permission toolCall payload."""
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

    def _walk_value(val: Any, key_hint: str = "") -> None:
        if isinstance(val, dict):
            for k, v in val.items():
                _walk_value(v, str(k).lower())
        elif isinstance(val, list):
            for item in val:
                _walk_value(item, key_hint)
        elif isinstance(val, str):
            s = val.strip()
            if not s:
                return
            if any(tok in key_hint for tok in ("path", "file", "dir", "cwd", "target", "dest", "src", "uri")):
                paths.append(s)
            else:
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
        and any(k.lower() in ("command", "cmd", "script", "shell", "url", "uri") for k in raw_input.keys())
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
        if (
            tc_kind not in _SAFE_PATHLESS_ACP_KINDS
            or "http://" in raw_input_str
            or "https://" in raw_input_str
            or ".." in raw_input_str
        ):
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


class AcpAdapter(ProviderAdapter):
    """Generic ACP stdio JSON-RPC 2.0 adapter supporting `agy acp` with isolated --app-data-dir."""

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
        # Empty string by default => use standard `agy` CLI config directory so login/models/usage/acp share credentials.
        self._app_data_dir_getter = app_data_dir_getter or (lambda: "")
        self._active_procs: Dict[str, asyncio.subprocess.Process] = {}
        self._active_sessions: Dict[str, str] = {}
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
                rc_m, out_m = await self._run_cli(["models"], timeout=8.0)
                if rc_m == 0:
                    models = _parse_agy_models_output(out_m)
            except Exception:
                pass
        if not models:
            models = fallback_models

        default_model = next((m.id for m in models if m.is_default), models[0].id if models else "")
        if authed:
            status_msg = (
                f"已通过 agy CLI 登录（自定义目录: {custom_dir}）"
                if custom_dir
                else "已通过标准 agy CLI 登录（凭据与 login / models / usage / acp 一致）"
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
        read_only: bool = False,
        image_paths: Optional[Sequence[Path]] = None,
        emit: EventCallback,
    ) -> ProviderTurnResult:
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
        self._active_procs[turn_id] = proc
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

        req_seq = 0
        pending: Dict[int, asyncio.Future[Dict[str, Any]]] = {}
        final_chunks: List[str] = []
        stderr_lines: List[str] = []

        async def _send_json(obj: Dict[str, Any]) -> None:
            assert proc.stdin is not None
            proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
            await proc.stdin.drain()

        async def _request(method: str, params: Dict[str, Any], timeout: float = 240.0) -> Dict[str, Any]:
            nonlocal req_seq
            req_seq += 1
            rid = req_seq
            fut: asyncio.Future[Dict[str, Any]] = asyncio.get_running_loop().create_future()
            pending[rid] = fut
            await _send_json({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            return await asyncio.wait_for(fut, timeout=timeout)

        async def _drain_stderr() -> None:
            assert proc.stderr is not None
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                t = decode_process_output(line).strip()
                if t:
                    stderr_lines.append(t)

        async def _read_stdout() -> None:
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
                    params = msg.get("params", {}) or {}
                    if method == "session/request_permission":
                        outcome_type, chosen, reason = select_acp_permission_decision(
                            params,
                            cwd=cwd,
                            read_only=read_only,
                        )
                        title = str((params.get("toolCall") or {}).get("title") or "permission")
                        await emit(
                            "tool_call",
                            {
                                "name": "permission",
                                "detail": f"{title} ({reason})",
                            },
                        )
                        if outcome_type == "selected" and chosen:
                            await _send_json(
                                {
                                    "jsonrpc": "2.0",
                                    "id": rid,
                                    "result": {"outcome": {"outcome": "selected", "optionId": chosen}},
                                }
                            )
                        else:
                            await _send_json(
                                {"jsonrpc": "2.0", "id": rid, "result": {"outcome": {"outcome": "cancelled"}}}
                            )
                    else:
                        await _send_json(
                            {
                                "jsonrpc": "2.0",
                                "id": rid,
                                "error": {"code": -32601, "message": f"Unsupported client method: {method}"},
                            }
                        )
                    continue

                method = msg.get("method", "")
                params = msg.get("params", {}) or {}
                if method == "session/update":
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
                        await emit(
                            "tool_call",
                            {
                                "name": str(update.get("kind") or update.get("title") or "tool"),
                                "detail": str(update.get("title") or "")[:160],
                            },
                        )
                    elif utype == "tool_call_update":
                        await emit(
                            "tool_result",
                            {
                                "name": str(update.get("title") or "tool"),
                                "status": str(update.get("status") or "updated"),
                            },
                        )

            for fut in pending.values():
                if not fut.done():
                    fut.set_exception(RuntimeError(f"{self.binary} acp exited prematurely"))

        reader_task = asyncio.create_task(_read_stdout())
        stderr_task = asyncio.create_task(_drain_stderr())

        try:
            await _request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "paper-workbench", "version": "0.2.0"},
                },
                timeout=20.0,
            )

            sess_res = await _request("session/new", {"cwd": str(cwd), "mcpServers": []}, timeout=25.0)
            acp_session_id = sess_res.get("sessionId", "")
            self._active_sessions[turn_id] = acp_session_id

            if model:
                try:
                    await _request(
                        "session/set_model",
                        {"sessionId": acp_session_id, "modelId": model},
                        timeout=10.0,
                    )
                except Exception:
                    pass

            prompt_res = await _request(
                "session/prompt",
                {
                    "sessionId": acp_session_id,
                    "prompt": [{"type": "text", "text": prompt}],
                },
                timeout=240.0,
            )
            self._cached_quota_ts = 0.0
            stop_reason = str(prompt_res.get("stopReason", "end_turn"))
            return ProviderTurnResult(
                ok=True,
                final_message="".join(final_chunks).strip(),
                session_id=acp_session_id,
                stop_reason=stop_reason,
            )
        except Exception as exc:
            err_detail = str(exc)
            if stderr_lines:
                err_detail += " | " + " ; ".join(stderr_lines[-4:])
            return ProviderTurnResult(ok=False, error=err_detail, stop_reason="error")
        finally:
            self._active_procs.pop(turn_id, None)
            self._active_sessions.pop(turn_id, None)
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

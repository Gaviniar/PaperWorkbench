"""Unified permission policy, credential redaction, session approval cache, and wait-budget accounting.

Centralizes permission evaluation and interactive approval lifecycle shared across ACP (`agy acp`)
and Codex (`codex app-server`) adapters so both providers enforce identical workspace/staging
boundaries, never silently escalate single-use approvals to permanent grants, never truncate
approval payloads, and accurately exclude overlapping user-wait durations from turn execution budgets.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shlex
import time
import uuid
from typing import Any, Awaitable, Callable, Dict, List, Literal, Optional, Sequence, Tuple

from app.services.process_utils import (
    STALE_STAGING_PATH_REASON,
    is_allowed_skill_read_path,
    is_allowed_workbench_read_path,
    is_path_touching_unisolated_orig_root,
    is_stale_staging_path,
    normalize_agent_path,
)

PermissionCapability = Literal["read", "edit", "execute", "network", "other"]
PermissionDisposition = Literal["allow", "ask", "hard_deny"]
PermissionDecision = Literal["allow_once", "allow_session", "reject"]
EventCallback = Callable[[str, Dict[str, Any]], Awaitable[None]]

# ---------------------------------------------------------------------------
# Credential Redaction & Secret File Detection
# ---------------------------------------------------------------------------

_SECRET_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"""(?i)(\b(?:authorization|(?:api|openai|private)[_-]?key|(?:access[_-]?|refresh[_-]?|auth[_-]?)?token|password|passwd|secret|bearer)["']?(?:\s*[:=]\s*|\s+)(?:(?:Bearer|Basic)\s+)?)(?:"[^"]*"|'[^']*'|[^\s"'&;,}]+)"""), r"\1[REDACTED]"),
    (re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|sk-proj-[A-Za-z0-9_-]{16,}|sk-ant-[A-Za-z0-9_-]{16,})"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED_TOKEN]"),
    (
        re.compile(
            r"(?i)((?:api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|secret|password|passwd|private[_-]?key)\s*[:=]\s*[\"']?)([^\s\"'&;]{6,})"
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
        "[REDACTED_PRIVATE_KEY]",
    ),
)

_SENSITIVE_FILE_NAME_TOKENS = (
    "auth.json",
    "oauth_creds",
    "credentials",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "netrc",
    "npmrc",
    "pypirc",
    "passwd",
)
_SENSITIVE_FILE_SUFFIXES = (".key", ".pem", ".p12", ".pfx", ".jks", ".kdbx")
_MANUSCRIPT_EXTENSIONS = {".tex", ".bib", ".sty", ".cls", ".bst", ".pdf", ".png", ".jpg", ".jpeg", ".webp", ".svg", ".eps"}


def redact_sensitive_text(text: str) -> Tuple[str, bool]:
    """Mask API keys, bearer tokens, passwords, and private keys before logging or showing in UI."""
    if not text:
        return "", False
    redacted = text
    changed = False
    for pattern, repl in _SECRET_PATTERNS:
        next_val, count = pattern.subn(repl, redacted)
        if count > 0:
            redacted = next_val
            changed = True
    return redacted, changed


def is_sensitive_secret_path(raw_path: str, home_dir: Optional[Path] = None) -> bool:
    """Return True for credential/key/auth files that must never be silently approved."""
    cleaned = normalize_agent_path(raw_path)
    if not cleaned:
        return False
    p = Path(cleaned)
    fname = p.name.lower()
    suffix = p.suffix.lower()
    if fname == ".env" or fname.startswith(".env.") or suffix in _SENSITIVE_FILE_SUFFIXES:
        return True
    if suffix not in _MANUSCRIPT_EXTENSIONS:
        if any(tok in fname for tok in _SENSITIVE_FILE_NAME_TOKENS):
            return True
        if "secret" in fname and suffix in ("", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".env", ".txt"):
            return True
    # Any non-skill file inside ~/.codex, ~/.gemini, ~/.agents containing auth/token/db
    home = (home_dir or Path.home()).resolve()
    try:
        resolved = p.resolve() if p.is_absolute() else None
    except OSError:
        resolved = None
    if resolved is not None:
        for dotdir in (".codex", ".gemini", ".agents", ".ssh", ".aws", ".gnupg"):
            root = (home / dotdir).resolve()
            if resolved == root or root in resolved.parents:
                if dotdir in (".ssh", ".aws", ".gnupg"):
                    return True
                if not is_allowed_skill_read_path(str(resolved), home_dir=home):
                    if (
                        suffix in (".db", ".sqlite", ".sqlite3", ".ldb", ".json")
                        or any(t in fname for t in ("auth", "token", "cred", "cookie", "oauth", "session"))
                    ):
                        return True
    return False


# ---------------------------------------------------------------------------
# Path & Safe Read-Only Command Verification
# ---------------------------------------------------------------------------

_PARENT_ESCAPE_RE = re.compile(r"(?:^|[\\/])\.\.(?:[\\/]|$)")
_SAFE_READONLY_CMDS = {"ls", "dir", "cat", "type", "head", "tail", "wc", "rg", "grep", "find", "pwd"}
_DANGEROUS_CMD_TOKENS = (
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
    "sed ",
    "awk ",
    "tee ",
    "mv ",
    "cp ",
)


def is_path_inside_cwd(raw_path: str, cwd: Path) -> bool:
    """Verify raw_path stays strictly inside cwd after normalizing URI & leading-slash Windows paths."""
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


def canonicalize_target_paths(raw_paths: Sequence[str], cwd: Path) -> Tuple[str, ...]:
    """Canonicalize and deduplicate all candidate paths without truncation."""
    cwd_res = cwd.resolve()
    seen: Dict[str, None] = {}
    for raw in raw_paths:
        cleaned = normalize_agent_path(raw)
        if not cleaned:
            continue
        try:
            p = Path(cleaned)
            resolved = p.resolve() if p.is_absolute() else (cwd_res / p).resolve()
            norm = resolved.as_posix()
        except OSError:
            norm = cleaned.replace("\\", "/")
        seen[norm] = None
    return tuple(sorted(seen.keys()))


_QUOTED_PATH = re.compile(r"""(["'])((?:[A-Za-z]:[\\/]|/)[\w ./\\()\-]+)\1""")


def command_paths(text: str) -> List[str]:
    """Collect complete quoted paths (including spaces) before scanning unquoted arguments."""
    paths = [m[2] for m in _QUOTED_PATH.finditer(text)]
    rest = _QUOTED_PATH.sub(" ", text)
    paths.extend(re.findall(r"""[A-Za-z]:[\\/][^\s"'\x60;|<>]+""", rest))
    paths.extend(re.findall(r"""(?:^|[\s"'=])(/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]*)""", rest))
    return paths


def parse_command_tokens(raw_cmd: Any) -> Tuple[str, Tuple[str, ...]]:
    """Return (full_command_string, parsed_argv_tuple) without truncation."""
    if isinstance(raw_cmd, (list, tuple)):
        tokens = tuple(str(x) for x in raw_cmd)
        return shlex.join(tokens), tokens
    cmd_str = str(raw_cmd or "").strip()
    if not cmd_str:
        return "", ()
    try:
        tokens = tuple(shlex.split(cmd_str, posix=False))
    except ValueError:
        tokens = ()
    return cmd_str, tokens


def verify_safe_readonly_command(
    raw_cmd: Any,
    *,
    cwd: Path,
    orig_root_dir: Optional[Path] = None,
    home_dir: Optional[Path] = None,
) -> Tuple[bool, str]:
    """Verify a shell command is strictly a safe, non-chaining read-only command within allowed roots."""
    cmd_str, cmd_tokens = parse_command_tokens(raw_cmd)
    if not cmd_str:
        return False, "blocked_empty_command"
    if not cmd_tokens:
        return False, "blocked_unparseable_command"
    cmd_lower = cmd_str.lower()
    if any(op in cmd_str for op in ("&&", "||", ";", "|", "`", "$(", ">", "<", "\n", "\r")):
        return False, "blocked_shell_metacharacters"
    if _PARENT_ESCAPE_RE.search(cmd_str):
        return False, "blocked_parent_traversal_command"
    if any(tok in cmd_lower for tok in _DANGEROUS_CMD_TOKENS):
        return False, "blocked_external_or_dangerous_command"
    base_cmd = Path(cmd_tokens[0].strip("\"'")).name.lower()
    if base_cmd not in _SAFE_READONLY_CMDS:
        return False, f"blocked_disallowed_command:{base_cmd}"
    for arg in cmd_tokens[1:]:
        clean_arg = arg.strip("\"'")
        if not clean_arg or clean_arg.startswith("-"):
            continue
        if is_stale_staging_path(clean_arg, cwd, orig_root_dir):
            return False, STALE_STAGING_PATH_REASON
        if is_sensitive_secret_path(clean_arg, home_dir=home_dir):
            return False, f"blocked_sensitive_path:{clean_arg}"
        allowed = (
            is_path_inside_cwd(clean_arg, cwd)
            or is_allowed_skill_read_path(clean_arg, home_dir=home_dir)
            or is_allowed_workbench_read_path(clean_arg, orig_root_dir)
        )
        if not allowed:
            return False, f"blocked_command_escaping_arg:{clean_arg}"
    return True, "approved_safe_readonly_cmd_in_staging"


# ---------------------------------------------------------------------------
# ACP Option Inspection (Strict Anti-Escalation — P1-1)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AcpPermissionOptionInfo:
    allow_once_id: Optional[str]
    allow_always_id: Optional[str]
    reject_id: Optional[str]
    supported_decisions: Tuple[PermissionDecision, ...]
    only_permanent_allow: bool


def inspect_acp_permission_options(options: Sequence[Dict[str, Any]]) -> AcpPermissionOptionInfo:
    """Strictly separate scoped single-use allow options from permanent allow_always grants.

    - If an explicit `allow_once` exists,
      the workbench can safely offer `allow_once`, workbench-managed `allow_session`, and `reject`
      (both `allow_once` and `allow_session` reply using `allow_once_id` — NEVER `allow_always`).
    - If ONLY `allow_always` exists (no `allow_once`), `only_permanent_allow` is True and
      `supported_decisions` contains ONLY `("reject",)` to prevent silent escalation.
    """
    allow_once_id: Optional[str] = None
    allow_always_id: Optional[str] = None
    reject_once_id: Optional[str] = None
    reject_any_id: Optional[str] = None

    seen_ids: set[str] = set()
    for opt in options if isinstance(options, (list, tuple)) else ():
        if not isinstance(opt, dict):
            continue
        oid = opt.get("optionId")
        if not isinstance(oid, str) or not oid.strip():
            continue
        if oid in seen_ids:
            return AcpPermissionOptionInfo(None, None, None, ("reject",), False)
        seen_ids.add(oid)
        kind = opt.get("kind")
        if kind == "allow_once":
            allow_once_id = allow_once_id or oid
        elif kind == "allow_always":
            allow_always_id = allow_always_id or oid
        elif kind == "reject_once":
            reject_once_id = reject_once_id or oid
        elif kind == "reject_always":
            reject_any_id = reject_any_id or oid

    effective_allow_once = allow_once_id
    effective_reject = reject_once_id or reject_any_id
    only_permanent = effective_allow_once is None and allow_always_id is not None

    if effective_allow_once is not None:
        supported: Tuple[PermissionDecision, ...] = ("allow_once", "allow_session", "reject")
    else:
        supported = ("reject",)

    return AcpPermissionOptionInfo(
        allow_once_id=effective_allow_once,
        allow_always_id=allow_always_id,
        reject_id=effective_reject,
        supported_decisions=supported,
        only_permanent_allow=only_permanent,
    )


# ---------------------------------------------------------------------------
# Normalized Permission Request, Policy Evaluation & Exact Session Cache Key
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class NormalizedPermissionRequest:
    workspace_id: str
    session_id: str
    turn_id: str
    provider: str
    permission_mode: str
    read_only: bool
    capability: PermissionCapability
    tool_name: str
    cwd: Path
    raw_paths: Tuple[str, ...] = ()
    target_paths: Tuple[str, ...] = ()
    command: str = ""
    command_argv: Tuple[str, ...] = ()
    raw_params_fingerprint: str = ""
    pathless_safe_search: bool = False
    has_unsafe_pathless_input: bool = False
    supported_decisions: Tuple[PermissionDecision, ...] = ("allow_once", "allow_session", "reject")
    only_permanent_allow: bool = False
    display_detail: str = ""
    display_file: str = ""


@dataclass(frozen=True)
class PermissionEvaluation:
    disposition: PermissionDisposition
    reason: str
    code: str


_ORIGINAL_PROTECTED = (
    "已保护论文原稿。此操作涉及本轮副本以外的原稿或工作台数据，无法确认只读。"
    "请在本轮工作目录用相对路径操作，修改经审阅后再写回原稿。"
)

# This is a grammar for literal, non-recursive directory listings only.
# Never approve a command based on its title, first verb, or first statement.
_LIST_DIRECTORY = re.compile(
    r"""Get-ChildItem(?:[ \t]+-(?:Force|Name)){0,2}[ \t]+(?:-(?:LiteralPath|Path)[ \t]+)?"""
    r"""(?P<quote>["']?)(?P<path>[\w ./\\:\-()]+?)(?P=quote)(?:[ \t]+-(?:Force|Name)){0,2}""",
    re.IGNORECASE,
)
_LIST_HEADING = re.compile(r"""Write-Output[ \t]+(["'])[ A-Za-z0-9_-]+\1""", re.IGNORECASE)


def _project_listing(req: NormalizedPermissionRequest, root: Optional[Path]) -> bool:
    if not root or req.capability != "execute" or not req.command or len(req.command) > 16384:
        return False
    if "\n" in req.command or "\r" in req.command or not re.match("Get-ChildItem[ \t]", req.command, re.I):
        return False
    root = root.resolve()
    wb = root / ".paper-workbench"
    cwd = req.cwd.resolve()
    if cwd.parent != wb / "staging" or wb.resolve() != wb:
        return False
    allowed = {root, wb, cwd}
    for statement in req.command.split(";"):
        statement = statement.strip(" \t")
        if _LIST_HEADING.fullmatch(statement):
            continue
        match = _LIST_DIRECTORY.fullmatch(statement)
        if not match:
            return False
        raw = match["path"]
        if not match["quote"] and re.search(r"[\s()]", raw):
            return False
        path = Path(raw)
        if not path.is_absolute() or path not in allowed or ".." in path.parts:
            return False
    return all(Path(normalize_agent_path(p)) in allowed for p in req.raw_paths)


@dataclass
class PermissionRecovery:
    """Track permission declines, cascade-cancelled parallel tools, and one-shot in-session recovery.

    Never mistakes pre-tool preamble text emitted *before* the decline for a post-decline answer,
    and reports unrecovered interruptions truthfully instead of letting half-done turns look completed.
    """

    pending: bool = False
    closed: bool = False
    had_any_decline: bool = False
    declined_at_text_len: int = 0
    declined_code: str = ""
    declined_reason: str = ""
    cascade_failed_tools: int = 0
    succeeded_tools_after_decline: int = 0

    def declined(
        self,
        code: str,
        *,
        current_text_len: int = 0,
        reason: str = "",
    ) -> None:
        self.had_any_decline = True
        self.declined_at_text_len = max(0, int(current_text_len))
        self.declined_code = code
        if reason:
            self.declined_reason = reason
        self.cascade_failed_tools = 0
        self.succeeded_tools_after_decline = 0
        if code in ("hard_redline_orig_root", "stale_staging_path"):
            self.pending = True
        else:
            self.closed = True

    def record_tool_outcome(self, status: str) -> None:
        if not self.had_any_decline:
            return
        low = str(status or "").strip().lower()
        if low in ("failed", "error", "cancelled", "canceled", "declined"):
            self.cascade_failed_tools += 1
        elif low in ("completed", "done", "ok", "succeeded", "success"):
            self.succeeded_tools_after_decline += 1

    def has_post_decline_text(self, chunks: Sequence[str]) -> bool:
        joined = "".join(chunks)
        return bool(joined[self.declined_at_text_len :].strip())

    def follow_up(
        self,
        chunks: Sequence[str],
        *,
        stop_reason: str = "end_turn",
    ) -> str:
        if self.closed or not self.pending:
            return ""
        if stop_reason not in ("end_turn", "completed", "done", "", "cancelled", "canceled"):
            return ""
        if self.has_post_decline_text(chunks):
            return ""
        self.closed = True
        cascade_note = (
            f"刚才同一批并行执行的 {self.cascade_failed_tools} 个工具也被连带取消，你可以重新执行未被拦截的检索或只读步骤。"
            if self.cascade_failed_tools > 0
            else ""
        )
        return (
            "工作台保护了原稿或其他轮次的副本，导致本轮提前中断。"
            f"{cascade_note}不要重试被拦截的操作，也不要重复已经成功完成的步骤。"
            "请仅在当前允许的工作目录用相对路径继续原任务（参考资料可存放在 `.paper-workbench/reference_papers`）。"
            "若无法继续，请明确说明已完成的内容和限制，并直接回复用户。"
        )

    def unrecovered_interruption_error(
        self,
        chunks: Sequence[str],
        *,
        stop_reason: str = "end_turn",
    ) -> str:
        """Return a truthful Chinese error message when a turn terminated right after a decline with no recovery."""
        if not self.had_any_decline:
            return ""
        if self.has_post_decline_text(chunks) or self.succeeded_tools_after_decline > 0:
            return ""
        reason_detail = self.declined_reason or "权限未获批准"
        if self.cascade_failed_tools > 0:
            return (
                f"本轮因权限拦截中断（{reason_detail}），并连带取消了 {self.cascade_failed_tools} 个并行工具调用，任务未完成。"
            )
        if stop_reason in ("cancelled", "canceled"):
            return f"本轮因权限拦截被底层客户端取消（{reason_detail}），任务未完成。"
        return f"本轮因权限拦截未继续执行（{reason_detail}）。"


def fingerprint_raw_params(raw_params: Any) -> str:
    """Stable SHA-256 fingerprint over complete un-truncated raw request parameters."""
    try:
        serialized = json.dumps(raw_params, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        serialized = repr(raw_params)
    return hashlib.sha256(serialized.encode("utf-8", errors="replace")).hexdigest()


def access_file(home: Path, root: Path, session_id: str) -> Path:
    scope = json.dumps([str(root), session_id], ensure_ascii=False, separators=(",", ":"))
    return home / "agent-access" / (hashlib.sha256(scope.encode()).hexdigest() + ".json")


def has_full_access(home: Path, root: Path, session_id: str, token: Any) -> bool:
    if not session_id or not isinstance(token, str) or not re.fullmatch("[0-9a-f]{64}", token):
        return False
    try:
        data = json.loads(access_file(home, root, session_id).read_text(encoding="utf-8"))
        return hmac.compare_digest(data["digest"], hashlib.sha256(token.encode()).hexdigest())
    except (OSError, ValueError, TypeError, KeyError):
        return False


def evaluate_permission(
    req: NormalizedPermissionRequest,
    *,
    orig_root_dir: Optional[Path] = None,
    home_dir: Optional[Path] = None,
) -> PermissionEvaluation:
    """Unified policy engine shared across ACP and Codex adapters.

    Three cleanly separated permission tiers:
    - `strict-auto`: Silent execution strictly inside the active workspace + skills/workbench read paths.
    - `workspace-auto`: Auto-allow inside active workspace; interactively prompt for external/network/command ops
      while protecting manuscript files in `orig_root_dir` outside staging.
    - `full-access`: True Codex/T3-style Full access (decoupled from staging redlines) — auto-allows commands,
      network, reference_papers, external directories, and root access in Edit mode; in Ask/check (`read_only=True`),
      keeps manuscript edits denied while allowing cross-directory reads and web/network research.

    Universal safety invariants across all modes:
    1. Historical `staging/<other_turn>/...` paths are ALWAYS `hard_deny` with self-correction hint.
    2. Explicit credential/key files (`.env`, `~/.ssh`, `~/.aws`, `~/.gnupg`, `auth.json`, `*.pem`/`*.key`) are ALWAYS `hard_deny`.
    3. When ACP only provides permanent `allow_always` without scoped `allow_once`, NEVER silently escalate.
    """
    cwd = req.cwd.resolve()
    paths_to_check = req.raw_paths

    def _allowed_readonly_path(raw_p: str) -> bool:
        return (
            is_path_inside_cwd(raw_p, cwd)
            or is_allowed_skill_read_path(raw_p, home_dir=home_dir)
            or is_allowed_workbench_read_path(raw_p, orig_root_dir)
        )

    def _maybe_ask(reason: str, code: str) -> PermissionEvaluation:
        if req.only_permanent_allow or ("allow_once" not in req.supported_decisions):
            return PermissionEvaluation(
                disposition="hard_deny",
                reason="blocked: provider only offers permanent allow_always without scoped allow_once",
                code="permanent_only_denied",
            )
        if req.permission_mode == "full-access":
            return PermissionEvaluation(disposition="allow", reason="Full access · 本对话自动允许", code="full_access")
        if req.permission_mode == "workspace-auto":
            return PermissionEvaluation(disposition="ask", reason=reason, code=code)
        return PermissionEvaluation(disposition="hard_deny", reason=reason, code=code)

    # 1. Stale historical staging paths (from an earlier turn) -> immediate self-correction hard_deny
    for raw_p in paths_to_check:
        if is_stale_staging_path(raw_p, cwd, orig_root_dir):
            return PermissionEvaluation(
                disposition="hard_deny",
                reason=STALE_STAGING_PATH_REASON,
                code="stale_staging_path",
            )

    # 2. Sensitive credential/key files -> hard_deny (never silently auto-allow or escalate)
    for raw_p in paths_to_check:
        if is_sensitive_secret_path(raw_p, home_dir=home_dir):
            return PermissionEvaluation(
                disposition="hard_deny",
                reason=f"blocked sensitive credential path: {normalize_agent_path(raw_p)}",
                code="sensitive_secret_path",
            )
    if req.capability == "execute" and req.command_argv:
        for tok in req.command_argv[1:]:
            clean_arg = tok.strip("\"'")
            if not clean_arg or clean_arg.startswith("-"):
                continue
            if is_stale_staging_path(clean_arg, cwd, orig_root_dir):
                return PermissionEvaluation(
                    disposition="hard_deny",
                    reason=STALE_STAGING_PATH_REASON,
                    code="stale_staging_path",
                )
            if is_sensitive_secret_path(clean_arg, home_dir=home_dir):
                return PermissionEvaluation(
                    disposition="hard_deny",
                    reason=f"blocked sensitive credential path: {clean_arg}",
                    code="sensitive_secret_path",
                )

    # 3. True Full access in Edit mode: decoupled from staging redlines (aligned with Codex danger-full-access / T3 Code)
    if req.permission_mode == "full-access" and not req.read_only:
        if req.only_permanent_allow or ("allow_once" not in req.supported_decisions):
            return PermissionEvaluation(
                disposition="hard_deny",
                reason="blocked: provider only offers permanent allow_always without scoped allow_once",
                code="permanent_only_denied",
            )
        return PermissionEvaluation(
            disposition="allow",
            reason="Full access · 本对话自动允许",
            code="full_access",
        )

    # 4. Read-only mode (Ask / /check on real root_dir)
    if req.read_only:
        if req.capability == "read":
            if paths_to_check:
                outside = [p for p in paths_to_check if not _allowed_readonly_path(p)]
                if not outside:
                    if req.only_permanent_allow or ("allow_once" not in req.supported_decisions):
                        return PermissionEvaluation(
                            disposition="hard_deny",
                            reason="declined permanent allow_always permission",
                            code="permanent_only_denied",
                        )
                    return PermissionEvaluation(
                        disposition="allow",
                        reason="allow_once readonly within workspace/skills",
                        code="allowed_readonly",
                    )
                return _maybe_ask(
                    f"blocked read-only path outside workspace: {outside[0]}",
                    "external_read",
                )
            if req.pathless_safe_search and not req.has_unsafe_pathless_input:
                if req.only_permanent_allow or ("allow_once" not in req.supported_decisions):
                    return PermissionEvaluation(
                        disposition="hard_deny",
                        reason="declined permanent allow_always permission",
                        code="permanent_only_denied",
                    )
                return PermissionEvaluation(
                    disposition="allow",
                    reason="allow_once readonly pathless search",
                    code="allowed_readonly_search",
                )
            if req.permission_mode == "full-access":
                return _maybe_ask("Full access · 只读模式外部读取", "external_read")
            return PermissionEvaluation(
                disposition="hard_deny",
                reason=f"read-only mode rejects pathless/unverified operation ({req.tool_name})",
                code="blocked_read_only",
            )

        if req.capability == "network":
            if req.permission_mode == "full-access":
                return _maybe_ask("Full access · 只读模式联网检索", "network_research")
            return PermissionEvaluation(
                disposition="hard_deny",
                reason="read-only mode rejects network operation",
                code="blocked_read_only",
            )

        if req.capability == "execute":
            # ONLY strictly verified safe read-only commands inside allowed roots are permitted in Ask / /check;
            # ALL other shell commands are HARD-DENIED (never run arbitrary mutating shell in real root_dir!)
            if req.command:
                ok_cmd, cmd_reason = verify_safe_readonly_command(
                    req.command_argv if req.command_argv else req.command,
                    cwd=cwd,
                    orig_root_dir=orig_root_dir,
                    home_dir=home_dir,
                )
                if ok_cmd and all(_allowed_readonly_path(p) for p in paths_to_check):
                    if req.only_permanent_allow or ("allow_once" not in req.supported_decisions):
                        return PermissionEvaluation(
                            disposition="hard_deny",
                            reason="declined permanent allow_always permission",
                            code="permanent_only_denied",
                        )
                    return PermissionEvaluation(disposition="allow", reason=cmd_reason, code="allowed_readonly_cmd")
                return PermissionEvaluation(
                    disposition="hard_deny",
                    reason=f"read-only mode rejects execution permission ({cmd_reason})",
                    code="blocked_read_only_exec",
                )
            return PermissionEvaluation(
                disposition="hard_deny",
                reason="read-only mode rejects execution permission",
                code="blocked_read_only_exec",
            )

        # edit / other are ALWAYS hard-denied in read-only mode
        return PermissionEvaluation(
            disposition="hard_deny",
            reason="read-only mode rejects modification/execution permission",
            code="blocked_read_only",
        )

    # 5. Edit mode under `workspace-auto` or `strict-auto` (manuscript protection enforced)
    if _project_listing(req, orig_root_dir):
        return _maybe_ask("仅读取论文目录、工作台目录或本轮副本的目录列表。", "project_listing")
    # 5a. Hard redline: ANY non-readonly operation touching unisolated orig_root_dir outside staging_dir
    #     (excluding `.paper-workbench/reference_papers`, which flows through normal approval!)
    if req.capability != "read":
        for raw_p in paths_to_check:
            if is_path_touching_unisolated_orig_root(raw_p, cwd, orig_root_dir):
                return PermissionEvaluation(
                    disposition="hard_deny",
                    reason=_ORIGINAL_PROTECTED,
                    code="hard_redline_orig_root",
                )
        # Also inspect command arguments for touching unisolated orig_root_dir
        if req.capability == "execute" and req.command_argv:
            for tok in req.command_argv[1:]:
                clean_arg = tok.strip("\"'")
                if not clean_arg or clean_arg.startswith("-"):
                    continue
                if is_path_touching_unisolated_orig_root(clean_arg, cwd, orig_root_dir):
                    return PermissionEvaluation(
                        disposition="hard_deny",
                        reason=_ORIGINAL_PROTECTED,
                        code="hard_redline_orig_root",
                    )

    # 4b. Read operations in Edit mode
    if req.capability == "read":
        if paths_to_check:
            outside = [p for p in paths_to_check if not _allowed_readonly_path(p)]
            if not outside:
                if req.only_permanent_allow or ("allow_once" not in req.supported_decisions):
                    return PermissionEvaluation(
                        disposition="hard_deny",
                        reason="declined permanent allow_always permission",
                        code="permanent_only_denied",
                    )
                return PermissionEvaluation(
                    disposition="allow",
                    reason="allow_once within staging",
                    code="allowed_in_staging",
                )
            return _maybe_ask(
                f"blocked path escaping staging workspace: {outside[0]}",
                "external_read",
            )
        if req.pathless_safe_search and not req.has_unsafe_pathless_input:
            if req.only_permanent_allow or ("allow_once" not in req.supported_decisions):
                return PermissionEvaluation(
                    disposition="hard_deny",
                    reason="declined permanent allow_always permission",
                    code="permanent_only_denied",
                )
            return PermissionEvaluation(
                disposition="allow",
                reason="allow_once within staging",
                code="allowed_in_staging_search",
            )
        return _maybe_ask(
            f"blocked pathless non-read permission ({req.tool_name or 'unknown'})",
            "pathless_unverified",
        )

    # 4c. Execute / shell commands in Edit mode
    if req.capability == "execute":
        if req.provider == "codex" and req.command:
            ok_cmd, cmd_reason = verify_safe_readonly_command(
                req.command_argv if req.command_argv else req.command,
                cwd=cwd,
                orig_root_dir=orig_root_dir,
                home_dir=home_dir,
            )
            if ok_cmd and all(_allowed_readonly_path(p) for p in paths_to_check):
                return PermissionEvaluation(disposition="allow", reason=cmd_reason, code="allowed_safe_readonly_cmd")
            return _maybe_ask(cmd_reason, "command_approval")
        return _maybe_ask(
            f"blocked shell/command/network permission ({req.tool_name or 'command'})",
            "command_approval",
        )

    # 4d. Network operations
    if req.capability == "network":
        return _maybe_ask(
            f"blocked shell/command/network permission ({req.tool_name or 'network'})",
            "network_approval",
        )

    # 4e. File edit / mutation in Edit mode
    if req.capability == "edit":
        if not paths_to_check:
            return PermissionEvaluation(
                disposition="hard_deny",
                reason=f"blocked pathless non-read permission ({req.tool_name or 'edit'})",
                code="blocked_pathless_approval",
            )
        outside = [p for p in paths_to_check if not is_path_inside_cwd(p, cwd)]
        if outside:
            return _maybe_ask(
                f"blocked path escaping staging workspace: {outside[0]}",
                "external_edit",
            )
        if req.only_permanent_allow or ("allow_once" not in req.supported_decisions):
            return PermissionEvaluation(
                disposition="hard_deny",
                reason="declined permanent allow_always permission",
                code="permanent_only_denied",
            )
        return PermissionEvaluation(
            disposition="allow",
            reason="allow_once within staging",
            code="allowed_in_staging",
        )

    # 4f. Other / unknown capability -> conservative handling
    if paths_to_check and all(is_path_inside_cwd(p, cwd) for p in paths_to_check):
        # Unknown non-read capability with explicit in-staging paths: allow only if safe pathed kind or ask
        return _maybe_ask(
            f"blocked unverified permission ({req.tool_name or 'unknown'})",
            "unknown_approval",
        )
    return _maybe_ask(
        f"blocked pathless non-read permission ({req.tool_name or 'unknown'})",
        "pathless_unverified",
    )


def make_session_approval_key(req: NormalizedPermissionRequest) -> str:
    """Compute a complete, collision-resistant session approval cache key (P1-2).

    Includes workspace_id, session_id, provider, permission_mode, read_only, capability,
    normalized raw tool_name, canonical cwd, complete canonical target_paths, complete command & argv,
    and full raw parameter fingerprint for non-trivial ops. NEVER truncates strings or keys only on parent dir.
    """
    payload: Dict[str, Any] = {
        "v": 2,
        "workspace_id": req.workspace_id,
        "session_id": req.session_id,
        "provider": req.provider.strip().lower(),
        "permission_mode": req.permission_mode,
        "read_only": bool(req.read_only),
        "capability": req.capability,
        "tool_name": req.tool_name.strip().lower(),
        "cwd": os.path.normcase(req.cwd.resolve().as_posix()),
        "target_paths": [os.path.normcase(p) for p in req.target_paths],
    }
    if req.capability == "execute":
        payload["command"] = req.command
        payload["command_argv"] = list(req.command_argv)
        payload["raw_fp"] = req.raw_params_fingerprint
    elif req.capability in ("network", "other"):
        payload["command"] = req.command
        payload["raw_fp"] = req.raw_params_fingerprint
    elif not req.target_paths:
        payload["raw_fp"] = req.raw_params_fingerprint
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Concurrent Approval Wait-Budget Accounting (P2-5)
# ---------------------------------------------------------------------------

class ExecutionBudgetTracker:
    """Accurately separates active execution time, idle gap, and overlapping approval wait time.

    Multiple concurrent approval requests overlap in wall-clock time; this tracker counts only
    the union of paused intervals (via ref-count) so paused time is NEVER double-deducted.
    """

    def __init__(self, started_at: Optional[float] = None) -> None:
        now = time.monotonic() if started_at is None else started_at
        self.started_at: float = now
        self.last_activity: float = now
        self._active_waits: int = 0
        self._wait_started_at: Optional[float] = None
        self._total_paused_sec: float = 0.0

    @property
    def is_waiting(self) -> bool:
        return self._active_waits > 0

    def touch_activity(self, now: Optional[float] = None) -> None:
        self.last_activity = time.monotonic() if now is None else now

    def enter_wait(self, now: Optional[float] = None) -> None:
        t = time.monotonic() if now is None else now
        if self._active_waits == 0:
            self._wait_started_at = t
        self._active_waits += 1

    def exit_wait(self, now: Optional[float] = None) -> None:
        t = time.monotonic() if now is None else now
        if self._active_waits <= 0:
            self._active_waits = 0
            self._wait_started_at = None
            return
        self._active_waits -= 1
        if self._active_waits == 0:
            if self._wait_started_at is not None:
                self._total_paused_sec += max(0.0, t - self._wait_started_at)
                self._wait_started_at = None
            self.last_activity = t

    async def wait_for_approval(
        self, pending: Awaitable[str], call_id: str, tool_meta: Dict[str, Tuple[float, str, str, str]]
    ) -> Tuple[str, int]:
        """Separate approval latency from the corresponding tool's run time."""
        start = time.monotonic()
        self.enter_wait(start)
        try:
            outcome = await pending
        finally:
            end = time.monotonic()
            self.exit_wait(end)
            meta = tool_meta.get(call_id)
            if meta:
                tool_meta[call_id] = (meta[0] + end - start, meta[1], meta[2], meta[3])
        return outcome, round((end - start) * 1000)

    def total_paused_sec(self, now: Optional[float] = None) -> float:
        t = time.monotonic() if now is None else now
        extra = 0.0
        if self._active_waits > 0 and self._wait_started_at is not None:
            extra = max(0.0, t - self._wait_started_at)
        return self._total_paused_sec + extra

    def active_elapsed_sec(self, now: Optional[float] = None) -> float:
        t = time.monotonic() if now is None else now
        return max(0.0, (t - self.started_at) - self.total_paused_sec(t))

    def idle_elapsed_sec(self, now: Optional[float] = None) -> float:
        if self._active_waits > 0:
            return 0.0
        t = time.monotonic() if now is None else now
        return max(0.0, t - self.last_activity)


# ---------------------------------------------------------------------------
# Unified Pending Permission Lifecycle & Session Grant Store
# ---------------------------------------------------------------------------

@dataclass
class _PendingPermissionEntry:
    request_id: str
    workspace_id: str
    turn_id: str
    session_id: str
    approval_key: str
    supported_decisions: Tuple[PermissionDecision, ...]
    future: asyncio.Future[str]
    display_payload: Dict[str, Any]
    created_at_mono: float
    expires_at_mono: float


def permission_denial_reason(outcome: str) -> str:
    return {
        "expired": "权限审批超时，该操作未获授权。",
        "cancelled": "审批已取消，该操作未获授权。",
        "reject": "用户拒绝了该操作。",
    }.get(outcome, "该操作未获授权。")


class PermissionManager:
    """Owns pending approval futures, session-scoped grants, TTL expiration, and clean teardown."""

    default_approval_timeout_sec: float = 300.0

    def __init__(self, approval_timeout_sec: Optional[float] = None) -> None:
        self.approval_timeout_sec = (
            float(approval_timeout_sec)
            if approval_timeout_sec is not None
            else self.default_approval_timeout_sec
        )
        self._pending: Dict[str, _PendingPermissionEntry] = {}
        # session_id -> set[approval_key]
        self._session_grants: Dict[str, set[str]] = {}

    def build_display_payload(
        self,
        *,
        request_id: str,
        req: NormalizedPermissionRequest,
        reason: str,
        expires_at_iso: str,
    ) -> Dict[str, Any]:
        changed = False

        def mask(value: str) -> str:
            nonlocal changed
            result, hidden = redact_sensitive_text(value)
            changed |= hidden
            return result

        raw_detail = req.display_detail or req.command or (", ".join(req.target_paths) if req.target_paths else req.tool_name)
        # Derive the argument display with its full context. Never expose the
        # original vector alongside a redacted command.
        redacted_cmd = mask(req.command)
        redacted_detail = mask(raw_detail)
        redacted_args = []
        hide_next = False
        for arg in req.command_argv:
            if hide_next and arg.lower() not in ("bearer", "basic", ":", "="):
                redacted_args.append("[REDACTED]")
                changed = True
                hide_next = False
            else:
                redacted_args.append(mask(arg))
                hide_next = hide_next or bool(re.search(
                    r"(?i)\b(?:authorization|(?:api|openai|private)[_-]?key|(?:access[_-]?|refresh[_-]?|auth[_-]?)?token|password|passwd|secret|bearer)[:=]?\s*$",
                    arg.strip("\"'"),
                ))
        return {
            "request_id": request_id,
            "workspace_id": req.workspace_id,
            "turn_id": req.turn_id,
            "provider": req.provider,
            "tool_name": mask(req.tool_name),
            "kind": req.capability,
            "cwd": mask(req.cwd.resolve().as_posix()),
            "command": redacted_cmd,
            "args": redacted_args,
            "target_paths": [mask(p) for p in req.target_paths],
            "detail": redacted_detail,
            "file": mask(req.display_file or (req.target_paths[0] if req.target_paths else "")),
            "reason": mask(reason),
            "options": list(req.supported_decisions),
            "expires_at": expires_at_iso,
            "sensitive_redacted": changed,
        }

    def list_pending(
        self,
        *,
        turn_id: Optional[str] = None,
        workspace_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for entry in list(self._pending.values()):
            if entry.future.done() or time.monotonic() >= entry.expires_at_mono:
                continue
            if workspace_id and entry.workspace_id and entry.workspace_id != workspace_id:
                continue
            if turn_id and entry.turn_id != turn_id and entry.turn_id != f"{turn_id}_fix":
                continue
            out.append(dict(entry.display_payload))
        return out

    def clear_session(self, session_id: Optional[str] = None, workspace_id: Optional[str] = None) -> None:
        if session_id is None and workspace_id is None:
            self._session_grants.clear()
            for req_id, entry in list(self._pending.items()):
                self._pending.pop(req_id, None)
                if not entry.future.done():
                    entry.future.set_result("cancelled")
            return
        if session_id is not None:
            self._session_grants.pop(session_id, None)
        for req_id, entry in list(self._pending.items()):
            match_sess = session_id is not None and entry.session_id == session_id
            match_ws = workspace_id is not None and entry.workspace_id == workspace_id
            if match_sess or match_ws:
                self._pending.pop(req_id, None)
                if not entry.future.done():
                    entry.future.set_result("cancelled")

    def cancel_turn(self, turn_id: str) -> List[str]:
        """Reject all unresolved permission prompts belonging to turn_id (or its _fix child turn)."""
        cancelled_ids: List[str] = []
        if not turn_id:
            return cancelled_ids
        for req_id, entry in list(self._pending.items()):
            if entry.turn_id == turn_id or entry.turn_id == f"{turn_id}_fix":
                self._pending.pop(req_id, None)
                cancelled_ids.append(req_id)
                if not entry.future.done():
                    entry.future.set_result("cancelled")
        return cancelled_ids

    async def request_approval(
        self,
        req: NormalizedPermissionRequest,
        reason: str,
        safe_emit: EventCallback,
        *,
        timeout_sec: Optional[float] = None,
    ) -> str:
        """Check session grant cache; otherwise emit permission_requested and wait up to independent TTL."""
        if "allow_once" not in req.supported_decisions:
            return "unsupported"

        approval_key = make_session_approval_key(req)
        if req.session_id and approval_key in self._session_grants.get(req.session_id, set()):
            return "allow_session"

        request_id = f"perm_{uuid.uuid4().hex[:10]}"
        fut: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        ttl = max(0.05, float(timeout_sec if timeout_sec is not None else self.approval_timeout_sec))
        now_mono = time.monotonic()
        expires_at_iso = (datetime.now(timezone.utc) + timedelta(seconds=ttl)).isoformat()

        display_payload = self.build_display_payload(
            request_id=request_id,
            req=req,
            reason=reason,
            expires_at_iso=expires_at_iso,
        )
        entry = _PendingPermissionEntry(
            request_id=request_id,
            workspace_id=req.workspace_id,
            turn_id=req.turn_id,
            session_id=req.session_id,
            approval_key=approval_key,
            supported_decisions=req.supported_decisions,
            future=fut,
            display_payload=display_payload,
            created_at_mono=now_mono,
            expires_at_mono=now_mono + ttl,
        )
        self._pending[request_id] = entry
        try:
            remaining = lambda: max(0.0, entry.expires_at_mono - time.monotonic())
            await asyncio.wait_for(safe_emit("permission_requested", dict(display_payload)), remaining())
            return await asyncio.wait_for(fut, remaining())
        except asyncio.TimeoutError:
            self._pending.pop(request_id, None)
            if not fut.done():
                fut.set_result("expired")
            try:
                await asyncio.wait_for(safe_emit("permission_resolved", {
                    "request_id": request_id, "turn_id": req.turn_id, "decision": "expired",
                }), timeout=min(ttl, 1.0))
            except asyncio.TimeoutError:
                pass
            return "expired"
        except asyncio.CancelledError:
            if self._pending.pop(request_id, None) is not None:
                # A server can withdraw an approval independently of the turn.
                try:
                    await asyncio.wait_for(safe_emit("permission_resolved", {
                        "request_id": request_id, "turn_id": req.turn_id, "decision": "cancelled",
                    }), timeout=1.0)
                except Exception:
                    pass
            raise
        finally:
            self._pending.pop(request_id, None)
            if not fut.done():
                fut.set_result("cancelled")

    async def resolve(
        self,
        *,
        request_id: str,
        decision: PermissionDecision,
        turn_id: str = "",
        workspace_id: str = "",
        project_root: str = "",
        emit: EventCallback,
    ) -> Dict[str, Any]:
        entry = self._pending.get(request_id)
        if entry is None or entry.future.done() or time.monotonic() >= entry.expires_at_mono:
            self._pending.pop(request_id, None)
            if entry is not None and not entry.future.done():
                entry.future.set_result("expired")
                await emit("permission_resolved", {"request_id": request_id, "turn_id": entry.turn_id,
                                                   "decision": "expired", "workspace_id": entry.workspace_id})
            return {
                "ok": False,
                "resolved": False,
                "request_id": request_id,
                "error": "该权限请求已处理或已过期。",
            }
        if turn_id and turn_id != entry.turn_id:
            return {
                "ok": False,
                "resolved": False,
                "request_id": request_id,
                "error": f"权限请求所属轮次不匹配（期望 {entry.turn_id}）。",
            }
        if workspace_id and entry.workspace_id and workspace_id != entry.workspace_id:
            return {
                "ok": False,
                "resolved": False,
                "request_id": request_id,
                "error": "工程已切换，该权限请求已失效。",
            }
        if decision not in entry.supported_decisions:
            return {
                "ok": False,
                "resolved": False,
                "request_id": request_id,
                "error": f"底层协议不支持该授权选项：{decision}",
            }

        self._pending.pop(request_id, None)
        if decision == "allow_session" and entry.session_id:
            self._session_grants.setdefault(entry.session_id, set()).add(entry.approval_key)
        if not entry.future.done():
            entry.future.set_result(decision)

        await emit(
            "permission_resolved",
            {
                "request_id": request_id,
                "turn_id": entry.turn_id,
                "decision": decision,
                "project_root": project_root,
                "workspace_id": workspace_id or entry.workspace_id,
            },
        )
        return {
            "ok": True,
            "resolved": True,
            "request_id": request_id,
            "turn_id": entry.turn_id,
            "decision": decision,
        }

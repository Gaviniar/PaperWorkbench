"""T3 Code-inspired Provider Adapter contracts, dynamic model/quota telemetry, and registry."""
from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence

from app.models.schemas import ProviderInfo, ProviderQuota
from app.services.permissions import NormalizedPermissionRequest, redact_sensitive_text
from app.services.process_utils import normalize_agent_path

EventCallback = Callable[[str, Dict[str, Any]], Awaitable[None]]
PermissionRequestCallback = Callable[[NormalizedPermissionRequest, str], Awaitable[str]]


def classify_tool_kind(name: str, detail: str = "", explicit_kind: str = "") -> str:
    """Normalize heterogeneous ACP/Codex/orchestrator tool names into UI timeline categories."""
    ek = (explicit_kind or "").strip().lower()
    if ek in ("read", "edit", "search", "compile", "check", "permission"):
        return ek
    if ek in ("write", "patch", "modify", "create", "delete", "file_change", "filechange"):
        return "edit"
    if ek in ("grep", "find", "list", "glob"):
        return "search"
    if ek in ("view", "inspect", "open"):
        return "read"

    combined = f"{name or ''} {detail or ''}".lower()
    if "permission" in combined or "approval" in combined:
        return "permission"
    if any(tok in combined for tok in ("compile", "latexmk", "pdflatex", "xelatex", "lualatex", "build")):
        return "compile"
    if any(tok in combined for tok in ("static_paper_check", "check", "lint", "audit", "verify")):
        return "check"
    if any(
        tok in combined
        for tok in ("edit", "write", "patch", "replace", "filechange", "apply_patch", "create_file", "auto_repair")
    ):
        return "edit"
    if any(tok in combined for tok in ("grep", "search", "find", "glob", "list_dir", "ls", "rg")):
        return "search"
    if any(tok in combined for tok in ("read", "view", "open", "cat", "head", "tail", "inspect")):
        return "read"
    return "other"


def extract_relative_tool_file(raw_candidates: Sequence[str], cwd: Path) -> str:
    """Return the first candidate path residing strictly inside cwd as a POSIX relative path."""
    cwd_res = cwd.resolve()
    for raw in raw_candidates:
        cleaned = normalize_agent_path(raw)
        if not cleaned:
            continue
        try:
            p = Path(cleaned)
            resolved = p.resolve() if p.is_absolute() else (cwd_res / p).resolve()
        except OSError:
            continue
        if resolved == cwd_res:
            continue
        if cwd_res in resolved.parents:
            rel = resolved.relative_to(cwd_res).as_posix()
            if rel and not rel.startswith(".."):
                return rel
    return ""


_RAW_PATH_TOKEN_RE = re.compile(
    r"(?:file://[^\s\"'`]+|/+[A-Za-z]:[\\/][^\s\"'`]+|[A-Za-z]:[\\/][^\s\"'`]+)",
    re.IGNORECASE,
)


def clean_tool_display(name: str, detail: str, rel_file: str, cwd: Path) -> tuple[str, str]:
    """Strip raw URI/leading-slash absolute paths and redundant filename repetition from tool titles/details."""
    cwd_res = cwd.resolve()

    def _rewrite_paths(text: str) -> str:
        if not text:
            return ""

        def _repl(m: re.Match[str]) -> str:
            tok = m.group(0)
            norm = normalize_agent_path(tok)
            if not norm:
                return tok
            try:
                p = Path(norm)
                resolved = p.resolve() if p.is_absolute() else (cwd_res / p).resolve()
                if cwd_res in resolved.parents:
                    return resolved.relative_to(cwd_res).as_posix()
            except OSError:
                pass
            return norm

        return _RAW_PATH_TOKEN_RE.sub(_repl, text).strip()

    clean_name = _rewrite_paths(redact_sensitive_text(name or "tool")[0])
    clean_detail = _rewrite_paths(redact_sensitive_text(detail or "")[0])

    if rel_file:
        rel_posix = rel_file.replace("\\", "/")
        base_name = Path(rel_posix).name
        # Turn "File main.tex" / "Read sections/intro.tex" / "Edit main.tex" into concise verb when chip shows rel_file
        for candidate in (rel_posix, base_name):
            if not candidate:
                continue
            m = re.match(
                rf"^([A-Za-z][A-Za-z0-9 _.-]{{0,32}}?)(?:\s+|:\s*){re.escape(candidate)}\??$",
                clean_name,
                re.IGNORECASE,
            )
            if m and m.group(1).strip():
                clean_name = m.group(1).strip()
                break

        # Suppress redundant detail that only repeats the tool name and/or rel_file
        norm_det = clean_detail.strip().rstrip("?").strip()
        norm_name = clean_name.strip().rstrip("?").strip()
        redundant_details = {
            "",
            norm_name.lower(),
            rel_posix.lower(),
            base_name.lower(),
            f"{norm_name} {rel_posix}".lower(),
            f"{norm_name}: {rel_posix}".lower(),
            f"{norm_name} {base_name}".lower(),
            f"{norm_name}: {base_name}".lower(),
        }
        if norm_det.lower() in redundant_details:
            clean_detail = ""
    else:
        if clean_detail.strip().lower() == clean_name.strip().lower():
            clean_detail = ""

    return clean_name or "tool", clean_detail[:160]


def _extract_text_fragments(value: Any, *, depth: int = 0) -> List[str]:
    if value is None or depth > 4:
        return []
    if isinstance(value, str):
        s = value.strip()
        return [s] if s else []
    if isinstance(value, dict):
        out: List[str] = []
        for key in (
            "error",
            "message",
            "detail",
            "reason",
            "stderr",
            "combinedOutput",
            "combined_output",
            "aggregatedOutput",
            "output",
            "text",
            "content",
        ):
            if key in value and value[key] is not None:
                out.extend(_extract_text_fragments(value[key], depth=depth + 1))
                if out:
                    break
        return out
    if isinstance(value, (list, tuple)):
        out: List[str] = []
        for item in value:
            out.extend(_extract_text_fragments(item, depth=depth + 1))
            if len(out) >= 3:
                break
        return out
    return []


def extract_tool_exit_code(payload: Dict[str, Any]) -> Optional[int]:
    """Extract numeric exit code from ACP rawOutput or Codex tool completion payload."""
    sources: List[Dict[str, Any]] = [payload]
    raw_out = payload.get("rawOutput")
    if isinstance(raw_out, dict):
        sources.append(raw_out)
    for src in sources:
        for key in ("exitCode", "exit_code"):
            val = src.get(key)
            if isinstance(val, int) and not isinstance(val, bool):
                return val
    return None


def extract_tool_failure_detail(payload: Dict[str, Any]) -> str:
    """Extract a concise, redacted runtime error summary from a failed ACP or Codex tool event."""
    if not isinstance(payload, dict):
        return ""
    fragments: List[str] = []
    for key in ("error", "rawOutput", "content", "stderr", "aggregatedOutput", "output", "message"):
        if key in payload and payload[key] is not None:
            fragments.extend(_extract_text_fragments(payload[key]))
            if fragments:
                break
    summary = ""
    for frag in fragments:
        lines = [ln.strip() for ln in frag.splitlines() if ln.strip()]
        if lines:
            # Prefer last non-empty error line when command output contains multi-line logs
            picked = lines[-1] if len(lines) > 3 else " | ".join(lines)
            summary = re.sub(r"\s+", " ", picked).strip()
            if summary:
                break
    exit_code = extract_tool_exit_code(payload)
    if exit_code is not None and exit_code != 0:
        if summary and f"exit code {exit_code}" not in summary.lower():
            summary = f"exit code {exit_code}: {summary}"
        elif not summary:
            summary = f"命令退出码 {exit_code}"
    if not summary:
        return ""
    safe, _ = redact_sensitive_text(summary)
    return safe[:240]


@dataclass
class ProviderTurnResult:
    ok: bool
    final_message: str = ""
    session_id: str = ""
    stop_reason: str = "completed"
    error: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    session_resumed: bool = False


class ProviderAdapter(ABC):
    """Uniform provider contract decoupling orchestration/UI from CLI protocols."""

    provider_id: str
    display_name: str
    protocol: str
    supports_native_resume: bool = False

    @abstractmethod
    async def probe(self, force_refresh: bool = False) -> ProviderInfo:
        """Check local CLI installation, auth state, and dynamically fetched models/efforts."""

    async def get_quota(self, force_refresh: bool = False) -> ProviderQuota:
        """Fetch live quota / rate-limit telemetry or session token counts."""
        return ProviderQuota(provider_id=self.provider_id, supported=False)

    async def trigger_login(self) -> Dict[str, Any]:
        """Launch interactive browser login flow if supported."""
        return {"ok": False, "message": "此 Provider 无需命令行登录，请在设置中配置 API Key。"}

    @abstractmethod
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
        """Execute one agent turn inside cwd, streaming normalized events."""

    @abstractmethod
    async def interrupt(self, turn_id: str) -> None:
        """Cancel an in-flight turn gracefully."""

    async def steer(
        self,
        turn_id: str,
        prompt: str,
        image_paths: Sequence[Path] = (),
    ) -> bool:
        """Inject real-time follow-up guidance into an actively running turn."""
        return False

    async def close_session(self, session_id: str) -> None:
        """Release any warm subprocess/state associated with a chat session."""
        return None

    async def close_all_sessions(self) -> None:
        """Release all warm provider subprocesses (e.g. project switch or shutdown)."""
        return None


class ProviderRegistry:
    """Registry of isolated local provider adapter instances."""

    def __init__(self) -> None:
        self._adapters: Dict[str, ProviderAdapter] = {}

    def register(self, adapter: ProviderAdapter) -> None:
        self._adapters[adapter.provider_id] = adapter

    def get(self, provider_id: str) -> ProviderAdapter:
        if provider_id not in self._adapters:
            raise KeyError(f"Unknown provider: {provider_id}")
        return self._adapters[provider_id]

    async def list_providers(self, force_refresh: bool = False) -> List[ProviderInfo]:
        adapters = list(self._adapters.values())
        if not adapters:
            return []
        return list(
            await asyncio.gather(*(adapter.probe(force_refresh=force_refresh) for adapter in adapters))
        )

    async def close_session(self, session_id: str) -> None:
        # Detach all warm handles together, before awaiting any slow shutdown.
        await asyncio.gather(*(adapter.close_session(session_id) for adapter in self._adapters.values()))

    async def close_all_sessions(self) -> None:
        for adapter in list(self._adapters.values()):
            try:
                await adapter.close_all_sessions()
            except Exception:
                pass

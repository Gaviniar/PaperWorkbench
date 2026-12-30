"""T3 Code-inspired Provider Adapter contracts, dynamic model/quota telemetry, and registry."""
from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence

from app.models.schemas import ProviderInfo, ProviderQuota

EventCallback = Callable[[str, Dict[str, Any]], Awaitable[None]]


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
        cleaned = (raw or "").strip().strip("\"'`")
        if not cleaned:
            continue
        if cleaned.startswith("file://"):
            cleaned = cleaned[7:]
            if re.match(r"^/[A-Za-z]:", cleaned):
                cleaned = cleaned[1:]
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
        for adapter in list(self._adapters.values()):
            try:
                await adapter.close_session(session_id)
            except Exception:
                pass

    async def close_all_sessions(self) -> None:
        for adapter in list(self._adapters.values()):
            try:
                await adapter.close_all_sessions()
            except Exception:
                pass

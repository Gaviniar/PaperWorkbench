"""T3 Code-inspired Provider Adapter contracts, dynamic model/quota telemetry, and registry."""
from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence

from app.models.schemas import ProviderInfo, ProviderQuota

EventCallback = Callable[[str, Dict[str, Any]], Awaitable[None]]


@dataclass
class ProviderTurnResult:
    ok: bool
    final_message: str = ""
    session_id: str = ""
    stop_reason: str = "completed"
    error: str = ""
    input_tokens: int = 0
    output_tokens: int = 0


class ProviderAdapter(ABC):
    """Uniform provider contract decoupling orchestration/UI from CLI protocols."""

    provider_id: str
    display_name: str
    protocol: str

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

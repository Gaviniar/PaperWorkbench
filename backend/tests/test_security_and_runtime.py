"""Regression tests for localhost CORS/Origin hardening, parallel provider probing,
strict agy auth status, short-session follow-up memory, multimodal Mark screenshots, and external watchfiles sync."""
from __future__ import annotations

import asyncio
import json
import shutil
import time
from pathlib import Path
from typing import List, Optional, Sequence

import pytest
from fastapi.testclient import TestClient

from app.config import DEFAULT_DEMO_DIR
from app.models.schemas import AgentTurnRequest, ProviderInfo
from app.services.agents.acp_adapter import AcpAdapter
from app.services.agents.base import ProviderAdapter, ProviderRegistry, ProviderTurnResult
from app.services.marks import compose_batch_marks_checklist
from app.services.orchestrator import AgentOrchestrator
from app.services.project import ProjectManager
from app.services.settings_store import DEFAULT_AGY_APP_DATA_DIR, SettingsStore


def test_localhost_cors_and_origin_enforcement():
    from app.main import app

    with TestClient(app) as client:
        # 1. Malicious external Origin must be blocked with 403
        r_evil = client.get("/api/health", headers={"Origin": "https://evil.attacker.example"})
        assert r_evil.status_code == 403
        assert "Forbidden Origin" in r_evil.json()["detail"]

        r_evil_mut = client.put(
            "/api/settings",
            json={"latex": {"latexmk_bin": "calc.exe"}},
            headers={"Origin": "http://malicious.site:8080"},
        )
        assert r_evil_mut.status_code == 403

        # 2. Legitimate localhost Origin is allowed and echoed (never wildcard *)
        r_ok = client.get("/api/health", headers={"Origin": "http://127.0.0.1:8765"})
        assert r_ok.status_code == 200
        assert r_ok.headers.get("access-control-allow-origin") == "http://127.0.0.1:8765"

        r_dev = client.get("/api/health", headers={"Origin": "http://localhost:5173"})
        assert r_dev.status_code == 200
        assert r_dev.headers.get("access-control-allow-origin") == "http://localhost:5173"

        # 3. Same-origin / CLI / MCP requests without Origin header remain allowed
        r_no_origin = client.get("/api/health")
        assert r_no_origin.status_code == 200


@pytest.mark.asyncio
async def test_provider_registry_probes_in_parallel():
    class SlowAdapter(ProviderAdapter):
        protocol = "dummy"

        def __init__(self, pid: str) -> None:
            self.provider_id = pid
            self.display_name = pid

        async def probe(self, force_refresh: bool = False) -> ProviderInfo:
            await asyncio.sleep(0.25)
            return ProviderInfo(
                id=self.provider_id,
                name=self.display_name,
                protocol=self.protocol,
                available=True,
                authenticated=True,
                status_message="ok",
            )

        async def run_turn(self, **kwargs) -> ProviderTurnResult:
            return ProviderTurnResult(ok=True)

        async def interrupt(self, turn_id: str) -> None:
            return None

    reg = ProviderRegistry()
    for i in range(3):
        reg.register(SlowAdapter(f"p{i}"))

    t0 = time.monotonic()
    infos = await reg.list_providers(force_refresh=True)
    elapsed = time.monotonic() - t0
    assert len(infos) == 3
    # Serial execution would take >= 0.75s; parallel gather completes in ~0.25s
    assert elapsed < 0.60, f"Expected parallel probe (<0.6s), took {elapsed:.3f}s"


@pytest.mark.asyncio
async def test_acp_adapter_strict_auth_ignores_nonempty_dir(tmp_path: Path, monkeypatch):
    # Create a non-empty custom dir to ensure old `has_isolated_state` bug never false-positives
    custom_dir = tmp_path / "agy-custom"
    custom_dir.mkdir()
    (custom_dir / "random_junk.txt").write_text("not credentials", encoding="utf-8")

    adapter = AcpAdapter(
        provider_id="agy",
        display_name="Antigravity",
        binary="agy",
        app_data_dir_getter=lambda: str(custom_dir),
    )

    monkeypatch.setattr("app.services.agents.acp_adapter.shutil.which", lambda _b: "C:/fake/agy.exe")

    async def _fake_run_cli(args, timeout=8.0):
        if list(args) == ["login", "--status"]:
            return 1, "Error: not signed in; run 'agy login' to sign in"
        return 1, ""

    monkeypatch.setattr(adapter, "_run_cli", _fake_run_cli)
    info = await adapter.probe(force_refresh=True)
    assert info.available is True
    assert info.authenticated is False
    assert "agy login" in info.status_message

    # Verify legacy ~/.paper-workbench/agy-data migrates cleanly to "" in schema v3
    cfg_file = tmp_path / "settings.json"
    cfg_file.write_text(
        json.dumps({"schema_version": 2, "providers": {"agy_app_data_dir": str(DEFAULT_AGY_APP_DATA_DIR)}}),
        encoding="utf-8",
    )
    store = SettingsStore(path=cfg_file)
    assert store.settings.schema_version == 3
    assert store.settings.providers.agy_app_data_dir == ""


@pytest.mark.asyncio
async def test_short_session_followup_memory_and_multimodal_mark_screenshots(tmp_path: Path):
    class CapturingAdapter(ProviderAdapter):
        provider_id = "cap"
        display_name = "Cap"
        protocol = "dummy"

        def __init__(self) -> None:
            self.prompts: List[str] = []
            self.received_images: List[List[Path]] = []

        async def probe(self, force_refresh: bool = False) -> ProviderInfo:
            return ProviderInfo(
                id="cap",
                name="Cap",
                protocol="dummy",
                available=True,
                authenticated=True,
                status_message="ok",
            )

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
            emit,
        ) -> ProviderTurnResult:
            self.prompts.append(prompt)
            self.received_images.append(list(image_paths or []))
            reply = f"Answer for turn {len(self.prompts)}: key variable is alpha_k."
            await emit("message_delta", {"delta": reply})
            return ProviderTurnResult(ok=True, final_message=reply, session_id=session_id or "s1")

        async def interrupt(self, turn_id: str) -> None:
            return None

    proj = tmp_path / "mem_paper"
    shutil.copytree(DEFAULT_DEMO_DIR, proj, ignore=shutil.ignore_patterns(".paper-workbench"))
    pm = ProjectManager(settings_store=SettingsStore(path=tmp_path / "settings.json"))
    pm.open_project(proj)
    assert pm.db is not None

    # Create a real cropped PNG thumbnail attached to a Mark
    thumb = proj / ".paper-workbench" / "thumbs" / "mark_fig1.png"
    thumb.parent.mkdir(parents=True, exist_ok=True)
    thumb.write_bytes(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc```\x00\x00\x00\x04\x00\x01\xf6\x178U\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    mk = pm.db.create_mark(
        source="pdf_region",
        file_path="sections/intro.tex",
        start_line=4,
        end_line=4,
        block_id="",
        selected_text="[框选区域 P1]",
        raw_tex="Modern research writing...",
        instruction="核对框选图中的纵轴单位",
        pdf_boxes=[],
        confidence="block",
        doc_revision=1,
        thumbnail_path=str(thumb),
    )

    checklist = compose_batch_marks_checklist([mk], proj)
    assert "Visual Crop Screenshot:" in checklist
    assert str(thumb.resolve()) in checklist

    reg = ProviderRegistry()
    cap = CapturingAdapter()
    reg.register(cap)
    orch = AgentOrchestrator(pm, reg)

    async def _noop_emit(_t, _p):
        return None

    # Turn 1 (ask with Mark screenshot)
    await orch.execute_turn(
        AgentTurnRequest(
            provider="cap",
            mode="ask",
            prompt="解释图中曲线含义",
            mark_ids=[mk["id"]],
            session_id="sess_follow_1",
            new_session=True,
        ),
        _noop_emit,
    )
    assert len(cap.received_images[0]) == 1
    assert cap.received_images[0][0].resolve() == thumb.resolve()
    assert "[Attached Visual Screenshots" in cap.prompts[0]
    assert "[Recent Short-Session History" not in cap.prompts[0]

    # Turn 2 (follow-up in SAME short session => must carry Turn 1 history!)
    await orch.execute_turn(
        AgentTurnRequest(
            provider="cap",
            mode="ask",
            prompt="刚才提到的变量量纲是什么？",
            session_id="sess_follow_1",
            new_session=False,
        ),
        _noop_emit,
    )
    assert "[Recent Short-Session History" in cap.prompts[1]
    assert "alpha_k" in cap.prompts[1]
    assert "解释图中曲线含义" in cap.prompts[1]

    # Turn 3 (fresh short session => must NOT inject old session history!)
    await orch.execute_turn(
        AgentTurnRequest(
            provider="cap",
            mode="ask",
            prompt="全新话题",
            session_id="sess_follow_1",
            new_session=True,
        ),
        _noop_emit,
    )
    assert "[Recent Short-Session History" not in cap.prompts[2]


def test_external_tex_modification_triggers_watchfiles_sync(tmp_path: Path):
    proj = tmp_path / "watch_paper"
    shutil.copytree(DEFAULT_DEMO_DIR, proj, ignore=shutil.ignore_patterns(".paper-workbench"))

    from app.main import app, project_manager

    with TestClient(app) as client:
        r_open = client.post("/api/project/open", json={"root_dir": str(proj)})
        assert r_open.status_code == 200
        initial_rev = r_open.json()["doc_revision"]

        # Wait briefly for watchfiles task to attach, then write externally
        time.sleep(0.5)
        intro_path = proj / "sections" / "intro.tex"
        old = intro_path.read_text(encoding="utf-8")
        intro_path.write_text(old + "\n\nExternalWatcherSentinelParagraph added externally.\n", encoding="utf-8")

        # Poll briefly up to 3s for 400ms debounced watchfiles callback
        synced = False
        for _ in range(30):
            if project_manager.doc_revision > initial_rev and any(
                "ExternalWatcherSentinelParagraph" in b.skeleton_text for b in project_manager.blocks
            ):
                synced = True
                break
            time.sleep(0.1)

        assert synced, f"Expected watchfiles auto-sync (rev={project_manager.doc_revision} vs {initial_rev})"

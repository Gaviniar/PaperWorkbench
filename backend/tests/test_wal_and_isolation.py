"""WAL crash recovery, conflict isolation, cross-project guards, and session-bound invariant tests:
1. Conflict pre-check isolated from WAL journal; conflict never corrupts reject status or Undo backup
2. Real subprocess crash physical WAL recovery on open_project + single atomic SQLite commit point
3. Cross-project project_root 409 guard + atomic single-read SHA-256 + serialized save lock
4. Phase 3 candidate tree hash re-verification (.tex/.dat/binary figure) + deleted \\input compile rebuild
5. Frozen untrusted local Ollama TranslationBatchConfig + full-form custom api_key_env origin detachment
6. Cancel timeout truthfulness, pending_review immunity, single-pending-proposal guard, & session-bound reanchor_open_marks
"""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from app.config import DEFAULT_DEMO_DIR, TranslationSettings
from app.models.schemas import CompileResult, HighlightBox, McpEditItem, McpProposeEditRequest, SyncForwardResponse
from app.services.agents.base import ProviderAdapter, ProviderRegistry, ProviderTurnResult
from app.services.latex_parser import parse_project
from app.services.marks import reanchor_open_marks
from app.services.orchestrator import AgentOrchestrator, RunningTurnHandle
from app.services.project import ProjectManager
from app.services.settings_store import ProjectsRegistry, SettingsStore
from app.services.staging import (
    STAGING_TEXT_EXTENSIONS,
    compute_dir_tree_hash,
)
from app.services.translator import IncrementalTranslator

BACKEND_DIR = Path(__file__).resolve().parents[1]


def _make_mark(db, *, file_path: str = "sections/intro.tex", instruction: str = "Polish", raw_tex: str = "Modern research writing") -> Dict[str, Any]:
    return db.create_mark(
        source="source",
        file_path=file_path,
        start_line=1,
        end_line=2,
        block_id="",
        selected_text="Modern research writing",
        raw_tex=raw_tex,
        instruction=instruction,
        pdf_boxes=[],
        confidence="exact",
        doc_revision=1,
    )


def _copy_demo(tmp_path: Path, name: str) -> Path:
    dest = tmp_path / name
    shutil.copytree(DEFAULT_DEMO_DIR, dest, ignore=shutil.ignore_patterns(".paper-workbench"))
    return dest


def _make_pm(tmp_path: Path, proj_dir: Path, suffix: str = "") -> ProjectManager:
    tag = suffix or proj_dir.name
    store = SettingsStore(path=tmp_path / f"settings_{tag}.json")
    registry = ProjectsRegistry(path=tmp_path / f"projects_{tag}.json")
    pm = ProjectManager(settings_store=store, projects_registry=registry)
    pm.open_project(proj_dir)
    return pm


class _EmitSpy:
    def __init__(self) -> None:
        self.events: List[tuple[str, Dict[str, Any]]] = []

    async def __call__(self, ev_type: str, payload: Dict[str, Any]) -> None:
        self.events.append((ev_type, payload))


# ---------------------------------------------------------------------------
# 1. Conflict pre-check isolated from WAL journal; reject & Undo integrity
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r4_1_conflict_isolated_from_wal_and_reject_or_undo_integrity(tmp_path: Path, monkeypatch):
    # Subcase A: Conflict -> reject_turn MUST mark status="rejected" (NOT partially_accepted!)
    proj_a = _copy_demo(tmp_path, "r4_1_subcase_a")
    pm_a = _make_pm(tmp_path, proj_a, "r4_1a")
    orch_a = AgentOrchestrator(pm_a, ProviderRegistry())
    emit = _EmitSpy()
    assert pm_a.db is not None

    intro_a = proj_a / "sections/intro.tex"
    orig_a = intro_a.read_text(encoding="utf-8")
    prop_a = await orch_a.propose_external_edit(
        McpProposeEditRequest(
            summary="Conflict reject test",
            edits=[McpEditItem(file="sections/intro.tex", search="Modern research writing", replace="Proposed C")],
        ),
        emit,
    )
    assert prop_a.ok is True
    tid_a = prop_a.turn_id

    # External edit to B before accept
    intro_a.write_text(orig_a.replace("Modern research writing", "External B"), encoding="utf-8")
    res_conflict = await orch_a.accept_turn(tid_a)
    assert res_conflict["ok"] is False
    assert "sections/intro.tex" in res_conflict["conflicts"]

    row_a = pm_a.db.get_turn(tid_a)
    assert row_a is not None
    assert row_a["status"] == "pending_review"
    assert row_a["wal_journal_json"] == ""
    assert json.loads(row_a["backup_files_json"]) == {}
    assert json.loads(row_a["post_accept_hashes_json"]) == {}

    rej = await orch_a.reject_turn(tid_a)
    assert rej["status"] == "rejected"
    assert rej["has_accepted_files"] is False

    # Subcase B: Conflict on B -> revert to A -> second accept succeeds -> undo restores EXACT A (never B!)
    proj_b = _copy_demo(tmp_path, "r4_1_subcase_b")
    pm_b = _make_pm(tmp_path, proj_b, "r4_1b")
    orch_b = AgentOrchestrator(pm_b, ProviderRegistry())
    assert pm_b.db is not None

    async def _fast_ok_compile(*args, **kwargs) -> CompileResult:
        return CompileResult(ok=True, engine="pdflatex", page_count=2, summary_text="ok")

    monkeypatch.setattr(pm_b, "compile", _fast_ok_compile)

    intro_b = proj_b / "sections/intro.tex"
    orig_b_bytes = intro_b.read_bytes()
    orig_b = orig_b_bytes.decode("utf-8")
    prop_b = await orch_b.propose_external_edit(
        McpProposeEditRequest(
            summary="Conflict retry undo test",
            edits=[McpEditItem(file="sections/intro.tex", search="Modern research writing", replace="Proposed C")],
        ),
        emit,
    )
    assert prop_b.ok is True
    tid_b = prop_b.turn_id

    # External edit B -> conflict
    intro_b.write_bytes(orig_b.replace("Modern research writing", "External B").encode("utf-8"))
    c_res = await orch_b.accept_turn(tid_b)
    assert c_res["ok"] is False
    assert "sections/intro.tex" in c_res["conflicts"]
    assert json.loads(pm_b.db.get_turn(tid_b)["backup_files_json"]) == {}  # type: ignore[index]

    # Revert external edit byte-for-byte back to exact A -> accept succeeds
    intro_b.write_bytes(orig_b_bytes)
    ok_res = await orch_b.accept_turn(tid_b)
    assert ok_res["ok"] is True
    assert "Proposed C" in intro_b.read_text(encoding="utf-8")

    # Undo MUST restore exact A byte-for-byte (NEVER polluted B)
    undo_res = await orch_b.undo_last_turn(force=False)
    assert undo_res["ok"] is True
    assert intro_b.read_bytes() == orig_b_bytes


# ---------------------------------------------------------------------------
# 2. Real subprocess crash physical WAL recovery + single atomic commit point
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r4_2_real_subprocess_crash_recovers_disk_and_single_commit_point(tmp_path: Path, monkeypatch):
    # Part A: Real child Python process crashes via os._exit(99) AFTER writing disk & BEFORE DB commit
    proj_crash = _copy_demo(tmp_path, "r4_2_subprocess_crash")
    intro_crash = proj_crash / "sections/intro.tex"
    orig_intro = intro_crash.read_text(encoding="utf-8")
    settings_path = tmp_path / "r4_2_settings.json"
    projects_path = tmp_path / "r4_2_projects.json"

    crash_script = f"""
import asyncio, os
from pathlib import Path
from app.models.schemas import McpEditItem, McpProposeEditRequest
from app.services.agents.base import ProviderRegistry
from app.services.orchestrator import AgentOrchestrator
from app.services.project import ProjectManager
from app.services.settings_store import ProjectsRegistry, SettingsStore

async def main():
    pm = ProjectManager(
        settings_store=SettingsStore(path=Path({str(settings_path)!r})),
        projects_registry=ProjectsRegistry(path=Path({str(projects_path)!r})),
    )
    pm.open_project(Path({str(proj_crash)!r}))
    orch = AgentOrchestrator(pm, ProviderRegistry())

    async def noop_emit(_t, _p):
        pass

    prop = await orch.propose_external_edit(
        McpProposeEditRequest(
            summary="Subprocess crash WAL test",
            edits=[McpEditItem(
                file="sections/intro.tex",
                search="Modern research writing",
                replace="CRASH MID ACCEPT UNCOMMITTED",
            )],
        ),
        noop_emit,
    )
    assert prop.ok, prop.error

    # Simulate abrupt hard crash (SIGKILL / power loss) right AFTER disk write & BEFORE SQLite commit!
    def _hard_crash(*args, **kwargs):
        os._exit(99)

    pm.db.commit_turn_accept_state = _hard_crash
    await orch.accept_turn(prop.turn_id)

asyncio.run(main())
"""
    proc = subprocess.run(
        [sys.executable, "-c", crash_script],
        cwd=str(BACKEND_DIR),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 99, f"Expected hard exit 99, got {proc.returncode}: {proc.stderr}"

    # Verify the disk file really WAS overwritten prior to crash
    assert "CRASH MID ACCEPT UNCOMMITTED" in intro_crash.read_text(encoding="utf-8")

    # Re-open project in a brand-new ProjectManager -> WAL recovery MUST physically restore disk + staging!
    pm_recovered = ProjectManager(
        settings_store=SettingsStore(path=settings_path),
        projects_registry=ProjectsRegistry(path=projects_path),
    )
    pm_recovered.open_project(proj_crash)
    assert pm_recovered.db is not None

    # Physical file on disk MUST be restored byte-for-byte to original pre-accept content!
    assert intro_crash.read_text(encoding="utf-8") == orig_intro

    # Turn row MUST be cleanly back to pending_review with cleared WAL journal and intact staging!
    with pm_recovered.db.connect() as conn:
        turns = conn.execute("SELECT * FROM agent_turns").fetchall()
    assert len(turns) == 1
    row = dict(turns[0])
    assert row["status"] == "pending_review"
    assert row["wal_journal_json"] == ""
    assert json.loads(row["backup_files_json"]) == {}
    staging_intro = Path(row["staging_dir"]) / "sections/intro.tex"
    assert staging_intro.exists()
    assert "CRASH MID ACCEPT UNCOMMITTED" in staging_intro.read_text(encoding="utf-8")

    # Part B: Single commit point — failure in post-commit safe_discard_staging NEVER rolls back disk!
    proj_commit = _copy_demo(tmp_path, "r4_2_single_commit")
    pm_c = _make_pm(tmp_path, proj_commit, "r4_2_commit")
    orch_c = AgentOrchestrator(pm_c, ProviderRegistry())
    emit = _EmitSpy()
    assert pm_c.db is not None

    async def _fast_ok_compile(*args, **kwargs) -> CompileResult:
        return CompileResult(ok=True, engine="pdflatex", page_count=2, summary_text="ok")

    monkeypatch.setattr(pm_c, "compile", _fast_ok_compile)

    mark = _make_mark(pm_c.db, instruction="Tighten opening sentence")
    prop_c = await orch_c.propose_external_edit(
        McpProposeEditRequest(
            summary="Atomic commit test",
            edits=[McpEditItem(file="sections/intro.tex", search="Modern research writing", replace="Committed text")],
        ),
        emit,
    )
    assert prop_c.ok is True
    tid_c = prop_c.turn_id
    # Bind the mark to this turn as in_review
    pm_c.db.bind_marks_to_turn([mark["id"]], tid_c, status="in_review")

    def _boom_discard(*_args, **_kwargs) -> None:
        raise OSError("Simulated post-commit staging cleanup error")

    monkeypatch.setattr("app.services.orchestrator.safe_discard_staging", _boom_discard)

    res_c = await orch_c.accept_turn(tid_c)
    assert res_c["ok"] is True
    # Disk MUST retain committed content (NO rollback after DB commit!)
    assert "Committed text" in (proj_commit / "sections/intro.tex").read_text(encoding="utf-8")
    row_c = pm_c.db.get_turn(tid_c)
    assert row_c is not None
    assert row_c["status"] == "accepted"
    assert row_c["wal_journal_json"] == ""
    assert int(row_c["accept_seq"]) > 0
    # Bound mark MUST have been atomically resolved inside the exact same DB commit!
    refreshed_mark = pm_c.db.get_mark(mark["id"])
    assert refreshed_mark is not None and refreshed_mark["status"] == "resolved"


# ---------------------------------------------------------------------------
# 3. Cross-project project_root 409 guard & atomic single-read SHA-256
# ---------------------------------------------------------------------------
def test_r4_3_cross_project_root_409_and_single_read_atomic_hash(tmp_path: Path, monkeypatch):
    proj_a = _copy_demo(tmp_path, "r4_3_proj_a")
    proj_b = _copy_demo(tmp_path, "r4_3_proj_b")
    # Both projects have byte-for-byte identical main.tex!
    orig_b_main = (proj_b / "main.tex").read_text(encoding="utf-8")
    assert (proj_a / "main.tex").read_text(encoding="utf-8") == orig_b_main

    from app.main import app

    with TestClient(app) as client:
        assert client.post("/api/project/open", json={"root_dir": str(proj_a)}).status_code == 200

        # Track read_bytes calls on main.tex to verify single atomic read for hash + decode
        read_bytes_count = 0
        orig_read_bytes = Path.read_bytes

        def _counting_read_bytes(self: Path) -> bytes:
            nonlocal read_bytes_count
            if self.name == "main.tex" and self.parent.resolve() == proj_a.resolve():
                read_bytes_count += 1
            return orig_read_bytes(self)

        monkeypatch.setattr(Path, "read_bytes", _counting_read_bytes)
        r_read = client.get("/api/files/read", params={"file": "main.tex", "project_root": str(proj_a)})
        assert r_read.status_code == 200
        assert read_bytes_count == 1
        sha_a = r_read.json()["sha256"]

        # Mismatched project_root on read returns 409
        r_wrong_read = client.get("/api/files/read", params={"file": "main.tex", "project_root": str(proj_b)})
        assert r_wrong_read.status_code == 409

        # Switch backend to Project B
        assert client.post("/api/project/open", json={"root_dir": str(proj_b)}).status_code == 200

        # Stale tab from Project A tries to save using identical SHA-256 (and even force=True!) -> MUST 409!
        r_stale_save = client.post(
            "/api/files/save",
            json={
                "file": "main.tex",
                "content": "% CORRUPTED FROM PROJECT A TAB\n",
                "recompile": False,
                "expected_sha256": sha_a,
                "force": False,
                "project_root": str(proj_a),
            },
        )
        assert r_stale_save.status_code == 409
        assert (proj_b / "main.tex").read_text(encoding="utf-8") == orig_b_main

        r_stale_force = client.post(
            "/api/files/save",
            json={
                "file": "main.tex",
                "content": "% FORCED CORRUPTION FROM PROJECT A TAB\n",
                "recompile": False,
                "expected_sha256": sha_a,
                "force": True,
                "project_root": str(proj_a),
            },
        )
        assert r_stale_force.status_code == 409
        assert (proj_b / "main.tex").read_text(encoding="utf-8") == orig_b_main


# ---------------------------------------------------------------------------
# 4. Phase 3 candidate tree hash re-check (.tex/.dat/.png) + deleted \input compile
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r4_4_phase3_tree_hash_recheck_and_real_deleted_input_compile(tmp_path: Path, monkeypatch):
    # Check .dat is included in STAGING_TEXT_EXTENSIONS and binary asset hash reacts to .png change
    assert ".dat" in STAGING_TEXT_EXTENSIONS

    proj = _copy_demo(tmp_path, "r4_4_tree_hash")
    fig_path = proj / "fig_sample.png"
    fig_path.write_bytes(b"\x89PNG\r\n\x1a\nFAKE_PNG_V1")
    data_path = proj / "plot_data.dat"
    data_path.write_text("x y\n0 1\n1 2\n", encoding="utf-8")

    h1 = compute_dir_tree_hash(proj, orig_root_dir=proj)
    fig_path.write_bytes(b"\x89PNG\r\n\x1a\nFAKE_PNG_V2_LONGER")
    h2 = compute_dir_tree_hash(proj, orig_root_dir=proj)
    assert h1 != h2

    # Phase 3 re-check: mutate a .dat file AND a binary .png during paused Phase 2 compile_staging
    pm = _make_pm(tmp_path, proj, "r4_4")
    orch = AgentOrchestrator(pm, ProviderRegistry())
    emit = _EmitSpy()
    assert pm.db is not None

    orig_intro = (proj / "sections/intro.tex").read_text(encoding="utf-8")
    prop = await orch.propose_external_edit(
        McpProposeEditRequest(
            summary="Phase 3 tree re-check test",
            edits=[McpEditItem(file="sections/intro.tex", search="Modern research writing", replace="Phase3 checked")],
        ),
        emit,
    )
    assert prop.ok is True
    tid = prop.turn_id

    compile_entered = asyncio.Event()
    compile_release = asyncio.Event()

    async def _paused_compile(*args, **kwargs) -> CompileResult:
        compile_entered.set()
        await compile_release.wait()
        return CompileResult(ok=True, engine="pdflatex", page_count=2, summary_text="ok")

    monkeypatch.setattr("app.services.orchestrator.compile_staging", _paused_compile)

    # Trigger Phase 2 via override
    accept_task = asyncio.create_task(
        orch.accept_turn(
            tid,
            file_overrides={"sections/intro.tex": orig_intro.replace("Modern research writing", "Override V1")},
        )
    )
    await asyncio.wait_for(compile_entered.wait(), timeout=5.0)

    # While Phase 2 compile is in progress, mutate unrelated .dat file in real project!
    data_path.write_text("x y\n0 99\n1 100\n", encoding="utf-8")
    compile_release.set()

    res = await accept_task
    assert res["ok"] is False
    assert "build_error" in res and "发生变化" in res["build_error"]
    # Real intro.tex MUST NOT be written when Phase 3 detects compile input drift!
    assert (proj / "sections/intro.tex").read_text(encoding="utf-8") == orig_intro
    assert pm.db.get_turn(tid)["status"] == "pending_review"  # type: ignore[index]

    # Real project compile(): deleting an \input file MUST trigger forced rebuild & return ok=False (never stale PDF!)
    proj_del = _copy_demo(tmp_path, "r4_4_deleted_input")
    pm_del = _make_pm(tmp_path, proj_del, "r4_4_del")
    pm_del.set_workspace_trusted(True)
    res_initial = await pm_del.compile()
    assert res_initial.ok is True
    assert pm_del.config is not None and pm_del.config.pdf_path.exists()

    # Delete a real included .tex file -> normal compile() MUST fail and unlink stale PDF!
    (proj_del / "sections/intro.tex").unlink()
    res_after_delete = await pm_del.compile()
    assert res_after_delete.ok is False


# ---------------------------------------------------------------------------
# 5. Frozen untrusted local Ollama batch + full-form custom api_key_env isolation
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r4_5_frozen_untrusted_ollama_batch_and_full_form_custom_env_isolation(tmp_path: Path, monkeypatch):
    # Part A: Frozen TranslationBatchConfig prevents mid-batch mutation to cloud endpoint on untrusted workspace
    proj = _copy_demo(tmp_path, "r4_5_ollama")
    store = SettingsStore(path=tmp_path / "r4_5_settings.json")
    store.update(
        {
            "translation": {
                "provider": "ollama",
                "base_url": "http://127.0.0.1:11434/v1",
                "model": "qwen2.5:7b",
                "api_key": "",
                "api_key_env": "",
            }
        }
    )
    registry = ProjectsRegistry(path=tmp_path / "r4_5_projects.json")
    pm = ProjectManager(settings_store=store, projects_registry=registry)
    pm.open_project(proj)
    assert pm.is_workspace_trusted() is False
    assert pm.db is not None and pm.config is not None and pm.translator is not None

    translator = pm.translator
    # Freeze batch config for untrusted workspace (local loopback allowed)
    frozen_cfg = translator.freeze_batch_config(workspace_trusted=False)
    assert frozen_cfg.base_url == "http://127.0.0.1:11434/v1"
    assert frozen_cfg.workspace_trusted is False

    parsed_blocks, _ = parse_project(pm.config.root_dir, pm.config.main_tex)
    blocks = [b for b in parsed_blocks if b.translatable and b.skeleton_text][:2]
    assert len(blocks) == 2

    observed_urls: List[str] = []

    async def _mock_call_llm(
        self,
        user_prompt: str,
        *,
        system_prompt: Any = None,
        endpoint: Any = None,
        batch_config: Any = None,
    ) -> str:
        assert batch_config is not None
        observed_urls.append(batch_config.base_url)
        # Mid-batch, mutate global settings to cloud DeepSeek!
        if len(observed_urls) == 1:
            store.update(
                {
                    "translation": {
                        "provider": "deepseek",
                        "base_url": "https://api.deepseek.com",
                        "model": "deepseek-chat",
                    }
                }
            )
        return json.dumps({"translation": "这是严格绑定本地回环接口的中文译文。", "new_terms": []})

    monkeypatch.setattr(IncrementalTranslator, "_call_llm", _mock_call_llm)

    translated = await translator.translate_blocks_sequential_context(
        parsed_blocks,
        [b.block_id for b in blocks],
        force=True,
        batch_config=frozen_cfg,
    )
    assert len(translated) == 2
    assert len(observed_urls) >= 2
    assert all(u == "http://127.0.0.1:11434/v1" for u in observed_urls)

    # After mutation to cloud DeepSeek, a new untrusted batch MUST be blocked with PermissionError!
    with pytest.raises(PermissionError):
        translator.freeze_batch_config(workspace_trusted=False)

    # Part B: Full-form submission changing base_url while repeating unchanged custom api_key_env
    store_b = SettingsStore(path=tmp_path / "r4_5_settings_b.json")
    monkeypatch.setenv("TEST_VENDOR_A_SECRET", "vendor-a-token-xyz")
    store_b.update(
        {
            "translation": {
                "provider": "custom",
                "base_url": "https://vendor-a.example.com/v1",
                "model": "model-a",
                "api_key": "",
                "api_key_env": "TEST_VENDOR_A_SECRET",
            }
        }
    )
    assert store_b.resolve_translation_api_key() == "vendor-a-token-xyz"

    # Simulate frontend SettingsModal submitting FULL form after editing only base_url to vendor-b
    store_b.update(
        {
            "translation": {
                "provider": "custom",
                "base_url": "https://vendor-b.example.com/v1",
                "model": "model-b",
                "api_key": "",
                "api_key_env": "TEST_VENDOR_A_SECRET",  # echoed unchanged from form state!
            }
        }
    )
    assert store_b.settings.translation.api_key_env == ""
    assert store_b.resolve_translation_api_key() is None


# ---------------------------------------------------------------------------
# 6. Cancel truthfulness, pending_review immunity, single-proposal guard, & session marks
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r4_6_cancel_truthfulness_pending_protection_single_proposal_and_session_marks(
    tmp_path: Path, monkeypatch
):
    proj = _copy_demo(tmp_path, "r4_6_lifecycle")
    pm = _make_pm(tmp_path, proj, "r4_6")
    orch = AgentOrchestrator(pm, ProviderRegistry())
    emit = _EmitSpy()
    assert pm.db is not None

    # A. Create a pending_review turn with a bound Mark
    mark = _make_mark(pm.db, instruction="Polish intro")
    prop = await orch.propose_external_edit(
        McpProposeEditRequest(
            summary="Pending turn to protect",
            edits=[McpEditItem(file="sections/intro.tex", search="Modern research writing", replace="Protected")],
        ),
        emit,
    )
    assert prop.ok is True
    tid = prop.turn_id
    pm.db.bind_marks_to_turn([mark["id"]], tid, status="in_review")
    staging_path = Path(pm.db.get_turn(tid)["staging_dir"])  # type: ignore[index]
    assert staging_path.exists()

    # Calling cancel_active_turn on an already pending_review turn MUST NOT destroy staging or change status!
    cancel_finished = await orch.cancel_active_turn(turn_id=tid)
    assert cancel_finished["cancelled"] is False
    assert cancel_finished["already_finished"] is True
    assert cancel_finished["status"] == "pending_review"
    assert pm.db.get_turn(tid)["status"] == "pending_review"  # type: ignore[index]
    assert staging_path.exists()

    # B. Single pending proposal guard: second proposal while first is pending_review MUST be rejected!
    prop_second = await orch.propose_external_edit(
        McpProposeEditRequest(
            summary="Second proposal should be blocked",
            edits=[McpEditItem(file="sections/intro.tex", search="Modern research writing", replace="Blocked")],
        ),
        emit,
    )
    assert prop_second.ok is False
    assert any(tid in e for e in prop_second.errors)
    # First turn & its in_review mark remain intact
    assert pm.db.get_turn(tid)["status"] == "pending_review"  # type: ignore[index]
    assert pm.db.get_mark(mark["id"])["status"] == "in_review"  # type: ignore[index]

    # Reject first turn cleanly before testing stub cancel timeout
    await orch.reject_turn(tid)

    # C. Cancel timeout truthfulness: stubborn task taking longer than timeout keeps handle & returns cancelling=True
    stub_tid = "turn_stub_slow_cancel"
    pm.db.create_turn(
        turn_id=stub_tid,
        session_id="sess_stub",
        provider="stub-slow",
        model="stub-model",
        user_prompt="slow cancel",
        context_obj={},
        staging_dir="",
        baseline_hashes={},
    )
    cleanup_release = asyncio.Event()
    interrupt_calls = 0

    class _StubSlowAdapter(ProviderAdapter):
        provider_id = "stub-slow"
        display_name = "Stub Slow"
        protocol = "stub"

        async def probe(self, force_refresh: bool = False):
            raise NotImplementedError

        async def status(self):
            raise NotImplementedError

        async def run_turn(self, **kwargs):
            return ProviderTurnResult(final_message="stub")

        async def interrupt(self, turn_id: Optional[str] = None) -> None:
            nonlocal interrupt_calls
            interrupt_calls += 1

    orch.registry.register(_StubSlowAdapter())

    async def _stub_slow_task() -> None:
        try:
            await asyncio.sleep(10.0)
        except asyncio.CancelledError:
            # Simulate slow async cleanup that ignores immediate completion
            await cleanup_release.wait()
            raise

    task = asyncio.create_task(_stub_slow_task())
    await asyncio.sleep(0.02)
    proj_key = orch._project_key(pm.config.root_dir)  # type: ignore[union-attr]
    handle = RunningTurnHandle(
        turn_id=stub_tid,
        provider_id="stub-slow",
        project_key=proj_key,
        project_root=pm.config.root_dir.resolve(),  # type: ignore[union-attr]
        session=pm.session,  # type: ignore[arg-type]
        task=task,
    )
    orch._active_turns[proj_key] = handle

    try:
        res_timeout = await orch.cancel_active_turn(turn_id=stub_tid, timeout=0.12)
        assert res_timeout["cancelled"] is False
        assert res_timeout["cancelling"] is True
        assert interrupt_calls >= 1
        # Handle MUST remain registered while task is still running!
        assert proj_key in orch._active_turns and orch._active_turns[proj_key].turn_id == stub_tid
        assert not task.done()

        # Now let the slow cleanup finish -> done_callback cleans up handle & marks turn cancelled
    finally:
        cleanup_release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.05)
    assert proj_key not in orch._active_turns
    assert pm.db.get_turn(stub_tid)["status"] == "cancelled"  # type: ignore[index]

    # D. Session-bound reanchor_open_marks does NOT touch Project B if project switches mid-forward_sync
    proj_b = _copy_demo(tmp_path, "r4_6_proj_b")
    session_a = pm.session
    assert session_a is not None
    session_a.config.pdf_path.parent.mkdir(parents=True, exist_ok=True)
    session_a.config.pdf_path.write_bytes(b"%PDF-1.4\n")
    mark_a = _make_mark(session_a.db, instruction="Check reanchor isolation")
    fwd_called = False

    async def _switching_forward_sync(*args, **kwargs) -> SyncForwardResponse:
        nonlocal fwd_called
        fwd_called = True
        # Switch pm to Project B right in the middle of awaiting forward_sync!
        pm.open_project(proj_b)
        return SyncForwardResponse(
            found=True,
            boxes=[HighlightBox(page=1, left=0.1, top=0.1, width=0.2, height=0.05)],
        )

    monkeypatch.setattr("app.services.marks.forward_sync", _switching_forward_sync)
    result = await reanchor_open_marks(pm, session=session_a)
    assert fwd_called is True
    assert pm.config is not None and pm.config.root_dir == proj_b.resolve()
    assert pm.db is not None and pm.db.list_marks(status="all") == []
    # Reanchor aborted immediately after session became stale without persisting stale boxes or touching Project B
    assert result == []
    from app.db import DatabaseClosedError, WorkbenchDB

    with pytest.raises(DatabaseClosedError):
        session_a.db.get_mark(mark_a["id"])
    inspect_db = WorkbenchDB(session_a.config.db_path)
    try:
        refreshed_a = inspect_db.get_mark(mark_a["id"])
        assert refreshed_a is not None and refreshed_a["pdf_boxes"] == []
    finally:
        inspect_db.close()

"""Fault-injection and system-invariant regression tests:
1. Mandatory baseline hash on /api/files/save (blocks empty expected_sha256 blind overwrite)
2. WAL pre-write backup + unified real+staging byte-level rollback on staging sync OSError
3. Immediate try/finally CAS recovery on prepare_candidate_staging failure + open_project crash self-healing
4. Unified exact-candidate-tree compile gate across sequential partial accepts with deleted macro
5. Zero TEXINPUTS leakage of deleted source .tex files while non-source .png assets still compile
6. Untrusted workspace blocks cloud /api/translate/viewport (403) until trusted
7. Env-var DEEPSEEK_API_KEY strictly bound to official DeepSeek origin (returns None for third-party base_url)
8. Cross-connection / REST cancellation via project-global ActiveTurnRegistry after WS A disconnects
9. Real write-back order Undo via monotonic accept_seq (create A then B, accept B then A -> Undo A)
10. Frozen locked-glossary snapshot in translate_block prevents stale translation polluting new locked term cache
11. Historical get_turn_diff reflects actual written file_overrides bytes verbatim
"""
from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from app.config import DEFAULT_DEMO_DIR, TranslationSettings
from app.models.schemas import AgentTurnRequest, McpEditItem, McpProposeEditRequest, ProviderInfo
from app.services.agents.base import ProviderAdapter, ProviderRegistry, ProviderTurnResult
from app.services.latex_parser import parse_project
from app.services.orchestrator import AgentOrchestrator
from app.services.project import ProjectManager
from app.services.settings_store import ProjectsRegistry, SettingsStore
from app.services.translator import (
    IncrementalTranslator,
    compute_content_cache_key,
    match_glossary_terms,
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
# 1. Existing file save with empty expected_sha256 (force=False) MUST be rejected with 409
# ---------------------------------------------------------------------------
def test_inv1_save_existing_file_without_baseline_sha256_rejected(tmp_path: Path):
    proj = _copy_demo(tmp_path, "inv1_blind_save")
    orig_intro = (proj / "sections/intro.tex").read_text(encoding="utf-8")
    from app.main import app

    with TestClient(app) as client:
        assert client.post("/api/project/open", json={"root_dir": str(proj)}).status_code == 200
        token = client.get("/api/project").json()["workspace_id"]
        # Blind overwrite attempt with empty expected_sha256 and force=False MUST fail!
        r_empty = client.post(
            "/api/files/save",
            json={
                "file": "sections/intro.tex", "project_root": str(proj), "workspace_id": token,
                "content": "% Corrupted blind overwrite while file was still loading\n",
                "recompile": False,
                "expected_sha256": "",
                "force": False,
            },
        )
        assert r_empty.status_code == 409
        assert (proj / "sections/intro.tex").read_text(encoding="utf-8") == orig_intro

        # Also reject None expected_sha256
        r_none = client.post(
            "/api/files/save",
            json={
                "file": "sections/intro.tex", "project_root": str(proj), "workspace_id": token,
                "content": "% Corrupted None sha overwrite\n",
                "recompile": False,
                "expected_sha256": None,
                "force": False,
            },
        )
        assert r_none.status_code == 409
        assert (proj / "sections/intro.tex").read_text(encoding="utf-8") == orig_intro


# ---------------------------------------------------------------------------
# 2. WAL pre-write backup + real-file rollback if staging sync raises OSError midway
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_inv2_wal_backup_and_full_rollback_on_staging_sync_oserror(tmp_path: Path, monkeypatch):
    proj = _copy_demo(tmp_path, "inv2_wal_rollback")
    pm = _make_pm(tmp_path, proj)
    orch = AgentOrchestrator(pm, ProviderRegistry())
    emit = _EmitSpy()
    assert pm.db is not None

    orig_intro = (proj / "sections/intro.tex").read_text(encoding="utf-8")
    prop = await orch.propose_external_edit(
        McpProposeEditRequest(
            summary="WAL rollback test",
            edits=[McpEditItem(file="sections/intro.tex", search="Modern research writing", replace="Should rollback")],
        ),
        emit,
    )
    assert prop.ok is True
    tid = prop.turn_id

    def _boom_sync(_staged_p: Path, _content: Any) -> None:
        raise OSError("Simulated I/O failure while syncing staging_dir")

    monkeypatch.setattr("app.services.orchestrator._sync_staging_file", _boom_sync)

    with pytest.raises(OSError, match="Simulated I/O failure"):
        await orch.accept_turn(tid)

    # Real project file MUST be rolled back byte-for-byte to original content!
    assert (proj / "sections/intro.tex").read_text(encoding="utf-8") == orig_intro
    row = pm.db.get_turn(tid)
    assert row is not None
    # Status restored to pending_review, WAL journal cleanly cleared, and committed backup_files_json NOT polluted!
    assert row["status"] == "pending_review"
    assert row["wal_journal_json"] == ""
    assert json.loads(row["backup_files_json"]) == {}


# ---------------------------------------------------------------------------
# 3. Exception inside prepare_candidate_staging recovers CAS + open_project crash self-healing
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_inv3_candidate_prep_exception_recovers_cas_and_open_project_self_heals(tmp_path: Path, monkeypatch):
    proj = _copy_demo(tmp_path, "inv3_self_heal")
    store = SettingsStore(path=tmp_path / "inv3_settings.json")
    registry = ProjectsRegistry(path=tmp_path / "inv3_projects.json")
    pm = ProjectManager(settings_store=store, projects_registry=registry)
    pm.open_project(proj)
    orch = AgentOrchestrator(pm, ProviderRegistry())
    emit = _EmitSpy()
    assert pm.db is not None and pm.config is not None

    orig_intro = (proj / "sections/intro.tex").read_text(encoding="utf-8")
    prop = await orch.propose_external_edit(
        McpProposeEditRequest(
            summary="Prep crash test",
            edits=[McpEditItem(file="sections/intro.tex", search="Modern research writing", replace="Prep crash edit")],
        ),
        emit,
    )
    tid = prop.turn_id

    def _boom_prep(**_kwargs):
        raise RuntimeError("Simulated candidate dir creation error")

    monkeypatch.setattr("app.services.orchestrator.prepare_candidate_staging", _boom_prep)

    # Trigger candidate preparation via modified file_overrides
    with pytest.raises(RuntimeError, match="Simulated candidate dir creation error"):
        await orch.accept_turn(
            tid,
            file_overrides={"sections/intro.tex": orig_intro.replace("Modern research writing", "Tweaked")},
        )
    # Turn MUST NOT stay stuck in 'accepting'!
    assert pm.db.get_turn(tid)["status"] == "pending_review"  # type: ignore[index]

    # Simulate abrupt process crash leaving intermediate states + orphaned cand_* directory
    pm.db.update_turn(tid, status="accepting")
    pm.db.create_turn(
        turn_id="turn_orphaned_missing",
        session_id="s1",
        provider="codex",
        model="m",
        user_prompt="Orphaned",
        context_obj={},
        staging_dir=str(pm.config.staging_root / "turn_orphaned_missing"),
        baseline_hashes={},
    )
    pm.db.update_turn("turn_orphaned_missing", status="verifying")
    stale_cand = pm.config.staging_root / "cand_leftover99"
    stale_cand.mkdir(parents=True, exist_ok=True)
    (stale_cand / "main.tex").write_text("stale", encoding="utf-8")

    # Re-opening project self-heals valid staging -> pending_review, missing staging -> expired, cleans cand_*!
    pm2 = ProjectManager(settings_store=store, projects_registry=registry)
    pm2.open_project(proj)
    assert pm2.db is not None
    assert pm2.db.get_turn(tid)["status"] == "pending_review"  # type: ignore[index]
    assert pm2.db.get_turn("turn_orphaned_missing")["status"] == "expired"  # type: ignore[index]
    assert not stale_cand.exists()


# ---------------------------------------------------------------------------
# 4. Sequential partial accepts with deleted macro: accepting remaining notes.tex MUST fail candidate gate
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_inv4_candidate_tree_catches_deleted_macro_on_remaining_file_accept(tmp_path: Path):
    proj = _copy_demo(tmp_path, "inv4_macro_gate")
    orig_main = (proj / "main.tex").read_text(encoding="utf-8")
    # Prepare project including notes.tex
    (proj / "sections/notes.tex").write_text("Initial notes without custom macro.\n", encoding="utf-8")
    base_main = orig_main.replace("\\end{document}", "\\input{sections/notes}\n\\end{document}")
    (proj / "main.tex").write_text(base_main, encoding="utf-8")

    pm = _make_pm(tmp_path, proj)
    orch = AgentOrchestrator(pm, ProviderRegistry())
    emit = _EmitSpy()

    # Agent adds \newcommand{\pwSpecialMacro}{OK} in main.tex AND calls \pwSpecialMacro in sections/notes.tex
    main_with_macro = base_main.replace(
        "\\begin{document}",
        "\\newcommand{\\pwSpecialMacro}{VerifiedMacro}\n\\begin{document}",
    )
    notes_with_macro = "Notes invoking macro: \\pwSpecialMacro.\n"

    prop = await orch.propose_external_edit(
        McpProposeEditRequest(
            summary="Add macro in main.tex and use in notes.tex",
            edits=[
                McpEditItem(file="main.tex", content=main_with_macro),
                McpEditItem(file="sections/notes.tex", content=notes_with_macro),
            ],
        ),
        emit,
    )
    assert prop.ok is True, f"Full proposal should compile cleanly: {prop.build_summary}"
    tid = prop.turn_id

    # Step 1: User manually deletes \pwSpecialMacro from main.tex via file_overrides and accepts ONLY main.tex
    main_without_macro = base_main + "\n% User removed macro definition\n"
    res1 = await orch.accept_turn(
        tid,
        accepted_files=["main.tex"],
        file_overrides={"main.tex": main_without_macro},
        force=False,
    )
    assert res1["ok"] is True and res1["partial"] is True
    assert "\\pwSpecialMacro" not in (proj / "main.tex").read_text(encoding="utf-8")

    # Step 2: Now user attempts to accept the remaining sections/notes.tex (which calls undefined \pwSpecialMacro!)
    # Even though notes.tex is now the LAST file, candidate_tree_hash != verified_tree_hash -> MUST recompile & FAIL!
    res2 = await orch.accept_turn(tid, accepted_files=["sections/notes.tex"], force=False)
    assert res2["ok"] is False
    assert res2["written_files"] == []
    assert res2["build_error"]
    # Real sections/notes.tex MUST remain untouched!
    assert (proj / "sections/notes.tex").read_text(encoding="utf-8") == "Initial notes without custom macro.\n"


# ---------------------------------------------------------------------------
# 5. Deleted sub.tex in Staging/Candidate MUST NOT be read via TEXINPUTS fallback while .png assets still work
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_inv5_deleted_source_tex_never_leaks_from_orig_root_while_png_works(tmp_path: Path):
    proj = _copy_demo(tmp_path, "inv5_deleted_tex")
    # Add sub.tex referenced by main.tex AND a binary figures/logo.png referenced by main.tex
    (proj / "sections/sub.tex").write_text("Subsection included from sub.tex.\n", encoding="utf-8")
    fig_dir = proj / "figures"
    fig_dir.mkdir(exist_ok=True)
    png_1x1 = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00"
        b"\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    (fig_dir / "logo.png").write_bytes(png_1x1)

    orig_main = (proj / "main.tex").read_text(encoding="utf-8")
    main_with_sub_and_img = orig_main.replace(
        "\\usepackage{booktabs}",
        "\\usepackage{booktabs}\n\\usepackage{graphicx}",
    ).replace(
        "\\end{document}",
        "\\input{sections/sub}\n\\includegraphics[width=1cm]{figures/logo.png}\n\\end{document}",
    )
    (proj / "main.tex").write_text(main_with_sub_and_img, encoding="utf-8")

    pm = _make_pm(tmp_path, proj)
    assert pm.config is not None and pm.db is not None
    orch = AgentOrchestrator(pm, ProviderRegistry())

    from app.services.staging import compile_staging, prepare_staging, compute_staging_diffs

    # 5a. Baseline staging with sub.tex intact + binary figures/logo.png -> MUST compile OK via .staging-assets!
    st_ok, base_ok = prepare_staging(pm.config.root_dir, pm.config.staging_root, "turn_img_ok")
    assert not (st_ok / "figures/logo.png").exists()
    comp_ok = await compile_staging(st_ok, pm.config.main_tex, pm.config.compiler, orig_root_dir=pm.config.root_dir)
    assert comp_ok.ok is True, f"Binary figure via .staging-assets should compile: {comp_ok.summary_text}"

    # 5b. Delete sections/sub.tex in staging while keeping \input{sections/sub} in main.tex ->
    # MUST FAIL genuinely (never fall back to orig_root_dir/sections/sub.tex)!
    (st_ok / "sections/sub.tex").unlink()
    comp_missing = await compile_staging(st_ok, pm.config.main_tex, pm.config.compiler, orig_root_dir=pm.config.root_dir)
    assert comp_missing.ok is False, "Deleting referenced sub.tex MUST fail compilation instead of falling back to orig_root_dir!"

    # Also verify via full accept_turn gate: deleting sub.tex in turn blocks write-back!
    diffs = compute_staging_diffs(pm.config.root_dir, st_ok, base_ok)
    assert any(d.file == "sections/sub.tex" and d.status == "deleted" for d in diffs)
    pm.db.create_turn(
        turn_id="turn_img_ok",
        session_id="s_del",
        provider="dummy",
        model="m",
        user_prompt="Delete sub.tex",
        context_obj={},
        staging_dir=str(st_ok),
        baseline_hashes=base_ok,
    )
    pm.db.update_turn("turn_img_ok", status="pending_review", build_status="ok", verified_tree_hash="")
    res_block = await orch.accept_turn("turn_img_ok", force=False)
    assert res_block["ok"] is False
    assert res_block["build_error"]
    assert (proj / "sections/sub.tex").exists()


# ---------------------------------------------------------------------------
# 6. Untrusted workspace blocks cloud /api/translate/viewport (403) until trusted
# ---------------------------------------------------------------------------
def test_inv6_untrusted_workspace_blocks_cloud_translation_until_trusted(tmp_path: Path, monkeypatch):
    proj = _copy_demo(tmp_path, "inv6_untrusted_trans")
    from app.main import app, settings_store

    orig_provider = settings_store.settings.translation.provider
    orig_base = settings_store.settings.translation.base_url
    orig_key = settings_store.settings.translation.api_key
    try:
        settings_store.update(
            {
                "translation": {
                    "provider": "deepseek",
                    "base_url": "https://api.deepseek.com",
                    "api_key": "sk-dummy-cloud-key",
                }
            }
        )
        with TestClient(app) as client:
            r_open = client.post("/api/project/open", json={"root_dir": str(proj)})
            assert r_open.status_code == 200 and r_open.json()["trusted_workspace"] is False

            # Cloud translation MUST be blocked with HTTP 403 while untrusted!
            r_block = client.post("/api/translate/viewport", json={"block_ids": [], "force": False})
            assert r_block.status_code == 403
            assert "信任" in r_block.json()["detail"]

            # Trust the workspace -> cloud translation is allowed!
            r_trust = client.post("/api/project/trust", json={"trusted": True, "compile": False})
            assert r_trust.status_code == 200

            from app.main import project_manager

            assert project_manager.translator is not None

            async def _fake_translate_seq(*args, **kwargs):
                return []

            monkeypatch.setattr(
                project_manager.translator,
                "translate_blocks_sequential_context",
                _fake_translate_seq,
            )
            r_ok = client.post("/api/translate/viewport", json={"block_ids": [], "force": False})
            assert r_ok.status_code == 200
    finally:
        settings_store.update(
            {
                "translation": {
                    "provider": orig_provider,
                    "base_url": orig_base,
                    "api_key": orig_key,
                }
            }
        )


# ---------------------------------------------------------------------------
# 7. DEEPSEEK_API_KEY env fallback strictly bound to official DeepSeek origin
# ---------------------------------------------------------------------------
def test_inv7_env_api_key_strictly_bound_to_default_origin(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-env-deepseek-real-secret")
    store = SettingsStore(path=tmp_path / "inv7_settings.json")

    # Default official DeepSeek origin DOES resolve DEEPSEEK_API_KEY
    assert store.resolve_translation_api_key() == "sk-env-deepseek-real-secret"

    # Changing translation.base_url to third-party host without explicit api_key -> MUST return None!
    store.update(
        {
            "translation": {
                "provider": "deepseek",
                "base_url": "https://thirdparty-proxy.example.com/v1",
                "api_key": "",
            }
        }
    )
    assert store.resolve_translation_api_key() is None
    assert store.to_public_dict()["translation"]["has_env_api_key"] is False

    # Changing provider to 'custom' without explicit key or dedicated custom env var -> MUST return None!
    store.update(
        {
            "translation": {
                "provider": "custom",
                "base_url": "https://api.deepseek.com",
                "api_key": "",
            }
        }
    )
    assert store.resolve_translation_api_key() is None


# ---------------------------------------------------------------------------
# 8. Cross-connection / REST cancellation after WS A disconnects terminates background task & cleans staging
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_inv8_cross_connection_cancel_terminates_running_turn_and_cleans_staging(tmp_path: Path):
    proj = _copy_demo(tmp_path, "inv8_cross_cancel")
    from app.main import app, orchestrator, project_manager, provider_registry

    started = asyncio.Event()
    interrupted_ids: List[str] = []

    class _LongRunningAdapter(ProviderAdapter):
        provider_id = "long-cancel-test"
        display_name = "LongCancel"
        protocol = "dummy"

        async def probe(self, force_refresh: bool = False) -> ProviderInfo:
            return ProviderInfo(
                id=self.provider_id,
                name=self.display_name,
                protocol=self.protocol,
                available=True,
                authenticated=True,
                status_message="ok",
            )

        async def run_turn(self, *, turn_id, cwd, prompt, model="", effort="medium", session_id=None, read_only=False, emit, **kw):
            started.set()
            await asyncio.sleep(60)
            return ProviderTurnResult(ok=True)

        async def interrupt(self, turn_id: str) -> None:
            interrupted_ids.append(turn_id)

    provider_registry.register(_LongRunningAdapter())
    try:
        with TestClient(app) as client:
            assert client.post("/api/project/open", json={"root_dir": str(proj)}).status_code == 200
            assert project_manager.db is not None and project_manager.config is not None

            # Connection A opens, starts a long-running edit turn, then disconnects!
            with client.websocket_connect("/ws/events") as ws_a:
                ws_a.send_json(
                    {
                        "action": "agent_turn",
                        "payload": {
                            "provider": "long-cancel-test",
                            "mode": "edit",
                            "prompt": "Slow edit",
                        },
                    }
                )
                msg = ws_a.receive_json()
                assert msg["type"] == "turn_started"
                tid = msg["payload"]["turn_id"]
            # ws_a is now closed! Verify task is STILL running in global registry & staging exists
            row_running = project_manager.db.get_turn(tid)
            assert row_running is not None and row_running["status"] == "running"
            staging_path = Path(row_running["staging_dir"])
            assert staging_path.exists()
            assert orchestrator.get_running_turn_for_project(proj) is not None

            # Connection B (or REST POST /api/turns/cancel) cancels the running turn!
            r_cancel = client.post("/api/turns/cancel", json={})
            assert r_cancel.status_code == 200
            assert r_cancel.json()["cancelled"] is True
            assert r_cancel.json()["turn_id"] == tid

            assert tid in interrupted_ids
            assert orchestrator.get_running_turn_for_project(proj) is None
            assert project_manager.db.get_turn(tid)["status"] == "cancelled"  # type: ignore[index]
            assert not staging_path.exists()
    finally:
        provider_registry._adapters.pop("long-cancel-test", None)


# ---------------------------------------------------------------------------
# 9. Out-of-order Accept: Create A then B, Accept B then A -> undo_last_turn undoes A (highest accept_seq)!
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_inv9_undo_follows_real_accept_seq_not_creation_order(tmp_path: Path):
    proj = _copy_demo(tmp_path, "inv9_accept_seq")
    pm = _make_pm(tmp_path, proj)
    orch = AgentOrchestrator(pm, ProviderRegistry())
    emit = _EmitSpy()
    assert pm.db is not None

    orig_intro = (proj / "sections/intro.tex").read_text(encoding="utf-8")
    orig_method = (proj / "sections/method.tex").read_text(encoding="utf-8")

    from app.services.staging import prepare_staging

    # Create Turn A FIRST (modifies intro.tex) and Turn B SECOND (modifies method.tex) in DB/staging
    # (bypasses single-pending-proposal UI guard strictly to exercise out-of-order Accept sequence Undo)
    st_a, base_a = prepare_staging(pm.config.root_dir, pm.config.staging_root, "turn_seq_a")  # type: ignore[union-attr]
    (st_a / "sections/intro.tex").write_text(
        orig_intro.replace("Modern research writing", "TurnA intro"), encoding="utf-8"
    )
    pm.db.create_turn(
        turn_id="turn_seq_a",
        session_id="s_seq",
        provider="external-mcp",
        model="mcp",
        user_prompt="Turn A created first",
        context_obj={},
        staging_dir=str(st_a),
        baseline_hashes=base_a,
    )
    pm.db.update_turn("turn_seq_a", status="pending_review", build_status="ok")

    st_b, base_b = prepare_staging(pm.config.root_dir, pm.config.staging_root, "turn_seq_b")  # type: ignore[union-attr]
    (st_b / "sections/method.tex").write_text(orig_method + "\n% TurnB method\n", encoding="utf-8")
    pm.db.create_turn(
        turn_id="turn_seq_b",
        session_id="s_seq",
        provider="external-mcp",
        model="mcp",
        user_prompt="Turn B created second",
        context_obj={},
        staging_dir=str(st_b),
        baseline_hashes=base_b,
    )
    pm.db.update_turn("turn_seq_b", status="pending_review", build_status="ok")

    # Accept Turn B FIRST (accept_seq = 1), then Accept Turn A SECOND (accept_seq = 2)
    assert (await orch.accept_turn("turn_seq_b"))["ok"] is True
    assert (await orch.accept_turn("turn_seq_a"))["ok"] is True

    seq_b = pm.db.get_turn("turn_seq_b")["accept_seq"]  # type: ignore[index]
    seq_a = pm.db.get_turn("turn_seq_a")["accept_seq"]  # type: ignore[index]
    assert seq_a > seq_b > 0

    # undo_last_turn() MUST undo Turn A (most recently landed on disk), keeping Turn B intact!
    undo_res = await orch.undo_last_turn(force=False)
    assert undo_res["ok"] is True
    assert undo_res["undone_turn_id"] == "turn_seq_a"
    assert (proj / "sections/intro.tex").read_text(encoding="utf-8") == orig_intro
    assert "% TurnB method" in (proj / "sections/method.tex").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 10. Locked glossary edit during translate_block LLM wait NEVER pollutes new locked-term cache key
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_inv10_locked_glossary_change_mid_flight_does_not_poison_new_cache_key(tmp_path: Path, monkeypatch):
    proj = _copy_demo(tmp_path, "inv10_gloss_freeze")
    (proj / "sections/intro.tex").write_text(
        "\\section{Introduction}\n\n"
        "Our sparse attention layer reduces memory overhead.\n",
        encoding="utf-8",
    )
    pm = _make_pm(tmp_path, proj)
    assert pm.db is not None
    blocks, _ = parse_project(proj, "main.tex")
    blk = next(b for b in blocks if "sparse attention" in b.skeleton_text.lower())

    # Initial locked glossary: "sparse attention" -> "稀疏注意力"
    pm.db.upsert_glossary_term("sparse attention", "稀疏注意力", locked=True)
    translator = IncrementalTranslator(pm.db, TranslationSettings(model="deepseek-chat"), pm.settings_store)

    llm_entered = asyncio.Event()
    llm_release = asyncio.Event()

    async def _slow_llm(prompt: str, *, system_prompt: str = "", endpoint=None, batch_config=None) -> str:
        llm_entered.set()
        await llm_release.wait()
        return json.dumps({"translation": "我们的稀疏注意力层降低了内存开销。", "new_terms": []}, ensure_ascii=False)

    monkeypatch.setattr(translator, "_call_llm", _slow_llm)

    task = asyncio.create_task(translator.translate_block(blk))
    await asyncio.wait_for(llm_entered.wait(), timeout=5.0)

    # User updates the locked glossary term mid-flight: "sparse attention" -> "稀疏自注意力"
    pm.db.upsert_glossary_term("sparse attention", "稀疏自注意力", locked=True)
    llm_release.set()
    await task

    # Compute the NEW locked-term cache key: MUST NOT be poisoned by the stale translation!
    new_gloss = pm.db.list_glossary()
    new_matched = match_glossary_terms(blk.skeleton_text, new_gloss)
    new_key = compute_content_cache_key(blk.skeleton_hash, new_matched, "deepseek-chat")
    assert pm.db.get_translation(new_key) is None

    # Preserve the last good text for reading but require an explicit refresh.
    views = translator.build_block_views([blk])
    assert views[0].translation_status == "stale"
    assert views[0].translated_text and views[0].cache_key == new_key


# ---------------------------------------------------------------------------
# 11. Historical get_turn_diff after accept with file_overrides reflects EXACT written text verbatim
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_inv11_historical_diff_matches_exact_written_file_overrides(tmp_path: Path):
    proj = _copy_demo(tmp_path, "inv11_hist_override")
    pm = _make_pm(tmp_path, proj)
    orch = AgentOrchestrator(pm, ProviderRegistry())
    emit = _EmitSpy()

    orig_intro = (proj / "sections/intro.tex").read_text(encoding="utf-8")
    prop = await orch.propose_external_edit(
        McpProposeEditRequest(
            summary="Agent draft before user manual override",
            edits=[McpEditItem(file="sections/intro.tex", search="Modern research writing", replace="Agent initial phrasing")],
        ),
        emit,
    )
    assert prop.ok is True
    tid = prop.turn_id

    # User manually tweaks the right side of DiffEditor before accepting
    final_override = orig_intro.replace("Modern research writing", "User final manual phrasing")
    acc = await orch.accept_turn(tid, file_overrides={"sections/intro.tex": final_override})
    assert acc["ok"] is True

    disk_text = (proj / "sections/intro.tex").read_text(encoding="utf-8")
    assert disk_text == final_override

    hist = orch.get_turn_diff(tid)
    assert hist.status == "accepted"
    assert len(hist.files) == 1
    assert hist.files[0].before_content == orig_intro
    assert hist.files[0].after_content == final_override
    assert "User final manual phrasing" in hist.files[0].unified_diff
    assert "Agent initial phrasing" not in hist.files[0].after_content

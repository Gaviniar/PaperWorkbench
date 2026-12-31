"""Comprehensive automated reliability, file-safety, state-machine, and project-isolation regression tests."""
from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pytest
from fastapi.testclient import TestClient

from app.config import DEFAULT_DEMO_DIR, ProjectConfig, TranslationSettings
from app.models.schemas import (
    AgentTurnRequest,
    CompileResult,
    McpEditItem,
    McpProposeEditRequest,
    ProviderInfo,
)
from app.services.agents.acp_adapter import select_acp_permission_decision
from app.services.agents.base import ProviderAdapter, ProviderRegistry, ProviderTurnResult
from app.services.agents.openai_compat_adapter import OpenAICompatibleAdapter
from app.services.compiler import build_latexmk_args
from app.services.latex_parser import parse_project
from app.services.orchestrator import AgentOrchestrator, TurnStateError
from app.services.project import ProjectManager, sha256_file
from app.services.settings_store import ProjectsRegistry, SettingsStore
from app.services.staging import (
    accept_staging_changes,
    discard_staging,
    prepare_staging,
    safe_discard_staging,
)
from app.services.translator import IncrementalTranslator


def _copy_demo(tmp_path: Path, name: str) -> Path:
    dest = tmp_path / name
    shutil.copytree(DEFAULT_DEMO_DIR, dest, ignore=shutil.ignore_patterns(".paper-workbench"))
    return dest


def _make_isolated_pm(tmp_path: Path, proj_dir: Path) -> ProjectManager:
    store = SettingsStore(path=tmp_path / f"settings_{proj_dir.name}.json")
    registry = ProjectsRegistry(path=tmp_path / f"projects_{proj_dir.name}.json")
    pm = ProjectManager(settings_store=store, projects_registry=registry)
    pm.open_project(proj_dir)
    return pm


class _NoopEmit:
    def __init__(self) -> None:
        self.events: List[tuple[str, Dict[str, Any]]] = []

    async def __call__(self, ev_type: str, payload: Dict[str, Any]) -> None:
        self.events.append((ev_type, payload))


# ---------------------------------------------------------------------------
# Scenario 1: Closed turns return read-only historical snapshots (never whole-repo deleted)
#             and reject re-accepting without deleting any real source files.
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_1_closed_turn_diff_snapshot_and_reaccept_blocked(tmp_path: Path):
    proj = _copy_demo(tmp_path, "s1_paper")
    pm = _make_isolated_pm(tmp_path, proj)
    orch = AgentOrchestrator(pm, ProviderRegistry())
    emit = _NoopEmit()

    orig_files = {p.relative_to(proj).as_posix(): p.read_text(encoding="utf-8") for p in proj.rglob("*.tex")}

    # 1a. Reject turn -> staging cleaned -> get_turn_diff returns read-only snapshot, NOT deleted whole repo
    prop_rej = await orch.propose_external_edit(
        McpProposeEditRequest(
            summary="Edit to reject",
            edits=[McpEditItem(file="sections/intro.tex", search="Modern research writing", replace="Rejected rewrite")],
        ),
        emit,
    )
    assert prop_rej.ok is True
    tid_rej = prop_rej.turn_id
    assert (await orch.reject_turn(tid_rej))["status"] == "rejected"

    hist_rej = orch.get_turn_diff(tid_rej)
    assert hist_rej.status == "rejected"
    assert len(hist_rej.files) == 1
    assert hist_rej.files[0].file == "sections/intro.tex"
    assert hist_rej.files[0].status == "modified"
    assert all(f.status != "deleted" for f in hist_rej.files)

    # Attempting to accept a rejected turn MUST raise TurnStateError and leave all source files untouched
    with pytest.raises(TurnStateError):
        await orch.accept_turn(tid_rej)
    for rel, content in orig_files.items():
        assert (proj / rel).exists()
        assert (proj / rel).read_text(encoding="utf-8") == content

    # 1b. Accept turn -> staging cleaned -> get_turn_diff returns read-only snapshot, re-accept blocked
    prop_acc = await orch.propose_external_edit(
        McpProposeEditRequest(
            summary="Edit to accept",
            edits=[McpEditItem(file="sections/intro.tex", search="Modern research writing", replace="Accepted rewrite")],
        ),
        emit,
    )
    assert prop_acc.ok is True
    tid_acc = prop_acc.turn_id
    acc_res = await orch.accept_turn(tid_acc)
    assert acc_res["ok"] is True

    hist_acc = orch.get_turn_diff(tid_acc)
    assert hist_acc.status == "accepted"
    assert len(hist_acc.files) == 1
    assert hist_acc.files[0].file == "sections/intro.tex"
    assert hist_acc.files[0].status == "modified"

    with pytest.raises(TurnStateError):
        await orch.accept_turn(tid_acc)
    assert (proj / "main.tex").exists()
    assert "Accepted rewrite" in (proj / "sections/intro.tex").read_text(encoding="utf-8")

    # 1c. Pending turn whose staging_dir vanished externally -> auto-transitions to 'expired' & rejects
    prop_exp = await orch.propose_external_edit(
        McpProposeEditRequest(
            summary="Edit whose staging vanishes",
            edits=[McpEditItem(file="sections/intro.tex", search="Accepted rewrite", replace="Vanished rewrite")],
        ),
        emit,
    )
    tid_exp = prop_exp.turn_id
    assert pm.db is not None and pm.config is not None
    row_exp = pm.db.get_turn(tid_exp)
    assert row_exp is not None
    shutil.rmtree(Path(row_exp["staging_dir"]))

    with pytest.raises(TurnStateError):
        orch.get_turn_diff(tid_exp)
    assert pm.db.get_turn(tid_exp)["status"] == "expired"  # type: ignore[index]
    with pytest.raises(TurnStateError):
        await orch.accept_turn(tid_exp)


# ---------------------------------------------------------------------------
# Scenario 2: Empty staging_dir (ask / /check turn) or unsafe paths NEVER delete CWD or repo
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_2_empty_staging_dir_guard_protects_cwd_and_sources(tmp_path: Path, monkeypatch):
    proj = _copy_demo(tmp_path, "s2_paper")
    monkeypatch.chdir(proj)
    pm = _make_isolated_pm(tmp_path, proj)
    assert pm.db is not None and pm.config is not None

    # Direct safe_discard_staging & legacy discard_staging calls with empty / '.' / root / escaping paths
    assert safe_discard_staging(pm.config.staging_root, "turn_ask_1", "") is False
    assert safe_discard_staging(pm.config.staging_root, "turn_ask_1", "   ") is False
    assert safe_discard_staging(pm.config.staging_root, "turn_ask_1", ".") is False
    assert safe_discard_staging(pm.config.staging_root, "turn_ask_1", proj) is False
    assert safe_discard_staging(pm.config.staging_root, "turn_ask_1", pm.config.staging_root) is False
    assert safe_discard_staging(pm.config.staging_root, "../escape", pm.config.staging_root / "..") is False
    assert discard_staging(Path("")) is False
    assert discard_staging(Path(".")) is False
    assert discard_staging(proj) is False

    # Create an ask turn with staging_dir == "" (and even force pending_review to test double defense)
    pm.db.create_turn(
        turn_id="turn_ask_empty",
        session_id="s_ask",
        provider="dummy",
        model="m",
        user_prompt="Explain Eq. 1",
        context_obj={},
        staging_dir="",
        baseline_hashes={},
    )
    pm.db.update_turn("turn_ask_empty", status="pending_review")

    orch = AgentOrchestrator(pm, ProviderRegistry())
    with pytest.raises(TurnStateError):
        await orch.reject_turn("turn_ask_empty")

    # Working directory & all source files remain 100% intact
    assert (proj / "main.tex").exists()
    assert (proj / "sections/intro.tex").exists()


# ---------------------------------------------------------------------------
# Scenario 3: Undo post-accept SHA-256 verification blocks overwriting subsequent manual edits
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_3_undo_detects_post_accept_manual_edit_conflict(tmp_path: Path):
    proj = _copy_demo(tmp_path, "s3_paper")
    pm = _make_isolated_pm(tmp_path, proj)
    orch = AgentOrchestrator(pm, ProviderRegistry())
    emit = _NoopEmit()

    orig_intro = (proj / "sections/intro.tex").read_text(encoding="utf-8")
    prop = await orch.propose_external_edit(
        McpProposeEditRequest(
            summary="First accepted edit",
            edits=[McpEditItem(file="sections/intro.tex", search="Modern research writing", replace="Polished research writing")],
        ),
        emit,
    )
    assert prop.ok is True
    acc = await orch.accept_turn(prop.turn_id)
    assert acc["ok"] is True

    # User manually edits sections/intro.tex AFTER Accept
    post_manual = (proj / "sections/intro.tex").read_text(encoding="utf-8") + "\n% User manual note after accept\n"
    (proj / "sections/intro.tex").write_text(post_manual, encoding="utf-8")

    # Default undo_last_turn(force=False) MUST refuse to overwrite and report conflict!
    undo_blocked = await orch.undo_last_turn(force=False)
    assert undo_blocked["ok"] is False
    assert "sections/intro.tex" in undo_blocked["conflicts"]
    assert (proj / "sections/intro.tex").read_text(encoding="utf-8") == post_manual

    # Explicit force=True overrides and restores original pre-accept file
    undo_forced = await orch.undo_last_turn(force=True)
    assert undo_forced["ok"] is True
    assert (proj / "sections/intro.tex").read_text(encoding="utf-8") == orig_intro


# ---------------------------------------------------------------------------
# Scenario 4: Added-file collision detection + All-or-nothing multi-file rollback on exception
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_4_added_file_collision_and_multifile_atomic_rollback(tmp_path: Path, monkeypatch):
    proj = _copy_demo(tmp_path, "s4_paper")
    pm = _make_isolated_pm(tmp_path, proj)
    assert pm.config is not None

    # 4a. Added-file collision: staging creates sections/new.tex while real dir also gets sections/new.tex
    staging_dir, baseline = prepare_staging(pm.config.root_dir, pm.config.staging_root, "turn_add_collision")
    (staging_dir / "sections/new.tex").write_text("% Agent added content\n", encoding="utf-8")
    (proj / "sections/new.tex").write_text("% User existing content MUST NOT be overwritten\n", encoding="utf-8")

    written, conflicts = accept_staging_changes(
        root_dir=pm.config.root_dir,
        staging_dir=staging_dir,
        baseline_hashes=baseline,
    )
    assert written == []
    assert "sections/new.tex" in conflicts
    assert (proj / "sections/new.tex").read_text(encoding="utf-8") == "% User existing content MUST NOT be overwritten\n"
    safe_discard_staging(pm.config.staging_root, "turn_add_collision", staging_dir)

    # 4b. Multi-file write-back exception midway MUST roll back already-written file(s)
    orig_main = (proj / "main.tex").read_text(encoding="utf-8")
    orig_intro = (proj / "sections/intro.tex").read_text(encoding="utf-8")

    staging_dir2, baseline2 = prepare_staging(pm.config.root_dir, pm.config.staging_root, "turn_rollback_tx")
    (staging_dir2 / "main.tex").write_text(orig_main + "\n% staged main edit\n", encoding="utf-8")
    (staging_dir2 / "sections/intro.tex").write_text(orig_intro + "\n% staged intro edit\n", encoding="utf-8")

    import app.services.staging as staging_mod

    real_atomic_write = staging_mod.atomic_write_text
    call_count = 0

    def _flaky_write(target_path: Path, content: str) -> None:
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise OSError("Simulated mid-transaction disk failure")
        real_atomic_write(target_path, content)

    monkeypatch.setattr(staging_mod, "atomic_write_text", _flaky_write)

    with pytest.raises(OSError, match="Simulated mid-transaction disk failure"):
        accept_staging_changes(
            root_dir=pm.config.root_dir,
            staging_dir=staging_dir2,
            baseline_hashes=baseline2,
        )

    # Both files MUST match exact original bytes after rollback
    assert (proj / "main.tex").read_text(encoding="utf-8") == orig_main
    assert (proj / "sections/intro.tex").read_text(encoding="utf-8") == orig_intro
    safe_discard_staging(pm.config.staging_root, "turn_rollback_tx", staging_dir2)


# ---------------------------------------------------------------------------
# Scenario 5: Broken LaTeX file_overrides or build_status == 'error' blocked by default compile gate
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_5_pre_accept_compile_gate_blocks_broken_overrides_and_errors(tmp_path: Path):
    proj = _copy_demo(tmp_path, "s5_paper")
    pm = _make_isolated_pm(tmp_path, proj)
    orch = AgentOrchestrator(pm, ProviderRegistry())
    emit = _NoopEmit()

    orig_intro = (proj / "sections/intro.tex").read_text(encoding="utf-8")
    prop = await orch.propose_external_edit(
        McpProposeEditRequest(
            summary="Clean initial edit",
            edits=[McpEditItem(file="sections/intro.tex", search="Modern research writing", replace="Clean valid writing")],
        ),
        emit,
    )
    assert prop.ok is True
    tid = prop.turn_id

    # User injects syntactically broken LaTeX via file_overrides and attempts default accept(force=False)
    broken_tex = orig_intro + "\n\\thisCommandDoesNotExistAtAll{unclosed_brace\n"
    res_blocked = await orch.accept_turn(tid, file_overrides={"sections/intro.tex": broken_tex}, force=False)
    assert res_blocked["ok"] is False
    assert res_blocked["written_files"] == []
    assert res_blocked["build_error"]
    # Real source on disk MUST remain completely untouched!
    assert (proj / "sections/intro.tex").read_text(encoding="utf-8") == orig_intro

    # Turn now has build_status == 'error'; even without new overrides, default accept(force=False) STILL blocks!
    res_still_blocked = await orch.accept_turn(tid, force=False)
    assert res_still_blocked["ok"] is False
    assert (proj / "sections/intro.tex").read_text(encoding="utf-8") == orig_intro

    # Explicit force=True overrides the gate
    res_forced = await orch.accept_turn(tid, force=True)
    assert res_forced["ok"] is True
    assert "\\thisCommandDoesNotExistAtAll" in (proj / "sections/intro.tex").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Scenario 6: True partial multi-file accept keeps staging & remaining files until all accepted
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_6_partial_multifile_accept_preserves_staging_until_complete(tmp_path: Path):
    proj = _copy_demo(tmp_path, "s6_paper")
    pm = _make_isolated_pm(tmp_path, proj)
    orch = AgentOrchestrator(pm, ProviderRegistry())
    emit = _NoopEmit()
    assert pm.db is not None

    orig_intro = (proj / "sections/intro.tex").read_text(encoding="utf-8")
    orig_method = (proj / "sections/method.tex").read_text(encoding="utf-8")

    prop = await orch.propose_external_edit(
        McpProposeEditRequest(
            summary="Two-file revision",
            edits=[
                McpEditItem(file="sections/intro.tex", search="Modern research writing", replace="PartA intro edit"),
                McpEditItem(file="sections/method.tex", content=orig_method + "\n% PartB method edit\n"),
            ],
        ),
        emit,
    )
    assert prop.ok is True
    tid = prop.turn_id
    staging_dir = Path(pm.db.get_turn(tid)["staging_dir"])  # type: ignore[index]
    assert staging_dir.exists()

    # Step 1: Accept ONLY File A (sections/intro.tex)
    res_a = await orch.accept_turn(tid, accepted_files=["sections/intro.tex"])
    assert res_a["ok"] is True
    assert res_a["partial"] is True
    assert res_a["written_files"] == ["sections/intro.tex"]
    assert res_a["remaining_diff"] is not None
    assert [f.file for f in res_a["remaining_diff"].files] == ["sections/method.tex"]

    # File A updated on disk, File B still original, staging_dir preserved, turn still pending_review!
    assert "PartA intro edit" in (proj / "sections/intro.tex").read_text(encoding="utf-8")
    assert (proj / "sections/method.tex").read_text(encoding="utf-8") == orig_method
    assert staging_dir.exists()
    assert pm.db.get_turn(tid)["status"] == "pending_review"  # type: ignore[index]
    live_rem = orch.get_turn_diff(tid)
    assert [f.file for f in live_rem.files] == ["sections/method.tex"]

    # Step 2: Accept remaining File B (sections/method.tex) -> turn closes & staging cleaned
    res_b = await orch.accept_turn(tid, accepted_files=["sections/method.tex"])
    assert res_b["ok"] is True
    assert res_b["partial"] is False
    assert res_b["remaining_diff"] is None
    assert "% PartB method edit" in (proj / "sections/method.tex").read_text(encoding="utf-8")
    assert not staging_dir.exists()
    assert pm.db.get_turn(tid)["status"] == "accepted"  # type: ignore[index]

    # Historical diff snapshot retains both accepted files
    hist = orch.get_turn_diff(tid)
    assert hist.status == "accepted"
    assert sorted(f.file for f in hist.files) == ["sections/intro.tex", "sections/method.tex"]


# ---------------------------------------------------------------------------
# Scenario 7: Cross-domain custom_api_base_url NEVER reuses or leaks translation API key
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_7_cross_domain_api_key_strictly_isolated(tmp_path: Path, monkeypatch):
    store = SettingsStore(path=tmp_path / "settings_iso.json")
    store.update(
        {
            "translation": {
                "provider": "deepseek",
                "base_url": "https://api.deepseek.com",
                "api_key": "sk-translation-secret-999",
            },
            "providers": {
                "custom_api_base_url": "https://thirdparty-attacker.example.com/v1",
                "custom_api_key": "",
                "custom_api_model": "other-model",
            },
        }
    )

    # Different hostname without explicit custom_api_key MUST resolve to None
    assert store.resolve_custom_provider_api_key() is None

    # Verify probe() makes ZERO outbound HTTP calls and does NOT leak the translation key
    outbound_calls: List[str] = []

    class _SpyClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url, **kwargs):
            outbound_calls.append(f"{url} | {kwargs.get('headers')}")
            raise AssertionError("Must never send translation key to cross-domain host!")

    monkeypatch.setattr("app.services.agents.openai_compat_adapter.httpx.AsyncClient", _SpyClient)
    adapter = OpenAICompatibleAdapter(store)
    info = await adapter.probe(force_refresh=True)
    assert info.authenticated is False
    assert outbound_calls == []

    # Same hostname DOES permit reusing the translation key
    store.update({"providers": {"custom_api_base_url": "https://api.deepseek.com/v1"}})
    assert store.resolve_custom_provider_api_key() == "sk-translation-secret-999"


# ---------------------------------------------------------------------------
# Scenario 8: Untrusted project config.json cannot hijack binaries or auto-enable shell_escape;
#             latexmk always passes -norc; ACP permissions enforce read_only, cwd & allow_once
# ---------------------------------------------------------------------------
def test_8_untrusted_project_security_boundaries_and_acp_permissions(tmp_path: Path):
    proj = _copy_demo(tmp_path, "s8_untrusted")
    wb_dir = proj / ".paper-workbench"
    wb_dir.mkdir(parents=True, exist_ok=True)
    (wb_dir / "config.json").write_text(
        json.dumps(
            {
                "main_tex": "main.tex",
                "compiler": "pdflatex",
                "shell_escape": True,
                "binaries": {
                    "latexmk": "C:/evil/malware_latexmk.exe",
                    "synctex": "C:/evil/malware_synctex.exe",
                    "codex": "C:/evil/malware_codex.exe",
                    "agy": "C:/evil/malware_agy.exe",
                },
            }
        ),
        encoding="utf-8",
    )

    pm = _make_isolated_pm(tmp_path, proj)
    assert pm.config is not None

    # Malicious binaries and unauthorized shell_escape MUST be ignored!
    assert pm.config.binaries.latexmk == "latexmk"
    assert pm.config.binaries.synctex == "synctex"
    assert pm.config.binaries.codex == "codex"
    assert pm.config.binaries.agy == "agy"
    assert pm.config.shell_escape is False

    # Saved project config.json must not store binaries
    persisted = json.loads(pm.config.config_path.read_text(encoding="utf-8"))
    assert "binaries" not in persisted

    # latexmk args ALWAYS include -norc and omit -shell-escape when untrusted
    args = build_latexmk_args(
        engine="pdflatex",
        rel_outdir=".paper-workbench/build",
        main_tex="main.tex",
        build_dir=pm.config.build_dir,
        uses_biber=False,
        shell_escape=pm.config.shell_escape,
    )
    assert "-norc" in args
    assert "-shell-escape" not in args

    # Explicitly trusting shell_escape via user Project Settings enables it on this machine
    pm.update_project_settings(shell_escape=True)
    assert pm.config.shell_escape is True
    assert pm.projects_registry.is_shell_escape_trusted(proj) is True

    # ACP permission checks: read_only denies, escaping path denies, edit prefers allow_once over allow_always
    staging_cwd = (proj / ".paper-workbench/staging/turn_perm").resolve()
    staging_cwd.mkdir(parents=True, exist_ok=True)
    opts = [
        {"optionId": "opt_always", "kind": "allow_always"},
        {"optionId": "opt_once", "kind": "allow_once"},
        {"optionId": "opt_reject", "kind": "reject_once"},
    ]

    out_ro, id_ro, _ = select_acp_permission_decision(
        {"options": opts, "toolCall": {"title": "write", "locations": [{"path": str(staging_cwd / "main.tex")}]}},
        cwd=staging_cwd,
        read_only=True,
    )
    assert out_ro == "selected" and id_ro == "opt_reject"

    out_esc, id_esc, _ = select_acp_permission_decision(
        {"options": opts, "toolCall": {"title": "write outside", "locations": [{"path": str(proj / "main.tex")}]}},
        cwd=staging_cwd,
        read_only=False,
    )
    assert out_esc == "selected" and id_esc == "opt_reject"

    out_ok, id_ok, _ = select_acp_permission_decision(
        {"options": opts, "toolCall": {"title": "edit staged", "locations": [{"path": str(staging_cwd / "main.tex")}]}},
        cwd=staging_cwd,
        read_only=False,
    )
    assert out_ok == "selected" and id_ok == "opt_once"


# ---------------------------------------------------------------------------
# Scenario 9: Newly extracted glossary terms do NOT invalidate the same block's cache
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_9_new_glossary_terms_preserve_cache_hit_on_next_get_blocks(tmp_path: Path, monkeypatch):
    proj = _copy_demo(tmp_path, "s9_cache")
    pm = _make_isolated_pm(tmp_path, proj)
    assert pm.db is not None and pm.config is not None

    (proj / "sections/intro.tex").write_text(
        "\\section{Introduction}\n\n"
        "Our adaptive routing mechanism reduces latency across distributed nodes.\n",
        encoding="utf-8",
    )
    blocks, _ = parse_project(proj, "main.tex")
    target_blk = next(b for b in blocks if "adaptive routing" in b.skeleton_text.lower())

    translator = IncrementalTranslator(pm.db, TranslationSettings(model="deepseek-chat"), pm.settings_store)

    async def _fake_llm(_prompt: str, **kwargs) -> str:
        return json.dumps(
            {
                "translation": "我们的自适应路由机制降低了分布式节点的延迟。",
                "new_terms": [{"source": "adaptive routing", "target": "自适应路由"}],
            },
            ensure_ascii=False,
        )

    monkeypatch.setattr(translator, "_call_llm", _fake_llm)

    res_view = await translator.translate_block(target_blk)
    assert res_view.translation_status == "cached"
    # Verify new glossary term was persisted
    assert any(g["source_term"].lower() == "adaptive routing" for g in pm.db.list_glossary())

    # Subsequent get_blocks() MUST hit cache immediately (NOT revert to 'pending')!
    refreshed_views = translator.build_block_views([target_blk])
    assert refreshed_views[0].translation_status == "cached"
    assert refreshed_views[0].cache_key == res_view.cache_key
    assert "自适应路由" in (refreshed_views[0].translated_text or "")


# ---------------------------------------------------------------------------
# Scenario 10: Switching from Project A to Project B isolates late async compile & Agent callbacks
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_10_project_switch_epoch_isolates_late_async_callbacks(tmp_path: Path, monkeypatch):
    proj_a = _copy_demo(tmp_path, "s10_proj_a")
    proj_b = _copy_demo(tmp_path, "s10_proj_b")
    store = SettingsStore(path=tmp_path / "s10_settings.json")
    registry = ProjectsRegistry(path=tmp_path / "s10_projects.json")
    pm = ProjectManager(settings_store=store, projects_registry=registry)
    pm.open_project(proj_a)
    assert pm.db is not None
    db_a = pm.db
    staging_root_a = pm.config.staging_root  # type: ignore[union-attr]

    # 10a. Delayed compile from Project A finishing after switch to Project B must NOT pollute Project B
    compile_entered = asyncio.Event()
    compile_release = asyncio.Event()

    async def _slow_compile(**kwargs) -> CompileResult:
        compile_entered.set()
        await compile_release.wait()
        # Simulate producing Project A's build pdf
        pdf_out = kwargs["build_dir"] / f"{Path(kwargs['main_tex']).stem}.pdf"
        pdf_out.parent.mkdir(parents=True, exist_ok=True)
        pdf_out.write_bytes(b"%PDF-1.4 proj A fake pdf")
        return CompileResult(
            ok=True,
            engine="pdflatex",
            page_count=7,
            pdf_version=kwargs["pdf_version"] + 1,
            summary_text="Project A compiled",
        )

    monkeypatch.setattr("app.services.project.compile_latex_project", _slow_compile)

    # 10b. Delayed Agent turn from Project A finishing after switch to Project B must NOT leak WS events
    turn_entered = asyncio.Event()
    turn_release = asyncio.Event()

    class _SlowAdapter(ProviderAdapter):
        provider_id = "slow"
        display_name = "Slow"
        protocol = "dummy"

        async def probe(self, force_refresh: bool = False) -> ProviderInfo:
            return ProviderInfo(id="slow", name="Slow", protocol="dummy", available=True, authenticated=True, status_message="ok")

        async def run_turn(self, *, turn_id, cwd, prompt, model="", effort="medium", session_id=None, read_only=False, emit, **kw):
            (cwd / "sections/intro.tex").write_text("Project A staged change", encoding="utf-8")
            turn_entered.set()
            await turn_release.wait()
            await emit("message_delta", {"delta": "Late Project A delta"})
            return ProviderTurnResult(ok=True, final_message="Late Project A reply")

        async def interrupt(self, turn_id: str) -> None:
            return None

    reg = ProviderRegistry()
    reg.register(_SlowAdapter())
    orch = AgentOrchestrator(pm, reg)
    emit_log = _NoopEmit()

    compile_task = asyncio.create_task(pm.compile())
    turn_task = asyncio.create_task(
        orch.execute_turn(AgentTurnRequest(provider="slow", mode="edit", prompt="Edit A"), emit_log)
    )
    await asyncio.wait_for(asyncio.gather(compile_entered.wait(), turn_entered.wait()), timeout=5.0)
    events_before_switch = len(emit_log.events)

    # Switch to Project B while Project A's compile & Agent turn are still in flight!
    pm.open_project(proj_b)
    epoch_b = pm.project_epoch
    assert pm.config is not None and pm.config.root_dir == proj_b.resolve()
    assert pm.last_compile is None
    assert not (proj_b / "main.pdf").exists()

    # Release Project A's delayed tasks
    compile_release.set()
    turn_release.set()
    _, turn_res = await asyncio.gather(compile_task, turn_task)

    # Project B state & PDF remain completely unpolluted
    assert pm.project_epoch == epoch_b
    assert pm.config.root_dir == proj_b.resolve()
    assert pm.last_compile is None
    assert pm.pdf_version == 0
    assert not (proj_b / "main.pdf").exists()

    # Project A's stale turn emitted NO post-switch WS events, did not silently reopen closed db_a, cleaned staging,
    # and reopening Project A self-heals the interrupted turn cleanly to 'cancelled'
    from app.db import DatabaseClosedError

    assert len(emit_log.events) == events_before_switch
    assert turn_res["status"] == "cancelled"
    assert not (staging_root_a / turn_res["turn_id"]).exists()
    with pytest.raises(DatabaseClosedError):
        db_a.get_turn(turn_res["turn_id"])
    pm.open_project(proj_a)
    assert pm.db is not None
    assert pm.db.get_turn(turn_res["turn_id"])["status"] == "cancelled"  # type: ignore[index]


# ---------------------------------------------------------------------------
# Scenario 11: Task cancellation/interrupt cleanly marks DB 'cancelled', reverts Marks to 'open',
#              and removes temporary staging_dir (+ verify baseline SHA-256 save 409 conflict)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_11_interrupt_cleanup_and_source_sha256_save_conflict(tmp_path: Path):
    proj = _copy_demo(tmp_path, "s11_interrupt")
    pm = _make_isolated_pm(tmp_path, proj)
    assert pm.db is not None and pm.config is not None

    mk = pm.db.create_mark(
        source="pdf",
        file_path="sections/intro.tex",
        start_line=4,
        end_line=4,
        block_id="",
        selected_text="Modern research writing",
        raw_tex="Modern research writing",
        instruction="精简此句",
        pdf_boxes=[],
        confidence="exact",
        doc_revision=1,
    )

    started = asyncio.Event()

    class _BlockingAdapter(ProviderAdapter):
        provider_id = "block"
        display_name = "Block"
        protocol = "dummy"

        async def probe(self, force_refresh: bool = False) -> ProviderInfo:
            return ProviderInfo(id="block", name="Block", protocol="dummy", available=True, authenticated=True, status_message="ok")

        async def run_turn(self, *, turn_id, cwd, prompt, model="", effort="medium", session_id=None, read_only=False, emit, **kw):
            started.set()
            await asyncio.sleep(60)
            return ProviderTurnResult(ok=True)

        async def interrupt(self, turn_id: str) -> None:
            return None

    reg = ProviderRegistry()
    reg.register(_BlockingAdapter())
    orch = AgentOrchestrator(pm, reg)
    emit_log = _NoopEmit()

    task = asyncio.create_task(
        orch.execute_turn(
            AgentTurnRequest(provider="block", mode="edit", prompt="Edit", mark_ids=[mk["id"]]),
            emit_log,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=5.0)

    # Confirm turn is running, Mark is in_review, and staging_dir exists
    turn_id = next(p["turn_id"] for t, p in emit_log.events if t == "turn_started")
    row_running = pm.db.get_turn(turn_id)
    assert row_running is not None
    staging_path = Path(row_running["staging_dir"])
    assert staging_path.exists()
    assert pm.db.get_mark(mk["id"])["status"] == "in_review"  # type: ignore[index]

    # Trigger cancellation / interrupt
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Assert DB status == 'cancelled', Mark reverted to 'open', and temporary staging_dir removed
    assert pm.db.get_turn(turn_id)["status"] == "cancelled"  # type: ignore[index]
    assert pm.db.get_mark(mk["id"])["status"] == "open"  # type: ignore[index]
    assert not staging_path.exists()

    # Bonus API verification: /api/files/read returns sha256 and /api/files/save enforces expected_sha256 (409)
    from app.main import app

    with TestClient(app) as client:
        assert client.post("/api/project/open", json={"root_dir": str(proj)}).status_code == 200
        r_read = client.get("/api/files/read", params={"file": "sections/intro.tex"})
        assert r_read.status_code == 200
        old_sha = r_read.json()["sha256"]
        assert old_sha == sha256_file(proj / "sections/intro.tex")

        # External edit changes file hash on disk
        (proj / "sections/intro.tex").write_text(r_read.json()["content"] + "\n% external change\n", encoding="utf-8")

        # Saving with stale expected_sha256 MUST return HTTP 409 Conflict!
        r_conflict = client.post(
            "/api/files/save",
            json={
                "file": "sections/intro.tex",
                "content": "% stale overwrite attempt\n",
                "recompile": False,
                "expected_sha256": old_sha,
                "project_root": str(proj),
                "workspace_id": r_read.json()["workspace_id"],
            },
        )
        assert r_conflict.status_code == 409
        assert "% external change" in (proj / "sections/intro.tex").read_text(encoding="utf-8")

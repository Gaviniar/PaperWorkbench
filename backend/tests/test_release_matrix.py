"""Release matrix for workspaces, journal recovery, proposals and frozen translation."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import httpx
import pytest
from fastapi.testclient import TestClient

from app.models.schemas import AgentTurnRequest, CompileResult, McpEditItem, McpProposeEditRequest
from app.services import orchestrator, staging
from app.services.agents.base import ProviderRegistry, ProviderTurnResult
from app.services.orchestrator import AgentOrchestrator, TurnStateError
from app.services.settings_store import SettingsStore
from test_wal_and_isolation import _copy_demo, _make_mark, _make_pm, _EmitSpy

INTRO = "sections/intro.tex"


async def success(*args, **kwargs):
    return CompileResult(ok=True, engine="pdflatex", summary_text="ok")


def edit(label="Updated"):
    return McpProposeEditRequest(
        summary=label, edits=[McpEditItem(file=INTRO, search="Modern research writing", replace=label)]
    )


@pytest.fixture
def paper(tmp_path, monkeypatch):
    root = _copy_demo(tmp_path, "paper")
    pm = _make_pm(tmp_path, root)
    monkeypatch.setattr(orchestrator, "compile_staging", success)
    monkeypatch.setattr(pm, "compile", success)
    return pm, AgentOrchestrator(pm, ProviderRegistry()), root / INTRO


def test_workspace_save_and_undo_identity(tmp_path, monkeypatch):
    from app import main
    monkeypatch.setattr(orchestrator, "compile_staging", success)
    monkeypatch.setattr(main.project_manager, "compile", success)
    a, b = [_copy_demo(tmp_path, name) for name in ("A", "B")]
    with TestClient(main.app) as client:
        def open_paper(p):
            return client.post("/api/project/open", json={"root_dir": str(p)}).json()
        def accept(label):
            r = client.post("/api/mcp/propose-edit", json=edit(label).model_dump()).json()
            assert r["ok"]
            assert client.post(f"/api/turns/{r['turn_id']}/accept").json()["ok"]
            return client.get("/api/turns/last-undoable").json()["turn"]
        workspace = open_paper(a)["workspace_id"]
        old = client.get("/api/files/read", params={"file": "main.tex"}).json()
        target_a = accept("A changed")
        open_paper(b)
        target_b = accept("B changed")
        save = dict(file="main.tex", content="Only A", expected_sha256=old["sha256"],
                    workspace_id=workspace, project_root=str(a), recompile=False)
        for force in (True, False):
            assert client.post("/api/files/save", json={**save, "force": force}).status_code == 409
            assert client.post("/api/turns/undo-last", json={**target_a, "force": force}).status_code == 409
        assert "B changed" in (b / INTRO).read_text(encoding="utf-8")
        assert client.post("/api/turns/undo-last", json={**target_b, "accept_seq": -1}).status_code == 409
        assert client.post("/api/turns/undo-last", json=target_b).json()["ok"]
        current = open_paper(a)
        assert client.post("/api/files/save", json=save).status_code == 409
        save["workspace_id"] = current["workspace_id"]
        assert client.post("/api/files/save", json=save).json()["ok"]
        assert (a / "main.tex").read_bytes() == b"Only A"
        assert (b / "main.tex").read_bytes() == old["content"].encode()


@pytest.mark.parametrize("action", ["accept", "undo"])
@pytest.mark.parametrize("external", [False, True])
def test_interrupted_commit(tmp_path, action, external):
    root = _copy_demo(tmp_path, "crash")
    src = root / INTRO
    original = src.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    src.write_bytes(original)
    child = """
import asyncio, os, sys
from pathlib import Path
sys.path.insert(0, 'tests')
from test_release_matrix import _make_pm, _EmitSpy, AgentOrchestrator, ProviderRegistry, edit, success, orchestrator
p = Path(sys.argv[1])
pm = _make_pm(p.parent, p)
pm.compile = orchestrator.compile_staging = success
orch = AgentOrchestrator(pm, ProviderRegistry())
async def run():
    prop = await orch.propose_external_edit(edit(), _EmitSpy())
    if sys.argv[2] == "accept":
        pm.db.commit_turn_accept_state = lambda *a, **k: os._exit(73)
    assert (await orch.accept_turn(prop.turn_id))["ok"]
    pm.db.commit_turn_undo = lambda *a, **k: os._exit(73)
    await orch.undo_last_turn()
asyncio.run(run())
"""
    proc = subprocess.run([sys.executable, "-c", child, str(root), action],
                          cwd=Path(__file__).resolve().parents[1], timeout=45)
    assert proc.returncode == 73
    assert (src.read_bytes() == original) == (action == "undo")
    if external:
        src.write_bytes(src.read_bytes() + b"% post-crash edit")
    pm = _make_pm(tmp_path, root)
    assert not pm.db.list_wal_journal_turns()
    if external:
        assert src.read_bytes().endswith(b"post-crash edit")
        assert pm.get_info().recovery_reports
    elif action == "accept":
        assert src.read_bytes() == original
        assert pm.db.get_active_turns()["pending_review"]
    else:
        assert b"Updated" in src.read_bytes()
        assert pm.db.get_last_undoable_turn()
    restored = src.read_bytes()
    pm.open_project(root)
    assert src.read_bytes() == restored


async def test_staging_baseline_matches_copy(paper, monkeypatch):
    pm, orch, src = paper
    copy = shutil.copy2

    def save_during_copy(path, dst, *args, **kwargs):
        result = copy(path, dst, *args, **kwargs)
        if path == src:
            src.write_bytes(src.read_bytes() + b"% external")
        return result

    monkeypatch.setattr(shutil, "copy2", save_during_copy)
    proposal = await orch.propose_external_edit(edit(), _EmitSpy())
    result = await orch.accept_turn(proposal.turn_id)
    assert result["conflicts"] == [INTRO]
    assert src.read_bytes().endswith(b"external")


async def test_verified_reset_then_new_edit(paper):
    pm, orch, src = paper
    original = src.read_text(encoding="utf-8")
    tid = (await orch.propose_external_edit(edit(), _EmitSpy())).turn_id
    assert (await orch.verify_turn_compile(tid, {INTRO: original})).ok
    assert not orch.get_turn_diff(tid).files
    with pytest.raises(TurnStateError):
        await orch.accept_turn(tid, file_overrides={"main.tex": "out of scope"})
    result = await orch.accept_turn(tid, file_overrides={INTRO: original + "% later edit"})
    assert result["ok"] and result["written_files"] == [INTRO]
    assert src.read_bytes().endswith(b"later edit")


@pytest.mark.parametrize("newline", [b"\n", b"\r\n", b"\r"])
async def test_atomic_undo_and_exact_bytes(paper, monkeypatch, newline):
    pm, orch, src = paper
    original = b"\xef\xbb\xbf" + newline.join(src.read_bytes().splitlines()) + b"\r\n"
    src.write_bytes(original)
    mark = _make_mark(pm.db)
    tid = (await orch.propose_external_edit(edit(), _EmitSpy())).turn_id
    pm.db.bind_marks_to_turn([mark["id"]], tid)
    assert (await orch.accept_turn(tid))["ok"]
    accepted = src.read_bytes()
    # Abort SQLite after its turn update, during the mark transition.
    with pm.db.connect() as conn:
        conn.execute("""CREATE TRIGGER stop_undo BEFORE UPDATE ON marks WHEN NEW.status='open'
                        BEGIN SELECT RAISE(ABORT,'undo fault'); END""")
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError, match="undo fault"):
        await orch.undo_last_turn()
    assert src.read_bytes() == accepted
    assert pm.db.get_turn(tid)["status"] == "accepted"
    assert pm.db.get_mark(mark["id"])["status"] == "resolved"
    with pm.db.connect() as conn:
        conn.execute("DROP TRIGGER stop_undo")
    assert (await orch.undo_last_turn())["ok"]
    assert src.read_bytes() == original
    assert pm.db.get_mark(mark["id"])["status"] == "open"


@pytest.mark.parametrize("during", [True, False])
async def test_dependency_content_and_compile_window(paper, monkeypatch, during):
    pm, orch, src = paper
    asset = pm.config.root_dir / "measurements.inc"
    asset.write_bytes(b"original")
    stamp = asset.stat()
    original = src.read_bytes()

    def replace():
        asset.write_bytes(b"modified")
        os.utime(asset, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))

    async def compile_check(*args, **kwargs):
        if asset.read_bytes() == b"modified":
            return CompileResult(ok=False, engine="pdflatex", summary_text="changed dependency")
        if during:
            replace()
        return await success()

    monkeypatch.setattr(orchestrator, "compile_staging", compile_check)
    tid = (await orch.propose_external_edit(edit(), _EmitSpy())).turn_id
    if not during:
        replace()
    assert not (await orch.accept_turn(tid))["ok"]
    assert src.read_bytes() == original


async def test_frozen_translation_on_invalid_response(paper, monkeypatch):
    pm, _, _ = paper
    pm.settings_store.update({"translation": {"provider": "ollama", "base_url": "http://localhost:11434/v1"}})
    cfg = pm.translator.freeze_batch_config(workspace_trusted=False)
    urls = []

    async def invalid_json(self, url, **kwargs):
        urls.append(url)
        pm.settings_store.update({"translation": {"provider": "custom", "base_url": "https://example.invalid",
                                                   "api_key": "dummy"}})
        return httpx.Response(200, request=httpx.Request("POST", url), json={"choices": None})

    monkeypatch.setattr(httpx.AsyncClient, "post", invalid_json)
    block = next(b for b in pm.blocks if b.translatable and b.skeleton_text)
    await pm.translator.translate_blocks_sequential_context(pm.blocks, [block.block_id], force=True, batch_config=cfg)
    assert urls == ["http://localhost:11434/v1/chat/completions"]


async def test_cancel_after_agent_published(paper):
    pm, orch, _ = paper
    published, release = asyncio.Event(), asyncio.Event()

    class Adapter:
        provider_id = "test"

        async def run_turn(self, cwd, **kwargs):
            (cwd / INTRO).write_bytes(b"Updated")
            return ProviderTurnResult(ok=True)

    async def paused_emit(name, payload):
        if name == "diff_ready":
            published.set()
            await release.wait()

    orch.registry.register(Adapter())
    handle = orch.start_turn_task(AgentTurnRequest(provider="test", prompt="Edit"), paused_emit)
    try:
        await asyncio.wait_for(published.wait(), 5)
        result = await orch.cancel_active_turn(turn_id=handle.turn_id)
        assert result["already_finished"] and not result["cancelled"]
        assert orch.get_turn_diff(handle.turn_id).status == "pending_review"
    finally:
        release.set()
        await handle.task


async def test_mcp_reservation_and_cancellation(paper, monkeypatch):
    pm, orch, src = paper
    started, release = asyncio.Event(), asyncio.Event()

    async def paused(*args, **kwargs):
        started.set()
        await release.wait()
        return await success()

    monkeypatch.setattr(orchestrator, "compile_staging", paused)
    emit = _EmitSpy()
    task = asyncio.create_task(orch.propose_external_edit(edit(), emit))
    try:
        await asyncio.wait_for(started.wait(), 5)
        row = pm.db.get_active_turns()["running"]
        assert not (await asyncio.wait_for(orch.propose_external_edit(edit(), emit), 2)).ok
        with pytest.raises(TurnStateError):
            orch.start_turn_task(AgentTurnRequest(provider="test", prompt="Edit"), emit)
        assert (await orch.cancel_active_turn(turn_id=row["turn_id"]))["cancelled"]
    finally:
        release.set()
        proposal = await task
    assert not proposal.ok and proposal.build_status == "cancelled"
    assert pm.db.get_turn(row["turn_id"])["status"] == "cancelled"
    assert not Path(row["staging_dir"]).exists()
    assert not pm.db.get_active_turns()["pending_review"]
    assert not any(event == "diff_ready" for event, _ in emit.events)
    assert (await orch.propose_external_edit(edit(), emit)).ok


async def test_large_dat_real_latex(tmp_path):
    root = _copy_demo(tmp_path, "large")
    (root / "main.tex").write_text(
        r"\documentclass{article}\begin{document}\input{sections/intro}\input{data.dat}\end{document}",
        encoding="utf-8",
    )
    (root / INTRO).write_text("Modern research writing", encoding="utf-8")
    data = root / "data.dat"
    data.write_bytes(b"Measurements.\n" + (b"%" + b" " * 1022 + b"\n") * 16385)
    assert data.stat().st_size > staging._MAX_STAGING_FILE_BYTES
    pm = _make_pm(tmp_path, root)
    orch = AgentOrchestrator(pm, ProviderRegistry())
    assert (await pm.compile()).ok
    proposal = await orch.propose_external_edit(edit(), _EmitSpy())
    assert proposal.build_status == "ok", proposal.build_summary
    data.rename(root / "archived.dat")
    assert not (await orch.accept_turn(proposal.turn_id))["ok"]


def test_legacy_translation_env(tmp_path, monkeypatch):
    monkeypatch.setenv("VENDOR_TEST", "dummy")
    path = tmp_path / "legacy.json"
    path.write_text(json.dumps({"schema_version": 3, "translation": {
        "base_url": "https://a.example/v1", "api_key_env": "VENDOR_TEST", "provider": "custom",
    }}), encoding="utf-8")
    store = SettingsStore(path=path)
    assert store.resolve_translation_api_key() == "dummy"
    assert SettingsStore(path=path).resolve_translation_api_key() == "dummy"
    form = store.to_public_dict()["translation"]
    store.update({"translation": {**form, "base_url": "https://b.example/v1"}})
    assert SettingsStore(path=path).resolve_translation_api_key() is None


async def test_partial_accept_keeps_later_edit_and_undo(paper):
    pm, orch, src = paper
    first = (pm.config.root_dir / "main.tex")
    original = src.read_bytes()
    first_original = first.read_bytes()
    proposal = edit()
    proposal.edits.append(McpEditItem(file="main.tex", content="First"))
    tid = (await orch.propose_external_edit(proposal, _EmitSpy())).turn_id
    before = src.read_text(encoding="utf-8")
    assert (await orch.verify_turn_compile(tid, {INTRO: before})).ok
    result = await orch.accept_turn(tid, accepted_files=["main.tex"], file_overrides={INTRO: before + "% later"})
    assert result["partial"] and result["written_files"] == ["main.tex"]
    assert src.read_bytes() == original and first.read_bytes() == b"First"
    assert orch.get_turn_diff(tid).files[0].after_content.endswith("% later")
    assert (await orch.accept_turn(tid))["ok"]
    assert src.read_bytes().endswith(b"% later")
    assert (await orch.undo_last_turn())["ok"]
    assert first.read_bytes() == first_original and src.read_bytes() == original


async def test_changed_entry_point_revalidates(paper, monkeypatch):
    pm, orch, src = paper
    (pm.config.root_dir / "other.tex").write_bytes(b"invalid entry")
    original = src.read_bytes()
    tid = (await orch.propose_external_edit(edit(), _EmitSpy())).turn_id
    pm.update_project_settings(main_tex="other.tex")

    async def error(directory, main_tex, *args, **kwargs):
        assert main_tex == "other.tex"
        return CompileResult(ok=False, engine="pdflatex", summary_text="bad entry")

    monkeypatch.setattr(orchestrator, "compile_staging", error)
    result = await orch.accept_turn(tid)
    assert not result["ok"] and result["build_error"] == "bad entry"
    assert src.read_bytes() == original


async def test_older_undo_target_in_same_workspace(paper):
    pm, orch, src = paper
    tid = (await orch.propose_external_edit(edit(), _EmitSpy())).turn_id
    assert (await orch.accept_turn(tid))["ok"]
    old_seq = pm.db.get_last_undoable_turn()["accept_seq"]
    proposal = edit()
    proposal.edits = [McpEditItem(file=INTRO, search="Updated", replace="Second revision")]
    new = (await orch.propose_external_edit(proposal, _EmitSpy())).turn_id
    assert (await orch.accept_turn(new))["ok"]
    with pytest.raises(TurnStateError):
        await orch.undo_last_turn(force=True, expected_turn=tid, expected_seq=old_seq,
                                  workspace_id=pm.current_session().workspace_id)
    assert b"Second revision" in src.read_bytes()


@pytest.mark.parametrize("external", [False, True])
async def test_interrupted_multifile_create_delete(paper, external):
    from app.services import file_transaction as tx
    pm, orch, src = paper
    root = pm.config.root_dir
    tid = (await orch.propose_external_edit(edit(), _EmitSpy())).turn_id
    old = src.read_bytes()
    created = root / "new.tex"
    untouched = root / "main.tex"
    original_main = untouched.read_bytes()
    plan = {INTRO: None, "new.tex": "created", "main.tex": "not written"}
    before = tx.snapshot(root, plan)
    tx.begin(pm.db, tid, "pending_review", before, plan)
    src.unlink()
    created.write_bytes(b"created")
    if external:
        src.write_bytes(b"external replacement")
        created.write_bytes(b"updated outside")
    for _ in range(2):
        pm.open_project(root)
        assert not pm.db.list_wal_journal_turns()
        assert pm.db.get_turn(tid)["status"] == "pending_review"
        assert untouched.read_bytes() == original_main
        if external:
            assert src.read_bytes() == b"external replacement"
            assert created.read_bytes() == b"updated outside"
            reports = list((root / ".paper-workbench/recovery").glob("*.json"))
            assert len(reports) == 1
            report = json.loads(reports[0].read_bytes())
            assert set(report["preserved_files"]) == {INTRO, "new.tex"}
            assert report["journal"]["pre_backups"][INTRO].encode() == old
        else:
            assert src.read_bytes() == old
            assert not created.exists()


async def test_repeated_undo_preserves_mixed_endings(paper):
    pm, orch, src = paper
    original = b"\xef\xbb\xbfModern research writing\r\nA\nB\rC"
    src.write_bytes(original)
    tid = (await orch.propose_external_edit(edit(), _EmitSpy())).turn_id
    assert (await orch.accept_turn(tid))["ok"]
    first = src.read_bytes()
    proposal = edit()
    proposal.edits = [McpEditItem(file=INTRO, search="Updated", replace="Later")]
    tid = (await orch.propose_external_edit(proposal, _EmitSpy())).turn_id
    assert (await orch.accept_turn(tid))["ok"]
    assert (await orch.undo_last_turn())["ok"]
    assert src.read_bytes() == first
    assert (await orch.undo_last_turn())["ok"]
    assert src.read_bytes() == original


def test_open_failure_keeps_previous_workspace(paper, tmp_path, monkeypatch):
    pm, _, _ = paper
    old = pm.current_session()
    other = _copy_demo(tmp_path, "unavailable")

    def fail_recovery(*args):
        raise OSError("recovery unavailable")

    monkeypatch.setattr(pm, "_heal_interrupted_project_state", fail_recovery)
    with pytest.raises(OSError, match="recovery unavailable"):
        pm.open_project(other)
    assert pm.is_session_current(old)
    assert pm.config is old.config and pm.db is old.db
    assert pm.get_info().workspace_id == old.workspace_id


def test_failed_open_keeps_watcher(tmp_path):
    from app import main
    with TestClient(main.app) as client:
        root = _copy_demo(tmp_path, "current")
        info = client.post("/api/project/open", json={"root_dir": str(root)}).json()
        watcher = main._watcher_task
        assert watcher is not None and not watcher.done()
        response = client.post("/api/project/open", json={"root_dir": str(tmp_path / "missing")})
        assert response.status_code == 404
        assert main._watcher_task is watcher and not watcher.done()
        assert client.get("/api/project").json()["workspace_id"] == info["workspace_id"]

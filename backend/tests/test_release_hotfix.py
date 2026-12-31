"""Regression coverage for the v0.0.5 replacement build. No live provider calls."""
import asyncio
import base64
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.db import WorkbenchDB
from app.models.schemas import AgentTurnRequest, ChatSessionResetRequest
from app.services.agents.acp_adapter import _normalize_acp_permission_request
from app.services.agents.base import ProviderRegistry, ProviderTurnResult, clean_tool_display
from app.services.agents.codex_adapter import select_codex_approval_decision
from app.services.agents.openai_compat_adapter import OpenAICompatibleAdapter
from app.services.attachments import save_attachment
from app.services.orchestrator import AgentOrchestrator, TurnStateError
from app.services.permissions import (
    PermissionManager, evaluate_permission, inspect_acp_permission_options, make_session_approval_key,
)
from app.services.staging import prepare_staging
from test_phase2_controls import _copy_demo, _make_isolated_pm, _EventCollector, _ScriptedAdapter, _VALID_PNG


def command(root, argv):
    return _normalize_acp_permission_request({
        "options": [{"kind": "allow_once", "optionId": "once"}],
        "toolCall": {"kind": "execute", "title": "Format", "rawInput": {"command": argv}},
    }, cwd=root, read_only=False, session_id="s", permission_mode="workspace-auto")[0]


@pytest.mark.asyncio
async def test_acp_exact_arguments_and_scopes(tmp_path):
    options = [{"optionId": "p", "kind": "allow_always"}]
    for bad in ([], options, [None], [{"kind": "allow_once"}],
                [{"kind": "allow_session", "optionId": "long"}],
                [{"kind": "allow_custom_once", "optionId": "custom"}],
                options + [{"optionId": "p", "kind": "allow_once"}]):
        assert inspect_acp_permission_options(bad).supported_decisions == ("reject",)
    assert inspect_acp_permission_options(options + [{"optionId": "o", "kind": "allow_once"}]).allow_once_id == "o"
    vectors = [["format", "a b.tex"], ["format", "a", "b.tex"], ["format", "", "a b.tex"]]
    reqs = [command(tmp_path, argv) for argv in vectors]
    assert [list(req.command_argv) for req in reqs] == vectors
    assert len({make_session_approval_key(req) for req in reqs}) == 3
    pm = PermissionManager()
    events = []
    async def reply(event, payload):
        if event == "permission_requested":
            events.append(payload)
            await pm.resolve(request_id=payload["request_id"], decision="allow_session", emit=reply)
    for req in reqs + reqs:
        assert await pm.request_approval(req, "", reply) == "allow_session"
    assert len(events) == 3


def test_secret_display_and_staging(tmp_path):
    secret = "EXAMPLEONLY123456789"
    req = command(tmp_path, ["fmt", "Authorization:", "Bearer", secret, "--password", secret,
                             "--api-key", secret, "--token", secret, "tail.tex"])
    card = PermissionManager().build_display_payload(request_id="id", req=req, reason=req.command, expires_at_iso="")
    assert card["sensitive_redacted"] and secret not in json.dumps(card)
    assert secret not in str(clean_tool_display(req.command, req.command, "", tmp_path))
    assert card["args"][-1] == "tail.tex" and secret in req.command_argv
    staging = tmp_path / ".paper-workbench" / "staging"
    for cwd, path, allowed in [
        (tmp_path, ".paper-workbench/staging/old/main.tex", False),
        (tmp_path, "main.tex", True),
        (staging / "now", str(staging / "old" / "main.tex"), False),
        (staging / "now", "main.tex", True),
    ]:
        result, _ = select_codex_approval_decision("item/fileRead/requestApproval", {"path": path},
                                                    cwd=cwd, orig_root_dir=tmp_path, read_only=True)
        assert (result == "accept") == allowed
        acp = _normalize_acp_permission_request({
            "options": [{"kind": "allow_once", "optionId": "once"}],
            "toolCall": {"kind": "read", "locations": [{"path": path}]},
        }, cwd=cwd, read_only=True)[0]
        assert (evaluate_permission(acp, orig_root_dir=tmp_path).disposition == "allow") == allowed


@pytest.mark.asyncio
async def test_delayed_delivery_expiry_and_cleanup(tmp_path, monkeypatch):
    now = [1.0]
    monkeypatch.setattr("app.services.permissions.time", SimpleNamespace(monotonic=lambda: now[0]))
    pm = PermissionManager(1)
    req = command(tmp_path, ["format", "x.tex"])
    async def slow(kind, payload):
        if kind == "permission_requested":
            now[0] += 1
            for _ in range(2):
                result = await pm.resolve(request_id=payload["request_id"], decision="allow_session", emit=slow)
                assert not result["ok"]
    assert await pm.request_approval(req, "", slow) == "expired"
    assert not pm._session_grants and not pm._pending
    with pytest.raises(RuntimeError):
        await pm.request_approval(req, "", AsyncMock(side_effect=RuntimeError()))
    assert not pm._pending
    entered = asyncio.Event()
    async def stuck(kind, payload):
        entered.set()
        await asyncio.Event().wait()
    task = asyncio.create_task(pm.request_approval(req, "", stuck))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not pm._pending


@pytest.mark.parametrize("migrated", [True, False])
def test_legacy_binding_reset_once(tmp_path, migrated):
    path = tmp_path / "legacy.db"
    db = WorkbenchDB(path)
    db.upsert_session(session_id="s", title="paper", provider="agy", model="m",
                      messages=[{"text": "hello"}], provider_session_id="unverified")
    db.close()
    conn = sqlite3.connect(path)
    with conn:
        conn.execute("PRAGMA user_version=0")
        if not migrated:
            conn.execute("ALTER TABLE chat_sessions DROP COLUMN native_provider")
    conn.close()
    db = WorkbenchDB(path)
    assert not db.get_session_provider_id("s", "agy")
    assert db.get_session("s")["messages"] == [{"text": "hello"}]
    db.update_session_provider_id("s", provider="codex", model="m", provider_session_id="verified")
    db.close()
    db = WorkbenchDB(path)
    assert db.get_session_provider_id("s", "codex") == "verified"
    db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["delete", "reset"])
@pytest.mark.parametrize("back", [True, False])
async def test_session_switch_during_shutdown(tmp_path, monkeypatch, operation, back):
    import app.main as main
    a, b = _copy_demo(tmp_path, "a"), _copy_demo(tmp_path, "b")
    pm = _make_isolated_pm(tmp_path, a)
    reg = ProviderRegistry()
    monkeypatch.setattr(main, "project_manager", pm)
    monkeypatch.setattr(main, "provider_registry", reg)
    monkeypatch.setattr(main, "orchestrator", AgentOrchestrator(pm, reg))
    def save(title):
        pm.db.upsert_session(session_id="same", title=title, provider="agy", model="", messages=[{"text": title}])
    save("A")
    async def switch(sid):
        pm.open_project(b)
        save("B")
        if back:
            pm.open_project(a)
    monkeypatch.setattr(reg, "close_session", switch)
    with pytest.raises(main.HTTPException) as err:
        if operation == "reset":
            await main.reset_chat_session_provider("same", ChatSessionResetRequest(messages=[], title="changed"))
        else:
            await main.delete_chat_session("same")
    assert err.value.status_code == 409
    for project, expected in [(a, "A"), (b, "B")]:
        pm.open_project(project)
        assert pm.db.get_session("same")["messages"] == [{"text": expected}]
    pm.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["reset_session_provider", "start_turn_task", "_reject_locked", None])
async def test_resend_atomicity(tmp_path, monkeypatch, failure):
    root = _copy_demo(tmp_path, "branch")
    pm = _make_isolated_pm(tmp_path, root)
    db = pm.db
    reg = ProviderRegistry()
    handler = AsyncMock(return_value=ProviderTurnResult(ok=True, final_message="ok"))
    reg.register(_ScriptedAdapter(handler))
    orch = AgentOrchestrator(pm, reg)
    tid = "turn_previous"
    stage, hashes = prepare_staging(root, pm.config.staging_root, tid)
    manual = stage / "main.tex"
    manual.write_text("manual changes", encoding="utf8")
    db.create_turn(turn_id=tid, session_id="s", provider="scripted-p2", model="", user_prompt="old",
                   context_obj={}, staging_dir=str(stage), baseline_hashes=hashes)
    db.update_turn(tid, status="pending_review")
    db.upsert_session(session_id="s", title="old", provider="scripted-p2", model="", messages=[{"text": "old"}])
    req = AgentTurnRequest(provider="scripted-p2", mode="ask", session_id="s", prompt="resend")
    branch = ChatSessionResetRequest(messages=[], title="new")
    if failure:
        def fail(*args, **kwargs):
            raise TurnStateError("failure")
        monkeypatch.setattr(db if failure == "reset_session_provider" else orch, failure, fail)
        with pytest.raises(TurnStateError):
            await orch.start_branch_task(req, branch, tid, _EventCollector())
        assert db.get_session("s")["messages"] == [{"text": "old"}]
        assert db.get_turn(tid)["status"] == "pending_review"
        assert manual.read_text(encoding="utf8") == "manual changes"
        handler.assert_not_awaited()
    else:
        handle = await orch.start_branch_task(req, branch, tid, _EventCollector())
        assert (await handle.task)["status"] == "completed"
        assert db.get_turn(tid)["status"] == "rejected" and not stage.exists()
        handler.assert_awaited_once()
    pm.close()

@pytest.mark.asyncio
async def test_remote_request_images_and_steering(tmp_path, monkeypatch):
    root = _copy_demo(tmp_path, "privacy")
    pm = _make_isolated_pm(tmp_path, root)
    wb = pm.config.workbench_dir
    files = [save_attachment(wb, base64.b64encode(_VALID_PNG).decode())["id"] for _ in range(12)]
    paths = [wb / "attachments" / f for f in files]
    thumb = wb / "mark_thumbs" / "test.png"
    thumb.parent.mkdir(exist_ok=True)
    thumb.write_bytes(_VALID_PNG)
    mark = pm.db.create_mark(source="pdf_region", file_path="main.tex", start_line=1, end_line=2,
                             block_id="same", selected_text="dummy", raw_tex="a", instruction="check",
                             pdf_boxes=[], confidence="exact", doc_revision=1, thumbnail_path="mark_thumbs/test.png")
    pm.db.update_mark(mark["id"], selected=False)
    with (root / "main.tex").open("a", encoding="utf8") as tex:
        tex.write("\n% " + root.as_posix() + "/local-file.png\n")
    reg = ProviderRegistry()
    adapter = OpenAICompatibleAdapter(pm.settings_store)
    adapter._endpoint = lambda: ("https://mock.invalid", "dummy", "gpt-4o")
    reg.register(adapter)
    orch = AgentOrchestrator(pm, reg)
    requests = []
    entered = asyncio.Event()
    async def post(client, url, **kwargs):
        requests.append(json.dumps(kwargs["json"]))
        if len(requests) == 3:
            entered.set()
            await asyncio.Event().wait()
        return httpx.Response(200, request=httpx.Request("POST", url),
                              json={"choices": [{"message": {"content": '{"summary":"ok","edits":[]}'}}]})
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    async def send(**kwargs):
        return await orch.execute_turn(AgentTurnRequest(provider=adapter.provider_id, prompt="Explain", mode="ask",
                                       **kwargs), _EventCollector())
    for line, block in [(1, "other"), (5, "same")]:
        await send(context={"file": "main.tex", "start_line": line, "end_line": line, "block_id": block})
        assert "image_url" not in requests[-1] and root.as_posix() not in requests[-1]
    for ids in [[files[0], "missing.png"], files[:5]]:
        assert (await send(attachments=ids, mark_ids=[mark["id"]]))["status"] == "failed"
    assert len(requests) == 2
    task = asyncio.create_task(adapter.run_turn(turn_id="guide", cwd=root, prompt="begin",
                                                read_only=True, emit=_EventCollector()))
    await asyncio.wait_for(entered.wait(), 5)
    assert await adapter.steer("guide", "one", explicit_image_paths=paths[:4])
    assert await adapter.steer("guide", "two", explicit_image_paths=paths[4:8])
    with pytest.raises(ValueError, match="未发送"):
        await adapter.steer("guide", "three", explicit_image_paths=paths[8:])
    assert (await asyncio.wait_for(task, 5)).ok
    assert len(requests) == 4 and requests[-1].count("data:image/") == 8
    assert "three" not in requests[-1]
    paths[1].write_bytes(b"invalid")
    result = await adapter.run_turn(turn_id="mixed", cwd=root, prompt="inspect", explicit_image_paths=paths[:2],
                                    mark_thumb_paths=[thumb], read_only=True, emit=_EventCollector())
    assert not result.ok and len(requests) == 4
    pm.close()

@pytest.mark.asyncio
async def test_queue_receipts_survive_disconnect_without_duplicate_turn(tmp_path, monkeypatch):
    import app.main as main
    pm = _make_isolated_pm(tmp_path, _copy_demo(tmp_path, "queue"))
    reg = ProviderRegistry()
    handler = AsyncMock(return_value=ProviderTurnResult(ok=True, final_message="answer"))
    reg.register(_ScriptedAdapter(handler))
    orch = AgentOrchestrator(pm, reg)
    monkeypatch.setattr(main, "project_manager", pm)
    monkeypatch.setattr(main, "provider_registry", reg)
    monkeypatch.setattr(main, "orchestrator", orch)
    monkeypatch.setattr(main, "_turn_receipts", {})
    monkeypatch.setattr(main, "ws_hub", main.ConnectionHub())
    wsid = pm.current_session().workspace_id
    async def submit(action, **extra):
        data = {"session_id": "s", "provider": "scripted-p2", "mode": "ask", "request_id": "queued-1", **extra}
        wire = json.dumps({"workspace_id": wsid, "action": action, "payload": data})
        socket = Mock(headers={}, accept=AsyncMock(), send_json=AsyncMock(),
                      receive_text=AsyncMock(side_effect=[wire, main.WebSocketDisconnect()]))
        await main.ws_events(socket)
        return socket.send_json.await_args_list[0].args[0]

    assert (await submit("agent_turn", attachments=["missing.png"]))["type"] == "error"
    assert not main._turn_receipts
    admitted = await submit("agent_turn", prompt="queued")
    assert admitted["type"] == "turn_admitted" and admitted["payload"]["turn_id"]
    await asyncio.gather(*list(main._active_project_tasks))
    assert (await submit("turn_receipt")) == admitted
    assert (await submit("agent_turn", prompt="queued")) == admitted
    handler.assert_awaited_once()
    pm.close()

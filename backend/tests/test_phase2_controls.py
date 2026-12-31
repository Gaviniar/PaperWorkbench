"""Phase 2 tests:
(a) Partially-accepted stacked edits preserve `partially_accepted` status & Undo chain.
(b) Sandbox `file`/`filename` keys, pathless grep ellipsis/URL pass-through, and concurrent
    `tool_call`/`tool_result` pairing by `call_id` + `kind` + `file` + `duration_ms`.
(c) Multimodal image attachment magic-byte/size/traversal validation, upload API, & adapter pass-through.
(d) Session provider reset & branch truncation clearing native thread memory.
(e) `run_server.py --mcp`, `runtime.json` port auto-discovery, `PAPER_WORKBENCH_HOME` isolation,
    stale `pytest-of-` pruning, and `/api/runtime/mcp-config`.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pytest
from fastapi.testclient import TestClient

from app.config import DEFAULT_DEMO_DIR
from app.models.schemas import (
    AgentTurnRequest,
    CompileResult,
    ProviderInfo,
    TurnSteerRequest,
)
from app.services.agents.acp_adapter import AcpAdapter, select_acp_permission_decision
from app.services.agents.base import ProviderAdapter, ProviderRegistry, ProviderTurnResult
from app.services.agents.codex_adapter import CodexAppServerAdapter, select_codex_approval_decision
from app.services.attachments import MAX_ATTACHMENT_BYTES, detect_image_magic, save_attachment
from app.services.orchestrator import AgentOrchestrator
from app.services.project import ProjectManager
from app.services.settings_store import (
    ProjectsRegistry,
    SettingsStore,
    get_workbench_home,
    read_runtime_info,
    write_runtime_info,
)

# Minimal valid 1x1 PNG, JPEG, and WebP byte payloads
_VALID_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
_VALID_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
_VALID_WEBP = b"RIFF\x14\x00\x00\x00WEBPVP8 \x08\x00\x00\x00\x00\x00\x00\x00"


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


class _EventCollector:
    def __init__(self) -> None:
        self.events: List[tuple[str, Dict[str, Any]]] = []

    async def __call__(self, ev_type: str, payload: Dict[str, Any]) -> None:
        self.events.append((ev_type, payload))


class _ScriptedAdapter(ProviderAdapter):
    provider_id = "scripted-p2"
    display_name = "Scripted P2"
    protocol = "dummy"
    supports_native_resume = True

    def __init__(self, handler) -> None:
        self.handler = handler
        self.closed_sessions: List[str] = []

    async def probe(self, force_refresh: bool = False) -> ProviderInfo:
        return ProviderInfo(id=self.provider_id, name=self.display_name, protocol=self.protocol, available=True, authenticated=True)

    async def run_turn(
        self,
        *,
        turn_id: str,
        cwd: Path,
        prompt: str,
        model: str = "",
        effort: str = "medium",
        session_id: Optional[str] = None,
        provider_session_id: Optional[str] = None,
        fallback_prompt: Optional[str] = None,
        read_only: bool = False,
        image_paths: Optional[Sequence[Path]] = None,
        emit,
    ) -> ProviderTurnResult:
        return await self.handler(
            turn_id=turn_id,
            cwd=cwd,
            prompt=prompt,
            provider_session_id=provider_session_id,
            fallback_prompt=fallback_prompt,
            image_paths=list(image_paths or []),
        )

    async def interrupt(self, turn_id: str) -> None:
        return None

    async def close_session(self, session_id: str) -> None:
        self.closed_sessions.append(session_id)


# ---------------------------------------------------------------------------
# (a) Partial Accept + Stacked Edit -> Prev Turn Becomes `partially_accepted` & Undo Works
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_partial_accept_then_stacked_edit_preserves_undo_chain(tmp_path: Path, monkeypatch):
    proj = _copy_demo(tmp_path, "p2_partial_undo")
    pm = _make_isolated_pm(tmp_path, proj)
    assert pm.db is not None

    orig_intro = (proj / "sections" / "intro.tex").read_text(encoding="utf-8")

    async def _ok_compile(*_a, **_kw):
        return CompileResult(ok=True, engine="pdflatex", duration_ms=5, page_count=1, summary_text="ok")

    monkeypatch.setattr("app.services.orchestrator.compile_staging", _ok_compile)
    monkeypatch.setattr(pm, "compile", _ok_compile)

    reg = ProviderRegistry()
    orch = AgentOrchestrator(pm, reg)
    emit = _EventCollector()

    # Turn 1 edits TWO files: sections/intro.tex and sections/method.tex
    async def _t1(**kw) -> ProviderTurnResult:
        cwd: Path = kw["cwd"]
        for rel, tag in (("sections/intro.tex", "% P2_INTRO_T1"), ("sections/method.tex", "% P2_METHOD_T1")):
            p = cwd / rel
            p.write_text(p.read_text(encoding="utf-8") + f"\n{tag}\n", encoding="utf-8")
        return ProviderTurnResult(ok=True, final_message="Turn 1 edited 2 files")

    reg.register(_ScriptedAdapter(_t1))
    await orch.execute_turn(AgentTurnRequest(provider="scripted-p2", mode="edit", prompt="Edit both"), emit)
    tid1 = pm.db.get_active_turns()["pending_review"]["turn_id"]  # type: ignore[index]

    # Partially accept ONLY sections/intro.tex -> tid1 stays pending_review with non-empty backup_files_json
    acc_partial = await orch.accept_turn(tid1, accepted_files=["sections/intro.tex"])
    assert acc_partial["ok"] is True and acc_partial["partial"] is True
    assert "% P2_INTRO_T1" in (proj / "sections" / "intro.tex").read_text(encoding="utf-8")

    # Now stack Turn 2 on top of tid1 (modifying sections/method.tex further)
    async def _t2(**kw) -> ProviderTurnResult:
        cwd: Path = kw["cwd"]
        p = cwd / "sections" / "method.tex"
        p.write_text(p.read_text(encoding="utf-8") + "\n% P2_METHOD_T2\n", encoding="utf-8")
        return ProviderTurnResult(ok=True, final_message="Turn 2 refined method")

    reg.register(_ScriptedAdapter(_t2))
    await orch.execute_turn(AgentTurnRequest(provider="scripted-p2", mode="edit", prompt="Refine method"), emit)

    # CRITICAL INVARIANT: tid1 MUST transition to `partially_accepted` (NOT `superseded`) so Undo chain survives!
    row1 = pm.db.get_turn(tid1)
    assert row1 is not None and row1["status"] == "partially_accepted"
    undoable = pm.db.get_last_undoable_turn()
    assert undoable is not None and undoable["turn_id"] == tid1

    # Reject tid2 and undo tid1 -> sections/intro.tex MUST restore cleanly to pre-Turn-1 content!
    tid2 = pm.db.get_active_turns()["pending_review"]["turn_id"]  # type: ignore[index]
    await orch.reject_turn(tid2)
    undo_res = await orch.undo_last_turn(
        expected_turn=tid1,
        expected_seq=int(undoable["accept_seq"]),
        workspace_id=pm.current_session().workspace_id,
    )
    assert undo_res["ok"] is True
    assert (proj / "sections" / "intro.tex").read_text(encoding="utf-8") == orig_intro


# ---------------------------------------------------------------------------
# (b) Sandbox `file`/`filename` Keys, Pathless Grep Ellipsis/URL, & Concurrent `call_id` Pairing
# ---------------------------------------------------------------------------
def test_sandbox_file_filename_keys_and_pathless_grep_ellipsis_url(tmp_path: Path):
    staging = tmp_path / "staging"
    outside = tmp_path / "outside"
    (staging / "sections").mkdir(parents=True)
    outside.mkdir()
    in_file = staging / "sections" / "intro.tex"
    in_file.write_text("ok", encoding="utf-8")
    out_file = outside / "secret.tex"
    out_file.write_text("secret", encoding="utf-8")
    acp_opts = [
        {"optionId": "allow_once", "kind": "allow_once"},
        {"optionId": "reject_once", "kind": "reject_once"},
    ]

    # `file` and `filename` keys MUST be checked for both ACP & Codex
    for key in ("file", "filename"):
        o_ok, opt_ok, _ = select_acp_permission_decision(
            {"toolCall": {"title": "edit", "kind": "edit", "rawInput": {key: str(in_file)}}, "options": acp_opts},
            cwd=staging,
            read_only=False,
        )
        assert o_ok == "selected" and opt_ok == "allow_once"

        o_bad, opt_bad, _ = select_acp_permission_decision(
            {"toolCall": {"title": "edit", "kind": "edit", "rawInput": {key: str(out_file)}}, "options": acp_opts},
            cwd=staging,
            read_only=False,
        )
        assert o_bad == "selected" and opt_bad == "reject_once"

        assert select_codex_approval_decision("item/fileChange/requestApproval", {key: str(in_file)}, cwd=staging, read_only=False)[0] == "accept"
        assert select_codex_approval_decision("item/fileChange/requestApproval", {key: str(out_file)}, cwd=staging, read_only=False)[0] == "decline"

    # Pathless `search` / `grep` searching for ellipsis `...` or paper URL MUST be allowed!
    o_grep, opt_grep, reason_grep = select_acp_permission_decision(
        {
            "toolCall": {
                "title": "grep_search",
                "kind": "search",
                "rawInput": {
                    "query": "https://arxiv.org/abs/2501.00001",
                    "pattern": "x_1, ..., x_n",
                },
            },
            "options": acp_opts,
        },
        cwd=staging,
        read_only=False,
    )
    assert o_grep == "selected" and opt_grep == "allow_once", f"Grep falsely blocked: {reason_grep}"

    # Pathless `search` with real traversal in non-content field or network URL field MUST stay rejected!
    o_trav, opt_trav, _ = select_acp_permission_decision(
        {
            "toolCall": {
                "title": "grep_search",
                "kind": "search",
                "rawInput": {"scope": "../../etc", "query": "root"},
            },
            "options": acp_opts,
        },
        cwd=staging,
        read_only=False,
    )
    assert o_trav == "selected" and opt_trav == "reject_once"


_CONCURRENT_ACP_SCRIPT = r'''
import json, sys, time

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    m = msg.get("method", "")
    rid = msg.get("id")
    if m == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}})
    elif m == "session/new":
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "s_conc"}})
    elif m == "session/prompt":
        # Two concurrent reads finish OUT OF ORDER (call_2 completes before call_1)
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "tool_call", "toolCallId": "tc_1", "kind": "read", "title": "read_file",
            "rawInput": {"file": "sections/intro.tex"}
        }}})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "tool_call", "toolCallId": "tc_2", "kind": "read", "title": "read_file",
            "rawInput": {"file": "sections/method.tex"}
        }}})
        time.sleep(0.03)
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "tool_call_update", "toolCallId": "tc_2", "title": "read_file", "status": "completed"
        }}})
        time.sleep(0.03)
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "tool_call_update", "toolCallId": "tc_1", "title": "read_file", "status": "completed"
        }}})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Both read."}
        }}})
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
'''

_CONCURRENT_CODEX_SCRIPT = r'''
import json, sys, time

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    m = msg.get("method", "")
    rid = msg.get("id")
    if m == "initialize":
        send({"id": rid, "result": {}})
    elif m == "thread/start":
        send({"id": rid, "result": {"thread": {"id": "thr_c"}}})
    elif m == "turn/start":
        send({"id": rid, "result": {"turn": {"id": "t_c"}}})
        send({"method": "item/started", "params": {"item": {"id": "ci_1", "type": "fileRead", "file": "sections/intro.tex"}}})
        send({"method": "item/started", "params": {"item": {"id": "ci_2", "type": "fileChange", "path": "sections/method.tex"}}})
        time.sleep(0.03)
        send({"method": "item/completed", "params": {"item": {"id": "ci_2", "type": "fileChange", "status": "done"}}})
        time.sleep(0.03)
        send({"method": "item/completed", "params": {"item": {"id": "ci_1", "type": "fileRead", "status": "done"}}})
        send({"method": "item/agentMessage/delta", "params": {"delta": "Done."}})
        send({"method": "turn/completed", "params": {"turn": {"id": "t_c", "status": "completed"}}})
'''


@pytest.mark.asyncio
async def test_concurrent_tool_calls_emit_call_id_kind_file_and_duration(tmp_path: Path, monkeypatch):
    work = _copy_demo(tmp_path, "conc_tools")

    # ACP out-of-order concurrent tool calls
    acp_script = tmp_path / "conc_acp.py"
    acp_script.write_text(_CONCURRENT_ACP_SCRIPT, encoding="utf-8")
    monkeypatch.setattr(
        "app.services.agents.acp_adapter.resolve_command",
        lambda _bin, args: [sys.executable, "-u", str(acp_script), *args],
    )
    acp = AcpAdapter(provider_id="agy", display_name="ACP", binary="agy", binary_getter=lambda: str(acp_script))
    emit_acp = _EventCollector()
    r_acp = await acp.run_turn(turn_id="t_acp_c", cwd=work, prompt="read two files", read_only=True, emit=emit_acp)
    assert r_acp.ok is True

    acp_calls = {p["call_id"]: p for ev, p in emit_acp.events if ev == "tool_call"}
    acp_results = {p["call_id"]: p for ev, p in emit_acp.events if ev == "tool_result"}
    assert acp_calls["tc_1"]["file"] == "sections/intro.tex" and acp_calls["tc_1"]["kind"] == "read"
    assert acp_calls["tc_2"]["file"] == "sections/method.tex" and acp_calls["tc_2"]["kind"] == "read"
    assert acp_results["tc_2"]["file"] == "sections/method.tex" and isinstance(acp_results["tc_2"]["duration_ms"], int)
    assert acp_results["tc_1"]["file"] == "sections/intro.tex" and isinstance(acp_results["tc_1"]["duration_ms"], int)
    assert acp_results["tc_1"]["duration_ms"] >= acp_results["tc_2"]["duration_ms"]

    # Codex out-of-order concurrent tool calls
    codex_script = tmp_path / "conc_codex.py"
    codex_script.write_text(_CONCURRENT_CODEX_SCRIPT, encoding="utf-8")
    monkeypatch.setattr(
        "app.services.agents.codex_adapter.resolve_command",
        lambda _bin, args: [sys.executable, "-u", str(codex_script), *args],
    )
    codex = CodexAppServerAdapter(binary_getter=lambda: str(codex_script))
    emit_codex = _EventCollector()
    r_codex = await codex.run_turn(turn_id="t_cdx_c", cwd=work, prompt="read & edit", emit=emit_codex)
    assert r_codex.ok is True

    cdx_calls = {p["call_id"]: p for ev, p in emit_codex.events if ev == "tool_call"}
    cdx_results = {p["call_id"]: p for ev, p in emit_codex.events if ev == "tool_result"}
    assert cdx_calls["ci_1"]["file"] == "sections/intro.tex" and cdx_calls["ci_1"]["kind"] == "read"
    assert cdx_calls["ci_2"]["file"] == "sections/method.tex" and cdx_calls["ci_2"]["kind"] == "edit"
    assert cdx_results["ci_2"]["file"] == "sections/method.tex" and isinstance(cdx_results["ci_2"]["duration_ms"], int)
    assert cdx_results["ci_1"]["file"] == "sections/intro.tex" and isinstance(cdx_results["ci_1"]["duration_ms"], int)


# ---------------------------------------------------------------------------
# (c) Multimodal Attachments: Magic Bytes, Size Limit, Traversal, Upload API & Pass-Through
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_attachment_magic_bytes_upload_and_multimodal_passthrough(tmp_path: Path):
    # Direct magic-byte validation unit assertions
    assert detect_image_magic(_VALID_PNG) == ("image/png", ".png")
    assert detect_image_magic(_VALID_JPEG) == ("image/jpeg", ".jpg")
    assert detect_image_magic(_VALID_WEBP) == ("image/webp", ".webp")
    with pytest.raises(ValueError):
        detect_image_magic(b"<svg><script>alert(1)</script></svg>")
    with pytest.raises(ValueError):
        detect_image_magic(b"\x89PNG\r\n\x1a\n" + b"0" * MAX_ATTACHMENT_BYTES)

    # REST API upload, retrieval, invalid magic rejection, and traversal rejection
    import app.main as main_mod

    proj = _copy_demo(tmp_path, "p2_attach_paper")
    with TestClient(main_mod.app) as client:
        open_res = client.post("/api/project/open", json={"root_dir": str(proj)})
        assert open_res.status_code == 200
        wid = open_res.json()["workspace_id"]
        headers = {"X-Workspace-Id": wid}

        png_url = "data:image/png;base64," + base64.b64encode(_VALID_PNG).decode("ascii")
        up = client.post("/api/attachments/upload", json={"data_url": png_url, "filename": "fig1.png"}, headers=headers)
        assert up.status_code == 200
        att = up.json()
        assert att["id"].startswith("att_") and att["id"].endswith(".png")
        assert att["mime_type"] == "image/png"

        # Fetch saved image bytes
        got = client.get(att["url"], headers=headers)
        assert got.status_code == 200 and got.content == _VALID_PNG

        # Fake PNG with plain text magic bytes MUST return 400
        fake_url = "data:image/png;base64," + base64.b64encode(b"NOT_A_PNG_FILE").decode("ascii")
        bad = client.post("/api/attachments/upload", json={"data_url": fake_url, "filename": "evil.png"}, headers=headers)
        assert bad.status_code == 400

        # Traversal ID on GET MUST return 404
        trav = client.get("/api/attachments/..%2Fmain.tex", headers=headers)
        assert trav.status_code == 404

    # Orchestrator passes uploaded attachment paths to adapter and rejects the entire request on invalid IDs
    pm = _make_isolated_pm(tmp_path, proj)
    captured_images: List[Path] = []

    async def _capture(**kw) -> ProviderTurnResult:
        captured_images.extend(kw["image_paths"])
        return ProviderTurnResult(ok=True, final_message="Inspected image")

    reg = ProviderRegistry()
    reg.register(_ScriptedAdapter(_capture))
    orch = AgentOrchestrator(pm, reg)
    emit = _EventCollector()

    saved_att = save_attachment(proj / ".paper-workbench", png_url, "crop.png")
    invalid = await orch.execute_turn(
        AgentTurnRequest(
            provider="scripted-p2",
            mode="ask",
            prompt="Check axes",
            attachments=[saved_att["id"], "../main.tex", "att_nonexistent0000.png"],
        ),
        emit,
    )
    assert invalid["status"] == "failed" and not captured_images
    await orch.execute_turn(AgentTurnRequest(provider="scripted-p2", mode="ask", prompt="Check axes",
                                             attachments=[saved_att["id"]]), emit)
    assert len(captured_images) == 1
    assert captured_images[0].name == saved_att["id"]
    assert (proj / ".paper-workbench" / "attachments").resolve() in captured_images[0].parents


# ---------------------------------------------------------------------------
# (d) Session Provider Reset & Branch Truncation
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_session_provider_reset_clears_native_session_and_truncated_branch(tmp_path: Path):
    proj = _copy_demo(tmp_path, "p2_branch_reset")
    pm = _make_isolated_pm(tmp_path, proj)
    assert pm.db is not None

    seen_calls: List[Dict[str, Any]] = []

    async def _record(**kw) -> ProviderTurnResult:
        seen_calls.append(
            {
                "prompt": kw["prompt"],
                "provider_session_id": kw["provider_session_id"],
                "fallback_prompt": kw["fallback_prompt"],
            }
        )
        return ProviderTurnResult(ok=True, final_message="Reply ok", session_id="thr_native_99")

    adapter = _ScriptedAdapter(_record)
    reg = ProviderRegistry()
    reg.register(adapter)
    orch = AgentOrchestrator(pm, reg)
    emit = _EventCollector()

    # Turn 1 creates native provider_session_id
    await orch.execute_turn(
        AgentTurnRequest(provider="scripted-p2", mode="ask", prompt="Original question 1", session_id="s_branch", new_session=True),
        emit,
    )
    assert pm.db.get_session_provider_id("s_branch", "scripted-p2") == "thr_native_99"

    # Simulate Edit & Resend truncating branch back to U0/A0 (discarding "Original question 1")
    await reg.close_session("s_branch")
    pm.db.reset_session_provider(
        "s_branch",
        messages=[
            {"id": "u0", "role": "user", "text": "Keep this earlier context"},
            {"id": "a0", "role": "assistant", "text": "Earlier answer kept"},
        ],
        provider="scripted-p2",
        model="m",
    )
    assert "s_branch" in adapter.closed_sessions
    assert pm.db.get_session_provider_id("s_branch", "scripted-p2") == ""

    # Next turn in s_branch MUST NOT resume thr_native_99 and MUST include ONLY kept context (NOT truncated turn)
    await orch.execute_turn(
        AgentTurnRequest(provider="scripted-p2", mode="ask", prompt="Edited question 1B", session_id="s_branch", new_session=False),
        emit,
    )
    call2 = seen_calls[-1]
    assert call2["provider_session_id"] is None
    assert "Keep this earlier context" in call2["prompt"]
    assert "Original question 1" not in call2["prompt"]


# ---------------------------------------------------------------------------
# (e) `run_server.py --mcp`, `runtime.json` Discovery, `PAPER_WORKBENCH_HOME` & Stale Pruning
# ---------------------------------------------------------------------------
def test_runtime_json_port_discovery_pruning_and_run_server_mcp_flag(tmp_path: Path, monkeypatch):
    iso_home = tmp_path / "isolated_home"
    monkeypatch.setenv("PAPER_WORKBENCH_HOME", str(iso_home))
    monkeypatch.delenv("PAPER_WORKBENCH_URL", raising=False)

    assert get_workbench_home() == iso_home.resolve()

    # Stale pytest-of- entries auto-pruned while real project entries survive
    real_proj = tmp_path / "real_paper"
    real_proj.mkdir()
    reg_file = iso_home / "projects.json"
    iso_home.mkdir(parents=True, exist_ok=True)
    reg_file.write_text(
        json.dumps(
            {
                "last_active": str(real_proj),
                "projects": [
                    {"path": "C:/Temp/pytest-of-user/pytest-99/dead_dir", "alias": "dead", "pinned": False},
                    {"path": str(real_proj), "alias": "Real Paper", "pinned": True},
                ],
            }
        ),
        encoding="utf-8",
    )
    registry = ProjectsRegistry()
    paths = [e.path for e in registry.entries]
    assert len(paths) == 1 and Path(paths[0]).resolve() == real_proj.resolve()

    # runtime.json dynamic port auto-discovery in mcp_server
    import app.mcp_server as mcp_mod

    assert mcp_mod.resolve_backend_url() == "http://127.0.0.1:8765"
    write_runtime_info("http://127.0.0.1:49123", pid=12345, packaged=True, backend_exe="C:/App/paper-workbench-backend.exe")
    assert read_runtime_info()["backend_url"] == "http://127.0.0.1:49123"
    assert mcp_mod.resolve_backend_url() == "http://127.0.0.1:49123"

    # Explicit PAPER_WORKBENCH_URL still takes precedence
    monkeypatch.setenv("PAPER_WORKBENCH_URL", "http://127.0.0.1:9999/")
    assert mcp_mod.resolve_backend_url() == "http://127.0.0.1:9999"
    monkeypatch.delenv("PAPER_WORKBENCH_URL", raising=False)

    # `/api/runtime/mcp-config` adapts between packaged `.exe --mcp` and dev mode
    import app.main as main_mod

    monkeypatch.setenv("PW_PACKAGED", "1")
    monkeypatch.setenv("PW_BACKEND_EXE", "C:/App/paper-workbench-backend.exe")
    with TestClient(main_mod.app) as client:
        r_pkg = client.get("/api/runtime/mcp-config")
        assert r_pkg.status_code == 200
        d_pkg = r_pkg.json()
        assert d_pkg["packaged"] is True
        assert d_pkg["command"] == "C:/App/paper-workbench-backend.exe"
        assert d_pkg["args"] == ["--mcp"]
        assert "paper-workbench" in d_pkg["mcp_config"]["mcpServers"]

    # Source mode MUST include `env.PYTHONPATH` so MCP clients without `cwd` support still import `app`
    monkeypatch.setenv("PW_PACKAGED", "0")
    monkeypatch.delenv("PW_BACKEND_EXE", raising=False)
    write_runtime_info("http://127.0.0.1:49123", pid=12345, packaged=False, backend_exe="")
    backend_dir = Path(__file__).resolve().parent.parent
    with TestClient(main_mod.app) as client:
        r_src = client.get("/api/runtime/mcp-config")
        assert r_src.status_code == 200
        d_src = r_src.json()
        assert d_src["packaged"] is False
        assert d_src["args"] == ["-m", "app.mcp_server"]
        srv = d_src["mcp_config"]["mcpServers"]["paper-workbench"]
        assert srv["cwd"] == str(backend_dir.resolve())
        assert srv["env"]["PYTHONPATH"] == str(backend_dir.resolve())

    # Verify source-mode config launches `python -m app.mcp_server` from an arbitrary non-backend directory via PYTHONPATH
    req_lines = (
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n"
    )
    arbitrary_dir = tmp_path / "external_paper_workspace"
    arbitrary_dir.mkdir()
    proc_src = subprocess.run(
        [srv["command"], *srv["args"]],
        input=req_lines,
        capture_output=True,
        text=True,
        cwd=str(arbitrary_dir),
        env={**os.environ, "PAPER_WORKBENCH_HOME": str(iso_home), **srv["env"]},
        timeout=15,
    )
    assert proc_src.returncode == 0, f"source-mode mcp launch failed from arbitrary cwd: {proc_src.stderr}"
    src_resps = [json.loads(line) for line in proc_src.stdout.splitlines() if line.strip()]
    assert len(src_resps) == 2 and src_resps[0]["result"]["serverInfo"]["name"] == "paper-workbench-mcp"

    # Real subprocess check: `python run_server.py --mcp` starts stdio MCP directly without booting uvicorn
    proc = subprocess.run(
        [sys.executable, str(backend_dir / "run_server.py"), "--mcp"],
        input=req_lines,
        capture_output=True,
        text=True,
        cwd=str(backend_dir),
        env={**os.environ, "PAPER_WORKBENCH_HOME": str(iso_home)},
        timeout=15,
    )
    assert proc.returncode == 0, f"run_server.py --mcp failed: {proc.stderr}"
    resp_objs = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert len(resp_objs) == 2
    assert resp_objs[0]["result"]["serverInfo"]["name"] == "paper-workbench-mcp"
    tool_names = [t["name"] for t in resp_objs[1]["result"]["tools"]]
    assert "paper_list_marks" in tool_names and "paper_propose_edit" in tool_names


# ---------------------------------------------------------------------------
# (f) T3 Code Alignment Stress Tests:
#     1. 80 KB+ dense-LaTeX main.tex & 300 KiB+ single-line NDJSON frames + 0ms fail-fast EOF
#     2. /C:/... leading-slash Windows paths, read-only auto-allow, skill-dir allow & auth.json block
#     3. ACP _meta.antigravity.turnUsage + session/set_config_option(model & thinking)
#     4. Interactive permission_requested -> allow_once / allow_session / reject + hard redline
#     5. Edit-mode warm subprocess PID reuse (ACP & Codex) + Windows staging cleanup without lock
# ---------------------------------------------------------------------------
_LARGE_FRAME_ACP_SCRIPT = r'''
import json, sys

mode = sys.argv[1] if len(sys.argv) > 1 else "large"

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    m = msg.get("method", "")
    rid = msg.get("id")
    if m == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}})
    elif m == "session/new":
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "s_large"}})
    elif m == "session/prompt":
        if mode == "crash":
            sys.stderr.write("fatal: simulated agy crash\n")
            sys.stderr.flush()
            sys.exit(2)
        # Emit >100 KiB stderr line AND >300 KiB single-line NDJSON stdout frame
        sys.stderr.write("W" * (110 * 1024) + "\n")
        sys.stderr.flush()
        big_text = "L" * (320 * 1024)
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": big_text},
        }}})
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
'''

_LARGE_FRAME_CODEX_SCRIPT = r'''
import json, sys

mode = sys.argv[1] if len(sys.argv) > 1 else "large"

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    m = msg.get("method", "")
    rid = msg.get("id")
    if m == "initialize":
        send({"id": rid, "result": {}})
    elif m == "thread/start":
        send({"id": rid, "result": {"thread": {"id": "thr_large"}}})
    elif m == "turn/start":
        send({"id": rid, "result": {"turn": {"id": "t_large"}}})
        if mode == "crash":
            sys.stderr.write("fatal: simulated codex crash\n")
            sys.stderr.flush()
            sys.exit(3)
        sys.stderr.write("E" * (110 * 1024) + "\n")
        sys.stderr.flush()
        big_delta = "C" * (320 * 1024)
        send({"method": "item/agentMessage/delta", "params": {"delta": big_delta}})
        send({"method": "turn/completed", "params": {"turn": {"id": "t_large", "status": "completed"}}})
'''


@pytest.mark.asyncio
async def test_unlimited_ndjson_large_80kb_tex_300kb_frame_and_failfast_eof(tmp_path: Path, monkeypatch):
    import time as _time

    proj = _copy_demo(tmp_path, "large_80kb_paper")
    # Build a genuine 80 KB+ dense LaTeX main.tex
    section_chunk = (
        r"\section{Theoretical Analysis}" "\n"
        r"Consider the nonlinear operator $\mathcal{T}(\mathbf{x}) = \sum_{i=1}^{N} \alpha_i \nabla \ell_i(\mathbf{x})$ "
        r"satisfying $\|\mathcal{T}(\mathbf{x}) - \mathcal{T}(\mathbf{y})\|_2 \le L \|\mathbf{x}-\mathbf{y}\|_2$ "
        r"\cite{smith2024}. Table~\ref{tab:ablation} reports latency and accuracy across $M=64$ channels." "\n\n"
    )
    large_tex = (proj / "main.tex").read_text(encoding="utf-8") + "\n" + (section_chunk * 350)
    assert len(large_tex.encode("utf-8")) >= 80 * 1024
    (proj / "main.tex").write_text(large_tex, encoding="utf-8")

    # 1. ACP >320 KiB single-line stdout frame + >110 KiB stderr line
    acp_script = tmp_path / "large_acp.py"
    acp_script.write_text(_LARGE_FRAME_ACP_SCRIPT, encoding="utf-8")
    monkeypatch.setattr(
        "app.services.agents.acp_adapter.resolve_command",
        lambda _bin, _args: [sys.executable, "-u", str(acp_script), "large"],
    )
    acp = AcpAdapter(provider_id="agy", display_name="ACP", binary="agy", binary_getter=lambda: str(acp_script))
    emit_acp = _EventCollector()
    res_acp = await acp.run_turn(turn_id="t_large_acp", cwd=proj, prompt=large_tex[:90000], read_only=True, emit=emit_acp)
    assert res_acp.ok is True, f"ACP large frame failed: {res_acp.error}"
    assert len(res_acp.final_message) == 320 * 1024

    # 2. ACP 0ms fail-fast on abrupt crash (must NOT wait 60s for idle watchdog!)
    monkeypatch.setattr(
        "app.services.agents.acp_adapter.resolve_command",
        lambda _bin, _args: [sys.executable, "-u", str(acp_script), "crash"],
    )
    acp.idle_timeout_sec = 60.0
    t0 = _time.monotonic()
    res_acp_crash = await acp.run_turn(turn_id="t_crash_acp", cwd=proj, prompt="crash", read_only=True, emit=_EventCollector())
    elapsed_acp = _time.monotonic() - t0
    assert res_acp_crash.ok is False
    assert elapsed_acp < 5.0, f"ACP crash hung instead of failing fast: {elapsed_acp:.2f}s"

    # 3. Codex >320 KiB single-line stdout frame + >110 KiB stderr line
    codex_script = tmp_path / "large_codex.py"
    codex_script.write_text(_LARGE_FRAME_CODEX_SCRIPT, encoding="utf-8")
    monkeypatch.setattr(
        "app.services.agents.codex_adapter.resolve_command",
        lambda _bin, _args: [sys.executable, "-u", str(codex_script), "large"],
    )
    codex = CodexAppServerAdapter(binary_getter=lambda: str(codex_script))
    emit_cdx = _EventCollector()
    res_cdx = await codex.run_turn(turn_id="t_large_cdx", cwd=proj, prompt=large_tex[:90000], read_only=True, emit=emit_cdx)
    assert res_cdx.ok is True, f"Codex large frame failed: {res_cdx.error}"
    assert len(res_cdx.final_message) == 320 * 1024

    # 4. Codex 0ms fail-fast on abrupt crash
    monkeypatch.setattr(
        "app.services.agents.codex_adapter.resolve_command",
        lambda _bin, _args: [sys.executable, "-u", str(codex_script), "crash"],
    )
    codex.idle_timeout_sec = 60.0
    t0 = _time.monotonic()
    res_cdx_crash = await codex.run_turn(turn_id="t_crash_cdx", cwd=proj, prompt="crash", read_only=True, emit=_EventCollector())
    elapsed_cdx = _time.monotonic() - t0
    assert res_cdx_crash.ok is False
    assert elapsed_cdx < 5.0, f"Codex crash hung instead of failing fast: {elapsed_cdx:.2f}s"


def test_windows_leading_slash_paths_readonly_and_skill_dir_policy(tmp_path: Path):
    from app.services.agents.base import clean_tool_display, extract_relative_tool_file
    from app.services.process_utils import is_allowed_skill_read_path, normalize_agent_path

    # Leading-slash Windows paths & file:// URIs normalize cleanly while POSIX stays intact
    assert normalize_agent_path("/C:/Users/demo/main.tex") == "C:/Users/demo/main.tex"
    assert normalize_agent_path("///F:/Paper%20Dir/main.tex") == "F:/Paper%20Dir/main.tex"
    assert normalize_agent_path("file:///F:/Paper%20Dir/main.tex") == "F:/Paper Dir/main.tex"
    assert normalize_agent_path("file://localhost/C:/repo/a.tex") == "C:/repo/a.tex"
    assert normalize_agent_path("/etc/passwd") == "/etc/passwd"

    staging = tmp_path / "staging"
    (staging / "sections").mkdir(parents=True)
    main_tex = staging / "main.tex"
    main_tex.write_text("hi", encoding="utf-8")

    # Simulate ACP leading-slash drive path like `/C:/.../staging/main.tex` on Windows
    slash_main = "/" + main_tex.as_posix().lstrip("/")
    assert extract_relative_tool_file([slash_main], staging) == "main.tex"

    clean_name, clean_detail = clean_tool_display(f"File {slash_main}", f"File {slash_main}", "main.tex", staging)
    assert clean_name == "File" and clean_detail == ""

    # Skill directories allow SKILL.md and references/, NEVER auth/credential files
    fake_home = tmp_path / "fake_home"
    skill_md = fake_home / ".gemini" / "skills" / "latex-style" / "SKILL.md"
    skill_ref = fake_home / ".agents" / "skills" / "ieee" / "references" / "rules.md"
    codex_skill = fake_home / ".codex" / "skills" / "reviewer" / "SKILL.md"
    codex_auth = fake_home / ".codex" / "auth.json"
    gemini_creds = fake_home / ".gemini" / "oauth_creds.json"
    env_file = fake_home / ".agents" / "skills" / "ieee" / "references" / ".env"
    for p in (skill_md, skill_ref, codex_skill, codex_auth, gemini_creds, env_file):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x", encoding="utf-8")

    assert is_allowed_skill_read_path(str(skill_md), home_dir=fake_home) is True
    assert is_allowed_skill_read_path(str(skill_ref), home_dir=fake_home) is True
    assert is_allowed_skill_read_path(str(codex_skill), home_dir=fake_home) is True
    assert is_allowed_skill_read_path(str(codex_auth), home_dir=fake_home) is False
    assert is_allowed_skill_read_path(str(gemini_creds), home_dir=fake_home) is False
    assert is_allowed_skill_read_path(str(env_file), home_dir=fake_home) is False

    acp_opts = [
        {"optionId": "allow_once", "kind": "allow_once"},
        {"optionId": "reject_once", "kind": "reject_once"},
    ]
    # read_only=True auto-allows in-cwd read AND skill-dir read, while strictly blocking writes
    o_ro_read, id_ro_read, _ = select_acp_permission_decision(
        {"toolCall": {"kind": "read", "title": f"Read {slash_main}", "locations": [{"path": slash_main}]}, "options": acp_opts},
        cwd=staging,
        read_only=True,
        home_dir=fake_home,
    )
    assert o_ro_read == "selected" and id_ro_read == "allow_once"

    o_skill, id_skill, _ = select_acp_permission_decision(
        {"toolCall": {"kind": "read", "title": "Read SKILL.md", "locations": [{"path": str(skill_md)}]}, "options": acp_opts},
        cwd=staging,
        read_only=True,
        home_dir=fake_home,
    )
    assert o_skill == "selected" and id_skill == "allow_once"

    o_auth, id_auth, _ = select_acp_permission_decision(
        {"toolCall": {"kind": "read", "title": "Read auth.json", "locations": [{"path": str(codex_auth)}]}, "options": acp_opts},
        cwd=staging,
        read_only=False,
        home_dir=fake_home,
    )
    assert o_auth == "selected" and id_auth == "reject_once"

    o_ro_write, id_ro_write, _ = select_acp_permission_decision(
        {"toolCall": {"kind": "edit", "title": "write", "locations": [{"path": str(main_tex)}]}, "options": acp_opts},
        cwd=staging,
        read_only=True,
        home_dir=fake_home,
    )
    assert o_ro_write == "selected" and id_ro_write == "reject_once"

    # Codex read-only allows fileRead in cwd or skill dir, blocks fileChange and auth.json
    assert select_codex_approval_decision("item/fileRead/requestApproval", {"path": str(skill_ref)}, cwd=staging, read_only=True, home_dir=fake_home)[0] == "accept"
    assert select_codex_approval_decision("item/fileRead/requestApproval", {"path": str(codex_auth)}, cwd=staging, read_only=False, home_dir=fake_home)[0] == "decline"
    assert select_codex_approval_decision("item/fileChange/requestApproval", {"path": str(main_tex)}, cwd=staging, read_only=True, home_dir=fake_home)[0] == "decline"


_ACP_META_USAGE_SCRIPT = r'''
import json, sys

log_path = sys.argv[1]

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

def log(obj):
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, ensure_ascii=False) + "\n")

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    log(msg)
    m = msg.get("method", "")
    rid = msg.get("id")
    if m == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}})
    elif m == "session/new":
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "sessionId": "s_usage_1",
            "configOptions": [
                {"id": "model", "category": "model", "currentValue": "Gemini 4 Neon", "options": [{"value": "Gemini 4 Neon"}]},
                {"id": "thinking_level", "category": "reasoning", "currentValue": "medium", "options": [{"value": "low"}, {"value": "high"}]},
            ],
        }})
    elif m == "session/set_config_option":
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif m == "session/prompt":
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "usage_update",
            "used": 18500,
            "size": 1000000,
            "_meta": {"antigravity": {"turnUsage": {"inputTokens": 12000, "cachedReadTokens": 6500, "outputTokens": 1400}}},
        }}})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "Token usage reported."},
        }}})
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
'''


@pytest.mark.asyncio
async def test_acp_meta_turn_usage_and_model_config_option(tmp_path: Path, monkeypatch):
    work = _copy_demo(tmp_path, "acp_usage_proj")
    script = tmp_path / "acp_usage.py"
    log_file = tmp_path / "acp_usage.jsonl"
    script.write_text(_ACP_META_USAGE_SCRIPT, encoding="utf-8")
    monkeypatch.setattr(
        "app.services.agents.acp_adapter.resolve_command",
        lambda _bin, _args: [sys.executable, "-u", str(script), str(log_file)],
    )
    acp = AcpAdapter(provider_id="agy", display_name="ACP", binary="agy", binary_getter=lambda: str(script))
    emit = _EventCollector()
    res = await acp.run_turn(
        turn_id="t_usage",
        cwd=work,
        prompt="hello",
        model="Gemini 4 Neon",
        effort="high",
        read_only=True,
        emit=emit,
    )
    assert res.ok is True
    assert res.input_tokens == 18500 and res.output_tokens == 1400
    usage_events = [p for ev, p in emit.events if ev == "usage_updated"]
    assert len(usage_events) >= 1
    assert usage_events[-1]["provider_id"] == "agy"
    assert usage_events[-1]["input_tokens"] == 18500
    assert usage_events[-1]["output_tokens"] == 1400
    assert usage_events[-1]["context_window"] == 1000000

    logged = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    cfg_calls = [m.get("params", {}) for m in logged if m.get("method") == "session/set_config_option"]
    assert any(c.get("configId") == "model" and c.get("value") == "Gemini 4 Neon" for c in cfg_calls)
    assert any(c.get("configId") == "thinking_level" and c.get("value") == "high" for c in cfg_calls)


_INTERACTIVE_PERM_ACP_SCRIPT = r'''
import json, sys

ext_file = sys.argv[1]
orig_main = sys.argv[2]
outcomes_path = sys.argv[3]

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

opts = [
    {"optionId": "allow_once", "kind": "allow_once"},
    {"optionId": "reject_once", "kind": "reject_once"},
]
outcomes = []
perm_seq = 0

def ask_perm(tool_call):
    global perm_seq
    perm_seq += 1
    rid = 100 + perm_seq
    send({"jsonrpc": "2.0", "id": rid, "method": "session/request_permission", "params": {
        "options": opts,
        "toolCall": tool_call,
    }})
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        reply = json.loads(raw)
        if reply.get("id") == rid:
            out = (reply.get("result") or {}).get("outcome") or {}
            outcomes.append(out.get("optionId") or out.get("outcome"))
            return out

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    m = msg.get("method", "")
    rid = msg.get("id")
    if m == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}})
    elif m == "session/new":
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "s_perm"}})
    elif m == "session/prompt":
        # 1. External read -> allow_once (delayed past idle_timeout to verify watchdog pause!)
        ask_perm({"toolCallId": "p1", "kind": "read", "title": "read_file", "locations": [{"path": ext_file}]})
        # 2. Same external read again -> allow_session
        ask_perm({"toolCallId": "p2", "kind": "read", "title": "read_file", "locations": [{"path": ext_file}]})
        # 3. Same external read 3rd time -> auto-approved by session cache (NO prompt!)
        ask_perm({"toolCallId": "p3", "kind": "read", "title": "read_file", "locations": [{"path": ext_file}]})
        # 4. Shell command -> reject
        ask_perm({"toolCallId": "p4", "kind": "execute", "title": "run_command", "command": "echo hi"})
        # 5. HARD REDLINE: write directly to real orig_root_dir/main.tex -> rejected WITHOUT prompting!
        ask_perm({"toolCallId": "p5", "kind": "edit", "title": "edit_file", "locations": [{"path": orig_main}]})
        with open(outcomes_path, "w", encoding="utf-8") as fh:
            json.dump(outcomes, fh)
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "Permissions tested."},
        }}})
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
'''


@pytest.mark.asyncio
async def test_interactive_permission_roundtrip_allow_once_session_reject_and_hard_redline(tmp_path: Path, monkeypatch):
    proj = _copy_demo(tmp_path, "perm_roundtrip_proj")
    ext_dir = tmp_path / "external_ref"
    ext_dir.mkdir()
    ext_file = ext_dir / "notes.txt"
    ext_file.write_text("ref notes", encoding="utf-8")
    outcomes_path = tmp_path / "perm_outcomes.json"

    script = tmp_path / "perm_acp.py"
    script.write_text(_INTERACTIVE_PERM_ACP_SCRIPT, encoding="utf-8")
    monkeypatch.setattr(
        "app.services.agents.acp_adapter.resolve_command",
        lambda _bin, _args: [sys.executable, "-u", str(script), str(ext_file), str(proj / "main.tex"), str(outcomes_path)],
    )

    pm = _make_isolated_pm(tmp_path, proj)
    acp = AcpAdapter(provider_id="agy", display_name="ACP", binary="agy", binary_getter=lambda: str(script))
    # Short idle timeout: first permission waits 0.75s (> 0.5s) to prove watchdog pauses while waiting!
    acp.idle_timeout_sec = 0.5
    reg = ProviderRegistry()
    reg.register(acp)
    orch = AgentOrchestrator(pm, reg)

    perm_events: List[Dict[str, Any]] = []
    decisions = ["allow_once", "allow_session", "reject"]

    async def _emit(ev_type: str, payload: Dict[str, Any]) -> None:
        if ev_type == "permission_requested":
            perm_events.append(payload)
            idx = len(perm_events) - 1
            dec = decisions[idx] if idx < len(decisions) else "reject"
            delay = 0.75 if idx == 0 else 0.02

            async def _reply_later(req_id: str, tid: str, d: str, slp: float) -> None:
                await asyncio.sleep(slp)
                from app.models.schemas import PermissionReplyRequest

                await orch.resolve_permission(
                    PermissionReplyRequest(request_id=req_id, turn_id=tid, decision=d),  # type: ignore[arg-type]
                    _emit,
                )

            asyncio.create_task(_reply_later(payload["request_id"], payload["turn_id"], dec, delay))

    res = await orch.execute_turn(
        AgentTurnRequest(
            provider="agy",
            mode="edit",
            permission_mode="workspace-auto",
            prompt="test interactive permissions",
            session_id="sess_perm",
            new_session=True,
        ),
        _emit,
    )
    assert res["status"] == "completed", f"Turn failed unexpectedly: {res}"
    # Exactly 3 prompts: #1 allow_once, #2 allow_session, (#3 auto-allowed from session cache), #4 reject, (#5 hard-redline NO prompt!)
    assert len(perm_events) == 3, f"Expected exactly 3 permission prompts, got {len(perm_events)}: {perm_events}"
    outcomes = json.loads(outcomes_path.read_text(encoding="utf-8"))
    assert outcomes == ["allow_once", "allow_once", "allow_once", "reject_once", "reject_once"]

    # Now verify strict-auto mode: ZERO permission prompts emitted, all 5 rejected!
    perm_events.clear()
    outcomes_path.unlink(missing_ok=True)
    res_strict = await orch.execute_turn(
        AgentTurnRequest(
            provider="agy",
            mode="edit",
            permission_mode="strict-auto",
            prompt="test strict sandbox",
            session_id="sess_perm_strict",
            new_session=True,
        ),
        _emit,
    )
    assert res_strict["status"] == "completed"
    assert len(perm_events) == 0
    strict_outcomes = json.loads(outcomes_path.read_text(encoding="utf-8"))
    assert strict_outcomes == ["reject_once"] * 5
    await reg.close_all_sessions()


_WARM_EDIT_ACP_SCRIPT = r'''
import json, os, pathlib, sys

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

cur_cwd = pathlib.Path.cwd()
turn_n = 0

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    m = msg.get("method", "")
    rid = msg.get("id")
    params = msg.get("params") or {}
    if m == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}})
    elif m in ("session/new", "session/resume"):
        if params.get("cwd"):
            cur_cwd = pathlib.Path(params["cwd"])
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": params.get("sessionId") or "s_warm_edit"}})
    elif m in ("session/set_model", "session/set_config_option", "session/close"):
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif m == "session/prompt":
        turn_n += 1
        target = cur_cwd / "main.tex"
        target.write_text(target.read_text(encoding="utf-8") + f"\n% WARM_ACP_EDIT_{turn_n}\n", encoding="utf-8")
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": f"PID={os.getpid()} TURN={turn_n}"},
        }}})
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
'''

_WARM_EDIT_CODEX_SCRIPT = r'''
import json, os, pathlib, sys

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

cur_cwd = pathlib.Path.cwd()
turn_n = 0

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    m = msg.get("method", "")
    rid = msg.get("id")
    params = msg.get("params") or {}
    if m == "initialize":
        send({"id": rid, "result": {}})
    elif m in ("thread/start", "thread/resume"):
        if params.get("cwd"):
            cur_cwd = pathlib.Path(params["cwd"])
        send({"id": rid, "result": {"thread": {"id": params.get("threadId") or "thr_warm_edit"}}})
    elif m == "turn/start":
        if params.get("cwd"):
            cur_cwd = pathlib.Path(params["cwd"])
        turn_n += 1
        send({"id": rid, "result": {"turn": {"id": f"ct_{turn_n}"}}})
        target = cur_cwd / "main.tex"
        target.write_text(target.read_text(encoding="utf-8") + f"\n% WARM_CODEX_EDIT_{turn_n}\n", encoding="utf-8")
        send({"method": "item/agentMessage/delta", "params": {"delta": f"PID={os.getpid()} TURN={turn_n}"}})
        send({"method": "turn/completed", "params": {"turn": {"id": f"ct_{turn_n}", "status": "completed"}}})
'''


@pytest.mark.asyncio
async def test_edit_mode_warm_subprocess_pid_reuse_and_windows_staging_cleanup(tmp_path: Path, monkeypatch):
    async def _ok_compile(*_a, **_kw):
        return CompileResult(ok=True, engine="pdflatex", duration_ms=5, page_count=1, summary_text="ok")

    monkeypatch.setattr("app.services.orchestrator.compile_staging", _ok_compile)

    # 1. ACP edit-mode warm PID reuse + Windows staging_dir_1 cleanup while process stays alive
    proj_acp = _copy_demo(tmp_path, "warm_edit_acp")
    pm_acp = _make_isolated_pm(tmp_path, proj_acp)
    monkeypatch.setattr(pm_acp, "compile", _ok_compile)
    acp_script = tmp_path / "warm_edit_acp.py"
    acp_script.write_text(_WARM_EDIT_ACP_SCRIPT, encoding="utf-8")
    monkeypatch.setattr(
        "app.services.agents.acp_adapter.resolve_command",
        lambda _bin, _args: [sys.executable, "-u", str(acp_script)],
    )
    acp = AcpAdapter(provider_id="agy", display_name="ACP", binary="agy", binary_getter=lambda: str(acp_script))
    reg_acp = ProviderRegistry()
    reg_acp.register(acp)
    orch_acp = AgentOrchestrator(pm_acp, reg_acp)

    emit1 = _EventCollector()
    await orch_acp.execute_turn(
        AgentTurnRequest(provider="agy", mode="edit", prompt="edit 1", session_id="s_warm_acp", new_session=True),
        emit1,
    )
    assert "s_warm_acp" in acp._warm_sessions
    pid1_acp = acp._warm_sessions["s_warm_acp"].proc.pid
    row1 = pm_acp.db.get_active_turns()["pending_review"]  # type: ignore[union-attr]
    assert row1 is not None
    staging1_acp = Path(row1["staging_dir"])
    # Accept Turn 1 deletes staging1_acp on Windows while warm process stays alive (cwd is .paper-workbench!)
    acc1 = await orch_acp.accept_turn(row1["turn_id"])
    assert acc1["ok"] is True
    assert not staging1_acp.exists(), "staging_dir_1 must be cleanly deleted without Windows lock"
    assert acp._warm_sessions["s_warm_acp"].proc.returncode is None

    emit2 = _EventCollector()
    await orch_acp.execute_turn(
        AgentTurnRequest(provider="agy", mode="edit", prompt="edit 2", session_id="s_warm_acp", new_session=False),
        emit2,
    )
    pid2_acp = acp._warm_sessions["s_warm_acp"].proc.pid
    assert pid1_acp == pid2_acp, f"Expected ACP warm PID reuse across edit turns, got {pid1_acp} vs {pid2_acp}"
    await reg_acp.close_session("s_warm_acp")
    assert "s_warm_acp" not in acp._warm_sessions

    # 2. Codex edit-mode warm PID reuse + Windows staging_dir_1 cleanup while process stays alive
    proj_cdx = _copy_demo(tmp_path, "warm_edit_codex")
    pm_cdx = _make_isolated_pm(tmp_path, proj_cdx)
    monkeypatch.setattr(pm_cdx, "compile", _ok_compile)
    cdx_script = tmp_path / "warm_edit_codex.py"
    cdx_script.write_text(_WARM_EDIT_CODEX_SCRIPT, encoding="utf-8")
    monkeypatch.setattr(
        "app.services.agents.codex_adapter.resolve_command",
        lambda _bin, _args: [sys.executable, "-u", str(cdx_script)],
    )
    cdx = CodexAppServerAdapter(binary_getter=lambda: str(cdx_script))
    reg_cdx = ProviderRegistry()
    reg_cdx.register(cdx)
    orch_cdx = AgentOrchestrator(pm_cdx, reg_cdx)

    await orch_cdx.execute_turn(
        AgentTurnRequest(provider="codex", mode="edit", prompt="edit 1", session_id="s_warm_cdx", new_session=True),
        _EventCollector(),
    )
    assert "s_warm_cdx" in cdx._warm_processes
    pid1_cdx = cdx._warm_processes["s_warm_cdx"].proc.pid
    row1_c = pm_cdx.db.get_active_turns()["pending_review"]  # type: ignore[union-attr]
    assert row1_c is not None
    staging1_cdx = Path(row1_c["staging_dir"])
    acc1_c = await orch_cdx.accept_turn(row1_c["turn_id"])
    assert acc1_c["ok"] is True
    assert not staging1_cdx.exists(), "Codex staging_dir_1 must be cleanly deleted without Windows lock"
    assert cdx._warm_processes["s_warm_cdx"].proc.returncode is None

    await orch_cdx.execute_turn(
        AgentTurnRequest(provider="codex", mode="edit", prompt="edit 2", session_id="s_warm_cdx", new_session=False),
        _EventCollector(),
    )
    pid2_cdx = cdx._warm_processes["s_warm_cdx"].proc.pid
    assert pid1_cdx == pid2_cdx, f"Expected Codex warm PID reuse across edit turns, got {pid1_cdx} vs {pid2_cdx}"
    await reg_cdx.close_session("s_warm_cdx")
    assert "s_warm_cdx" not in cdx._warm_processes


# ---------------------------------------------------------------------------
# (g) Multi-Turn Warm Edit Continuity & WS Reconnect Pending Permissions Sync:
#     1. [Active Turn Workspace] prompt header + ACP session/close -> session/resume order
#     2. Stale staging/turn_1 path rejected with self-correction hint (never hard_redline_orig_root)
#     3. GET /api/turns/active exposes pending_permissions and clears once resolved
# ---------------------------------------------------------------------------
_WARM_ACP_CONTINUITY_SCRIPT = r'''
import json, os, pathlib, sys

log_path = sys.argv[1]

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

def log(obj):
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, ensure_ascii=False) + "\n")

cur_cwd = pathlib.Path.cwd()
first_cwd = None
turn_n = 0
perm_seq = 0
opts = [
    {"optionId": "allow_once", "kind": "allow_once"},
    {"optionId": "reject_once", "kind": "reject_once"},
]

def ask_perm(tool_call):
    global perm_seq
    perm_seq += 1
    rid = 500 + perm_seq
    send({"jsonrpc": "2.0", "id": rid, "method": "session/request_permission", "params": {
        "options": opts,
        "toolCall": tool_call,
    }})
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        reply = json.loads(raw)
        if reply.get("id") == rid:
            log({"perm_reply": reply})
            return reply

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    log({"rpc": msg})
    m = msg.get("method", "")
    rid = msg.get("id")
    params = msg.get("params") or {}
    if m == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}})
    elif m == "session/close":
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif m in ("session/new", "session/resume"):
        if params.get("cwd"):
            cur_cwd = pathlib.Path(params["cwd"])
            if first_cwd is None:
                first_cwd = cur_cwd
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": params.get("sessionId") or "s_cont_1"}})
    elif m in ("session/set_model", "session/set_config_option"):
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif m == "session/prompt":
        turn_n += 1
        if turn_n == 2 and first_cwd is not None:
            # Simulate model mistakenly targeting Turn 1's stale staging path first, then self-correcting!
            stale_target = str(first_cwd / "main.tex")
            ask_perm({
                "toolCallId": "stale_edit_1",
                "kind": "edit",
                "title": f"Edit {stale_target}",
                "locations": [{"path": stale_target}],
            })
            ask_perm({
                "toolCallId": "fixed_edit_2",
                "kind": "edit",
                "title": "Edit main.tex",
                "locations": [{"path": "main.tex"}],
            })
        target = cur_cwd / "main.tex"
        target.write_text(target.read_text(encoding="utf-8") + f"\n% CONT_EDIT_{turn_n}\n", encoding="utf-8")
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": f"PID={os.getpid()} TURN={turn_n}"},
        }}})
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
'''


@pytest.mark.asyncio
async def test_warm_edit_session_close_resume_order_and_stale_staging_self_correction(tmp_path: Path, monkeypatch):
    from app.services.process_utils import (
        STALE_STAGING_PATH_REASON,
        is_path_touching_unisolated_orig_root,
        is_stale_staging_path,
    )

    proj = _copy_demo(tmp_path, "warm_cont_paper")
    s1 = proj / ".paper-workbench" / "staging" / "turn_old_001"
    s2 = proj / ".paper-workbench" / "staging" / "turn_new_002"
    s1.mkdir(parents=True)
    s2.mkdir(parents=True)
    stale_main = s1 / "main.tex"
    stale_main.write_text("old", encoding="utf-8")
    (s2 / "main.tex").write_text("new", encoding="utf-8")

    # 1. Direct process_utils & adapter policy classification (stale staging != real orig_root)
    assert is_stale_staging_path(str(stale_main), s2, proj) is True
    assert is_path_touching_unisolated_orig_root(str(stale_main), s2, proj) is False
    assert is_stale_staging_path(str(proj / "main.tex"), s2, proj) is False
    assert is_path_touching_unisolated_orig_root(str(proj / "main.tex"), s2, proj) is True

    acp_opts = [
        {"optionId": "allow_once", "kind": "allow_once"},
        {"optionId": "reject_once", "kind": "reject_once"},
    ]
    out_acp, opt_acp, reason_acp = select_acp_permission_decision(
        {"toolCall": {"kind": "edit", "title": "edit", "locations": [{"path": str(stale_main)}]}, "options": acp_opts},
        cwd=s2,
        read_only=False,
        orig_root_dir=proj,
    )
    assert out_acp == "selected" and opt_acp == "reject_once"
    assert reason_acp == STALE_STAGING_PATH_REASON
    assert "hard_redline_orig_root" not in reason_acp

    dec_cdx, reason_cdx = select_codex_approval_decision(
        "item/fileChange/requestApproval",
        {"path": str(stale_main)},
        cwd=s2,
        read_only=False,
        orig_root_dir=proj,
    )
    assert dec_cdx == "decline"
    assert reason_cdx == STALE_STAGING_PATH_REASON
    assert "hard_redline_orig_root" not in reason_cdx

    # 2. End-to-end 2-turn warm ACP edit flow: verify [Active Turn Workspace],
    #    session/close -> session/resume order, and stale staging rejection without user modal
    async def _ok_compile(*_a, **_kw):
        return CompileResult(ok=True, engine="pdflatex", duration_ms=5, page_count=1, summary_text="ok")

    monkeypatch.setattr("app.services.orchestrator.compile_staging", _ok_compile)
    pm = _make_isolated_pm(tmp_path, proj)
    monkeypatch.setattr(pm, "compile", _ok_compile)

    rpc_log = tmp_path / "warm_cont_rpc.jsonl"
    script = tmp_path / "warm_cont_acp.py"
    script.write_text(_WARM_ACP_CONTINUITY_SCRIPT, encoding="utf-8")
    monkeypatch.setattr(
        "app.services.agents.acp_adapter.resolve_command",
        lambda _bin, _args: [sys.executable, "-u", str(script), str(rpc_log)],
    )
    acp = AcpAdapter(provider_id="agy", display_name="ACP", binary="agy", binary_getter=lambda: str(script))
    reg = ProviderRegistry()
    reg.register(acp)
    orch = AgentOrchestrator(pm, reg)

    emit1 = _EventCollector()
    await orch.execute_turn(
        AgentTurnRequest(
            provider="agy",
            mode="edit",
            permission_mode="workspace-auto",
            prompt="edit turn 1",
            session_id="s_cont",
            new_session=True,
        ),
        emit1,
    )
    pid1 = acp._warm_sessions["s_cont"].proc.pid
    row1 = pm.db.get_active_turns()["pending_review"]  # type: ignore[union-attr]
    assert row1 is not None
    staging1 = Path(row1["staging_dir"]).resolve()
    await orch.accept_turn(row1["turn_id"])

    emit2 = _EventCollector()
    await orch.execute_turn(
        AgentTurnRequest(
            provider="agy",
            mode="edit",
            permission_mode="workspace-auto",
            prompt="edit turn 2",
            session_id="s_cont",
            new_session=False,
        ),
        emit2,
    )
    pid2 = acp._warm_sessions["s_cont"].proc.pid
    assert pid1 == pid2

    # Zero permission_requested modal popped for stale staging path; tool_result carries self-correction hint
    assert not any(ev == "permission_requested" for ev, _ in emit2.events)
    stale_results = [
        p for ev, p in emit2.events
        if ev == "tool_result" and p.get("status") == "declined"
    ]
    assert len(stale_results) == 1
    assert stale_results[0]["detail"] == STALE_STAGING_PATH_REASON

    # Inspect RPC sequence: Turn 2 MUST send session/close BEFORE session/resume(cwd=staging2)
    entries = [json.loads(ln) for ln in rpc_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    rpc_methods = [e["rpc"].get("method") for e in entries if "rpc" in e]
    assert "session/close" in rpc_methods and "session/resume" in rpc_methods
    close_idx = rpc_methods.index("session/close")
    resume_idx = rpc_methods.index("session/resume")
    assert close_idx < resume_idx, f"Expected session/close before session/resume, got {rpc_methods}"

    # Verify both prompts included [Active Turn Workspace] with the turn's active staging path
    prompt_rpcs = [e["rpc"] for e in entries if "rpc" in e and e["rpc"].get("method") == "session/prompt"]
    assert len(prompt_rpcs) == 2
    p1_text = prompt_rpcs[0]["params"]["prompt"][0]["text"]
    p2_text = prompt_rpcs[1]["params"]["prompt"][0]["text"]
    assert "[Active Turn Workspace]" in p1_text and str(staging1) in p1_text
    row2 = pm.db.get_active_turns()["pending_review"]  # type: ignore[union-attr]
    assert row2 is not None
    staging2 = Path(row2["staging_dir"]).resolve()
    assert "[Active Turn Workspace]" in p2_text and str(staging2) in p2_text

    # Verify ACP permission reply for stale path carried _meta.reason self-correction hint
    perm_replies = [e["perm_reply"] for e in entries if "perm_reply" in e]
    assert len(perm_replies) == 2
    assert perm_replies[0]["result"]["outcome"]["optionId"] == "reject_once"
    assert perm_replies[0]["result"]["_meta"]["reason"] == STALE_STAGING_PATH_REASON
    assert perm_replies[1]["result"]["outcome"]["optionId"] == "allow_once"

    await reg.close_all_sessions()


@pytest.mark.asyncio
async def test_active_turn_endpoint_exposes_pending_permissions_for_ws_reconnect(tmp_path: Path):
    import app.main as main_mod
    from app.models.schemas import PermissionReplyRequest
    from app.services.permissions import NormalizedPermissionRequest

    proj = _copy_demo(tmp_path, "reconnect_perm_paper")
    perm_entered = asyncio.Event()

    class _BlockingPermAdapter(ProviderAdapter):
        provider_id = "block-perm-test"
        display_name = "Block Perm Test"
        protocol = "dummy"

        async def probe(self, force_refresh: bool = False) -> ProviderInfo:
            return ProviderInfo(id=self.provider_id, name=self.display_name, protocol=self.protocol, available=True, authenticated=True)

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
            request_permission=None,
            emit=None,
            **_extra,
        ) -> ProviderTurnResult:
            assert request_permission is not None
            perm_entered.set()
            norm_req = NormalizedPermissionRequest(
                provider=self.provider_id,
                turn_id=turn_id,
                workspace_id=str(_extra.get("workspace_id") or ""),
                session_id=str(session_id or ""),
                permission_mode="workspace-auto",
                read_only=read_only,
                capability="execute",
                tool_name="run_command",
                cwd=cwd,
                target_paths=("scripts/verify_numbers.py",),
                command="python verify_numbers.py",
                command_argv=("python", "verify_numbers.py"),
                display_detail="python verify_numbers.py",
                display_file="scripts/verify_numbers.py",
                supported_decisions=("allow_once", "allow_session", "reject"),
            )
            decision = await request_permission(
                norm_req,
                "blocked shell/command/network permission",
            )
            return ProviderTurnResult(ok=True, final_message=f"Decision={decision}")

        async def interrupt(self, turn_id: str) -> None:
            return None

    main_mod.provider_registry.register(_BlockingPermAdapter())
    orig_session = main_mod.project_manager.config
    try:
        main_mod.project_manager.open_project(proj)
        emit = _EventCollector()
        handle = main_mod.orchestrator.start_turn_task(
            AgentTurnRequest(
                provider="block-perm-test",
                mode="ask",
                permission_mode="workspace-auto",
                prompt="check numbers",
                session_id="s_recon",
                new_session=True,
            ),
            emit,
        )
        await asyncio.wait_for(perm_entered.wait(), timeout=5.0)
        # Allow _request_permission coroutine to register the Future & emit permission_requested
        for _ in range(20):
            if main_mod.orchestrator.list_pending_permissions(handle.turn_id):
                break
            await asyncio.sleep(0.02)

        # Simulate WebSocket reconnect calling GET /api/turns/active
        active_while_waiting = await main_mod.get_active_turn_state()
        assert active_while_waiting["has_running"] is True
        assert active_while_waiting["running_turn_id"] == handle.turn_id
        pending_list = active_while_waiting["pending_permissions"]
        assert len(pending_list) == 1
        card = pending_list[0]
        assert card["turn_id"] == handle.turn_id
        assert card["tool_name"] == "run_command"
        assert card["detail"] == "python verify_numbers.py"
        assert card["file"] == "scripts/verify_numbers.py"
        assert card["options"] == ["allow_once", "allow_session", "reject"]

        # Resolve via endpoint helper -> turn finishes cleanly and pending_permissions becomes empty
        reply_res = await main_mod.reply_turn_permission(
            PermissionReplyRequest(request_id=card["request_id"], turn_id=handle.turn_id, decision="allow_once")
        )
        assert reply_res["ok"] is True and reply_res["resolved"] is True
        turn_res = await asyncio.wait_for(handle.task, timeout=5.0)
        assert turn_res["status"] == "completed"

        active_after_done = await main_mod.get_active_turn_state()
        assert active_after_done["has_running"] is False
        assert active_after_done["pending_permissions"] == []
    finally:
        main_mod.provider_registry._adapters.pop("block-perm-test", None)
        if orig_session is not None and orig_session.root_dir.exists():
            main_mod.project_manager.open_project(orig_session.root_dir)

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

    # Orchestrator passes uploaded attachment paths to adapter (and ignores traversal IDs)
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
    await orch.execute_turn(
        AgentTurnRequest(
            provider="scripted-p2",
            mode="ask",
            prompt="Check axes",
            attachments=[saved_att["id"], "../main.tex", "att_nonexistent0000.png"],
        ),
        emit,
    )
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

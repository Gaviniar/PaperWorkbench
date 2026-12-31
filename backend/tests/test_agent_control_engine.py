"""Comprehensive tests for Phase 1 T3 Code-Grade Agent Control Engine:
1. Sandbox path precision (LaTeX Target/Replacement never misclassified, escapes declined transparently).
2. Codex `thread/resume` + `turn/steer` + fallback + Idle Watchdog diagnostics.
3. ACP `session/new` model discovery (no `agy models`), effort/image encoding, warm session reuse,
   hot `steer` (`session/cancel` + continuation), and Idle Watchdog diagnostics.
4. Partial-diff preservation on Stop / Timeout (and clean discard when no files changed).
5. Continuous stacked revisions on top of `pending_review` with `carry_overrides`,
   in-flight mutual exclusion, atomic `superseded` transition, and safe failure preservation.
"""
from __future__ import annotations

import asyncio
import base64
import json
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pytest

from app.config import DEFAULT_DEMO_DIR
from app.models.schemas import (
    AgentTurnRequest,
    CompileResult,
    ProviderInfo,
    TurnSteerRequest,
)
from app.services.agents.acp_adapter import AcpAdapter, select_acp_permission_decision
from app.services.agents.base import ProviderAdapter, ProviderRegistry, ProviderTurnResult
from app.services.agents.codex_adapter import (
    CodexAppServerAdapter,
    select_codex_approval_decision,
)
from app.services.orchestrator import AgentOrchestrator, TurnStateError
from app.services.project import ProjectManager
from app.services.settings_store import ProjectsRegistry, SettingsStore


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


def _create_test_mark(pm: ProjectManager, file_path: str, instruction: str) -> Dict[str, Any]:
    assert pm.db is not None
    return pm.db.create_mark(
        source="source",
        file_path=file_path,
        start_line=1,
        end_line=2,
        block_id="",
        selected_text="",
        raw_tex="",
        instruction=instruction,
        pdf_boxes=[],
        confidence="exact",
        doc_revision=1,
    )


# ---------------------------------------------------------------------------
# 1. Sandbox Path Precision & Escaping Path Rejection
# ---------------------------------------------------------------------------
def test_sandbox_path_precision_latex_content_vs_escape(tmp_path: Path):
    orig_root = tmp_path / "orig_paper"
    staging_dir = tmp_path / "staging_turn"
    (orig_root / "sections").mkdir(parents=True)
    (staging_dir / "sections").mkdir(parents=True)
    in_staging_file = staging_dir / "sections" / "intro.tex"
    in_staging_file.write_text("hello", encoding="utf-8")
    outside_file = orig_root / "sections" / "intro.tex"
    outside_file.write_text("orig", encoding="utf-8")

    multiline_latex_target = (
        "\\section{Introduction}\n"
        "We analyze $\\frac{\\alpha}{\\beta}$ with ratio $a/b/c$ and note ../relative prose\n"
        "and mention /usr/bin/latexmk inside a comment % C:\\Windows\\System32\\cmd.exe\n"
    )
    multiline_latex_replacement = (
        "\\section{Introduction}\n"
        "We rigorously derive $\\mathbf{x} = \\sum_{i=1}^{N} w_i \\cdot \\frac{1}{\\sigma_i}$\n"
        "referencing Table~\\ref{tab:results} and path /opt/fake/latex/in/prose.\n"
    )

    # ACP: in-staging Path + rich LaTeX Target/Replacement MUST be allowed!
    acp_options = [
        {"optionId": "allow_once", "kind": "allow_once"},
        {"optionId": "reject_once", "kind": "reject_once"},
    ]
    outcome, opt_id, reason = select_acp_permission_decision(
        {
            "toolCall": {
                "title": "edit_file",
                "kind": "edit",
                "rawInput": {
                    "Path": str(in_staging_file),
                    "Target": multiline_latex_target,
                    "Replacement": multiline_latex_replacement,
                    "Content": multiline_latex_replacement,
                },
            },
            "options": acp_options,
        },
        cwd=staging_dir,
        read_only=False,
    )
    assert outcome == "selected" and opt_id == "allow_once", f"Expected allow_once, got {outcome}/{opt_id} ({reason})"

    # ACP: escaping Path (relative .. or original project root) MUST be rejected!
    for bad_path in (
        "../../outside.tex",
        str(outside_file),
        f"file:///{outside_file.as_posix().lstrip('/')}",
    ):
        out_bad, opt_bad, reason_bad = select_acp_permission_decision(
            {
                "toolCall": {
                    "title": "edit_file",
                    "kind": "edit",
                    "rawInput": {
                        "Path": bad_path,
                        "Target": "old",
                        "Replacement": "new",
                    },
                },
                "options": acp_options,
            },
            cwd=staging_dir,
            read_only=False,
        )
        assert out_bad == "selected" and opt_bad == "reject_once", f"Expected reject_once for {bad_path}, got {out_bad}/{opt_bad}"
        assert "escap" in reason_bad.lower()

    # Codex: in-staging file_path & changes map + rich LaTeX target/new_string/patch MUST be accepted!
    c_dec, c_reason = select_codex_approval_decision(
        "item/fileChange/requestApproval",
        {
            "file_path": str(in_staging_file),
            "target": multiline_latex_target,
            "new_string": multiline_latex_replacement,
            "changes": {
                str(in_staging_file): {
                    "patch": f"--- a/sections/intro.tex\n+++ b/sections/intro.tex\n-{multiline_latex_target}\n+{multiline_latex_replacement}"
                }
            },
        },
        cwd=staging_dir,
        read_only=False,
    )
    assert c_dec == "accept", f"Expected accept, got {c_dec} ({c_reason})"

    # Codex: escaping path MUST be declined!
    for bad_path in ("../../outside.tex", str(outside_file)):
        c_bad, c_bad_reason = select_codex_approval_decision(
            "item/fileChange/requestApproval",
            {
                "file_path": bad_path,
                "target": "old",
                "new_string": "new",
            },
            cwd=staging_dir,
            read_only=False,
        )
        assert c_bad == "decline", f"Expected decline for {bad_path}, got {c_bad}"
        assert "escap" in c_bad_reason.lower()


# ---------------------------------------------------------------------------
# 2. Mock ACP (`agy acp`): Model Discovery, Effort/Image, Transparent Decline,
#    Hot Steer (`session/cancel` + Continuation), Warm Session, Idle Watchdog
# ---------------------------------------------------------------------------
_FAKE_AGY_SCRIPT = r'''
import json
import os
import sys
import threading
import time

LOG_PATH = os.environ.get("FAKE_AGY_LOG", "")

def log_event(obj):
    if not LOG_PATH:
        return
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

args = sys.argv[1:]
log_event({"argv": args, "pid": os.getpid()})

if args[:2] == ["login", "--status"]:
    print("Signed in as researcher@example.com")
    sys.exit(0)

if args and args[0] == "models":
    sys.stderr.write("ERROR: legacy agy models CLI must NOT be called\n")
    sys.exit(99)

if not args or args[0] != "acp":
    sys.exit(1)

cancel_ev = threading.Event()
pending_perm_reply = {}
perm_reply_ev = threading.Event()
session_counter = 0

def handle_prompt(rid, params):
    cancel_ev.clear()
    blocks = params.get("prompt") or []
    text = " ".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")
    images = [b for b in blocks if isinstance(b, dict) and b.get("type") == "image"]
    log_event({"prompt_text": text, "image_count": len(images), "image_mimes": [i.get("mimeType") for i in images]})

    if "DECLINE_ME" in text:
        perm_reply_ev.clear()
        send({
            "jsonrpc": "2.0",
            "id": 9001,
            "method": "session/request_permission",
            "params": {
                "toolCall": {
                    "title": "edit_file",
                    "kind": "edit",
                    "rawInput": {"Path": "../../outside_secret.tex", "Target": "a", "Replacement": "b"},
                },
                "options": [
                    {"optionId": "allow_once", "kind": "allow_once"},
                    {"optionId": "reject_once", "kind": "reject_once"},
                ],
            },
        })
        perm_reply_ev.wait(timeout=5.0)
        log_event({"perm_reply": pending_perm_reply.get(9001)})
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Decline handled."}}},
        })
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
        return

    if "STEER_ME" in text:
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Part1 "}}},
        })
        if cancel_ev.wait(timeout=5.0):
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "cancelled"}})
            return
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
        return

    if "IDLE_ME" in text:
        sys.stderr.write("fake_agy waiting on silent tool\n")
        sys.stderr.flush()
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"update": {"sessionUpdate": "tool_call", "toolCallId": "slow_1", "title": "slow_tool", "kind": "read"}},
        })
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"update": {"sessionUpdate": "tool_call_update", "toolCallId": "slow_1", "title": "slow_tool", "status": "completed"}},
        })
        time.sleep(10.0)
        return

    reply_text = f"ACP_OK(pid={os.getpid()}):{text[:40]}"
    send({
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply_text}}},
    })
    send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    log_event({"rpc": msg})

    if "id" in msg and "method" not in msg:
        pending_perm_reply[msg["id"]] = msg.get("result")
        perm_reply_ev.set()
        continue

    method = msg.get("method", "")
    rid = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1, "agentInfo": {"name": "fake-agy"}}})
    elif method == "session/new":
        session_counter += 1
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "sessionId": f"acp_sess_{session_counter}",
                "models": {
                    "currentModelId": "Gemini 4 Neon",
                    "availableModels": [
                        {"modelId": "Gemini 4 Neon", "name": "Gemini 4 Neon", "description": "Flagship"},
                        {"modelId": "Gemini 4 Carbon", "name": "Gemini 4 Carbon", "description": "Balanced"},
                    ],
                },
                "configOptions": [
                    {
                        "id": "thinking_effort",
                        "category": "thought_level",
                        "name": "Thinking Effort",
                        "currentValue": "high",
                        "options": [
                            {"value": "low", "name": "Low"},
                            {"value": "medium", "name": "Medium"},
                            {"value": "high", "name": "High"},
                            {"value": "xhigh", "name": "XHigh"},
                        ],
                    }
                ],
            },
        })
    elif method == "session/resume":
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": params.get("sessionId") or "acp_sess_resumed"}})
    elif method == "session/set_model":
        send({"jsonrpc": "2.0", "id": rid, "result": {"ok": True}})
    elif method == "session/set_config_option":
        send({"jsonrpc": "2.0", "id": rid, "result": {"ok": True}})
    elif method == "session/cancel":
        cancel_ev.set()
    elif method == "session/prompt":
        threading.Thread(target=handle_prompt, args=(rid, params), daemon=True).start()
'''


@pytest.mark.asyncio
async def test_acp_mock_rpc_probe_decline_steer_warm_and_idle_timeout(tmp_path: Path, monkeypatch):
    fake_script = tmp_path / "fake_agy.py"
    fake_script.write_text(_FAKE_AGY_SCRIPT, encoding="utf-8")
    rpc_log = tmp_path / "agy_rpc.jsonl"
    monkeypatch.setenv("FAKE_AGY_LOG", str(rpc_log))
    monkeypatch.setattr(
        "app.services.agents.acp_adapter.resolve_command",
        lambda _bin, args: [sys.executable, "-u", str(fake_script), *args],
    )
    monkeypatch.setattr(shutil, "which", lambda _name: str(fake_script))

    work_dir = tmp_path / "acp_work"
    work_dir.mkdir()
    img_path = tmp_path / "mark_shot.png"
    img_path.write_bytes(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="))

    adapter = AcpAdapter(
        provider_id="agy",
        display_name="Antigravity",
        binary="agy",
        binary_getter=lambda: str(fake_script),
    )

    # 1. Probe discovers models & effort via short-lived `agy acp` (NEVER calls `agy models`)
    info = await adapter.probe(force_refresh=True)
    assert info.available is True
    assert info.authenticated is True
    model_ids = [m.id for m in info.models]
    assert "Gemini 4 Neon" in model_ids and "Gemini 4 Carbon" in model_ids
    neon = next(m for m in info.models if m.id == "Gemini 4 Neon")
    assert any(e.effort == "xhigh" for e in neon.supported_efforts)

    # 2. Decline escaping path transparently + verify set_model, set_config_option, and base64 image block
    emit = _EventCollector()
    res_decl = await adapter.run_turn(
        turn_id="acp_t1",
        cwd=work_dir,
        prompt="DECLINE_ME check figure",
        model="Gemini 4 Neon",
        effort="xhigh",
        read_only=False,
        image_paths=[img_path],
        emit=emit,
    )
    assert res_decl.ok is True
    declined_tools = [p for ev, p in emit.events if ev == "tool_result" and p.get("status") == "declined"]
    assert len(declined_tools) == 1
    assert "escap" in declined_tools[0]["detail"].lower() or "逃逸" in declined_tools[0]["detail"]

    logs = [json.loads(line) for line in rpc_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert not any(entry.get("argv", [None])[0] == "models" for entry in logs)
    assert any(entry.get("rpc", {}).get("method") == "session/set_model" for entry in logs)
    assert any(entry.get("rpc", {}).get("method") == "session/set_config_option" for entry in logs)
    assert any(entry.get("image_count") == 1 and entry.get("image_mimes") == ["image/png"] for entry in logs)

    # 3. Live Steer (`session/cancel` + hot continuation on same process & session)
    emit_steer = _EventCollector()
    steer_ready = asyncio.Event()

    async def _steer_emit(ev_type: str, payload: Dict[str, Any]) -> None:
        await emit_steer(ev_type, payload)
        if ev_type == "message_delta" and "Part1" in str(payload.get("delta") or ""):
            steer_ready.set()

    turn_task = asyncio.create_task(
        adapter.run_turn(
            turn_id="acp_t_steer",
            cwd=work_dir,
            prompt="STEER_ME initial",
            model="Gemini 4 Neon",
            effort="high",
            read_only=False,
            emit=_steer_emit,
        )
    )
    await asyncio.wait_for(steer_ready.wait(), timeout=5.0)
    steered_ok = await adapter.steer("acp_t_steer", "focus on eq 2")
    assert steered_ok is True
    res_steer = await asyncio.wait_for(turn_task, timeout=8.0)
    assert res_steer.ok is True
    assert "Part1" in res_steer.final_message
    assert "focus on eq 2" in res_steer.final_message

    # 4. Warm process reuse across read-only turns on the same session_id
    emit_w1 = _EventCollector()
    res_w1 = await adapter.run_turn(
        turn_id="acp_w1",
        cwd=work_dir,
        prompt="Question 1",
        session_id="warm_sess_1",
        read_only=True,
        emit=emit_w1,
    )
    emit_w2 = _EventCollector()
    res_w2 = await adapter.run_turn(
        turn_id="acp_w2",
        cwd=work_dir,
        prompt="Question 2",
        session_id="warm_sess_1",
        provider_session_id=res_w1.session_id,
        read_only=True,
        emit=emit_w2,
    )
    assert res_w1.ok and res_w2.ok
    assert res_w2.session_resumed is True
    assert res_w1.final_message.split(":")[0] == res_w2.final_message.split(":")[0]  # same pid!
    await adapter.close_all_sessions()

    # 5. Idle Watchdog fires non-empty Chinese diagnostic with tool status + stderr summary
    adapter.idle_timeout_sec = 0.35
    emit_idle = _EventCollector()
    res_idle = await adapter.run_turn(
        turn_id="acp_idle",
        cwd=work_dir,
        prompt="IDLE_ME",
        read_only=False,
        emit=emit_idle,
    )
    assert res_idle.ok is False
    assert "超时" in res_idle.error
    assert "最近工具状态" in res_idle.error
    assert "fake_agy waiting on silent tool" in res_idle.error


# ---------------------------------------------------------------------------
# 3. Mock Codex (`codex app-server`): `thread/resume` + fallback, `turn/steer`,
#    transparent decline, and Idle Watchdog diagnostics
# ---------------------------------------------------------------------------
_FAKE_CODEX_SCRIPT = r'''
import json
import os
import sys
import threading
import time

LOG_PATH = os.environ.get("FAKE_CODEX_LOG", "")

def log_event(obj):
    if not LOG_PATH:
        return
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

steer_ev = threading.Event()
steer_text = [""]
approval_ev = threading.Event()
approval_reply = {}
active_thread_id = "thr_codex_001"

def run_turn_worker(prompt_text, turn_id):
    steer_ev.clear()
    send({"method": "turn/started", "params": {"turn": {"id": turn_id}}})
    if prompt_text == "ORIGINAL_PROTECTED":
        approval_ev.clear()
        send({"id": 7002, "method": "item/fileChange/requestApproval",
              "params": {"file_path": os.path.abspath("../../../main.tex")}})
        assert approval_ev.wait(timeout=5.0)
        assert approval_reply[7002]["decision"] == "decline"
        send({"method": "turn/completed", "params": {"turn": {"id": turn_id, "status": "completed"}}})
        return
    if "WITHDRAW_REQUEST" in prompt_text:
        send({"id": "withdraw", "method": "item/commandExecution/requestApproval",
              "params": {"command": "Get-ChildItem -Name", "itemId": "ls"}})
        time.sleep(0.15)
        send({"method": "serverRequest/resolved", "params": {"requestId": "withdraw"}})
        time.sleep(0.15)
        send({"method": "turn/completed", "params": {"turn": {"id": turn_id, "status": "completed"}}})
        return
    if "DECLINE_ME" in prompt_text:
        approval_ev.clear()
        send({
            "id": 7001,
            "method": "item/fileChange/requestApproval",
            "params": {"file_path": "../../outside_codex.tex", "target": "x", "new_string": "y"},
        })
        approval_ev.wait(timeout=5.0)
        log_event({"approval_reply": approval_reply.get(7001)})
        send({"method": "item/agentMessage/delta", "params": {"delta": "Codex decline ok"}})
        send({"method": "turn/completed", "params": {"turn": {"id": turn_id, "status": "completed"}}})
        return

    if "STEER_ME" in prompt_text:
        send({"method": "item/agentMessage/delta", "params": {"delta": "InitialStep "}})
        if steer_ev.wait(timeout=5.0):
            send({"method": "item/agentMessage/delta", "params": {"delta": f"Steered:{steer_text[0]}"}})
        send({"method": "turn/completed", "params": {"turn": {"id": turn_id, "status": "completed"}}})
        return

    if "IDLE_ME" in prompt_text:
        sys.stderr.write("fake_codex hung on shell\n")
        sys.stderr.flush()
        send({"method": "item/started", "params": {"item": {"id": "slow_cmd_1", "type": "commandExecution", "command": "slow_cmd"}}})
        send({"method": "item/completed", "params": {"item": {"id": "slow_cmd_1", "type": "commandExecution", "status": "completed"}}})
        time.sleep(10.0)
        return

    send({"method": "item/agentMessage/delta", "params": {"delta": f"CODEX_OK:{prompt_text[:50]}"}})
    send({"method": "turn/completed", "params": {"turn": {"id": turn_id, "status": "completed"}}})

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    log_event({"rpc": msg})

    if "id" in msg and "method" not in msg:
        approval_reply[msg["id"]] = msg.get("result")
        approval_ev.set()
        continue

    method = msg.get("method", "")
    rid = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        send({"id": rid, "result": {"serverInfo": {"name": "fake-codex"}}})
    elif method == "thread/start":
        active_thread_id = "thr_codex_001"
        send({"id": rid, "result": {"thread": {"id": active_thread_id}}})
    elif method == "thread/resume":
        tid = params.get("threadId", "")
        if tid == "thr_broken":
            send({"id": rid, "error": {"code": -32000, "message": "thread expired"}})
        else:
            active_thread_id = tid
            send({"id": rid, "result": {"thread": {"id": active_thread_id}}})
    elif method == "turn/start":
        inp = params.get("input") or []
        txt = " ".join(i.get("text", "") for i in inp if isinstance(i, dict) and i.get("type") == "text")
        codex_tid = "cturn_1"
        send({"id": rid, "result": {"turn": {"id": codex_tid}}})
        threading.Thread(target=run_turn_worker, args=(txt, codex_tid), daemon=True).start()
    elif method == "turn/steer":
        inp = params.get("input") or []
        steer_text[0] = " ".join(i.get("text", "") for i in inp if isinstance(i, dict) and i.get("type") == "text")
        send({"id": rid, "result": {"ok": True}})
        steer_ev.set()
'''


@pytest.mark.asyncio
async def test_codex_mock_rpc_resume_fallback_steer_decline_and_idle_timeout(tmp_path: Path, monkeypatch):
    fake_script = tmp_path / "fake_codex.py"
    fake_script.write_text(_FAKE_CODEX_SCRIPT, encoding="utf-8")
    rpc_log = tmp_path / "codex_rpc.jsonl"
    monkeypatch.setenv("FAKE_CODEX_LOG", str(rpc_log))
    monkeypatch.setattr(
        "app.services.agents.codex_adapter.resolve_command",
        lambda _bin, args: [sys.executable, "-u", str(fake_script), *args],
    )

    work_dir = tmp_path / "codex_work"
    work_dir.mkdir()
    adapter = CodexAppServerAdapter(binary_getter=lambda: str(fake_script))

    # 1. Turn 1 starts persistent thread (`ephemeral: False`)
    emit1 = _EventCollector()
    r1 = await adapter.run_turn(
        turn_id="c_t1",
        cwd=work_dir,
        prompt="First prompt",
        emit=emit1,
    )
    assert r1.ok is True
    assert r1.session_id == "thr_codex_001"
    assert r1.session_resumed is False

    # 2. Turn 2 resumes `thr_codex_001` via `thread/resume` (`excludeTurns: True`)
    emit2 = _EventCollector()
    r2 = await adapter.run_turn(
        turn_id="c_t2",
        cwd=work_dir,
        prompt="SLIM_FOLLOWUP",
        provider_session_id="thr_codex_001",
        fallback_prompt="FALLBACK_WITH_HISTORY",
        emit=emit2,
    )
    assert r2.ok is True
    assert r2.session_resumed is True
    assert "SLIM_FOLLOWUP" in r2.final_message

    stage = work_dir / ".paper-workbench/staging/turn_current"
    stage.mkdir(parents=True)
    recovery = await adapter.run_turn(
        turn_id="recover", cwd=stage, prompt="ORIGINAL_PROTECTED", emit=_EventCollector(),
        orig_root_dir=work_dir, permission_mode="workspace-auto",
    )
    assert recovery.ok and "工作台保护了原稿" in recovery.final_message

    # 3. Turn 3 with broken thread id gracefully falls back to `thread/start` with `fallback_prompt`
    emit3 = _EventCollector()
    r3 = await adapter.run_turn(
        turn_id="c_t3",
        cwd=work_dir,
        prompt="SLIM_FOLLOWUP",
        provider_session_id="thr_broken",
        fallback_prompt="FALLBACK_WITH_HISTORY",
        emit=emit3,
    )
    assert r3.ok is True
    assert r3.session_resumed is False
    assert "FALLBACK_WITH_HISTORY" in r3.final_message

    # 4. Transparent decline feedback on escaping file approval
    emit_dec = _EventCollector()
    r_dec = await adapter.run_turn(
        turn_id="c_dec",
        cwd=work_dir,
        prompt="DECLINE_ME",
        emit=emit_dec,
    )
    assert r_dec.ok is True
    declined = [p for ev, p in emit_dec.events if ev == "tool_result" and p.get("status") == "declined"]
    assert len(declined) == 1
    assert "escap" in declined[0]["detail"].lower() or "逃逸" in declined[0]["detail"]

    from app.services.permissions import PermissionManager
    manager = PermissionManager()
    withdrawal = _EventCollector()
    await adapter.run_turn(
        turn_id="withdraw", cwd=work_dir, prompt="WITHDRAW_REQUEST", read_only=False,
        request_permission=lambda req, reason: manager.request_approval(req, reason, withdrawal),
        emit=withdrawal,
    )
    assert not manager.list_pending(turn_id="withdraw")
    assert any(name == "permission_resolved" and data["decision"] == "cancelled"
               for name, data in withdrawal.events)

    # 5. Live `turn/steer` mid-turn
    steer_ready = asyncio.Event()
    emit_st = _EventCollector()

    async def _on_codex_ev(ev_type: str, payload: Dict[str, Any]) -> None:
        await emit_st(ev_type, payload)
        if ev_type == "message_delta" and "InitialStep" in str(payload.get("delta") or ""):
            steer_ready.set()

    task = asyncio.create_task(
        adapter.run_turn(
            turn_id="c_steer",
            cwd=work_dir,
            prompt="STEER_ME",
            emit=_on_codex_ev,
        )
    )
    await asyncio.wait_for(steer_ready.wait(), timeout=5.0)
    ok_steer = await adapter.steer("c_steer", "keep theorem 2 concise")
    assert ok_steer is True
    r_st = await asyncio.wait_for(task, timeout=8.0)
    assert r_st.ok is True
    assert "Steered:keep theorem 2 concise" in r_st.final_message

    logs = [json.loads(line) for line in rpc_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    start_calls = [e["rpc"] for e in logs if e.get("rpc", {}).get("method") == "thread/start"]
    assert start_calls and all(c["params"].get("ephemeral") is False for c in start_calls)
    resume_calls = [e["rpc"] for e in logs if e.get("rpc", {}).get("method") == "thread/resume"]
    assert any(c["params"].get("excludeTurns") is True and c["params"].get("threadId") == "thr_codex_001" for c in resume_calls)
    steer_calls = [e["rpc"] for e in logs if e.get("rpc", {}).get("method") == "turn/steer"]
    assert any(c["params"].get("expectedTurnId") == "cturn_1" and c["params"].get("threadId") == "thr_codex_001" for c in steer_calls)

    # 6. Idle timeout produces clear non-empty Chinese diagnostic with tool status & stderr
    adapter.idle_timeout_sec = 0.35
    emit_idle = _EventCollector()
    r_idle = await adapter.run_turn(
        turn_id="c_idle",
        cwd=work_dir,
        prompt="IDLE_ME",
        emit=emit_idle,
    )
    assert r_idle.ok is False
    assert "超时" in r_idle.error
    assert "最近工具状态" in r_idle.error
    assert "fake_codex hung on shell" in r_idle.error


# ---------------------------------------------------------------------------
# 4. Orchestrator Native Warm Session Persistence & Prompt Slimming
# ---------------------------------------------------------------------------
class _CapturingNativeAdapter(ProviderAdapter):
    provider_id = "native-dummy"
    display_name = "Native Dummy"
    protocol = "native"
    supports_native_resume = True

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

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
        self.calls.append(
            {
                "turn_id": turn_id,
                "prompt": prompt,
                "fallback_prompt": fallback_prompt,
                "provider_session_id": provider_session_id,
            }
        )
        return ProviderTurnResult(
            ok=True,
            final_message="Answered.",
            session_id=provider_session_id or "native_thr_42",
            session_resumed=bool(provider_session_id),
        )

    async def interrupt(self, turn_id: str) -> None:
        return None


@pytest.mark.asyncio
async def test_orchestrator_native_session_resume_and_prompt_slimming(tmp_path: Path):
    proj = _copy_demo(tmp_path, "native_sess_paper")
    pm = _make_isolated_pm(tmp_path, proj)
    adapter = _CapturingNativeAdapter()
    reg = ProviderRegistry()
    reg.register(adapter)
    orch = AgentOrchestrator(pm, reg)
    emit = _EventCollector()

    # Turn 1 establishes provider_session_id in SQLite
    await orch.execute_turn(
        AgentTurnRequest(
            provider="native-dummy",
            mode="ask",
            prompt="Summarize section 1",
            session_id="sess_n1",
            new_session=True,
        ),
        emit,
    )
    assert pm.db is not None
    assert pm.db.get_session_provider_id("sess_n1", "native-dummy") == "native_thr_42"
    # Provider mismatch MUST NOT leak provider_session_id
    assert pm.db.get_session_provider_id("sess_n1", "other-provider") == ""

    # Turn 2 in same session passes provider_session_id, omits history in primary prompt, keeps it in fallback_prompt
    await orch.execute_turn(
        AgentTurnRequest(
            provider="native-dummy",
            mode="ask",
            prompt="Now compare with section 2",
            session_id="sess_n1",
            new_session=False,
        ),
        emit,
    )
    assert len(adapter.calls) == 2
    call2 = adapter.calls[1]
    assert call2["provider_session_id"] == "native_thr_42"
    assert "[Recent Short-Session History" not in call2["prompt"]
    assert call2["fallback_prompt"] and "[Recent Short-Session History" in call2["fallback_prompt"]


# ---------------------------------------------------------------------------
# 5. Partial-Diff Preservation on Manual Stop & Timeout (and Clean Discard on 0 Edits)
# ---------------------------------------------------------------------------
class _BlockingEditAdapter(ProviderAdapter):
    provider_id = "block-edit"
    display_name = "Blocking Edit"
    protocol = "dummy"

    def __init__(self, *, modify_file: bool, return_timeout_error: bool = False) -> None:
        self.modify_file = modify_file
        self.return_timeout_error = return_timeout_error
        self.edited_event = asyncio.Event()
        self.release_event = asyncio.Event()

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
        if self.modify_file:
            intro = cwd / "sections" / "intro.tex"
            intro.write_text(intro.read_text(encoding="utf-8") + "\n% PARTIAL_EDIT_PRESERVED\n", encoding="utf-8")
        self.edited_event.set()
        if self.return_timeout_error:
            return ProviderTurnResult(ok=False, error="模拟空闲超时 120s")
        await self.release_event.wait()
        return ProviderTurnResult(ok=True, final_message="done")

    async def interrupt(self, turn_id: str) -> None:
        self.release_event.set()


@pytest.mark.asyncio
async def test_partial_diff_preserved_on_stop_and_timeout_but_discarded_when_empty(tmp_path: Path):
    # 5a. Manual Stop AFTER modifying a file -> preserve as pending_review (unverified)
    proj = _copy_demo(tmp_path, "partial_stop")
    pm = _make_isolated_pm(tmp_path, proj)
    assert pm.db is not None
    orig_intro = (proj / "sections" / "intro.tex").read_text(encoding="utf-8")
    mark1 = _create_test_mark(pm, "sections/intro.tex", "Polish intro")

    adapter_stop = _BlockingEditAdapter(modify_file=True)
    reg = ProviderRegistry()
    reg.register(adapter_stop)
    orch = AgentOrchestrator(pm, reg)
    emit = _EventCollector()

    task = asyncio.create_task(
        orch.execute_turn(
            AgentTurnRequest(provider="block-edit", mode="edit", prompt="Edit intro", mark_ids=[mark1["id"]]),
            emit,
        )
    )
    await asyncio.wait_for(adapter_stop.edited_event.wait(), timeout=5.0)
    running_handle = orch.get_running_turn_for_project()
    assert running_handle is not None
    turn_id = running_handle.turn_id
    cancel_res = await orch.cancel_active_turn(turn_id=turn_id, emit=emit)
    try:
        await task
    except asyncio.CancelledError:
        pass

    assert cancel_res["preserved_partial_diff"] is True
    assert cancel_res["status"] == "pending_review"
    row = pm.db.get_turn(turn_id)
    assert row is not None and row["status"] == "pending_review"
    assert row["build_status"] == "unverified"
    assert Path(row["staging_dir"]).exists()
    diff = orch.get_turn_diff(turn_id)
    assert len(diff.files) == 1 and "PARTIAL_EDIT_PRESERVED" in diff.files[0].after_content
    assert pm.db.get_mark(mark1["id"])["status"] == "in_review"  # type: ignore[index]
    # Real disk remains untouched!
    assert (proj / "sections" / "intro.tex").read_text(encoding="utf-8") == orig_intro
    assert any(ev == "diff_ready" and p.get("partial_aborted") is True for ev, p in emit.events)

    # Reject cleans up before next subcase
    await orch.reject_turn(turn_id)

    # 5b. Timeout/Error AFTER modifying a file -> preserve as pending_review (unverified)
    adapter_to = _BlockingEditAdapter(modify_file=True, return_timeout_error=True)
    reg.register(adapter_to)
    emit_to = _EventCollector()
    await orch.execute_turn(
        AgentTurnRequest(provider="block-edit", mode="edit", prompt="Timeout edit"),
        emit_to,
    )
    diff_events = [p for ev, p in emit_to.events if ev == "diff_ready"]
    assert len(diff_events) == 1
    tid_to = diff_events[0]["turn_id"]
    assert diff_events[0]["build_status"] == "unverified"
    assert diff_events[0]["partial_aborted"] is True
    assert pm.db.get_turn(tid_to)["status"] == "pending_review"  # type: ignore[index]
    await orch.reject_turn(tid_to)

    # 5c. Manual Stop with ZERO file edits -> cleanly discarded as cancelled & Marks reverted to open
    mark2 = _create_test_mark(pm, "sections/intro.tex", "No-op mark")
    adapter_empty = _BlockingEditAdapter(modify_file=False)
    reg.register(adapter_empty)
    emit_empty = _EventCollector()
    task_empty = asyncio.create_task(
        orch.execute_turn(
            AgentTurnRequest(provider="block-edit", mode="edit", prompt="Do nothing", mark_ids=[mark2["id"]]),
            emit_empty,
        )
    )
    await asyncio.wait_for(adapter_empty.edited_event.wait(), timeout=5.0)
    empty_handle = orch.get_running_turn_for_project()
    assert empty_handle is not None
    tid_empty = empty_handle.turn_id
    cancel_empty = await orch.cancel_active_turn(turn_id=tid_empty, emit=emit_empty)
    try:
        await task_empty
    except asyncio.CancelledError:
        pass
    assert cancel_empty.get("preserved_partial_diff") is not True
    assert pm.db.get_turn(tid_empty)["status"] == "cancelled"  # type: ignore[index]
    assert pm.db.get_mark(mark2["id"])["status"] == "open"  # type: ignore[index]


# ---------------------------------------------------------------------------
# 6. Continuous Stacked Revisions on Top of `pending_review` (+ carry_overrides + mutex)
# ---------------------------------------------------------------------------
class _ScriptedEditAdapter(ProviderAdapter):
    provider_id = "scripted-edit"
    display_name = "Scripted Edit"
    protocol = "dummy"

    def __init__(self, handler) -> None:
        self.handler = handler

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
        return await self.handler(turn_id, cwd, prompt)

    async def interrupt(self, turn_id: str) -> None:
        return None


@pytest.mark.asyncio
async def test_stacked_continuous_edits_with_carry_overrides_and_mutex(tmp_path: Path, monkeypatch):
    proj = _copy_demo(tmp_path, "stacked_paper")
    pm = _make_isolated_pm(tmp_path, proj)
    assert pm.db is not None

    # Stub staging compile to be instant & ok so we test orchestration state transitions deterministically
    async def _fake_compile_staging(*_a, **_kw):
        return CompileResult(ok=True, engine="pdflatex", duration_ms=5, page_count=1, summary_text="ok")

    monkeypatch.setattr("app.services.orchestrator.compile_staging", _fake_compile_staging)
    monkeypatch.setattr(pm, "compile", _fake_compile_staging)

    mark1 = _create_test_mark(pm, "sections/intro.tex", "M1")
    mark2 = _create_test_mark(pm, "sections/method.tex", "M2")

    reg = ProviderRegistry()
    orch = AgentOrchestrator(pm, reg)
    emit = _EventCollector()

    # Turn 1 edits sections/intro.tex -> pending_review
    async def _turn1(_tid: str, cwd: Path, _prompt: str) -> ProviderTurnResult:
        p = cwd / "sections" / "intro.tex"
        p.write_text(p.read_text(encoding="utf-8") + "\n% TURN_1_EDIT\n", encoding="utf-8")
        return ProviderTurnResult(ok=True, final_message="Turn 1 done")

    reg.register(_ScriptedEditAdapter(_turn1))
    await orch.execute_turn(
        AgentTurnRequest(provider="scripted-edit", mode="edit", prompt="Step 1", mark_ids=[mark1["id"]]),
        emit,
    )
    pending1 = pm.db.get_active_turns()["pending_review"]
    assert pending1 is not None
    tid1 = pending1["turn_id"]
    staging1 = Path(pending1["staging_dir"])
    assert staging1.exists()
    assert pm.db.get_mark(mark1["id"])["turn_id"] == tid1  # type: ignore[index]

    # Turn 2 stacks on top of Turn 1 WITH carry_overrides for sections/intro.tex AND adds sections/method.tex
    user_manual_intro = (staging1 / "sections" / "intro.tex").read_text(encoding="utf-8") + "% USER_MANUAL_TWEAK\n"
    mutex_checked = {"accept_blocked": False, "reject_blocked": False, "verify_blocked": False}

    async def _turn2(_tid: str, cwd: Path, _prompt: str) -> ProviderTurnResult:
        # 1. Verify Turn 1 + carry_overrides already pre-copied into fresh staging_dir_2!
        assert cwd.resolve() != staging1.resolve()
        intro_in_s2 = (cwd / "sections" / "intro.tex").read_text(encoding="utf-8")
        assert "% TURN_1_EDIT" in intro_in_s2
        assert "% USER_MANUAL_TWEAK" in intro_in_s2

        # 2. Verify mutual exclusion: accept/reject/verify on tid1 MUST raise TurnStateError while Turn 2 is running!
        with pytest.raises(TurnStateError):
            await orch.accept_turn(tid1)
        mutex_checked["accept_blocked"] = True
        with pytest.raises(TurnStateError):
            await orch.reject_turn(tid1)
        mutex_checked["reject_blocked"] = True
        with pytest.raises(TurnStateError):
            await orch.verify_turn_compile(tid1, {})
        mutex_checked["verify_blocked"] = True

        # 3. Apply Turn 2 edit to sections/method.tex
        m_path = cwd / "sections" / "method.tex"
        m_path.write_text(m_path.read_text(encoding="utf-8") + "\n% TURN_2_EDIT\n", encoding="utf-8")
        return ProviderTurnResult(ok=True, final_message="Turn 2 done")

    reg.register(_ScriptedEditAdapter(_turn2))
    await orch.execute_turn(
        AgentTurnRequest(
            provider="scripted-edit",
            mode="edit",
            prompt="Step 2",
            mark_ids=[mark2["id"]],
            carry_overrides={"sections/intro.tex": user_manual_intro},
        ),
        emit,
    )

    assert all(mutex_checked.values())
    # Turn 1 atomically superseded & old staging_dir_1 deleted!
    row1 = pm.db.get_turn(tid1)
    assert row1 is not None and row1["status"] == "superseded"
    assert not staging1.exists()

    # Turn 2 is now the sole pending_review with BOTH files & BOTH marks bound to it!
    pending2 = pm.db.get_active_turns()["pending_review"]
    assert pending2 is not None and pending2["turn_id"] != tid1
    tid2 = pending2["turn_id"]
    diff2 = orch.get_turn_diff(tid2)
    files2 = {f.file: f.after_content for f in diff2.files}
    assert set(files2.keys()) == {"sections/intro.tex", "sections/method.tex"}
    assert "% USER_MANUAL_TWEAK" in files2["sections/intro.tex"]
    assert "% TURN_2_EDIT" in files2["sections/method.tex"]
    assert pm.db.get_mark(mark1["id"])["turn_id"] == tid2  # type: ignore[index]
    assert pm.db.get_mark(mark1["id"])["status"] == "in_review"  # type: ignore[index]
    assert pm.db.get_mark(mark2["id"])["turn_id"] == tid2  # type: ignore[index]
    assert pm.db.get_mark(mark2["id"])["status"] == "in_review"  # type: ignore[index]

    # Turn 3 fails without adding new edits -> Turn 2 MUST remain pending_review intact!
    async def _turn3_fail(_tid: str, _cwd: Path, _prompt: str) -> ProviderTurnResult:
        return ProviderTurnResult(ok=False, error="Simulated provider error")

    reg.register(_ScriptedEditAdapter(_turn3_fail))
    await orch.execute_turn(
        AgentTurnRequest(provider="scripted-edit", mode="edit", prompt="Step 3 fail"),
        emit,
    )
    assert pm.db.get_turn(tid2)["status"] == "pending_review"  # type: ignore[index]
    assert Path(pending2["staging_dir"]).exists()

    # Finally accept Turn 2 -> atomically writes BOTH files to disk and resolves BOTH marks!
    acc = await orch.accept_turn(tid2)
    assert acc["ok"] is True
    assert set(acc["written_files"]) == {"sections/intro.tex", "sections/method.tex"}
    assert "% USER_MANUAL_TWEAK" in (proj / "sections" / "intro.tex").read_text(encoding="utf-8")
    assert "% TURN_2_EDIT" in (proj / "sections" / "method.tex").read_text(encoding="utf-8")
    assert pm.db.get_mark(mark1["id"])["status"] == "resolved"  # type: ignore[index]
    assert pm.db.get_mark(mark2["id"])["status"] == "resolved"  # type: ignore[index]


# ---------------------------------------------------------------------------
# 7. Orchestrator `steer_active_turn` (Marks Binding & `turn_steered` Broadcast)
# ---------------------------------------------------------------------------
class _SteerableDummyAdapter(ProviderAdapter):
    provider_id = "steerable-dummy"
    display_name = "Steerable Dummy"
    protocol = "dummy"

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.steered = asyncio.Event()
        self.steered_prompts: List[str] = []

    async def probe(self, force_refresh: bool = False) -> ProviderInfo:
        return ProviderInfo(id=self.provider_id, name=self.display_name, protocol=self.protocol, available=True, authenticated=True)

    async def steer(self, turn_id: str, prompt: str, image_paths: Sequence[Path] = ()) -> bool:
        self.steered_prompts.append(prompt)
        self.steered.set()
        return True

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
        self.started.set()
        await asyncio.wait_for(self.steered.wait(), timeout=5.0)
        return ProviderTurnResult(ok=True, final_message="Done after steer")

    async def interrupt(self, turn_id: str) -> None:
        self.steered.set()


@pytest.mark.asyncio
async def test_orchestrator_steer_active_turn_binds_marks_and_emits_event(tmp_path: Path):
    proj = _copy_demo(tmp_path, "steer_orch")
    pm = _make_isolated_pm(tmp_path, proj)
    assert pm.db is not None
    mark_extra = _create_test_mark(pm, "sections/intro.tex", "Also tighten equation 1")

    adapter = _SteerableDummyAdapter()
    reg = ProviderRegistry()
    reg.register(adapter)
    orch = AgentOrchestrator(pm, reg)
    emit = _EventCollector()

    task = asyncio.create_task(
        orch.execute_turn(
            AgentTurnRequest(provider="steerable-dummy", mode="edit", prompt="Start revising"),
            emit,
        )
    )
    await asyncio.wait_for(adapter.started.wait(), timeout=5.0)
    handle = orch.get_running_turn_for_project()
    assert handle is not None

    steer_res = await orch.steer_active_turn(
        TurnSteerRequest(
            turn_id=handle.turn_id,
            prompt="Keep notation consistent",
            mark_ids=[mark_extra["id"]],
        ),
        emit,
    )
    await task

    assert steer_res["ok"] is True and steer_res["steered"] is True
    assert len(adapter.steered_prompts) == 1
    assert "Keep notation consistent" in adapter.steered_prompts[0]
    assert "Also tighten equation 1" in adapter.steered_prompts[0]
    assert any(ev == "turn_steered" and p.get("turn_id") == handle.turn_id for ev, p in emit.events)
    assert any(ev == "marks_updated" and p.get("reason") == "steered_bound_in_review" for ev, p in emit.events)



def test_acp_model_variants_and_grouped_select():
    from app.services.agents.acp_adapter import _parse_acp_models_and_config
    opts = {"id": "choice", "category": "model", "currentValue": "carbon-high",
            "options": [{"group": "Gemini", "options": [
                {"value": "carbon-high", "name": "Gemini Carbon (High)"},
                {"value": "neon", "name": "Gemini Neon"}]}]}
    models, cfg, _ = _parse_acp_models_and_config({"configOptions": [opts]})
    assert cfg is None and models[0].is_default
    assert all(not m.supported_efforts and not m.default_effort for m in models)
    models, cfg, _ = _parse_acp_models_and_config({"configOptions": [
        {"id": "thought_level", "options": [{"value": "medium"}]}, opts]})
    assert cfg == "thought_level" and not models[0].supported_efforts
    assert models[1].default_effort == "medium"
    models, _, _ = _parse_acp_models_and_config({
        "models": {"availableModels": [{"modelId": "gemini-4-carbon-high"},
                                        {"modelId": "orchestrator-carbon"}]},
        "configOptions": [{"id": "thought_level", "options": ["high"]}]})
    assert all(not model.supported_efforts for model in models)

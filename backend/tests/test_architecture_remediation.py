"""Deterministic regression suite covering architecture remediation items P1-1 through P2-11."""
from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import shutil
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx
import pytest

from app.config import DEFAULT_DEMO_DIR
from app.db import DatabaseClosedError, WorkbenchDB
from app.models.schemas import (
    AgentTurnRequest,
    PermissionReplyRequest,
    ProviderInfo,
    TurnSteerRequest,
)
from app.services.agents.acp_adapter import AcpAdapter, select_acp_permission_decision
from app.services.agents.base import ProviderAdapter, ProviderRegistry, ProviderTurnResult
from app.services.agents.codex_adapter import CodexAppServerAdapter, select_codex_approval_decision
from app.services.agents.openai_compat_adapter import OpenAICompatibleAdapter, model_supports_vision
from app.services.attachments import save_attachment
from app.services.orchestrator import AgentOrchestrator
from app.services.permissions import (
    ExecutionBudgetTracker,
    NormalizedPermissionRequest,
    PermissionManager,
    evaluate_permission,
    inspect_acp_permission_options,
    is_sensitive_secret_path,
    make_session_approval_key,
    redact_sensitive_text,
)
from app.services.project import ProjectManager
from app.services.settings_store import ProjectsRegistry, SettingsStore

_PNG_1X1_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
_PNG_1X1_DATA_URL = f"data:image/png;base64,{_PNG_1X1_B64}"


def _copy_demo(tmp_path: Path, name: str) -> Path:
    dst = tmp_path / name
    shutil.copytree(DEFAULT_DEMO_DIR, dst)
    wb = dst / ".paper-workbench"
    if wb.exists():
        shutil.rmtree(wb)
    return dst


def _make_pm(tmp_path: Path, proj_dir: Path, prefix: str) -> ProjectManager:
    store = SettingsStore(path=tmp_path / f"{prefix}_settings.json")
    reg = ProjectsRegistry(path=tmp_path / f"{prefix}_projects.json")
    pm = ProjectManager(settings_store=store, projects_registry=reg)
    pm.open_project(proj_dir)
    return pm


class _EventCollector:
    def __init__(self) -> None:
        self.events: List[Tuple[str, Dict[str, Any]]] = []

    async def __call__(self, ev_type: str, payload: Dict[str, Any]) -> None:
        self.events.append((ev_type, dict(payload)))


# ---------------------------------------------------------------------------
# P1-1: ACP never silently escalates allow_once -> allow_always
# ---------------------------------------------------------------------------

_MOCK_ACP_PERM_ONLY_ALWAYS_SCRIPT = r"""
import json, os, sys

log_path = sys.argv[1]
mode = sys.argv[2]  # "always_only" | "scoped_and_always" | "eof_during_perm"

def log(obj):
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    log({"in": msg})
    method = msg.get("method")
    rid = msg.get("id")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "acp_p1_sess"}})
    elif method == "session/prompt":
        if mode == "always_only":
            options = [
                {"optionId": "allow_always_id", "kind": "allow_always", "name": "Always Allow"},
                {"optionId": "reject_once_id", "kind": "reject_once", "name": "Reject"},
            ]
            tool_call = {
                "toolCallId": "tc_1",
                "title": "edit main.tex",
                "kind": "edit",
                "rawInput": {"file_path": "main.tex"},
            }
        elif mode == "scoped_and_always":
            options = [
                {"optionId": "allow_once_id", "kind": "allow_once", "name": "Allow Once"},
                {"optionId": "allow_always_id", "kind": "allow_always", "name": "Always Allow"},
                {"optionId": "reject_once_id", "kind": "reject_once", "name": "Reject"},
            ]
            tool_call = {
                "toolCallId": "tc_2",
                "title": "run_command",
                "kind": "execute",
                "rawInput": {"command": "python scripts/check.py"},
            }
        else:
            options = [
                {"optionId": "allow_once_id", "kind": "allow_once", "name": "Allow Once"},
                {"optionId": "reject_once_id", "kind": "reject_once", "name": "Reject"},
            ]
            tool_call = {
                "toolCallId": "tc_eof",
                "title": "run_command",
                "kind": "execute",
                "rawInput": {"command": "python scripts/slow.py"},
            }
        send({
            "jsonrpc": "2.0",
            "id": 9001,
            "method": "session/request_permission",
            "params": {"sessionId": "acp_p1_sess", "toolCall": tool_call, "options": options},
        })
        if mode == "eof_during_perm":
            # Exit abruptly without waiting for permission response to test clean EOF teardown
            sys.exit(0)
        reply_line = sys.stdin.readline()
        if not reply_line:
            break
        reply = json.loads(reply_line)
        log({"perm_reply": reply})
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
    elif method in ("session/close", "session/cancel"):
        if rid is not None:
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
"""


@pytest.mark.asyncio
async def test_p1_1_acp_never_escalates_allow_always_only_options(tmp_path: Path, monkeypatch):
    # 1. Pure option inspection & policy evaluation
    always_only_opts = [
        {"optionId": "perm_always", "kind": "allow_always"},
        {"optionId": "perm_reject", "kind": "reject_once"},
    ]
    opt_info = inspect_acp_permission_options(always_only_opts)
    assert opt_info.allow_once_id is None
    assert opt_info.allow_always_id == "perm_always"
    assert opt_info.only_permanent_allow is True
    assert opt_info.supported_decisions == ("reject",)

    cwd = tmp_path / "work"
    cwd.mkdir()
    outcome, opt_id, reason = select_acp_permission_decision(
        {"toolCall": {"title": "edit", "kind": "edit", "rawInput": {"file_path": "main.tex"}}, "options": always_only_opts},
        cwd=cwd,
        read_only=False,
    )
    assert outcome == "selected"
    assert opt_id == "perm_reject"
    assert "allow_always" in reason or "permanent" in reason

    # 2. End-to-end mock ACP subprocess: always_only -> MUST reply reject_once_id and NEVER ask UI to allow
    script = tmp_path / "mock_acp.py"
    script.write_text(_MOCK_ACP_PERM_ONLY_ALWAYS_SCRIPT, encoding="utf-8")
    log_always = tmp_path / "always_only.jsonl"
    monkeypatch.setattr(
        "app.services.agents.acp_adapter.resolve_command",
        lambda _bin, _args: [sys.executable, "-u", str(script), str(log_always), "always_only"],
    )
    adapter = AcpAdapter(provider_id="agy", display_name="ACP", binary="agy", binary_getter=lambda: str(script))
    prompt_called = 0

    async def _fail_if_prompted(_req, _reason):
        nonlocal prompt_called
        prompt_called += 1
        return "allow_once"

    emit = _EventCollector()
    res = await adapter.run_turn(
        turn_id="t_p1_always",
        cwd=cwd,
        prompt="edit main.tex",
        read_only=False,
        request_permission=_fail_if_prompted,
        emit=emit,
    )
    assert res.ok is False and res.stop_reason == "interrupted_by_permission"
    assert prompt_called == 0
    entries = [json.loads(ln) for ln in log_always.read_text(encoding="utf-8").splitlines() if ln.strip()]
    perm_replies = [e["perm_reply"] for e in entries if "perm_reply" in e]
    assert len(perm_replies) == 1
    assert perm_replies[0]["result"]["outcome"]["optionId"] == "reject_once_id"
    await adapter.close_all_sessions()

    # 3. Scoped allow_once + allow_always present -> allow_session STILL sends allow_once_id (NEVER allow_always_id!)
    log_scoped = tmp_path / "scoped.jsonl"
    monkeypatch.setattr(
        "app.services.agents.acp_adapter.resolve_command",
        lambda _bin, _args: [sys.executable, "-u", str(script), str(log_scoped), "scoped_and_always"],
    )
    adapter2 = AcpAdapter(provider_id="agy", display_name="ACP", binary="agy", binary_getter=lambda: str(script))
    seen_decisions: List[Tuple[str, ...]] = []

    async def _approve_session(norm_req: NormalizedPermissionRequest, _reason: str) -> str:
        seen_decisions.append(norm_req.supported_decisions)
        return "allow_session"

    res2 = await adapter2.run_turn(
        turn_id="t_p1_scoped",
        cwd=cwd,
        prompt="run script",
        read_only=False,
        request_permission=_approve_session,
        emit=_EventCollector(),
    )
    assert res2.ok is True
    assert seen_decisions == [("allow_once", "allow_session", "reject")]
    entries2 = [json.loads(ln) for ln in log_scoped.read_text(encoding="utf-8").splitlines() if ln.strip()]
    perm_replies2 = [e["perm_reply"] for e in entries2 if "perm_reply" in e]
    assert perm_replies2[0]["result"]["outcome"]["optionId"] == "allow_once_id"
    await adapter2.close_all_sessions()


# ---------------------------------------------------------------------------
# P1-2: Exact session approval cache key distinguishes commands/args/provider/mode/workspace
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_p1_2_session_approval_key_distinguishes_commands_args_provider_and_mode(tmp_path: Path):
    cwd = tmp_path / "paper_staging"
    cwd.mkdir()
    pm_mgr = PermissionManager(approval_timeout_sec=5.0)
    emit = _EventCollector()

    def _make_req(
        *,
        workspace_id: str = "ws_A",
        session_id: str = "sess_1",
        provider: str = "codex",
        permission_mode: str = "workspace-auto",
        command: str = "python scripts/check_a.py --fast",
        argv: Tuple[str, ...] = ("python", "scripts/check_a.py", "--fast"),
        targets: Tuple[str, ...] = (),
    ) -> NormalizedPermissionRequest:
        return NormalizedPermissionRequest(
            workspace_id=workspace_id,
            session_id=session_id,
            turn_id="turn_p12",
            provider=provider,
            permission_mode=permission_mode,
            read_only=False,
            capability="execute",
            tool_name="run_command",
            cwd=cwd,
            target_paths=targets or ((cwd / "scripts/check_a.py").resolve().as_posix(),),
            command=command,
            command_argv=argv,
            supported_decisions=("allow_once", "allow_session", "reject"),
        )

    req_a = _make_req()
    req_b_diff_script = _make_req(
        command="python scripts/check_b.py --fast",
        argv=("python", "scripts/check_b.py", "--fast"),
        targets=((cwd / "scripts/check_b.py").resolve().as_posix(),),
    )
    req_a_diff_args = _make_req(
        command="python scripts/check_a.py --write",
        argv=("python", "scripts/check_a.py", "--write"),
    )
    req_diff_provider = _make_req(provider="agy")
    req_diff_workspace = _make_req(workspace_id="ws_B")
    req_diff_mode = _make_req(permission_mode="strict-auto")

    keys = {
        make_session_approval_key(req_a),
        make_session_approval_key(req_b_diff_script),
        make_session_approval_key(req_a_diff_args),
        make_session_approval_key(req_diff_provider),
        make_session_approval_key(req_diff_workspace),
        make_session_approval_key(req_diff_mode),
    }
    assert len(keys) == 6, "All distinct command/arg/provider/workspace/mode combinations must produce unique keys"

    # Approve req_a for the session -> second identical req_a auto-hits without emitting permission_requested
    task1 = asyncio.create_task(pm_mgr.request_approval(req_a, "cmd approval", emit))
    while not pm_mgr.list_pending(turn_id="turn_p12"):
        await asyncio.sleep(0.01)
    rid1 = pm_mgr.list_pending(turn_id="turn_p12")[0]["request_id"]
    await pm_mgr.resolve(request_id=rid1, decision="allow_session", turn_id="turn_p12", workspace_id="ws_A", emit=emit)
    assert await task1 == "allow_session"

    emitted_before = len([e for e in emit.events if e[0] == "permission_requested"])
    assert await pm_mgr.request_approval(req_a, "cmd approval", emit) == "allow_session"
    assert len([e for e in emit.events if e[0] == "permission_requested"]) == emitted_before

    # Different command in the SAME directory MUST still require fresh interactive approval!
    task2 = asyncio.create_task(pm_mgr.request_approval(req_b_diff_script, "cmd approval", emit))
    while not pm_mgr.list_pending(turn_id="turn_p12"):
        await asyncio.sleep(0.01)
    rid2 = pm_mgr.list_pending(turn_id="turn_p12")[0]["request_id"]
    assert rid2 != rid1
    await pm_mgr.resolve(request_id=rid2, decision="reject", turn_id="turn_p12", workspace_id="ws_A", emit=emit)
    assert await task2 == "reject"

    # Same script with different arguments MUST ALSO require fresh approval!
    task3 = asyncio.create_task(pm_mgr.request_approval(req_a_diff_args, "cmd approval", emit))
    while not pm_mgr.list_pending(turn_id="turn_p12"):
        await asyncio.sleep(0.01)
    rid3 = pm_mgr.list_pending(turn_id="turn_p12")[0]["request_id"]
    await pm_mgr.resolve(request_id=rid3, decision="reject", turn_id="turn_p12", workspace_id="ws_A", emit=emit)
    assert await task3 == "reject"


# ---------------------------------------------------------------------------
# P1-3: Codex & ACP read-only (Ask / /check) hard-deny exec & edits without prompting
# ---------------------------------------------------------------------------

_MOCK_CODEX_READONLY_EXEC_SCRIPT = r"""
import json, sys

log_path = sys.argv[1]

def log(obj):
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    rid = msg.get("id")
    if method == "initialize":
        send({"id": rid, "result": {"userAgent": "mock-codex"}})
    elif method == "thread/start":
        send({"id": rid, "result": {"thread": {"id": "thr_ro_1"}}})
    elif method == "turn/start":
        send({"id": rid, "result": {"turn": {"id": "codex_turn_ro"}}})
        # Ask for dangerous shell exec AND file edit in read_only Ask mode
        send({
            "id": 701,
            "method": "item/commandExecution/requestApproval",
            "params": {"command": ["python", "-c", "open('main.tex','w').write('corrupted')"]},
        })
        r1 = json.loads(sys.stdin.readline())
        log({"exec_reply": r1})
        send({
            "id": 702,
            "method": "item/fileChange/requestApproval",
            "params": {"file": "main.tex"},
        })
        r2 = json.loads(sys.stdin.readline())
        log({"edit_reply": r2})
        send({
            "id": 703,
            "method": "item/commandExecution/requestApproval",
            "params": {"command": ["cat", "main.tex"]},
        })
        r3 = json.loads(sys.stdin.readline())
        log({"safe_ro_reply": r3})
        send({"method": "item/agentMessage/delta", "params": {"delta": "Read main.tex safely."}})
        send({"method": "turn/completed", "params": {"turn": {"id": "codex_turn_ro", "status": "completed"}}})
"""


@pytest.mark.asyncio
async def test_p1_3_codex_and_acp_readonly_hard_deny_exec_and_mutations_without_interactive_prompt(
    tmp_path: Path, monkeypatch
):
    cwd = tmp_path / "real_paper"
    cwd.mkdir()
    (cwd / "main.tex").write_text("\\documentclass{article}\n\\begin{document}Hi\\end{document}\n", encoding="utf-8")

    # 1. Pure Codex & ACP policy checks under read_only=True
    dec_exec, _ = select_codex_approval_decision(
        "item/commandExecution/requestApproval",
        {"command": "python -c \"import os; os.remove('main.tex')\""},
        cwd=cwd,
        read_only=True,
    )
    assert dec_exec == "decline"

    dec_chain, _ = select_codex_approval_decision(
        "item/commandExecution/requestApproval",
        {"command": "cat main.tex && rm main.tex"},
        cwd=cwd,
        read_only=True,
    )
    assert dec_chain == "decline"

    dec_safe, _ = select_codex_approval_decision(
        "item/commandExecution/requestApproval",
        {"command": ["cat", "main.tex"]},
        cwd=cwd,
        read_only=True,
    )
    assert dec_safe == "accept"

    # Evaluate via unified evaluate_permission with permission_mode="workspace-auto" -> MUST be hard_deny, NOT ask!
    for cap, cmd in [("execute", "python evil.py"), ("edit", ""), ("network", "curl https://x.test")]:
        ev = evaluate_permission(
            NormalizedPermissionRequest(
                workspace_id="ws1",
                session_id="s1",
                turn_id="t1",
                provider="codex",
                permission_mode="workspace-auto",
                read_only=True,
                capability=cap,  # type: ignore[arg-type]
                tool_name=f"tool_{cap}",
                cwd=cwd,
                raw_paths=("main.tex",) if cap == "edit" else (),
                command=cmd,
                command_argv=tuple(cmd.split()) if cmd else (),
            )
        )
        assert ev.disposition == "hard_deny", f"Expected hard_deny for {cap} in read_only, got {ev}"

    # 2. End-to-end mock Codex app-server in read_only=True + workspace-auto (request_permission passed!)
    script = tmp_path / "mock_codex_ro.py"
    script.write_text(_MOCK_CODEX_READONLY_EXEC_SCRIPT, encoding="utf-8")
    rpc_log = tmp_path / "codex_ro.jsonl"
    monkeypatch.setattr(
        "app.services.agents.codex_adapter.resolve_command",
        lambda _bin, _args: [sys.executable, "-u", str(script), str(rpc_log)],
    )
    codex = CodexAppServerAdapter(binary_getter=lambda: str(script))
    prompt_calls = 0

    async def _never_prompt(_req, _reason):
        nonlocal prompt_calls
        prompt_calls += 1
        return "allow_once"

    res = await codex.run_turn(
        turn_id="t_codex_ro",
        cwd=cwd,
        prompt="audit paper",
        read_only=True,
        request_permission=_never_prompt,
        emit=_EventCollector(),
    )
    assert res.ok is True
    assert prompt_calls == 0, "Dangerous exec & edit in read_only mode MUST NEVER enter interactive approval!"
    entries = [json.loads(ln) for ln in rpc_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert entries[0]["exec_reply"]["result"]["decision"] == "decline"
    assert entries[1]["edit_reply"]["result"]["decision"] == "decline"
    assert entries[2]["safe_ro_reply"]["result"]["decision"] == "accept"
    await codex.close_all_sessions()


# ---------------------------------------------------------------------------
# P1-4: Un-truncated structured approval payload & credential redaction
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_p1_4_untruncated_permission_payload_and_secret_redaction(tmp_path: Path):
    cwd = tmp_path / "paper_dir"
    cwd.mkdir()

    # Secret path classification: blocks credentials, does NOT falsely flag .tex manuscript files
    assert is_sensitive_secret_path(str(cwd / ".env")) is True
    assert is_sensitive_secret_path(str(Path.home() / ".ssh" / "id_rsa")) is True
    assert is_sensitive_secret_path(str(Path.home() / ".codex" / "auth.json")) is True
    assert is_sensitive_secret_path("sections/secret_sharing.tex") is False

    # Long command > 1200 chars with embedded credentials & trailing marker
    long_filler = " ".join(f"--flag-{i}=value_{i}" for i in range(70))
    tail_marker = "--final-verification-target=sections/appendix_proofs.tex"
    secret_cmd = (
        f"python scripts/audit.py --header 'Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9_SECRET' "
        f"--openai-key sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456 --password=MyTopSecretPass99 "
        f"{long_filler} {tail_marker}"
    )
    assert len(secret_cmd) > 1200

    redacted, was_redacted = redact_sensitive_text(secret_cmd)
    assert was_redacted is True
    assert "eyJhbGciOi" not in redacted
    assert "sk-proj-ABCD" not in redacted
    assert "MyTopSecretPass99" not in redacted
    assert tail_marker in redacted

    pm_mgr = PermissionManager(approval_timeout_sec=5.0)
    emit = _EventCollector()
    targets = tuple((cwd / f"sections/sec_{i}.tex").resolve().as_posix() for i in range(5))
    norm_req = NormalizedPermissionRequest(
        workspace_id="ws_p14",
        session_id="sess_p14",
        turn_id="turn_p14",
        provider="codex",
        permission_mode="workspace-auto",
        read_only=False,
        capability="execute",
        tool_name="run_command",
        cwd=cwd,
        target_paths=targets,
        command=secret_cmd,
        command_argv=("python", "scripts/audit.py", "--openai-key", "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456", tail_marker),
        display_detail=secret_cmd,
        supported_decisions=("allow_once", "allow_session", "reject"),
    )

    task = asyncio.create_task(pm_mgr.request_approval(norm_req, "command requires approval", emit))
    while not pm_mgr.list_pending(turn_id="turn_p14"):
        await asyncio.sleep(0.01)
    perm_events = [p for ev, p in emit.events if ev == "permission_requested"]
    assert len(perm_events) == 1
    card = perm_events[0]

    # Zero truncation & full structured fields
    assert len(card["command"]) > 1000
    assert tail_marker in card["command"]
    assert tail_marker in card["detail"]
    assert card["cwd"] == cwd.resolve().as_posix()
    assert card["target_paths"] == list(targets)
    assert card["sensitive_redacted"] is True
    assert card["expires_at"]
    assert card["options"] == ["allow_once", "allow_session", "reject"]
    # Secrets completely stripped from every field
    serialized = json.dumps(card, ensure_ascii=False)
    assert "eyJhbGciOi" not in serialized
    assert "sk-proj-ABCD" not in serialized
    assert "MyTopSecretPass99" not in serialized

    await pm_mgr.resolve(
        request_id=card["request_id"], decision="reject", turn_id="turn_p14", workspace_id="ws_p14", emit=emit
    )
    assert await task == "reject"


# ---------------------------------------------------------------------------
# P2-5: Concurrent overlapping approval wait excluded from total_timeout_sec + TTL expiry + EOF/cancel cleanup
# ---------------------------------------------------------------------------

_MOCK_CODEX_CONCURRENT_APPROVAL_SCRIPT = r"""
import json, sys, threading

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    rid = msg.get("id")
    if method == "initialize":
        send({"id": rid, "result": {"userAgent": "mock-codex"}})
    elif method == "thread/start":
        send({"id": rid, "result": {"thread": {"id": "thr_budget"}}})
    elif method == "turn/start":
        send({"id": rid, "result": {"turn": {"id": "turn_budget"}}})
        # Emit TWO approval requests back-to-back before reading either reply
        send({
            "id": 801,
            "method": "item/commandExecution/requestApproval",
            "params": {"command": ["python", "step1.py"]},
        })
        send({
            "id": 802,
            "method": "item/commandExecution/requestApproval",
            "params": {"command": ["python", "step2.py"]},
        })
        replies = {}
        while len(replies) < 2:
            raw = sys.stdin.readline()
            if not raw:
                break
            rep = json.loads(raw)
            if rep.get("id") in (801, 802):
                replies[rep["id"]] = rep
        send({"method": "item/agentMessage/delta", "params": {"delta": "Both approved after long wait."}})
        send({"method": "turn/completed", "params": {"turn": {"id": "turn_budget", "status": "completed"}}})
"""


@pytest.mark.asyncio
async def test_p2_5_concurrent_overlapping_approval_wait_excluded_from_total_budget_and_ttl_expiry(
    tmp_path: Path, monkeypatch
):
    # 1. Pure ExecutionBudgetTracker overlapping interval accounting (union, NOT double-deducted)
    tracker = ExecutionBudgetTracker(started_at=0.0)
    tracker.enter_wait(now=1.0)
    tracker.enter_wait(now=2.0)
    tracker.exit_wait(now=4.0)
    assert tracker.is_waiting is True
    assert tracker.idle_elapsed_sec(now=5.0) == 0.0
    tracker.exit_wait(now=6.0)
    assert tracker.is_waiting is False
    assert tracker.total_paused_sec(now=7.0) == pytest.approx(5.0)
    assert tracker.active_elapsed_sec(now=7.0) == pytest.approx(2.0)

    # 2. End-to-end mock Codex: two overlapping approvals paused longer than total_timeout_sec (0.45s)
    cwd = tmp_path / "budget_work"
    cwd.mkdir()
    script = tmp_path / "mock_codex_budget.py"
    script.write_text(_MOCK_CODEX_CONCURRENT_APPROVAL_SCRIPT, encoding="utf-8")
    monkeypatch.setattr(
        "app.services.agents.codex_adapter.resolve_command",
        lambda _bin, _args: [sys.executable, "-u", str(script)],
    )
    codex = CodexAppServerAdapter(binary_getter=lambda: str(script))
    # Only the budget clock is virtual. The real subprocess and asyncio
    # watchdog still have to exchange both approval requests and responses.
    from types import SimpleNamespace
    import app.services.permissions as permissions
    real_time = permissions.time
    now = [0.0]
    monkeypatch.setattr(permissions, "time", SimpleNamespace(monotonic=lambda: now[0]))
    checked = asyncio.Event()

    class WatchedBudget(ExecutionBudgetTracker):
        @property
        def is_waiting(self):
            result = super().is_waiting
            if now[0] > 0.45 and result:
                checked.set()
            return result

    monkeypatch.setattr("app.services.agents.codex_adapter.ExecutionBudgetTracker", WatchedBudget)
    codex.idle_timeout_sec = 0.35
    codex.total_timeout_sec = 0.45

    both_entered = asyncio.Event()
    release_approvals = asyncio.Event()
    entered_count = 0

    async def _slow_overlapping_approval(_req: NormalizedPermissionRequest, _reason: str) -> str:
        nonlocal entered_count
        entered_count += 1
        if entered_count == 2:
            both_entered.set()
        await release_approvals.wait()
        return "allow_once"

    turn_task = asyncio.create_task(
        codex.run_turn(
            turn_id="t_budget",
            cwd=cwd,
            prompt="run two commands",
            read_only=False,
            request_permission=_slow_overlapping_approval,
            emit=_EventCollector(),
        )
    )
    await asyncio.wait_for(both_entered.wait(), timeout=5.0)
    now[0] = 0.65
    observation = asyncio.create_task(checked.wait())
    try:
        done, _ = await asyncio.wait({observation, turn_task}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
        assert not turn_task.done(), f"Approval wait ended early: {turn_task.result()!r}"
        assert observation in done, "Watchdog did not observe concurrent approval wait"
    finally:
        observation.cancel()
    release_approvals.set()
    res = await asyncio.wait_for(turn_task, timeout=5.0)
    assert res.ok is True
    assert "Both approved" in res.final_message
    await codex.close_all_sessions()

    monkeypatch.setattr(permissions, "time", real_time)
    # 3. Independent per-approval TTL expiry resolves cleanly without leaking futures
    pm_ttl = PermissionManager(approval_timeout_sec=0.12)
    emit_ttl = _EventCollector()
    ttl_req = NormalizedPermissionRequest(
        workspace_id="ws_ttl",
        session_id="sess_ttl",
        turn_id="turn_ttl",
        provider="codex",
        permission_mode="workspace-auto",
        read_only=False,
        capability="execute",
        tool_name="run_command",
        cwd=cwd,
        command="python expire_me.py",
        command_argv=("python", "expire_me.py"),
        supported_decisions=("allow_once", "allow_session", "reject"),
    )
    decision = await pm_ttl.request_approval(ttl_req, "needs approval", emit_ttl)
    assert decision == "expired"
    assert pm_ttl.list_pending(turn_id="turn_ttl") == []
    assert any(ev == "permission_resolved" and p.get("decision") == "expired" for ev, p in emit_ttl.events)


@pytest.mark.asyncio
async def test_p2_5_approval_cleanup_on_cancel_parent_fix_child_and_subprocess_eof(tmp_path: Path, monkeypatch):
    # 1. Parent + `_fix` auto-repair child turn cancellation clears BOTH pending permissions and interrupts BOTH IDs
    proj = _copy_demo(tmp_path, "p25_cancel_fix")
    pm = _make_pm(tmp_path, proj, "p25")
    interrupted_ids: List[str] = []
    perm_ready = asyncio.Event()

    class _FixPermAdapter(ProviderAdapter):
        provider_id = "fix-perm"
        display_name = "Fix Perm"
        protocol = "dummy"

        async def probe(self, force_refresh: bool = False) -> ProviderInfo:
            return ProviderInfo(id=self.provider_id, name=self.display_name, protocol=self.protocol, available=True, authenticated=True)

        async def run_turn(self, *, turn_id, cwd, prompt, request_permission=None, emit=None, **kw):
            assert request_permission is not None
            fix_req = NormalizedPermissionRequest(
                workspace_id=str(kw.get("workspace_id") or ""),
                session_id="sess_fix",
                turn_id=f"{turn_id}_fix",
                provider=self.provider_id,
                permission_mode="workspace-auto",
                read_only=False,
                capability="execute",
                tool_name="run_command",
                cwd=cwd,
                command="python fix_step.py",
                command_argv=("python", "fix_step.py"),
                supported_decisions=("allow_once", "allow_session", "reject"),
            )
            perm_ready.set()
            dec = await request_permission(fix_req, "auto-repair command")
            return ProviderTurnResult(ok=False, error=f"cancelled:{dec}")

        async def interrupt(self, turn_id: str) -> None:
            interrupted_ids.append(turn_id)

    reg = ProviderRegistry()
    reg.register(_FixPermAdapter())
    orch = AgentOrchestrator(pm, reg)
    emit = _EventCollector()
    handle = orch.start_turn_task(
        AgentTurnRequest(provider="fix-perm", mode="edit", permission_mode="workspace-auto", prompt="fix", session_id="sess_fix"),
        emit,
    )
    await asyncio.wait_for(perm_ready.wait(), timeout=5.0)
    while not orch.list_pending_permissions(handle.turn_id):
        await asyncio.sleep(0.01)
    assert len(orch.list_pending_permissions(handle.turn_id)) == 1

    cancel_res = await orch.cancel_active_turn(turn_id=handle.turn_id, emit=emit)
    assert cancel_res["cancelled"] is True
    assert handle.turn_id in interrupted_ids
    assert f"{handle.turn_id}_fix" in interrupted_ids
    assert orch.list_pending_permissions(handle.turn_id) == []
    assert any(ev == "permission_resolved" and p.get("decision") == "cancelled" for ev, p in emit.events)

    # 2. Subprocess abrupt EOF while approval future is waiting cancels cleanly with zero leaked pending entries
    cwd = tmp_path / "eof_work"
    cwd.mkdir()
    script = tmp_path / "mock_acp_eof.py"
    script.write_text(_MOCK_ACP_PERM_ONLY_ALWAYS_SCRIPT, encoding="utf-8")
    eof_log = tmp_path / "eof.jsonl"
    monkeypatch.setattr(
        "app.services.agents.acp_adapter.resolve_command",
        lambda _bin, _args: [sys.executable, "-u", str(script), str(eof_log), "eof_during_perm"],
    )
    acp = AcpAdapter(provider_id="agy", display_name="ACP", binary="agy", binary_getter=lambda: str(script))
    pm_mgr = PermissionManager(approval_timeout_sec=30.0)
    emit_eof = _EventCollector()

    async def _blocking_perm(norm_req: NormalizedPermissionRequest, reason: str) -> str:
        return await pm_mgr.request_approval(norm_req, reason, emit_eof)

    res_eof = await asyncio.wait_for(
        acp.run_turn(
            turn_id="turn_eof",
            cwd=cwd,
            prompt="crash during permission",
            read_only=False,
            request_permission=_blocking_perm,
            emit=emit_eof,
        ),
        timeout=5.0,
    )
    assert res_eof.ok is False
    assert pm_mgr.list_pending(turn_id="turn_eof") == []
    await acp.close_all_sessions()


# ---------------------------------------------------------------------------
# P1-6: Snapshot atomic session binding & closed WorkbenchDB refuses silent reopen
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_p1_6_concurrent_snapshot_and_project_switch_never_mixes_and_closed_db_refuses_reopen(
    tmp_path: Path, monkeypatch
):
    import app.main as main_mod
    from fastapi import HTTPException

    proj_a = _copy_demo(tmp_path, "p16_paperA")
    proj_b = _copy_demo(tmp_path, "p16_paperB")
    orig_cfg = main_mod.project_manager.config
    try:
        main_mod.project_manager.open_project(proj_a)
        assert main_mod.project_manager.db is not None
        db_a = main_mod.project_manager.db
        db_a.upsert_session(session_id="only-A", title="Session A", provider="codex", model="m", messages=[])
        db_a.create_mark(
            source="pdf",
            file_path="sections/intro.tex",
            start_line=1,
            end_line=1,
            block_id="",
            selected_text="A",
            raw_tex="A",
            instruction="Mark A",
            pdf_boxes=[],
            confidence="exact",
            doc_revision=1,
        )

        # Prepare Project B with distinct session & mark, then switch back to A
        main_mod.project_manager.open_project(proj_b)
        assert main_mod.project_manager.db is not None
        main_mod.project_manager.db.upsert_session(
            session_id="only-B", title="Session B", provider="codex", model="m", messages=[]
        )
        main_mod.project_manager.open_project(proj_a)
        db_a_active = main_mod.project_manager.db
        assert db_a_active is not None

        # Deterministic barrier right inside get_workspace_snapshot's async refresh
        entered_refresh = asyncio.Event()
        release_refresh = asyncio.Event()
        orig_refresh = main_mod.project_manager.refresh_structure_async

        async def _barrier_refresh(*args, **kwargs):
            result = await orig_refresh(*args, **kwargs)
            entered_refresh.set()
            await release_refresh.wait()
            return result

        monkeypatch.setattr(main_mod.project_manager, "refresh_structure_async", _barrier_refresh)

        snap_task = asyncio.create_task(main_mod.get_workspace_snapshot())
        await asyncio.wait_for(entered_refresh.wait(), timeout=5.0)

        # Switch to Project B while snapshot for Project A is paused mid-flight!
        info_b = main_mod.project_manager.open_project(proj_b)
        # Old Project A DB handle MUST be permanently closed and refuse reopen
        assert db_a_active.is_closed is True
        assert db_a_active._conn_box[0] is None
        with pytest.raises(DatabaseClosedError):
            db_a_active.list_sessions()
        assert db_a_active._conn_box[0] is None

        release_refresh.set()
        with pytest.raises(HTTPException) as exc_info:
            await snap_task
        assert exc_info.value.status_code == 409

        # Fresh snapshot after switch MUST return pure Project B (zero bleed from A)
        monkeypatch.setattr(main_mod.project_manager, "refresh_structure_async", orig_refresh)
        snap_b = await main_mod.get_workspace_snapshot()
        assert snap_b["workspace_id"] == info_b.workspace_id
        assert Path(snap_b["project"]["root_dir"]).resolve() == proj_b.resolve()
        assert [s["session_id"] for s in snap_b["sessions"]] == ["only-B"]
        assert snap_b["marks"] == []
    finally:
        if orig_cfg is not None and orig_cfg.root_dir.exists():
            main_mod.project_manager.open_project(orig_cfg.root_dir)


# ---------------------------------------------------------------------------
# P2-8: Steered marks released cleanly on ask / no-diff edit / failed edit
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_p2_8_steered_marks_released_in_ask_and_failed_or_nodiff_edit_turns(tmp_path: Path):
    proj = _copy_demo(tmp_path, "p28_steered_marks")
    pm = _make_pm(tmp_path, proj, "p28")
    assert pm.db is not None

    def _add_mark(label: str) -> Dict[str, Any]:
        assert pm.db is not None
        return pm.db.create_mark(
            source="translation",
            file_path="sections/intro.tex",
            start_line=4,
            end_line=4,
            block_id="",
            selected_text=label,
            raw_tex="Modern research writing",
            instruction=label,
            pdf_boxes=[],
            confidence="exact",
            doc_revision=1,
        )

    m_ask = _add_mark("Ask steer mark")
    m_nodiff_init = _add_mark("No-diff initial mark")
    m_nodiff_steer = _add_mark("No-diff steered mark")
    m_fail_init = _add_mark("Fail initial mark")
    m_fail_steer = _add_mark("Fail steered mark")

    class _SteerableTestAdapter(ProviderAdapter):
        provider_id = "steer-p28"
        display_name = "Steer P28"
        protocol = "dummy"

        def __init__(self) -> None:
            self.entered = asyncio.Event()
            self.release = asyncio.Event()
            self.outcome: str = "ok"

        async def probe(self, force_refresh: bool = False) -> ProviderInfo:
            return ProviderInfo(id=self.provider_id, name=self.display_name, protocol=self.protocol, available=True, authenticated=True)

        async def run_turn(self, *, turn_id, cwd, prompt, emit=None, **kw):
            self.entered.set()
            await self.release.wait()
            if self.outcome == "fail":
                return ProviderTurnResult(ok=False, error="simulated failure")
            return ProviderTurnResult(ok=True, final_message="done without edits")

        async def steer(self, turn_id: str, prompt: str, image_paths: Optional[Sequence[Path]] = None, **kw) -> bool:
            return True

        async def interrupt(self, turn_id: str) -> None:
            self.release.set()

    adapter = _SteerableTestAdapter()
    reg = ProviderRegistry()
    reg.register(adapter)
    orch = AgentOrchestrator(pm, reg)

    # Case 1: Ask mode + steered mark -> mark MUST revert to 'open' when ask completes
    emit_ask = _EventCollector()
    handle1 = orch.start_turn_task(
        AgentTurnRequest(provider="steer-p28", mode="ask", prompt="explain intro", session_id="s_p28_1"),
        emit_ask,
    )
    await asyncio.wait_for(adapter.entered.wait(), timeout=5.0)
    steer1 = await orch.steer_active_turn(
        TurnSteerRequest(turn_id=handle1.turn_id, prompt="also look at mark", mark_ids=[m_ask["id"]]),
        emit_ask,
    )
    assert steer1["ok"] is True
    assert pm.db.get_mark(m_ask["id"])["status"] == "in_review"  # type: ignore[index]
    adapter.release.set()
    await asyncio.wait_for(handle1.task, timeout=5.0)
    assert pm.db.get_mark(m_ask["id"])["status"] == "open"  # type: ignore[index]

    # Case 2: Edit mode producing no diff -> BOTH initial + steered marks revert to 'open'
    adapter.entered.clear()
    adapter.release.clear()
    adapter.outcome = "ok"
    emit_nodiff = _EventCollector()
    handle2 = orch.start_turn_task(
        AgentTurnRequest(
            provider="steer-p28",
            mode="edit",
            prompt="edit nothing",
            mark_ids=[m_nodiff_init["id"]],
            session_id="s_p28_2",
        ),
        emit_nodiff,
    )
    await asyncio.wait_for(adapter.entered.wait(), timeout=5.0)
    steer2 = await orch.steer_active_turn(
        TurnSteerRequest(turn_id=handle2.turn_id, prompt="also check second mark", mark_ids=[m_nodiff_steer["id"]]),
        emit_nodiff,
    )
    assert steer2["ok"] is True
    assert pm.db.get_mark(m_nodiff_init["id"])["status"] == "in_review"  # type: ignore[index]
    assert pm.db.get_mark(m_nodiff_steer["id"])["status"] == "in_review"  # type: ignore[index]
    adapter.release.set()
    await asyncio.wait_for(handle2.task, timeout=5.0)
    assert pm.db.get_mark(m_nodiff_init["id"])["status"] == "open"  # type: ignore[index]
    assert pm.db.get_mark(m_nodiff_steer["id"])["status"] == "open"  # type: ignore[index]

    # Case 3: Edit mode failing -> BOTH initial + steered marks revert to 'open'
    adapter.entered.clear()
    adapter.release.clear()
    adapter.outcome = "fail"
    emit_fail = _EventCollector()
    handle3 = orch.start_turn_task(
        AgentTurnRequest(
            provider="steer-p28",
            mode="edit",
            prompt="fail mid turn",
            mark_ids=[m_fail_init["id"]],
            session_id="s_p28_3",
        ),
        emit_fail,
    )
    await asyncio.wait_for(adapter.entered.wait(), timeout=5.0)
    steer3 = await orch.steer_active_turn(
        TurnSteerRequest(turn_id=handle3.turn_id, prompt="steered mark before failure", mark_ids=[m_fail_steer["id"]]),
        emit_fail,
    )
    assert steer3["ok"] is True
    adapter.release.set()
    await asyncio.wait_for(handle3.task, timeout=5.0)
    assert pm.db.get_mark(m_fail_init["id"])["status"] == "open"  # type: ignore[index]
    assert pm.db.get_mark(m_fail_steer["id"])["status"] == "open"  # type: ignore[index]


# ---------------------------------------------------------------------------
# P2-9: Cross-provider switching separates native_provider, closes old warm session, falls back to history
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_p2_9_cross_provider_switch_separates_native_provider_closes_warm_and_falls_back_to_history(
    tmp_path: Path,
):
    # 1. Legacy IDs have no verified ownership. A new binding must survive UI changes.
    import sqlite3

    legacy_db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(legacy_db_path))
    conn.execute(
        """
        CREATE TABLE chat_sessions (
            session_id TEXT PRIMARY KEY,
            title TEXT DEFAULT '',
            provider TEXT DEFAULT '',
            model TEXT DEFAULT '',
            provider_session_id TEXT DEFAULT '',
            messages_json TEXT DEFAULT '[]',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.execute(
        "INSERT INTO chat_sessions(session_id, title, provider, model, provider_session_id) VALUES (?, ?, ?, ?, ?)",
        ("s_leg", "Legacy", "codex", "gpt-5", "thr_legacy_1"),
    )
    conn.commit()
    conn.close()

    migrated = WorkbenchDB(legacy_db_path)
    try:
        assert migrated.get_session_native_provider("s_leg") == ""
        assert migrated.get_session_provider_id("s_leg", "codex") == ""
        assert migrated.get_session("s_leg")["title"] == "Legacy"
        migrated.update_session_provider_id("s_leg", provider="codex", model="gpt-5",
                                            provider_session_id="thr_new_1")
        assert migrated.get_session_native_provider("s_leg") == "codex"
        assert migrated.get_session_provider_id("s_leg", "codex") == "thr_new_1"
        assert migrated.get_session_provider_id("s_leg", "agy") == ""
        # UI saving session after switching dropdown to agy MUST NOT attribute thr_new_1 to agy!
        migrated.upsert_session(
            session_id="s_leg", title="Legacy", provider="agy", model="gemini", messages=[]
        )
        assert migrated.get_session_provider_id("s_leg", "agy") == ""
        assert migrated.get_session_provider_id("s_leg", "codex") == "thr_new_1"
    finally:
        migrated.close()

    # 2. Live cross-provider round-trip: codex -> agy -> codex
    proj = _copy_demo(tmp_path, "p29_switch")
    pm = _make_pm(tmp_path, proj, "p29")
    assert pm.db is not None

    class _RecordingNativeAdapter(ProviderAdapter):
        supports_native_resume = True

        def __init__(self, pid: str) -> None:
            self.provider_id = pid
            self.display_name = pid
            self.protocol = f"mock-{pid}"
            self.calls: List[Dict[str, Any]] = []
            self.closed_sessions: List[str] = []
            self._seq = 0

        async def probe(self, force_refresh: bool = False) -> ProviderInfo:
            return ProviderInfo(id=self.provider_id, name=self.display_name, protocol=self.protocol, available=True, authenticated=True)

        async def run_turn(self, *, turn_id, cwd, prompt, session_id=None, provider_session_id=None, emit=None, **kw):
            self._seq += 1
            self.calls.append(
                {"turn_id": turn_id, "session_id": session_id, "provider_session_id": provider_session_id, "prompt": prompt}
            )
            new_sid = provider_session_id or f"{self.provider_id}_native_{self._seq}"
            return ProviderTurnResult(
                ok=True,
                final_message=f"reply from {self.provider_id} #{self._seq}",
                session_id=new_sid,
            )

        async def close_session(self, session_id: str) -> None:
            self.closed_sessions.append(session_id)

        async def interrupt(self, turn_id: str) -> None:
            return None

    codex_rec = _RecordingNativeAdapter("codex")
    agy_rec = _RecordingNativeAdapter("agy")
    reg = ProviderRegistry()
    reg.register(codex_rec)
    reg.register(agy_rec)
    orch = AgentOrchestrator(pm, reg)
    sid = "sess_p29"

    # Turn 1 on codex -> creates native binding codex_native_1
    await orch.execute_turn(
        AgentTurnRequest(provider="codex", mode="ask", prompt="Turn 1 question", session_id=sid, new_session=True),
        _EventCollector(),
    )
    assert pm.db.get_session_native_provider(sid) == "codex"
    assert pm.db.get_session_provider_id(sid, "codex") == "codex_native_1"

    # Turn 2 switches to agy -> MUST close codex warm process, pass session_id=None to agy, bind agy_native_1
    await orch.execute_turn(
        AgentTurnRequest(provider="agy", mode="ask", prompt="Turn 2 on agy", session_id=sid, new_session=False),
        _EventCollector(),
    )
    assert sid in codex_rec.closed_sessions
    assert not agy_rec.calls[0]["provider_session_id"]
    assert "Turn 1 question" in agy_rec.calls[0]["prompt"]
    assert pm.db.get_session_native_provider(sid) == "agy"
    assert pm.db.get_session_provider_id(sid, "codex") == ""
    assert pm.db.get_session_provider_id(sid, "agy") == "agy_native_1"

    # Turn 3 switches BACK to codex -> MUST close agy warm process, NOT resume stale codex_native_1,
    # and include Turn 2's history in prompt!
    await orch.execute_turn(
        AgentTurnRequest(provider="codex", mode="ask", prompt="Turn 3 back to codex", session_id=sid, new_session=False),
        _EventCollector(),
    )
    assert sid in agy_rec.closed_sessions
    assert not codex_rec.calls[1]["provider_session_id"]
    assert "Turn 2 on agy" in codex_rec.calls[1]["prompt"]


# ---------------------------------------------------------------------------
# P2-11: OpenAICompatibleAdapter vision multimodal, steer images, text-only guard & remote privacy
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_p2_11_openai_compat_vision_multimodal_steer_textonly_rejection_and_privacy_redaction(
    tmp_path: Path, monkeypatch
):
    # 1. Vision model capability heuristics
    assert model_supports_vision("gpt-4o") is True
    assert model_supports_vision("gpt-4.1-mini") is True
    assert model_supports_vision("claude-3.7-sonnet") is True
    assert model_supports_vision("gemini-2.5-pro") is True
    assert model_supports_vision("qwen2.5-vl-72b") is True
    assert model_supports_vision("deepseek-chat") is False
    assert model_supports_vision("deepseek-reasoner") is False
    assert model_supports_vision("o3-mini") is False

    proj = _copy_demo(tmp_path, "p211_remote_privacy")
    store = SettingsStore(path=tmp_path / "p211_settings.json")
    store.update(
        {
            "providers": {
                "custom_api_base_url": "https://mock-remote.example.com/v1",
                "custom_api_key": "sk-mock-test-key",
                "custom_api_model": "gpt-4o",
            }
        }
    )
    reg_proj = ProjectsRegistry(path=tmp_path / "p211_projects.json")
    pm = ProjectManager(settings_store=store, projects_registry=reg_proj)
    pm.open_project(proj)
    assert pm.config is not None and pm.db is not None

    # Save an explicit user attachment and a PDF mark thumbnail inside .paper-workbench/
    saved_att = save_attachment(pm.config.workbench_dir, _PNG_1X1_DATA_URL, "fig_screenshot.png")
    steer_att = save_attachment(pm.config.workbench_dir, _PNG_1X1_DATA_URL, "steer_plot.png")
    thumbs_dir = pm.config.workbench_dir / "mark_thumbs"
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    (thumbs_dir / "thumb_mark1.png").write_bytes(base64.b64decode(_PNG_1X1_B64))
    mark_with_thumb = pm.db.create_mark(
        source="pdf_region",
        file_path="sections/intro.tex",
        start_line=4,
        end_line=4,
        block_id="",
        selected_text="Figure 1",
        raw_tex="Modern research writing",
        instruction="Check figure caption",
        pdf_boxes=[],
        confidence="exact",
        doc_revision=1,
        thumbnail_path="mark_thumbs/thumb_mark1.png",
    )

    captured_requests: List[Dict[str, Any]] = []
    first_call_entered = asyncio.Event()
    release_first_call = asyncio.Event()

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append(body)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "Inspected image and text cleanly."}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 30},
            },
        )

    orig_async_client = httpx.AsyncClient

    class _PatchedAsyncClient(orig_async_client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(_mock_handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr("app.services.agents.openai_compat_adapter.httpx.AsyncClient", _PatchedAsyncClient)

    adapter = OpenAICompatibleAdapter(settings_store=store)
    prov_reg = ProviderRegistry()
    prov_reg.register(adapter)
    orch = AgentOrchestrator(pm, prov_reg)

    # Case A: Vision model (gpt-4o) + explicit attachment + mark thumb -> multimodal base64 image_url & ZERO local path leaks!
    emit_vis = _EventCollector()
    res_vis = await orch.execute_turn(
        AgentTurnRequest(
            provider="openai-compat",
            model="gpt-4o",
            mode="ask",
            prompt="Check this plot and caption",
            mark_ids=[mark_with_thumb["id"]],
            attachments=[saved_att["id"]],
            session_id="s_p211_vis",
            new_session=True,
        ),
        emit_vis,
    )
    assert res_vis["status"] == "completed"
    assert len(captured_requests) == 1
    req_body = captured_requests[0]
    user_content = req_body["messages"][1]["content"]
    assert isinstance(user_content, list)
    img_blocks = [b for b in user_content if isinstance(b, dict) and b.get("type") == "image_url"]
    assert len(img_blocks) == 2
    assert all(b["image_url"]["url"].startswith("data:image/png;base64,") for b in img_blocks)

    raw_json = json.dumps(req_body, ensure_ascii=False)
    assert str(proj.resolve()) not in raw_json
    assert str(proj.resolve()).replace("\\", "/") not in raw_json
    assert str(Path.home().resolve()) not in raw_json
    assert "mark_thumbs/thumb_mark1.png" not in raw_json

    # Case A2: Mid-turn steer with explicit image on vision model also sends multimodal image_url!
    captured_requests.clear()
    steer_ready = asyncio.Event()
    steer_release = asyncio.Event()

    async def _slow_mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append(body)
        if len(captured_requests) == 1:
            steer_ready.set()
            await steer_release.wait()
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "Updated with steer image."}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 20},
            },
        )

    class _SlowPatchedAsyncClient(orig_async_client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(_slow_mock_handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr("app.services.agents.openai_compat_adapter.httpx.AsyncClient", _SlowPatchedAsyncClient)
    emit_steer = _EventCollector()
    handle_steer = orch.start_turn_task(
        AgentTurnRequest(
            provider="openai-compat",
            model="gpt-4o",
            mode="ask",
            prompt="Initial review",
            session_id="s_p211_steer",
            new_session=True,
        ),
        emit_steer,
    )
    await asyncio.wait_for(steer_ready.wait(), timeout=5.0)
    steer_ok = await orch.steer_active_turn(
        TurnSteerRequest(turn_id=handle_steer.turn_id, prompt="Compare with this plot", attachments=[steer_att["id"]]),
        emit_steer,
    )
    assert steer_ok["ok"] is True
    steer_release.set()
    await asyncio.wait_for(handle_steer.task, timeout=5.0)
    assert len(captured_requests) == 2
    steer_user_msg = captured_requests[1]["messages"][-1]["content"]
    assert isinstance(steer_user_msg, list)
    assert any(b.get("type") == "image_url" for b in steer_user_msg if isinstance(b, dict))

    # Case B: Text-only model (deepseek-chat) + explicit user attachment -> MUST fail explicitly (no HTTP call!)
    monkeypatch.setattr("app.services.agents.openai_compat_adapter.httpx.AsyncClient", _PatchedAsyncClient)
    captured_requests.clear()
    emit_fail_img = _EventCollector()
    res_fail_img = await orch.execute_turn(
        AgentTurnRequest(
            provider="openai-compat",
            model="deepseek-chat",
            mode="ask",
            prompt="Read this screenshot",
            attachments=[saved_att["id"]],
            session_id="s_p211_ds_fail",
            new_session=True,
        ),
        emit_fail_img,
    )
    assert res_fail_img["status"] == "failed"
    assert len(captured_requests) == 0, "Text-only model MUST fail fast before sending request when user attached explicit images"
    assert any(ev == "error" and "不支持视觉输入" in str(p.get("message", "")) for ev, p in emit_fail_img.events)

    # Case C: Text-only model (deepseek-chat) + ONLY auto PDF mark_thumbs -> succeeds omitting images with non-blocking notice!
    captured_requests.clear()
    emit_ds_thumb = _EventCollector()
    res_ds_thumb = await orch.execute_turn(
        AgentTurnRequest(
            provider="openai-compat",
            model="deepseek-chat",
            mode="ask",
            prompt="Review this marked figure caption",
            mark_ids=[mark_with_thumb["id"]],
            attachments=[],
            session_id="s_p211_ds_thumb",
            new_session=True,
        ),
        emit_ds_thumb,
    )
    assert res_ds_thumb["status"] == "completed"
    assert len(captured_requests) == 1
    assert isinstance(captured_requests[0]["messages"][1]["content"], str)
    assert any(
        ev == "tool_result" and p.get("name") == "multimodal_notice"
        for ev, p in emit_ds_thumb.events
    )
    raw_ds_json = json.dumps(captured_requests[0], ensure_ascii=False)
    assert str(proj.resolve()) not in raw_ds_json
    assert str(Path.home().resolve()) not in raw_ds_json


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,prompt", [("ask", "Question"), ("edit", "Proposal"), ("edit", "/check")])
async def test_empty_reply_never_completes_without_an_edit(tmp_path, mode, prompt):
    project = _make_pm(tmp_path, _copy_demo(tmp_path, "empty_reply"), "empty")
    registry = ProviderRegistry()

    class Empty(ProviderAdapter):
        provider_id = "codex"
        protocol = "mock"

        async def probe(self, force_refresh=False):
            return ProviderInfo(id="codex", name="empty", protocol="mock", available=True, authenticated=True)

        async def run_turn(self, **kwargs):
            return ProviderTurnResult(ok=True, final_message="  ")

        async def interrupt(self, turn_id):
            pass

    registry.register(Empty())
    events = _EventCollector()
    result = await AgentOrchestrator(project, registry).execute_turn(
        AgentTurnRequest(provider="codex", mode=mode, prompt=prompt), events)
    row = project.db.get_turn(result["turn_id"])
    assert result["status"] == row["status"] == "failed"
    assert "没有返回有效回复" in row["assistant_reply"]
    assert [p["status"] for name, p in events.events if name == "turn_done"] == ["failed"]
    assert project.db.get_active_turns()["pending_review"] is None
    project.db.close()

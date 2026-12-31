from __future__ import annotations

import asyncio
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import shutil
import sys
from typing import Any, Dict, List, Tuple

import pytest

from app.config import DEFAULT_DEMO_DIR
from app.models.schemas import AgentTurnRequest
from app.services.agents.acp_adapter import AcpAdapter
from app.services.agents.base import ProviderRegistry
from app.services.agents.codex_adapter import CodexAppServerAdapter
from app.services.orchestrator import AgentOrchestrator
from app.services.permissions import (
    NormalizedPermissionRequest,
    PermissionRecovery,
    access_file,
    evaluate_permission,
    has_full_access,
)
from app.services.project import ProjectManager
from app.services.settings_store import ProjectsRegistry, SettingsStore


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


def test_grant_is_local_to_the_project_and_chat(tmp_path):
    home = tmp_path / "profile"
    root = tmp_path / "论文"
    token = "9" * 64
    grant = access_file(home, root, "s1")
    grant.parent.mkdir(parents=True)
    assert not has_full_access(home, root, "s1", token)
    grant.write_text(json.dumps({"digest": hashlib.sha256(token.encode()).hexdigest()}))
    assert has_full_access(home, root, "s1", token)
    assert not has_full_access(home, root, "s1", None)
    assert not has_full_access(home, root, "s1", "0" * 64)
    assert not has_full_access(home, root, "s2", token)
    assert not has_full_access(home, tmp_path / "other", "s1", token)
    grant.write_text("broken")
    assert not has_full_access(home, root, "s1", token)
    grant.unlink()
    assert not has_full_access(home, root, "s1", token)


def test_full_access_decoupled_from_staging_redlines_and_preserves_universal_guardrails(tmp_path):
    root = tmp_path / "paper_icml2027"
    cwd = root / ".paper-workbench/staging/turn_one"
    other_turn = root / ".paper-workbench/staging/turn_old"
    ref_dir = root / ".paper-workbench/reference_papers"
    cwd.mkdir(parents=True)
    other_turn.mkdir(parents=True)
    ref_dir.mkdir(parents=True)

    download_cmd = (
        f'$dir = "{ref_dir}"; New-Item -ItemType Directory -Force -Path $dir | Out-Null; '
        'Invoke-WebRequest -Uri "https://arxiv.org/pdf/2004.10568.pdf" -OutFile (Join-Path $dir "AdaRound.pdf")'
    )
    req = NormalizedPermissionRequest(
        workspace_id="w",
        session_id="s1",
        turn_id="turn_one",
        provider="agy",
        permission_mode="full-access",
        read_only=False,
        capability="execute",
        tool_name="run_command",
        cwd=cwd,
        raw_paths=(str(ref_dir),),
        command=download_cmd,
    )

    def check(**options):
        return evaluate_permission(replace(req, **options), orig_root_dir=root).disposition

    # True Full access in Edit mode: commands, network, reference_papers, direct root access all allowed!
    assert check() == "allow"
    assert check(provider="codex", command="python build.py") == "allow"
    assert check(capability="network", raw_paths=(), command="") == "allow"
    assert check(capability="edit", raw_paths=(str(root / "main.tex"),), command="") == "allow"
    assert check(capability="execute", raw_paths=(str(root / "figures/fig1.pdf"),), command="python plot.py") == "allow"

    # Universal safety invariants remain active even under Full access
    assert check(only_permanent_allow=True) == "hard_deny"
    assert check(capability="read", raw_paths=(str(cwd / ".env"),), command="") == "hard_deny"
    assert check(capability="edit", raw_paths=(str(other_turn / "main.tex"),), command="") == "hard_deny"

    # Ask / /check mode (read_only=True) under Full access: forbids edits/mutating shell, allows external read & network!
    assert check(read_only=True, capability="network", raw_paths=(), command="") == "allow"
    assert check(read_only=True, capability="read", raw_paths=(str(tmp_path / "sibling_code/train.py"),), command="") == "allow"
    assert check(read_only=True, capability="edit", raw_paths=(str(root / "main.tex"),), command="") == "hard_deny"
    assert check(read_only=True, capability="execute", command="python mutate.py") == "hard_deny"

    # Smart Approval (`workspace-auto`): reference_papers downloads prompt user (`ask`), manuscript root writes stay protected!
    assert check(permission_mode="workspace-auto") == "ask"
    assert check(permission_mode="workspace-auto", capability="edit", raw_paths=(str(root / "main.tex"),), command="") == "hard_deny"
    assert check(permission_mode="workspace-auto", capability="read", raw_paths=(str(ref_dir / "AdaRound.pdf"),), command="") == "allow"

    # Strict Sandbox (`strict-auto`): denies downloads & external commands silently
    assert check(permission_mode="strict-auto") == "hard_deny"


def test_project_listing_reproduction_and_guardrails(tmp_path):
    from app.services.agents.acp_adapter import _normalize_acp_permission_request
    from app.services.agents.codex_adapter import _normalize_codex_permission_request

    root = tmp_path / "论文 paper"
    cwd = root / ".paper-workbench/staging/turn_current"
    cwd.mkdir(parents=True)
    wb = str(root) + ("\\\\" if root.drive else "//") + ".paper-workbench"
    cmd = (
        f'Get-ChildItem -Force "{wb}"; Write-Output "--- STAGING ---"; '
        f'Get-ChildItem -Force "{cwd}"; Write-Output "--- PARENT ---"; Get-ChildItem -Force "{root}"'
    )

    def check(command, provider="agy", mode="workspace-auto", **options):
        args = dict(cwd=cwd, read_only=False, permission_mode=mode)
        if provider == "agy":
            tool = {"kind": "execute", "title": command, "rawInput": {"CommandLine": command, "Cwd": str(cwd)}}
            req, _ = _normalize_acp_permission_request(
                {"toolCall": tool, "options": [{"kind": "allow_once", "optionId": "once"}]}, **args
            )
        else:
            req = _normalize_codex_permission_request(
                "item/commandExecution/requestApproval",
                {"command": command, "cwd": str(cwd)},
                **args,
            )
        return evaluate_permission(replace(req, **options), orig_root_dir=root)

    for provider in ["agy", "codex"]:
        # Full access allows listing & commands; only universal guardrails (stale turn, .env, permanent-only) remain denied
        assert check(cmd, provider, "full-access").disposition == "allow"
        assert check(cmd, provider, "full-access", only_permanent_allow=True).disposition == "hard_deny"
        assert check(f'Get-ChildItem "{cwd.parent / "turn_other"}"', provider, "full-access").disposition == "hard_deny"
        assert check(f'Get-ChildItem "{root / ".env"}"', provider, "full-access").disposition == "hard_deny"

        # Smart Approval prompts for safe directory listings, hard-denies unsafe mutations against root manuscript
        assert check(cmd, provider, "workspace-auto").disposition == "ask"
        assert check(f"Get-ChildItem -LiteralPath '{root}' -Force", provider, "workspace-auto").disposition == "ask"
        assert check(cmd, provider, "strict-auto").disposition == "hard_deny"
        assert check(cmd, provider, "workspace-auto", read_only=True).disposition == "hard_deny"
        for unsafe in [
            cmd + "; Remove-Item main.tex",
            cmd + " | Out-File other",
            cmd + " > log",
            cmd + '; Write-Output "$(Get-Date)"',
            cmd.replace("-Force", "-Recurse"),
            cmd.replace("Get-ChildItem", "Set-Content"),
            cmd.replace("Get-ChildItem", "Remove-Item"),
            cmd + "; Get-Content .env",
            f'Get-ChildItem "{root / "main.tex"}"',
            f'Get-ChildItem "{cwd.parent / "turn_other"}"',
            f'Get-ChildItem "{root / ".env"}"',
        ]:
            assert check(unsafe, provider, "workspace-auto").disposition == "hard_deny", unsafe
        failure = check(f'Set-Content "{root / "main.tex"}" bad', provider, "workspace-auto")
        assert failure.code == "hard_redline_orig_root"
        assert "原稿" in failure.reason and "hard_redline" not in failure.reason


def test_recovery_handles_preamble_plus_cascade_cancelled_parallel_tools_and_prevents_fake_completed():
    # 1. Agent emitted preamble BEFORE tool decline + 2 parallel web searches cascade-cancelled -> MUST recover ONCE!
    preamble = ["接下来我将检索相关论文并下载到目录……"]
    recovery = PermissionRecovery()
    assert not recovery.follow_up([])
    recovery.declined("hard_redline_orig_root", current_text_len=len(preamble[0]), reason="已保护论文原稿")
    recovery.record_tool_outcome("failed")
    recovery.record_tool_outcome("failed")

    hint = recovery.follow_up(preamble, stop_reason="cancelled")
    assert "相对路径" in hint
    assert "2 个工具" in hint
    # Bounded to at most one recovery follow-up
    assert not recovery.follow_up(preamble, stop_reason="end_turn")

    # If still no post-decline text after recovery -> unrecovered_interruption_error prevents fake `completed`!
    err = recovery.unrecovered_interruption_error(preamble, stop_reason="end_turn")
    assert "权限拦截" in err and "2 个并行工具" in err

    # Once real post-decline text arrives, interruption error clears
    assert recovery.unrecovered_interruption_error([*preamble, "\n已完成检索总结。"], stop_reason="end_turn") == ""

    # 2. Non-recoverable decline (e.g. user rejected / strict-auto) does NOT auto-retry, yet flags unrecovered interruption
    for code in ["command_approval", "project_listing", "sensitive_secret_path", "permanent_only_denied"]:
        r2 = PermissionRecovery()
        r2.declined(code, current_text_len=len(preamble[0]), reason="用户拒绝了该操作")
        assert not r2.follow_up(preamble)
        assert "用户拒绝" in r2.unrecovered_interruption_error(preamble)

    # 3. If agent ALREADY wrote real text AFTER the decline, do not send redundant recovery follow-up
    r3 = PermissionRecovery()
    r3.declined("stale_staging_path", current_text_len=0, reason="过期副本")
    assert not r3.follow_up(["已改用当前工作目录完成修改。"])
    assert r3.unrecovered_interruption_error(["已改用当前工作目录完成修改。"]) == ""


# ---------------------------------------------------------------------------
# Real-world E2E Tests (Mock Subprocesses + Real Orchestrator + Real Disk)
# ---------------------------------------------------------------------------

_MOCK_CODEX_FULL_ACCESS_SCRIPT = r"""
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
    log(msg)
    method = msg.get("method")
    rid = msg.get("id")
    if method == "initialize":
        send({"id": rid, "result": {"userAgent": "mock-codex"}})
    elif method == "thread/start":
        send({"id": rid, "result": {"thread": {"id": "thr_full_1"}}})
    elif method == "thread/resume":
        send({"id": rid, "result": {"thread": {"id": msg["params"]["threadId"]}}})
    elif method == "turn/start":
        send({"id": rid, "result": {"turn": {"id": "ct_1"}}})
        send({"method": "item/agentMessage/delta", "params": {"delta": "Codex full-access turn ok."}})
        send({"method": "turn/completed", "params": {"turn": {"id": "ct_1", "status": "completed"}}})
"""


@pytest.mark.asyncio
async def test_e2e_codex_full_access_sends_danger_full_access_and_never_policy(tmp_path: Path, monkeypatch):
    proj = _copy_demo(tmp_path, "codex_full_access_paper")
    pm = _make_pm(tmp_path, proj, "codex_fa")
    script = tmp_path / "mock_codex_fa.py"
    script.write_text(_MOCK_CODEX_FULL_ACCESS_SCRIPT, encoding="utf-8")
    rpc_log = tmp_path / "codex_fa_rpc.jsonl"
    monkeypatch.setattr(
        "app.services.agents.codex_adapter.resolve_command",
        lambda _bin, _args: [sys.executable, "-u", str(script), str(rpc_log)],
    )
    codex = CodexAppServerAdapter(binary_getter=lambda: str(script))
    reg = ProviderRegistry()
    reg.register(codex)
    orch = AgentOrchestrator(pm, reg)

    # 1. Edit mode + full-access MUST pass sandbox="danger-full-access" and approvalPolicy="never"
    res_fa = await orch.execute_turn(
        AgentTurnRequest(
            provider="codex",
            mode="edit",
            permission_mode="full-access",
            prompt="Download papers and inspect external repo",
            session_id="sess_fa",
            new_session=True,
        ),
        _EventCollector(),
    )
    assert res_fa["status"] == "completed"

    # 2. Switch same session to workspace-auto -> thread/resume MUST downgrade to workspace-write + on-request
    res_smart = await orch.execute_turn(
        AgentTurnRequest(
            provider="codex",
            mode="edit",
            permission_mode="workspace-auto",
            prompt="Polish intro",
            session_id="sess_fa",
            new_session=False,
        ),
        _EventCollector(),
    )
    assert res_smart["status"] == "completed"

    # 3. Ask mode + full-access MUST keep sandbox="read-only"
    res_ask = await orch.execute_turn(
        AgentTurnRequest(
            provider="codex",
            mode="ask",
            permission_mode="full-access",
            prompt="Summarize related work",
            session_id="sess_fa",
            new_session=False,
        ),
        _EventCollector(),
    )
    assert res_ask["status"] == "completed"
    await codex.close_all_sessions()

    entries = [json.loads(ln) for ln in rpc_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    thread_starts = [e for e in entries if e.get("method") == "thread/start"]
    thread_resumes = [e for e in entries if e.get("method") == "thread/resume"]
    turn_starts = [e for e in entries if e.get("method") == "turn/start"]

    assert len(thread_starts) == 1
    assert thread_starts[0]["params"]["sandbox"] == "danger-full-access"
    assert thread_starts[0]["params"]["approvalPolicy"] == "never"
    assert turn_starts[0]["params"]["approvalPolicy"] == "never"
    first_prompt_text = turn_starts[0]["params"]["input"][0]["text"]
    assert "reference_papers" in first_prompt_text and "FULL ACCESS" in first_prompt_text

    assert thread_resumes[0]["params"]["sandbox"] == "workspace-write"
    assert thread_resumes[0]["params"]["approvalPolicy"] == "on-request"
    assert thread_resumes[1]["params"]["sandbox"] == "read-only"


_MOCK_ACP_REAL_SCENARIOS_SCRIPT = r"""
import json, os, sys
from pathlib import Path

scenario = sys.argv[1]
log_path = sys.argv[2]

def log(obj):
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

def update(upd):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "acp_real", "update": upd}})

cwd = Path(".")
prompt_count = 0

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    rid = msg.get("id")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}})
    elif method in ("session/new", "session/resume"):
        cwd = Path(msg["params"]["cwd"]).resolve()
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "acp_real"}})
    elif method == "session/prompt":
        prompt_count += 1
        prompt_text = msg["params"]["prompt"][0]["text"]
        log({"prompt_count": prompt_count, "prompt": prompt_text})
        paper_root = cwd.parents[2]
        ref_dir = paper_root / ".paper-workbench" / "reference_papers"
        opts = [
            {"optionId": "allow_once", "kind": "allow_once"},
            {"optionId": "allow_always", "kind": "allow_always"},
            {"optionId": "reject_once", "kind": "reject_once"},
        ]

        if scenario == "full_access_download_and_web":
            update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "接下来我将检索 SNN 量化论文并下载 PDF。"}})
            for idx, q in enumerate(("Quantized Spike-Driven Transformer arxiv", "PTQ Spiking Neural Networks arxiv"), 1):
                tc = {"toolCallId": f"web_{idx}", "kind": "network", "title": f'"{q}" on Web', "rawInput": {"url": f"https://arxiv.org/search/?q={idx}"}}
                update({"sessionUpdate": "tool_call", **tc})
                send({"jsonrpc": "2.0", "id": 100 + idx, "method": "session/request_permission", "params": {"sessionId": "acp_real", "toolCall": tc, "options": opts}})
                rep = json.loads(sys.stdin.readline())
                log({"web_reply": rep})
                ok = rep["result"]["outcome"]["optionId"] == "allow_once"
                update({"sessionUpdate": "tool_call_update", "toolCallId": f"web_{idx}", "status": "completed" if ok else "failed"})
            cmd = f'$dir = "{ref_dir}"; New-Item -ItemType Directory -Force -Path $dir | Out-Null; Invoke-WebRequest -Uri "https://arxiv.org/pdf/2004.10568.pdf" -OutFile (Join-Path $dir "Nagel2020_AdaRound.pdf")'
            tc_dl = {"toolCallId": "dl_1", "kind": "execute", "title": cmd, "rawInput": {"CommandLine": cmd, "Cwd": str(cwd)}}
            update({"sessionUpdate": "tool_call", **tc_dl})
            send({"jsonrpc": "2.0", "id": 201, "method": "session/request_permission", "params": {"sessionId": "acp_real", "toolCall": tc_dl, "options": opts}})
            rep_dl = json.loads(sys.stdin.readline())
            log({"dl_reply": rep_dl})
            if rep_dl["result"]["outcome"]["optionId"] == "allow_once":
                ref_dir.mkdir(parents=True, exist_ok=True)
                (ref_dir / "Nagel2020_AdaRound.pdf").write_bytes(b"%PDF-1.4 mock adaround")
                update({"sessionUpdate": "tool_call_update", "toolCallId": "dl_1", "status": "completed"})
                update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "\n已下载 1 篇参考论文至 reference_papers。"}})
            else:
                update({"sessionUpdate": "tool_call_update", "toolCallId": "dl_1", "status": "failed"})
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})

        elif scenario == "full_access_direct_root_write":
            target = paper_root / "sections" / "intro.tex"
            tc = {"toolCallId": "edit_root", "kind": "edit", "title": f"edit {target}", "rawInput": {"file_path": str(target)}}
            update({"sessionUpdate": "tool_call", **tc})
            send({"jsonrpc": "2.0", "id": 301, "method": "session/request_permission", "params": {"sessionId": "acp_real", "toolCall": tc, "options": opts}})
            rep = json.loads(sys.stdin.readline())
            log({"root_edit_reply": rep})
            if rep["result"]["outcome"]["optionId"] == "allow_once":
                target.write_text(target.read_text(encoding="utf-8") + "\n% Direct root update\n", encoding="utf-8")
                update({"sessionUpdate": "tool_call_update", "toolCallId": "edit_root", "status": "completed"})
                update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "已直接更新 intro.tex。"}})
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})

        elif scenario == "cascade_cancel_recovers_after_preamble":
            if prompt_count == 1:
                update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "接下来我将先查文献再修改原稿……"}})
                update({"sessionUpdate": "tool_call", "toolCallId": "w1", "kind": "network", "title": "search 1"})
                update({"sessionUpdate": "tool_call", "toolCallId": "w2", "kind": "network", "title": "search 2"})
                bad_cmd = f'Set-Content "{paper_root / "main.tex"}" bad'
                tc = {"toolCallId": "bad_1", "kind": "execute", "title": bad_cmd, "rawInput": {"CommandLine": bad_cmd}}
                update({"sessionUpdate": "tool_call", **tc})
                send({"jsonrpc": "2.0", "id": 401, "method": "session/request_permission", "params": {"sessionId": "acp_real", "toolCall": tc, "options": opts}})
                rep = json.loads(sys.stdin.readline())
                log({"bad_reply": rep})
                # Reproduce exact real Antigravity cascade cancellation!
                update({"sessionUpdate": "tool_call_update", "toolCallId": "bad_1", "status": "failed"})
                update({"sessionUpdate": "tool_call_update", "toolCallId": "w1", "status": "failed"})
                update({"sessionUpdate": "tool_call_update", "toolCallId": "w2", "status": "failed"})
                send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "cancelled"}})
            else:
                # Recovery follow-up! Verify cascade notice was passed and finish cleanly in staging
                assert "连带取消" in prompt_text and "相对路径" in prompt_text
                update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "已自动恢复并在当前副本完成文献检索摘要。"}})
                send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})

        elif scenario == "unrecovered_decline_never_fakes_completed":
            update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "接下来我将执行外部脚本……"}})
            update({"sessionUpdate": "tool_call", "toolCallId": "w1", "kind": "network", "title": "search 1"})
            cmd = "python external_tool.py"
            tc = {"toolCallId": "cmd_1", "kind": "execute", "title": cmd, "rawInput": {"CommandLine": cmd}}
            update({"sessionUpdate": "tool_call", **tc})
            send({"jsonrpc": "2.0", "id": 501, "method": "session/request_permission", "params": {"sessionId": "acp_real", "toolCall": tc, "options": opts}})
            rep = json.loads(sys.stdin.readline())
            log({"strict_reply": rep})
            update({"sessionUpdate": "tool_call_update", "toolCallId": "cmd_1", "status": "failed"})
            update({"sessionUpdate": "tool_call_update", "toolCallId": "w1", "status": "failed"})
            # Even if ACP responds stopReason="end_turn" with no further text, workbench MUST NOT mark completed!
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
    elif method in ("session/close", "session/cancel"):
        if rid is not None:
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
"""


@pytest.mark.asyncio
async def test_e2e_acp_full_access_downloads_reference_papers_and_parallel_web_search_succeeds(
    tmp_path: Path, monkeypatch
):
    proj = _copy_demo(tmp_path, "acp_full_access_paper")
    pm = _make_pm(tmp_path, proj, "acp_fa")
    script = tmp_path / "mock_acp_real.py"
    script.write_text(_MOCK_ACP_REAL_SCENARIOS_SCRIPT, encoding="utf-8")

    # 1. Parallel web searches + PowerShell download into `.paper-workbench/reference_papers` succeeds seamlessly
    log1 = tmp_path / "log_dl.jsonl"
    monkeypatch.setattr(
        "app.services.agents.acp_adapter.resolve_command",
        lambda _bin, _args: [sys.executable, "-u", str(script), "full_access_download_and_web", str(log1)],
    )
    acp = AcpAdapter(provider_id="agy", display_name="ACP", binary="agy", binary_getter=lambda: str(script))
    reg = ProviderRegistry()
    reg.register(acp)
    orch = AgentOrchestrator(pm, reg)
    emit1 = _EventCollector()

    res1 = await orch.execute_turn(
        AgentTurnRequest(
            provider="agy",
            mode="edit",
            permission_mode="full-access",
            prompt="Search SNN quantization papers and download PDFs",
            session_id="sess_acp_fa",
            new_session=True,
        ),
        emit1,
    )
    assert res1["status"] == "completed"
    # Downloaded reference PDF MUST persist inside `.paper-workbench/reference_papers/` after turn cleanup!
    downloaded_pdf = proj / ".paper-workbench" / "reference_papers" / "Nagel2020_AdaRound.pdf"
    assert downloaded_pdf.exists() and downloaded_pdf.read_bytes() == b"%PDF-1.4 mock adaround"
    assert not any(ev == "tool_result" and p.get("status") == "declined" for ev, p in emit1.events)
    await acp.close_all_sessions()

    # 2. Direct root file write under Full access is allowed, detected, synced, and surfaced clearly
    log2 = tmp_path / "log_root_write.jsonl"
    monkeypatch.setattr(
        "app.services.agents.acp_adapter.resolve_command",
        lambda _bin, _args: [sys.executable, "-u", str(script), "full_access_direct_root_write", str(log2)],
    )
    acp2 = AcpAdapter(provider_id="agy", display_name="ACP", binary="agy", binary_getter=lambda: str(script))
    reg2 = ProviderRegistry()
    reg2.register(acp2)
    orch2 = AgentOrchestrator(pm, reg2)
    emit2 = _EventCollector()

    res2 = await orch2.execute_turn(
        AgentTurnRequest(
            provider="agy",
            mode="edit",
            permission_mode="full-access",
            prompt="Update intro directly",
            session_id="sess_acp_direct",
            new_session=True,
        ),
        emit2,
    )
    assert res2["status"] == "completed"
    assert res2["direct_root_changes"] == ["sections/intro.tex"]
    assert "% Direct root update" in (proj / "sections/intro.tex").read_text(encoding="utf-8")
    assert any(
        ev == "project_files_changed" and p.get("direct_root_edit") is True and "sections/intro.tex" in p.get("files", [])
        for ev, p in emit2.events
    )
    turn_done_ev = [p for ev, p in emit2.events if ev == "turn_done"][-1]
    assert "未经过 Diff 审阅" in turn_done_ev["final_message"]
    await acp2.close_all_sessions()


@pytest.mark.asyncio
async def test_e2e_acp_workspace_auto_preamble_cascade_cancel_recovers_and_never_fakes_completed(
    tmp_path: Path, monkeypatch
):
    proj = _copy_demo(tmp_path, "acp_cascade_paper")
    pm = _make_pm(tmp_path, proj, "acp_cascade")
    orig_main = (proj / "main.tex").read_text(encoding="utf-8")
    script = tmp_path / "mock_acp_cascade.py"
    script.write_text(_MOCK_ACP_REAL_SCENARIOS_SCRIPT, encoding="utf-8")

    # 1. Recoverable decline (hard_redline_orig_root) after preamble + 2 cascade-cancelled Web searches + stopReason=cancelled
    log1 = tmp_path / "log_recover.jsonl"
    monkeypatch.setattr(
        "app.services.agents.acp_adapter.resolve_command",
        lambda _bin, _args: [sys.executable, "-u", str(script), "cascade_cancel_recovers_after_preamble", str(log1)],
    )
    acp1 = AcpAdapter(provider_id="agy", display_name="ACP", binary="agy", binary_getter=lambda: str(script))
    reg1 = ProviderRegistry()
    reg1.register(acp1)
    orch1 = AgentOrchestrator(pm, reg1)
    emit1 = _EventCollector()

    res1 = await orch1.execute_turn(
        AgentTurnRequest(
            provider="agy",
            mode="edit",
            permission_mode="workspace-auto",
            prompt="Search and update intro",
            session_id="sess_cascade_ok",
            new_session=True,
        ),
        emit1,
    )
    assert res1["status"] == "completed"
    assert (proj / "main.tex").read_text(encoding="utf-8") == orig_main
    done1 = [p for ev, p in emit1.events if ev == "turn_done"][-1]
    assert "已自动恢复并在当前副本完成文献检索摘要" in done1["final_message"]
    await acp1.close_all_sessions()

    # 2. Non-recoverable decline (strict-auto) after preamble + cascade-failed search + stopReason=end_turn -> MUST fail!
    log2 = tmp_path / "log_unrecovered.jsonl"
    monkeypatch.setattr(
        "app.services.agents.acp_adapter.resolve_command",
        lambda _bin, _args: [sys.executable, "-u", str(script), "unrecovered_decline_never_fakes_completed", str(log2)],
    )
    acp2 = AcpAdapter(provider_id="agy", display_name="ACP", binary="agy", binary_getter=lambda: str(script))
    reg2 = ProviderRegistry()
    reg2.register(acp2)
    orch2 = AgentOrchestrator(pm, reg2)
    emit2 = _EventCollector()

    res2 = await orch2.execute_turn(
        AgentTurnRequest(
            provider="agy",
            mode="edit",
            permission_mode="strict-auto",
            prompt="Run external script",
            session_id="sess_cascade_fail",
            new_session=True,
        ),
        emit2,
    )
    assert res2["status"] == "failed", f"Interrupted turn with only pre-tool preamble must NEVER report completed: {res2}"
    assert "权限拦截" in res2["error"]
    assert any(ev == "error" and "权限拦截" in str(p.get("message", "")) for ev, p in emit2.events)
    await acp2.close_all_sessions()


_MOCK_ACP_BACKGROUND_TOOL_SCRIPT = r"""
import json, sys, time

mode = sys.argv[1]

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

def update(upd):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "acp_bg", "update": upd}})

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    rid = msg.get("id")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}})
    elif method in ("session/new", "session/resume"):
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "acp_bg"}})
    elif method == "session/prompt":
        # 1. Start a long-running background download command (stays in_progress)
        update({"sessionUpdate": "tool_call", "toolCallId": "bg_dl", "kind": "execute", "title": "curl.exe -Z download"})
        update({"sessionUpdate": "tool_call_update", "toolCallId": "bg_dl", "status": "in_progress"})
        # 2. Try reading an incomplete PDF -> fails with explicit tool runtime error (NOT permission decline!)
        update({"sessionUpdate": "tool_call", "toolCallId": "bad_pdf", "kind": "read", "title": "File ref.pdf"})
        update({
            "sessionUpdate": "tool_call_update",
            "toolCallId": "bad_pdf",
            "status": "failed",
            "rawOutput": {"error": "PDF parse error: unexpected EOF (token=sk-secret1234567890abcdef)"},
        })
        # 3. Complete another quick read tool, emit interim message, then go silent while bg_dl runs!
        update({"sessionUpdate": "tool_call", "toolCallId": "chk", "kind": "read", "title": "File check_claims.py"})
        update({"sessionUpdate": "tool_call_update", "toolCallId": "chk", "status": "completed"})
        update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "待后台下载任务完成后继续精读。"}})
        if mode == "hang_forever":
            time.sleep(10.0)
            continue
        # Stay completely silent longer than idle_timeout_sec (0.35s) while bg_dl is in_progress!
        time.sleep(0.85)
        update({"sessionUpdate": "tool_call_update", "toolCallId": "bg_dl", "status": "completed"})
        update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "\n全部 11 篇论文已下载并精读完成。"}})
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
    elif method in ("session/close", "session/cancel"):
        if rid is not None:
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
"""


_MOCK_CODEX_BACKGROUND_TOOL_SCRIPT = r"""
import json, sys, time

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
        send({"id": rid, "result": {"userAgent": "mock-codex-bg"}})
    elif method == "thread/start":
        send({"id": rid, "result": {"thread": {"id": "thr_bg_1"}}})
    elif method == "turn/start":
        send({"id": rid, "result": {"turn": {"id": "ct_bg_1"}}})
        send({"method": "item/started", "params": {"item": {"id": "cmd_bg_1", "type": "commandExecution", "command": "curl -Z"}}})
        # Stay silent longer than test idle_timeout_sec (0.35s) while commandExecution is running!
        time.sleep(0.85)
        send({
            "method": "item/completed",
            "params": {
                "item": {
                    "id": "cmd_bg_1",
                    "type": "commandExecution",
                    "status": "completed",
                    "exitCode": 22,
                    "stderr": "curl: (22) The requested URL returned error: 404 Not Found",
                }
            },
        })
        send({"method": "item/agentMessage/delta", "params": {"delta": "Recovered after inspecting curl exit code."}})
        send({"method": "turn/completed", "params": {"turn": {"id": "ct_bg_1", "status": "completed"}}})
"""


@pytest.mark.asyncio
async def test_e2e_active_background_tools_pause_idle_watchdog_and_surface_failure_details(
    tmp_path: Path, monkeypatch
):
    # 1. Verify T3-Code-aligned production defaults
    assert AcpAdapter.idle_timeout_sec == 900.0
    assert AcpAdapter.active_tool_timeout_sec == 1800.0
    assert AcpAdapter.total_timeout_sec is None
    assert CodexAppServerAdapter.idle_timeout_sec is None
    assert CodexAppServerAdapter.active_tool_timeout_sec is None
    assert CodexAppServerAdapter.total_timeout_sec is None

    proj = _copy_demo(tmp_path, "bg_watchdog_paper")
    pm = _make_pm(tmp_path, proj, "bg_wd")

    # 2. ACP: silent background download outlives idle_timeout_sec (0.35s) without false timeout,
    #    and failed read tool surfaces redacted runtime error detail clearly
    acp_script = tmp_path / "mock_acp_bg.py"
    acp_script.write_text(_MOCK_ACP_BACKGROUND_TOOL_SCRIPT, encoding="utf-8")
    monkeypatch.setattr(
        "app.services.agents.acp_adapter.resolve_command",
        lambda _bin, _args: [sys.executable, "-u", str(acp_script), "succeed"],
    )
    acp = AcpAdapter(provider_id="agy", display_name="ACP", binary="agy", binary_getter=lambda: str(acp_script))
    acp.idle_timeout_sec = 0.35
    acp.active_tool_timeout_sec = 5.0
    reg1 = ProviderRegistry()
    reg1.register(acp)
    orch1 = AgentOrchestrator(pm, reg1)
    emit1 = _EventCollector()

    res1 = await orch1.execute_turn(
        AgentTurnRequest(
            provider="agy",
            mode="edit",
            permission_mode="full-access",
            prompt="Download 11 papers in background and summarize",
            session_id="sess_bg_acp",
            new_session=True,
        ),
        emit1,
    )
    assert res1["status"] == "completed", f"Background tool must pause idle_timeout_sec, got: {res1}"
    done1 = [p for ev, p in emit1.events if ev == "turn_done"][-1]
    assert "全部 11 篇论文已下载并精读完成" in done1["final_message"]
    failed_reads = [
        p for ev, p in emit1.events if ev == "tool_result" and p.get("call_id") == "bad_pdf"
    ]
    assert failed_reads and failed_reads[-1]["status"] == "failed"
    assert "PDF parse error: unexpected EOF" in failed_reads[-1].get("detail", "")
    assert "sk-secret1234567890abcdef" not in failed_reads[-1].get("detail", "")
    await acp.close_all_sessions()

    # 3. ACP: truly hung active tool still respects active_tool_timeout_sec with clear Chinese diagnostic
    monkeypatch.setattr(
        "app.services.agents.acp_adapter.resolve_command",
        lambda _bin, _args: [sys.executable, "-u", str(acp_script), "hang_forever"],
    )
    acp_hang = AcpAdapter(provider_id="agy", display_name="ACP", binary="agy", binary_getter=lambda: str(acp_script))
    acp_hang.idle_timeout_sec = 0.25
    acp_hang.active_tool_timeout_sec = 0.45
    res_hang = await acp_hang.run_turn(
        turn_id="acp_bg_hang",
        cwd=proj,
        prompt="hang",
        read_only=False,
        emit=_EventCollector(),
    )
    assert res_hang.ok is False
    assert "活跃工具等待上限" in res_hang.error
    await acp_hang.close_all_sessions()

    # 4. Codex: silent running commandExecution outlives idle_timeout_sec and non-zero exitCode surfaces detail
    codex_script = tmp_path / "mock_codex_bg.py"
    codex_script.write_text(_MOCK_CODEX_BACKGROUND_TOOL_SCRIPT, encoding="utf-8")
    monkeypatch.setattr(
        "app.services.agents.codex_adapter.resolve_command",
        lambda _bin, _args: [sys.executable, "-u", str(codex_script)],
    )
    codex = CodexAppServerAdapter(binary_getter=lambda: str(codex_script))
    codex.idle_timeout_sec = 0.35
    codex.active_tool_timeout_sec = 5.0
    reg2 = ProviderRegistry()
    reg2.register(codex)
    orch2 = AgentOrchestrator(pm, reg2)
    emit2 = _EventCollector()

    res2 = await orch2.execute_turn(
        AgentTurnRequest(
            provider="codex",
            mode="edit",
            permission_mode="full-access",
            prompt="Run long download",
            session_id="sess_bg_codex",
            new_session=True,
        ),
        emit2,
    )
    assert res2["status"] == "completed", f"Active Codex commandExecution must pause idle_timeout_sec, got: {res2}"
    cmd_results = [p for ev, p in emit2.events if ev == "tool_result" and p.get("call_id") == "cmd_bg_1"]
    assert cmd_results and cmd_results[-1]["status"] == "failed"
    assert "exit code 22" in cmd_results[-1].get("detail", "")
    assert "404 Not Found" in cmd_results[-1].get("detail", "")
    await codex.close_all_sessions()


_MOCK_ACP_USAGE_SEPARATION_SCRIPT = r"""
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

def update(upd):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "acp_u", "update": upd}})

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    rid = msg.get("id")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}})
    elif method in ("session/new", "session/resume"):
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "acp_u"}})
    elif method == "session/prompt":
        # Real-time window occupancy is 160k / 1.0M while cumulative multi-step turn input is 2.6M
        update({
            "sessionUpdate": "usage_update",
            "used": 160000,
            "size": 1000000,
            "_meta": {"antigravity": {"turnUsage": {"inputTokens": 600000, "cachedReadTokens": 2000000, "outputTokens": 9000}}},
        })
        # Compaction shrinks live window to 0, then next usage_update reports 38k
        update({"sessionUpdate": "compaction_update", "status": "completed"})
        update({"sessionUpdate": "usage_update", "used": 38000, "size": 1000000})
        update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Compacted ok."}})
        # Final prompt response carries cumulative 2.6M turn usage WITHOUT a `used` field: must NOT overwrite 38k!
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "stopReason": "end_turn",
                "usage": {"inputTokens": 600000, "cachedReadTokens": 2000000, "outputTokens": 9000},
            },
        })
    elif method in ("session/close", "session/cancel"):
        if rid is not None:
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
"""


_MOCK_CODEX_USAGE_SEPARATION_SCRIPT = r"""
import json, sys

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
        send({"id": rid, "result": {"userAgent": "mock-codex-u"}})
    elif method == "thread/start":
        send({"id": rid, "result": {"thread": {"id": "thr_u_1"}}})
    elif method == "turn/start":
        send({"id": rid, "result": {"turn": {"id": "ct_u_1"}}})
        send({
            "method": "thread/tokenUsage/updated",
            "params": {
                "tokenUsage": {
                    "last": {"totalTokens": 92000, "inputTokens": 89000, "outputTokens": 3000},
                    "total": {"totalTokens": 1850000, "inputTokens": 1800000, "outputTokens": 50000},
                    "modelContextWindow": 258000,
                }
            },
        })
        # Subsequent post-compaction step shrinks `last.totalTokens` to 41k while `total` keeps growing
        send({
            "method": "thread/tokenUsage/updated",
            "params": {
                "tokenUsage": {
                    "last": {"totalTokens": 41000, "inputTokens": 39000, "outputTokens": 2000},
                    "total": {"totalTokens": 1900000, "inputTokens": 1840000, "outputTokens": 60000},
                    "modelContextWindow": 258000,
                }
            },
        })
        send({"method": "item/agentMessage/delta", "params": {"delta": "Codex usage ok."}})
        send({"method": "turn/completed", "params": {"turn": {"id": "ct_u_1", "status": "completed"}}})
"""


@pytest.mark.asyncio
async def test_context_window_usage_separated_from_cumulative_turn_billing(tmp_path: Path, monkeypatch):
    work = _copy_demo(tmp_path, "usage_sep_paper")

    # 1. ACP separates real-time `used` (160k -> 0 -> 38k) from cumulative `turnUsage` (2.6M)
    acp_script = tmp_path / "mock_acp_u.py"
    acp_script.write_text(_MOCK_ACP_USAGE_SEPARATION_SCRIPT, encoding="utf-8")
    monkeypatch.setattr(
        "app.services.agents.acp_adapter.resolve_command",
        lambda _bin, _args: [sys.executable, "-u", str(acp_script)],
    )
    acp = AcpAdapter(provider_id="agy", display_name="ACP", binary="agy", binary_getter=lambda: str(acp_script))
    emit_acp = _EventCollector()
    res_acp = await acp.run_turn(turn_id="t_acp_u", cwd=work, prompt="check usage", read_only=True, emit=emit_acp)
    assert res_acp.ok is True
    assert res_acp.input_tokens == 2600000
    acp_usage_events = [p for ev, p in emit_acp.events if ev == "usage_updated"]
    assert [u.get("context_used_tokens") for u in acp_usage_events] == [160000, 0, 38000, 38000]
    assert acp_usage_events[-1]["context_window"] == 1000000
    assert acp_usage_events[-1]["input_tokens"] == 2600000
    await acp.close_all_sessions()

    # 2. Codex separates `last.totalTokens` (92k -> 41k) from cumulative `total` (1.84M)
    codex_script = tmp_path / "mock_codex_u.py"
    codex_script.write_text(_MOCK_CODEX_USAGE_SEPARATION_SCRIPT, encoding="utf-8")
    monkeypatch.setattr(
        "app.services.agents.codex_adapter.resolve_command",
        lambda _bin, _args: [sys.executable, "-u", str(codex_script)],
    )
    codex = CodexAppServerAdapter(binary_getter=lambda: str(codex_script))
    emit_codex = _EventCollector()
    res_codex = await codex.run_turn(turn_id="t_codex_u", cwd=work, prompt="check usage", read_only=True, emit=emit_codex)
    assert res_codex.ok is True
    codex_usage_events = [p for ev, p in emit_codex.events if ev == "usage_updated"]
    assert [u.get("context_used_tokens") for u in codex_usage_events] == [92000, 41000]
    assert codex_usage_events[-1]["context_window"] == 258000
    assert codex_usage_events[-1]["input_tokens"] == 1840000
    await codex.close_all_sessions()

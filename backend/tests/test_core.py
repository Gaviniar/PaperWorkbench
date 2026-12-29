"""Comprehensive backend verification tests covering parser, content cache, TeX/SyncTeX, staging, and MCP."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import DEFAULT_DEMO_DIR, ProjectConfig
from app.db import WorkbenchDB
from app.services.compiler import compile_latex_project
from app.services.latex_parser import (
    extract_preamble_macros,
    mask_latex_text,
    parse_project,
    restore_placeholders,
)
from app.services.process_utils import resolve_command
from app.services.staging import (
    accept_staging_changes,
    compile_staging,
    compute_staging_diffs,
    discard_staging,
    prepare_staging,
)
from app.services.synctex import SynctexIndex, forward_sync, reverse_sync, reverse_sync_region
from app.services.translator import compute_content_cache_key, match_glossary_terms


def test_preamble_macro_extraction_and_multifile_blocks():
    macros = extract_preamble_macros(DEFAULT_DEMO_DIR, "main.tex")
    assert macros["\\sysname"] == "\\textsc{PaperFlow}"
    assert macros["\\vect"] == "\\mathbf{#1}"
    assert macros["\\argmin"] == "\\operatorname{arg\\,min}"
    assert macros["\\E"] == "\\operatorname*{\\mathbb{E}}"

    blocks, _ = parse_project(DEFAULT_DEMO_DIR, "main.tex")
    files = {b.file for b in blocks}
    assert "main.tex" in files
    assert "sections/intro.tex" in files
    assert "sections/method.tex" in files
    assert any(b.kind == "equation" and "\\argmin" in (b.math_content or "") for b in blocks)
    assert any(b.kind == "table" and b.translatable for b in blocks)


def test_tolerant_placeholder_restore_and_integrity_check():
    macros = {"\\sysname": "\\textsc{PaperFlow}"}
    sk, ph, h1 = mask_latex_text(
        "Our \\sysname{} updates $\\vect{x}_i \\in \\Rset^d$ cleanly~\\cite{knuth1984tex} in Section~\\ref{sec:method}.",
        macros,
    )
    assert "[M1]" in sk and "[C1]" in sk and "[R1]" in sk and "[K1]" in sk

    # Changing formula subscript or citation key MUST keep skeleton hash identical (0-token cache hit!)
    sk2, _, h2 = mask_latex_text(
        "Our \\sysname{} updates $\\vect{y}_j \\in \\Rset^k$ cleanly~\\cite{vaswani2017attention} in Section~\\ref{sec:intro}.",
        macros,
    )
    assert sk == sk2
    assert h1 == h2

    # Full-width brackets, spaces, Chinese brackets, lowercase tolerance
    restored = restore_placeholders("我们的 【 k 1 】 在 ［ M 1 ］ 上表现出色［c1］，见第 [ r 1 ] 节。", ph)
    assert restored.integrity_ok is True
    assert restored.missing == []
    assert restored.unexpected == []
    assert len([s for s in restored.segments if s.kind == "math"]) == 1

    # Missing & unexpected placeholder detection
    bad = restore_placeholders("我们的 [K1] 漏掉了公式，还编造了 [M9]。", ph)
    assert bad.integrity_ok is False
    assert "[M1]" in bad.missing
    assert "[M9]" in bad.unexpected


def test_pure_content_addressed_cache_and_glossary_invalidation(tmp_path: Path):
    db = WorkbenchDB(tmp_path / "cache.db")
    # Verify schema has no block_id or file_path column in translation_cache
    with db.connect() as conn:
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(translation_cache)").fetchall()]
    assert "block_id" not in cols
    assert "file_path" not in cols

    db.upsert_glossary_term("staging workspace", "隔离暂存区", locked=True)
    gloss = db.list_glossary()
    text = "We isolate edits inside a staging workspace before write-back."
    matched = match_glossary_terms(text, gloss)
    assert len(matched) == 1

    ck = compute_content_cache_key("hash_abc", matched, "deepseek-chat")
    db.put_translation(
        cache_key=ck,
        skeleton_hash="hash_abc",
        source_skeleton=text,
        translated_skeleton="我们在写回前于隔离暂存区内隔离修改。",
        matched_terms=["staging workspace"],
        integrity_ok=True,
        model_id="deepseek-chat",
    )
    assert db.get_translation(ck) is not None

    # Updating glossary term invalidates matching cache entry cleanly
    inv = db.invalidate_cache_by_term("staging workspace")
    assert inv == 1
    assert db.get_translation(ck) is None


@pytest.mark.asyncio
async def test_live_tex_compile_synctex_and_staging_isolation(tmp_path: Path):
    # Copy demo paper cleanly (ignoring any local .paper-workbench state)
    proj = tmp_path / "paper"
    shutil.copytree(DEFAULT_DEMO_DIR, proj, ignore=shutil.ignore_patterns(".paper-workbench"))
    cfg = ProjectConfig.load(proj)

    # 1. Compile with -outdir + TEXINPUTS/BIBINPUTS/BSTINPUTS
    res = await compile_latex_project(
        work_dir=cfg.root_dir,
        main_tex=cfg.main_tex,
        build_dir=cfg.build_dir,
        compiler="auto",
    )
    assert res.ok, f"Compile failed: {res.summary_text}"
    assert res.page_count >= 1
    assert cfg.pdf_path.exists()
    assert cfg.synctex_path.exists()

    # 2. Verify .synctex.gz header Input: mapping & forward/reverse SyncTeX with precision classification
    idx = SynctexIndex(cfg.root_dir)
    idx.load(cfg.synctex_path)
    assert any("intro.tex" in k for k in idx.rel_to_raw)

    fwd = await forward_sync(
        root_dir=cfg.root_dir,
        build_dir=cfg.build_dir,
        pdf_path=cfg.pdf_path,
        synctex_index=idx,
        rel_file="sections/intro.tex",
        line=4,
    )
    assert fwd.found and len(fwd.boxes) >= 1

    blocks, _ = parse_project(cfg.root_dir, cfg.main_tex)
    block_dicts = [
        {"block_id": b.block_id, "file": b.file, "kind": b.kind, "start_line": b.start_line, "end_line": b.end_line}
        for b in blocks
    ]
    box = fwd.boxes[0]
    rev = await reverse_sync(
        root_dir=cfg.root_dir,
        build_dir=cfg.build_dir,
        pdf_path=cfg.pdf_path,
        synctex_index=idx,
        page=box.page,
        x=box.left + 8.0,
        y=box.top + box.height / 2.0,
        selected_text="Modern research writing requires frequent iteration",
        blocks=block_dicts,
    )
    assert rev.found
    assert rev.file == "sections/intro.tex"
    assert rev.confidence in ("exact", "block")
    assert rev.confidence_score > 0

    # Equation environment reverse-sync must snap to full equation block with confidence == "block"
    eq_blk = next(b for b in blocks if b.kind == "equation")
    fwd_eq = await forward_sync(
        root_dir=cfg.root_dir,
        build_dir=cfg.build_dir,
        pdf_path=cfg.pdf_path,
        synctex_index=idx,
        rel_file=eq_blk.file,
        line=eq_blk.start_line + 1,
    )
    if fwd_eq.found and fwd_eq.boxes:
        eq_box = fwd_eq.boxes[0]
        rev_eq = await reverse_sync(
            root_dir=cfg.root_dir,
            build_dir=cfg.build_dir,
            pdf_path=cfg.pdf_path,
            synctex_index=idx,
            page=eq_box.page,
            x=eq_box.left + 8.0,
            y=eq_box.top + eq_box.height / 2.0,
            selected_text="argmin",
            blocks=block_dicts,
        )
        assert rev_eq.found
        if rev_eq.block_id == eq_blk.block_id:
            assert rev_eq.confidence == "block"
            assert rev_eq.start_line == eq_blk.start_line
            assert rev_eq.end_line == eq_blk.end_line

        # Region box reverse-sync over the equation area must snap to the equation block
        reg_eq = await reverse_sync_region(
            root_dir=cfg.root_dir,
            build_dir=cfg.build_dir,
            pdf_path=cfg.pdf_path,
            synctex_index=idx,
            page=eq_box.page,
            left=eq_box.left,
            top=eq_box.top,
            width=max(40.0, eq_box.width),
            height=max(20.0, eq_box.height),
            blocks=block_dicts,
        )
        assert reg_eq.found
        assert reg_eq.confidence == "block"
        assert len(reg_eq.pdf_boxes) == 1

    # 3. Verify text-only staging skips binary figures yet compiles via TEXINPUTS fallback
    fig_dir = proj / "figures"
    fig_dir.mkdir(exist_ok=True)
    # Write a real minimal 1x1 PNG binary asset
    png_1x1 = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00"
        b"\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    (fig_dir / "sample.png").write_bytes(png_1x1)

    orig_main = (proj / "main.tex").read_text(encoding="utf-8")
    orig_intro = (proj / "sections/intro.tex").read_text(encoding="utf-8")
    staging_dir, baseline = prepare_staging(cfg.root_dir, cfg.staging_root, "turn_test_1")

    # Binary figures MUST NOT be copied into staging!
    assert not (staging_dir / "figures" / "sample.png").exists()

    # Reference the binary figure inside staged TeX -> must still compile via orig_root_dir TEXINPUTS!
    (staging_dir / "main.tex").write_text(
        orig_main.replace("\\usepackage{booktabs}", "\\usepackage{booktabs}\n\\usepackage{graphicx}"),
        encoding="utf-8",
    )
    staged_intro = staging_dir / "sections/intro.tex"
    staged_intro.write_text(
        orig_intro.replace("Modern research writing", "Contemporary scholarly writing")
        + "\n\n\\includegraphics[width=1cm]{figures/sample.png}\n",
        encoding="utf-8",
    )

    # Real file must remain untouched!
    assert (proj / "sections/intro.tex").read_text(encoding="utf-8") == orig_intro

    st_comp = await compile_staging(staging_dir, cfg.main_tex, cfg.compiler, orig_root_dir=cfg.root_dir)
    assert st_comp.ok, f"Staging compile with orig figures via TEXINPUTS failed: {st_comp.summary_text}"

    diffs = compute_staging_diffs(cfg.root_dir, staging_dir, baseline)
    intro_diff = next(d for d in diffs if d.file == "sections/intro.tex")
    assert intro_diff.added_lines >= 1 and intro_diff.removed_lines >= 1

    # Accept with user manual tweak on right side of DiffEditor (only intro.tex)
    custom_text = orig_intro.replace("Modern research writing", "Rigorous academic writing")
    written, conflicts = accept_staging_changes(
        root_dir=cfg.root_dir,
        staging_dir=staging_dir,
        baseline_hashes=baseline,
        accepted_files=["sections/intro.tex"],
        file_overrides={"sections/intro.tex": custom_text},
    )
    assert conflicts == []
    assert written == ["sections/intro.tex"]
    assert not staging_dir.exists()
    assert "Rigorous academic writing" in (proj / "sections/intro.tex").read_text(encoding="utf-8")

    # Verify conflict detection if real file changed externally
    staging_dir2, baseline2 = prepare_staging(cfg.root_dir, cfg.staging_root, "turn_test_2")
    (staging_dir2 / "sections/intro.tex").write_text(custom_text + "\n% staged", encoding="utf-8")
    (proj / "sections/intro.tex").write_text(custom_text + "\n% external edit", encoding="utf-8")
    written2, conflicts2 = accept_staging_changes(
        root_dir=cfg.root_dir,
        staging_dir=staging_dir2,
        baseline_hashes=baseline2,
    )
    assert conflicts2 == ["sections/intro.tex"]
    assert written2 == []
    discard_staging(staging_dir2)


def test_mcp_stdio_tools_list_and_api_bridge(tmp_path: Path):
    # 1. Verify stdio MCP server JSON-RPC handshake & 4 tools
    backend_dir = Path(__file__).resolve().parents[1]
    requests = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
    ]) + "\n"
    proc = subprocess.run(
        [sys.executable, "-m", "app.mcp_server"],
        cwd=str(backend_dir),
        input=requests,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
    lines = [json.loads(l) for l in proc.stdout.strip().splitlines() if l.strip()]
    assert len(lines) == 2
    tool_names = [t["name"] for t in lines[1]["result"]["tools"]]
    assert tool_names == [
        "paper_get_selection",
        "paper_read_context",
        "paper_propose_edit",
        "paper_get_build_diagnostics",
        "paper_list_marks",
    ]

    # 2. Verify FastAPI MCP bridge endpoints (selection lock + read_context + propose_edit in staging + reject)
    proj = tmp_path / "mcp_paper"
    shutil.copytree(DEFAULT_DEMO_DIR, proj, ignore=shutil.ignore_patterns(".paper-workbench"))

    from app.main import app

    with TestClient(app) as client:
        r_open = client.post("/api/project/open", json={"root_dir": str(proj)})
        assert r_open.status_code == 200
        rev = r_open.json()["doc_revision"]

        r_sel = client.put(
            "/api/selection",
            json={
                "source": "pdf",
                "file": "sections/intro.tex",
                "start_line": 4,
                "end_line": 4,
                "block_id": "sections/intro.tex#2",
                "selected_text": "Modern research writing",
                "raw_tex": "Modern research writing requires frequent iteration...",
                "surrounding_tex": "",
                "locked": True,
                "doc_revision": rev,
            },
        )
        assert r_sel.status_code == 200

        r_get_sel = client.get("/api/selection")
        assert r_get_sel.json()["selection"]["locked"] is True
        assert r_get_sel.json()["doc_revision"] == rev

        r_ctx = client.post("/api/mcp/read-context", json={"include_summary": True})
        assert r_ctx.status_code == 200
        assert r_ctx.json()["file"] == "sections/intro.tex"

        orig_text = (proj / "sections/intro.tex").read_text(encoding="utf-8")
        r_prop = client.post(
            "/api/mcp/propose-edit",
            json={
                "summary": "Polish intro phrasing via MCP",
                "expected_doc_revision": rev,
                "edits": [
                    {
                        "file": "sections/intro.tex",
                        "search": "Modern research writing",
                        "replace": "Contemporary scientific writing",
                    }
                ],
            },
        )
        assert r_prop.status_code == 200
        prop = r_prop.json()
        assert prop["ok"] is True
        assert prop["build_status"] == "ok"
        assert prop["files"] == ["sections/intro.tex"]
        # Real file must NOT be modified yet!
        assert (proj / "sections/intro.tex").read_text(encoding="utf-8") == orig_text

        r_diff = client.get(f"/api/turns/{prop['turn_id']}/diff")
        assert r_diff.status_code == 200
        assert len(r_diff.json()["files"]) == 1

        r_diag = client.get("/api/mcp/diagnostics", params={"turn_id": prop["turn_id"]})
        assert r_diag.status_code == 200
        assert r_diag.json()["build_status"] == "ok"

        r_rej = client.post(f"/api/turns/{prop['turn_id']}/reject")
        assert r_rej.status_code == 200
        assert (proj / "sections/intro.tex").read_text(encoding="utf-8") == orig_text


def test_windows_command_resolution():
    argv = resolve_command("latexmk", ["--version"])
    assert len(argv) >= 2
    assert argv[-1] == "--version"


@pytest.mark.asyncio
async def test_ask_mode_creates_no_staging_copy(tmp_path: Path):
    from app.models.schemas import AgentTurnRequest, ProviderInfo
    from app.services.agents.base import ProviderAdapter, ProviderRegistry, ProviderTurnResult
    from app.services.orchestrator import AgentOrchestrator
    from app.services.project import ProjectManager

    class DummyReadOnlyAdapter(ProviderAdapter):
        provider_id = "dummy"
        display_name = "Dummy"
        protocol = "dummy"
        seen_read_only = None
        seen_cwd = None

        async def probe(self) -> ProviderInfo:
            return ProviderInfo(
                id="dummy", name="Dummy", protocol="dummy",
                available=True, authenticated=True, status_message="ok",
            )

        async def run_turn(self, *, turn_id, cwd, prompt, model="", effort="medium", session_id=None, read_only=False, emit):
            self.seen_read_only = read_only
            self.seen_cwd = cwd
            await emit("message_delta", {"delta": "只读分析完成"})
            return ProviderTurnResult(ok=True, final_message="只读分析完成", session_id="s1")

        async def interrupt(self, turn_id: str) -> None:
            return None

    proj = tmp_path / "ask_paper"
    shutil.copytree(DEFAULT_DEMO_DIR, proj, ignore=shutil.ignore_patterns(".paper-workbench"))
    pm = ProjectManager()
    pm.open_project(proj)
    reg = ProviderRegistry()
    dummy = DummyReadOnlyAdapter()
    reg.register(dummy)
    orch = AgentOrchestrator(pm, reg)

    events = []
    async def _emit(t, p):
        events.append((t, p))

    res = await orch.execute_turn(
        AgentTurnRequest(provider="dummy", mode="ask", prompt="这段核心思路是什么？"),
        _emit,
    )
    assert res["status"] == "completed"
    assert res["has_diff"] is False
    assert dummy.seen_read_only is True
    assert dummy.seen_cwd == proj.resolve()
    # Confirm zero staging folders were created!
    staging_items = list((proj / ".paper-workbench" / "staging").iterdir())
    assert staging_items == []


def test_batch_marks_lifecycle_reanchoring_and_mcp_queue(tmp_path: Path):
    proj = tmp_path / "marks_paper"
    shutil.copytree(DEFAULT_DEMO_DIR, proj, ignore=shutil.ignore_patterns(".paper-workbench"))

    from app.main import app

    with TestClient(app) as client:
        r_open = client.post("/api/project/open", json={"root_dir": str(proj)})
        assert r_open.status_code == 200
        intro_lines = (proj / "sections/intro.tex").read_text(encoding="utf-8").splitlines()
        p1_line = next(i + 1 for i, l in enumerate(intro_lines) if "Modern research writing" in l)
        p2_line = next(i + 1 for i, l in enumerate(intro_lines) if "Existing workflows typically" in l)
        p3_line = next(i + 1 for i, l in enumerate(intro_lines) if "In Section~" in l)

        # Create 3 marks: #1 on paragraph 1, #2 on paragraph 2 (unchecked), #3 on paragraph 3 (to test stale)
        m1 = client.post(
            "/api/marks",
            json={
                "source": "pdf",
                "file": "sections/intro.tex",
                "start_line": p1_line,
                "end_line": p1_line,
                "instruction": "精简第一段表达",
            },
        ).json()
        m2 = client.post(
            "/api/marks",
            json={
                "source": "translation",
                "file": "sections/intro.tex",
                "start_line": p2_line,
                "end_line": p2_line,
                "instruction": "润色第二段",
            },
        ).json()
        m3 = client.post(
            "/api/marks",
            json={
                "source": "block",
                "file": "sections/intro.tex",
                "start_line": p3_line,
                "end_line": p3_line,
                "instruction": "检查第三段引用",
            },
        ).json()
        assert [m1["mark_no"], m2["mark_no"], m3["mark_no"]] == [1, 2, 3]

        # Uncheck #2 -> MCP paper_list_marks (selected_only=true) must return #1 and #3 only
        client.patch(f"/api/marks/{m2['id']}", json={"selected": False})
        r_mcp = client.get("/api/mcp/marks", params={"selected_only": "true", "status": "open"})
        assert r_mcp.status_code == 200
        mcp_data = r_mcp.json()
        assert mcp_data["total_open"] == 3
        assert mcp_data["selected_open"] == 2
        assert mcp_data["mark_ids"] == [m1["id"], m3["id"]]
        assert "Mark #1" in mcp_data["formatted_checklist"]
        assert "Mark #2" not in mcp_data["formatted_checklist"]

        # Propose staging edit bound to Mark #1 -> Reject must revert Mark #1 back to open
        r_prop1 = client.post(
            "/api/mcp/propose-edit",
            json={
                "summary": "Revise Mark #1 (will reject)",
                "mark_ids": [m1["id"]],
                "edits": [
                    {
                        "file": "sections/intro.tex",
                        "search": "Modern research writing",
                        "replace": "Contemporary scientific writing",
                    }
                ],
            },
        )
        assert r_prop1.status_code == 200 and r_prop1.json()["ok"] is True
        turn1 = r_prop1.json()["turn_id"]
        in_rev = client.get("/api/marks", params={"status": "in_review"}).json()
        assert [m["id"] for m in in_rev] == [m1["id"]]

        client.post(f"/api/turns/{turn1}/reject")
        open_after_rej = client.get("/api/marks", params={"status": "open"}).json()
        assert any(m["id"] == m1["id"] for m in open_after_rej)

        # Now propose edit that modifies #1, inserts 3 blank/comment lines ABOVE #2, and completely rewrites #3
        orig_intro = (proj / "sections/intro.tex").read_text(encoding="utf-8")
        new_intro = orig_intro.replace(
            "Modern research writing",
            "% inserted line 1\n% inserted line 2\n% inserted line 3\nConcise modern authoring",
        ).replace(
            intro_lines[p3_line - 1],
            "Totally rewritten concluding overview describing unrelated experimental setup.",
        )
        r_prop2 = client.post(
            "/api/mcp/propose-edit",
            json={
                "summary": "Apply Mark #1 and shift lines",
                "mark_ids": [m1["id"]],
                "edits": [{"file": "sections/intro.tex", "content": new_intro}],
            },
        )
        assert r_prop2.status_code == 200 and r_prop2.json()["ok"] is True
        turn2 = r_prop2.json()["turn_id"]

        r_acc = client.post(f"/api/turns/{turn2}/accept")
        assert r_acc.status_code == 200 and r_acc.json()["ok"] is True

        # #1 must be resolved
        resolved = client.get("/api/marks", params={"status": "resolved"}).json()
        assert [m["id"] for m in resolved] == [m1["id"]]

        # #2 must have auto re-anchored to p2_line + 3 with anchor_stale=False
        # #3 must be flagged anchor_stale=True because its source paragraph was completely rewritten
        remaining = {m["id"]: m for m in client.get("/api/marks", params={"status": "open"}).json()}
        assert remaining[m2["id"]]["start_line"] == p2_line + 3
        assert remaining[m2["id"]]["anchor_stale"] is False
        assert remaining[m3["id"]]["anchor_stale"] is True


def test_settings_store_masking_notifications_and_projects_registry(tmp_path: Path):
    from app.services.settings_store import MASK_SENTINEL, ProjectsRegistry, SettingsStore

    store = SettingsStore(path=tmp_path / "settings.json")
    # Default converged 3 objective slash commands
    cmd_names = [c.command for c in store.settings.commands.slash_commands]
    assert cmd_names == ["/check", "/fix", "/concise"]
    assert store.settings.notifications.trigger_mode == "unfocused"

    # Store API key & confirm masked public dict never leaks raw secret
    store.update({"translation": {"api_key": "sk-secret-1234567890abcd"}})
    pub = store.to_public_dict()
    assert pub["translation"]["api_key"] == MASK_SENTINEL
    assert pub["translation"]["has_stored_api_key"] is True
    assert "1234567890" not in pub["translation"]["api_key_masked"]
    assert store.resolve_translation_api_key() == "sk-secret-1234567890abcd"

    # Updating other fields with MASK_SENTINEL preserves stored secret
    store.update(
        {
            "translation": {"api_key": MASK_SENTINEL, "concurrency": 5},
            "notifications": {"trigger_mode": "always", "sound_tone": "bell", "sound_volume": 0.7},
        }
    )
    assert store.resolve_translation_api_key() == "sk-secret-1234567890abcd"
    assert store.settings.translation.concurrency == 5
    assert store.settings.notifications.trigger_mode == "always"
    assert store.settings.notifications.sound_tone == "bell"

    # Projects registry alias / pin / remove
    reg = ProjectsRegistry(path=tmp_path / "projects.json")
    p1 = tmp_path / "paper_a"
    p2 = tmp_path / "paper_b"
    p1.mkdir()
    p2.mkdir()
    reg.touch(p1)
    reg.touch(p2)
    reg.update_entry(str(p1), alias="Systems Benchmark Draft", pinned=True)
    listed = reg.list_enriched()
    assert listed[0]["alias"] == "Systems Benchmark Draft"
    assert listed[0]["pinned"] is True
    assert reg.remove(str(p2)) is True
    assert len(reg.list_enriched()) == 1


def test_codex_dynamic_models_and_rate_limits_parsers():
    from app.services.agents.codex_adapter import _parse_models_payload, _parse_rate_limits_payload

    models, default_id = _parse_models_payload(
        {
            "data": [
                {"id": "hidden-internal", "hidden": True, "displayName": "Hidden"},
                {
                    "id": "gpt-6.3-astra",
                    "displayName": "GPT-6.3-Astra",
                    "description": "Frontier model",
                    "isDefault": True,
                    "defaultReasoningEffort": "high",
                    "supportedReasoningEfforts": [
                        {"reasoningEffort": "low", "description": "Fast"},
                        {"reasoningEffort": "medium", "description": "Balanced"},
                        {"reasoningEffort": "high", "description": "Deep"},
                        {"reasoningEffort": "xhigh", "description": "Extra deep"},
                        {"reasoningEffort": "max", "description": "Max"},
                        {"reasoningEffort": "ultra", "description": "Ultra"},
                        {"reasoningEffort": "persistent", "description": "Persistent"},
                    ],
                },
            ]
        }
    )
    assert len(models) == 1
    assert default_id == "gpt-6.3-astra"
    assert models[0].label == "GPT-6.3-Astra"
    assert [e.effort for e in models[0].supported_efforts] == [
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
        "ultra",
        "persistent",
    ]

    quota = _parse_rate_limits_payload(
        "codex",
        {
            "rateLimits": {
                "planType": "plus",
                "primary": {"usedPercent": 95, "windowDurationMins": 300, "resetsAt": 1900000000},
                "secondary": {"usedPercent": 24, "windowDurationMins": 10080, "resetsAt": 1900500000},
                "credits": {"hasCredits": True, "unlimited": False, "balance": "12.50"},
            }
        },
    )
    assert quota.supported is True
    assert quota.plan_type == "plus"
    assert quota.primary is not None and quota.primary.label == "5h" and quota.primary.used_percent == 95
    assert quota.secondary is not None and quota.secondary.label == "周" and quota.secondary.used_percent == 24
    assert quota.credits_balance == "12.50"


def test_bibtex_parser_and_static_paper_checker(tmp_path: Path):
    from app.models.schemas import CompileDiagnostic, CompileResult
    from app.services.bibtex_parser import parse_project_bib_entries
    from app.services.paper_checker import run_static_paper_checks

    (tmp_path / "refs.bib").write_text(
        """@inproceedings{vaswani2017attention,
  title = {Attention Is All You Need},
  author = {Vaswani, Ashish and Shazeer, Noam},
  booktitle = {NeurIPS},
  year = {2017}
}
""",
        encoding="utf-8",
    )
    (tmp_path / "main.tex").write_text(
        """\\documentclass{article}
\\begin{document}
We evaluate DHT routing citing \\cite{vaswani2017attention,missing2025key} and see \\ref{sec:missing}.
\\section{Intro}\\label{sec:dup}
\\section{Dup}\\label{sec:dup}
\\begin{figure}[t]
\\caption{Orphan plot}
\\label{fig:orphan}
\\end{figure}
\\end{document}
""",
        encoding="utf-8",
    )

    bibs = parse_project_bib_entries(tmp_path)
    assert len(bibs) == 1
    assert bibs[0]["key"] == "vaswani2017attention"
    assert bibs[0]["venue"] == "NeurIPS"

    fake_compile = CompileResult(
        ok=True,
        engine="pdflatex",
        page_count=10,
        layout_warnings=[CompileDiagnostic(level="layout", line=3, message="Overfull \\hbox (14.2pt too wide)")],
    )
    rep = run_static_paper_checks(tmp_path, last_compile=fake_compile, page_limit=8)
    cats = {f["category"] for f in rep["findings"]}
    assert "undefined_cite" in cats
    assert "undefined_ref" in cats
    assert "duplicate_label" in cats
    assert "orphan_float" in cats
    assert "acronym" in cats
    assert "overfull" in cats
    assert "page_limit" in cats


@pytest.mark.asyncio
async def test_check_command_sessions_thumbnail_verify_and_undo(tmp_path: Path):
    import base64
    from app.models.schemas import AgentTurnRequest, ProviderInfo
    from app.services.agents.base import ProviderAdapter, ProviderRegistry, ProviderTurnResult
    from app.services.orchestrator import AgentOrchestrator
    from app.services.project import ProjectManager

    # 1. Verify /check merges static findings + Agent pw-check-findings JSON without staging copy
    class DummyCheckAdapter(ProviderAdapter):
        provider_id = "dummy-check"
        display_name = "DummyCheck"
        protocol = "dummy"

        async def probe(self, force_refresh: bool = False) -> ProviderInfo:
            return ProviderInfo(
                id="dummy-check", name="DummyCheck", protocol="dummy",
                available=True, authenticated=True, status_message="ok",
            )

        async def run_turn(self, *, turn_id, cwd, prompt, model="", effort="medium", session_id=None, read_only=False, emit):
            assert read_only is True
            reply = (
                "已完成深度核查。\n"
                "```pw-check-findings\n"
                '[{"severity":"warning","category":"math_symbol","title":"符号维度核查","detail":"建议核对向量维度","file":"sections/intro.tex","start_line":4,"end_line":4,"suggested_instruction":"统一向量符号"}]\n'
                "```"
            )
            await emit("message_delta", {"delta": reply})
            return ProviderTurnResult(ok=True, final_message=reply, session_id="s-check")

        async def interrupt(self, turn_id: str) -> None:
            return None

    proj = tmp_path / "ide_paper"
    shutil.copytree(DEFAULT_DEMO_DIR, proj, ignore=shutil.ignore_patterns(".paper-workbench"))
    pm = ProjectManager()
    pm.open_project(proj)
    reg = ProviderRegistry()
    reg.register(DummyCheckAdapter())
    orch = AgentOrchestrator(pm, reg)

    events = []
    async def _emit(t, p):
        events.append((t, p))

    res = await orch.execute_turn(
        AgentTurnRequest(provider="dummy-check", mode="edit", prompt="/check 数学符号"),
        _emit,
    )
    assert res["status"] == "completed" and res["has_diff"] is False
    check_evts = [p for t, p in events if t == "check_findings"]
    assert len(check_evts) == 2  # static first, then complete merged
    assert any(f["source"] == "agent" and f["category"] == "math_symbol" for f in check_evts[-1]["findings"])

    # 2. API tests: mark thumbnail, verify-compile, Accept -> Undo Last Turn, sessions, project settings
    from app.main import app

    tiny_png = base64.b64encode(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc```\x00\x00\x00\x04\x00\x01\xf6\x178U\x00\x00\x00\x00IEND\xaeB`\x82"
    ).decode("ascii")

    with TestClient(app) as client:
        assert client.post("/api/project/open", json={"root_dir": str(proj)}).status_code == 200

        # Project settings update (page_limit, shell_escape)
        r_ps = client.put("/api/project/settings", json={"page_limit": 8, "shell_escape": True})
        assert r_ps.status_code == 200
        assert r_ps.json()["page_limit"] == 8 and r_ps.json()["shell_escape"] is True

        # BibTeX & static check & assets endpoints
        assert client.get("/api/bib").status_code == 200
        assert client.get("/api/project/check/static").status_code == 200
        assert "sources" in client.get("/api/project/assets").json()

        # Mark with cropped canvas PNG thumbnail
        r_mk = client.post(
            "/api/marks",
            json={
                "source": "pdf_region",
                "file": "sections/intro.tex",
                "start_line": 4,
                "end_line": 4,
                "instruction": "检查该图坐标",
                "thumbnail_data_url": f"data:image/png;base64,{tiny_png}",
            },
        )
        assert r_mk.status_code == 200
        mk = r_mk.json()
        assert mk["thumbnail_url"].endswith("/thumbnail")
        r_th = client.get(mk["thumbnail_url"])
        assert r_th.status_code == 200 and r_th.content.startswith(b"\x89PNG")

        # Propose edit -> verify-compile with manual tweak -> accept -> undo-last
        orig_intro = (proj / "sections/intro.tex").read_text(encoding="utf-8")
        r_prop = client.post(
            "/api/mcp/propose-edit",
            json={
                "summary": "Edit for undo test",
                "edits": [{"file": "sections/intro.tex", "search": "Modern research writing", "replace": "Structured research writing"}],
            },
        )
        tid = r_prop.json()["turn_id"]
        tweaked = orig_intro.replace("Modern research writing", "Verified research writing")
        r_ver = client.post(f"/api/turns/{tid}/verify-compile", json={"file_overrides": {"sections/intro.tex": tweaked}})
        assert r_ver.status_code == 200 and r_ver.json()["ok"] is True

        r_acc = client.post(f"/api/turns/{tid}/accept", json={"file_overrides": {"sections/intro.tex": tweaked}})
        assert r_acc.status_code == 200 and r_acc.json()["ok"] is True
        assert "Verified research writing" in (proj / "sections/intro.tex").read_text(encoding="utf-8")

        r_last = client.get("/api/turns/last-undoable")
        assert r_last.json()["available"] is True and r_last.json()["turn"]["turn_id"] == tid

        r_undo = client.post("/api/turns/undo-last", json=r_last.json()["turn"])
        assert r_undo.status_code == 200 and r_undo.json()["ok"] is True
        assert (proj / "sections/intro.tex").read_text(encoding="utf-8") == orig_intro

        # Persistent short chat sessions
        r_sv = client.post(
            "/api/sessions",
            json={
                "session_id": "sess_demo_1",
                "title": "润色引言",
                "provider": "codex",
                "model": "gpt-6.3-astra",
                "messages": [{"id": "m1", "role": "user", "text": "hello"}],
            },
        )
        assert r_sv.status_code == 200
        assert len(client.get("/api/sessions").json()) == 1
        assert client.get("/api/sessions/sess_demo_1").json()["messages"][0]["text"] == "hello"
        assert client.delete("/api/sessions/sess_demo_1").json()["ok"] is True
        assert client.post("/api/translation/clear-cache").status_code == 200


def test_icml_top_venue_headers_theorems_and_proof_parsing(tmp_path: Path):
    from app.services.latex_parser import parse_project

    (tmp_path / "main.tex").write_text(
        r"""\documentclass{article}
\newtheorem{lemma}{Lemma}
\newtheorem{proposition}{Proposition}
\newtheorem{applemma}{Lemma}[section]
\icmltitlerunning{Running Title}
\begin{document}
\twocolumn[
  \icmltitle{Shortest Paths Revisited:\texorpdfstring{\\}{ }Adaptive Dijkstra}
  \begin{icmlauthorlist}
    \icmlauthor{Anonymous}{anon}
  \end{icmlauthorlist}
  \icmlaffiliation{anon}{Anon Inst}
  \icmlcorrespondingauthor{Anonymous}{a@b.com}
  \icmlkeywords{Graph Algorithms, Shortest Paths}
  \vskip 0.24in
]
\printAffiliationsAndNotice{}
\begin{abstract}
Core abstract sentence.
\end{abstract}
\section{Theory}
\begin{lemma}[Exact Recoverability]
\label{lem:rec}
Let $x \in \mathbb{R}$ satisfy:
\begin{equation}
  x \ge 0.
\end{equation}
\end{lemma}
\begin{proof}[Proof of \texorpdfstring{\cref{lem:rec}}{Lemma 1}]
By induction, the claim holds.\qedhere
\end{proof}
\end{document}
""",
        encoding="utf-8",
    )

    blocks, _ = parse_project(tmp_path, "main.tex")
    kinds = [b.kind for b in blocks]
    assert "opaque" not in kinds
    assert blocks[0].kind == "title"
    assert blocks[0].skeleton_text == "Shortest Paths Revisited: Adaptive Dijkstra"
    assert blocks[1].kind == "keywords"
    assert blocks[1].skeleton_text == "Graph Algorithms, Shortest Paths"
    assert blocks[2].kind == "abstract"
    assert any(b.kind == "theorem" and b.env_name == "lemma" and "引理" in (b.env_title or "") for b in blocks)
    assert any(b.kind == "equation" and b.env_name == "lemma" for b in blocks)
    assert any(b.kind == "proof" and "证明" in (b.env_title or "") and "\\qedhere" not in b.skeleton_text for b in blocks)

"""Unit and integration tests for v0.0.4 performance optimizations & invariants."""
from __future__ import annotations

import asyncio
import gzip
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db import WorkbenchDB
from app.services import project as project_mod
from app.services import staging as staging_mod
from app.services import synctex as synctex_mod
from app.services.project import ProjectManager
from app.services.settings_store import ProjectsRegistry, SettingsStore
from app.services.synctex import SynctexIndex, reverse_sync, reverse_sync_region


def _write_synthetic_synctex(synctex_path: Path, tex_path: Path, *, magnification: int = 1000) -> None:
    """Create a minimal valid .synctex.gz with deterministic line boxes on page 1."""
    # _SP_TO_PDF = 72 / (72.27 * 65536) -> ~1 pt = 65781.76 sp
    pt = 65782
    left_sp = 72 * pt        # ~72 pt
    top_baseline_sp = 150 * pt  # y=150pt, h=10pt -> top=140pt, height=12pt
    width_sp = 300 * pt
    h_sp = 10 * pt
    d_sp = 2 * pt
    y2_sp = 220 * pt

    lines = [
        "SyncTeX Version:1",
        f"Input:1:{tex_path.as_posix()}",
        "Output:pdf",
        f"Magnification:{magnification}",
        "Unit:1",
        "X Offset:0",
        "Y Offset:0",
        "Content:",
        "{1",
        f"(1,5:{left_sp},{top_baseline_sp}:{width_sp},{h_sp},{d_sp}",
        f"x1,5:{left_sp},{top_baseline_sp}",
        ")",
        f"(1,9:{left_sp},{y2_sp}:{width_sp},{h_sp},{d_sp}",
        f"x1,9:{left_sp},{y2_sp}",
        f"x1,10:{left_sp + 150 * pt},{y2_sp}",
        ")",
        "}1",
        "Postamble:",
    ]
    synctex_path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(synctex_path, "wb") as fh:
        fh.write(("\n".join(lines) + "\n").encode("utf-8"))


def _make_sample_paper(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    main_tex = root / "main.tex"
    main_tex.write_text(
        "\n".join(
            [
                r"\documentclass{article}",
                r"\begin{document}",
                r"\section{Introduction}",
                "",
                r"First indexed paragraph mentioning efficiency \cite{smith2024}.",
                "",
                r"\section{Method}",
                "",
                r"Second indexed paragraph spanning line nine",
                r"and continuing on line ten for verification.",
                r"\end{document}",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (root / "refs.bib").write_text(
        "@article{smith2024,\n"
        "  title={Fast Paper Editing},\n"
        "  author={Alice Smith},\n"
        "  journal={IEEE Trans. Test},\n"
        "  year={2024}\n"
        "}\n",
        encoding="utf-8",
    )
    figs = root / "figures"
    figs.mkdir(exist_ok=True)
    # Minimal valid PNG header bytes for figure listing
    (figs / "arch.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 128)
    return main_tex


@pytest.mark.asyncio
async def test_in_memory_reverse_sync_and_region_zero_subprocess(tmp_path: Path, monkeypatch):
    root = tmp_path / "paper"
    main_tex = _make_sample_paper(root)
    build_dir = root / ".paper-workbench" / "build"
    pdf_path = build_dir / "main.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.write_bytes(b"%PDF-1.4\n%%EOF\n")
    synctex_path = build_dir / "main.synctex.gz"
    _write_synthetic_synctex(synctex_path, main_tex)

    idx = SynctexIndex(root)
    idx.load(synctex_path)
    assert idx.rows_enabled is True
    assert 1 in idx._rows_by_page
    assert len(idx._rows_by_page[1]) == 2

    page_a, top_a = idx.block_anchor("main.tex", 5, 5)
    assert page_a == 1
    assert 138.0 <= top_a <= 142.0

    async def _forbid_cli(*args, **kwargs):
        raise AssertionError("synctex CLI subprocess must not be invoked on in-memory hit")

    monkeypatch.setattr(synctex_mod, "_run_synctex", _forbid_cli)

    blocks = [
        {"block_id": "b1", "file": "main.tex", "kind": "paragraph", "start_line": 5, "end_line": 5},
        {"block_id": "b2", "file": "main.tex", "kind": "paragraph", "start_line": 9, "end_line": 10},
    ]

    # 1. Exact in-box reverse sync with 0 subprocess calls
    res_point = await reverse_sync(
        root_dir=root,
        build_dir=build_dir,
        pdf_path=pdf_path,
        synctex_index=idx,
        page=1,
        x=120.0,
        y=145.0,
        selected_text="First indexed paragraph mentioning efficiency",
        blocks=blocks,
    )
    assert res_point.found is True
    assert res_point.file == "main.tex"
    assert res_point.start_line == 5
    assert res_point.block_id == "b1"

    # 2. Multi-endpoint in-memory reverse sync across lines 5..10 with 0 subprocess calls
    res_span = await reverse_sync(
        root_dir=root,
        build_dir=build_dir,
        pdf_path=pdf_path,
        synctex_index=idx,
        page=1,
        x=100.0,
        y=145.0,
        end_page=1,
        end_x=350.0,
        end_y=215.0,
        selected_text="Second indexed paragraph",
        blocks=blocks,
    )
    assert res_span.found is True
    assert res_span.file == "main.tex"
    assert res_span.start_line <= 9 and res_span.end_line >= 9

    # 3. Region box drag hitting row 2 in memory with 0 subprocess calls
    res_region = await reverse_sync_region(
        root_dir=root,
        build_dir=build_dir,
        pdf_path=pdf_path,
        synctex_index=idx,
        page=1,
        left=70.0,
        top=205.0,
        width=280.0,
        height=24.0,
        blocks=blocks,
    )
    assert res_region.found is True
    assert res_region.file == "main.tex"
    assert res_region.block_id == "b2"
    assert res_region.start_line == 9
    assert res_region.end_line == 10


@pytest.mark.asyncio
async def test_reverse_sync_parallel_cli_fallback_when_rows_disabled(tmp_path: Path, monkeypatch):
    root = tmp_path / "paper_fallback"
    main_tex = _make_sample_paper(root)
    build_dir = root / ".paper-workbench" / "build"
    pdf_path = build_dir / "main.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.write_bytes(b"%PDF-1.4\n%%EOF\n")
    synctex_path = build_dir / "main.synctex.gz"
    # Non-standard magnification disables the in-memory row index -> triggers parallel CLI fallback
    _write_synthetic_synctex(synctex_path, main_tex, magnification=1200)

    idx = SynctexIndex(root)
    idx.load(synctex_path)
    assert idx.rows_enabled is False

    in_flight = 0
    max_in_flight = 0

    async def _fake_cli(args, cwd, synctex_bin="synctex"):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.03)
        in_flight -= 1
        return f"Input:{main_tex.as_posix()}\nLine:5\n"

    monkeypatch.setattr(synctex_mod, "_run_synctex", _fake_cli)

    res = await reverse_sync_region(
        root_dir=root,
        build_dir=build_dir,
        pdf_path=pdf_path,
        synctex_index=idx,
        page=1,
        left=70.0,
        top=135.0,
        width=200.0,
        height=30.0,
    )
    assert res.found is True
    assert res.file == "main.tex"
    assert res.start_line == 5
    # Verify asyncio.gather actually ran fallback sample probes concurrently
    assert max_in_flight >= 2


def test_asset_fingerprint_cache_hit_and_invalidation(tmp_path: Path, monkeypatch):
    root = tmp_path / "assets_paper"
    root.mkdir()
    (root / "main.tex").write_text("\\documentclass{article}\\begin{document}x\\end{document}\n", encoding="utf-8")

    # Large non-source binary asset (>= 64 KiB) -> eligible for (path, size, mtime_ns) cache
    big_asset = root / "figures" / "large.png"
    big_asset.parent.mkdir(parents=True)
    big_asset.write_bytes(b"A" * 70_000)

    # Small non-source dependency (< 64 KiB) -> always hashed directly to catch forged mtime/size
    small_asset = root / "measurements.inc"
    small_asset.write_bytes(b"original")
    small_stamp = small_asset.stat()

    staging_mod.clear_asset_hash_cache()
    orig_sha = staging_mod.sha256_file
    hashed_names: list[str] = []

    def _counting_sha(p: Path) -> str:
        hashed_names.append(p.name)
        return orig_sha(p)

    monkeypatch.setattr(staging_mod, "sha256_file", _counting_sha)

    # 1st call populates cache for large.png and hashes measurements.inc
    fp1 = dict(staging_mod.compute_assets_fingerprint(root, "main.tex"))
    assert "figures/large.png" in fp1
    assert "measurements.inc" in fp1
    assert hashed_names.count("large.png") == 1

    # 2nd call without changes -> large.png hits cache (0 extra hashes!)
    hashed_names.clear()
    fp2 = dict(staging_mod.compute_assets_fingerprint(root, "main.tex"))
    assert fp2 == fp1
    assert "large.png" not in hashed_names

    # Change size of large.png -> cache misses and recomputes real SHA-256
    hashed_names.clear()
    big_asset.write_bytes(b"A" * 70_005)
    fp3 = dict(staging_mod.compute_assets_fingerprint(root, "main.tex"))
    assert fp3["figures/large.png"] != fp1["figures/large.png"]
    assert hashed_names.count("large.png") == 1

    # Change content with SAME size but newer mtime_ns -> cache misses and recomputes real SHA-256
    hashed_names.clear()
    st_before = big_asset.stat()
    big_asset.write_bytes(b"B" * 70_005)
    os.utime(big_asset, ns=(st_before.st_atime_ns, st_before.st_mtime_ns + 5_000_000))
    fp4 = dict(staging_mod.compute_assets_fingerprint(root, "main.tex"))
    assert fp4["figures/large.png"] != fp3["figures/large.png"]
    assert hashed_names.count("large.png") == 1

    # Small dependency (< 64 KiB) with forged IDENTICAL size & mtime_ns -> STILL detected!
    small_asset.write_bytes(b"modified")
    os.utime(small_asset, ns=(small_stamp.st_atime_ns, small_stamp.st_mtime_ns))
    fp5 = dict(staging_mod.compute_assets_fingerprint(root, "main.tex"))
    assert fp5["measurements.inc"] != fp1["measurements.inc"]


@pytest.mark.asyncio
async def test_project_manager_mtime_caches_and_invalidation(tmp_path: Path, monkeypatch):
    root = tmp_path / "cached_paper"
    main_tex = _make_sample_paper(root)

    pm = ProjectManager(
        settings_store=SettingsStore(tmp_path / "settings.json"),
        projects_registry=ProjectsRegistry(tmp_path / "projects.json"),
    )
    try:
        pm.open_project(root)

        parse_calls = 0
        bib_calls = 0
        orig_parse = project_mod.parse_project
        orig_bib = project_mod.parse_project_bib_entries

        def _count_parse(*args, **kwargs):
            nonlocal parse_calls
            parse_calls += 1
            return orig_parse(*args, **kwargs)

        def _count_bib(*args, **kwargs):
            nonlocal bib_calls
            bib_calls += 1
            return orig_bib(*args, **kwargs)

        monkeypatch.setattr(project_mod, "parse_project", _count_parse)
        monkeypatch.setattr(project_mod, "parse_project_bib_entries", _count_bib)

        # Repeated calls without file edits must hit mtime_ns caches
        pm.refresh_structure()
        await pm.refresh_structure_async()
        pm.get_info()
        pm.get_info()
        assert parse_calls == 0

        bibs1 = pm.list_bib_entries()
        bibs2 = pm.list_bib_entries()
        assert len(bibs1) == 1 and bibs1 == bibs2
        assert bib_calls == 1

        # External edit on disk invalidates parse_project cache automatically
        st = main_tex.stat()
        main_tex.write_text(
            main_tex.read_text(encoding="utf-8").replace("efficiency", "low latency"),
            encoding="utf-8",
        )
        os.utime(main_tex, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
        await pm.refresh_structure_async()
        assert parse_calls == 1
        assert any("low latency" in b.raw_tex for b in pm.blocks)

        # External edit to refs.bib invalidates bib cache automatically
        bib_path = root / "refs.bib"
        st_bib = bib_path.stat()
        bib_path.write_text(
            bib_path.read_text(encoding="utf-8")
            + "\n@article{doe2025,\n  title={Second Entry},\n  author={Jane Doe},\n  year={2025}\n}\n",
            encoding="utf-8",
        )
        os.utime(bib_path, ns=(st_bib.st_atime_ns, st_bib.st_mtime_ns + 5_000_000))
        bibs3 = pm.list_bib_entries()
        assert bib_calls == 2
        assert {b["key"] for b in bibs3} == {"smith2024", "doe2025"}
    finally:
        pm.close()


def test_workspace_snapshot_matches_individual_endpoints_and_binds_pdf_coords(tmp_path: Path):
    from app import main

    root = tmp_path / "snap_paper"
    main_tex = _make_sample_paper(root)
    (root / "PAPER_SUMMARY.md").write_text("Target venue: IEEE TCAD.", encoding="utf-8")
    build_dir = root / ".paper-workbench" / "build"
    _write_synthetic_synctex(build_dir / "main.synctex.gz", main_tex)

    with TestClient(main.app) as client:
        open_res = client.post("/api/project/open", json={"root_dir": str(root)})
        assert open_res.status_code == 200

        # Seed a mark and a session to verify all snapshot collections match 1:1
        mk_res = client.post(
            "/api/marks",
            json={
                "source": "translation",
                "file": "main.tex",
                "start_line": 5,
                "end_line": 5,
                "instruction": "精简该句表达",
            },
        )
        assert mk_res.status_code == 200

        sess_res = client.post(
            "/api/sessions",
            json={
                "session_id": "sess_snap_1",
                "title": "Snapshot Test",
                "provider": "codex",
                "model": "gpt-test",
                "messages": [{"id": "m1", "role": "user", "text": "hello"}],
            },
        )
        assert sess_res.status_code == 200

        snap_resp = client.get("/api/workspace/snapshot")
        assert snap_resp.status_code == 200
        snap = snap_resp.json()

        proj = client.get("/api/project").json()
        blocks = client.get("/api/blocks").json()
        marks = client.get("/api/marks?status=active").json()
        summary = client.get("/api/summary").json()["content"]
        bib_entries = client.get("/api/bib").json()
        figures = client.get("/api/project/assets").json()["figures"]
        sessions = client.get("/api/sessions").json()
        last_undoable = client.get("/api/turns/last-undoable").json()

        assert snap["workspace_id"] == proj["workspace_id"]
        assert snap["project"] == proj
        assert snap["blocks"] == blocks
        assert snap["marks"] == marks
        assert snap["summary"] == summary
        assert snap["bib_entries"] == bib_entries
        assert snap["figures"] == figures
        assert snap["sessions"] == sessions
        assert snap["last_undoable"] == last_undoable

        # Verify pre-bound PDF coordinates are populated from in-memory SyncTeX
        para_blocks = [b for b in snap["blocks"] if b["start_line"] == 5]
        assert para_blocks, "expected parsed paragraph at line 5"
        assert para_blocks[0]["pdf_page"] == 1
        assert 138.0 <= para_blocks[0]["pdf_top"] <= 142.0


def test_workbench_db_persistent_connection_reuse_and_close(tmp_path: Path):
    db_path = tmp_path / "cache.db"
    db = WorkbenchDB(db_path)
    try:
        with db.connect() as c1:
            journal = c1.execute("PRAGMA journal_mode;").fetchone()[0]
            sync_mode = c1.execute("PRAGMA synchronous;").fetchone()[0]
            fk_mode = c1.execute("PRAGMA foreign_keys;").fetchone()[0]
            assert str(journal).lower() == "wal"
            assert int(sync_mode) == 1  # NORMAL
            assert int(fk_mode) == 1

        with db.connect() as c2:
            assert c1 is c2

        # Nested connect must NOT commit prematurely if outer raises
        with pytest.raises(RuntimeError, match="abort outer"):
            with db.connect() as outer:
                outer.execute(
                    "INSERT INTO glossary(source_term, target_term, locked) VALUES (?, ?, ?)",
                    ("rollback_term", "回滚词", 1),
                )
                with db.connect() as inner:
                    assert inner is outer
                    inner.execute(
                        "INSERT INTO glossary(source_term, target_term, locked) VALUES (?, ?, ?)",
                        ("rollback_term_2", "回滚词2", 1),
                    )
                raise RuntimeError("abort outer")

        assert db.list_glossary() == []
    finally:
        db.close()

    # Closing permanently retires the DB handle; late tasks receive DatabaseClosedError
    # instead of silently reopening SQLite and 64MiB mmap handles.
    from app.db import DatabaseClosedError

    assert db._conn_box[0] is None
    assert db.is_closed is True
    with pytest.raises(DatabaseClosedError):
        with db.connect():
            pass
    assert db._conn_box[0] is None

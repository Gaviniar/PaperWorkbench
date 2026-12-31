"""Batch Marks service: auto re-anchoring after edits and structured Checklist prompt builder."""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from rapidfuzz import fuzz

from app.config import WORKBENCH_DIR_NAME
from app.db import DatabaseClosedError
from app.services.project import ProjectManager, WorkspaceSession
from app.services.synctex import forward_sync


def _normalize_ws(text: str) -> str:
    return " ".join(text.split()).strip()


def _find_best_line_range(
    file_lines: List[str],
    anchor_raw_tex: str,
    old_start: int,
    old_end: int,
) -> Tuple[Optional[Tuple[int, int]], bool]:
    """Re-locate anchor_raw_tex in file_lines.

    Returns ((new_start, new_end), is_stale).
    Tier 1: Exact match at existing line range.
    Tier 2: Exact substring match anywhere in file (choosing closest to old_start).
    Tier 3: Fuzzy sliding-window match (ratio >= 72); otherwise marks anchor_stale=True.
    """
    total = len(file_lines)
    if total == 0:
        return None, True

    anchor_norm = _normalize_ws(anchor_raw_tex)
    if not anchor_norm:
        clamped_s = max(1, min(old_start, total))
        clamped_e = max(clamped_s, min(old_end, total))
        return (clamped_s, clamped_e), False

    # Tier 1: Same line range still matches
    if 1 <= old_start <= old_end <= total:
        cur_slice = _normalize_ws("\n".join(file_lines[old_start - 1 : old_end]))
        if cur_slice == anchor_norm:
            return (old_start, old_end), False

    # Tier 2: Exact verbatim substring search across whole file
    full_text = "\n".join(file_lines)
    stripped_anchor = anchor_raw_tex.strip()
    if stripped_anchor:
        occurrences: List[Tuple[int, int]] = []
        pos = 0
        while True:
            idx = full_text.find(stripped_anchor, pos)
            if idx == -1:
                break
            new_start = full_text.count("\n", 0, idx) + 1
            new_end = new_start + stripped_anchor.count("\n")
            occurrences.append((new_start, new_end))
            pos = idx + max(1, len(stripped_anchor))
        if occurrences:
            best = min(occurrences, key=lambda r: abs(r[0] - old_start))
            return best, False

    # Tier 3: Fuzzy sliding-window search
    old_span = max(1, old_end - old_start + 1)
    span_candidates = sorted({max(1, old_span + delta) for delta in (-1, 0, 1, 2)})

    def _scan_window(lo: int, hi: int) -> Tuple[float, Optional[Tuple[int, int]]]:
        best_score = 0.0
        best_range: Optional[Tuple[int, int]] = None
        for span in span_candidates:
            for s in range(lo, hi - span + 2):
                e = s + span - 1
                if e > total:
                    break
                cand = _normalize_ws("\n".join(file_lines[s - 1 : e]))
                if not cand:
                    continue
                score = float(fuzz.ratio(anchor_norm, cand))
                # Gentle proximity tie-breaker
                adj = score - abs(s - old_start) * 0.08
                if adj > best_score:
                    best_score = adj
                    best_range = (s, e)
        return best_score, best_range

    win_lo = max(1, old_start - 45)
    win_hi = min(total, old_end + 45)
    score, best_range = _scan_window(win_lo, win_hi)
    if score < 72.0 and total <= 1500:
        score2, best_range2 = _scan_window(1, total)
        if score2 > score:
            score, best_range = score2, best_range2

    if best_range and score >= 72.0:
        return best_range, False
    return None, True


def _match_block_id(blocks: Sequence[Any], rel_file: str, start_line: int) -> str:
    for blk in blocks:
        if blk.file == rel_file and blk.start_line <= start_line <= blk.end_line:
            return blk.block_id
    return ""


async def reanchor_open_marks(
    project: ProjectManager,
    session: Optional[WorkspaceSession] = None,
) -> List[Dict[str, Any]]:
    """Re-locate all remaining open marks bound strictly to a single WorkspaceSession across awaits."""
    sess = session or project.current_session()
    if not project.is_session_current(sess):
        return []
    cfg = sess.config
    db = sess.db
    synctex = sess.synctex or project.synctex
    blocks_snapshot = list(project.blocks)
    doc_rev = project.doc_revision
    assert synctex is not None

    try:
        open_marks = db.list_marks(status="open")
    except DatabaseClosedError:
        return []
    if not open_marks:
        return []

    file_cache: Dict[str, Optional[List[str]]] = {}
    updated_marks: List[Dict[str, Any]] = []

    for m in open_marks:
        if not project.is_session_current(sess):
            break
        rel_file = m["file"]
        if rel_file not in file_cache:
            cand = (cfg.root_dir / rel_file).resolve()
            if cfg.root_dir != cand and cfg.root_dir not in cand.parents:
                file_cache[rel_file] = None
            else:
                file_cache[rel_file] = (
                    cand.read_text(encoding="utf-8", errors="ignore").splitlines() if cand.exists() else None
                )

        lines = file_cache[rel_file]
        if lines is None:
            upd = db.update_mark(m["id"], anchor_stale=True, doc_revision=doc_rev)
            if upd:
                updated_marks.append(upd)
            continue

        new_range, is_stale = _find_best_line_range(
            lines,
            m["raw_tex"],
            int(m["start_line"]),
            int(m["end_line"]),
        )
        if new_range and not is_stale:
            ns, ne = new_range
            new_blk = _match_block_id(blocks_snapshot, rel_file, ns)
            new_boxes = m["pdf_boxes"]
            # Refresh PDF boxes via forward SyncTeX when line shifted or not a manual region box
            if cfg.pdf_path.exists() and (m["source"] != "pdf_region" or ns != m["start_line"]):
                fwd = await forward_sync(
                    root_dir=cfg.root_dir,
                    build_dir=cfg.build_dir,
                    pdf_path=cfg.pdf_path,
                    synctex_index=synctex,
                    rel_file=rel_file,
                    line=ns,
                    synctex_bin=cfg.binaries.synctex,
                )
                if not project.is_session_current(sess):
                    break
                if fwd.found:
                    new_boxes = [b.model_dump() for b in fwd.boxes[:4]]
            upd = db.update_mark(
                m["id"],
                start_line=ns,
                end_line=ne,
                block_id=new_blk,
                pdf_boxes=new_boxes,
                anchor_stale=False,
                doc_revision=doc_rev,
            )
            if upd:
                updated_marks.append(upd)
        else:
            upd = db.update_mark(m["id"], anchor_stale=True, doc_revision=doc_rev)
            if upd:
                updated_marks.append(upd)

    return updated_marks


def _resolve_mark_thumbnail_path(root_dir: Path, raw_tp: str) -> Optional[Path]:
    """Resolve a mark thumbnail path under .paper-workbench/ or project root safely."""
    raw = str(raw_tp or "").strip()
    if not raw:
        return None
    root_res = root_dir.resolve()
    wb_res = (root_res / WORKBENCH_DIR_NAME).resolve()
    p = Path(raw)
    candidates = [p.resolve()] if p.is_absolute() else [(wb_res / p).resolve(), (root_res / p).resolve()]
    for cand in candidates:
        in_root = cand == root_res or root_res in cand.parents
        if in_root and cand.exists() and cand.is_file():
            return cand
    return None


def collect_mark_image_paths(
    marks: Sequence[Dict[str, Any]],
    root_dir: Path,
) -> List[Tuple[int, Path]]:
    """Collect existing cropped PNG screenshot paths attached to Marks as (mark_no, abs_path) pairs."""
    out: List[Tuple[int, Path]] = []
    seen: set[str] = set()
    for m in marks:
        p = _resolve_mark_thumbnail_path(root_dir, str(m.get("thumbnail_path") or ""))
        if p is None:
            continue
        key = str(p).lower()
        if key not in seen:
            seen.add(key)
            out.append((int(m.get("mark_no") or 0), p))
    return out


def compose_batch_marks_checklist(
    marks: Sequence[Dict[str, Any]],
    root_dir: Path,
    *,
    include_local_paths: bool = True,
) -> str:
    """Group marks by file, sort by start_line, and emit a structured Checklist prompt."""
    if not marks:
        return ""

    by_file: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for m in marks:
        by_file[m["file"]].append(m)

    sections: List[str] = [
        f"[Batch Revision Checklist — {len(marks)} Marked Items]",
        "Address EVERY checklist item below in this single staging pass. Preserve existing \\label, \\cite, and custom macros.",
    ]

    for rel_file in sorted(by_file.keys()):
        items = sorted(by_file[rel_file], key=lambda x: (int(x["start_line"]), int(x["mark_no"])))
        file_lines: List[str] = []
        fp = (root_dir / rel_file).resolve()
        if fp.exists() and fp.is_file():
            file_lines = fp.read_text(encoding="utf-8", errors="ignore").splitlines()

        sections.append(f"\n### File: `{rel_file}`")
        for m in items:
            s_line = int(m["start_line"])
            e_line = int(m["end_line"])
            stale_tag = " [WARNING: anchor text drifted, verify lines]" if m.get("anchor_stale") else ""
            anchor = m.get("raw_tex") or ""
            if not anchor and file_lines:
                anchor = "\n".join(file_lines[max(0, s_line - 1) : min(len(file_lines), e_line)])
            thumb_line = ""
            tp = _resolve_mark_thumbnail_path(root_dir, str(m.get("thumbnail_path") or ""))
            if tp is not None:
                if include_local_paths:
                    thumb_line = f"  - Visual Crop Screenshot: `{tp}`\n"
                else:
                    thumb_line = f"  - Visual Crop Screenshot: [attached image for Mark #{m['mark_no']}]\n"
            sections.append(
                f"- [ ] **Mark #{m['mark_no']}** (Lines {s_line}-{e_line}, source: {m['source']}){stale_tag}\n"
                f"  - Instruction: {m['instruction']}\n"
                f"{thumb_line}"
                f"  - Anchor LaTeX:\n"
                f"```latex\n{anchor[:2000]}\n```"
            )

    return "\n".join(sections)


def enrich_marks_for_mcp(
    marks: Sequence[Dict[str, Any]],
    root_dir: Path,
    include_context: bool = True,
) -> List[Dict[str, Any]]:
    """Attach surrounding LaTeX lines to marks for external MCP consumers like T3 Code."""
    enriched: List[Dict[str, Any]] = []
    file_cache: Dict[str, List[str]] = {}
    for m in marks:
        item = dict(m)
        if include_context:
            rel_file = m["file"]
            if rel_file not in file_cache:
                fp = (root_dir / rel_file).resolve()
                file_cache[rel_file] = (
                    fp.read_text(encoding="utf-8", errors="ignore").splitlines()
                    if fp.exists() and fp.is_file()
                    else []
                )
            lines = file_cache[rel_file]
            if lines:
                s = max(1, int(m["start_line"]) - 4)
                e = min(len(lines), int(m["end_line"]) + 4)
                item["surrounding_tex"] = "\n".join(f"{idx}: {lines[idx - 1]}" for idx in range(s, e + 1))
            else:
                item["surrounding_tex"] = ""
        enriched.append(item)
    return enriched

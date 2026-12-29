"""SyncTeX bidirectional mapping backed by .synctex.gz Input: header table and fuzzy text anchoring."""
from __future__ import annotations

import asyncio
import gzip
import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from rapidfuzz import fuzz

from app.models.schemas import HighlightBox, SyncForwardResponse, SyncReverseResponse
from app.services.process_utils import build_clean_env, decode_process_output, resolve_command

_INPUT_HEADER_RE = re.compile(r"^Input:(\d+):(.+)$")
_LIGATURE_MAP = str.maketrans({
    "\ufb00": "ff",
    "\ufb01": "fi",
    "\ufb02": "fl",
    "\ufb03": "ffi",
    "\ufb04": "ffl",
    "\u2013": "-",
    "\u2014": "-",
    "\u2018": "'",
    "\u2019": "'",
    "\u201c": '"',
    "\u201d": '"',
})


def _norm_key(path_str: str) -> str:
    s = path_str.replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s.lower() if os.name == "nt" else s


class SynctexIndex:
    """Bidirectional mapping between canonical project relative paths and exact .synctex.gz Input: strings."""

    def __init__(self, root_dir: Path) -> None:
        self.root_dir = root_dir.resolve()
        self.rel_to_raw: Dict[str, str] = {}
        self.raw_to_rel: Dict[str, str] = {}
        self.raw_inputs: List[str] = []

    def load(self, synctex_path: Path) -> None:
        self.rel_to_raw.clear()
        self.raw_to_rel.clear()
        self.raw_inputs.clear()
        if not synctex_path.exists():
            return

        opener = gzip.open if synctex_path.suffix == ".gz" else open
        try:
            with opener(synctex_path, "rb") as fh:
                for raw_line in fh:
                    # Scan the whole file for Input: records because TeX emits Input: lazily
                    # when \input chapters are opened on later pages (after '{1').
                    if not raw_line.startswith(b"Input:"):
                        continue
                    line = decode_process_output(raw_line).strip()
                    m = _INPUT_HEADER_RE.match(line)
                    if not m:
                        continue
                    raw_path = m.group(2).strip()
                    self.raw_inputs.append(raw_path)
                    rel = self._canonicalize_to_rel(raw_path)
                    if rel:
                        self.rel_to_raw[_norm_key(rel)] = raw_path
                        self.raw_to_rel[_norm_key(raw_path)] = rel
        except OSError:
            return

    def _canonicalize_to_rel(self, raw_path: str) -> Optional[str]:
        cleaned = raw_path.replace("\\", "/")
        p = Path(cleaned)
        try:
            resolved = p.resolve() if p.is_absolute() else (self.root_dir / p).resolve()
            rel = resolved.relative_to(self.root_dir)
            return rel.as_posix()
        except Exception:
            # Handle paths like './sections/intro.tex' even if drive casing differs
            try:
                norm_root = os.path.normcase(str(self.root_dir))
                norm_cand = os.path.normcase(str(p if p.is_absolute() else self.root_dir / p))
                norm_cand = os.path.normpath(norm_cand)
                if norm_cand.startswith(norm_root + os.sep):
                    rel_part = norm_cand[len(norm_root) + 1 :]
                    return Path(rel_part).as_posix()
            except Exception:
                pass
            return None

    def to_synctex_input(self, rel_file: str) -> str:
        """Return exact Input: path string recorded in .synctex.gz for synctex view."""
        key = _norm_key(rel_file)
        if key in self.rel_to_raw:
            return self.rel_to_raw[key]
        # Fallback: match by basename if unique
        target_name = Path(rel_file).name.lower()
        matches = [raw for k, raw in self.rel_to_raw.items() if Path(k).name.lower() == target_name]
        if len(matches) == 1:
            return matches[0]
        return (self.root_dir / rel_file).as_posix()

    def from_synctex_input(self, raw_input: str) -> Optional[str]:
        key = _norm_key(raw_input)
        if key in self.raw_to_rel:
            return self.raw_to_rel[key]
        return self._canonicalize_to_rel(raw_input)


def _strip_tex_for_fuzzy(text: str) -> str:
    text = text.translate(_LIGATURE_MAP)
    text = re.sub(r"(?<!\\)%.*$", "", text, flags=re.MULTILINE)
    text = re.sub(r"\\(?:cite|ref|eqref|autoref|cref|label)\*?(?:\[[^\]]*\])?\{[^}]*\}", " ", text)
    text = re.sub(r"\\[a-zA-Z@]+\*?", " ", text)
    text = re.sub(r"[{}~$^_\\\[\]]", " ", text)
    text = re.sub(r"\s+", " ", text).strip().lower()
    return text


def _parse_synctex_edit_records(output: str) -> List[Tuple[str, int]]:
    records: List[Tuple[str, int]] = []
    cur_input: Optional[str] = None
    cur_line: Optional[int] = None
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if line.startswith("Input:"):
            cur_input = line[len("Input:") :].strip()
        elif line.startswith("Line:"):
            try:
                cur_line = int(line[len("Line:") :].strip())
            except ValueError:
                cur_line = None
            if cur_input is not None and cur_line is not None and cur_line > 0:
                records.append((cur_input, cur_line))
                cur_input = None
                cur_line = None
    return records


def _parse_synctex_view_boxes(output: str) -> List[HighlightBox]:
    boxes: List[HighlightBox] = []
    cur: Dict[str, float] = {}
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if line.startswith("Page:"):
            if all(k in cur for k in ("page", "h", "v", "W", "H")):
                boxes.append(
                    HighlightBox(
                        page=int(cur["page"]),
                        left=cur["h"],
                        top=max(0.0, cur["v"] - cur["H"]),
                        width=max(4.0, cur["W"]),
                        height=max(8.0, cur["H"]),
                    )
                )
            cur = {}
            try:
                cur["page"] = float(line.split(":", 1)[1].strip())
            except ValueError:
                pass
        elif line.startswith(("h:", "v:", "W:", "H:")):
            key, val = line.split(":", 1)
            try:
                cur[key] = float(val.strip())
            except ValueError:
                pass
    if all(k in cur for k in ("page", "h", "v", "W", "H")):
        boxes.append(
            HighlightBox(
                page=int(cur["page"]),
                left=cur["h"],
                top=max(0.0, cur["v"] - cur["H"]),
                width=max(4.0, cur["W"]),
                height=max(8.0, cur["H"]),
            )
        )
    return boxes


async def _run_synctex(args: Sequence[str], cwd: Path, synctex_bin: str = "synctex") -> str:
    argv = resolve_command(synctex_bin, args)
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd),
        env=build_clean_env(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_b, _ = await asyncio.wait_for(proc.communicate(), timeout=10.0)
    return decode_process_output(stdout_b)


async def forward_sync(
    *,
    root_dir: Path,
    build_dir: Path,
    pdf_path: Path,
    synctex_index: SynctexIndex,
    rel_file: str,
    line: int,
    synctex_bin: str = "synctex",
) -> SyncForwardResponse:
    if not pdf_path.exists():
        return SyncForwardResponse(found=False)

    exact_input = synctex_index.to_synctex_input(rel_file)
    try:
        out = await _run_synctex(
            [
                "view",
                "-i",
                f"{max(1, line)}:0:{exact_input}",
                "-o",
                str(pdf_path),
                "-d",
                str(build_dir),
            ],
            cwd=root_dir,
            synctex_bin=synctex_bin,
        )
    except Exception:
        return SyncForwardResponse(found=False)

    boxes = _parse_synctex_view_boxes(out)
    return SyncForwardResponse(found=bool(boxes), boxes=boxes[:12])


def _anchor_range_with_fuzzy_text(
    lines: List[str],
    approx_start: int,
    approx_end: int,
    selected_text: str,
) -> Tuple[int, int, float]:
    """Refine SyncTeX line range using fuzzy matching inside a small local window."""
    if not lines:
        return approx_start, approx_end, 0.0
    total = len(lines)
    s_line = max(1, min(approx_start, total))
    e_line = max(s_line, min(approx_end, total))
    clean_sel = _strip_tex_for_fuzzy(selected_text)
    if len(clean_sel) < 6:
        return s_line, e_line, 0.7

    win_start = max(1, s_line - 6)
    win_end = min(total, e_line + 6)
    best_score = 0.0
    best_range = (s_line, e_line)

    # Search contiguous line spans in local window (up to 12 lines)
    max_span = min(12, win_end - win_start + 1)
    for start in range(win_start, win_end + 1):
        for span in range(1, max_span + 1):
            end = start + span - 1
            if end > win_end:
                break
            candidate = _strip_tex_for_fuzzy("\n".join(lines[start - 1 : end]))
            if not candidate:
                continue
            score = fuzz.partial_ratio(clean_sel, candidate) / 100.0
            # Slight preference for tighter spans near SyncTeX hint
            dist_penalty = abs(start - s_line) * 0.015 + span * 0.005
            adj = score - dist_penalty
            if adj > best_score:
                best_score = adj
                best_range = (start, end)

    if best_score >= 0.55:
        return best_range[0], best_range[1], min(1.0, round(best_score + 0.05, 2))
    return s_line, e_line, 0.6


async def reverse_sync(
    *,
    root_dir: Path,
    build_dir: Path,
    pdf_path: Path,
    synctex_index: SynctexIndex,
    page: int,
    x: float,
    y: float,
    end_page: Optional[int] = None,
    end_x: Optional[float] = None,
    end_y: Optional[float] = None,
    selected_text: str = "",
    blocks: Sequence[dict] = (),
    synctex_bin: str = "synctex",
) -> SyncReverseResponse:
    if not pdf_path.exists():
        return SyncReverseResponse(found=False)

    async def _query_point(p: int, px: float, py: float) -> Optional[Tuple[str, int]]:
        try:
            out = await _run_synctex(
                [
                    "edit",
                    "-o",
                    f"{p}:{px:.2f}:{py:.2f}:{pdf_path}",
                    "-d",
                    str(build_dir),
                ],
                cwd=root_dir,
                synctex_bin=synctex_bin,
            )
        except Exception:
            return None
        for raw_input, lno in _parse_synctex_edit_records(out):
            rel = synctex_index.from_synctex_input(raw_input)
            if rel and (root_dir / rel).exists():
                return rel, lno
        return None

    hit_start = await _query_point(page, x, y)
    hit_end = None
    if end_page is not None and end_x is not None and end_y is not None:
        hit_end = await _query_point(end_page, end_x, end_y)

    if not hit_start and not hit_end:
        return SyncReverseResponse(found=False)

    rel_file, start_line = hit_start or hit_end  # type: ignore[misc]
    end_line = start_line
    if hit_end and hit_end[0] == rel_file:
        start_line, end_line = sorted((start_line, hit_end[1]))

    file_path = root_dir / rel_file
    file_lines = file_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    start_line, end_line, confidence = _anchor_range_with_fuzzy_text(
        file_lines, start_line, end_line, selected_text
    )

    # Locate enclosing parsed block & classify precision: exact | block | ambiguous
    matched_block_id = ""
    matched_block_kind = ""
    raw_tex = "\n".join(file_lines[start_line - 1 : end_line])
    surrounding_start = max(1, start_line - 6)
    surrounding_end = min(len(file_lines), end_line + 6)
    snapped_env_kinds = {"equation", "figure", "table", "opaque"}

    for idx, blk in enumerate(blocks):
        if blk["file"] == rel_file and blk["start_line"] <= start_line <= blk["end_line"]:
            matched_block_id = blk["block_id"]
            matched_block_kind = str(blk.get("kind", ""))
            # Equation / figure / table / opaque environments always snap to the full block
            if matched_block_kind in snapped_env_kinds:
                start_line = blk["start_line"]
                end_line = blk["end_line"]
            elif end_line - start_line <= 1 and confidence < 0.78:
                start_line = min(start_line, blk["start_line"])
                end_line = max(end_line, blk["end_line"])
            raw_tex = "\n".join(file_lines[start_line - 1 : end_line])
            prev_blk = blocks[idx - 1] if idx > 0 and blocks[idx - 1]["file"] == rel_file else None
            next_blk = blocks[idx + 1] if idx + 1 < len(blocks) and blocks[idx + 1]["file"] == rel_file else None
            surrounding_start = prev_blk["start_line"] if prev_blk else max(1, blk["start_line"] - 5)
            surrounding_end = next_blk["end_line"] if next_blk else min(len(file_lines), blk["end_line"] + 5)
            break

    if matched_block_kind in snapped_env_kinds:
        conf_level = "block"
        conf_reason = f"已自动吸附至 {matched_block_kind} 整块"
    elif confidence >= 0.78 and not (hit_end and hit_end[0] != rel_file):
        conf_level = "exact"
        conf_reason = "精确源码行级定位"
    elif matched_block_id and confidence >= 0.55:
        conf_level = "block"
        conf_reason = "按所在段落整块定位"
    else:
        conf_level = "ambiguous"
        conf_reason = "存在跨栏/宏展开或模糊匹配，请确认目标行范围"

    surrounding_tex = "\n".join(file_lines[surrounding_start - 1 : surrounding_end])
    return SyncReverseResponse(
        found=True,
        file=rel_file,
        start_line=start_line,
        end_line=end_line,
        block_id=matched_block_id,
        raw_tex=raw_tex,
        surrounding_tex=surrounding_tex,
        confidence=conf_level,  # type: ignore[arg-type]
        confidence_score=confidence,
        confidence_reason=conf_reason,
    )


async def reverse_sync_region(
    *,
    root_dir: Path,
    build_dir: Path,
    pdf_path: Path,
    synctex_index: SynctexIndex,
    page: int,
    left: float,
    top: float,
    width: float,
    height: float,
    blocks: Sequence[dict] = (),
    synctex_bin: str = "synctex",
) -> SyncReverseResponse:
    """Reverse-sync a dragged PDF region box (e.g. figure/table/equation) by sampling points inside it."""
    if not pdf_path.exists():
        return SyncReverseResponse(found=False)

    w = max(4.0, width)
    h = max(4.0, height)
    sample_points = [
        (left + w * 0.5, top + h * 0.5),
        (left + w * 0.25, top + h * 0.25),
        (left + w * 0.75, top + h * 0.75),
        (left + w * 0.25, top + h * 0.75),
        (left + w * 0.75, top + h * 0.25),
        # Also sample slightly below/above center to catch figure/table captions near graphics
        (left + w * 0.5, top + h * 0.92),
        (left + w * 0.5, top + h * 0.08),
    ]

    hits: List[Tuple[str, int]] = []
    for px, py in sample_points:
        try:
            out = await _run_synctex(
                [
                    "edit",
                    "-o",
                    f"{page}:{px:.2f}:{py:.2f}:{pdf_path}",
                    "-d",
                    str(build_dir),
                ],
                cwd=root_dir,
                synctex_bin=synctex_bin,
            )
        except Exception:
            continue
        for raw_input, lno in _parse_synctex_edit_records(out):
            rel = synctex_index.from_synctex_input(raw_input)
            if rel and (root_dir / rel).exists():
                hits.append((rel, lno))
                break

    if not hits:
        return SyncReverseResponse(found=False)

    # Prefer the file with the most hits
    file_counts: Dict[str, int] = {}
    for rf, _ in hits:
        file_counts[rf] = file_counts.get(rf, 0) + 1
    rel_file = max(file_counts.keys(), key=lambda f: file_counts[f])
    lines_hit = sorted({lno for rf, lno in hits if rf == rel_file})

    priority_kinds = {"figure", "table", "equation", "opaque"}
    matched_blk = None
    # 1. Prefer enclosing figure/table/equation block
    for lno in lines_hit:
        for blk in blocks:
            if (
                blk["file"] == rel_file
                and blk.get("kind") in priority_kinds
                and blk["start_line"] <= lno <= blk["end_line"]
            ):
                matched_blk = blk
                break
        if matched_blk:
            break

    # 2. Otherwise fall back to any enclosing block
    if not matched_blk:
        for lno in lines_hit:
            for blk in blocks:
                if blk["file"] == rel_file and blk["start_line"] <= lno <= blk["end_line"]:
                    matched_blk = blk
                    break
            if matched_blk:
                break

    file_lines = (root_dir / rel_file).read_text(encoding="utf-8", errors="ignore").splitlines()
    total = len(file_lines)

    if matched_blk:
        start_line = int(matched_blk["start_line"])
        end_line = int(matched_blk["end_line"])
        block_id = str(matched_blk["block_id"])
        kind = str(matched_blk.get("kind", "block"))
        conf_level = "block"
        conf_reason = f"区域框选已吸附至 {kind} 块"
    else:
        start_line = max(1, min(lines_hit))
        end_line = min(total, max(lines_hit))
        block_id = ""
        conf_level = "ambiguous"
        conf_reason = "框选区域跨越多行，请核对源码起止行"

    raw_tex = "\n".join(file_lines[start_line - 1 : end_line])
    sur_start = max(1, start_line - 5)
    sur_end = min(total, end_line + 5)
    surrounding_tex = "\n".join(file_lines[sur_start - 1 : sur_end])
    region_box = HighlightBox(page=page, left=left, top=top, width=w, height=h)

    return SyncReverseResponse(
        found=True,
        file=rel_file,
        start_line=start_line,
        end_line=end_line,
        block_id=block_id,
        raw_tex=raw_tex,
        surrounding_tex=surrounding_tex,
        confidence=conf_level,  # type: ignore[arg-type]
        confidence_score=0.85 if matched_blk else 0.5,
        confidence_reason=conf_reason,
        pdf_boxes=[region_box],
    )

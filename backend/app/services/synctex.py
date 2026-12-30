"""SyncTeX bidirectional mapping backed by .synctex.gz Input: header table and fuzzy text anchoring."""
from __future__ import annotations

import asyncio
import gzip
import math
import os
import re
from dataclasses import dataclass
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


_HBOX = re.compile(rb"^\((\d{1,10}),(\d{1,10})(?:,\d+)?:(-?\d{1,12}),(-?\d{1,12}):(\d{1,12}),(\d{1,12}),(-?\d{1,12})$")
_LEAF = re.compile(rb"^[kgxh](\d{1,10}),(\d{1,10})[,:]")
_SP_TO_PDF = 72 / (72.27 * 65536)


@dataclass(slots=True)
class _TextRow:
    page: int
    owner: int
    left: float
    top: float
    width: float
    height: float
    first: int = 0
    last: int = 0
    file: str = ""


class _RowReader:
    """Collect line-sized horizontal boxes during the existing SyncTeX header scan."""

    def __init__(self):
        self.rows: Dict[int, List[_TextRow]] = {}
        self.page = self.depth = self.row_depth = self.tag = self.count = 0
        self.current: Optional[_TextRow] = None
        self.sources: Dict[int, List[int]] = {}
        self.enabled = True

    def feed(self, raw: bytes) -> None:
        if not self.enabled:
            return
        kind = raw[:1]
        if kind == b"{":
            number = raw[1:].strip()
            self.page = int(number) if number.isdigit() and len(number) <= 8 else 0
            self.depth = 0
            self.current = None
        elif kind == b"}":
            self.page = 0
        elif not self.page:
            # Nonstandard offsets/magnifications and post-processing require the CLI.
            if raw.startswith((b"SyncTeX Version:", b"Magnification:", b"Unit:", b"X Offset:", b"Y Offset:")):
                if raw.strip() not in (b"SyncTeX Version:1", b"Magnification:1000", b"Unit:1", b"X Offset:0", b"Y Offset:0"):
                    self.enabled = False
                    self.rows.clear()
        elif kind == b"(":
            self.depth += 1
            if self.current:
                return
            if self.count >= 100_000:
                self.enabled = False
                self.rows.clear()
                return
            match = _HBOX.match(raw.rstrip())
            if not match:
                return
            tag, owner, x, y, w, h, d = map(int, match.groups())
            left, top, width, height = (v * _SP_TO_PDF for v in (x, y-h, w, h+d))
            if 4 <= height <= 30 and width >= 12 and top >= 0:
                self.tag, self.row_depth = tag, self.depth
                self.sources.clear()
                self.current = _TextRow(self.page, owner, left, top, width, height)
        elif kind == b")":
            if self.current and self.depth == self.row_depth:
                # At an input boundary, TeX can close the last paragraph with
                # the tag of the NEXT chapter. Prefer the actual text nodes.
                tag = self.tag
                if self.sources:
                    tag, (_, first, last) = max(self.sources.items(), key=lambda item: item[1][0])
                    self.current.first, self.current.last = first, last
                    if tag != self.tag:
                        self.current.owner = 0
                self.rows.setdefault(tag, []).append(self.current)
                self.count += 1
                self.current = None
            self.depth = max(0, self.depth - 1)
        elif self.current and (m := _LEAF.match(raw)):
            # TeX assigns the paragraph terminator to the enclosing box. Glyphs,
            # glue and kern nodes carry the actual source lines.
            tag, line = int(m[1]), int(m[2])
            if line and (tag != self.tag or line != self.current.owner):
                if tag not in self.sources and len(self.sources) >= 32:
                    return
                stats = self.sources.setdefault(tag, [0, line, line])
                stats[0] += 1
                stats[1] = min(stats[1], line)
                stats[2] = max(stats[2], line)


class SynctexIndex:
    """Bidirectional mapping between canonical project relative paths and exact .synctex.gz Input: strings."""

    def __init__(self, root_dir: Path) -> None:
        self.root_dir = root_dir.resolve()
        self.rel_to_raw: Dict[str, str] = {}
        self.raw_to_rel: Dict[str, str] = {}
        self.raw_inputs: List[str] = []
        self._rows: Dict[str, List[_TextRow]] = {}
        self._rows_by_page: Dict[int, List[_TextRow]] = {}
        self.rows_enabled: bool = False

    def load(self, synctex_path: Path) -> None:
        self.rel_to_raw.clear()
        self.raw_to_rel.clear()
        self.raw_inputs.clear()
        self._rows.clear()
        self._rows_by_page.clear()
        self.rows_enabled = False
        if not synctex_path.exists():
            return

        opener = gzip.open if synctex_path.suffix == ".gz" else open
        reader = _RowReader()
        files: Dict[int, str] = {}
        rel_by_tag: Dict[int, str] = {}
        try:
            with opener(synctex_path, "rb") as fh:
                for raw_line in fh:
                    # Scan the whole file for Input: records because TeX emits Input: lazily
                    # when \input chapters are opened on later pages (after '{1').
                    if not raw_line.startswith(b"Input:"):
                        reader.feed(raw_line)
                        continue
                    line = decode_process_output(raw_line).strip()
                    m = _INPUT_HEADER_RE.match(line)
                    if not m:
                        continue
                    raw_path = m.group(2).strip()
                    self.raw_inputs.append(raw_path)
                    rel = self._canonicalize_to_rel(raw_path)
                    if rel:
                        tag_id = int(m[1])
                        files[tag_id] = _norm_key(rel)
                        rel_by_tag[tag_id] = rel
                        self.rel_to_raw[_norm_key(rel)] = raw_path
                        self.raw_to_rel[_norm_key(raw_path)] = rel
        except (OSError, EOFError, ValueError):
            return
        self.rows_enabled = reader.enabled and bool(reader.rows)
        for tag, rows in reader.rows.items():
            if tag in files:
                canonical_rel = rel_by_tag[tag]
                self._rows.setdefault(files[tag], []).extend(rows)
                for row in rows:
                    row.file = canonical_rel
                    self._rows_by_page.setdefault(row.page, []).append(row)
        for page_rows in self._rows_by_page.values():
            page_rows.sort(key=lambda r: (r.top, r.left))

    def block_anchor(self, rel_file: str, start: int, end: int) -> Tuple[int, float]:
        """Return (pdf_page, pdf_top) of the first SyncTeX line box belonging to [start, end]."""
        if start <= 0:
            return 0, 0.0
        end_eff = max(start, end)
        for row in self._rows.get(_norm_key(rel_file), ()):
            if row.first:
                match = start <= row.last and row.first <= end_eff
            else:
                match = start <= row.owner <= end_eff
            if match:
                return row.page, round(row.top, 2)
        return 0, 0.0

    @staticmethod
    def _row_line_at_x(row: _TextRow, x: float) -> int:
        if row.first:
            if row.last > row.first and row.width > 0:
                frac = min(1.0, max(0.0, (x - row.left) / row.width))
                return row.first + round(frac * (row.last - row.first))
            return row.first
        return row.owner

    def reverse_lookup_point(
        self, page: int, x: float, y: float, root_dir: Path
    ) -> Optional[Tuple[str, int]]:
        """In-memory geometric reverse SyncTeX lookup (<1 ms, 0 subprocesses)."""
        if not self.rows_enabled:
            return None
        rows = self._rows_by_page.get(page)
        if not rows:
            return None

        best_hit: Optional[Tuple[float, _TextRow]] = None
        best_near: Optional[Tuple[float, _TextRow]] = None
        pad = 2.5

        for row in rows:
            if not row.file:
                continue
            line = row.first or row.owner
            if line <= 0:
                continue
            r_right = row.left + row.width
            r_bottom = row.top + row.height
            if row.left - pad <= x <= r_right + pad and row.top - pad <= y <= r_bottom + pad:
                cy = row.top + row.height * 0.5
                score = abs(cy - y)
                if best_hit is None or score < best_hit[0]:
                    best_hit = (score, row)
            elif best_hit is None:
                dx = max(0.0, row.left - x, x - r_right)
                dy = max(0.0, row.top - y, y - r_bottom)
                # Penalize horizontal distance more strongly to respect multi-column gutters
                dist = math.hypot(dx * 1.5, dy)
                if dist <= 36.0 and (best_near is None or dist < best_near[0]):
                    best_near = (dist, row)

        chosen = best_hit[1] if best_hit is not None else (best_near[1] if best_near is not None else None)
        if chosen is None:
            return None
        if not (root_dir / chosen.file).exists():
            return None
        lno = self._row_line_at_x(chosen, x)
        if lno <= 0:
            return None
        return chosen.file, lno

    def reverse_lookup_region(
        self, page: int, left: float, top: float, width: float, height: float, root_dir: Path
    ) -> List[Tuple[str, int]]:
        """In-memory geometric intersection lookup for a dragged PDF rectangle (<1 ms, 0 subprocesses)."""
        if not self.rows_enabled:
            return []
        rows = self._rows_by_page.get(page)
        if not rows:
            return []

        right = left + max(4.0, width)
        bottom = top + max(4.0, height)
        hits: List[Tuple[str, int]] = []
        existing_cache: Dict[str, bool] = {}

        def _file_exists(rel: str) -> bool:
            cached = existing_cache.get(rel)
            if cached is None:
                cached = (root_dir / rel).exists()
                existing_cache[rel] = cached
            return cached

        for row in rows:
            if not row.file:
                continue
            r_right = row.left + row.width
            r_bottom = row.top + row.height
            if row.left <= right and r_right >= left and row.top <= bottom and r_bottom >= top:
                if not _file_exists(row.file):
                    continue
                if row.first:
                    hits.append((row.file, row.first))
                    if row.last > row.first:
                        hits.append((row.file, row.last))
                elif row.owner > 0:
                    hits.append((row.file, row.owner))

        if hits:
            return hits

        # Nearest horizontally-overlapping line (e.g. figure caption directly above/below graphic)
        best_near: Optional[Tuple[float, _TextRow]] = None
        for row in rows:
            if not row.file:
                continue
            r_right = row.left + row.width
            r_bottom = row.top + row.height
            h_overlap = min(right, r_right) - max(left, row.left)
            if h_overlap < -12.0:
                continue
            dy = max(0.0, row.top - bottom, top - r_bottom)
            if dy <= 28.0 and (best_near is None or dy < best_near[0]):
                if _file_exists(row.file):
                    best_near = (dy, row)

        if best_near is not None:
            row = best_near[1]
            lno = row.first or row.owner
            if lno > 0:
                return [(row.file, lno)]
        return []

    def paragraph_boxes(self, rel_file: str, start: int, end: int) -> List[HighlightBox]:
        boxes = []
        previous = None
        for row in self._rows.get(_norm_key(rel_file), ()):
            if row.first:
                match = start <= row.last and row.first <= end
            else:
                # A final one-word line can contain only the paragraph's closing glue.
                continuation = (previous is not None and row.owner == previous.owner
                                and previous.page == row.page and abs(previous.left - row.left) < 1
                                and 0 < row.top - previous.top < 2.5 * previous.height)
                match = start <= row.owner <= end or continuation
            previous = row if match else None
            if match:
                boxes.append(HighlightBox(page=row.page, left=row.left, top=row.top,
                                          width=row.width, height=row.height))
                if len(boxes) >= 512:
                    break
        return boxes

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
    seen = set()
    for record in re.split(r"(?m)^\s*Page:", output)[1:]:
        fields = record.strip().splitlines()
        if not fields:
            continue
        try:
            page = int(fields[0])
            values = {key: float(value) for key, value in re.findall(r"(?m)^\s*([hyvWH]):(.*)$", record)}
            left, bottom, width, height = (values[k] for k in ("h", "v", "W", "H"))
        except (ValueError, KeyError):
            continue
        if page < 1 or not all(map(math.isfinite, values.values())) or width <= 0:
            continue
        if height > 36:
            # 'view' sometimes reports an enclosing column, repeated for each
            # baseline. Keep just a line around y, never tint an entire column.
            if "y" not in values:
                continue
            bottom, height = values["y"] + 2, 11
        top = max(0.0, bottom - height)
        key = (page, round(left, 1), round(top, 1), round(width, 1))
        if key not in seen:
            boxes.append(HighlightBox(page=page, left=left, top=top,
                                      width=max(4.0, width), height=max(8.0, height)))
            seen.add(key)
    return sorted(boxes, key=lambda b: (b.page, b.left, b.top))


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
    end_line: Optional[int] = None,
    synctex_bin: str = "synctex",
) -> SyncForwardResponse:
    if not pdf_path.exists():
        return SyncForwardResponse(found=False)

    if end_line is not None and end_line >= line > 0:
        rows = synctex_index.paragraph_boxes(rel_file, line, end_line)
        if rows:
            return SyncForwardResponse(found=True, boxes=rows)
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

    has_end = end_page is not None and end_x is not None and end_y is not None
    hit_start = synctex_index.reverse_lookup_point(page, x, y, root_dir)
    hit_end: Optional[Tuple[str, int]] = (
        synctex_index.reverse_lookup_point(end_page, end_x, end_y, root_dir)  # type: ignore[arg-type]
        if has_end
        else None
    )

    # Fall back to external synctex CLI only when in-memory index is disabled or missed;
    # run both endpoint queries in parallel via asyncio.gather when needed.
    cli_tasks = []
    need_start_cli = hit_start is None
    need_end_cli = has_end and hit_end is None
    if need_start_cli:
        cli_tasks.append(_query_point(page, x, y))
    if need_end_cli:
        cli_tasks.append(_query_point(end_page, end_x, end_y))  # type: ignore[arg-type]
    if cli_tasks:
        cli_results = await asyncio.gather(*cli_tasks)
        idx = 0
        if need_start_cli:
            hit_start = cli_results[idx]
            idx += 1
        if need_end_cli:
            hit_end = cli_results[idx]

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
    hits: List[Tuple[str, int]] = synctex_index.reverse_lookup_region(page, left, top, w, h, root_dir)

    if not hits:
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

        async def _query_sample(px: float, py: float) -> Optional[Tuple[str, int]]:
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
                return None
            for raw_input, lno in _parse_synctex_edit_records(out):
                rel = synctex_index.from_synctex_input(raw_input)
                if rel and (root_dir / rel).exists():
                    return (rel, lno)
            return None

        results = await asyncio.gather(*(_query_sample(px, py) for px, py in sample_points))
        hits = [r for r in results if r is not None]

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

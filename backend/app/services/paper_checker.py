"""Zero-token deterministic static LaTeX checker for /check and Build Inspector."""
from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from app.config import WORKBENCH_DIR_NAME
from app.models.schemas import CompileResult
from app.services.bibtex_parser import parse_project_bib_entries

_COMMENT_STRIP_RE = re.compile(r"(?<!\\)%.*$")
_CITE_RE = re.compile(r"\\(?:cite|citep|citet|autocite|textcite|parencite|footcite|nocite)\*?(?:\[[^\]]*\])*\{([^}]+)\}")
_REF_RE = re.compile(r"\\(?:ref|eqref|autoref|cref|Cref|pageref|nameref|vref)\*?\{([^}]+)\}")
_LABEL_RE = re.compile(r"\\label\{([^}]+)\}")
_ENV_BEGIN_RE = re.compile(r"\\begin\{(figure\*?|table\*?)\}")
_ENV_END_RE = re.compile(r"\\end\{(figure\*?|table\*?)\}")
_ACRO_DECL_RE = re.compile(r"\\(?:newacronym|acro|DeclareAcronym)\{([^}]+)\}")
_UPPER_ACRO_RE = re.compile(r"\b([A-Z]{2,6})\b")

# Common standard abbreviations / Roman numerals / units / LaTeX tokens that do not require first-use expansion
_IGNORE_ACRO = {
    "II", "III", "IV", "VI", "VII", "VIII", "IX", "XI", "XII",
    "AI", "ML", "DL", "CPU", "GPU", "TPU", "RAM", "ROM", "SSD", "HDD", "IO", "OS",
    "API", "URL", "URI", "HTTP", "HTTPS", "TCP", "UDP", "IP", "DNS", "SSH", "CLI", "GUI", "IDE",
    "PDF", "PNG", "JPG", "SVG", "CSV", "JSON", "YAML", "XML", "HTML", "CSS", "SQL", "UTF", "ASCII",
    "IEEE", "ACM", "CVPR", "ICML", "ICLR", "AAAI", "ISCA", "OSDI", "SOSP", "SIGMOD", "VLDB", "SIGCOMM",
    "US", "UK", "EU", "CN", "MIT", "ETH", "CMU", "NYU", "UCLA", "RGB", "FPS", "Hz", "MHz", "GHz",
    "KB", "MB", "GB", "TB", "MS", "NS", "PS", "MW", "UW", "NW", "DB", "ID", "OK", "VS", "EQ", "FIG", "TAB", "SEC",
    "NO", "YES", "OR", "AND", "NOT", "IF", "IN", "ON", "AT", "TO", "BY", "OF", "AS", "IS", "IT", "WE", "AN",
    "SOTA", "IC", "2D", "3D", "4D", "FP16", "FP32", "BF16", "INT8", "INT4",
}


def _strip_comments(line: str) -> str:
    return _COMMENT_STRIP_RE.sub("", line)


def _strip_math_and_commands(text: str) -> str:
    # Remove inline math and LaTeX commands before scanning prose acronyms
    cleaned = re.sub(r"\$[^$]*\$", " ", text)
    cleaned = re.sub(r"\\(?:cite|ref|eqref|autoref|cref|label|includegraphics|input|include|usepackage|documentclass|begin|end|texttt|url)\*?(?:\[[^\]]*\])*\{[^}]*\}", " ", cleaned)
    cleaned = re.sub(r"\\[a-zA-Z]+\*?", " ", cleaned)
    return cleaned


def _iter_project_tex_files(root_dir: Path) -> List[Tuple[str, List[str]]]:
    files: List[Tuple[str, List[str]]] = []
    for p in sorted(root_dir.rglob("*.tex")):
        rel_parts = p.relative_to(root_dir).parts
        if WORKBENCH_DIR_NAME in rel_parts or ".git" in rel_parts:
            continue
        rel = p.relative_to(root_dir).as_posix()
        try:
            lines = p.read_text(encoding="utf-8", errors="ignore").splitlines()
            files.append((rel, lines))
        except OSError:
            continue
    return files


def run_static_paper_checks(
    root_dir: Path,
    *,
    last_compile: Optional[CompileResult] = None,
    page_limit: Optional[int] = None,
) -> Dict[str, Any]:
    """Run zero-token deterministic LaTeX checks and return structured CheckFinding items."""
    tex_files = _iter_project_tex_files(root_dir)
    bib_entries = parse_project_bib_entries(root_dir)
    bib_keys: Set[str] = {e["key"] for e in bib_entries}

    findings: List[Dict[str, Any]] = []
    fid_seq = 0

    def _add(
        *,
        severity: str,
        category: str,
        title: str,
        detail: str,
        file: str = "",
        start_line: int = 1,
        end_line: int = 1,
        suggested_instruction: str = "",
    ) -> None:
        nonlocal fid_seq
        fid_seq += 1
        findings.append(
            {
                "id": f"static_{fid_seq}",
                "source": "static",
                "severity": severity,
                "category": category,
                "title": title,
                "detail": detail,
                "file": file,
                "start_line": max(1, int(start_line)),
                "end_line": max(max(1, int(start_line)), int(end_line)),
                "suggested_instruction": suggested_instruction or f"修复 {title}：{detail}",
            }
        )

    # Pass 1: Collect all labels, refs, cites, float blocks, and declared acronyms
    label_locs: Dict[str, List[Tuple[str, int]]] = defaultdict(list)
    ref_uses: List[Tuple[str, str, int]] = []
    cite_uses: List[Tuple[str, str, int]] = []
    float_blocks: List[Dict[str, Any]] = []
    declared_acros: Set[str] = set()

    for rel, lines in tex_files:
        in_float: Optional[Dict[str, Any]] = None
        for idx, raw_line in enumerate(lines, start=1):
            line = _strip_comments(raw_line)
            if not line.strip():
                continue

            for m in _ACRO_DECL_RE.finditer(line):
                declared_acros.add(m.group(1).strip().upper())

            bm = _ENV_BEGIN_RE.search(line)
            if bm and in_float is None:
                in_float = {
                    "kind": bm.group(1).rstrip("*"),
                    "file": rel,
                    "start_line": idx,
                    "end_line": idx,
                    "labels": [],
                }

            for m in _LABEL_RE.finditer(line):
                lbl = m.group(1).strip()
                if lbl:
                    label_locs[lbl].append((rel, idx))
                    if in_float is not None:
                        in_float["labels"].append(lbl)

            for m in _REF_RE.finditer(line):
                for key in m.group(1).split(","):
                    k = key.strip()
                    if k:
                        ref_uses.append((k, rel, idx))

            for m in _CITE_RE.finditer(line):
                for key in m.group(1).split(","):
                    k = key.strip()
                    if k:
                        cite_uses.append((k, rel, idx))

            if in_float is not None:
                in_float["end_line"] = idx
                if _ENV_END_RE.search(line):
                    float_blocks.append(in_float)
                    in_float = None

    defined_labels = set(label_locs.keys())
    referenced_labels = {k for k, _, _ in ref_uses}

    # Check 1: Undefined \cite keys
    seen_missing_cites: Set[Tuple[str, str, int]] = set()
    for key, rel, ln in cite_uses:
        if key not in bib_keys and (key, rel, ln) not in seen_missing_cites:
            seen_missing_cites.add((key, rel, ln))
            _add(
                severity="error",
                category="undefined_cite",
                title=f"未定义文献引用 \\cite{{{key}}}",
                detail=f"{rel}:{ln} 引用了 `{key}`，但项目 .bib 文件中未找到该条目（严禁虚构文献，请核对真实引用键或补全 .bib）。",
                file=rel,
                start_line=ln,
                end_line=ln,
                suggested_instruction=f"核查 {rel} 第 {ln} 行未定义的引用 \\cite{{{key}}}，更正为 .bib 中已有的准确引用键，严禁捏造参考文献。",
            )

    # Check 2: Undefined \ref labels
    for key, rel, ln in ref_uses:
        if key not in defined_labels:
            _add(
                severity="error",
                category="undefined_ref",
                title=f"未定义交叉引用 \\ref{{{key}}}",
                detail=f"{rel}:{ln} 引用了标签 `{key}`，但全文未找到对应的 \\label{{{key}}}。",
                file=rel,
                start_line=ln,
                end_line=ln,
                suggested_instruction=f"修复 {rel} 第 {ln} 行断链引用 \\ref{{{key}}}，匹配全文实际存在的 \\label。",
            )

    # Check 3: Duplicate \label definitions
    for lbl, locs in label_locs.items():
        if len(locs) > 1:
            loc_str = ", ".join(f"{f}:{l}" for f, l in locs)
            first_f, first_l = locs[1]
            _add(
                severity="error",
                category="duplicate_label",
                title=f"重复标签 \\label{{{lbl}}}",
                detail=f"标签 `{lbl}` 重复定义了 {len(locs)} 次：{loc_str}，会导致交叉引用编号错乱。",
                file=first_f,
                start_line=first_l,
                end_line=first_l,
                suggested_instruction=f"消除重复定义的 \\label{{{lbl}}}（出现于 {loc_str}），为重复处改用唯一语义标签并同步更新对应 \\ref。",
            )

    # Check 4: Unreferenced (orphan) Figures / Tables
    for fb in float_blocks:
        lbls = fb["labels"]
        if not lbls:
            _add(
                severity="warning",
                category="orphan_float",
                title=f"{fb['kind'].capitalize()} 环境缺少 \\label",
                detail=f"{fb['file']}:{fb['start_line']}-{fb['end_line']} 中的 {fb['kind']} 没有定义 \\label，正文无法进行规范交叉引用。",
                file=fb["file"],
                start_line=fb["start_line"],
                end_line=fb["end_line"],
                suggested_instruction=f"为 {fb['file']}:{fb['start_line']}-{fb['end_line']} 的 {fb['kind']} 补充规范 \\label 并在相关正文段落添加交叉引用。",
            )
        elif not any(l in referenced_labels for l in lbls):
            lbl_txt = ", ".join(lbls)
            _add(
                severity="warning",
                category="orphan_float",
                title=f"正文未引用的孤立 {fb['kind'].capitalize()} ({lbl_txt})",
                detail=f"{fb['file']}:{fb['start_line']}-{fb['end_line']} 定义了 `{lbl_txt}`，但全文未通过 \\ref/\\autoref/\\cref 引用该图表。",
                file=fb["file"],
                start_line=fb["start_line"],
                end_line=fb["end_line"],
                suggested_instruction=f"在相应正文段落中自然补充对 {fb['kind']}（\\ref{{{lbls[0]}}}）的讨论与引用。",
            )

    # Check 5: Acronym first-use full-name check (body prose only)
    acro_first_seen: Dict[str, Tuple[str, int, bool]] = {}
    for rel, lines in tex_files:
        in_doc = not any("\\documentclass" in l for l in lines[:80])
        in_math_env = False
        for idx, raw_line in enumerate(lines, start=1):
            line = _strip_comments(raw_line)
            if "\\begin{document}" in line:
                in_doc = True
                continue
            if "\\end{document}" in line:
                break
            if not in_doc:
                continue
            if re.search(r"\\begin\{(equation|align|gather|multline|eqnarray|lstlisting|verbatim|tikzpicture)\*?\}", line):
                in_math_env = True
                continue
            if re.search(r"\\end\{(equation|align|gather|multline|eqnarray|lstlisting|verbatim|tikzpicture)\*?\}", line):
                in_math_env = False
                continue
            if in_math_env:
                continue
            if re.match(r"^\s*\\(?:title|author|section|subsection|subsubsection|paragraph)\b", line):
                continue

            prose = _strip_math_and_commands(line)
            for m in _UPPER_ACRO_RE.finditer(prose):
                token = m.group(1)
                if token in _IGNORE_ACRO or token in declared_acros:
                    continue
                if token in acro_first_seen:
                    continue
                # Check if introduced with parenthesized full form e.g. "Distributed Hash Table (DHT)" or "DHT (Distributed...)"
                before = prose[max(0, m.start() - 60) : m.start()]
                after = prose[m.end() : min(len(prose), m.end() + 45)]
                has_paren_intro = bool(
                    re.search(r"[A-Za-z]{3,}[\s\-]+[A-Za-z]{2,}\s*\(\s*$", before)
                    or re.search(r"^\s*\(\s*[A-Za-z]{3,}\s+[A-Za-z]{2,}", after)
                )
                acro_first_seen[token] = (rel, idx, has_paren_intro)

    unexpanded_count = 0
    for acro, (rel, ln, has_intro) in acro_first_seen.items():
        if not has_intro and unexpanded_count < 8:
            unexpanded_count += 1
            _add(
                severity="info",
                category="acronym",
                title=f"缩写首次出现未附全称：{acro}",
                detail=f"{rel}:{ln} 首次出现缩写 `{acro}` 时未检测到“英文全称 ({acro})”定义（如为领域公认缩写可忽略）。",
                file=rel,
                start_line=ln,
                end_line=ln,
                suggested_instruction=f"检查 {rel} 第 {ln} 行首次出现的缩写 `{acro}`，若非常用基础缩写请补充首次出现的英文全称。",
            )

    # Check 6: Compile errors, Overfull \hbox, and Page Limit
    overfull_items: List[Dict[str, Any]] = []
    if last_compile is not None:
        for err in last_compile.errors[:12]:
            _add(
                severity="error",
                category="compile_error",
                title="LaTeX 编译错误",
                detail=err.message,
                file=err.file,
                start_line=err.line or 1,
                end_line=err.line or 1,
                suggested_instruction=f"修复 {err.file}:{err.line} 编译错误：{err.message}",
            )
        for lw in last_compile.layout_warnings[:12]:
            pt_match = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*pt\s+too\s+wide", lw.message)
            pt_val = float(pt_match.group(1)) if pt_match else 0.0
            overfull_items.append(
                {
                    "file": lw.file,
                    "line": lw.line,
                    "pt": pt_val,
                    "message": lw.message,
                }
            )
            _add(
                severity="warning",
                category="overfull",
                title=f"排版出界 Overfull ({pt_val:.1f}pt)" if pt_val > 0 else "排版出界 Overfull \\hbox",
                detail=lw.message,
                file=lw.file,
                start_line=lw.line or 1,
                end_line=lw.line or 1,
                suggested_instruction=f"修复 {lw.file or '正文'} 第 {lw.line or 1} 行的排版出界问题（{lw.message}），通过微调措辞、换行或公式/表格宽度消除 Overfull。",
            )

        if last_compile.ok and page_limit and page_limit > 0 and last_compile.page_count > page_limit:
            excess = last_compile.page_count - page_limit
            _add(
                severity="warning",
                category="page_limit",
                title=f"页数超限：{last_compile.page_count} / {page_limit} 页（超出 {excess} 页）",
                detail=f"当前编译结果为 {last_compile.page_count} 页，超过项目设定的 {page_limit} 页目标上限。",
                file="",
                start_line=1,
                end_line=1,
                suggested_instruction=f"论文当前超出目标页数上限 {excess} 页，请在不丢失核心实验数据与公式的前提下精简冗余段落以压回 {page_limit} 页以内。",
            )

    summary_counts = {
        "total": len(findings),
        "errors": sum(1 for f in findings if f["severity"] == "error"),
        "warnings": sum(1 for f in findings if f["severity"] == "warning"),
        "info": sum(1 for f in findings if f["severity"] == "info"),
        "bib_entries": len(bib_entries),
        "labels": len(defined_labels),
        "overfull_count": len(overfull_items),
        "page_count": last_compile.page_count if last_compile else 0,
        "page_limit": page_limit,
    }
    return {
        "counts": summary_counts,
        "overfull": overfull_items,
        "findings": findings,
    }

"""TeX Live compilation service with -outdir search path injection and concise log trimming."""
from __future__ import annotations

import asyncio
import os
import re
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from app.models.schemas import CompileDiagnostic, CompileResult
from app.services.process_utils import build_clean_env, decode_process_output, resolve_command

_ERROR_LINE_RE = re.compile(r"^([^\n:]+\.tex):(\d+):\s*(.+)$")
_PAGE_COUNT_RE = re.compile(r"Output written on .+?\((\d+)\s+pages?", re.IGNORECASE)
_UNDEF_CITE_RE = re.compile(r"Citation [`']([^'`]+)' on page \d+ undefined")
_UNDEF_REF_RE = re.compile(r"Reference [`']([^'`]+)' on page \d+ undefined")
_OVERFULL_RE = re.compile(r"Overfull \\hbox \(([\d.]+pt) too wide\).*?(?:lines (\d+)--(\d+)|line (\d+))?")


def detect_engine(tex_path: Path, requested: str = "auto") -> str:
    if requested in ("pdflatex", "xelatex", "lualatex"):
        return requested
    try:
        head = tex_path.read_text(encoding="utf-8", errors="ignore")[:8000]
    except OSError:
        return "pdflatex"
    if any(tok in head for tok in ("xeCJK", "ctex", "fontspec", "\\setCJKmainfont")):
        return "xelatex"
    return "pdflatex"


def detect_uses_biber(root_dir: Path, main_tex: str) -> bool:
    main_path = root_dir / main_tex
    try:
        content = main_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return ("biblatex" in content) or ("\\addbibresource" in content)


def build_tex_env(work_dir: Path, extra_search_dirs: Optional[List[Path]] = None) -> Dict[str, str]:
    """Inject TEXINPUTS/BIBINPUTS/BSTINPUTS so -outdir & text-only staging resolve local inputs and figures."""
    sep = os.pathsep
    roots: List[Path] = [work_dir.resolve()]
    if extra_search_dirs:
        for d in extra_search_dirs:
            rd = d.resolve()
            if rd not in roots:
                roots.append(rd)

    prefix_parts: List[str] = []
    for r in roots:
        rp = r.as_posix()
        prefix_parts.append(rp)
        prefix_parts.append(f"{rp}//")
    search_prefix = sep.join(prefix_parts) + sep

    extra: Dict[str, str] = {}
    for var in ("TEXINPUTS", "BIBINPUTS", "BSTINPUTS"):
        existing = os.environ.get(var, "")
        # Trailing separator preserves TeX Live default kpathsea search paths.
        val = f"{search_prefix}{existing}"
        if not val.endswith(sep):
            val += sep
        extra[var] = val
    return build_clean_env(extra=extra)


def parse_latex_log(log_text: str, max_errors: int = 12, max_warnings: int = 10) -> Tuple[
    List[CompileDiagnostic],
    List[CompileDiagnostic],
    List[CompileDiagnostic],
    int,
]:
    """Extract concise structured errors, warnings, layout overflows, and page count from a .log file."""
    errors: List[CompileDiagnostic] = []
    warnings: List[CompileDiagnostic] = []
    layout_warnings: List[CompileDiagnostic] = []
    page_count = 0

    m_pages = _PAGE_COUNT_RE.search(log_text)
    if m_pages:
        page_count = int(m_pages.group(1))

    lines = log_text.splitlines()
    seen_errors = set()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        m_err = _ERROR_LINE_RE.match(line)
        if m_err:
            fpath, lno, msg = m_err.group(1), int(m_err.group(2)), m_err.group(3).strip()
            ctx_parts = [msg]
            for offset in (1, 2):
                if i + offset < len(lines):
                    nxt = lines[i + offset].strip()
                    if nxt and not nxt.startswith("(") and not nxt.startswith("Here is"):
                        ctx_parts.append(nxt)
            full_msg = " | ".join(ctx_parts)[:300]
            key = (fpath, lno, msg)
            if key not in seen_errors and len(errors) < max_errors:
                seen_errors.add(key)
                errors.append(CompileDiagnostic(level="error", file=fpath, line=lno, message=full_msg))
            i += 1
            continue

        if line.startswith("! ") and len(errors) < max_errors:
            msg = line[2:].strip()
            ctx = lines[i + 1].strip() if i + 1 < len(lines) else ""
            full_msg = f"{msg} | {ctx}" if ctx else msg
            key = ("", 0, msg)
            if key not in seen_errors:
                seen_errors.add(key)
                errors.append(CompileDiagnostic(level="error", message=full_msg[:300]))
            i += 1
            continue

        if len(warnings) < max_warnings:
            m_cite = _UNDEF_CITE_RE.search(line)
            if m_cite:
                warnings.append(
                    CompileDiagnostic(level="warning", message=f"Undefined citation: {m_cite.group(1)}")
                )
            else:
                m_ref = _UNDEF_REF_RE.search(line)
                if m_ref:
                    warnings.append(
                        CompileDiagnostic(level="warning", message=f"Undefined reference: {m_ref.group(1)}")
                    )

        if len(layout_warnings) < max_warnings:
            m_ov = _OVERFULL_RE.search(line)
            if m_ov:
                pt = m_ov.group(1)
                lno = int(m_ov.group(2) or m_ov.group(4) or 0)
                layout_warnings.append(
                    CompileDiagnostic(level="layout", line=lno, message=f"Overfull \\hbox ({pt} too wide)")
                )
        i += 1

    return errors, warnings, layout_warnings, page_count


def format_trimmed_summary(res: CompileResult) -> str:
    """Build a short diagnostic block safe to feed back to an Agent without wasting tokens."""
    if res.ok and not res.errors:
        parts = [f"Build OK ({res.engine}, {res.page_count} pages, {res.duration_ms} ms)."]
        if res.warnings:
            parts.append("Warnings: " + "; ".join(w.message for w in res.warnings[:5]))
        if res.layout_warnings:
            parts.append("Layout: " + "; ".join(w.message for w in res.layout_warnings[:5]))
        return "\n".join(parts)

    lines = [f"Build FAILED ({res.engine}, {res.duration_ms} ms):"]
    for err in res.errors[:10]:
        loc = f"{err.file}:{err.line}: " if err.file else ""
        lines.append(f"- {loc}{err.message}")
    if not res.errors:
        lines.append("- Compiler exited non-zero without structured file:line error.")
    return "\n".join(lines)


def build_latexmk_args(
    *,
    engine: str,
    rel_outdir: str,
    main_tex: str,
    build_dir: Path,
    uses_biber: bool = False,
    shell_escape: bool = False,
    force_rebuild: bool = False,
) -> List[str]:
    """Construct hardened latexmk arguments (always passes -norc to block bundled .latexmkrc scripts)."""
    engine_flag = {
        "pdflatex": "-pdf",
        "xelatex": "-xelatex",
        "lualatex": "-lualatex",
    }[engine]

    args = [
        "-norc",
        engine_flag,
        "-synctex=1",
        "-interaction=nonstopmode",
        "-file-line-error",
        f"-outdir={rel_outdir}",
    ]
    if shell_escape:
        args.append("-shell-escape")
    if force_rebuild:
        args.append("-g")
    if not uses_biber:
        args.append("-bibtex")
        # Self-heal stale build caches left behind from older builds where BibTeX did not run
        stem_chk = Path(main_tex).stem
        aux_chk = build_dir / f"{stem_chk}.aux"
        log_chk = build_dir / f"{stem_chk}.log"
        if not force_rebuild and aux_chk.exists() and log_chk.exists():
            try:
                prev_log = decode_process_output(log_chk.read_bytes())
                if "Citation `" in prev_log and "undefined" in prev_log:
                    args.append("-g")
            except OSError:
                pass
    args.append(main_tex)
    return args


async def compile_latex_project(
    work_dir: Path,
    main_tex: str,
    build_dir: Path,
    compiler: str = "auto",
    pdf_version: int = 0,
    timeout_seconds: float = 120.0,
    latexmk_bin: str = "latexmk",
    extra_search_dirs: Optional[List[Path]] = None,
    shell_escape: bool = False,
    force_rebuild: bool = False,
) -> CompileResult:
    """Run latexmk in work_dir writing artifacts into build_dir with full search paths."""
    work_dir = work_dir.resolve()
    build_dir = build_dir.resolve()
    build_dir.mkdir(parents=True, exist_ok=True)

    main_path = work_dir / main_tex
    engine = detect_engine(main_path, compiler)
    uses_biber = detect_uses_biber(work_dir, main_tex)

    try:
        rel_outdir = build_dir.relative_to(work_dir).as_posix()
    except ValueError:
        rel_outdir = build_dir.as_posix()

    stem = Path(main_tex).stem
    pdf_path = build_dir / f"{stem}.pdf"
    fdb_path = build_dir / f"{stem}.fdb_latexmk"
    if force_rebuild:
        # Remove stale PDF & dependency DB before forced rebuild so a failed run can NEVER reuse stale output
        for stale in (pdf_path, fdb_path):
            if stale.exists():
                try:
                    stale.unlink()
                except OSError:
                    pass

    args = build_latexmk_args(
        engine=engine,
        rel_outdir=rel_outdir,
        main_tex=main_tex,
        build_dir=build_dir,
        uses_biber=uses_biber,
        shell_escape=shell_escape,
        force_rebuild=force_rebuild,
    )

    argv = resolve_command(latexmk_bin, args)
    env = build_tex_env(work_dir, extra_search_dirs=extra_search_dirs)

    t0 = time.perf_counter()
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(work_dir),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
    except asyncio.CancelledError:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
        raise
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        res = CompileResult(
            ok=False,
            engine=engine,
            used_biber=uses_biber,
            duration_ms=int((time.perf_counter() - t0) * 1000),
            pdf_version=pdf_version,
            errors=[CompileDiagnostic(level="error", message=f"Compilation timed out after {timeout_seconds:.0f}s")],
        )
        res.summary_text = format_trimmed_summary(res)
        return res

    duration_ms = int((time.perf_counter() - t0) * 1000)
    stdout_text = decode_process_output(stdout_b)
    stderr_text = decode_process_output(stderr_b)

    log_path = build_dir / f"{stem}.log"

    log_text = ""
    if log_path.exists():
        log_text = decode_process_output(log_path.read_bytes())
    combined_log = log_text if log_text else (stdout_text + "\n" + stderr_text)

    errors, warnings, layout_warnings, page_count = parse_latex_log(combined_log)
    # Never report ok=True if structured LaTeX errors (e.g. missing \input file) occurred
    ok = (proc.returncode == 0) and pdf_path.exists() and (len(errors) == 0)
    if not ok and not errors:
        tail = "\n".join((stdout_text + "\n" + stderr_text).splitlines()[-10:]).strip()
        if tail:
            errors.append(CompileDiagnostic(level="error", message=tail[:400]))

    res = CompileResult(
        ok=ok,
        engine=engine,
        used_biber=uses_biber,
        duration_ms=duration_ms,
        page_count=page_count,
        pdf_version=pdf_version + (1 if ok else 0),
        errors=errors,
        warnings=warnings,
        layout_warnings=layout_warnings,
    )
    res.summary_text = format_trimmed_summary(res)
    return res

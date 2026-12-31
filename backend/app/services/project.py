"""Active project state manager: coordinates parsing, compilation, SyncTeX, DB, and atomic writes."""
from __future__ import annotations

import asyncio
from copy import copy
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from app.config import (
    DEFAULT_DEMO_DIR,
    WORKBENCH_DIR_NAME,
    ProjectConfig,
    get_writable_demo_dir,
)
from app.db import WorkbenchDB
from app.models.schemas import ActiveSelectionState, CompileResult, DocumentBlockView, ProjectInfoResponse
from app.services.bibtex_parser import parse_project_bib_entries
from app.services.compiler import compile_latex_project
from app.services.latex_parser import ParsedBlock, parse_project
from app.services.settings_store import ProjectsRegistry, SettingsStore
from app.services.synctex import SynctexIndex
from app.services.translator import IncrementalTranslator, match_glossary_terms

TEXT_EXTENSIONS = {".tex", ".bib", ".cls", ".sty", ".bst", ".txt", ".md"}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"}
FIGURE_EXTENSIONS = IMAGE_EXTENSIONS | {".pdf", ".eps"}
_SKIP_SCAN_DIRS = {WORKBENCH_DIR_NAME, ".git"}
FileSigTuple = Tuple[Tuple[str, int, int], ...]


def _scan_dir_signatures(root_dir: Path, extensions: Set[str]) -> FileSigTuple:
    """Fast pruned os.scandir walk returning sorted (rel_posix, size, mtime_ns) tuples."""
    root_res = root_dir.resolve()
    out: List[Tuple[str, int, int]] = []

    def _walk(cur_dir: Path, rel_prefix: str) -> None:
        try:
            with os.scandir(cur_dir) as it:
                entries = list(it)
        except OSError:
            return
        for entry in entries:
            name = entry.name
            try:
                if entry.is_dir(follow_symlinks=False):
                    if name in _SKIP_SCAN_DIRS:
                        continue
                    next_prefix = f"{rel_prefix}/{name}" if rel_prefix else name
                    _walk(Path(entry.path), next_prefix)
                elif entry.is_file(follow_symlinks=False):
                    ext = os.path.splitext(name)[1].lower()
                    if ext in extensions:
                        st = entry.stat(follow_symlinks=False)
                        rel = f"{rel_prefix}/{name}" if rel_prefix else name
                        out.append((rel, st.st_size, st.st_mtime_ns))
            except OSError:
                continue

    _walk(root_res, "")
    out.sort(key=lambda item: item[0])
    return tuple(out)


class WorkspaceSwitchedError(RuntimeError):
    """Raised when an in-flight async operation outlives the active WorkspaceSession."""


@dataclass(frozen=True)
class WorkspaceSession:
    """Immutable per-open workspace snapshot bound across async awaits to prevent cross-project bleed."""

    workspace_id: str
    epoch: int
    config: ProjectConfig
    db: WorkbenchDB
    write_lock: asyncio.Lock
    synctex: Optional[SynctexIndex] = None
    translator: Optional[IncrementalTranslator] = None


def atomic_write_text(target_path: Path, content: str) -> None:
    """Atomically write UTF-8 text via a same-directory temp file + os.replace."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".pw_tmp_", dir=str(target_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class ProjectManager:
    """Singleton state holder for the currently open local LaTeX project."""

    def __init__(
        self,
        settings_store: Optional[SettingsStore] = None,
        projects_registry: Optional[ProjectsRegistry] = None,
    ) -> None:
        self.settings_store = settings_store or SettingsStore()
        self.projects_registry = projects_registry or ProjectsRegistry()
        self.config: Optional[ProjectConfig] = None
        self.db: Optional[WorkbenchDB] = None
        self.synctex: Optional[SynctexIndex] = None
        self.translator: Optional[IncrementalTranslator] = None
        self.blocks: List[ParsedBlock] = []
        self.macros: Dict[str, str] = {}
        self.pdf_version: int = 0
        self.doc_revision: int = 1
        self.project_epoch: int = 0
        self.session: Optional[WorkspaceSession] = None
        self._project_locks: Dict[str, asyncio.Lock] = {}
        self.active_selection: Optional[ActiveSelectionState] = None
        self.last_compile: Optional[CompileResult] = None
        self._last_compile_files: Optional[Set[str]] = None
        self._last_internal_write_ts: float = 0.0
        self._source_files_cache: Optional[Tuple[str, FileSigTuple, List[str]]] = None
        self._tex_candidates_cache: Optional[Tuple[str, FileSigTuple, List[Dict[str, Any]]]] = None
        self._parse_cache_sig: Optional[Tuple[str, str, FileSigTuple]] = None
        self._bib_cache: Optional[Tuple[str, FileSigTuple, List[Dict[str, Any]]]] = None
        self._figures_cache: Optional[Tuple[Tuple[str, str, FileSigTuple], List[Dict[str, Any]]]] = None

    def invalidate_file_caches(self) -> None:
        self._source_files_cache = None
        self._tex_candidates_cache = None
        self._parse_cache_sig = None
        self._bib_cache = None
        self._figures_cache = None

    def close(self) -> None:
        """Close the active workspace SQLite handle cleanly (e.g. on server shutdown)."""
        if self.db is not None:
            self.db.close()

    def _norm_project_key(self, root_dir: Path) -> str:
        s = str(root_dir.resolve())
        return s.lower() if os.name == "nt" else s

    def get_write_lock(self, root_dir: Optional[Path] = None) -> asyncio.Lock:
        target = root_dir or (self.config.root_dir if self.config else DEFAULT_DEMO_DIR)
        key = self._norm_project_key(target)
        lock = self._project_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._project_locks[key] = lock
        return lock

    def current_session(self) -> WorkspaceSession:
        self.ensure_open()
        assert self.session is not None
        return self.session

    def is_session_current(self, session: WorkspaceSession) -> bool:
        return (
            self.session is not None
            and self.project_epoch == session.epoch
            and self.config is not None
            and self.config.root_dir == session.config.root_dir
        )

    def is_workspace_trusted(self, root_dir: Optional[Path] = None) -> bool:
        target = (root_dir or (self.config.root_dir if self.config else get_writable_demo_dir())).resolve()
        return self.projects_registry.is_workspace_trusted(target)

    def set_workspace_trusted(self, trusted: bool) -> ProjectInfoResponse:
        cfg = self.ensure_open()
        self.projects_registry.set_workspace_trusted(cfg.root_dir, bool(trusted))
        return self.get_info()

    def mark_internal_write(self) -> None:
        self._last_internal_write_ts = time.monotonic()

    def is_recent_internal_write(self, window_sec: float = 1.0) -> bool:
        return (time.monotonic() - self._last_internal_write_ts) < window_sec

    def open_project(
        self,
        root_dir: Path,
        main_tex: Optional[str] = None,
        compiler: Optional[str] = None,
        *,
        remember: bool = True,
        restoring: bool = False,
    ) -> ProjectInfoResponse:
        resolved = root_dir.resolve()
        if not resolved.exists() or not resolved.is_dir():
            raise FileNotFoundError(f"Project directory does not exist: {resolved}")

        cfg = ProjectConfig.load(resolved, main_tex_hint=main_tex, restoring=restoring)
        if compiler:
            cfg.compiler = compiler
        # Security boundary: only enable -shell-escape if explicitly trusted on this machine in projects.json
        cfg.shell_escape = self.projects_registry.is_shell_escape_trusted(resolved)
        cfg.save()

        # Prepare on a detached manager. The registry, settings and lock map
        # are shared services. Per-workspace fields are replaced below.
        # No await occurs between preparation and publication.
        candidate = copy(self)
        candidate.project_epoch += 1
        candidate.config = cfg
        candidate.db = None
        candidate.invalidate_file_caches()
        try:
            candidate.db = WorkbenchDB(cfg.db_path)
            candidate._heal_interrupted_project_state(cfg, candidate.db)
            candidate.synctex = SynctexIndex(cfg.root_dir)
            candidate.translator = IncrementalTranslator(candidate.db, cfg.translation, candidate.settings_store)
            candidate.session = WorkspaceSession(
                workspace_id=uuid.uuid4().hex,
                epoch=candidate.project_epoch,
                config=cfg,
                db=candidate.db,
                write_lock=candidate.get_write_lock(cfg.root_dir),
                synctex=candidate.synctex,
                translator=candidate.translator,
            )
            candidate.pdf_version = 1 if cfg.pdf_path.exists() else 0
            candidate.doc_revision += 1
            candidate.active_selection = None
            candidate.last_compile = None
            candidate._last_compile_files = None
            candidate.refresh_structure()
            if cfg.synctex_path.exists():
                candidate.synctex.load(cfg.synctex_path)
            info = candidate.get_info()
            if remember:
                self.projects_registry.touch(resolved)
        except Exception:
            if candidate.db is not None:
                candidate.db.close()
            raise
        prev_db = self.db
        vars(self).update(vars(candidate))
        if prev_db is not None and prev_db is not candidate.db:
            prev_db.close()
        return info

    @staticmethod
    def _heal_interrupted_project_state(cfg: ProjectConfig, db: WorkbenchDB) -> None:
        """Crash physical recovery & self-healing on project open:
        1) Roll back any uncommitted wal_journal_json transactions (restoring physical root_dir & staging_dir files);
        2) Recover any remaining intermediate accepting/verifying/rejecting turns;
        3) Remove orphaned cand_* candidate directories.
        """
        from app.services.staging import cleanup_stale_candidates, safe_discard_staging, validate_staging_dir

        cleanup_stale_candidates(cfg.staging_root)

        from app.services.file_transaction import recover

        for row in db.list_wal_journal_turns():
            tid = row["turn_id"]
            valid_dir = validate_staging_dir(cfg.staging_root, tid, row.get("staging_dir"))
            recover(db, tid, cfg.root_dir, valid_dir)

        # Step 2: Recover any remaining intermediate states without WAL journal
        for row in db.list_interrupted_transition_turns():
            tid = row["turn_id"]
            valid_dir = validate_staging_dir(cfg.staging_root, tid, row.get("staging_dir"))
            if valid_dir is not None and valid_dir.is_dir():
                db.update_turn(tid, status="pending_review")
            else:
                db.update_turn(tid, status="expired")
                db.transition_turn_marks(tid, "open")

        # Step 3: Heal any stale 'running' turns orphaned by an earlier crash or forced project switch
        for row in db.list_stale_running_turns():
            tid = row["turn_id"]
            if row.get("staging_dir"):
                safe_discard_staging(cfg.staging_root, tid, row.get("staging_dir"))
            db.update_turn(tid, status="cancelled", build_status="cancelled")
            db.transition_turn_marks(tid, "open")

    def ensure_open(self) -> ProjectConfig:
        if self.config is None:
            self.open_project(DEFAULT_DEMO_DIR)
        assert self.config is not None
        return self.config

    def _compute_text_signature(self, root_dir: Path) -> FileSigTuple:
        return _scan_dir_signatures(root_dir, TEXT_EXTENSIONS)

    def refresh_structure(self) -> None:
        session = self.current_session()
        cfg = session.config
        sig = (session.workspace_id, cfg.main_tex, self._compute_text_signature(cfg.root_dir))
        if self._parse_cache_sig == sig:
            return
        self.blocks, self.macros = parse_project(cfg.root_dir, cfg.main_tex)
        self._parse_cache_sig = sig

    async def refresh_structure_async(
        self,
        session: Optional[WorkspaceSession] = None,
    ) -> Tuple[List[ParsedBlock], Dict[str, str], FileSigTuple]:
        """Refresh parsed LaTeX structure off the FastAPI event loop, bound strictly to one session."""
        sess = session or self.current_session()
        if not self.is_session_current(sess):
            raise WorkspaceSwitchedError("Workspace switched before structure refresh.")
        cfg = sess.config
        text_sig = await asyncio.to_thread(self._compute_text_signature, cfg.root_dir)
        if not self.is_session_current(sess):
            raise WorkspaceSwitchedError("Workspace switched during file signature scan.")
        sig = (sess.workspace_id, cfg.main_tex, text_sig)
        if self._parse_cache_sig == sig:
            return list(self.blocks), dict(self.macros), text_sig
        blocks, macros = await asyncio.to_thread(parse_project, cfg.root_dir, cfg.main_tex)
        if not self.is_session_current(sess):
            raise WorkspaceSwitchedError("Workspace switched during LaTeX parse.")
        self.blocks = blocks
        self.macros = macros
        self._parse_cache_sig = sig
        return list(blocks), dict(macros), text_sig

    def list_source_files(
        self,
        _text_sig: Optional[FileSigTuple] = None,
        session: Optional[WorkspaceSession] = None,
    ) -> List[str]:
        sess = session or self.current_session()
        cfg = sess.config
        sig = _text_sig if _text_sig is not None else self._compute_text_signature(cfg.root_dir)
        if (
            self._source_files_cache is not None
            and self._source_files_cache[0] == sess.workspace_id
            and self._source_files_cache[1] == sig
        ):
            return list(self._source_files_cache[2])
        files = [rel for rel, _, _ in sig]
        if self.is_session_current(sess):
            self._source_files_cache = (sess.workspace_id, sig, files)
        return list(files)

    def list_bib_entries(
        self,
        _text_sig: Optional[FileSigTuple] = None,
        session: Optional[WorkspaceSession] = None,
    ) -> List[Dict[str, Any]]:
        sess = session or self.current_session()
        cfg = sess.config
        text_sig = _text_sig if _text_sig is not None else self._compute_text_signature(cfg.root_dir)
        bib_sig = tuple(item for item in text_sig if item[0].lower().endswith(".bib"))
        if (
            self._bib_cache is not None
            and self._bib_cache[0] == sess.workspace_id
            and self._bib_cache[1] == bib_sig
        ):
            return [dict(item) for item in self._bib_cache[2]]
        entries = parse_project_bib_entries(cfg.root_dir)
        if self.is_session_current(sess):
            self._bib_cache = (sess.workspace_id, bib_sig, entries)
        return [dict(item) for item in entries]

    def list_figure_assets(self, session: Optional[WorkspaceSession] = None) -> List[Dict[str, Any]]:
        sess = session or self.current_session()
        cfg = sess.config
        fig_sig = _scan_dir_signatures(cfg.root_dir, FIGURE_EXTENSIONS)
        cache_key = (sess.workspace_id, cfg.main_tex, fig_sig)
        if self._figures_cache is not None and self._figures_cache[0] == cache_key:
            return [dict(item) for item in self._figures_cache[1]]
        main_stem = Path(cfg.main_tex).stem
        figures: List[Dict[str, Any]] = []
        for rel, size, _mtime in fig_sig:
            p_rel = Path(rel)
            ext = p_rel.suffix.lower()
            if ext == ".pdf" and p_rel.stem == main_stem and len(p_rel.parts) == 1:
                continue
            figures.append(
                {
                    "file": rel,
                    "name": p_rel.name,
                    "ext": ext.lstrip("."),
                    "size": size,
                    "is_image": ext in IMAGE_EXTENSIONS,
                    "url": f"/api/files/asset?file={rel}",
                }
            )
        if self.is_session_current(sess):
            self._figures_cache = (cache_key, figures)
        return [dict(item) for item in figures]

    def safe_resolve_file(self, rel_file: str) -> Path:
        cfg = self.ensure_open()
        candidate = (cfg.root_dir / rel_file).resolve()
        if cfg.root_dir != candidate and cfg.root_dir not in candidate.parents:
            raise ValueError(f"Path escapes project root: {rel_file}")
        return candidate

    def read_source_file(self, rel_file: str) -> str:
        p = self.safe_resolve_file(rel_file)
        if not p.exists():
            raise FileNotFoundError(f"File not found: {rel_file}")
        return p.read_text(encoding="utf-8")

    def write_source_file(self, rel_file: str, content: str) -> None:
        p = self.safe_resolve_file(rel_file)
        if p.exists():
            p.read_bytes().decode("utf-8")
        self.mark_internal_write()
        atomic_write_text(p, content)
        self.doc_revision += 1
        self.invalidate_file_caches()
        self.refresh_structure()

    def bump_revision(self) -> int:
        self.doc_revision += 1
        self.invalidate_file_caches()
        return self.doc_revision

    def set_selection(self, sel: ActiveSelectionState) -> ActiveSelectionState:
        sel.doc_revision = self.doc_revision
        sel.updated_at = datetime.now(timezone.utc).isoformat()
        self.active_selection = sel
        return sel

    def clear_selection(self) -> None:
        self.active_selection = None

    def read_summary(self, session: Optional[WorkspaceSession] = None) -> str:
        cfg = session.config if session is not None else self.ensure_open()
        if cfg.summary_path.exists():
            return cfg.summary_path.read_text(encoding="utf-8")
        return ""

    def write_summary(self, content: str) -> None:
        cfg = self.ensure_open()
        if cfg.summary_path.exists():
            self.read_summary()
        atomic_write_text(cfg.summary_path, content)

    def list_tex_candidates(
        self,
        _text_sig: Optional[FileSigTuple] = None,
        session: Optional[WorkspaceSession] = None,
    ) -> List[Dict[str, Any]]:
        """List all .tex files in project, ranking ones containing \\documentclass first."""
        sess = session or self.current_session()
        cfg = sess.config
        text_sig = _text_sig if _text_sig is not None else self._compute_text_signature(cfg.root_dir)
        tex_sig = tuple(item for item in text_sig if item[0].lower().endswith(".tex"))
        if (
            self._tex_candidates_cache is not None
            and self._tex_candidates_cache[0] == sess.workspace_id
            and self._tex_candidates_cache[1] == tex_sig
        ):
            return [dict(item) for item in self._tex_candidates_cache[2]]
        items: List[Dict[str, Any]] = []
        for rel, _, _ in tex_sig:
            p = cfg.root_dir / rel
            has_docclass = False
            try:
                head = p.read_text(encoding="utf-8", errors="ignore")[:5000]
                has_docclass = "\\documentclass" in head
            except OSError:
                pass
            items.append({"file": rel, "has_documentclass": has_docclass})
        items.sort(key=lambda x: (not x["has_documentclass"], x["file"]))
        if self.is_session_current(sess):
            self._tex_candidates_cache = (sess.workspace_id, tex_sig, items)
        return [dict(item) for item in items]

    def update_project_settings(
        self,
        *,
        main_tex: Optional[str] = None,
        compiler: Optional[str] = None,
        shell_escape: Optional[bool] = None,
        trusted_workspace: Optional[bool] = None,
        page_limit: Optional[int] = None,
        clear_page_limit: bool = False,
    ) -> ProjectInfoResponse:
        cfg = self.ensure_open()
        if main_tex is not None and main_tex.strip():
            cand = self.safe_resolve_file(main_tex.strip())
            if not cand.exists():
                raise FileNotFoundError(f"TeX file not found: {main_tex}")
            cfg.main_tex = main_tex.strip()
        if compiler is not None and compiler in ("auto", "pdflatex", "xelatex", "lualatex"):
            cfg.compiler = compiler
        if shell_escape is not None:
            cfg.shell_escape = bool(shell_escape)
            self.projects_registry.set_shell_escape_trusted(cfg.root_dir, bool(shell_escape))
        if trusted_workspace is not None:
            self.projects_registry.set_workspace_trusted(cfg.root_dir, bool(trusted_workspace))
        if clear_page_limit:
            cfg.page_limit = None
        elif page_limit is not None:
            cfg.page_limit = max(1, int(page_limit))
        cfg.save()
        self.refresh_structure()
        if cfg.synctex_path.exists() and self.synctex is not None:
            self.synctex.load(cfg.synctex_path)
        return self.get_info()

    async def clean_and_rebuild(self) -> CompileResult:
        cfg = self.ensure_open()
        if cfg.build_dir.exists():
            shutil.rmtree(cfg.build_dir, ignore_errors=True)
        cfg.build_dir.mkdir(parents=True, exist_ok=True)
        return await self.compile()

    @staticmethod
    def _snapshot_compile_files(root_dir: Path, main_tex: str) -> Set[str]:
        """Collect all source & asset files under root_dir so deleted/renamed files invalidate stale latexmk caches."""
        root_res = root_dir.resolve()
        root_pdf = f"{Path(main_tex).stem}.pdf".lower()
        out: Set[str] = set()
        for p in root_res.rglob("*"):
            if not p.is_file():
                continue
            rel = p.relative_to(root_res)
            if WORKBENCH_DIR_NAME in rel.parts or ".git" in rel.parts:
                continue
            if len(rel.parts) == 1 and p.name.lower() == root_pdf:
                continue
            out.add(rel.as_posix())
        return out

    @staticmethod
    def _fdb_has_missing_project_input(root_dir: Path, build_dir: Path, main_tex: str) -> bool:
        """Inspect latexmk's .fdb_latexmk to detect any previously compiled local project file that was deleted."""
        fdb_path = build_dir / f"{Path(main_tex).stem}.fdb_latexmk"
        if not fdb_path.exists():
            return False
        root_res = root_dir.resolve()
        try:
            text = fdb_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return False
        for m in re.finditer(r'^\s*"([^"]+)"\s+\d+\s+\d+\s+', text, re.MULTILINE):
            raw = m.group(1).strip()
            if not raw or raw.startswith("("):
                continue
            # Ignore build_dir outputs (.aux/.log/.toc/.pdf/.fls)
            norm_raw = raw.replace("\\", "/")
            if WORKBENCH_DIR_NAME in norm_raw.split("/"):
                continue
            p = Path(raw)
            cand = p if p.is_absolute() else (root_res / p)
            try:
                cand_res = cand.resolve()
            except OSError:
                continue
            if root_res in cand_res.parents and not cand_res.exists():
                return True
        return False

    async def compile(
        self,
        compiler_override: Optional[str] = None,
        *,
        auto: bool = False,
        expected_session: Optional[WorkspaceSession] = None,
    ) -> CompileResult:
        session = expected_session or self.current_session()
        if not self.is_session_current(session):
            return CompileResult(
                ok=False,
                engine="skipped",
                summary_text="Project switched before compile started.",
            )
        cfg = session.config
        if auto and not self.is_workspace_trusted(cfg.root_dir):
            raise PermissionError(
                "Untrusted workspace: user confirmation is required before automatic LaTeX compilation."
            )
        start_pdf_version = self.pdf_version
        if compiler_override:
            cfg.compiler = compiler_override
            cfg.save()

        # Detect deleted/renamed files since last compile (or recorded in .fdb_latexmk) so latexmk NEVER
        # skips compilation and reuses a stale PDF when a referenced \input / .dat / figure was removed!
        current_files = self._snapshot_compile_files(cfg.root_dir, cfg.main_tex)
        deleted_since_last = bool(self._last_compile_files is not None and (self._last_compile_files - current_files))
        fdb_missing = self._fdb_has_missing_project_input(cfg.root_dir, cfg.build_dir, cfg.main_tex)
        force_rebuild = deleted_since_last or fdb_missing

        latexmk_bin = self.settings_store.settings.latex.latexmk_bin or cfg.binaries.latexmk
        res = await compile_latex_project(
            work_dir=cfg.root_dir,
            main_tex=cfg.main_tex,
            build_dir=cfg.build_dir,
            compiler=cfg.compiler,
            pdf_version=start_pdf_version,
            latexmk_bin=latexmk_bin,
            shell_escape=cfg.shell_escape,
            force_rebuild=force_rebuild,
        )
        # Drop cross-project state mutations if the user switched projects while compiling
        if not self.is_session_current(session):
            return res

        self._last_compile_files = current_files
        self.last_compile = res
        if res.ok:
            self.pdf_version = res.pdf_version
            if self.settings_store.settings.latex.sync_pdf_to_root and cfg.pdf_path.exists():
                self._sync_pdf_to_root(cfg.pdf_path, cfg.root_dir / f"{Path(cfg.main_tex).stem}.pdf")
            assert self.synctex is not None
            self.synctex.load(cfg.synctex_path)
        self.refresh_structure()
        return res

    @staticmethod
    def _sync_pdf_to_root(src_pdf: Path, dst_pdf: Path) -> bool:
        """Atomically copy compiled PDF from build_dir to project root so users see latest PDF directly."""
        try:
            dst_pdf.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".pw_pdf_", suffix=".tmp", dir=str(dst_pdf.parent))
            os.close(fd)
            try:
                shutil.copy2(src_pdf, tmp_name)
                os.replace(tmp_name, dst_pdf)
            except PermissionError:
                # Fallback if external PDF viewer holds a read lock on Windows
                shutil.copyfile(src_pdf, dst_pdf)
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                return False
            return True
        except Exception:
            return False

    def get_root_pdf_path(self, session: Optional[WorkspaceSession] = None) -> Path:
        cfg = session.config if session is not None else self.ensure_open()
        root_pdf = cfg.root_dir / f"{Path(cfg.main_tex).stem}.pdf"
        return root_pdf if root_pdf.exists() else cfg.pdf_path

    def get_block_views(
        self,
        session: Optional[WorkspaceSession] = None,
        blocks: Optional[Sequence[ParsedBlock]] = None,
    ) -> List[DocumentBlockView]:
        sess = session or self.current_session()
        translator = sess.translator or self.translator
        synctex = sess.synctex or self.synctex
        assert translator is not None
        block_list = list(blocks) if blocks is not None else list(self.blocks)
        return translator.build_block_views(block_list, synctex=synctex)

    def find_blocks_matching_term(self, source_term: str) -> List[str]:
        self.ensure_open()
        dummy_gloss = [{"source_term": source_term, "target_term": ""}]
        return [
            blk.block_id
            for blk in self.blocks
            if blk.translatable and match_glossary_terms(blk.skeleton_text, dummy_gloss)
        ]

    def get_info(
        self,
        _text_sig: Optional[FileSigTuple] = None,
        session: Optional[WorkspaceSession] = None,
        macros: Optional[Dict[str, str]] = None,
    ) -> ProjectInfoResponse:
        sess = session or self.current_session()
        if not self.is_session_current(sess):
            raise WorkspaceSwitchedError("Workspace switched before get_info completed.")
        cfg = sess.config
        db = sess.db
        translator = sess.translator or self.translator
        assert translator is not None
        gs = self.settings_store.settings
        text_sig = _text_sig if _text_sig is not None else self._compute_text_signature(cfg.root_dir)
        return ProjectInfoResponse(
            workspace_id=sess.workspace_id,
            recovery_reports=[p.name for p in (cfg.workbench_dir / "recovery").glob("*.json")],
            root_dir=str(cfg.root_dir),
            main_tex=cfg.main_tex,
            compiler=cfg.compiler,
            shell_escape=cfg.shell_escape,
            trusted_workspace=self.is_workspace_trusted(cfg.root_dir),
            page_limit=cfg.page_limit,
            files=self.list_source_files(_text_sig=text_sig, session=sess),
            tex_candidates=self.list_tex_candidates(_text_sig=text_sig, session=sess),
            pdf_ready=cfg.pdf_path.exists(),
            pdf_version=self.pdf_version,
            root_pdf_path=str(self.get_root_pdf_path(session=sess)),
            doc_revision=self.doc_revision,
            macros=dict(macros) if macros is not None else dict(self.macros),
            translation_configured=translator.is_configured(),
            translation_model=gs.translation.model,
            binaries={
                "latexmk": gs.latex.latexmk_bin,
                "synctex": gs.latex.synctex_bin,
                "codex": gs.providers.codex_bin,
                "agy": gs.providers.agy_bin,
                "agy_app_data_dir": gs.providers.agy_app_data_dir,
            },
            stats=db.translation_stats(),
        )

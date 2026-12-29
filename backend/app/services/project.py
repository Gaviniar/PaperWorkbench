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
from typing import Any, Dict, List, Optional, Set

from app.config import (
    DEFAULT_DEMO_DIR,
    USER_WRITABLE_DEMO_DIR,
    WORKBENCH_DIR_NAME,
    ProjectConfig,
    get_writable_demo_dir,
)
from app.db import WorkbenchDB
from app.models.schemas import ActiveSelectionState, CompileResult, DocumentBlockView, ProjectInfoResponse
from app.services.compiler import compile_latex_project
from app.services.latex_parser import ParsedBlock, parse_project
from app.services.settings_store import ProjectsRegistry, SettingsStore
from app.services.synctex import SynctexIndex
from app.services.translator import IncrementalTranslator, match_glossary_terms

TEXT_EXTENSIONS = {".tex", ".bib", ".cls", ".sty", ".bst", ".txt", ".md"}


@dataclass(frozen=True)
class WorkspaceSession:
    """Immutable per-open workspace snapshot bound across async awaits to prevent cross-project bleed."""

    workspace_id: str
    epoch: int
    config: ProjectConfig
    db: WorkbenchDB
    write_lock: asyncio.Lock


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
        # Built-in bundled demo paper (source or writable packaged copy) is always trusted
        norm_target = self._norm_project_key(target)
        if norm_target in (
            self._norm_project_key(DEFAULT_DEMO_DIR),
            self._norm_project_key(USER_WRITABLE_DEMO_DIR),
        ):
            return True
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
    ) -> ProjectInfoResponse:
        resolved = root_dir.resolve()
        if not resolved.exists() or not resolved.is_dir():
            raise FileNotFoundError(f"Project directory does not exist: {resolved}")

        cfg = ProjectConfig.load(resolved, main_tex_hint=main_tex)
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
        candidate.db = WorkbenchDB(cfg.db_path)
        candidate._heal_interrupted_project_state(cfg, candidate.db)
        candidate.session = WorkspaceSession(
            workspace_id=uuid.uuid4().hex,
            epoch=candidate.project_epoch,
            config=cfg,
            db=candidate.db,
            write_lock=candidate.get_write_lock(cfg.root_dir),
        )
        candidate.synctex = SynctexIndex(cfg.root_dir)
        candidate.translator = IncrementalTranslator(candidate.db, cfg.translation, candidate.settings_store)
        candidate.pdf_version = 1 if cfg.pdf_path.exists() else 0
        candidate.doc_revision += 1
        candidate.active_selection = None
        candidate.last_compile = None
        candidate._last_compile_files = None
        candidate.refresh_structure()
        if cfg.synctex_path.exists():
            candidate.synctex.load(cfg.synctex_path)
        info = candidate.get_info()
        self.projects_registry.touch(resolved)
        vars(self).update(vars(candidate))
        return info

    @staticmethod
    def _heal_interrupted_project_state(cfg: ProjectConfig, db: WorkbenchDB) -> None:
        """Crash physical recovery & self-healing on project open:
        1) Roll back any uncommitted wal_journal_json transactions (restoring physical root_dir & staging_dir files);
        2) Recover any remaining intermediate accepting/verifying/rejecting turns;
        3) Remove orphaned cand_* candidate directories.
        """
        from app.services.staging import cleanup_stale_candidates, validate_staging_dir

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

    def ensure_open(self) -> ProjectConfig:
        if self.config is None:
            self.open_project(DEFAULT_DEMO_DIR)
        assert self.config is not None
        return self.config

    def refresh_structure(self) -> None:
        cfg = self.ensure_open()
        self.blocks, self.macros = parse_project(cfg.root_dir, cfg.main_tex)

    def list_source_files(self) -> List[str]:
        cfg = self.ensure_open()
        files: List[str] = []
        for p in sorted(cfg.root_dir.rglob("*")):
            if not p.is_file():
                continue
            rel_parts = p.relative_to(cfg.root_dir).parts
            if WORKBENCH_DIR_NAME in rel_parts or ".git" in rel_parts:
                continue
            if p.suffix.lower() in TEXT_EXTENSIONS:
                files.append(p.relative_to(cfg.root_dir).as_posix())
        return files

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
        return p.read_text(encoding="utf-8", errors="ignore")

    def write_source_file(self, rel_file: str, content: str) -> None:
        p = self.safe_resolve_file(rel_file)
        self.mark_internal_write()
        atomic_write_text(p, content)
        self.doc_revision += 1
        self.refresh_structure()

    def bump_revision(self) -> int:
        self.doc_revision += 1
        return self.doc_revision

    def set_selection(self, sel: ActiveSelectionState) -> ActiveSelectionState:
        sel.doc_revision = self.doc_revision
        sel.updated_at = datetime.now(timezone.utc).isoformat()
        self.active_selection = sel
        return sel

    def clear_selection(self) -> None:
        self.active_selection = None

    def read_summary(self) -> str:
        cfg = self.ensure_open()
        if cfg.summary_path.exists():
            return cfg.summary_path.read_text(encoding="utf-8", errors="ignore")
        return ""

    def write_summary(self, content: str) -> None:
        cfg = self.ensure_open()
        atomic_write_text(cfg.summary_path, content)

    def list_tex_candidates(self) -> List[Dict[str, Any]]:
        """List all .tex files in project, ranking ones containing \\documentclass first."""
        cfg = self.ensure_open()
        items: List[Dict[str, Any]] = []
        for p in sorted(cfg.root_dir.rglob("*.tex")):
            rel_parts = p.relative_to(cfg.root_dir).parts
            if WORKBENCH_DIR_NAME in rel_parts or ".git" in rel_parts:
                continue
            rel = p.relative_to(cfg.root_dir).as_posix()
            has_docclass = False
            try:
                head = p.read_text(encoding="utf-8", errors="ignore")[:5000]
                has_docclass = "\\documentclass" in head
            except OSError:
                pass
            items.append({"file": rel, "has_documentclass": has_docclass})
        items.sort(key=lambda x: (not x["has_documentclass"], x["file"]))
        return items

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

    def get_root_pdf_path(self) -> Path:
        cfg = self.ensure_open()
        root_pdf = cfg.root_dir / f"{Path(cfg.main_tex).stem}.pdf"
        return root_pdf if root_pdf.exists() else cfg.pdf_path

    def get_block_views(self) -> List[DocumentBlockView]:
        self.ensure_open()
        assert self.translator is not None
        return self.translator.build_block_views(self.blocks)

    def find_blocks_matching_term(self, source_term: str) -> List[str]:
        self.ensure_open()
        dummy_gloss = [{"source_term": source_term, "target_term": ""}]
        return [
            blk.block_id
            for blk in self.blocks
            if blk.translatable and match_glossary_terms(blk.skeleton_text, dummy_gloss)
        ]

    def get_info(self) -> ProjectInfoResponse:
        cfg = self.ensure_open()
        assert self.db is not None and self.translator is not None
        gs = self.settings_store.settings
        return ProjectInfoResponse(
            workspace_id=self.current_session().workspace_id,
            recovery_reports=[p.name for p in (cfg.workbench_dir / "recovery").glob("*.json")],
            root_dir=str(cfg.root_dir),
            main_tex=cfg.main_tex,
            compiler=cfg.compiler,
            shell_escape=cfg.shell_escape,
            trusted_workspace=self.is_workspace_trusted(cfg.root_dir),
            page_limit=cfg.page_limit,
            files=self.list_source_files(),
            tex_candidates=self.list_tex_candidates(),
            pdf_ready=cfg.pdf_path.exists(),
            pdf_version=self.pdf_version,
            root_pdf_path=str(self.get_root_pdf_path()),
            doc_revision=self.doc_revision,
            macros=self.macros,
            translation_configured=self.translator.is_configured(),
            translation_model=gs.translation.model,
            binaries={
                "latexmk": gs.latex.latexmk_bin,
                "synctex": gs.latex.synctex_bin,
                "codex": gs.providers.codex_bin,
                "agy": gs.providers.agy_bin,
                "agy_app_data_dir": gs.providers.agy_app_data_dir,
            },
            stats=self.db.translation_stats(),
        )

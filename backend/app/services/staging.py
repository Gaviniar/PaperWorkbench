"""Text-only staging copy isolation (skips binary figures), compile verification, diffing, and atomic write-back."""
from __future__ import annotations

from collections import OrderedDict
import difflib
import hashlib
import logging
import os
import re
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple, Union

from app.config import WORKBENCH_DIR_NAME
from app.models.schemas import CompileResult, FileDiffItem
from app.services.compiler import compile_latex_project
from app.services.project import atomic_write_text, sha256_file

logger = logging.getLogger(__name__)
_VALID_TURN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,80}$")

STAGING_BUILD_DIR = ".staging-build"
STAGING_ASSETS_DIR = ".staging-assets"
_IGNORED_DIRS = {WORKBENCH_DIR_NAME, ".git", STAGING_BUILD_DIR, STAGING_ASSETS_DIR, "__pycache__", "node_modules"}

# Only lightweight LaTeX/text source files are copied into staging; large binary assets (figures/*.png/*.pdf)
# stay in the original project directory and are resolved directly via TEXINPUTS during staging compilation.
STAGING_TEXT_EXTENSIONS = {
    ".tex",
    ".bib",
    ".cls",
    ".sty",
    ".bst",
    ".def",
    ".clo",
    ".cfg",
    ".bbx",
    ".cbx",
    ".lbx",
    ".txt",
    ".md",
    ".csv",
    ".tsv",
    ".dat",
    ".bb",
    ".ist",
    ".glo",
    ".gls",
    ".acn",
    ".acr",
    ".idx",
    ".ind",
    ".tikz",
    ".pgf",
}
_MAX_STAGING_FILE_BYTES = 16 * 1024 * 1024  # 16 MiB default cap; baseline-tracked files are always included


def _iter_staging_text_files(
    base_dir: Path,
    tracked_rel_paths: Optional[Iterable[str]] = None,
) -> Dict[str, Path]:
    result: Dict[str, Path] = {}
    tracked_set = set(tracked_rel_paths) if tracked_rel_paths else set()
    for p in sorted(base_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(base_dir)
        if any(part in _IGNORED_DIRS for part in rel.parts):
            continue
        rel_posix = rel.as_posix()
        if rel_posix in tracked_set:
            result[rel_posix] = p
            continue
        if _managed_source(p):
            result[rel_posix] = p
    # Ensure explicitly tracked baseline files that exist on disk are never silently dropped
    for rel_posix in tracked_set:
        if rel_posix not in result:
            cand = (base_dir / rel_posix)
            if cand.exists() and cand.is_file():
                result[rel_posix] = cand
    return result


def validate_staging_dir(
    staging_root: Path,
    turn_id: str,
    staging_dir_raw: Optional[Union[str, Path]],
) -> Optional[Path]:
    """Verify staging_dir_raw is strictly a valid direct child <staging_root>/<turn_id>."""
    if not turn_id or not _VALID_TURN_ID_RE.match(turn_id):
        return None
    if staging_dir_raw is None:
        return None
    raw_str = str(staging_dir_raw).strip()
    if not raw_str or raw_str in (".", "..", "/", "\\"):
        return None
    try:
        root_resolved = staging_root.resolve()
        resolved = Path(raw_str).resolve()
        cwd_resolved = Path.cwd().resolve()
    except OSError:
        return None

    # Never allow deleting '.', filesystem root, CWD, staging_root itself, or any ancestor of staging_root
    if resolved == cwd_resolved or resolved == resolved.parent or resolved == root_resolved:
        return None
    if resolved in root_resolved.parents:
        return None
    if resolved.parent != root_resolved or resolved.name != turn_id:
        return None
    return resolved


def safe_discard_staging(
    staging_root: Path,
    turn_id: str,
    staging_dir_raw: Optional[Union[str, Path]],
) -> bool:
    """Safely remove a turn staging directory only after passing all 3 containment & ID invariants."""
    resolved = validate_staging_dir(staging_root, turn_id, staging_dir_raw)
    if resolved is None:
        logger.warning(
            "Blocked unsafe staging discard: staging_root=%s turn_id=%r staging_dir=%r",
            staging_root,
            turn_id,
            staging_dir_raw,
        )
        return False
    if not resolved.exists():
        return False
    shutil.rmtree(resolved, ignore_errors=True)
    return not resolved.exists()


def _rollback_restore_bytes(target_path: Path, original_bytes: Optional[bytes]) -> None:
    """Restore a single file during transactional rollback without relying on monkeypatched atomic_write_text."""
    try:
        if original_bytes is None:
            if target_path.exists():
                target_path.unlink()
            return
        target_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd, tmp_name = tempfile.mkstemp(prefix=".pw_rb_", dir=str(target_path.parent))
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(original_bytes)
                    fh.flush()
                os.replace(tmp_name, target_path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                target_path.write_bytes(original_bytes)
        except Exception:
            target_path.write_bytes(original_bytes)
    except Exception:
        logger.exception("Rollback failed to restore %s", target_path)


def cleanup_stale_candidates(staging_root: Path) -> int:
    """Remove any leftover cand_* temporary candidate directories left behind after a crash."""
    if not staging_root.exists() or not staging_root.is_dir():
        return 0
    removed = 0
    for child in list(staging_root.iterdir()):
        if child.is_dir() and child.name.startswith("cand_"):
            if safe_discard_staging(staging_root, child.name, child):
                removed += 1
    return removed


def _managed_source(path: Path) -> bool:
    # Large data inputs are read-only dependencies, including managed extensions.
    return path.suffix.lower() in STAGING_TEXT_EXTENSIONS and path.stat().st_size <= _MAX_STAGING_FILE_BYTES


def _sync_non_source_assets_mirror(
    orig_root_dir: Path,
    assets_dir: Path,
    main_tex: str = "",
) -> Path:
    """Mirror ONLY non-source binary assets (.png/.jpg/.pdf/.eps/.svg/fonts) from orig_root_dir into assets_dir.

    Excludes editable sources, including staged deletions. Oversize data remains a dependency.
    """
    orig_root_dir = orig_root_dir.resolve()
    assets_dir = assets_dir.resolve()
    if assets_dir.exists():
        shutil.rmtree(assets_dir, ignore_errors=True)
    assets_dir.mkdir(parents=True, exist_ok=True)

    root_compiled_pdf = f"{Path(main_tex).stem}.pdf".lower() if main_tex else ""
    for p in sorted(orig_root_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(orig_root_dir)
        if any(part in _IGNORED_DIRS for part in rel.parts):
            continue
        # Only files outside the editable set belong in the dependency mirror.
        if _managed_source(p):
            continue
        # Skip root compiled paper PDF so it never shadows outputs
        if len(rel.parts) == 1 and root_compiled_pdf and p.name.lower() == root_compiled_pdf:
            continue
        dst = assets_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(p, dst)
        except OSError:
            shutil.copy2(p, dst)
    return assets_dir


_ASSET_HASH_CACHE_MAX = 2048
# Files smaller than 64 KiB are hashed directly (<0.05 ms from OS page cache) so
# same-size/same-mtime_ns modifications to small text/inc dependencies are always detected.
_SMALL_ASSET_ALWAYS_HASH_BYTES = 65536
_ASSET_HASH_CACHE: "OrderedDict[Tuple[str, int, int], str]" = OrderedDict()
_ASSET_HASH_CACHE_LOCK = threading.Lock()


def clear_asset_hash_cache() -> None:
    """Clear the module-level non-source asset digest cache."""
    with _ASSET_HASH_CACHE_LOCK:
        _ASSET_HASH_CACHE.clear()


def _cached_asset_sha256(path: Path, size: int, mtime_ns: int) -> str:
    if size < _SMALL_ASSET_ALWAYS_HASH_BYTES:
        return sha256_file(path)
    key = (str(path.resolve()), size, mtime_ns)
    with _ASSET_HASH_CACHE_LOCK:
        cached = _ASSET_HASH_CACHE.get(key)
        if cached is not None:
            _ASSET_HASH_CACHE.move_to_end(key)
            return cached
    digest = sha256_file(path)
    with _ASSET_HASH_CACHE_LOCK:
        _ASSET_HASH_CACHE[key] = digest
        _ASSET_HASH_CACHE.move_to_end(key)
        while len(_ASSET_HASH_CACHE) > _ASSET_HASH_CACHE_MAX:
            _ASSET_HASH_CACHE.popitem(last=False)
    return digest


def compute_assets_fingerprint(
    orig_root_dir: Path,
    main_tex: str = "",
) -> List[Tuple[str, str]]:
    """Return sorted paths and byte digests for all read-only compile dependencies."""
    orig_root_dir = orig_root_dir.resolve()
    root_compiled_pdf = f"{Path(main_tex).stem}.pdf".lower() if main_tex else ""
    out: List[Tuple[str, str]] = []
    if not orig_root_dir.is_dir():
        return out

    found: List[Tuple[str, Path, int, int]] = []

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
                    if name in _IGNORED_DIRS:
                        continue
                    next_prefix = f"{rel_prefix}/{name}" if rel_prefix else name
                    _walk(Path(entry.path), next_prefix)
                elif entry.is_file(follow_symlinks=False):
                    p = Path(entry.path)
                    if _managed_source(p):
                        continue
                    if not rel_prefix and root_compiled_pdf and name.lower() == root_compiled_pdf:
                        continue
                    st = entry.stat(follow_symlinks=False)
                    rel = f"{rel_prefix}/{name}" if rel_prefix else name
                    found.append((rel, p, st.st_size, st.st_mtime_ns))
            except OSError:
                continue

    _walk(orig_root_dir, "")
    found.sort(key=lambda item: item[0])
    for rel, p, size, mtime_ns in found:
        out.append((rel, _cached_asset_sha256(p, size, mtime_ns)))
    return out


def compute_full_compile_input_hash(
    tree_contents: Dict[str, str],
    *,
    orig_root_dir: Optional[Path] = None,
    main_tex: str = "",
) -> str:
    """Complete SHA-256 compile input fingerprint covering ALL managed text files + non-source binary assets."""
    h = hashlib.sha256()
    for rel in sorted(tree_contents.keys()):
        content_hash = hashlib.sha256(tree_contents[rel].encode("utf-8")).hexdigest()
        h.update(f"SRC\x00{rel}\x00{content_hash}\n".encode("utf-8"))
    if orig_root_dir is not None and orig_root_dir.is_dir():
        for rel_a, digest in compute_assets_fingerprint(orig_root_dir, main_tex=main_tex):
            h.update(f"ASSET\x00{rel_a}\x00{digest}\n".encode("utf-8"))
    return h.hexdigest()


def compute_tree_hash_from_map(tree_contents: Dict[str, str]) -> str:
    """Deterministic SHA-256 aggregate hash over an exact candidate source tree snapshot."""
    return compute_full_compile_input_hash(tree_contents)


def compute_dir_tree_hash(
    base_dir: Path,
    tracked_rel_paths: Optional[Iterable[str]] = None,
    *,
    orig_root_dir: Optional[Path] = None,
    main_tex: str = "",
) -> str:
    """Compute exact aggregate compile input hash of all managed text files inside base_dir + assets."""
    files = _iter_staging_text_files(base_dir, tracked_rel_paths=tracked_rel_paths)
    contents: Dict[str, str] = {}
    for rel, p in files.items():
        contents[rel] = p.read_text(encoding="utf-8")
    return compute_full_compile_input_hash(
        contents,
        orig_root_dir=orig_root_dir,
        main_tex=main_tex,
    )


def build_candidate_tree_snapshot(
    *,
    root_dir: Path,
    staging_dir: Path,
    baseline_hashes: Dict[str, str],
    target_files: List[str],
    file_overrides: Optional[Dict[str, str]] = None,
    main_tex: str = "",
) -> Tuple[Dict[str, str], str]:
    """Compute exact final source tree snapshot (`root_dir` + proposed `target_files` + `file_overrides`)
    and its complete compile input hash (including non-source asset fingerprints)."""
    file_overrides = file_overrides or {}
    tracked = list(baseline_hashes.keys())
    real_files = _iter_staging_text_files(root_dir, tracked_rel_paths=tracked)
    tree: Dict[str, str] = {
        rel: p.read_text(encoding="utf-8")
        for rel, p in real_files.items()
    }
    diffs = compute_staging_diffs(root_dir, staging_dir, baseline_hashes)
    diff_by_file = {d.file: d for d in diffs}

    for rel in target_files:
        clean_rel = rel.replace("\\", "/")
        diff_item = diff_by_file.get(rel) or diff_by_file.get(clean_rel)
        if diff_item and diff_item.status == "deleted" and rel not in file_overrides and clean_rel not in file_overrides:
            tree.pop(clean_rel, None)
            continue
        if rel in file_overrides:
            tree[clean_rel] = file_overrides[rel]
        elif clean_rel in file_overrides:
            tree[clean_rel] = file_overrides[clean_rel]
        elif diff_item is not None:
            tree[clean_rel] = diff_item.after_content
        else:
            staged_p = (staging_dir / clean_rel).resolve()
            if staged_p.exists() and staged_p.is_file():
                tree[clean_rel] = staged_p.read_text(encoding="utf-8")

    return tree, compute_full_compile_input_hash(tree, orig_root_dir=root_dir, main_tex=main_tex)


def make_file_diff_item(rel: str, before: Optional[str], after: Optional[str]) -> FileDiffItem:
    """Build an accurate FileDiffItem from actual pre-write and final post-write contents."""
    if before is None and after is not None:
        udiff = "".join(
            difflib.unified_diff([], after.splitlines(keepends=True), fromfile=f"a/{rel}", tofile=f"b/{rel}")
        )
        added, removed = _count_diff_lines("", after)
        return FileDiffItem(
            file=rel,
            status="added",
            before_content="",
            after_content=after,
            unified_diff=udiff,
            added_lines=added,
            removed_lines=removed,
        )
    if before is not None and after is None:
        udiff = "".join(
            difflib.unified_diff(before.splitlines(keepends=True), [], fromfile=f"a/{rel}", tofile=f"b/{rel}")
        )
        added, removed = _count_diff_lines(before, "")
        return FileDiffItem(
            file=rel,
            status="deleted",
            before_content=before,
            after_content="",
            unified_diff=udiff,
            added_lines=added,
            removed_lines=removed,
        )
    b_txt = before or ""
    a_txt = after or ""
    udiff = "".join(
        difflib.unified_diff(
            b_txt.splitlines(keepends=True),
            a_txt.splitlines(keepends=True),
            fromfile=f"a/{rel}",
            tofile=f"b/{rel}",
        )
    )
    added, removed = _count_diff_lines(b_txt, a_txt)
    return FileDiffItem(
        file=rel,
        status="modified",
        before_content=b_txt,
        after_content=a_txt,
        unified_diff=udiff,
        added_lines=added,
        removed_lines=removed,
    )


def prepare_staging(root_dir: Path, staging_root: Path, turn_id: str) -> Tuple[Path, Dict[str, str]]:
    """Copy ONLY lightweight source files (.tex/.bib/.cls/.sty/...) into staging for constant-ms setup."""
    if not _VALID_TURN_ID_RE.match(turn_id):
        raise ValueError(f"Invalid turn_id for staging: {turn_id!r}")
    root_dir = root_dir.resolve()
    staging_root_res = staging_root.resolve()
    staging_dir = (staging_root_res / turn_id).resolve()
    if staging_dir.parent != staging_root_res:
        raise ValueError(f"Staging path escaped staging_root: {staging_dir}")
    if staging_dir.exists():
        safe_discard_staging(staging_root_res, turn_id, staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)

    baseline_hashes: Dict[str, str] = {}
    for rel, src_path in _iter_staging_text_files(root_dir).items():
        dst_path = staging_dir / rel
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_path, dst_path)
        baseline_hashes[rel] = sha256_file(dst_path)

    return staging_dir, baseline_hashes


async def compile_staging(
    staging_dir: Path,
    main_tex: str,
    compiler: str = "auto",
    latexmk_bin: str = "latexmk",
    orig_root_dir: Optional[Path] = None,
    shell_escape: bool = False,
) -> CompileResult:
    """Verify LaTeX compilation inside text-only staging.

    Exposes ONLY non-source binary assets (.png/.jpg/.pdf/.eps/.svg) via a dedicated .staging-assets mirror
    so deleted .tex/.bib/.sty files NEVER silently fall back to orig_root_dir via TEXINPUTS.
    """
    extra_dirs: Optional[List[Path]] = None
    if orig_root_dir is not None and orig_root_dir.is_dir():
        assets_mirror = _sync_non_source_assets_mirror(
            orig_root_dir,
            staging_dir / STAGING_ASSETS_DIR,
            main_tex=main_tex,
        )
        extra_dirs = [assets_mirror]
    # Always clean .staging-build before verification so deleted files or stale .fdb_latexmk/.pdf
    # from a previous staging build can NEVER mask a genuine compilation error!
    staging_build = staging_dir / STAGING_BUILD_DIR
    if staging_build.exists():
        shutil.rmtree(staging_build, ignore_errors=True)
    return await compile_latex_project(
        work_dir=staging_dir,
        main_tex=main_tex,
        build_dir=staging_build,
        compiler=compiler,
        pdf_version=0,
        latexmk_bin=latexmk_bin,
        extra_search_dirs=extra_dirs,
        shell_escape=shell_escape,
        force_rebuild=True,
    )


def _count_diff_lines(before: str, after: str) -> Tuple[int, int]:
    added = 0
    removed = 0
    for line in difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm=""):
        if line.startswith("+++") or line.startswith("---") or line.startswith("@@"):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return added, removed


def detect_direct_root_changes(
    root_dir: Path,
    baseline_hashes: Dict[str, str],
) -> List[str]:
    """Detect managed source files modified, added, or deleted directly inside root_dir during a turn."""
    tracked = list(baseline_hashes.keys())
    current_files = _iter_staging_text_files(root_dir, tracked_rel_paths=tracked)
    changed: List[str] = []
    for rel in sorted(set(baseline_hashes.keys()) | set(current_files.keys())):
        cur_p = current_files.get(rel)
        base_hash = baseline_hashes.get(rel)
        if base_hash is None:
            if cur_p is not None and cur_p.exists():
                changed.append(rel)
        elif cur_p is None or not cur_p.exists():
            changed.append(rel)
        else:
            try:
                if sha256_file(cur_p) != base_hash:
                    changed.append(rel)
            except OSError:
                changed.append(rel)
    return changed


def compute_staging_diffs(
    root_dir: Path,
    staging_dir: Path,
    baseline_hashes: Dict[str, str],
) -> List[FileDiffItem]:
    """Compare real project text files against staging workspace and return file-level diffs with line counts.

    Hard safety invariant: NEVER fall back to an empty dict if staging_dir does not exist,
    and NEVER classify an existing staged file (e.g. expanded > size cap) as 'deleted'.
    """
    if not staging_dir or not staging_dir.is_dir():
        raise FileNotFoundError(f"Staging workspace missing: {staging_dir}")

    tracked = list(baseline_hashes.keys())
    real_files = _iter_staging_text_files(root_dir, tracked_rel_paths=tracked)
    staged_files = _iter_staging_text_files(staging_dir, tracked_rel_paths=tracked)
    all_keys = sorted(set(baseline_hashes.keys()) | set(staged_files.keys()))

    diffs: List[FileDiffItem] = []
    for rel in all_keys:
        staged_p = staged_files.get(rel)
        real_p = real_files.get(rel)
        had_baseline = rel in baseline_hashes

        # Extra safety net: if the file physically exists in staging_dir, NEVER treat it as deleted
        if had_baseline and staged_p is None:
            cand_staged = (staging_dir / rel)
            if cand_staged.exists() and cand_staged.is_file():
                staged_p = cand_staged

        if had_baseline and staged_p is None:
            before = real_p.read_text(encoding="utf-8") if real_p and real_p.exists() else ""
            udiff = "".join(
                difflib.unified_diff(
                    before.splitlines(keepends=True),
                    [],
                    fromfile=f"a/{rel}",
                    tofile=f"b/{rel}",
                )
            )
            added, removed = _count_diff_lines(before, "")
            diffs.append(
                FileDiffItem(
                    file=rel,
                    status="deleted",
                    before_content=before,
                    after_content="",
                    unified_diff=udiff,
                    added_lines=added,
                    removed_lines=removed,
                )
            )
            continue

        if not had_baseline and staged_p is not None:
            after = staged_p.read_text(encoding="utf-8")
            udiff = "".join(
                difflib.unified_diff(
                    [],
                    after.splitlines(keepends=True),
                    fromfile=f"a/{rel}",
                    tofile=f"b/{rel}",
                )
            )
            added, removed = _count_diff_lines("", after)
            diffs.append(
                FileDiffItem(
                    file=rel,
                    status="added",
                    before_content="",
                    after_content=after,
                    unified_diff=udiff,
                    added_lines=added,
                    removed_lines=removed,
                )
            )
            continue

        if staged_p is not None and had_baseline:
            staged_hash = sha256_file(staged_p)
            if staged_hash == baseline_hashes[rel]:
                continue
            before = real_p.read_text(encoding="utf-8") if real_p and real_p.exists() else ""
            after = staged_p.read_text(encoding="utf-8")
            if before == after:
                continue
            udiff = "".join(
                difflib.unified_diff(
                    before.splitlines(keepends=True),
                    after.splitlines(keepends=True),
                    fromfile=f"a/{rel}",
                    tofile=f"b/{rel}",
                )
            )
            added, removed = _count_diff_lines(before, after)
            diffs.append(
                FileDiffItem(
                    file=rel,
                    status="modified",
                    before_content=before,
                    after_content=after,
                    unified_diff=udiff,
                    added_lines=added,
                    removed_lines=removed,
                )
            )

    return diffs


def prepare_candidate_staging(
    *,
    root_dir: Path,
    staging_root: Path,
    candidate_id: str,
    staging_dir: Path,
    baseline_hashes: Dict[str, str],
    target_files: List[str],
    file_overrides: Optional[Dict[str, str]] = None,
    candidate_tree: Optional[Dict[str, str]] = None,
) -> Path:
    """Materialize an exact isolated candidate source directory containing ONLY the files in candidate_tree."""
    if not _VALID_TURN_ID_RE.match(candidate_id):
        raise ValueError(f"Invalid candidate_id: {candidate_id!r}")
    staging_root_res = staging_root.resolve()
    candidate_dir = (staging_root_res / candidate_id).resolve()
    if candidate_dir.parent != staging_root_res:
        raise ValueError(f"Candidate path escaped staging_root: {candidate_dir}")
    if candidate_dir.exists():
        safe_discard_staging(staging_root_res, candidate_id, candidate_dir)
    candidate_dir.mkdir(parents=True, exist_ok=True)

    if candidate_tree is None:
        candidate_tree, _ = build_candidate_tree_snapshot(
            root_dir=root_dir,
            staging_dir=staging_dir,
            baseline_hashes=baseline_hashes,
            target_files=target_files,
            file_overrides=file_overrides,
        )

    for rel, content in candidate_tree.items():
        clean_rel = rel.replace("\\", "/")
        cand_target = (candidate_dir / clean_rel).resolve()
        if candidate_dir != cand_target and candidate_dir not in cand_target.parents:
            raise ValueError(f"Path escapes candidate workspace: {rel}")
        atomic_write_text(cand_target, content)

    return candidate_dir


def planned_targets(
    diffs: Iterable[str], accepted_files: Optional[List[str]], overrides: Dict[str, str],
) -> List[str]:
    """Use the same write set for validation, backups, conflict checks and application."""
    eligible = dict.fromkeys([*diffs, *overrides])
    if accepted_files is None:
        return list(eligible)
    return [f for f in dict.fromkeys(accepted_files) if f in eligible]


def accept_staging_changes(
    *,
    root_dir: Path,
    staging_dir: Path,
    baseline_hashes: Dict[str, str],
    accepted_files: Optional[List[str]] = None,
    file_overrides: Optional[Dict[str, str]] = None,
    discard_after: bool = True,
    staging_root: Optional[Path] = None,
    turn_id: Optional[str] = None,
) -> Tuple[List[str], List[str]]:
    """Atomically write back accepted whole-file changes (with optional user edits) from staging.

    Enforces:
    - Baseline hash conflict detection for modified/deleted files
    - Existing-file collision detection for newly added files (never silently overwrites)
    - All-or-nothing transactional rollback if any mid-flight write or delete raises an exception
    """
    root_dir = root_dir.resolve()
    file_overrides = file_overrides or {}
    diffs = compute_staging_diffs(root_dir, staging_dir, baseline_hashes)
    diff_by_file = {d.file: d for d in diffs}

    target_files = planned_targets(diff_by_file, accepted_files, file_overrides)

    # Optimistic conflict & added-file collision check
    conflicts: List[str] = []
    for rel in target_files:
        real_path = (root_dir / rel).resolve()
        if root_dir != real_path and root_dir not in real_path.parents:
            raise ValueError(f"Escaping path rejected: {rel}")
        if rel in baseline_hashes:
            if not real_path.exists() or sha256_file(real_path) != baseline_hashes[rel]:
                conflicts.append(rel)
        else:
            # Newly added file in staging must not silently overwrite an existing file on disk
            if real_path.exists():
                conflicts.append(rel)

    if conflicts:
        return [], conflicts

    # Capture pre-transaction raw bytes for all target paths to guarantee all-or-nothing rollback
    pre_tx_bytes: Dict[Path, Optional[bytes]] = {}
    planned_ops: List[Tuple[str, Path, Optional[str]]] = []
    for rel in target_files:
        real_path = (root_dir / rel).resolve()
        diff_item = diff_by_file.get(rel)
        if diff_item and diff_item.status == "deleted" and rel not in file_overrides:
            planned_ops.append((rel, real_path, None))
        elif rel in file_overrides:
            planned_ops.append((rel, real_path, file_overrides[rel]))
        elif diff_item is not None:
            planned_ops.append((rel, real_path, diff_item.after_content))
        else:
            staged_path = staging_dir / rel
            if not staged_path.exists():
                continue
            planned_ops.append((rel, real_path, staged_path.read_text(encoding="utf-8")))

        if real_path not in pre_tx_bytes:
            pre_tx_bytes[real_path] = real_path.read_bytes() if real_path.exists() and real_path.is_file() else None

    written: List[str] = []
    touched_paths: List[Path] = []
    try:
        for rel, real_path, new_content in planned_ops:
            touched_paths.append(real_path)
            if new_content is None:
                if real_path.exists():
                    real_path.unlink()
            else:
                atomic_write_text(real_path, new_content)
            written.append(rel)
    except Exception:
        # Roll back every touched file to exact pre-transaction bytes
        for path in reversed(touched_paths):
            _rollback_restore_bytes(path, pre_tx_bytes.get(path))
        raise

    if discard_after:
        if staging_root is not None and turn_id:
            safe_discard_staging(staging_root, turn_id, staging_dir)
        else:
            discard_staging(staging_dir)
    return written, []


def discard_staging(staging_dir: Optional[Union[str, Path]]) -> bool:
    """Safe wrapper for legacy callers; only removes directories nested inside .paper-workbench/staging/<turn_id>."""
    if staging_dir is None:
        return False
    raw_str = str(staging_dir).strip()
    if not raw_str or raw_str in (".", "..", "/", "\\"):
        logger.warning("Blocked unsafe legacy discard_staging call: %r", staging_dir)
        return False
    try:
        resolved = Path(raw_str).resolve()
    except OSError:
        return False
    if resolved.parent.name != "staging" or resolved.parent.parent.name != WORKBENCH_DIR_NAME:
        logger.warning("Blocked legacy discard_staging outside %s/staging: %s", WORKBENCH_DIR_NAME, resolved)
        return False
    return safe_discard_staging(resolved.parent, resolved.name, resolved)

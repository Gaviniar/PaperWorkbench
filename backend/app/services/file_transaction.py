"""Recoverable file transactions shared by Accept and Undo.

JSON strings preserve all UTF-8 bytes, including BOM and original line endings.
None is an absent path. Never use lossy decoding for a rollback image.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from app.db import WorkbenchDB
from app.services.project import atomic_write_text

Snapshot = dict[str, Optional[str]]


def target(root: Path, rel: str) -> Path:
    path = (root / rel).resolve()
    if root not in path.parents or not rel or Path(rel).is_absolute() or ".." in Path(rel).parts:
        raise ValueError(f"Invalid transaction path: {rel}")
    return path


def read(path: Path) -> Optional[str]:
    try:
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None


def digest(text: Optional[str]) -> str:
    return "__DELETED__" if text is None else hashlib.sha256(text.encode()).hexdigest()


def write(path: Path, content: Optional[str]) -> None:
    if content is None:
        path.unlink(missing_ok=True)
    else:
        atomic_write_text(path, content)


def snapshot(root: Path, plan: Snapshot) -> Snapshot:
    return {rel: read(target(root, rel)) for rel in plan}


def apply(root: Path, before: Snapshot, plan: Snapshot,
          writer: Callable[[Path, Optional[str]], None] = write) -> None:
    for rel, content in plan.items():
        path = target(root, rel)
        if read(path) != before[rel]:
            raise ValueError(f"文件在写入前发生变化：{rel}")
        writer(path, content)
    if snapshot(root, plan) != plan:
        raise ValueError("写入期间文件被其他程序修改，已中止提交。")


def begin(db: WorkbenchDB, tid: str, status: str, before: Snapshot,
          plan: Snapshot, staged: Optional[Snapshot] = None,
          staged_plan: Optional[Snapshot] = None) -> None:
    if db.list_wal_journal_turns():
        raise ValueError("存在未完成的文件事务，请重新打开工程恢复后再操作。")
    db.update_turn(tid, wal_journal={
        "version": 2, "restore_status": status, "turn_id": tid,
        "pre_backups": before, "post_images": plan,
        "staging_pre_backups": staged or {},
        "staging_extra": {rel: text for rel, text in (staged_plan or {}).items() if rel not in plan},
    })


def recover(db: WorkbenchDB, tid: str, root: Path, staging: Optional[Path]) -> None:
    """Rollback only our own writes. Archive ambiguous versions before retiring the WAL."""
    row = db.get_turn(tid)
    if not row or not row["wal_journal_json"]:
        return  # SQLite already committed, including clearing the journal.
    journal = json.loads(row["wal_journal_json"])
    plan = journal.get("post_images", {})
    conflicts = []
    for base, key in ((root, "pre_backups"), (staging, "staging_pre_backups")):
        expected = plan if base == root else {**plan, **journal.get("staging_extra", {})}
        for rel, old in journal.get(key, {}).items():
            if base is None or not base.is_dir():
                conflicts.append(rel)
                continue
            path = target(base, rel)
            try:
                current = read(path)
            except (UnicodeDecodeError, IsADirectoryError):
                conflicts.append(rel)
                continue
            if current == old:
                continue
            if rel not in expected or current != expected[rel]:
                conflicts.append(rel)
                continue
            write(path, old)
    if conflicts:
        report = root / ".paper-workbench" / "recovery" / f"{uuid.uuid4().hex}.json"
        atomic_write_text(report, json.dumps(
            {"preserved_files": sorted(set(conflicts)), "journal": journal},
            ensure_ascii=False, indent=2,
        ))
    status = journal.get("restore_status", "pending_review")
    if status == "pending_review" and (not staging or not staging.is_dir()):
        status = "partially_accepted" if json.loads(row["backup_files_json"]) else "expired"
        db.transition_turn_marks(tid, "open")
    db.update_turn(tid, status=status, wal_journal={})

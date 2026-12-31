"""SQLite persistence layer (WAL mode) with pure content-addressed translation cache."""
from __future__ import annotations

import json
import sqlite3
import threading
import weakref
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS glossary (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_term TEXT NOT NULL UNIQUE COLLATE NOCASE,
    target_term TEXT NOT NULL,
    locked INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS translation_cache (
    cache_key TEXT PRIMARY KEY,
    skeleton_hash TEXT NOT NULL,
    source_skeleton TEXT NOT NULL,
    translated_skeleton TEXT NOT NULL,
    matched_terms_json TEXT NOT NULL DEFAULT '[]',
    integrity_ok INTEGER NOT NULL DEFAULT 1,
    model_id TEXT NOT NULL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_trans_skeleton ON translation_cache(skeleton_hash);

CREATE TABLE IF NOT EXISTS translation_cache_terms (
    cache_key TEXT NOT NULL,
    source_term TEXT NOT NULL COLLATE NOCASE,
    PRIMARY KEY (cache_key, source_term),
    FOREIGN KEY (cache_key) REFERENCES translation_cache(cache_key) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_cache_terms_term ON translation_cache_terms(source_term);

CREATE TABLE IF NOT EXISTS agent_turns (
    turn_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    user_prompt TEXT NOT NULL,
    context_json TEXT NOT NULL DEFAULT '{}',
    staging_dir TEXT NOT NULL,
    baseline_hashes_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL,
    build_status TEXT NOT NULL DEFAULT '',
    diff_summary_json TEXT NOT NULL DEFAULT '{}',
    diffs_json TEXT NOT NULL DEFAULT '[]',
    backup_files_json TEXT NOT NULL DEFAULT '{}',
    post_accept_hashes_json TEXT NOT NULL DEFAULT '{}',
    wal_journal_json TEXT NOT NULL DEFAULT '',
    verified_tree_hash TEXT NOT NULL DEFAULT '',
    accept_seq INTEGER NOT NULL DEFAULT 0,
    assistant_reply TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS chat_sessions (
    session_id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    native_provider TEXT NOT NULL DEFAULT '',
    provider_session_id TEXT NOT NULL DEFAULT '',
    messages_json TEXT NOT NULL DEFAULT '[]',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS marks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mark_no INTEGER NOT NULL,
    source TEXT NOT NULL DEFAULT 'pdf',
    file_path TEXT NOT NULL,
    start_line INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    block_id TEXT NOT NULL DEFAULT '',
    selected_text TEXT NOT NULL DEFAULT '',
    raw_tex TEXT NOT NULL DEFAULT '',
    instruction TEXT NOT NULL,
    pdf_boxes_json TEXT NOT NULL DEFAULT '[]',
    thumbnail_path TEXT NOT NULL DEFAULT '',
    confidence TEXT NOT NULL DEFAULT 'exact',
    doc_revision INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'open',
    selected INTEGER NOT NULL DEFAULT 1,
    anchor_stale INTEGER NOT NULL DEFAULT 0,
    turn_id TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_marks_status ON marks(status);
CREATE INDEX IF NOT EXISTS idx_marks_turn ON marks(turn_id);
"""


class DatabaseClosedError(RuntimeError):
    """Raised when a retired/closed WorkbenchDB instance is accessed by a stale background task."""


def _close_conn_box(box: List[Optional[sqlite3.Connection]]) -> None:
    conn = box[0]
    box[0] = None
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass


class WorkbenchDB:
    """Thread-safe SQLite wrapper stored per paper project inside .paper-workbench/cache.db."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn_box: List[Optional[sqlite3.Connection]] = [None]
        self._closed: bool = False
        self._tx_depth: int = 0
        self._finalizer = weakref.finalize(self, _close_conn_box, self._conn_box)
        self._init_schema()

    @property
    def is_closed(self) -> bool:
        return self._closed

    def _get_connection_locked(self) -> sqlite3.Connection:
        if self._closed:
            raise DatabaseClosedError(f"WorkbenchDB has already been closed: {self.db_path}")
        conn = self._conn_box[0]
        if conn is None:
            conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA temp_store = MEMORY;")
            conn.execute("PRAGMA mmap_size = 67108864;")
            self._conn_box[0] = conn
        return conn

    def close(self) -> None:
        """Explicitly retire and close the persistent SQLite connection (prevents silent re-open)."""
        with self._lock:
            self._closed = True
            _close_conn_box(self._conn_box)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._get_connection_locked()
            self._tx_depth += 1
            is_outer = self._tx_depth == 1
            try:
                yield conn
                if is_outer:
                    conn.commit()
            except Exception:
                if is_outer:
                    try:
                        conn.rollback()
                    except sqlite3.Error:
                        pass
                raise
            finally:
                self._tx_depth -= 1

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)
            conn.execute("BEGIN IMMEDIATE")
            # Non-destructive migrations for existing project databases
            if "candidate" not in {r[1] for r in conn.execute("PRAGMA table_info(glossary)")}:
                conn.execute("ALTER TABLE glossary ADD COLUMN candidate INTEGER NOT NULL DEFAULT 0")
                # Older automatic terms had no origin flag and were never locked.
                conn.execute("UPDATE glossary SET candidate=1 WHERE locked=0 AND note=''")
            turn_cols = {r[1] for r in conn.execute("PRAGMA table_info(agent_turns)").fetchall()}
            if "backup_files_json" not in turn_cols:
                conn.execute("ALTER TABLE agent_turns ADD COLUMN backup_files_json TEXT NOT NULL DEFAULT '{}'")
            if "assistant_reply" not in turn_cols:
                conn.execute("ALTER TABLE agent_turns ADD COLUMN assistant_reply TEXT NOT NULL DEFAULT ''")
            if "diffs_json" not in turn_cols:
                conn.execute("ALTER TABLE agent_turns ADD COLUMN diffs_json TEXT NOT NULL DEFAULT '[]'")
            if "post_accept_hashes_json" not in turn_cols:
                conn.execute("ALTER TABLE agent_turns ADD COLUMN post_accept_hashes_json TEXT NOT NULL DEFAULT '{}'")
            if "wal_journal_json" not in turn_cols:
                conn.execute("ALTER TABLE agent_turns ADD COLUMN wal_journal_json TEXT NOT NULL DEFAULT ''")
            if "verified_tree_hash" not in turn_cols:
                conn.execute("ALTER TABLE agent_turns ADD COLUMN verified_tree_hash TEXT NOT NULL DEFAULT ''")
            if "accept_seq" not in turn_cols:
                conn.execute("ALTER TABLE agent_turns ADD COLUMN accept_seq INTEGER NOT NULL DEFAULT 0")
            mark_cols = {r[1] for r in conn.execute("PRAGMA table_info(marks)").fetchall()}
            if "thumbnail_path" not in mark_cols:
                conn.execute("ALTER TABLE marks ADD COLUMN thumbnail_path TEXT NOT NULL DEFAULT ''")
            sess_cols = {r[1] for r in conn.execute("PRAGMA table_info(chat_sessions)").fetchall()}
            if "provider_session_id" not in sess_cols:
                conn.execute(
                    "ALTER TABLE chat_sessions ADD COLUMN provider_session_id TEXT NOT NULL DEFAULT ''"
                )
            if "native_provider" not in sess_cols:
                conn.execute(
                    "ALTER TABLE chat_sessions ADD COLUMN native_provider TEXT NOT NULL DEFAULT ''"
                )
            # Even previously migrated IDs were inferred from a mutable UI field.
            if conn.execute("PRAGMA user_version").fetchone()[0] == 0:
                conn.execute("PRAGMA user_version = 1")
                conn.execute("UPDATE chat_sessions SET native_provider = '', provider_session_id = '' "
                             "WHERE provider_session_id != '' OR native_provider != ''")

    # --- Glossary CRUD ---

    def list_glossary(self) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, source_term, target_term, locked, candidate, note, updated_at FROM glossary ORDER BY locked DESC, source_term ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def upsert_glossary_term(
        self,
        source_term: str,
        target_term: str,
        locked: bool = True,
        note: str = "",
        respect_lock: bool = False,
    ) -> bool:
        """Insert or update a glossary term. Returns True if modified."""
        source_term = source_term.strip()
        target_term = target_term.strip()
        if not source_term or not target_term:
            return False
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT id, target_term, locked, candidate FROM glossary WHERE source_term = ? COLLATE NOCASE",
                (source_term,),
            ).fetchone()
            if existing:
                if respect_lock:
                    return False
                if existing["target_term"] == target_term and int(existing["locked"]) == int(locked) and not note and not existing["candidate"]:
                    return False
                conn.execute(
                    """
                    UPDATE glossary
                    SET target_term = ?, candidate = 0, locked = ?, note = CASE WHEN ? != '' THEN ? ELSE note END,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (target_term, int(locked), note, note, existing["id"]),
                )
                return True
            conn.execute(
                "INSERT INTO glossary(source_term, target_term, locked, note, candidate) VALUES (?, ?, ?, ?, ?)",
                (source_term, target_term, int(locked), note, int(respect_lock and not locked)),
            )
            return True

    def delete_glossary_term(self, source_term: str) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                "DELETE FROM glossary WHERE source_term = ? COLLATE NOCASE",
                (source_term.strip(),),
            )
            return cur.rowcount > 0

    def find_cache_keys_by_term(self, source_term: str) -> List[str]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT cache_key FROM translation_cache_terms WHERE source_term = ? COLLATE NOCASE",
                (source_term.strip(),),
            ).fetchall()
            return [r["cache_key"] for r in rows]

    def invalidate_cache_by_term(self, source_term: str) -> int:
        keys = self.find_cache_keys_by_term(source_term)
        if not keys:
            return 0
        with self.connect() as conn:
            placeholders = ",".join("?" for _ in keys)
            cur = conn.execute(
                f"DELETE FROM translation_cache WHERE cache_key IN ({placeholders})",
                keys,
            )
            return cur.rowcount

    # --- Pure Content-Addressed Translation Cache ---

    def get_translation(self, cache_key: str) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM translation_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            return dict(row) if row else None

    def get_translations_bulk(self, cache_keys: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        if not cache_keys:
            return {}
        unique_keys = list(dict.fromkeys(cache_keys))
        with self.connect() as conn:
            rows = {}
            for offset in range(0, len(unique_keys), 800):
                chunk = unique_keys[offset:offset + 800]
                placeholders = ",".join("?" for _ in chunk)
                for row in conn.execute(f"SELECT * FROM translation_cache WHERE cache_key IN ({placeholders})", chunk):
                    rows[row["cache_key"]] = dict(row)
            return rows

    def previous_translations(self, hashes: Sequence[str], model: str) -> Dict[str, Dict[str, Any]]:
        """Display-only fallback. A result with a different glossary must never satisfy a cache hit."""
        rows = {}
        if hashes:
            with self.connect() as conn:
                for offset in range(0, len(hashes), 800):
                    chunk = hashes[offset:offset + 800]
                    placeholders = ",".join("?" for _ in chunk)
                    for row in conn.execute(
                        f"SELECT * FROM translation_cache WHERE skeleton_hash IN ({placeholders}) "
                        "AND model_id=? AND integrity_ok=1 ORDER BY updated_at DESC, rowid DESC",
                        [*chunk, model],
                    ):
                        rows.setdefault(row["skeleton_hash"], dict(row))
        return rows

    def put_translation(
        self,
        *,
        cache_key: str,
        skeleton_hash: str,
        source_skeleton: str,
        translated_skeleton: str,
        matched_terms: Sequence[str],
        integrity_ok: bool,
        model_id: str,
    ) -> None:
        normalized_terms = sorted({t.strip() for t in matched_terms if t.strip()})
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO translation_cache(
                    cache_key, skeleton_hash, source_skeleton, translated_skeleton,
                    matched_terms_json, integrity_ok, model_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(cache_key) DO UPDATE SET
                    translated_skeleton = excluded.translated_skeleton,
                    matched_terms_json = excluded.matched_terms_json,
                    integrity_ok = excluded.integrity_ok,
                    model_id = excluded.model_id,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    cache_key,
                    skeleton_hash,
                    source_skeleton,
                    translated_skeleton,
                    json.dumps(normalized_terms, ensure_ascii=False),
                    int(integrity_ok),
                    model_id,
                ),
            )
            conn.execute("DELETE FROM translation_cache_terms WHERE cache_key = ?", (cache_key,))
            if normalized_terms:
                conn.executemany(
                    "INSERT OR IGNORE INTO translation_cache_terms(cache_key, source_term) VALUES (?, ?)",
                    [(cache_key, term) for term in normalized_terms],
                )

    def translation_stats(self) -> Dict[str, int]:
        with self.connect() as conn:
            total = conn.execute("SELECT COUNT(*) FROM translation_cache").fetchone()[0]
            glossary_cnt = conn.execute("SELECT COUNT(*) FROM glossary").fetchone()[0]
            return {"cached_entries": int(total), "glossary_terms": int(glossary_cnt)}

    def clear_translation_cache(self) -> int:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM translation_cache")
            conn.execute("DELETE FROM translation_cache_terms")
            return cur.rowcount

    # --- Agent Turns ---

    def create_turn(
        self,
        *,
        turn_id: str,
        session_id: str,
        provider: str,
        model: str,
        user_prompt: str,
        context_obj: Dict[str, Any],
        staging_dir: str,
        baseline_hashes: Dict[str, str],
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO agent_turns(
                    turn_id, session_id, provider, model, user_prompt,
                    context_json, staging_dir, baseline_hashes_json, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running')
                """,
                (
                    turn_id,
                    session_id,
                    provider,
                    model,
                    user_prompt,
                    json.dumps(context_obj, ensure_ascii=False),
                    staging_dir,
                    json.dumps(baseline_hashes, ensure_ascii=False),
                ),
            )

    def update_turn(
        self,
        turn_id: str,
        *,
        status: Optional[str] = None,
        build_status: Optional[str] = None,
        diff_summary: Optional[Dict[str, Any]] = None,
        diffs: Optional[List[Dict[str, Any]]] = None,
        baseline_hashes: Optional[Dict[str, str]] = None,
        backup_files: Optional[Dict[str, Optional[str]]] = None,
        post_accept_hashes: Optional[Dict[str, str]] = None,
        wal_journal: Optional[Dict[str, Any]] = None,
        verified_tree_hash: Optional[str] = None,
        accept_seq: Optional[int] = None,
        assistant_reply: Optional[str] = None,
    ) -> None:
        fields: List[str] = []
        values: List[Any] = []
        if status is not None:
            fields.append("status = ?")
            values.append(status)
        if build_status is not None:
            fields.append("build_status = ?")
            values.append(build_status)
        if diff_summary is not None:
            fields.append("diff_summary_json = ?")
            values.append(json.dumps(diff_summary, ensure_ascii=False))
        if diffs is not None:
            fields.append("diffs_json = ?")
            values.append(json.dumps(diffs, ensure_ascii=False))
        if baseline_hashes is not None:
            fields.append("baseline_hashes_json = ?")
            values.append(json.dumps(baseline_hashes, ensure_ascii=False))
        if backup_files is not None:
            fields.append("backup_files_json = ?")
            values.append(json.dumps(backup_files, ensure_ascii=False))
        if post_accept_hashes is not None:
            fields.append("post_accept_hashes_json = ?")
            values.append(json.dumps(post_accept_hashes, ensure_ascii=False))
        if wal_journal is not None:
            fields.append("wal_journal_json = ?")
            values.append(json.dumps(wal_journal, ensure_ascii=False) if wal_journal else "")
        if verified_tree_hash is not None:
            fields.append("verified_tree_hash = ?")
            values.append(verified_tree_hash)
        if accept_seq is not None:
            fields.append("accept_seq = ?")
            values.append(int(accept_seq))
        if assistant_reply is not None:
            fields.append("assistant_reply = ?")
            values.append(assistant_reply)
        if not fields:
            return
        values.append(turn_id)
        with self.connect() as conn:
            conn.execute(f"UPDATE agent_turns SET {', '.join(fields)} WHERE turn_id = ?", values)

    def next_accept_seq(self) -> int:
        """Allocate next monotonic accept write-back sequence number."""
        with self.connect() as conn:
            row = conn.execute("SELECT COALESCE(MAX(accept_seq), 0) + 1 FROM agent_turns").fetchone()
            return int(row[0]) if row else 1

    def commit_turn_accept_state(
        self,
        turn_id: str,
        *,
        status: str,
        build_status: str,
        diff_summary: Dict[str, Any],
        diffs: List[Dict[str, Any]],
        baseline_hashes: Dict[str, str],
        backup_files: Dict[str, Optional[str]],
        post_accept_hashes: Dict[str, str],
        verified_tree_hash: str = "",
        resolve_marks: bool = False,
    ) -> int:
        """Single atomic SQLite commit point: updates turn, clears wal_journal_json, allocates accept_seq,
        and resolves bound marks all inside ONE SQLite transaction."""
        with self.connect() as conn:
            seq_row = conn.execute("SELECT COALESCE(MAX(accept_seq), 0) + 1 FROM agent_turns").fetchone()
            next_seq = int(seq_row[0]) if seq_row else 1
            conn.execute(
                """
                UPDATE agent_turns
                SET status = ?,
                    build_status = ?,
                    diff_summary_json = ?,
                    diffs_json = ?,
                    baseline_hashes_json = ?,
                    backup_files_json = ?,
                    post_accept_hashes_json = ?,
                    wal_journal_json = '',
                    verified_tree_hash = ?,
                    accept_seq = ?
                WHERE turn_id = ?
                """,
                (
                    status,
                    build_status,
                    json.dumps(diff_summary, ensure_ascii=False),
                    json.dumps(diffs, ensure_ascii=False),
                    json.dumps(baseline_hashes, ensure_ascii=False),
                    json.dumps(backup_files, ensure_ascii=False),
                    json.dumps(post_accept_hashes, ensure_ascii=False),
                    verified_tree_hash,
                    next_seq,
                    turn_id,
                ),
            )
            if resolve_marks:
                conn.execute(
                    """
                    UPDATE marks
                    SET status = 'resolved', selected = 0, updated_at = CURRENT_TIMESTAMP
                    WHERE turn_id = ?
                    """,
                    (turn_id,),
                )
            return next_seq

    def commit_turn_undo(self, turn_id: str, accept_seq: int) -> None:
        with self.connect() as conn:
            updated = conn.execute(
                """UPDATE agent_turns SET status='undone', wal_journal_json=''
                   WHERE turn_id=? AND accept_seq=? AND status IN ('accepted','partially_accepted')
                   AND wal_journal_json!=''""", (turn_id, accept_seq),
            )
            if updated.rowcount != 1:
                raise ValueError("撤销目标已改变")
            conn.execute(
                "UPDATE marks SET status='open', turn_id='', updated_at=CURRENT_TIMESTAMP WHERE turn_id=?",
                (turn_id,),
            )

    def list_wal_journal_turns(self) -> List[Dict[str, Any]]:
        """Return any turns carrying an uncommitted crash-recovery wal_journal_json."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM agent_turns WHERE wal_journal_json IS NOT NULL AND wal_journal_json != ''"
            ).fetchall()
            return [dict(r) for r in rows]

    def list_interrupted_transition_turns(self) -> List[Dict[str, Any]]:
        """Return any turns left in intermediate accepting/verifying/rejecting states after a crash."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM agent_turns WHERE status IN ('accepting', 'verifying', 'rejecting')"
            ).fetchall()
            return [dict(r) for r in rows]

    def list_stale_running_turns(self) -> List[Dict[str, Any]]:
        """Return turns left in 'running' status when a workspace was closed or crashed mid-turn."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM agent_turns WHERE status = 'running'"
            ).fetchall()
            return [dict(r) for r in rows]

    def list_session_turns(self, session_id: str, limit: int = 8) -> List[Dict[str, Any]]:
        """Return recent turns belonging to session_id in chronological order."""
        if not session_id:
            return []
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM agent_turns
                WHERE session_id = ? AND status IN ('completed', 'pending_review', 'accepted', 'rejected')
                ORDER BY rowid DESC
                LIMIT ?
                """,
                (session_id, int(limit)),
            ).fetchall()
            out = [dict(r) for r in rows]
            out.reverse()
            return out

    def get_turn(self, turn_id: str) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM agent_turns WHERE turn_id = ?", (turn_id,)).fetchone()
            return dict(row) if row else None

    def list_turns(self, limit: int = 30) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM agent_turns ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def save_turn_backup(
        self,
        turn_id: str,
        backup_files: Dict[str, Optional[str]],
        post_accept_hashes: Optional[Dict[str, str]] = None,
    ) -> None:
        with self.connect() as conn:
            if post_accept_hashes is not None:
                conn.execute(
                    "UPDATE agent_turns SET backup_files_json = ?, post_accept_hashes_json = ? WHERE turn_id = ?",
                    (
                        json.dumps(backup_files, ensure_ascii=False),
                        json.dumps(post_accept_hashes, ensure_ascii=False),
                        turn_id,
                    ),
                )
            else:
                conn.execute(
                    "UPDATE agent_turns SET backup_files_json = ? WHERE turn_id = ?",
                    (json.dumps(backup_files, ensure_ascii=False), turn_id),
                )

    def cas_turn_status(
        self,
        turn_id: str,
        expected_statuses: Sequence[str],
        new_status: str,
    ) -> bool:
        """Atomically transition turn status only if its current status matches expected_statuses."""
        if not expected_statuses:
            return False
        ph = ",".join("?" for _ in expected_statuses)
        with self.connect() as conn:
            cur = conn.execute(
                f"UPDATE agent_turns SET status = ? WHERE turn_id = ? AND status IN ({ph})",
                [new_status, turn_id, *expected_statuses],
            )
            return cur.rowcount > 0

    def get_active_turns(self) -> Dict[str, Optional[Dict[str, Any]]]:
        """Return latest pending_review/in-transition diff turn and latest running turn for reconnect recovery."""
        with self.connect() as conn:
            pending = conn.execute(
                """
                SELECT * FROM agent_turns
                WHERE status IN ('pending_review', 'accepting', 'verifying')
                ORDER BY rowid DESC
                LIMIT 1
                """
            ).fetchone()
            running = conn.execute(
                """
                SELECT * FROM agent_turns
                WHERE status = 'running'
                ORDER BY rowid DESC
                LIMIT 1
                """
            ).fetchone()
            return {
                "pending_review": dict(pending) if pending else None,
                "running": dict(running) if running else None,
            }

    def get_last_undoable_turn(self) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM agent_turns
                WHERE status IN ('accepted', 'partially_accepted')
                  AND backup_files_json IS NOT NULL
                  AND backup_files_json != '{}'
                ORDER BY accept_seq DESC, rowid DESC
                LIMIT 1
                """
            ).fetchone()
            return dict(row) if row else None

    # --- Persistent Short Chat Sessions ---

    def supersede_and_publish_turn(
        self,
        new_turn_id: str,
        *,
        prev_turn_id: Optional[str],
        build_status: str,
        diff_summary: Dict[str, Any],
        diffs: List[Dict[str, Any]],
        verified_tree_hash: str,
        assistant_reply: str,
    ) -> None:
        """Atomically supersede an existing pending_review turn (if any), transfer its in_review marks,
        and publish new_turn_id as the single active pending_review turn inside ONE SQLite transaction."""
        with self.connect() as conn:
            if prev_turn_id:
                conn.execute(
                    """
                    UPDATE agent_turns
                    SET status = CASE
                        WHEN backup_files_json IS NOT NULL
                             AND TRIM(backup_files_json) != ''
                             AND TRIM(backup_files_json) != '{}'
                        THEN 'partially_accepted'
                        ELSE 'superseded'
                    END
                    WHERE turn_id = ? AND status = 'pending_review'
                    """,
                    (prev_turn_id,),
                )
                conn.execute(
                    """
                    UPDATE marks
                    SET turn_id = ?, status = 'in_review', updated_at = CURRENT_TIMESTAMP
                    WHERE turn_id = ? AND status = 'in_review'
                    """,
                    (new_turn_id, prev_turn_id),
                )
            conn.execute(
                """
                UPDATE agent_turns
                SET status = 'pending_review',
                    build_status = ?,
                    diff_summary_json = ?,
                    diffs_json = ?,
                    verified_tree_hash = ?,
                    assistant_reply = ?
                WHERE turn_id = ?
                """,
                (
                    build_status,
                    json.dumps(diff_summary, ensure_ascii=False),
                    json.dumps(diffs, ensure_ascii=False),
                    verified_tree_hash,
                    assistant_reply,
                    new_turn_id,
                ),
            )

    def list_turn_mark_ids(self, turn_id: str, status: str = "in_review") -> List[int]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id FROM marks WHERE turn_id = ? AND status = ? ORDER BY mark_no ASC",
                (turn_id, status),
            ).fetchall()
            return [int(r[0]) for r in rows]

    def upsert_session(
        self,
        *,
        session_id: str,
        title: str,
        provider: str,
        model: str,
        messages: List[Dict[str, Any]],
        provider_session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        clean_title = (title or "").strip()[:120] or "未命名短会话"
        with self.connect() as conn:
            if provider_session_id is None:
                conn.execute(
                    """
                    INSERT INTO chat_sessions(session_id, title, provider, model, messages_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(session_id) DO UPDATE SET
                        title = CASE WHEN excluded.title != '' THEN excluded.title ELSE chat_sessions.title END,
                        provider = excluded.provider,
                        model = excluded.model,
                        messages_json = excluded.messages_json,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (session_id, clean_title, provider, model, json.dumps(messages, ensure_ascii=False)),
                )
            else:
                native_prov = provider if provider_session_id else ""
                conn.execute(
                    """
                    INSERT INTO chat_sessions(
                        session_id, title, provider, model, native_provider, provider_session_id, messages_json, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(session_id) DO UPDATE SET
                        title = CASE WHEN excluded.title != '' THEN excluded.title ELSE chat_sessions.title END,
                        provider = excluded.provider,
                        model = excluded.model,
                        native_provider = excluded.native_provider,
                        provider_session_id = excluded.provider_session_id,
                        messages_json = excluded.messages_json,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (
                        session_id,
                        clean_title,
                        provider,
                        model,
                        native_prov,
                        provider_session_id,
                        json.dumps(messages, ensure_ascii=False),
                    ),
                )
            row = conn.execute(
                "SELECT * FROM chat_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            assert row is not None
            return self._row_to_session(row)

    def get_session_provider_id(self, session_id: str, provider: str) -> str:
        """Return stored native provider_session_id strictly when native_provider matches provider."""
        if not session_id or not provider:
            return ""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT native_provider, provider_session_id FROM chat_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if not row:
                return ""
            if str(row["native_provider"] or "") != provider:
                return ""
            return str(row["provider_session_id"] or "")

    def get_session_native_provider(self, session_id: str) -> str:
        """Return the provider currently owning the native session binding (or empty string)."""
        if not session_id:
            return ""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT native_provider, provider_session_id FROM chat_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if not row:
                return ""
            if not str(row["provider_session_id"] or "").strip():
                return ""
            return str(row["native_provider"] or "")

    def clear_session_native_binding(self, session_id: str) -> None:
        """Invalidate stored native provider binding without erasing UI chat messages."""
        if not session_id:
            return
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE chat_sessions
                SET native_provider = '',
                    provider_session_id = '',
                    updated_at = CURRENT_TIMESTAMP
                WHERE session_id = ?
                """,
                (session_id,),
            )

    def update_session_provider_id(
        self,
        session_id: str,
        *,
        provider: str,
        model: str,
        provider_session_id: str,
        title: str = "",
    ) -> None:
        """Persist native provider thread/session id and its owning native_provider."""
        if not session_id:
            return
        clean_title = (title or "").strip()[:120] or "短会话记录"
        native_prov = provider if provider_session_id else ""
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO chat_sessions(
                    session_id, title, provider, model, native_provider, provider_session_id, messages_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, '[]', CURRENT_TIMESTAMP)
                ON CONFLICT(session_id) DO UPDATE SET
                    provider = excluded.provider,
                    model = CASE WHEN excluded.model != '' THEN excluded.model ELSE chat_sessions.model END,
                    native_provider = excluded.native_provider,
                    provider_session_id = excluded.provider_session_id,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (session_id, clean_title, provider, model, native_prov, provider_session_id),
            )

    @staticmethod
    def _row_to_session(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        msgs = json.loads(d.get("messages_json") or "[]")
        return {
            "session_id": d["session_id"],
            "title": d["title"],
            "provider": d["provider"],
            "model": d["model"],
            "native_provider": d.get("native_provider") or "",
            "provider_session_id": d.get("provider_session_id") or "",
            "message_count": len(msgs),
            "messages": msgs,
            "created_at": str(d.get("created_at") or ""),
            "updated_at": str(d.get("updated_at") or ""),
        }

    def list_sessions(self, limit: int = 40) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM chat_sessions ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            out = []
            for r in rows:
                item = self._row_to_session(r)
                item.pop("messages", None)
                out.append(item)
            return out

    def get_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM chat_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return self._row_to_session(row) if row else None

    def delete_session(self, session_id: str) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM chat_sessions WHERE session_id = ?", (session_id,))
            return cur.rowcount > 0

    def reset_session_provider(
        self,
        session_id: str,
        *,
        messages: Optional[List[Dict[str, Any]]] = None,
        title: Optional[str] = None,
        provider: Optional[str] = None,
        model: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Clear stored native provider_session_id, detach old agent_turns from session history
        fallback, and optionally persist truncated branch messages inside one transaction."""
        if not session_id:
            return None
        archived_sid = f"{session_id}__branch_{int(__import__('time').time() * 1000)}"
        with self.connect() as conn:
            # Detach prior agent_turns so _build_session_history_context cannot resurrect truncated branches
            conn.execute(
                "UPDATE agent_turns SET session_id = ? WHERE session_id = ?",
                (archived_sid, session_id),
            )
            existing = conn.execute(
                "SELECT * FROM chat_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if existing is not None:
                new_title = (title or "").strip()[:120] if title is not None else str(existing["title"] or "")
                new_provider = provider if provider is not None else str(existing["provider"] or "")
                new_model = model if model is not None else str(existing["model"] or "")
                new_msgs_json = (
                    json.dumps(messages, ensure_ascii=False)
                    if messages is not None
                    else str(existing["messages_json"] or "[]")
                )
                conn.execute(
                    """
                    UPDATE chat_sessions
                    SET title = ?,
                        provider = ?,
                        model = ?,
                        native_provider = '',
                        provider_session_id = '',
                        messages_json = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE session_id = ?
                    """,
                    (new_title, new_provider, new_model, new_msgs_json, session_id),
                )
            elif messages is not None:
                clean_title = (title or "").strip()[:120] or "短会话记录"
                conn.execute(
                    """
                    INSERT INTO chat_sessions(
                        session_id, title, provider, model, native_provider, provider_session_id, messages_json, updated_at
                    )
                    VALUES (?, ?, ?, ?, '', '', ?, CURRENT_TIMESTAMP)
                    """,
                    (
                        session_id,
                        clean_title,
                        provider or "",
                        model or "",
                        json.dumps(messages, ensure_ascii=False),
                    ),
                )
            row = conn.execute(
                "SELECT * FROM chat_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return self._row_to_session(row) if row else None

    # --- Batch Marks Queue CRUD ---

    def _row_to_mark(self, row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        thumb_path = d.get("thumbnail_path") or ""
        mid = int(d["id"])
        return {
            "id": mid,
            "mark_no": int(d["mark_no"]),
            "source": d["source"],
            "file": d["file_path"],
            "start_line": int(d["start_line"]),
            "end_line": int(d["end_line"]),
            "block_id": d["block_id"] or "",
            "selected_text": d["selected_text"] or "",
            "raw_tex": d["raw_tex"] or "",
            "instruction": d["instruction"],
            "pdf_boxes": json.loads(d["pdf_boxes_json"] or "[]"),
            "thumbnail_url": f"/api/marks/{mid}/thumbnail" if thumb_path else "",
            "thumbnail_path": thumb_path,
            "confidence": d["confidence"] or "exact",
            "doc_revision": int(d["doc_revision"] or 1),
            "status": d["status"] or "open",
            "selected": bool(d["selected"]),
            "anchor_stale": bool(d["anchor_stale"]),
            "turn_id": d["turn_id"] or "",
            "created_at": str(d["created_at"] or ""),
            "updated_at": str(d["updated_at"] or ""),
        }

    def create_mark(
        self,
        *,
        source: str,
        file_path: str,
        start_line: int,
        end_line: int,
        block_id: str,
        selected_text: str,
        raw_tex: str,
        instruction: str,
        pdf_boxes: List[Dict[str, Any]],
        confidence: str,
        doc_revision: int,
        thumbnail_path: str = "",
    ) -> Dict[str, Any]:
        with self.connect() as conn:
            next_no = conn.execute("SELECT COALESCE(MAX(mark_no), 0) + 1 FROM marks").fetchone()[0]
            cur = conn.execute(
                """
                INSERT INTO marks(
                    mark_no, source, file_path, start_line, end_line, block_id,
                    selected_text, raw_tex, instruction, pdf_boxes_json, thumbnail_path,
                    confidence, doc_revision, status, selected, anchor_stale
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', 1, 0)
                """,
                (
                    int(next_no),
                    source,
                    file_path,
                    int(start_line),
                    int(end_line),
                    block_id,
                    selected_text,
                    raw_tex,
                    instruction.strip(),
                    json.dumps(pdf_boxes, ensure_ascii=False),
                    thumbnail_path,
                    confidence,
                    int(doc_revision),
                ),
            )
            row = conn.execute("SELECT * FROM marks WHERE id = ?", (cur.lastrowid,)).fetchone()
            assert row is not None
            return self._row_to_mark(row)

    def get_mark(self, mark_id: int) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM marks WHERE id = ?", (mark_id,)).fetchone()
            return self._row_to_mark(row) if row else None

    def list_marks(
        self,
        *,
        status: Optional[str] = None,
        selected_only: bool = False,
        mark_ids: Optional[Sequence[int]] = None,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if status and status != "all":
            if status == "active":
                clauses.append("status IN ('open', 'in_review')")
            else:
                clauses.append("status = ?")
                params.append(status)
        if selected_only:
            clauses.append("selected = 1")
        if mark_ids:
            ph = ",".join("?" for _ in mark_ids)
            clauses.append(f"id IN ({ph})")
            params.extend(int(m) for m in mark_ids)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM marks {where} ORDER BY mark_no ASC",
                params,
            ).fetchall()
            return [self._row_to_mark(r) for r in rows]

    def update_mark(
        self,
        mark_id: int,
        *,
        instruction: Optional[str] = None,
        selected: Optional[bool] = None,
        status: Optional[str] = None,
        start_line: Optional[int] = None,
        end_line: Optional[int] = None,
        block_id: Optional[str] = None,
        pdf_boxes: Optional[List[Dict[str, Any]]] = None,
        anchor_stale: Optional[bool] = None,
        doc_revision: Optional[int] = None,
        turn_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        fields: List[str] = []
        values: List[Any] = []
        if instruction is not None:
            fields.append("instruction = ?")
            values.append(instruction.strip())
        if selected is not None:
            fields.append("selected = ?")
            values.append(int(selected))
        if status is not None:
            fields.append("status = ?")
            values.append(status)
        if start_line is not None:
            fields.append("start_line = ?")
            values.append(int(start_line))
        if end_line is not None:
            fields.append("end_line = ?")
            values.append(int(end_line))
        if block_id is not None:
            fields.append("block_id = ?")
            values.append(block_id)
        if pdf_boxes is not None:
            fields.append("pdf_boxes_json = ?")
            values.append(json.dumps(pdf_boxes, ensure_ascii=False))
        if anchor_stale is not None:
            fields.append("anchor_stale = ?")
            values.append(int(anchor_stale))
        if doc_revision is not None:
            fields.append("doc_revision = ?")
            values.append(int(doc_revision))
        if turn_id is not None:
            fields.append("turn_id = ?")
            values.append(turn_id)
        if not fields:
            return self.get_mark(mark_id)
        fields.append("updated_at = CURRENT_TIMESTAMP")
        values.append(mark_id)
        with self.connect() as conn:
            conn.execute(f"UPDATE marks SET {', '.join(fields)} WHERE id = ?", values)
            row = conn.execute("SELECT * FROM marks WHERE id = ?", (mark_id,)).fetchone()
            return self._row_to_mark(row) if row else None

    def set_all_open_marks_selected(self, selected: bool) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE marks SET selected = ?, updated_at = CURRENT_TIMESTAMP WHERE status = 'open'",
                (int(selected),),
            )
            return cur.rowcount

    def bind_marks_to_turn(self, mark_ids: Sequence[int], turn_id: str, status: str = "in_review") -> int:
        if not mark_ids:
            return 0
        ph = ",".join("?" for _ in mark_ids)
        with self.connect() as conn:
            cur = conn.execute(
                f"UPDATE marks SET status = ?, turn_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id IN ({ph})",
                [status, turn_id, *[int(m) for m in mark_ids]],
            )
            return cur.rowcount

    def transition_turn_marks(self, turn_id: str, new_status: str) -> int:
        clear_turn = "" if new_status == "open" else turn_id
        deselect_sql = ", selected = 0" if new_status == "resolved" else ""
        with self.connect() as conn:
            cur = conn.execute(
                f"UPDATE marks SET status = ?, turn_id = ?{deselect_sql}, updated_at = CURRENT_TIMESTAMP WHERE turn_id = ?",
                (new_status, clear_turn, turn_id),
            )
            return cur.rowcount

    def delete_mark(self, mark_id: int) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM marks WHERE id = ?", (mark_id,))
            return cur.rowcount > 0

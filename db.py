"""SQLite persistence: tracked repos + cached git state.

A single connection guarded by a lock. All public functions are synchronous and
meant to be called from the event loop via ``asyncio.to_thread`` (see manager).

``repos`` is the source of truth; ``repo_state`` and ``remote_branches`` are
caches that are fully reconstructable by re-running git, so they can be wiped
and rebuilt at any time.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Optional

import platform_service

SCHEMA_VERSION = 1

_conn: Optional[sqlite3.Connection] = None
_lock = threading.Lock()


def _configure(conn: sqlite3.Connection) -> sqlite3.Connection:
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    # FULL: each commit is fsynced, so committed data survives power loss / a
    # hard reboot, not just a clean process exit.
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _connect() -> sqlite3.Connection:
    path = platform_service.db_path()
    conn = sqlite3.connect(str(path), check_same_thread=False)
    return _configure(conn)


def init(db_file: Optional[Path] = None) -> None:
    """Open the connection and apply migrations. Idempotent."""
    global _conn
    with _lock:
        if _conn is not None:
            return
        if db_file is not None:
            conn = sqlite3.connect(str(db_file), check_same_thread=False)
            _conn = _configure(conn)
        else:
            _conn = _connect()
        _migrate(_conn)


def close() -> None:
    global _conn
    with _lock:
        if _conn is not None:
            # Fold the WAL back into the main db file on clean shutdown.
            try:
                _conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            _conn.close()
            _conn = None


def _migrate(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);

        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT
        );

        CREATE TABLE IF NOT EXISTS repos (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            path      TEXT NOT NULL UNIQUE,
            label     TEXT,
            added_at  REAL NOT NULL,
            enabled   INTEGER NOT NULL DEFAULT 1,
            notes     TEXT DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS repo_state (
            repo_id          INTEGER PRIMARY KEY REFERENCES repos(id) ON DELETE CASCADE,
            origin_url       TEXT,
            current_branch   TEXT,
            head_sha         TEXT,
            detached         INTEGER NOT NULL DEFAULT 0,
            upstream         TEXT,
            ahead            INTEGER NOT NULL DEFAULT 0,
            behind           INTEGER NOT NULL DEFAULT 0,
            untracked_count  INTEGER NOT NULL DEFAULT 0,
            modified_count   INTEGER NOT NULL DEFAULT 0,
            staged_count     INTEGER NOT NULL DEFAULT 0,
            ignored_count    INTEGER NOT NULL DEFAULT 0,
            out_of_sync      INTEGER NOT NULL DEFAULT 0,
            has_commits      INTEGER NOT NULL DEFAULT 1,
            is_git           INTEGER NOT NULL DEFAULT 1,
            version_txt      TEXT,
            last_status_at   REAL,
            last_fetch_at    REAL,
            last_fetch_error TEXT,
            refreshing       INTEGER NOT NULL DEFAULT 0,
            modified_at      REAL
        );

        CREATE TABLE IF NOT EXISTS remote_branches (
            repo_id        INTEGER NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
            name           TEXT NOT NULL,
            ref            TEXT NOT NULL,
            sha            TEXT NOT NULL,
            committed_at   REAL,
            ahead_of_head  INTEGER NOT NULL DEFAULT 0,
            behind_head    INTEGER NOT NULL DEFAULT 0,
            is_current     INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (repo_id, name)
        );
        """
    )
    # Additive column migrations for databases created by earlier versions.
    existing = {r["name"] for r in conn.execute("PRAGMA table_info(repo_state)")}
    if "modified_at" not in existing:
        conn.execute("ALTER TABLE repo_state ADD COLUMN modified_at REAL")
    row = conn.execute("SELECT version FROM schema_version").fetchone()
    if row is None:
        conn.execute("INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))
    conn.commit()


# --- settings (key/value) -------------------------------------------------

def get_setting(key: str, default: Optional[str] = None) -> Optional[str]:
    with _lock:
        row = _conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    with _lock:
        _conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        _conn.commit()


# --- repos CRUD -----------------------------------------------------------

def add_repo(path: str, label: str) -> int:
    with _lock:
        cur = _conn.execute(
            "INSERT INTO repos (path, label, added_at, enabled, notes) VALUES (?, ?, ?, 1, '')",
            (path, label, time.time()),
        )
        repo_id = int(cur.lastrowid)
        _conn.execute("INSERT INTO repo_state (repo_id) VALUES (?)", (repo_id,))
        _conn.commit()
        return repo_id


def remove_repo(repo_id: int) -> None:
    with _lock:
        _conn.execute("DELETE FROM repos WHERE id = ?", (repo_id,))
        _conn.commit()


def get_repo(repo_id: int) -> Optional[dict]:
    with _lock:
        row = _conn.execute("SELECT * FROM repos WHERE id = ?", (repo_id,)).fetchone()
        return dict(row) if row else None


def get_repo_by_path(path: str) -> Optional[dict]:
    with _lock:
        row = _conn.execute("SELECT * FROM repos WHERE path = ?", (path,)).fetchone()
        return dict(row) if row else None


def list_repos() -> list[dict]:
    with _lock:
        rows = _conn.execute("SELECT * FROM repos ORDER BY id").fetchall()
        return [dict(r) for r in rows]


def update_repo(repo_id: int, **fields: Any) -> None:
    allowed = {"label", "notes", "enabled"}
    cols = {k: v for k, v in fields.items() if k in allowed}
    if not cols:
        return
    assignments = ", ".join(f"{k} = ?" for k in cols)
    values = list(cols.values()) + [repo_id]
    with _lock:
        _conn.execute(f"UPDATE repos SET {assignments} WHERE id = ?", values)
        _conn.commit()


# --- repo_state -----------------------------------------------------------

_STATE_COLS = (
    "origin_url", "current_branch", "head_sha", "detached", "upstream",
    "ahead", "behind", "untracked_count", "modified_count", "staged_count",
    "ignored_count", "out_of_sync", "has_commits", "is_git", "version_txt",
    "last_status_at", "last_fetch_at", "last_fetch_error", "refreshing",
    "modified_at",
)


def update_state(repo_id: int, **fields: Any) -> None:
    cols = {k: v for k, v in fields.items() if k in _STATE_COLS}
    if not cols:
        return
    assignments = ", ".join(f"{k} = ?" for k in cols)
    values = list(cols.values()) + [repo_id]
    with _lock:
        # Ensure the row exists (defensive — add_repo creates it).
        _conn.execute("INSERT OR IGNORE INTO repo_state (repo_id) VALUES (?)", (repo_id,))
        _conn.execute(f"UPDATE repo_state SET {assignments} WHERE repo_id = ?", values)
        _conn.commit()


def get_state(repo_id: int) -> Optional[dict]:
    with _lock:
        row = _conn.execute("SELECT * FROM repo_state WHERE repo_id = ?", (repo_id,)).fetchone()
        return dict(row) if row else None


# --- remote_branches ------------------------------------------------------

def replace_remote_branches(repo_id: int, branches: list[dict]) -> None:
    """Wipe and rewrite the cached remote branch list for a repo."""
    with _lock:
        _conn.execute("DELETE FROM remote_branches WHERE repo_id = ?", (repo_id,))
        _conn.executemany(
            """INSERT INTO remote_branches
               (repo_id, name, ref, sha, committed_at, ahead_of_head, behind_head, is_current)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (repo_id, b["name"], b["ref"], b["sha"], b.get("committed_at"),
                 b.get("ahead_of_head", 0), b.get("behind_head", 0), 1 if b.get("is_current") else 0)
                for b in branches
            ],
        )
        _conn.commit()


def get_remote_branches(repo_id: int) -> list[dict]:
    with _lock:
        rows = _conn.execute(
            "SELECT * FROM remote_branches WHERE repo_id = ? ORDER BY committed_at DESC",
            (repo_id,),
        ).fetchall()
        return [dict(r) for r in rows]

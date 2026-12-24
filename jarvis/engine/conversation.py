"""Small SQLite store for local conversation continuity.

Only conversation text is stored: no credentials, audio, screenshots or model
secrets. Writing is disabled when `privacy.save_conversations` is false; the
router then keeps only a short in-memory context for the current run.
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from pathlib import Path

from .. import paths
from .brains.opencode import scrub

MAX_CHARS = 1200


class ConversationStore:
    def __init__(self, enabled: bool = True, db_path: Path | None = None):
        self.enabled = bool(enabled)
        self.path = Path(db_path or (paths.DATA_DIR / "conversations.sqlite3"))
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self.last_error: str | None = None
        if self.enabled:
            self._open()

    def _open(self) -> None:
        try:
            paths.ensure_dirs()
            self._conn = sqlite3.connect(
                str(self.path), timeout=2.0, check_same_thread=False
            )
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    role TEXT NOT NULL,
                    text TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT '',
                    lang TEXT NOT NULL DEFAULT ''
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS turns_ts_idx ON turns(ts)"
            )
            self._conn.commit()
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        except sqlite3.Error as exc:
            self.last_error = str(exc)
            self._conn = None

    def add(self, role: str, text: str, *, source: str = "",
            lang: str = "") -> bool:
        if not self.enabled or role not in {"user", "assistant"}:
            return False
        content = scrub(text).strip()[:MAX_CHARS]
        if not content:
            return False
        with self._lock:
            if self._conn is None:
                self._open()
            if self._conn is None:
                return False
            try:
                self._conn.execute(
                    "INSERT INTO turns(ts, role, text, source, lang) VALUES(?,?,?,?,?)",
                    (time.time(), role, content, scrub(source)[:40], scrub(lang)[:20]),
                )
                self._conn.commit()
                return True
            except sqlite3.Error as exc:
                self.last_error = str(exc)
                return False

    def add_turn(self, user: str, assistant: str, *, source: str = "",
                 lang: str = "") -> None:
        self.add("user", user, source=source, lang=lang)
        self.add("assistant", assistant, source=source, lang=lang)

    def recent(self, limit: int = 16) -> list[tuple[str, str]]:
        """Return recent turns oldest-first as (role, text) pairs."""
        if not self.enabled or limit <= 0:
            return []
        with self._lock:
            if self._conn is None:
                self._open()
            if self._conn is None:
                return []
            try:
                rows = self._conn.execute(
                    "SELECT role, text FROM turns ORDER BY id DESC LIMIT ?",
                    (min(int(limit), 200),),
                ).fetchall()
                return [(str(r[0]), str(r[1])) for r in reversed(rows)]
            except sqlite3.Error as exc:
                self.last_error = str(exc)
                return []

    def count(self) -> int:
        if not self.enabled:
            return 0
        with self._lock:
            if self._conn is None:
                self._open()
            if self._conn is None:
                return 0
            try:
                return int(self._conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0])
            except sqlite3.Error:
                return 0

    def clear(self) -> bool:
        if not self.enabled:
            return True
        with self._lock:
            if self._conn is None:
                self._open()
            if self._conn is None:
                return False
            try:
                self._conn.execute("DELETE FROM turns")
                self._conn.execute("DELETE FROM sqlite_sequence WHERE name='turns'")
                self._conn.commit()
                return True
            except sqlite3.Error as exc:
                self.last_error = str(exc)
                return False

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
                self._conn = None

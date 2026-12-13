"""SQLite access shared by the relay and the receiver.

FastAPI runs plain ``def`` endpoints in a thread pool while the asyncio loop runs in its own thread, so one shared
connection was used by several threads at once (``check_same_thread=False``): overlapping calls failed with
"bad parameter or other API misuse" or read a row as missing. Each thread now gets its own connection to the same
file; WAL lets them read side by side and writers wait (``timeout``) instead of failing.
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path


class DB:
    def __init__(self, path: Path, timeout: float = 10.0):
        self.path, self.timeout = str(path), timeout
        self._local = threading.local()
        self.execute("PRAGMA journal_mode=WAL")

    def _conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.path, isolation_level=None, timeout=self.timeout)
            c.row_factory = sqlite3.Row
            self._local.conn = c
        return c

    def execute(self, sql: str, params=()) -> sqlite3.Cursor:
        return self._conn().execute(sql, params)

    @contextmanager
    def transaction(self):
        """Statements that must land together: another thread never sees (or acts on) the half-done state."""
        c = self._conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            c.execute("ROLLBACK")
            raise
        c.execute("COMMIT")

    def executescript(self, sql: str) -> sqlite3.Cursor:
        return self._conn().executescript(sql)

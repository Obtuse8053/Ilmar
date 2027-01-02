# SPDX-License-Identifier: Apache-2.0
"""How the SQLite store opens its database: one connection through SQLAlchemy (ADR-0057)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from sqlalchemy import Connection, Engine, StaticPool, create_engine, event
from sqlalchemy.engine import ExceptionContext

WRITES = "ilmar_writes"
"""Set in ``Connection.info`` just before ``begin``: that transaction will write."""


def open_engine(path: Path | str, *, read_only: bool) -> Engine:
    """An engine with one connection, for a caller that lets one thread in at a time."""

    def connect() -> sqlite3.Connection:
        # mode=ro: SQLite refuses every write, and a missing file is an error
        # rather than a new database.
        # isolation_level=None: a transaction begins only where _begin says so.
        conn = sqlite3.connect(
            f"file:{Path(path).resolve()}?mode=ro" if read_only else str(path),
            uri=read_only,
            isolation_level=None,
            check_same_thread=False,
            timeout=5.0,
        )
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            if not read_only:
                if str(path) != ":memory:":
                    conn.execute("PRAGMA journal_mode = WAL")
                # Every commit is on disk before it returns: an intent must be
                # durable before its side effect starts (ADR-0020). Some builds
                # default WAL databases to NORMAL, which can lose the last
                # commits on power loss.
                conn.execute("PRAGMA synchronous = FULL")
        except BaseException:
            conn.close()
            raise
        return conn

    engine = create_engine("sqlite://", creator=connect, poolclass=StaticPool)
    event.listen(engine, "begin", _begin)
    event.listen(engine, "handle_error", _original_error, retval=True)
    return engine


def _begin(conn: Connection) -> None:
    """A writer takes SQLite's write lock at once, so what it reads stays true."""
    conn.exec_driver_sql("BEGIN IMMEDIATE" if conn.info.pop(WRITES, False) else "BEGIN")


def _original_error(context: ExceptionContext) -> BaseException | None:
    """Callers of the store know sqlite3's errors, not SQLAlchemy's wrappers."""
    return context.original_exception

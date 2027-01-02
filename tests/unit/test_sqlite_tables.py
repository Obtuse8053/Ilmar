# SPDX-License-Identifier: Apache-2.0
"""``sqlite_tables`` describes exactly the tables that the migrations make (ADR-0057)."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ilmar.adapters.sqlite import SQLiteExecutionStore
from ilmar.adapters.sqlite_tables import METADATA


@pytest.fixture
def database(tmp_path: Path) -> Path:
    path = tmp_path / "executions.sqlite3"
    with SQLiteExecutionStore(path) as store:
        store.claim_instance("one", now=datetime(2027, 1, 2, tzinfo=UTC))
    return path


def test_every_table_of_the_database_is_described(database: Path) -> None:
    with closing(sqlite3.connect(database)) as conn:
        made = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    assert sorted(METADATA.tables) == sorted(name for (name,) in made)


@pytest.mark.parametrize("name", sorted(METADATA.tables))
def test_the_columns_are_those_of_the_database(database: Path, name: str) -> None:
    with closing(sqlite3.connect(database)) as conn:
        made = conn.execute(
            'SELECT name, type, "notnull" OR pk, pk FROM pragma_table_info(?) ORDER BY cid', (name,)
        ).fetchall()
    described = [
        (column.name, str(column.type), int(not column.nullable), int(column.primary_key))
        for column in METADATA.tables[name].columns
        if not column.system  # rowid
    ]
    assert described == made

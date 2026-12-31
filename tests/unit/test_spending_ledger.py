# SPDX-License-Identifier: Apache-2.0
"""The final cost of an attempt is stored once, when it ends (ADR-0029 amendment, #288)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from event_store_support import MACHINE, dump
from ilmar.adapters.memory import InMemoryExecutionStore
from ilmar.adapters.sqlite import MIGRATIONS, SCHEMA_VERSION, SQLiteExecutionStore
from ilmar.domain.budget import BudgetLimits, Charge, ChargeKind, FinalCost
from ilmar.domain.errors import LedgerIntegrityError
from ilmar.domain.events import EventType
from ilmar.domain.execution import Execution, ExecutionState
from ilmar.domain.ledger import Commit, Fence
from ilmar.domain.tasks import TaskRef
from ilmar.ports.execution_store import ExecutionStore
from recovery_support import to_schema_11

from helpers import at

S = ExecutionState
LIMITS = BudgetLimits(daily_micros=1000, monthly_micros=1000, reserve_micros=5)


@pytest.fixture(params=["memory", "sqlite"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[ExecutionStore]:
    if request.param == "memory":
        yield InMemoryExecutionStore()
        return
    with SQLiteExecutionStore(tmp_path / "executions.sqlite3") as sqlite_store:
        yield sqlite_store


def start(store: ExecutionStore, fence: Fence, execution_id: str, second: float) -> Execution:
    """Start the execution's first attempt, with its reservation of 5 micro-dollars."""
    execution, created = MACHINE.start(
        TaskRef("fake", execution_id), execution_id=execution_id, now=at(second)
    )
    store.commit(fence, Commit(created=((execution, created),)))
    claimed, step = MACHINE.advance(execution, S.CLAIMED, now=at(second + 1), reason="r")
    store.commit(fence, Commit(applied=((claimed, step),)))
    started, step = MACHINE.advance(claimed, S.PROVISIONING, now=at(second + 2), reason="r")
    charge = Charge(execution_id, 1, ChargeKind.RESERVATION, 5, step.at)
    store.commit(fence, Commit(applied=((started, step),), charges=(charge,), budget=LIMITS))
    return started


def settled(store: ExecutionStore) -> list[tuple[str | None, int | None, object]]:
    events = store.events(types={EventType.BUDGET_SETTLED})
    return [(e.execution, e.attempt, e.data["amount_micros"]) for e in events]


def test_a_final_cost_is_stored_and_read_back(store: ExecutionStore) -> None:
    fence = store.claim_instance("inst", now=at(0))
    start(store, fence, "e1", 1)
    assert store.final_cost("e1", 1) is None
    cost = FinalCost("e1", 1, 3, at(9))
    store.commit(fence, Commit(final_costs=(cost,)))
    assert store.final_cost("e1", 1) == cost
    assert store.final_cost("e1", 2) is None
    assert store.final_cost("e2", 1) is None


def test_a_second_final_cost_for_an_attempt_is_refused_and_changes_nothing(
    store: ExecutionStore,
) -> None:
    fence = store.claim_instance("inst", now=at(0))
    start(store, fence, "e1", 1)
    first = FinalCost("e1", 1, 3, at(9))
    store.commit(fence, Commit(final_costs=(first,)))
    events = len(store.events())
    with pytest.raises(LedgerIntegrityError):
        store.commit(fence, Commit(final_costs=(FinalCost("e1", 1, 4, at(10)),)))
    assert store.final_cost("e1", 1) == first
    assert len(store.events()) == events


def test_a_final_cost_without_a_reservation_is_refused_and_changes_nothing(
    store: ExecutionStore,
) -> None:
    fence = store.claim_instance("inst", now=at(0))
    start(store, fence, "e1", 1)
    events = len(store.events())
    for execution_id, attempt in (("e1", 2), ("e9", 1)):
        with pytest.raises(LedgerIntegrityError):
            store.commit(fence, Commit(final_costs=(FinalCost(execution_id, attempt, 3, at(9)),)))
    assert store.final_cost("e1", 2) is None
    assert store.final_cost("e9", 1) is None
    assert len(store.events()) == events


def test_each_final_cost_writes_one_budget_settled_event(store: ExecutionStore) -> None:
    fence = store.claim_instance("inst", now=at(0))
    start(store, fence, "e1", 1)
    start(store, fence, "e2", 4)
    assert settled(store) == []
    store.commit(fence, Commit(final_costs=(
        FinalCost("e1", 1, 3, at(9)), FinalCost("e2", 1, 5, at(10)),
    )))  # fmt: skip
    assert settled(store) == [("e1", 1, 3), ("e2", 1, 5)]


def test_final_costs_cannot_be_changed_or_removed_in_the_database(tmp_path: Path) -> None:
    path = tmp_path / "executions.sqlite3"
    with SQLiteExecutionStore(path) as store:
        fence = store.claim_instance("inst", now=at(0))
        start(store, fence, "e1", 1)
        store.commit(fence, Commit(final_costs=(FinalCost("e1", 1, 3, at(9)),)))
    with closing(sqlite3.connect(path)) as conn:
        for statement in (
            "DELETE FROM spending_ledger",
            "UPDATE spending_ledger SET amount_micros = 1",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(statement)


def user_version(path: Path) -> int:
    with closing(sqlite3.connect(path)) as conn:
        (value,) = conn.execute("PRAGMA user_version").fetchone()
    return int(value)


def schema_11_store(path: Path) -> None:
    """A schema 11 store: an ended attempt charged 7 micro-dollars, and one still running."""
    with SQLiteExecutionStore(path) as store:
        fence = store.claim_instance("inst", now=at(0))
        ended = start(store, fence, "ended", 1)
        failed, step = MACHINE.advance(ended, S.FAILED, now=at(4), reason="r", error="boom")
        extra = Charge("ended", 1, ChargeKind.EXTRA, 2, at(5))
        store.commit(fence, Commit(applied=((failed, step),), charges=(extra,)))
        start(store, fence, "running", 10)
    to_schema_11(path)


def test_a_schema_11_store_migrates_to_12_settling_only_ended_attempts(tmp_path: Path) -> None:
    path = tmp_path / "executions.sqlite3"
    schema_11_store(path)
    assert user_version(path) == 11
    with SQLiteExecutionStore.open_read_only(path) as old:
        totals = old.budget_totals(at(20))
        assert old.final_cost("ended", 1) is None  # readable before, with no final costs
    with SQLiteExecutionStore(path) as store:
        store.claim_instance("inst", now=at(30))
    assert user_version(path) == SCHEMA_VERSION == 12
    with SQLiteExecutionStore.open_read_only(path) as store:
        assert store.final_cost("ended", 1) == FinalCost("ended", 1, 7, at(5))
        assert store.final_cost("running", 1) is None
        # the amounts that count are unchanged; the ended attempt is now spent (7), not open
        assert store.budget_totals(at(20)).day_micros == totals.day_micros == 12
        assert store.budget_totals(at(20)).day_spent_micros == 7


def test_a_failed_migration_to_12_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "executions.sqlite3"
    schema_11_store(path)
    before = dump(path)
    monkeypatch.setitem(MIGRATIONS, 11, MIGRATIONS[11] + "\nSELECT no_such_function();\n")
    with SQLiteExecutionStore(path) as store, pytest.raises(sqlite3.OperationalError):
        store.claim_instance("inst", now=at(30))
    assert dump(path) == before
    assert user_version(path) == 11

# SPDX-License-Identifier: Apache-2.0
"""The budget totals and the trial cap count final costs (ADR-0029 amendment, #281)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from event_store_support import MACHINE
from ilmar.adapters.memory import InMemoryExecutionStore
from ilmar.adapters.sqlite import SQLiteExecutionStore
from ilmar.domain.budget import (
    BudgetLimits,
    BudgetTotals,
    Charge,
    ChargeKind,
    FinalCost,
    exhausted,
)
from ilmar.domain.errors import BudgetExhaustedError, SuspendedError
from ilmar.domain.events import Actor, ActorKind, EventContext
from ilmar.domain.execution import Execution, ExecutionState
from ilmar.domain.gates import TrialAuthorized, TrialCap, TrialTerms
from ilmar.domain.ledger import Commit, Fence
from ilmar.domain.tasks import TaskRef
from ilmar.ports.execution_store import ExecutionStore
from recovery_support import to_schema_11

from helpers import at

S = ExecutionState
NEXT_DAY = 13 * 3600  # 2026-01-02 01:00 UTC, after T0 (2026-01-01 12:00 UTC)


@pytest.fixture(params=["memory", "sqlite"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[ExecutionStore]:
    if request.param == "memory":
        yield InMemoryExecutionStore()
        return
    with SQLiteExecutionStore(tmp_path / "executions.sqlite3") as sqlite_store:
        yield sqlite_store


def budget(reserve: int, daily: int = 1000) -> BudgetLimits:
    return BudgetLimits(daily_micros=daily, monthly_micros=1000, reserve_micros=reserve)


def begin(store: ExecutionStore, fence: Fence, execution_id: str, second: float) -> Execution:
    """Create the execution and claim it; it has no attempt yet."""
    execution, created = MACHINE.start(
        TaskRef("fake", execution_id), execution_id=execution_id, now=at(second)
    )
    store.commit(fence, Commit(created=((execution, created),)))
    claimed, step = MACHINE.advance(execution, S.CLAIMED, now=at(second + 1), reason="r")
    store.commit(fence, Commit(applied=((claimed, step),)))
    return claimed


def provision(
    store: ExecutionStore,
    fence: Fence,
    claimed: Execution,
    second: float,
    amount: int,
    limits: BudgetLimits | None = None,
    trial: TrialCap | None = None,
) -> None:
    """Start the attempt with a reservation of ``amount`` micro-dollars; raises if refused."""
    started, step = MACHINE.advance(claimed, S.PROVISIONING, now=at(second + 2), reason="r")
    charge = Charge(claimed.id, 1, ChargeKind.RESERVATION, amount, step.at)
    store.commit(
        fence,
        Commit(applied=((started, step),), charges=(charge,),
               budget=budget(amount) if limits is None else limits, trial=trial),
    )  # fmt: skip


def reserve(store: ExecutionStore, fence: Fence, execution_id: str, second: float, amount: int,
            limits: BudgetLimits | None = None) -> None:  # fmt: skip
    claimed = begin(store, fence, execution_id, second)
    provision(store, fence, claimed, second, amount, limits)


def authorize(store: ExecutionStore, fence: Fence) -> TrialCap:
    terms = TrialTerms(
        repository_id=7, repository="someone/ilmar-disposable", agent_version="2.1.318",
        max_executions=10, max_spend_micros=10, starts_at=at(0), expires_at=at(1000),
        purpose="https://github.com/Obtuse8053/Ilmar/issues/281",
    )  # fmt: skip
    context = EventContext(at=at(0), instance="inst", epoch=fence.epoch,
                           actor=Actor(ActorKind.HUMAN, "alice"))  # fmt: skip
    store.commit(fence, Commit(gate=TrialAuthorized(terms, at(0))), context=context)
    return TrialCap.of(store.trial_records()[0])


def settle(
    store: ExecutionStore, fence: Fence, execution_id: str, amount: int, second: float
) -> None:
    store.commit(fence, Commit(final_costs=(FinalCost(execution_id, 1, amount, at(second)),)))


@pytest.mark.parametrize(("final", "expected"), [(2, 2), (9, 9), (0, 0)])
def test_a_final_cost_sets_the_totals_to_it(
    store: ExecutionStore, final: int, expected: int
) -> None:
    fence = store.claim_instance("inst", now=at(0))
    reserve(store, fence, "a", 1, 5)
    assert store.budget_totals(at(20)) == BudgetTotals(5, 5, 0, 0)
    settle(store, fence, "a", final, 9)
    assert store.budget_totals(at(20)) == BudgetTotals(expected, expected, expected, expected)


def test_settled_and_open_attempts_count_as_spent_and_open(store: ExecutionStore) -> None:
    fence = store.claim_instance("inst", now=at(0))
    reserve(store, fence, "a", 1, 5)
    settle(store, fence, "a", 2, 9)
    reserve(store, fence, "b", 20, 3)
    # spent 2 (a's final cost) plus open 3 (b's reservation): 5 in all
    assert store.budget_totals(at(30)) == BudgetTotals(5, 5, 2, 2)


def test_a_final_cost_written_on_the_next_day_counts_on_the_day_it_started(
    store: ExecutionStore,
) -> None:
    fence = store.claim_instance("inst", now=at(0))
    reserve(store, fence, "a", 0, 5)  # reserved on 2026-01-01
    store.commit(fence, Commit(final_costs=(FinalCost("a", 1, 2, at(NEXT_DAY)),)))
    assert store.budget_totals(at(0)) == BudgetTotals(2, 2, 2, 2)
    assert store.budget_totals(at(NEXT_DAY)) == BudgetTotals(0, 2, 0, 2)


def test_an_attempt_that_did_not_fit_is_admitted_once_an_earlier_one_settles_lower(
    store: ExecutionStore,
) -> None:
    limits = budget(5, daily=12)
    fence = store.claim_instance("inst", now=at(0))
    reserve(store, fence, "a", 1, 5, limits)
    reserve(store, fence, "b", 10, 5, limits)
    late = begin(store, fence, "c", 20)
    with pytest.raises(BudgetExhaustedError):  # 10 open, plus 5, is over 12
        provision(store, fence, late, 20, 5, limits)
    settle(store, fence, "a", 2, 30)  # 2 spent and 5 open: 7, and 7 + 5 fits 12
    assert exhausted(limits, store.budget_totals(at(40)), 5) is None
    provision(store, fence, late, 20, 5, limits)


def test_a_trial_cap_counts_a_settled_attempt_with_its_higher_final_cost(
    store: ExecutionStore,
) -> None:
    fence = store.claim_instance("inst", now=at(0))
    cap = authorize(store, fence)
    provision(store, fence, begin(store, fence, "a", 1), 1, 5, trial=cap)
    settle(store, fence, "a", 9, 9)  # above the reservation: 9 counts, not 5
    provision(store, fence, begin(store, fence, "b", 10), 10, 1, trial=cap)  # 9 + 1 = 10
    with pytest.raises(SuspendedError):  # 9 + 1 + 1 is over the cap of 10
        provision(store, fence, begin(store, fence, "c", 20), 20, 1, trial=cap)


def test_a_trial_cap_counts_a_settled_attempt_with_its_reservation_when_that_is_higher(
    store: ExecutionStore,
) -> None:
    fence = store.claim_instance("inst", now=at(0))
    cap = authorize(store, fence)
    provision(store, fence, begin(store, fence, "a", 1), 1, 5, trial=cap)
    settle(store, fence, "a", 2, 9)  # below the reservation: 5 still counts
    provision(store, fence, begin(store, fence, "b", 10), 10, 5, trial=cap)  # 5 + 5 = 10
    with pytest.raises(SuspendedError):  # 10 + 1 is over the cap of 10
        provision(store, fence, begin(store, fence, "c", 20), 20, 1, trial=cap)


def schema_11_store(path: Path) -> None:
    with SQLiteExecutionStore(path) as store:
        fence = store.claim_instance("inst", now=at(0))
        reserve(store, fence, "a", 1, 5)
        reserve(store, fence, "b", 10, 5)
    to_schema_11(path)


def test_a_schema_11_store_gives_the_same_totals_with_nothing_spent(tmp_path: Path) -> None:
    path = tmp_path / "executions.sqlite3"
    schema_11_store(path)
    with SQLiteExecutionStore.open_read_only(path) as old:
        assert old.budget_totals(at(20)) == BudgetTotals(10, 10, 0, 0)

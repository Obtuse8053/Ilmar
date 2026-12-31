# SPDX-License-Identifier: Apache-2.0
"""An attempt's final cost, written where its gateway's record is settled
(ADR-0029 amendment of 2026-12-31).

* The settled spend is committed with one final cost for the attempt: zero if
  its agent never ran; what the gateway charged if the record is complete; the
  reservation, or what is charged plus unsettled if that is higher, if the
  spend is uncertain.
* A crash before the settlement writes nothing; the next pass writes one.
* Rebuilding a commit keeps its final costs, and a final cost of another
  execution is refused.
* An attempt that ends with no gateway settling it gets its final cost in the
  transition that ends it: zero if its agent never ran, else its reservation.
  Behind a gateway, only the settlement writes it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from coordinator_support import Setup, make_setup, task
from ilmar.core.components import AgentSandbox
from ilmar.core.effects import TransientError, _merge
from ilmar.core.journal import _check_scope, _with
from ilmar.core.state_machine import RetryBackoff
from ilmar.core.worker import ended_attempt_cost, final_cost_micros
from ilmar.domain.agent import AgentOutcome
from ilmar.domain.budget import BudgetLimits, ChargeKind, FinalCost, ModelSpend
from ilmar.domain.errors import LedgerIntegrityError, ProviderError
from ilmar.domain.events import Event, EventType
from ilmar.domain.execution import ExecutionState
from ilmar.domain.ledger import Commit, Fence, Operation
from ilmar.domain.ledger import OperationKind as K
from ilmar.domain.workspace import NetworkPolicy
from recovery_support import Crash
from unit.test_cancel_coordinator import FIXED, submit

LIMITS = BudgetLimits(daily_micros=10_000_000, monthly_micros=50_000_000, reserve_micros=1_000_000)
GATEWAY = AgentSandbox("localhost/agent:1", NetworkPolicy.GATEWAY)
WHEN = datetime(2026, 12, 31, 23, 30, tzinfo=UTC)
RESERVED = 1_000_000
UNSETTLED = "1 request(s) admitted but never settled"


@pytest.fixture
def setup(tmp_path: Path) -> Setup:
    return make_setup(tmp_path, agent_sandbox=GATEWAY)


def name(attempt: int = 1) -> str:
    return f"ilmar-inst-e1-{attempt}"


def spends(setup: Setup) -> list[Event]:
    return [
        e for e in setup.store.events(execution_id="e1")
        if e.type is EventType.EXECUTION_MODEL_SPEND
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("found", "final"),
    [
        (ModelSpend(requests=2, charged_micros=400_000), 400_000),
        (ModelSpend(requests=2, charged_micros=1_300_000), 1_300_000),
        (ModelSpend(requests=2, charged_micros=100_000, unsettled_micros=500_000,
                    uncertain=UNSETTLED), RESERVED),
        (ModelSpend(requests=2, charged_micros=100_000, unsettled_micros=1_200_000,
                    uncertain=UNSETTLED), 1_300_000),
        (ModelSpend(requests=1, charged_micros=1_300_000,
                    uncertain="a report the gateway did not trust (incomplete)"), 1_300_000),
        (ProviderError("podman logs failed"), RESERVED),
    ],
)  # fmt: skip
def test_the_settlement_writes_the_final_cost_of_its_row(
    setup: Setup, found: ModelSpend | Exception, final: int
) -> None:
    setup.runtime.model_spends[name()] = found
    setup.coordinator(budget=LIMITS).run_once()
    cost = setup.store.final_cost("e1", 1)
    assert cost is not None
    assert cost.amount_micros == final
    assert len(spends(setup)) == 1


def test_a_gateway_whose_agent_never_ran_has_a_final_cost_of_zero(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = setup.runtime.start

    def crash_after_start(spec: Any) -> Any:
        real(spec)
        raise Crash

    monkeypatch.setattr(setup.runtime, "start", crash_after_start)
    with pytest.raises(Crash):
        setup.coordinator(budget=LIMITS).run_once()
    monkeypatch.setattr(setup.runtime, "start", real)
    setup.coordinator(budget=LIMITS).run_once()
    cost = setup.store.final_cost("e1", 1)
    assert cost is not None
    assert cost.amount_micros == 0


def test_a_crash_before_the_settlement_writes_no_final_cost_until_the_next_pass(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup.runtime.model_spends[name()] = ModelSpend(requests=1, charged_micros=200_000)
    real = setup.runtime.close_model_gateway

    def crash(name: str, *, owner: object) -> bool:
        raise Crash

    monkeypatch.setattr(setup.runtime, "close_model_gateway", crash)
    with pytest.raises(Crash):
        setup.coordinator(budget=LIMITS).run_once()
    assert setup.store.final_cost("e1", 1) is None
    setup.runtime.model_spends[name()] = ModelSpend(requests=4, charged_micros=700_000)
    monkeypatch.setattr(setup.runtime, "close_model_gateway", real)
    setup.coordinator(budget=LIMITS).run_once()
    cost = setup.store.final_cost("e1", 1)
    assert cost is not None
    assert cost.amount_micros == 700_000
    assert len(spends(setup)) == 1
    setup.coordinator(budget=LIMITS).run_once()  # settled once: no second final cost
    assert len(spends(setup)) == 1


@pytest.mark.parametrize(
    ("ran", "spend", "uncertain", "final"),
    [
        (False, ModelSpend(requests=1, charged_micros=500_000), None, 0),
        (True, ModelSpend(requests=1, charged_micros=500_000), None, 500_000),
        (True, ModelSpend(requests=1, charged_micros=500_000, unsettled_micros=0,
                          uncertain="x"), "x", RESERVED),
        (True, ModelSpend(requests=1, charged_micros=2_000_000, unsettled_micros=0,
                          uncertain="x"), "x", 2_000_000),
    ],
)  # fmt: skip
def test_final_cost_micros_follows_the_table(
    ran: bool, spend: ModelSpend, uncertain: str | None, final: int
) -> None:
    assert final_cost_micros(ran, spend, uncertain, RESERVED) == final


def test_a_commit_rebuilt_with_an_operation_keeps_its_final_costs() -> None:
    cost = FinalCost("e1", 1, 500, WHEN)
    operation = Operation.intended(K.CLAIM_TASK, "e1", 1, fence=Fence("inst", 1), now=WHEN)
    assert _with(Commit(final_costs=(cost,)), operation).final_costs == (cost,)


def test_merged_commits_join_their_final_costs() -> None:
    first = FinalCost("e1", 1, 500, WHEN)
    second = FinalCost("e1", 2, 900, WHEN)
    merged = _merge(Commit(final_costs=(first,)), Commit(final_costs=(second,)))
    assert merged.final_costs == (first, second)


def test_a_final_cost_of_another_execution_is_refused() -> None:
    with pytest.raises(LedgerIntegrityError):
        _check_scope(Commit(final_costs=(FinalCost("e2", 1, 5, WHEN),)), "e1")
    _check_scope(Commit(final_costs=(FinalCost("e1", 1, 5, WHEN),)), "e1")


NO_WAIT = RetryBackoff(1.0, 1.0)
DAILY_FOR_ONE_SETTLED = BudgetLimits(
    daily_micros=1_400_000, monthly_micros=50_000_000, reserve_micros=RESERVED
)  # fmt: skip


@pytest.fixture
def plain(tmp_path: Path) -> Setup:
    return make_setup(tmp_path, tasks=(task("1"), task("2")))


def unsettled(setup: Setup, execution_id: str) -> list[int]:
    """Attempts of an execution that hold a reservation but no final cost."""
    return [
        c.attempt for c in setup.store.charges(execution_id)
        if c.kind is ChargeKind.RESERVATION
        and setup.store.final_cost(execution_id, c.attempt) is None
    ]  # fmt: skip


def final_amounts(setup: Setup, execution_id: str = "e1") -> dict[int, int]:
    return {
        c.attempt: cost.amount_micros
        for c in setup.store.charges(execution_id)
        if c.kind is ChargeKind.RESERVATION
        and (cost := setup.store.final_cost(execution_id, c.attempt)) is not None
    }  # fmt: skip


def test_the_decision_for_an_attempt_that_ends_unsettled_by_a_gateway() -> None:
    assert ended_attempt_cost(ran=False, gateway=False, reserved=RESERVED) == 0
    assert ended_attempt_cost(ran=False, gateway=True, reserved=RESERVED) == 0
    assert ended_attempt_cost(ran=True, gateway=False, reserved=RESERVED) == RESERVED
    assert ended_attempt_cost(ran=True, gateway=True, reserved=RESERVED) is None


def test_without_a_gateway_a_published_task_counts_its_reservation(plain: Setup) -> None:
    plain.agent.plan = [(AgentOutcome.COMPLETED, FIXED)]
    plain.coordinator(budget=LIMITS).run_once()
    execution = plain.store.get("e1")
    assert execution is not None
    assert execution.state is ExecutionState.SUCCEEDED
    assert final_amounts(plain) == {1: RESERVED}
    assert spends(plain) == []  # no gateway: nothing for the settlement to read
    assert unsettled(plain, "e1") == []


def test_an_attempt_that_fails_before_its_container_exists_counts_zero(
    plain: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = plain.runtime.start
    starts = []

    def fail_twice(spec: Any) -> Any:
        starts.append(spec)
        if len(starts) <= 2:
            raise TransientError("the container could not start")
        return real(spec)

    monkeypatch.setattr(plain.runtime, "start", fail_twice)
    plain.agent.plan = [(AgentOutcome.COMPLETED, FIXED)]
    for _ in range(10):  # each retry waits one second of the clock
        plain.coordinator(budget=LIMITS, retry_backoff=NO_WAIT).run_once()
        execution = plain.store.get("e1")
        if execution is not None and execution.state is not ExecutionState.RETRY_WAIT:
            break
    execution = plain.store.get("e1")
    assert execution is not None
    assert execution.state is ExecutionState.SUCCEEDED
    assert plain.agent.runs == 1  # only the third attempt's agent ran
    assert final_amounts(plain) == {1: 0, 2: 0, 3: RESERVED}
    assert unsettled(plain, "e1") == []


def test_a_cancelled_task_has_one_final_cost(plain: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    real_run = plain.agent.run

    def cancel_then_run(*args: Any, **kwargs: Any) -> Any:
        submit(plain, "e1")  # a person cancels while the agent runs
        return real_run(*args, **kwargs)

    monkeypatch.setattr(plain.agent, "run", cancel_then_run)
    plain.agent.plan = [(AgentOutcome.CANCELLED, {})]
    plain.coordinator(budget=LIMITS).run_once()
    execution = plain.store.get("e1")
    assert execution is not None
    assert execution.state is ExecutionState.CANCELLED
    assert final_amounts(plain) == {1: RESERVED}
    settled = [e for e in plain.store.events(execution_id="e1")
               if e.type is EventType.BUDGET_SETTLED]  # fmt: skip
    assert len(settled) == 1
    assert unsettled(plain, "e1") == []


def test_a_task_settled_for_less_frees_room_for_the_next_one_the_same_day(
    tmp_path: Path,
) -> None:
    setup = make_setup(tmp_path, tasks=(task("1"), task("2")), agent_sandbox=GATEWAY)
    setup.runtime.model_spends[name()] = ModelSpend(requests=1, charged_micros=400_000)
    setup.agent.plan = [(AgentOutcome.COMPLETED, FIXED), (AgentOutcome.COMPLETED, FIXED)]
    coordinator = setup.coordinator(budget=DAILY_FOR_ONE_SETTLED)
    coordinator.run_once()
    assert final_amounts(setup) == {1: 400_000}
    coordinator.run_once()
    # the id is not the task's position: read the second execution's id back
    second_id = next(e.execution for e in setup.store.events()
                     if e.type is EventType.BUDGET_RESERVED and e.execution != "e1")  # fmt: skip
    assert second_id is not None
    second = setup.store.get(second_id)
    assert second is not None
    assert second.state is ExecutionState.SUCCEEDED
    assert setup.store.suspension() is None
    assert unsettled(setup, "e1") == []
    assert unsettled(setup, second_id) == []

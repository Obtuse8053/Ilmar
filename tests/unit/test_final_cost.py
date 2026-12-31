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
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from coordinator_support import Setup, make_setup
from ilmar.core.components import AgentSandbox
from ilmar.core.effects import _merge
from ilmar.core.journal import _check_scope, _with
from ilmar.core.worker import final_cost_micros
from ilmar.domain.budget import BudgetLimits, FinalCost, ModelSpend
from ilmar.domain.errors import LedgerIntegrityError, ProviderError
from ilmar.domain.events import Event, EventType
from ilmar.domain.ledger import Commit, Fence, Operation
from ilmar.domain.ledger import OperationKind as K
from ilmar.domain.workspace import NetworkPolicy
from recovery_support import Crash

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

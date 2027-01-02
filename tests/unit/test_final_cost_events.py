# SPDX-License-Identifier: Apache-2.0
"""A commit can carry the final cost of an attempt (ADR-0029 amendment)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from ilmar.domain.budget import Charge, ChargeKind, FinalCost
from ilmar.domain.events import EventContext, EventType, accounting_events
from ilmar.domain.gates import GateRevoked
from ilmar.domain.ledger import Commit, Fence
from ilmar.ports.event_log import default_context

# 23:30 on the last day of a year: the UTC day and month differ from a local reading.
WHEN = datetime(2026, 12, 31, 23, 30, tzinfo=UTC)
CONTEXT = EventContext(at=WHEN, instance="inst", epoch=3, pass_id="p-6f1c2a")


def test_one_final_cost_per_attempt_is_refused() -> None:
    first = FinalCost("e1", 1, 500, WHEN)
    second = FinalCost("e1", 1, 700, WHEN)
    with pytest.raises(ValueError, match="one final cost per attempt"):
        Commit(final_costs=(first, second))


def test_final_costs_of_two_attempts_are_accepted() -> None:
    same_execution = Commit(final_costs=(
        FinalCost("e1", 1, 500, WHEN), FinalCost("e1", 2, 700, WHEN),
    ))  # fmt: skip
    other_execution = Commit(final_costs=(
        FinalCost("e1", 1, 500, WHEN), FinalCost("e2", 1, 700, WHEN),
    ))  # fmt: skip
    assert len(same_execution.final_costs) == 2
    assert len(other_execution.final_costs) == 2


def test_a_commit_of_only_a_final_cost_is_not_empty() -> None:
    assert not Commit(final_costs=(FinalCost("e1", 1, 0, WHEN),)).empty


def test_a_gate_record_cannot_be_written_with_a_final_cost() -> None:
    commit_gate = GateRevoked("autonomous", WHEN)
    with pytest.raises(ValueError, match="a gate record is written in a commit of its own"):
        Commit(gate=commit_gate, final_costs=(FinalCost("e1", 1, 500, WHEN),))


def test_accounting_events_give_one_settled_event_per_final_cost() -> None:
    commit = Commit(final_costs=(
        FinalCost("e1", 2, 1250, WHEN), FinalCost("e2", 1, 0, WHEN),
    ))  # fmt: skip
    events = accounting_events(commit, CONTEXT)
    assert [e.type for e in events] == [EventType.BUDGET_SETTLED, EventType.BUDGET_SETTLED]
    first, second = events
    assert (first.execution, first.attempt) == ("e1", 2)
    assert first.data == {"amount_micros": 1250, "day": "2026-12-31", "month": "2026-12"}
    assert (second.execution, second.attempt) == ("e2", 1)
    assert second.data == {"amount_micros": 0, "day": "2026-12-31", "month": "2026-12"}


def test_settled_events_come_after_those_of_the_charges() -> None:
    commit = Commit(
        charges=(Charge("e1", 1, ChargeKind.EXTRA, 40, WHEN),),
        final_costs=(FinalCost("e1", 1, 500, WHEN),),
    )
    kinds = [e.type for e in accounting_events(commit, CONTEXT)]
    assert kinds == [EventType.BUDGET_CHARGED, EventType.BUDGET_SETTLED]


def test_default_context_of_a_commit_with_only_a_final_cost_has_its_time() -> None:
    later = datetime(2027, 1, 1, 0, 5, tzinfo=UTC)
    commit = Commit(final_costs=(FinalCost("e1", 1, 500, later),))
    context = default_context(Fence("inst", 3), commit)
    assert context.at == later

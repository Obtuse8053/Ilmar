# SPDX-License-Identifier: Apache-2.0
"""What the store must show before an ``autonomous`` record, and at its review
(ADR-0050 §2 and §3)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from ilmar.core import gate_review
from ilmar.domain.events import EventType
from ilmar.domain.execution import ExecutionState
from ilmar.domain.gates import (
    ILMAR_REPOSITORY_ID,
    GateEvidence,
    GateRecord,
    RehearsalTerms,
    TrialRecord,
    TrialTerms,
)
from ilmar.domain.ledger import ResourceKind, ResourceStatus
from ilmar.ports.execution_store import ExecutionStore

DAY = timedelta(days=1)
START = datetime(2026, 3, 1, tzinfo=UTC)
GATE_1 = GateEvidence(
    mode="supervised", repository_id=987654321, repository="someone/project",
    agent_version="2.1.318", evidence="https://github.com/Obtuse8053/Ilmar/pull/130",
    evidence_commit="0123456789abcdef0123456789abcdef01234567",
    live_test="https://github.com/Obtuse8053/Ilmar/actions/runs/43567969214",
    fixture="tests/fixtures/claude_code_streams/2.1.318-recorded.json",
    fixture_sha256="a" * 64, gate1="https://github.com/Obtuse8053/Ilmar/issues/93",
)  # fmt: skip
GATE_2 = replace(GATE_1, mode="autonomous")
REHEARSAL = TrialTerms(
    repository_id=987654321, repository="someone/project", agent_version="2.1.318",
    max_executions=3, max_spend_micros=5_000_000, starts_at=START, expires_at=START + DAY,
    purpose="https://github.com/Obtuse8053/Ilmar/issues/96#issuecomment-1",
    rehearsal=RehearsalTerms(3, 10_000_000, "systemd"),
)  # fmt: skip


class Store:
    """Just what these questions read."""

    def __init__(self) -> None:
        self.executions: list[Any] = []
        self.requests: list[Any] = []
        self.gates: list[GateRecord] = []
        self.trials: list[TrialRecord] = []
        self.log: list[Any] = []

    def ran(self, day: float, request: str | None, *,
            state: ExecutionState = ExecutionState.SUCCEEDED) -> None:  # fmt: skip
        """An execution on ``day``; ``request`` is open, merged, closed or absent."""
        at = START + day * DAY
        name = f"e{len(self.executions)}"
        self.executions.append(SimpleNamespace(id=name, state=state, created_at=at,
                                               updated_at=at))  # fmt: skip
        if request is not None:
            note = {"merged": "merged: task complete", "closed": "closed without merging"}
            self.requests.append(SimpleNamespace(
                kind=ResourceKind.CHANGE_REQUEST, execution_id=name, updated_at=at,
                status=ResourceStatus.ACTIVE if request == "open" else ResourceStatus.RELEASED,
                note=note.get(request, ""),
            ))  # fmt: skip

    def list_in_states(self, states: Any) -> list[Any]:
        return [e for e in self.executions if e.state in states]

    def get(self, name: str) -> Any:
        return next((e for e in self.executions if e.id == name), None)

    def resources(self, *, statuses: Any) -> list[Any]:
        return [r for r in self.requests if r.status in statuses]

    def gate_records(self) -> list[GateRecord]:
        return self.gates

    def trial_records(self) -> list[TrialRecord]:
        return self.trials

    def events(self, *, types: Any) -> list[Any]:
        return [e for e in self.log if e.type in types]


def blocker(store: Store, evidence: GateEvidence = GATE_2) -> str | None:
    return gate_review.record_blocker(cast(ExecutionStore, store), evidence)


def test_five_decided_pull_requests_open_the_gate() -> None:
    store = Store()
    for request in ("merged", "closed", "merged", "merged"):
        store.ran(1, request)
    assert "4 of the 5" in str(blocker(store))
    store.ran(2, "closed")
    assert blocker(store) is None


@pytest.mark.parametrize(
    ("request_state", "state"),
    [
        ("open", ExecutionState.SUCCEEDED),
        (None, ExecutionState.FAILED),
        ("merged", ExecutionState.FAILED),
        (None, ExecutionState.SUCCEEDED),
    ],
    ids=["still-open", "failed", "failed-with-request", "no-request"],
)
def test_an_undecided_or_failed_execution_does_not_count(
    request_state: str | None, state: ExecutionState
) -> None:
    store = Store()
    for _ in range(4):
        store.ran(1, "merged")
    store.ran(2, request_state, state=state)
    assert "4 of the 5" in str(blocker(store))


def test_executions_under_an_earlier_autonomous_record_do_not_count() -> None:
    store = Store()
    store.gates.append(GateRecord(1, GATE_2, START + 2 * DAY, "alice", START + 9 * DAY, "alice"))
    for day in (1, 3, 4, 5, 6, 7, 8):  # only the first one was attended
        store.ran(day, "merged")
    assert "1 of the 5" in str(blocker(store))
    for day in (9, 10, 11, 12):  # after the revocation a person is there again
        store.ran(day, "merged")
    assert blocker(store) is None


def test_ilmars_own_repository_needs_the_five_as_well() -> None:
    """ADR-0054 §2: Gate 3's evidence, on the copy, does not replace them."""
    refused = blocker(Store(), replace(GATE_2, repository_id=ILMAR_REPOSITORY_ID))
    assert refused is not None
    assert "0 of the 5 attended executions" in refused


def test_the_rehearsed_repository_needs_no_attended_executions() -> None:
    store = Store()
    store.trials.append(TrialRecord(1, REHEARSAL, "alice"))
    assert "0 of the 5" in str(blocker(store))  # authorized, but nothing ran under it
    store.ran(2, "merged")  # after it expired
    assert "1 of the 5" in str(blocker(store))
    store.ran(0.5, None, state=ExecutionState.FAILED)
    assert blocker(store) is None
    store.trials[0] = replace(store.trials[0], revoked_at=START + 0.2 * DAY, revoked_by="alice")
    assert "1 of the 5" in str(blocker(store))  # it had ended before that execution


@pytest.mark.parametrize("change", [{"rehearsal": None, "purpose": GATE_1.gate1},
                                    {"repository_id": 5}])  # fmt: skip
def test_another_trial_is_not_a_rehearsal_of_this_repository(change: dict[str, Any]) -> None:
    store = Store()
    store.trials.append(TrialRecord(1, replace(REHEARSAL, **change), "alice"))
    store.ran(0.5, "open")
    assert "0 of the 5" in str(blocker(store))


def test_gate_1_has_no_such_condition() -> None:
    assert blocker(Store(), GATE_1) is None


def test_a_review_shows_only_what_happened_since_the_last_one() -> None:
    store = Store()
    record = GateRecord(2, GATE_2, START, "alice", None, None, START + 10 * DAY, "alice")
    for day in (5, 15):
        store.ran(day, "merged")
        store.ran(day, "closed")
        store.ran(day, "open")
        store.ran(day, None, state=ExecutionState.FAILED)
        when = (START + day * DAY).isoformat()
        store.log += [
            SimpleNamespace(type=EventType.BUDGET_RESERVED, at=when, reason=None,
                            data={"amount_micros": 2_000_000}),
            SimpleNamespace(type=EventType.BUDGET_CHARGED, at=when, reason=None,
                            data={"amount_micros": 500_000}),
            SimpleNamespace(type=EventType.INSTANCE_SUSPENDED, at=when,
                            reason="provider-unavailable", data={}),
        ]  # fmt: skip
    seen = gate_review.activity(cast(ExecutionStore, store), record)
    assert seen == gate_review.Activity(
        since=START + 10 * DAY, executions=4, failed=1, merged=1, rejected=1,
        waiting=2,  # open ones count whenever they were opened
        charged_micros=2_500_000, suspensions=(("provider-unavailable", 1),),
    )  # fmt: skip

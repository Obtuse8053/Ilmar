# SPDX-License-Identifier: Apache-2.0
"""What the store says about a repository before an ``autonomous`` gate record is
written, and since it was last reviewed (ADR-0050 §2 and §3).

Everything is read from this instance's own store. An instance serves one
repository, so a record never rests on work done in another one.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime

from ilmar.domain.events import EventType
from ilmar.domain.execution import Execution, ExecutionState
from ilmar.domain.gates import (
    ATTENDED_EXECUTIONS,
    AUTONOMOUS,
    GateEvidence,
    GateRecord,
)
from ilmar.domain.ledger import ResourceKind, ResourceStatus
from ilmar.ports.execution_store import ExecutionStore


@dataclass(frozen=True, slots=True)
class Activity:
    """What happened since a record was written or last reviewed."""

    since: datetime
    executions: int
    failed: int
    merged: int
    rejected: int
    """Change requests a person closed without merging."""
    waiting: int
    """Change requests still open, whenever they were opened."""
    charged_micros: int
    """Reserved and charged, as the budget counts it."""
    suspensions: tuple[tuple[str, int], ...]
    """Each reason with how often it suspended the instance."""


def attended_finished(store: ExecutionStore) -> int:
    """Executions whose change request a person merged or closed, not counting any
    that ran while an ``autonomous`` record was active."""
    autonomous = [g for g in store.gate_records() if g.evidence.mode == AUTONOMOUS]
    return sum(
        1
        for execution, _ in _decided(store)
        if not any(_covers(gate, execution.created_at) for gate in autonomous)
    )


def rehearsed(store: ExecutionStore, repository_id: int) -> bool:
    """Whether a Gate 2 rehearsal (ADR-0046) did work on this repository."""
    windows = [
        (t.terms.starts_at, min(t.revoked_at or t.terms.expires_at, t.terms.expires_at))
        for t in store.trial_records()
        if t.terms.rehearsal is not None and t.terms.repository_id == repository_id
    ]
    return any(
        start <= e.created_at < end
        for e in store.list_in_states(set(ExecutionState))
        for start, end in windows
    )


def record_blocker(store: ExecutionStore, evidence: GateEvidence) -> str | None:
    """Why this repository may not get its ``autonomous`` record yet (ADR-0050 §2).
    The store itself checks the Gate 1 record, in the transaction that writes."""
    if evidence.mode != AUTONOMOUS or rehearsed(store, evidence.repository_id):
        return None
    finished = attended_finished(store)
    if finished >= ATTENDED_EXECUTIONS:
        return None
    return (
        f"repository {evidence.repository_id} was not rehearsed here and has {finished} of the "
        f"{ATTENDED_EXECUTIONS} attended executions it needs: finished, with a pull request "
        "that a person merged or closed (ADR-0050)"
    )


def activity(store: ExecutionStore, record: GateRecord) -> Activity:
    since = record.reviewed_at or record.recorded_at
    executions = store.list_in_states(set(ExecutionState))
    decided = [note for _, (at, note) in _decided(store) if at >= since]
    merged = sum(1 for note in decided if note.startswith("merged"))
    charged = 0
    suspensions: Counter[str] = Counter()
    kinds = (EventType.BUDGET_RESERVED, EventType.BUDGET_CHARGED, EventType.INSTANCE_SUSPENDED)
    for event in store.events(types=kinds):
        if datetime.fromisoformat(event.at) < since:
            continue
        if event.type is EventType.INSTANCE_SUSPENDED:
            suspensions[event.reason or "unknown"] += 1
        else:
            charged += int(event.data.get("amount_micros", 0))
    return Activity(
        since=since,
        executions=sum(1 for e in executions if e.created_at >= since),
        failed=sum(
            1 for e in executions if e.state is ExecutionState.FAILED and e.updated_at >= since
        ),
        merged=merged,
        rejected=len(decided) - merged,
        waiting=open_change_requests(store),
        charged_micros=charged,
        suspensions=tuple(sorted(suspensions.items())),
    )


def open_change_requests(store: ExecutionStore) -> int:
    """Change requests of Ilmar that no one has merged or closed, as last seen."""
    return sum(
        1
        for r in store.resources(statuses={ResourceStatus.ACTIVE, ResourceStatus.RELEASING})
        if r.kind is ResourceKind.CHANGE_REQUEST
    )


def _covers(gate: GateRecord, at: datetime) -> bool:
    return gate.recorded_at <= at and (gate.revoked_at is None or at < gate.revoked_at)


# The note of a change request a newer execution of the same task took over (ADR-0048).
# Nobody merged or closed it, so it is not a decision.
TAKEN_OVER = "taken over by "


def _decided(store: ExecutionStore) -> list[tuple[Execution, tuple[datetime, str]]]:
    """Each succeeded execution whose change request was merged or closed, with when
    Ilmar released it and the note that says which."""
    found: dict[str, tuple[Execution, tuple[datetime, str]]] = {}
    for r in store.resources(statuses={ResourceStatus.RELEASED}):
        if r.kind is not ResourceKind.CHANGE_REQUEST or r.note.startswith(TAKEN_OVER):
            continue
        execution = store.get(r.execution_id)
        if execution is not None and execution.state is ExecutionState.SUCCEEDED:
            found[execution.id] = (execution, (r.updated_at, r.note))
    return list(found.values())

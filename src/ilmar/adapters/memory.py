# SPDX-License-Identifier: Apache-2.0
"""In-memory execution store, for tests and dry runs. Not durable.

It follows the same contract as the SQLite store, including fencing, the
operation journal and the resource ledger (ADR-0020): every rule comes from
the shared ``check_fence`` and ``check_commit``. Its event log (ADR-0024)
follows the same rules as the SQLite store's, through ``ilmar.ports.event_log``:
coverage starts at the first claim, with a baseline of what exists.
"""

from __future__ import annotations

import bisect
import threading
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import replace
from datetime import datetime

from ilmar.domain.budget import (
    BudgetTotals,
    Charge,
    ChargeKind,
    FinalCost,
    Suspension,
    utc_day,
    utc_month,
)
from ilmar.domain.errors import (
    ConcurrencyConflictError,
    DuplicateExecutionError,
    ExecutionNotFoundError,
    FencingError,
)
from ilmar.domain.event_history import StoredState
from ilmar.domain.events import Event, EventContext, EventType
from ilmar.domain.execution import Execution, ExecutionState, Transition
from ilmar.domain.gates import (
    GateRecord,
    GateRecorded,
    GateReviewed,
    TrialAuthorized,
    TrialRecord,
    TrialRevoked,
    active_gate,
    trial_in_force,
    unrevoked_trial,
)
from ilmar.domain.ledger import Commit, Fence, Operation, OperationStatus, Resource, ResourceStatus
from ilmar.domain.tasks import TaskRef
from ilmar.domain.verification import EvidenceRecord
from ilmar.ports import event_log
from ilmar.ports.execution_store import (
    check_apply,
    check_commit,
    check_create,
    check_fence,
    check_final_costs,
    check_trial,
)

FROM_SCHEMA_VERSION = 0
"""What the baseline records as the version migrated from: this store has no schema."""


def _day_of(charge: Charge) -> str:
    return charge.day


def _month_of(charge: Charge) -> str:
    return charge.month


def _counted(charged: int, final: FinalCost | None) -> int:
    return charged if final is None else max(charged, final.amount_micros)


def _spent_and_open(
    charges: Sequence[Charge],
    finals: Mapping[tuple[str, int], FinalCost],
    period_of: Callable[[Charge], str],
    period: str,
) -> tuple[int, int]:
    """Final costs of the attempts whose reservation is in ``period``, and the charges in
    ``period`` whose attempt has no final cost yet (ADR-0029 amendment)."""
    reserved = {(c.execution_id, c.attempt): c for c in charges if c.kind is ChargeKind.RESERVATION}
    spent = sum(
        cost.amount_micros
        for key, cost in finals.items()
        if key in reserved and period_of(reserved[key]) == period
    )
    open_ = sum(
        c.amount_micros
        for c in charges
        if period_of(c) == period and (c.execution_id, c.attempt) not in finals
    )
    return spent, open_


class InMemoryExecutionStore:
    """Thread-safe ``ExecutionStore`` that keeps everything in process memory."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._charges: list[Charge] = []
        self._final_costs: dict[tuple[str, int], FinalCost] = {}
        self._suspension: Suspension | None = None
        self._gates: list[GateRecord] = []
        self._trials: list[TrialRecord] = []
        self._executions: dict[str, Execution] = {}
        self._history: dict[str, list[Transition]] = {}
        self._evidence: dict[str, list[str]] = {}  # serialised, so stored copies cannot change
        self._owner: Fence | None = None
        self._operations: dict[str, Operation] = {}
        self._resources: dict[str, Resource] = {}
        self._events: list[str] = []  # canonical lines, so stored events cannot change
        # ADR-0045: what each line is about, so a narrow read decodes only its own.
        self._event_keys: list[tuple[str | None, EventType]] = []
        self._by_execution: dict[str | None, list[int]] = {}

    def create(
        self, execution: Execution, transition: Transition, *, fence: Fence | None = None
    ) -> None:
        if fence is not None:
            self.commit(fence, Commit(created=((execution, transition),)))
            return
        check_create(execution, transition)
        with self._lock:
            check_fence(self._owner, None)
            self._check_new(execution)
            self._store_new(execution, transition)

    def get(self, execution_id: str) -> Execution | None:
        with self._lock:
            return self._executions.get(execution_id)

    def active_for_task(self, task: TaskRef) -> Execution | None:
        with self._lock:
            return self._active(task)

    def latest_update(self) -> datetime | None:
        with self._lock:
            return max((e.updated_at for e in self._executions.values()), default=None)

    def list_in_states(self, states: Collection[ExecutionState]) -> Sequence[Execution]:
        wanted = frozenset(states)
        with self._lock:
            found = [e for e in self._executions.values() if e.state in wanted]
        return sorted(found, key=lambda e: (e.created_at, e.id))

    def apply(
        self, updated: Execution, transition: Transition, *, fence: Fence | None = None
    ) -> None:
        if fence is not None:
            self.commit(fence, Commit(applied=((updated, transition),)))
            return
        check_apply(updated, transition)
        with self._lock:
            check_fence(self._owner, None)
            self._check_update(updated, transition)
            self._executions[updated.id] = updated
            self._history[updated.id].append(transition)

    def history(self, execution_id: str) -> Sequence[Transition]:
        with self._lock:
            if execution_id not in self._history:
                raise ExecutionNotFoundError(execution_id)
            return tuple(self._history[execution_id])

    def append_evidence(
        self,
        record: EvidenceRecord,
        *,
        fence: Fence | None = None,
        context: EventContext | None = None,
    ) -> None:
        with self._lock:
            check_fence(self._owner, fence)
            if record.execution_id not in self._executions:
                raise ExecutionNotFoundError(record.execution_id)
            events = () if fence is None else (event_log.evidence_event(record, fence, context),)
            self._evidence.setdefault(record.execution_id, []).append(record.to_json())
            self._append(events)

    def evidence(self, execution_id: str) -> Sequence[EvidenceRecord]:
        with self._lock:
            if execution_id not in self._executions:
                raise ExecutionNotFoundError(execution_id)
            stored = list(self._evidence.get(execution_id, []))
        return tuple(EvidenceRecord.from_json(text) for text in stored)

    # -- fencing, journal and ledger (ADR-0020) ------------------------------

    def claim_instance(self, instance_id: str, *, now: datetime) -> Fence:
        Fence(instance_id, 1)  # validates the identifier
        with self._lock:
            current = self._owner
            if current is not None and current.instance_id != instance_id:
                raise FencingError(
                    f"this store belongs to instance {current.instance_id!r}, not {instance_id!r}"
                )
            new = Fence(instance_id, 1 if current is None else current.epoch + 1)
            started: tuple[Event, ...] = ()
            if not self._events:  # the first claim starts coverage (ADR-0024 §8)
                started = event_log.baseline(now=now, owner=current, claimant=instance_id,
                                             from_schema_version=FROM_SCHEMA_VERSION,
                                             state=self._stored_state())  # fmt: skip
            acquired = event_log.ownership_event(current, new, now=now)
            self._owner = new
            self._append((*started, acquired))
            return new

    def fence(self) -> Fence | None:
        with self._lock:
            return self._owner

    def commit(self, fence: Fence, changes: Commit, *, context: EventContext | None = None) -> None:
        with self._lock:
            events = self._validate_commit(fence, changes, context)
            self._apply_commit(changes, context, events)

    def _validate_commit(
        self, fence: Fence, changes: Commit, context: EventContext | None
    ) -> Sequence[Event]:
        """Run every check for a commit without changing state; return the events it writes."""
        check_fence(self._owner, fence)
        self._check_rules(fence, changes)
        events = event_log.commit_events(
            fence,
            changes,
            context,
            execution=self._executions.get,
            operation=self._operations.get,
            resource=self._resources.get,
            suspended=self._suspension,
            gated=self._active_gate(changes),
        )
        self._check_executions(changes)
        return events

    def _check_rules(self, fence: Fence, changes: Commit) -> None:
        check_commit(
            fence,
            changes,
            execution=self._executions.get,
            operation=self._operations.get,
            resource=self._resources.get,
            latest_update=max((e.updated_at for e in self._executions.values()), default=None),
            suspension=self._suspension,
            totals=self._totals,
        )
        check_trial(
            changes,
            trial=lambda seq: next((t for t in self._trials if t.seq == seq), None),
            gates=lambda: self._gates,
            created_since=lambda at: sum(
                1 for e in self._executions.values() if e.created_at >= at
            ),
            charged_since=self._charged_since,
        )
        check_final_costs(
            changes,
            reserved=self._reserved,
            final_cost=lambda e, a: self._final_costs.get((e, a)),
        )

    def _check_executions(self, changes: Commit) -> None:
        new_tasks = [e.task for e, _ in changes.created if not e.state.is_terminal]
        if len(new_tasks) != len(set(new_tasks)):
            raise DuplicateExecutionError("two active executions for one task in one commit")
        for execution, _ in changes.created:
            self._check_new(execution)
        for execution, transition in changes.applied:
            self._check_update(execution, transition)

    def _apply_commit(
        self, changes: Commit, context: EventContext | None, events: Sequence[Event]
    ) -> None:
        # Everything is valid: apply it all (nothing in the checks has changed state).
        self._apply_executions(changes)
        self._apply_records(changes)
        self._apply_suspension(changes)
        self._write_gate(changes, context)
        self._append(events)

    def _apply_executions(self, changes: Commit) -> None:
        for execution, transition in changes.created:
            self._store_new(execution, transition)
        for execution, transition in changes.applied:
            self._executions[execution.id] = execution
            self._history[execution.id].append(transition)

    def _apply_records(self, changes: Commit) -> None:
        for operation in changes.operations:
            self._operations[operation.key] = operation
        for resource in changes.resources:
            self._resources[resource.key] = resource
        self._charges.extend(changes.charges)
        for cost in changes.final_costs:
            self._final_costs[(cost.execution_id, cost.attempt)] = cost

    def _apply_suspension(self, changes: Commit) -> None:
        if changes.suspend is not None:
            self._suspension = changes.suspend
        if changes.resume is not None:
            self._suspension = None

    def _reserved(self, execution_id: str, attempt: int) -> bool:
        return any(
            c.execution_id == execution_id and c.attempt == attempt
            and c.kind is ChargeKind.RESERVATION
            for c in self._charges
        )  # fmt: skip

    def _totals(self, at: datetime) -> BudgetTotals:
        day, month = utc_day(at), utc_month(at)
        day_spent, day_open = _spent_and_open(self._charges, self._final_costs, _day_of, day)
        month_spent, month_open = _spent_and_open(
            self._charges, self._final_costs, _month_of, month
        )
        return BudgetTotals(day_spent + day_open, month_spent + month_open, day_spent, month_spent)

    def _charged_since(self, at: datetime) -> int:
        """Charges since ``at``, where an attempt that has a final cost counts with the higher
        of those charges and the final cost (ADR-0029 amendment: the cap stays careful)."""
        charged: dict[tuple[str, int], int] = {}
        for c in self._charges:
            if c.at >= at:
                key = (c.execution_id, c.attempt)
                charged[key] = charged.get(key, 0) + c.amount_micros
        return sum(_counted(amount, self._final_costs.get(key)) for key, amount in charged.items())

    def suspension(self) -> Suspension | None:
        with self._lock:
            return self._suspension

    def gate_records(self) -> Sequence[GateRecord]:
        with self._lock:
            return tuple(self._gates)

    def trial_records(self) -> Sequence[TrialRecord]:
        with self._lock:
            return tuple(self._trials)

    def _active_gate(self, changes: Commit) -> GateRecord | TrialRecord | None:
        gate = changes.gate
        if isinstance(gate, TrialAuthorized):
            return trial_in_force(self._trials, gate.at)
        if isinstance(gate, TrialRevoked):
            return unrevoked_trial(self._trials)
        mode = event_log.gate_mode(changes)
        return None if mode is None else active_gate(self._gates, mode)

    def _write_gate(self, changes: Commit, context: EventContext | None) -> None:
        gate = changes.gate
        if gate is None or context is None:  # checked: a gate change has a person's context
            return
        who = context.actor.ref or ""
        if isinstance(gate, TrialAuthorized):
            self._trials.append(TrialRecord(len(self._trials) + 1, gate.terms, who))
            return
        if isinstance(gate, TrialRevoked):
            trial = unrevoked_trial(self._trials)
            if trial is not None:
                self._trials[trial.seq - 1] = replace(trial, revoked_at=gate.at, revoked_by=who)
            return
        if isinstance(gate, GateRecorded):
            self._gates.append(GateRecord(len(self._gates) + 1, gate.evidence, gate.at,
                                          context.actor.ref or ""))  # fmt: skip
            return
        held = active_gate(self._gates, gate.mode)
        if held is not None and isinstance(gate, GateReviewed):
            self._gates[held.seq - 1] = replace(held, reviewed_at=gate.at, reviewed_by=who)
        elif held is not None:
            self._gates[held.seq - 1] = replace(
                held, revoked_at=gate.at, revoked_by=context.actor.ref or ""
            )

    def budget_totals(self, at: datetime) -> BudgetTotals:
        with self._lock:
            return self._totals(at)

    def charges(self, execution_id: str) -> Sequence[Charge]:
        with self._lock:
            return tuple(c for c in self._charges if c.execution_id == execution_id)

    def final_cost(self, execution_id: str, attempt: int) -> FinalCost | None:
        with self._lock:
            return self._final_costs.get((execution_id, attempt))

    def events(
        self,
        *,
        after_seq: int = 0,
        limit: int | None = None,
        execution_id: str | None = None,
        types: Collection[EventType] | None = None,
        instance_scoped: bool = False,
    ) -> Sequence[Event]:
        if execution_id is not None and instance_scoped:
            raise ValueError("an execution's events are never instance-scoped")
        if limit is not None and limit < 0:
            raise ValueError("limit must not be negative")
        if limit == 0:
            return ()
        start = max(after_seq, 0)  # seq n is at index n - 1
        wanted = None if types is None else frozenset(types)
        with self._lock:
            indexes: Sequence[int]
            if execution_id is not None or instance_scoped:
                own = self._by_execution.get(execution_id, [])
                indexes = own[bisect.bisect_left(own, start) :]
            else:
                indexes = range(start, len(self._events))
            lines = []
            for i in indexes:
                if wanted is None or self._event_keys[i][1] in wanted:
                    lines.append(self._events[i])
                    if limit is not None and len(lines) >= limit:
                        break
        return tuple(Event.from_json(line) for line in lines)

    def operation(self, key: str) -> Operation | None:
        with self._lock:
            return self._operations.get(key)

    def operations(self, execution_id: str) -> Sequence[Operation]:
        with self._lock:
            found = [o for o in self._operations.values() if o.execution_id == execution_id]
        return tuple(found)  # insertion order is creation order

    def unfinished_operations(self) -> Sequence[Operation]:
        unfinished = (OperationStatus.INTENDED, OperationStatus.AMBIGUOUS)
        with self._lock:
            return tuple(o for o in self._operations.values() if o.status in unfinished)

    def instance_operations(self) -> Sequence[Operation]:
        with self._lock:
            return tuple(o for o in self._operations.values() if o.execution_id is None)

    def resource(self, key: str) -> Resource | None:
        with self._lock:
            return self._resources.get(key)

    def resources(
        self,
        *,
        execution_id: str | None = None,
        statuses: Collection[ResourceStatus] | None = None,
    ) -> Sequence[Resource]:
        with self._lock:
            return tuple(
                r
                for r in self._resources.values()
                if (execution_id is None or r.execution_id == execution_id)
                and (statuses is None or r.status in statuses)
            )

    # -- internals ------------------------------------------------------------

    def _append(self, events: Sequence[Event]) -> None:
        """Called last, once every check passed: nothing can fail after it."""
        numbered = event_log.with_seqs(events, len(self._events) + 1)
        for event in numbered:
            self._by_execution.setdefault(event.execution, []).append(len(self._events))
            self._event_keys.append((event.execution, event.type))
            self._events.append(event.to_json())

    def _stored_state(self) -> StoredState:
        return event_log.stored_state(
            executions=list(self._executions.values()),
            operations=list(self._operations.values()),
            resources=list(self._resources.values()),
            transitions={k: len(v) for k, v in self._history.items()},
            evidence={k: len(v) for k, v in self._evidence.items()},
        )

    def _check_new(self, execution: Execution) -> None:
        if execution.id in self._executions:
            raise DuplicateExecutionError(f"execution id already exists: {execution.id}")
        if not execution.state.is_terminal and self._active(execution.task) is not None:
            raise DuplicateExecutionError(f"task {execution.task} already has an execution")

    def _store_new(self, execution: Execution, transition: Transition) -> None:
        self._executions[execution.id] = execution
        self._history[execution.id] = [transition]

    def _check_update(self, updated: Execution, transition: Transition) -> None:
        current = self._executions.get(updated.id)
        if current is None:
            raise ExecutionNotFoundError(updated.id)
        if current.version != updated.version - 1 or current.state is not transition.from_state:
            raise ConcurrencyConflictError(
                f"execution {updated.id} is at version {current.version}, "
                f"update expected {updated.version - 1}"
            )
        if current.task != updated.task or current.created_at != updated.created_at:
            raise ValueError("task and created_at are immutable")

    def _active(self, task: TaskRef) -> Execution | None:
        for execution in self._executions.values():
            if execution.task == task and not execution.state.is_terminal:
                return execution
        return None

# SPDX-License-Identifier: Apache-2.0
"""The store side of the event log (ADR-0024 §2 and §8), shared by every store adapter.

A store calls these inside its own transaction:

* :func:`commit_events` after :func:`~ilmar.ports.execution_store.check_commit`
  and before it writes a row. It derives the commit's mandatory events, fills
  each ``data.from`` from the stored row, and checks the pairing (layer 2):
  exactly one event per changed row and no event without one. Any mismatch
  raises ``LedgerIntegrityError``, so the transaction rolls back.
* :func:`evidence_event` and :func:`ownership_event` for the two writes that
  do not go through a :class:`~ilmar.domain.ledger.Commit`.
* :func:`baseline` when event coverage starts: the migration's snapshot of
  what exists, with its own count check.

Nothing here writes; the adapter appends the events, with their ``seq``, in
the same transaction as the rows.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime

from ilmar.domain.budget import Suspension
from ilmar.domain.errors import LedgerIntegrityError
from ilmar.domain.event_history import StoredState
from ilmar.domain.events import (
    COORDINATOR,
    EXTRA_TYPES,
    INSTANCE_EXTRA_TYPES,
    ActorKind,
    BaselineExecution,
    Event,
    EventContext,
    EventEnvelopeError,
    EventType,
    accounting_events,
    baseline_events,
    derive_events,
    gate_events,
    resource_ref,
    resumed_event,
)
from ilmar.domain.execution import Execution
from ilmar.domain.gates import (
    TRIAL_MODE,
    GateRecord,
    GateRecorded,
    GateReviewed,
    GateRevoked,
    TrialAuthorized,
    TrialRecord,
    TrialRevoked,
)
from ilmar.domain.ledger import Commit, Fence, Operation, Resource, ResourceStatus
from ilmar.domain.verification import EvidenceRecord

_EXECUTION_EVENTS = frozenset({EventType.EXECUTION_CREATED, EventType.EXECUTION_TRANSITIONED})
_OPERATION_EVENTS = frozenset(
    {
        EventType.OPERATION_INTENDED,
        EventType.OPERATION_SUCCEEDED,
        EventType.OPERATION_FAILED,
        EventType.OPERATION_AMBIGUOUS,
        EventType.OPERATION_RECONCILED,
    }
)
_RESOURCE_EVENTS = frozenset(
    {EventType.RESOURCE_RECORDED, EventType.RESOURCE_CHANGED, EventType.RESOURCE_QUARANTINED}
)
MANDATORY_TYPES = _EXECUTION_EVENTS | _OPERATION_EVENTS | _RESOURCE_EVENTS
"""The event types :func:`derive_events` produces, one per changed row."""


def default_context(fence: Fence, changes: Commit) -> EventContext:
    """The context of a commit whose caller supplied none.

    The time is the latest of the commit's own row times, which come from the
    caller's clock (ADR-0022), so the store never reads a clock itself.
    """
    times = [e.updated_at for e, _ in (*changes.created, *changes.applied)]
    times += [o.updated_at for o in changes.operations]
    times += [r.updated_at for r in changes.resources]
    # A commit of extra events only derives nothing: its context's time is their own.
    times += [
        datetime.strptime(e.at, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
        for e in changes.extra_events
    ]
    times += [c.at for c in changes.charges]
    times += [f.at for f in changes.final_costs]
    if changes.suspend is not None:
        times.append(changes.suspend.since)
    if changes.resume is not None:
        times.append(changes.resume)
    if not times:
        raise ValueError("an empty commit has no events")
    return EventContext(at=max(times), instance=fence.instance_id, epoch=fence.epoch)


def commit_events(
    fence: Fence,
    changes: Commit,
    context: EventContext | None,
    *,
    execution: Callable[[str], Execution | None],
    operation: Callable[[str], Operation | None],
    resource: Callable[[str], Resource | None],
    suspended: Suspension | None = None,
    gated: GateRecord | TrialRecord | None = None,
) -> tuple[Event, ...]:
    """The events ``changes`` must be committed with, ``data.from`` filled and paired.

    ``suspended`` is the stored suspension, if any (named by ``instance.resumed``).
    ``gated`` is the stored active gate record of the commit's gate mode, if
    any (checked, and named by ``instance.gate_revoked``; ADR-0040).

    The lookups return the **stored** rows, before this commit. Raises
    ``LedgerIntegrityError`` for a context that does not belong to ``fence``,
    an invalid envelope (ADR-0024 §7) or any pairing mismatch.
    """
    if changes.empty:
        return ()
    check_gate_change(changes, context, gated)
    extras = check_extra_events(
        fence, changes, execution=execution, resource=resource
    )  # before reading them
    if context is None:
        context = default_context(fence, changes)
    _check_context(fence, context)
    events = _row_events(changes, context, operation=operation, resource=resource)
    check_pairing(changes, events, execution=execution, operation=operation, resource=resource)
    return events + _accounting_events(changes, context, suspended, gated) + extras


def _row_events(
    changes: Commit,
    context: EventContext,
    *,
    operation: Callable[[str], Operation | None],
    resource: Callable[[str], Resource | None],
) -> tuple[Event, ...]:
    """The events of the changed rows, in the order of the rows, each ``data.from``
    taken from the stored row."""
    try:
        derived = list(derive_events(changes, context))
        position = len(changes.created) + len(changes.applied)
        for new_operation in changes.operations:
            stored_operation = operation(new_operation.key)
            if stored_operation is not None:
                derived[position] = derived[position].with_previous(stored_operation.status.value)
            position += 1
        for new_resource in changes.resources:
            stored_resource = resource(new_resource.key)
            if stored_resource is not None:
                derived[position] = derived[position].with_previous(stored_resource.status.value)
            position += 1
    except EventEnvelopeError as error:
        raise LedgerIntegrityError(f"an event of this commit is invalid: {error}") from None
    return tuple(derived)


def _accounting_events(
    changes: Commit,
    context: EventContext,
    suspended: Suspension | None,
    gated: GateRecord | TrialRecord | None,
) -> tuple[Event, ...]:
    """The accounting, resume and gate events of a commit."""
    try:
        accounting = accounting_events(changes, context)
        if changes.resume is not None:
            if suspended is None:
                raise LedgerIntegrityError("there is no suspension to resume")
            accounting += (resumed_event(suspended.reason.value, context),)
        accounting += gate_events(
            changes, context, revoked_seq=gated.seq if gated is not None else None
        )
    except EventEnvelopeError as error:
        raise LedgerIntegrityError(f"an event of this commit is invalid: {error}") from None
    return accounting


def check_extra_events(
    fence: Fence,
    changes: Commit,
    *,
    execution: Callable[[str], Execution | None],
    resource: Callable[[str], Resource | None] | None = None,
) -> tuple[Event, ...]:
    """The commit's events that no row derives (ADR-0024 §9), refused unless each is a
    registered extra type, belongs to the fence's owner, is not yet numbered, and
    names an execution this commit creates or the store holds. Raises
    ``LedgerIntegrityError``: the whole commit is refused."""
    created = {e.id for e, _ in changes.created}
    for event in changes.extra_events:
        _check_extra_envelope(fence, event)
        if event.type in INSTANCE_EXTRA_TYPES:  # ADR-0047: a person's declined request
            if event.actor.kind is not ActorKind.HUMAN:
                raise LedgerIntegrityError(f"{event.type.value} records a person's request")
            continue
        subject = str(event.execution)
        if subject not in created and execution(subject) is None:
            raise LedgerIntegrityError(f"an extra event names an unknown execution {subject}")
        if event.type is EventType.RESOURCE_RESOLVED:
            _check_resolution(event, resource)
    return tuple(changes.extra_events)


def _check_extra_envelope(fence: Fence, event: Event) -> None:
    """The checks on one extra event alone: its type, owner, numbering, flags and actor."""
    if not isinstance(event, Event) or event.type not in EXTRA_TYPES | INSTANCE_EXTRA_TYPES:
        raise LedgerIntegrityError("only registered extra events may be given")
    if (event.instance, event.epoch) != (fence.instance_id, fence.epoch):
        raise LedgerIntegrityError("an extra event belongs to another owner than the fence")
    if event.seq is not None:
        raise LedgerIntegrityError("the store numbers events; an extra event has no seq")
    if event.flags:
        raise LedgerIntegrityError(
            f"an extra event must be valid as given; it is {', '.join(sorted(event.flags))}"
        )
    if event.actor.kind is ActorKind.MIGRATION:
        raise LedgerIntegrityError("only the migration writes migration events")


def _check_resolution(event: Event, resource: Callable[[str], Resource | None] | None) -> None:
    """ADR-0042: only a person resolves, and only a quarantined resource of the
    execution the event names."""
    if event.actor.kind is not ActorKind.HUMAN:
        raise LedgerIntegrityError("only a person resolves a quarantined resource")
    key = str(event.data.get("resource", ""))
    row = resource(key) if resource is not None else None
    if row is None or row.status is not ResourceStatus.QUARANTINED:
        raise LedgerIntegrityError(f"{key} is not a quarantined resource")
    if row.execution_id != event.execution:
        raise LedgerIntegrityError(f"{key} belongs to another execution")


def _check_context(fence: Fence, context: EventContext) -> None:
    if (context.instance, context.epoch) != (fence.instance_id, fence.epoch):
        raise LedgerIntegrityError("the event context belongs to another owner than the fence")
    if context.actor.kind is ActorKind.MIGRATION:
        raise LedgerIntegrityError("only the migration writes migration events")


_Key = tuple[str, str]
_Row = tuple[EventType | None, int, str, str | None]
"""What a changed row expects: the event type (None when any mandatory type will do), the
new version, the new status, and the stored status the event must start from."""


def _expected_rows(
    changes: Commit,
    *,
    execution: Callable[[str], Execution | None],
    operation: Callable[[str], Operation | None],
    resource: Callable[[str], Resource | None],
) -> dict[_Key, _Row]:
    """The event that each changed row must have, keyed by its subject."""
    expected: dict[_Key, _Row] = {}
    for e, _ in changes.created:
        expected[("execution", e.id)] = (EventType.EXECUTION_CREATED, e.version, e.state.value,
                                         None)  # fmt: skip
    for e, transition in changes.applied:
        stored_execution = execution(e.id)
        source = transition.from_state
        if stored_execution is None or source is None or stored_execution.state is not source:
            raise LedgerIntegrityError(f"execution {e.id}: the transition's source is not stored")
        expected[("execution", e.id)] = (EventType.EXECUTION_TRANSITIONED, e.version,
                                         e.state.value, source.value)  # fmt: skip
    for o in changes.operations:
        stored_operation = operation(o.key)
        previous = None if stored_operation is None else stored_operation.status.value
        expected[("operation", o.key)] = (None, o.version, o.status.value, previous)
    for r in changes.resources:
        stored_resource = resource(r.key)
        previous = None if stored_resource is None else stored_resource.status.value
        expected[("resource", resource_ref(r.key))] = (None, r.version, r.status.value, previous)
    return expected


def _check_row(event: Event, key: _Key, status: str, row: _Row) -> None:
    """One event against the changed row it pairs with: its type, version, new status and
    the stored status it starts from."""
    kind, version, new_status, before = row
    if kind is not None and event.type is not kind:
        raise LedgerIntegrityError(f"{key[0]} {key[1]} has {event.type.value}, not {kind.value}")
    if event.data.get("version") != version or status != new_status:
        raise LedgerIntegrityError(f"the event for {key[0]} {key[1]} does not match its row")
    if event.data.get("from") != before:
        raise LedgerIntegrityError(
            f"the event for {key[0]} {key[1]} does not start from the stored status"
        )


def check_pairing(
    changes: Commit,
    events: Sequence[Event],
    *,
    execution: Callable[[str], Execution | None],
    operation: Callable[[str], Operation | None],
    resource: Callable[[str], Resource | None],
) -> None:
    """Exactly one mandatory event per changed row, matching its key, new version and
    new status, with ``from`` equal to the stored row's status; and no mandatory
    event without a changed row (ADR-0024 §2, layer 2). Raises ``LedgerIntegrityError``.
    """
    expected = _expected_rows(changes, execution=execution, operation=operation, resource=resource)
    seen: set[_Key] = set()
    for event in events:
        if event.type not in MANDATORY_TYPES:
            raise LedgerIntegrityError(f"{event.type.value} is not a mandatory event of a commit")
        key, status = _subject(event)
        if key not in expected:
            raise LedgerIntegrityError(f"{event.type.value} for {key[1]} pairs with no changed row")
        if key in seen:
            raise LedgerIntegrityError(f"a second event for {key[0]} {key[1]}")
        seen.add(key)
        _check_row(event, key, status, expected[key])
    missing = expected.keys() - seen
    if missing:
        raise LedgerIntegrityError(f"changed rows without an event: {sorted(missing)}")


def _subject(event: Event) -> tuple[tuple[str, str], str]:
    data = event.data
    if event.type in _EXECUTION_EVENTS:
        status = data.get("to") if event.type is EventType.EXECUTION_TRANSITIONED else data.get(
            "state")  # fmt: skip
        return ("execution", str(event.execution)), str(status)
    if event.type in _OPERATION_EVENTS:
        return ("operation", str(event.operation)), str(data.get("status"))
    return ("resource", str(data.get("ref"))), str(data.get("status"))


def evidence_event(
    record: EvidenceRecord, fence: Fence, context: EventContext | None = None
) -> Event:
    """``evidence.recorded`` for an appended evidence record. ``context`` supplies
    the pass and the actor; its owner must be ``fence``'s."""
    if context is not None:
        _check_context(fence, context)
    data: dict[str, object] = {"digest": record.digest(), "verdict": record.verdict.value,
                               "policy_digest": record.policy_digest}  # fmt: skip
    if record.run is not None:
        data["run"] = record.run
    try:
        return Event.create(EventType.EVIDENCE_RECORDED, at=record.recorded_at,
                            instance=fence.instance_id, epoch=fence.epoch,
                            actor=COORDINATOR if context is None else context.actor,
                            pass_id=None if context is None else context.pass_id,
                            execution=record.execution_id, attempt=record.attempt,
                            run=record.run, data=data)  # fmt: skip
    except EventEnvelopeError as error:
        raise LedgerIntegrityError(f"the evidence event is invalid: {error}") from None


def ownership_event(previous: Fence | None, fence: Fence, *, now: datetime) -> Event:
    """``ownership.acquired``: the new owner records the takeover (ADR-0024 §6)."""
    data: dict[str, object] = {}
    if previous is not None:
        data = {"previous_instance": previous.instance_id, "previous_epoch": previous.epoch}
    return Event.create(EventType.OWNERSHIP_ACQUIRED, at=now, instance=fence.instance_id,
                        epoch=fence.epoch, actor=COORDINATOR, data=data)  # fmt: skip


def baseline(
    *,
    now: datetime,
    owner: Fence | None,
    claimant: str,
    from_schema_version: int,
    state: StoredState,
) -> tuple[Event, ...]:
    """The migration baseline (ADR-0024 §8) of ``state``, the rows that exist now.

    The epoch is the stored owner's, or 0 for a store never owned. The result
    is checked against ``state`` before it is returned: one marker, then
    exactly one baseline per execution, operation and resource, with the
    marker's counts. Raises ``LedgerIntegrityError`` otherwise.
    """
    events = baseline_events(
        at=now,
        instance=claimant if owner is None else owner.instance_id,
        epoch=0 if owner is None else owner.epoch,
        from_schema_version=from_schema_version,
        executions=[
            BaselineExecution(e, state.transitions.get(e.id, 0), state.evidence.get(e.id, 0))
            for e in state.executions
        ],
        operations=list(state.operations),
        resources=list(state.resources),
    )
    marker, *rest = events
    covered: dict[EventType, tuple[str, set[str], list[object]]] = {
        EventType.EXECUTION_BASELINE: ("executions", {e.id for e in state.executions},
                                       [e.execution for e in rest
                                        if e.type is EventType.EXECUTION_BASELINE]),
        EventType.OPERATION_BASELINE: ("operations", {o.key for o in state.operations},
                                       [e.operation for e in rest
                                        if e.type is EventType.OPERATION_BASELINE]),
        EventType.RESOURCE_BASELINE: ("resources", {resource_ref(r.key) for r in state.resources},
                                      [e.data.get("ref") for e in rest
                                       if e.type is EventType.RESOURCE_BASELINE]),
    }  # fmt: skip
    if marker.type is not EventType.COVERAGE_STARTED:
        raise LedgerIntegrityError("the baseline does not start with its coverage marker")
    for name, keys, found in covered.values():
        if marker.data.get(name) != len(keys) or len(found) != len(keys) or set(found) != keys:
            raise LedgerIntegrityError(f"the baseline does not cover every stored {name[:-1]}")
    if len(rest) != sum(len(keys) for _, keys, _ in covered.values()):
        raise LedgerIntegrityError("the baseline holds an event that is not a snapshot")
    return events


def with_seqs(events: Sequence[Event], first: int) -> tuple[Event, ...]:
    """``events`` numbered from ``first``, in order."""
    return tuple(e.with_seq(first + n) for n, e in enumerate(events))


def stored_state(
    *,
    executions: Sequence[Execution],
    operations: Sequence[Operation],
    resources: Sequence[Resource],
    transitions: dict[str, int],
    evidence: dict[str, int],
) -> StoredState:
    """A :class:`StoredState`, ordered as the baseline orders it: oldest first."""
    return StoredState(
        executions=tuple(sorted(executions, key=lambda e: (e.created_at, e.id))),
        operations=tuple(operations),
        resources=tuple(resources),
        transitions=dict(transitions),
        evidence=dict(evidence),
    )


def check_gate_change(
    changes: Commit, context: EventContext | None, active: GateRecord | TrialRecord | None
) -> None:
    """ADR-0040 and ADR-0041, enforced by the store: only a person records or
    revokes a gate or a trial; a mode has at most one active record and at most
    one trial is in force; only an active record or unrevoked trial is revoked. Only
    an active record is reviewed, and never at a time before its last review (ADR-0050)."""
    gate = changes.gate
    if gate is None:
        return
    if context is None or context.actor.kind is not ActorKind.HUMAN:
        raise LedgerIntegrityError("only a person records or revokes a gate")
    if isinstance(gate, GateRecorded | TrialAuthorized):
        _check_gate_start(gate, active)
    else:
        _check_gate_end(gate, active)


def _check_gate_start(
    gate: GateRecorded | TrialAuthorized, active: GateRecord | TrialRecord | None
) -> None:
    """A gate record or a trial authorization needs nothing of its mode in force."""
    if active is None:
        return
    if isinstance(gate, TrialAuthorized):
        raise LedgerIntegrityError("a trial authorization is already in force")
    raise LedgerIntegrityError(
        f"a {gate.evidence.mode} gate record is already active; revoke it first"
    )


def _check_gate_end(
    gate: GateRevoked | GateReviewed | TrialRevoked, active: GateRecord | TrialRecord | None
) -> None:
    """A revocation or a review needs an active record or unrevoked trial to act on."""
    if isinstance(gate, TrialRevoked):
        if active is None:
            raise LedgerIntegrityError("no unrevoked trial authorization to revoke")
        return
    what = "review" if isinstance(gate, GateReviewed) else "revoke"
    if active is None:
        raise LedgerIntegrityError(f"no active {gate.mode} gate record to {what}")
    if (
        isinstance(gate, GateReviewed)
        and isinstance(active, GateRecord)
        and gate.at < (active.reviewed_at or active.recorded_at)
    ):
        raise LedgerIntegrityError("a review cannot be earlier than the record or its last review")


def gate_mode(changes: Commit) -> str | None:
    """The mode a commit's gate change is about, if it has one; ``TRIAL_MODE``
    for a trial authorization or revocation (ADR-0041)."""
    gate = changes.gate
    if gate is None:
        return None
    if isinstance(gate, TrialAuthorized | TrialRevoked):
        return TRIAL_MODE
    return gate.evidence.mode if isinstance(gate, GateRecorded) else gate.mode

# SPDX-License-Identifier: Apache-2.0
"""Port for durable execution state."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import datetime
from typing import NoReturn, Protocol

from ilmar.domain.budget import (
    BudgetLimits,
    BudgetTotals,
    Charge,
    ChargeKind,
    FinalCost,
    Suspension,
    exhausted,
    utc_day,
    utc_month,
)
from ilmar.domain.errors import (
    BudgetExhaustedError,
    ClockBehindError,
    ConcurrencyConflictError,
    ExecutionNotFoundError,
    FencingError,
    LedgerIntegrityError,
    SuspendedError,
)
from ilmar.domain.events import Event, EventContext, EventType
from ilmar.domain.execution import Execution, ExecutionState, Transition
from ilmar.domain.gates import (
    GateRecord,
    GateRecorded,
    TrialAuthorized,
    TrialCap,
    TrialRecord,
    gate1_blocker,
    rehearsal_blocker,
)
from ilmar.domain.ledger import (
    Commit,
    Fence,
    Operation,
    OperationKind,
    OperationStatus,
    Resource,
    ResourceStatus,
)
from ilmar.domain.tasks import TaskRef
from ilmar.domain.verification import EvidenceRecord


class ExecutionStore(Protocol):
    """Persists executions and their transition history.

    The store does not decide which transitions are legal; that is the state
    machine's job. It guarantees, atomically:

    * at most one non-terminal execution per task
      (``create`` raises ``DuplicateExecutionError``);
    * no lost updates: ``apply`` succeeds only when the stored version is
      ``updated.version - 1`` (otherwise ``ConcurrencyConflictError``);
    * the execution record and its history entry are written together or not
      at all;
    * transitions and evidence records are append-only: there is no way to
      change or remove one, and evidence read back is checked against its
      digest (``EvidenceIntegrityError``).

    Fencing, the operation journal and the resource ledger (ADR-0020):

    * :meth:`claim_instance` makes a coordinator the store's owner and returns
      a :class:`Fence` with a new, higher epoch. From then on **every** write
      must carry the current fence; a missing or superseded fence raises
      ``FencingError`` and changes nothing.
    * :meth:`commit` writes executions, transitions, operations and resources
      in one transaction, all or nothing, under the rules of
      :func:`check_commit`.

    The event log (ADR-0024):

    * Event coverage starts when the store is first claimed. :meth:`claim_instance`
      is called only under the instance lock, so it is where the migration
      baseline is written, in the same transaction as the claim.
    * From then on every write appends its events in the **same transaction**:
      the mandatory events of a commit (one per changed row, paired with it,
      see :mod:`ilmar.ports.event_log`), ``evidence.recorded`` and
      ``ownership.acquired``. No event is written without its change, and no
      change without its event. A refused write writes neither.
    * Events are append-only and numbered by ``seq``, 1, 2, 3, … without gaps.
    * Before coverage starts, only an unowned store accepts (unfenced) writes;
      the baseline then records what they left.

    Accounting and suspension (ADR-0029 §2 and §3):

    * charges are append-only: never changed, removed or refunded;
    * final costs (ADR-0029 amendment of 2026-12-31) are append-only too: one
      per attempt, written when the attempt ends, for an attempt that has a
      stored reservation. :func:`check_final_costs` refuses the rest;
    * :meth:`commit` checks :func:`check_budget` in its transaction, so an
      attempt starts only with its reservation, within the allowances given,
      and never while a suspension is in force.

    Inputs must satisfy :func:`check_create` / :func:`check_apply`.
    """

    def create(
        self, execution: Execution, transition: Transition, *, fence: Fence | None = None
    ) -> None: ...

    def get(self, execution_id: str) -> Execution | None: ...

    def active_for_task(self, task: TaskRef) -> Execution | None: ...

    def list_in_states(self, states: Collection[ExecutionState]) -> Sequence[Execution]:
        """Executions in any of ``states``, oldest first (ties broken by id)."""
        ...

    def latest_update(self) -> datetime | None:
        """The latest ``updated_at`` of any execution: the high-water mark of
        ADR-0028 §3. ``None`` for a store without executions."""
        ...

    def apply(
        self, updated: Execution, transition: Transition, *, fence: Fence | None = None
    ) -> None:
        """Replace the stored execution with ``updated`` and append ``transition``.

        Raises ``ExecutionNotFoundError`` if the execution does not exist.
        """
        ...

    def suspension(self) -> Suspension | None:
        """The suspension in force, or ``None``."""
        ...

    def trial_records(self) -> Sequence[TrialRecord]:
        """Every trial authorization (ADR-0041), revoked and expired ones too,
        oldest first. Written only through ``Commit.gate``, by a person; at most
        one is in force at a time."""
        ...

    def gate_records(self) -> Sequence[GateRecord]:
        """Every gate record, revoked ones included, oldest first (ADR-0040).

        Written only through ``Commit.gate``, by a person (the commit's context
        actor); a mode has at most one active record. Each carries its latest
        review, if any (ADR-0050)."""
        ...

    def budget_totals(self, at: datetime) -> BudgetTotals:
        """What counts towards the allowances in the UTC day and month of ``at``.

        ``day_micros`` and ``month_micros`` are the spent amounts plus the open ones.
        Spent is the final cost of each attempt whose reservation is in the period, and
        open is the charges in the period whose attempt has no final cost yet. So a
        run that starts before midnight counts on the day it started."""
        ...

    def charges(self, execution_id: str) -> Sequence[Charge]:
        """The execution's charges, in the order they were written."""
        ...

    def final_cost(self, execution_id: str, attempt: int) -> FinalCost | None:
        """The attempt's final cost, or ``None`` while it has none."""
        ...

    def history(self, execution_id: str) -> Sequence[Transition]:
        """All transitions in the order they were stored.

        Raises ``ExecutionNotFoundError`` if the execution does not exist.
        """
        ...

    def append_evidence(
        self,
        record: EvidenceRecord,
        *,
        fence: Fence | None = None,
        context: EventContext | None = None,
    ) -> None:
        """Append a verification evidence record (ADR-0010, ADR-0018).

        ``context`` (pass and actor) is for its ``evidence.recorded`` event,
        and must belong to ``fence``.

        Raises ``ExecutionNotFoundError`` if the execution does not exist.
        """
        ...

    def evidence(self, execution_id: str) -> Sequence[EvidenceRecord]:
        """All evidence records of an execution, in the order they were appended.

        Raises ``ExecutionNotFoundError`` if the execution does not exist.
        """
        ...

    # -- fencing, journal and ledger (ADR-0020) -------------------------------

    def claim_instance(self, instance_id: str, *, now: datetime) -> Fence:
        """Take ownership: return a fence whose epoch exceeds every earlier one.

        Call only while holding the instance lock. Every fence handed out
        before is superseded at once. The first claim also starts event
        coverage (the migration baseline, ADR-0024 §8); every claim records
        ``ownership.acquired``. All of it is one transaction.
        """
        ...

    def fence(self) -> Fence | None:
        """The current owner's fence, or ``None`` if no coordinator ever claimed."""
        ...

    def commit(self, fence: Fence, changes: Commit, *, context: EventContext | None = None) -> None:
        """Apply ``changes`` atomically if ``fence`` is current (see :func:`check_commit`).

        ``context`` supplies what the rows do not hold (pass, reasons,
        durations); it must belong to ``fence``. Without one, the events carry
        the fence's owner and the commit's own time.
        """
        ...

    def events(
        self,
        *,
        after_seq: int = 0,
        limit: int | None = None,
        execution_id: str | None = None,
        types: Collection[EventType] | None = None,
        instance_scoped: bool = False,
    ) -> Sequence[Event]:
        """Stored events with ``seq`` greater than ``after_seq``, in ``seq`` order;
        only ``execution_id``'s when given; only of ``types`` when given; only
        those naming no execution when ``instance_scoped`` (ADR-0045). ``limit``
        caps how many are returned: ``0`` returns none, and a negative limit is
        a ``ValueError``, on every store. Filtering
        happens before decoding: a narrow read decodes only what it returns. The
        hash chain is verified over the whole log, never through a filter."""
        ...

    def operation(self, key: str) -> Operation | None: ...

    def operations(self, execution_id: str) -> Sequence[Operation]:
        """The journal of one execution, oldest first."""
        ...

    def unfinished_operations(self) -> Sequence[Operation]:
        """Every operation still ``INTENDED`` or ``AMBIGUOUS``, oldest first."""
        ...

    def instance_operations(self) -> Sequence[Operation]:
        """Every instance-scoped operation (no execution, ADR-0026 §5), oldest first."""
        ...

    def resource(self, key: str) -> Resource | None: ...

    def resources(
        self,
        *,
        execution_id: str | None = None,
        statuses: Collection[ResourceStatus] | None = None,
    ) -> Sequence[Resource]:
        """Ledger entries, optionally filtered, oldest first."""
        ...


def check_create(execution: Execution, transition: Transition) -> None:
    """Validate arguments to :meth:`ExecutionStore.create`. Raises ``ValueError``."""
    if execution.version != 1:
        raise ValueError("a new execution must have version 1")
    if transition.from_state is not None:
        raise ValueError("the creation transition must have from_state=None")
    _check_matches(execution, transition)


def check_apply(updated: Execution, transition: Transition) -> None:
    """Validate arguments to :meth:`ExecutionStore.apply`. Raises ``ValueError``."""
    if updated.version < 2:
        raise ValueError("an updated execution must have version >= 2")
    if transition.from_state is None:
        raise ValueError("an update transition must have a from_state")
    _check_matches(updated, transition)


def _check_matches(execution: Execution, transition: Transition) -> None:
    if transition.execution_id != execution.id:
        raise ValueError("transition belongs to a different execution")
    if transition.to_state is not execution.state:
        raise ValueError("transition target does not match the execution state")
    if transition.at != execution.updated_at:
        raise ValueError("transition time must equal the execution's updated_at")


# -- the commit rules, shared by every adapter -------------------------------------------


def check_fence(current: Fence | None, given: Fence | None) -> None:
    """Raise ``FencingError`` unless ``given`` may write to a store owned by ``current``."""
    if current is None:
        if given is not None:
            raise FencingError("the store has no owner; claim it before writing with a fence")
        return
    if given != current:
        raise FencingError(
            "this coordinator's ownership was superseded or never held; "
            "it must perform no further side effects"
        )


def check_admissions(changes: Commit, latest_update: datetime | None) -> None:
    """ADR-0028 §3, enforced where it is atomic: a commit that admits new work
    (creates an execution, or starts an attempt by entering PROVISIONING) must not
    be timed before the latest update already persisted. A clock that stepped
    back therefore delays new work; it never lets any start. Recovery, which
    never enters PROVISIONING, is unaffected."""
    if latest_update is None:
        return
    admissions = [t for _, t in changes.created] + [
        t for _, t in changes.applied if t.to_state is ExecutionState.PROVISIONING
    ]
    for transition in admissions:
        if transition.at < latest_update:
            raise ClockBehindError(
                f"execution {transition.execution_id}: {transition.at.isoformat()} is before "
                f"the latest persisted update {latest_update.isoformat()}"
            )


_ADMITTING = frozenset({ExecutionState.CLAIMED, ExecutionState.PROVISIONING})


def check_budget(
    changes: Commit,
    *,
    suspension: Suspension | None,
    totals: Callable[[datetime], BudgetTotals],
    execution: Callable[[str], Execution | None],
) -> None:
    """ADR-0029 §2 and §3, enforced where it is atomic.

    * A suspension in force refuses every commit that admits new work: one that
      creates a live execution, claims one or starts an attempt
      (``SuspendedError``). A commit may set a suspension only if none is in
      force, and clear one only if one is.
    * A reservation is written only with the transition that starts its
      attempt, at the same time, for that attempt.
    * With ``changes.budget`` given, every attempt the commit starts carries a
      reservation of exactly ``reserve_micros``. The day's and the month's
      totals, with everything the commit charges, stay within the allowances,
      or the commit is refused (``BudgetExhaustedError``). Exactly at the limit
      is allowed.
    * A reservation without ``changes.budget`` is refused.
    """
    _check_suspension(changes, suspension)
    _check_charges(changes, execution)
    if changes.budget is None:
        if any(c.kind is ChargeKind.RESERVATION for c in changes.charges):
            raise LedgerIntegrityError("a reservation needs the allowances it is admitted against")
        return
    _check_reservations(changes, changes.budget.reserve_micros)
    _check_allowances(changes.charges, changes.budget, totals)


def _check_suspension(changes: Commit, suspension: Suspension | None) -> None:
    """Sets and clears the suspension; while one is in force, refuses commits that admit work."""
    if changes.suspend is not None and suspension is not None:
        raise LedgerIntegrityError("a suspension is already in force")
    if changes.resume is not None and suspension is None:
        raise LedgerIntegrityError("there is no suspension to resume")
    in_force = changes.suspend or (None if changes.resume is not None else suspension)
    admitting = [t for e, t in changes.created if not e.state.is_terminal] + [
        t for _, t in changes.applied if t.to_state in _ADMITTING
    ]
    if in_force is not None and admitting:
        raise SuspendedError(
            f"new work is suspended ({in_force.reason.value})", reason=in_force.reason.value
        )


def _starts(changes: Commit) -> dict[tuple[str, int], Transition]:
    """The transitions that start an attempt, by execution id and attempt."""
    return {
        (e.id, e.attempt): t
        for e, t in changes.applied
        if t.to_state is ExecutionState.PROVISIONING
    }


def _check_charges(changes: Commit, execution: Callable[[str], Execution | None]) -> None:
    created = {e.id: e for e, _ in changes.created}
    applied = {e.id: e for e, _ in changes.applied}
    starts = _starts(changes)
    for charge in changes.charges:
        owner = applied.get(charge.execution_id) or created.get(charge.execution_id)
        owner = owner or execution(charge.execution_id)
        _check_charge(charge, owner, starts)


def _check_charge(
    charge: Charge, owner: Execution | None, starts: Mapping[tuple[str, int], Transition]
) -> None:
    """A charge belongs to an execution that exists, at its current attempt; a reservation
    is written with the transition that starts that attempt."""
    if owner is None:
        raise ExecutionNotFoundError(charge.execution_id)
    if charge.attempt != owner.attempt:
        raise LedgerIntegrityError(
            f"a charge for attempt {charge.attempt} of {owner.id}, at attempt {owner.attempt}"
        )
    if charge.kind is ChargeKind.RESERVATION:
        start = starts.get((charge.execution_id, charge.attempt))
        if start is None or start.at != charge.at:
            raise LedgerIntegrityError(
                "a reservation is written with the transition that starts its attempt"
            )


def _check_reservations(changes: Commit, reserve_micros: int) -> None:
    """Every attempt the commit starts carries a reservation of exactly ``reserve_micros``."""
    reservations = {
        (c.execution_id, c.attempt): c for c in changes.charges if c.kind is ChargeKind.RESERVATION
    }
    for key in _starts(changes):
        reservation = reservations.get(key)
        if reservation is None or reservation.amount_micros != reserve_micros:
            raise LedgerIntegrityError(
                f"attempt {key[1]} of {key[0]} starts without its reservation"
            )


def _check_allowances(
    charges: Sequence[Charge],
    limits: BudgetLimits,
    totals: Callable[[datetime], BudgetTotals],
) -> None:
    """Adds up the day and the month, with the commit's charges, and refuses a reservation
    that goes over either allowance."""
    added_day: dict[str, int] = {}
    added_month: dict[str, int] = {}
    for charge in charges:
        day, month = utc_day(charge.at), utc_month(charge.at)
        stored = totals(charge.at)
        current = BudgetTotals(
            stored.day_micros + added_day.get(day, 0),
            stored.month_micros + added_month.get(month, 0),
        )
        if charge.kind is ChargeKind.RESERVATION:
            over = exhausted(limits, current, charge.amount_micros)
            if over is not None:
                raise BudgetExhaustedError(
                    f"attempt {charge.attempt} of {charge.execution_id} would exceed the "
                    f"{'daily' if over.value == 'budget-daily' else 'monthly'} allowance",
                    reason=over.value,
                )
        added_day[day] = added_day.get(day, 0) + charge.amount_micros
        added_month[month] = added_month.get(month, 0) + charge.amount_micros


TRIAL_LIMIT = "trial-limit"


def _refuse(why: str) -> NoReturn:
    raise SuspendedError(f"outside the trial authorization: {why}", reason=TRIAL_LIMIT)


def check_trial(
    changes: Commit,
    *,
    trial: Callable[[int], TrialRecord | None],
    gates: Callable[[], Sequence[GateRecord]],
    created_since: Callable[[datetime], int],
    charged_since: Callable[[datetime], int],
) -> None:
    """ADR-0041 §5, enforced where it is atomic: a commit carrying a trial cap
    admits work only within that trial. Refused with ``SuspendedError``
    (``trial-limit``); nothing is written.

    * The trial exists, is unrevoked, and has exactly the cap's terms.
    * Every admission (an execution created, claimed, or an attempt started)
      happens inside the trial's window.
    * Executions created since the trial started, with this commit's, stay
      within ``max_executions``.
    * Money charged since the trial started, with this commit's charges, stays
      within ``max_spend_micros``. An attempt that has a final cost counts with the
      higher of its charges and that cost.
    * A Gate 2 rehearsal still has its Gate 1 record (ADR-0046 §1). Writing one
      without it is refused here too, with ``LedgerIntegrityError``."""
    _check_gate_evidence(changes, gates)
    cap = changes.trial
    if cap is None:
        return
    _check_trial_record(cap, trial(cap.trial_seq), gates)
    _check_trial_limits(changes, cap, created_since, charged_since)


def _check_gate_evidence(changes: Commit, gates: Callable[[], Sequence[GateRecord]]) -> None:
    """Gate evidence that the commit writes is refused without its predecessor on record.
    This runs before the trial cap is looked at."""
    if isinstance(changes.gate, GateRecorded):  # ADR-0050 §1
        missing = gate1_blocker(changes.gate.evidence, gates())
        if missing is not None:
            raise LedgerIntegrityError(missing)
    if isinstance(changes.gate, TrialAuthorized):
        blocker = rehearsal_blocker(changes.gate.terms, gates())
        if blocker is not None:
            raise LedgerIntegrityError(blocker)


def _check_trial_record(
    cap: TrialCap, record: TrialRecord | None, gates: Callable[[], Sequence[GateRecord]]
) -> None:
    """The trial exists, is unrevoked, is the one the cap names, and has its Gate 1 record."""
    if record is None or record.revoked_at is not None or not cap.matches(record):
        _refuse(f"trial {cap.trial_seq} is revoked, missing or not the one authorized")
    if (blocker := rehearsal_blocker(record.terms, gates())) is not None:
        _refuse(blocker)


def _check_trial_limits(
    changes: Commit,
    cap: TrialCap,
    created_since: Callable[[datetime], int],
    charged_since: Callable[[datetime], int],
) -> None:
    """The window, the number of executions and the money, all within the trial."""
    created = [t for e, t in changes.created if not e.state.is_terminal]
    admitting = created + [t for _, t in changes.applied if t.to_state in _ADMITTING]
    for transition in admitting:
        if not cap.since <= transition.at < cap.expires_at:
            _refuse(f"{transition.execution_id} is admitted outside the trial's window")
    if created and created_since(cap.since) + len(created) > cap.max_executions:
        _refuse(f"the trial's {cap.max_executions} execution(s) are used up")
    added = sum(c.amount_micros for c in changes.charges)
    if added and charged_since(cap.since) + added > cap.max_spend_micros:
        _refuse("the trial's spending cap would be exceeded")


def check_final_costs(
    changes: Commit,
    *,
    reserved: Callable[[str, int], bool],
    final_cost: Callable[[str, int], FinalCost | None],
) -> None:
    """ADR-0029 amendment (2026-12-31): an attempt's final cost is written once.
    Refused with ``LedgerIntegrityError``, and nothing is written, when it names
    an attempt with no stored reservation, or one that already has a final cost."""
    for cost in changes.final_costs:
        if not reserved(cost.execution_id, cost.attempt):
            raise LedgerIntegrityError(
                f"{cost.execution_id} attempt {cost.attempt} has no reservation to settle"
            )
        if final_cost(cost.execution_id, cost.attempt) is not None:
            raise LedgerIntegrityError(
                f"{cost.execution_id} attempt {cost.attempt} already has a final cost"
            )


def check_commit(
    fence: Fence,
    changes: Commit,
    *,
    execution: Callable[[str], Execution | None],
    operation: Callable[[str], Operation | None],
    resource: Callable[[str], Resource | None],
    latest_update: datetime | None,
    suspension: Suspension | None,
    totals: Callable[[datetime], BudgetTotals],
) -> None:
    """Validate a commit against the stored records (looked up through the callables).

    Call inside the adapter's transaction, after :func:`check_fence`, with
    ``latest_update`` read in that same transaction. Raises
    ``ConcurrencyConflictError`` for stale versions, ``LedgerIntegrityError``
    for anything inconsistent, ``ClockBehindError`` for new work admitted at a
    time before ``latest_update`` (ADR-0028 §3), ``SuspendedError`` or
    ``BudgetExhaustedError`` for new work it may not admit (ADR-0029, see
    :func:`check_budget`), ``ValueError`` for malformed input.
    """
    check_admissions(changes, latest_update)
    check_budget(changes, suspension=suspension, totals=totals, execution=execution)
    created = {e.id: e for e, _ in changes.created}
    applied = {e.id: e for e, _ in changes.applied}
    for e, t in changes.created:
        check_create(e, t)
    for e, t in changes.applied:
        check_apply(e, t)

    def current_execution(execution_id: str) -> Execution:
        found = applied.get(execution_id) or created.get(execution_id) or execution(execution_id)
        if found is None:
            raise ExecutionNotFoundError(execution_id)
        return found

    final_ops = _check_operations(changes, fence, operation, current_execution)
    _check_resources(changes, resource, current_execution)
    _check_expected(changes, current_execution)
    _check_candidates(changes, execution, operation, final_ops)


def _check_operations(
    changes: Commit,
    fence: Fence,
    operation: Callable[[str], Operation | None],
    current: Callable[[str], Execution],
) -> dict[str, Operation]:
    """Check each operation of the commit; return them by key as they will be stored."""
    final_ops: dict[str, Operation] = {}
    for new in changes.operations:
        _check_operation_owner(new, fence, current)
        _check_operation_change(new, operation(new.key))
        final_ops[new.key] = new
    return final_ops


def _check_operation_owner(
    new: Operation, fence: Fence, current: Callable[[str], Execution]
) -> None:
    if new.epoch != fence.epoch:
        raise LedgerIntegrityError(f"operation {new.key} carries another epoch")
    if new.execution_id is None:
        # Instance-scoped (ADR-0026 §5): ``Operation`` admits it only for the
        # closed set of kinds; its key carries this instance.
        if not new.kind.instance_scoped or not new.key.startswith(
            f"{new.kind.value}:{fence.instance_id}:1:"
        ):
            raise LedgerIntegrityError(f"operation {new.key} names no execution")
    else:
        owner = current(new.execution_id)
        if new.attempt != owner.attempt:
            raise LedgerIntegrityError(
                f"operation {new.key} is for attempt {new.attempt}, "
                f"but {owner.id} is at attempt {owner.attempt}"
            )


def _check_operation_change(new: Operation, stored: Operation | None) -> None:
    if new.version == 1:
        if stored is not None:
            raise ConcurrencyConflictError(f"operation {new.key} already exists")
        if new.status is not OperationStatus.INTENDED:
            raise LedgerIntegrityError(f"operation {new.key} must start as intended")
    else:
        _check_operation_update(stored, new)


def _check_resources(
    changes: Commit,
    resource: Callable[[str], Resource | None],
    current: Callable[[str], Execution],
) -> None:
    for new_resource in changes.resources:
        owner = current(new_resource.execution_id)
        _check_resource_change(new_resource, owner, resource(new_resource.key))


def _check_resource_change(new: Resource, owner: Execution, stored: Resource | None) -> None:
    if new.version == 1:
        if stored is not None:
            raise ConcurrencyConflictError(f"resource {new.key} already exists")
        if new.status is not ResourceStatus.INTENDED:
            raise LedgerIntegrityError(f"resource {new.key} must start as intended")
        if new.attempt != owner.attempt:
            raise LedgerIntegrityError(f"resource {new.key} is for another attempt")
    else:
        _check_resource_update(stored, new)


def _check_expected(changes: Commit, current: Callable[[str], Execution]) -> None:
    for execution_id, version in changes.expected:
        if current(execution_id).version != version:
            raise ConcurrencyConflictError(
                f"execution {execution_id} is no longer at version {version}; "
                "this worker's view is stale"
            )


def _check_candidates(
    changes: Commit,
    execution: Callable[[str], Execution | None],
    operation: Callable[[str], Operation | None],
    final_ops: dict[str, Operation],
) -> None:
    # A candidate exists only together with the freeze that produced it, on
    # every path into the store: never on a new execution, and never changed
    # (or re-based) by any transition without a matching successful freeze.
    for e, _ in changes.created:
        if e.candidate_revision is not None:
            raise LedgerIntegrityError(f"new execution {e.id} cannot already carry a candidate")
    for e, _ in changes.applied:
        before = execution(e.id)
        if e.candidate_revision is not None and (
            before is None
            or (before.candidate_revision, before.base_revision)
            != (e.candidate_revision, e.base_revision)
        ):
            _check_frozen(e, final_ops, operation)


def _check_operation_update(stored: Operation | None, new: Operation) -> None:
    if stored is None:
        raise ConcurrencyConflictError(f"operation {new.key} does not exist")
    if stored.version != new.version - 1:
        raise ConcurrencyConflictError(
            f"operation {new.key} is at version {stored.version}, update expected {new.version - 1}"
        )
    if (stored.kind, stored.execution_id, stored.attempt, stored.created_at, stored.intent) != (
        new.kind,
        new.execution_id,
        new.attempt,
        new.created_at,
        new.intent,
    ):
        raise LedgerIntegrityError(f"operation {new.key}: kind, owner and intent are immutable")
    if not stored.status.can_become(new.status):
        raise LedgerIntegrityError(
            f"operation {new.key} cannot move from {stored.status.value} to {new.status.value}"
        )


def _check_resource_update(stored: Resource | None, new: Resource) -> None:
    if stored is None:
        raise ConcurrencyConflictError(f"resource {new.key} does not exist")
    if stored.version != new.version - 1:
        raise ConcurrencyConflictError(
            f"resource {new.key} is at version {stored.version}, update expected {new.version - 1}"
        )
    if (stored.owner_token, stored.created_at) != (new.owner_token, new.created_at):
        raise LedgerIntegrityError(f"resource {new.key}: owner and creation are immutable")
    try:
        stored.moved(new.status, now=new.updated_at, identity=new.identity)
    except ValueError as error:
        raise LedgerIntegrityError(f"resource {new.key}: {error}") from None
    if stored.identity is not None and new.identity != stored.identity:
        raise LedgerIntegrityError(f"resource {new.key}: its identity never changes")


def _check_frozen(
    execution: Execution,
    in_commit: dict[str, Operation],
    stored: Callable[[str], Operation | None],
) -> None:
    """A candidate is recorded only with the freeze that produced it (ADR-0020)."""
    prefix = f"{OperationKind.FREEZE_CANDIDATE.value}:{execution.id}:{execution.attempt}"
    freeze = in_commit.get(prefix) or stored(prefix)
    if (
        freeze is None
        or freeze.status is not OperationStatus.SUCCEEDED
        or freeze.result.get("revision") != execution.candidate_revision
        or freeze.result.get("base_revision") != execution.base_revision
        or not freeze.result.get("changed_paths_digest", "").startswith("sha256:")
    ):
        raise LedgerIntegrityError(
            f"{execution.id}: candidate {execution.candidate_revision} has no matching "
            "successful freeze in the journal"
        )

# SPDX-License-Identifier: Apache-2.0
"""Drives one execution, from wherever it is, to a terminal or blocked state.

ADR-0021 defines the steps; ADR-0022 makes them recoverable. A worker holds
the execution's lease and decides **every** step from durable state only:
the execution, the journal of its operations, the resource ledger, its
evidence, and trusted observations (the runtime, the branch head, the
coordinator's own repository). Nothing a step needs is kept in memory
between steps. A fresh run and a run after any number of crashes therefore
follow the same code, and repeating a step is safe by construction:

* an operation that already succeeded is never performed again;
* one left unfinished by a crash is first settled from an observation
  (``Effects.settle_*``);
* the frozen candidate is always reloaded from the coordinator's repository
  and checked against the freeze's revision, base and changed-paths digest.

Failure classes (ADR-0021):

* **transient** (``TransientError``), *before a candidate exists*: a new
  attempt while attempts remain (at most 3). A crash before or during the
  agent run abandons the attempt the same way;
* **late-stage**, *after freezing*: the same frozen candidate is verified or
  pushed again (at most 3 tries), then blocked. **The agent never runs again
  once a candidate is frozen**, which is enforced here and in ``Effects``;
* **deterministic, security or policy**: FAILED, never retried;
* **blocked**: needs a human; ownership lost (``FencingError``): propagated.
"""

from __future__ import annotations

import enum
import logging
import secrets
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import NoReturn

from ilmar.core import blocked, tracker
from ilmar.core.cancel_inbox import CancelRequest
from ilmar.core.cancel_watcher import SUSPENSION_CHECK_FAILED, WATCH_INTERVAL_SECONDS, Watcher
from ilmar.core.cancellation import Cancellations, cancel_requests, cancellation_accepted
from ilmar.core.clock import not_before
from ilmar.core.components import Components
from ilmar.core.corrections import Correction, corrected_run, correction_of, correction_text
from ilmar.core.effects import (
    ABANDONED,
    NEVER_TRANSIENT,
    ClaimChangedError,
    DeterministicError,
    Effects,
    TransientError,
    claim_from_intent,
    parse_identity,
)
from ilmar.core.event_context import failure_code
from ilmar.core.naming import branch_name, container_name
from ilmar.core.ownership import ExecutionLease, ExecutionLeases
from ilmar.core.process_stop import ProcessStop
from ilmar.core.quarantine import unresolved
from ilmar.core.safe_fs import directory_identity
from ilmar.core.standards import standards
from ilmar.core.state_machine import ExecutionStateMachine, RetryBackoff, attempt_wait_reason
from ilmar.domain.agent import AgentOutcome, AgentRequest, AgentResult
from ilmar.domain.budget import (
    BudgetLimits,
    Charge,
    ChargeKind,
    FinalCost,
    ModelSpend,
    Suspension,
    SuspensionReason,
)
from ilmar.domain.changes import CandidateRevision, ChangeRequestSpec
from ilmar.domain.errors import (
    AmbiguousOperationError,
    BudgetExhaustedError,
    CandidateRejectedError,
    ClockBehindError,
    ConcurrencyConflictError,
    ContainmentError,
    LeaseConflictError,
    LedgerIntegrityError,
    NonFastForwardError,
    OwnershipConflictError,
    PolicyViolationError,
    ProviderError,
    SuspendedError,
)
from ilmar.domain.events import (
    COORDINATOR,
    Event,
    EventContext,
    EventType,
    reason_for_claim,
    reason_for_error,
)
from ilmar.domain.execution import Execution, ExecutionState
from ilmar.domain.ledger import (
    Commit,
    Operation,
    OperationKind,
    OperationStatus,
    Resource,
    ResourceKind,
    ResourceStatus,
    operation_key,
    resource_key,
)
from ilmar.domain.safety_controls import touched
from ilmar.domain.tasks import ClaimOutcome, HeldClaim, Standing, Task
from ilmar.domain.verification import EvidenceRecord, Verdict
from ilmar.domain.workspace import NetworkPolicy, ResourceOwner
from ilmar.ports.execution_store import ExecutionStore

_LOG = logging.getLogger(__name__)
S = ExecutionState
K = OperationKind
ST = OperationStatus
R = ResourceStatus
MAX_ATTEMPTS = 3
LATE_TRIES = 3
"""Verification runs, pushes or deletions of one frozen candidate within an attempt."""
REVIEW_LABEL = "ilmar:needs-human-review"
_NEVER_TRANSIENT_NAMES = frozenset(c.__name__ for c in NEVER_TRANSIENT)
_NEVER_TRANSIENT_CODES = {c.__name__: reason_for_error(c) for c in NEVER_TRANSIENT}
_DETERMINISTIC = (
    CandidateRejectedError,
    LeaseConflictError,
    NonFastForwardError,
    OwnershipConflictError,
    PolicyViolationError,
)
CANCEL_TRIES = 3
"""How often one pass tries a pending cancellation's ending before it reports BLOCKED."""
CANCEL_STEP = "cancelled"
"""The step of the note and the claim release that end a cancellation (ADR-0025 §3)."""
_UNFINISHED = (ST.INTENDED, ST.AMBIGUOUS)
_LIVE = (R.INTENDED, R.ACTIVE, R.RELEASING)


class Outcome(enum.Enum):
    PUBLISHED = "published"
    """Execution complete: the verified candidate is published as a change request."""
    FAILED = "failed"
    CANCELLED = "cancelled"
    BLOCKED = "blocked"
    """Needs a human: an unsettleable effect, a quarantine, an inconsistent ledger."""
    WAITING = "waiting"
    """Waiting to retry: the backoff has not ended yet (ADR-0028, #13). A later
    pass starts the next attempt; nothing is wrong."""
    SUSPENDED = "suspended"
    """No new work may start: a suspension is in force, or the store refused the
    attempt's reservation (ADR-0029 §3). Nothing was written for the attempt."""


@dataclass(frozen=True, slots=True)
class WorkerResult:
    execution_id: str
    outcome: Outcome
    detail: str = ""
    code: str | None = None
    """The stable reason code (ADR-0024 §4) of a failure, cancellation or block,
    when one is recorded; ``detail`` keeps the human-readable text."""

    def line(self) -> str:
        """``e1: failed [agent-failed] the agent failed: …``"""
        code = f"[{self.code}] " if self.code else ""
        return f"{self.execution_id}: {self.outcome.value} {code}{self.detail}".strip()


OUTAGE_LIMIT = 2
"""Agent runs in a row that meet a provider outage before new work is suspended
(#193): fewer than an execution's default attempts, so an outage does not use them up."""


class _DeterministicError(Exception):  # internal control flow, never escapes
    def __init__(self, reason: str, *, code: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.code = code


class _CancelledError(Exception):  # internal control flow, never escapes
    """A cancellation is accepted for this execution: end it at this safe point."""


class _BlockedError(Exception):  # internal control flow, never escapes
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _WaitingError(Exception):  # internal control flow, never escapes
    """The execution waits to retry and is not due yet: end this run, change nothing."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


_DRIVE_ERRORS = (
    TransientError,
    _DeterministicError,
    DeterministicError,
    _BlockedError,
    _WaitingError,
    ClockBehindError,
    BudgetExhaustedError,
    SuspendedError,
    *_DETERMINISTIC,
    ContainmentError,
    AmbiguousOperationError,
    LedgerIntegrityError,
    ConcurrencyConflictError,
    ProviderError,
    OSError,
)
"""The errors that end one pass of the loop in ``_drive``; any other error is not caught there."""


class ExecutionWorker:
    def __init__(
        self,
        *,
        components: Components,
        effects: Effects,
        leases: ExecutionLeases,
        machine: ExecutionStateMachine,
        clock: Callable[[], datetime],
        agent_timeout_seconds: float,
        retry_backoff: RetryBackoff,
        stall_timeout_seconds: float | None = None,
        budget: BudgetLimits | None = None,
        kill_switch: Callable[[], bool] = lambda: False,
        new_token: Callable[[], str] = lambda: secrets.token_hex(16),
        watch_interval_seconds: float = WATCH_INTERVAL_SECONDS,
    ) -> None:
        if machine.max_attempts > MAX_ATTEMPTS:
            raise ValueError(f"at most {MAX_ATTEMPTS} attempts per execution (ADR-0021)")
        self.components = components
        self.effects = effects
        self.leases = leases
        self.machine = machine
        self.clock = clock
        self.agent_timeout = agent_timeout_seconds
        self.retry_backoff = retry_backoff
        self.stall_timeout = stall_timeout_seconds
        self.budget = budget
        self.kill_switch = kill_switch
        self.process_stop = ProcessStop()
        """Heard while an agent runs: a stopped Ilmar leaves no agent behind (#238)."""
        self.new_token = new_token
        self.watch_interval = watch_interval_seconds
        self.cancellations = Cancellations(
            store=components.execution_store, journal=effects.journal, layout=components.layout
        )

    def run(self, execution_id: str, task: Task | None) -> WorkerResult:
        """Drive ``execution_id``; ``task`` is the tracker's view, ``None`` if it vanished."""
        with self.leases.acquire(execution_id) as lease:
            return _Run(self, lease, execution_id, task).drive()

    def stranded_requests(self) -> tuple[str, ...]:
        """Execution ids with an entry left in the request inbox."""
        return self.cancellations.pending()

    def apply_stranded(self, execution_id: str) -> tuple[str, ...]:
        """Record and clean up a request left for a **terminal** execution (ADR-0025
        §3: ``already-terminal``), under its lease and the instance fence. Nothing
        else is done to the execution. Returns what was moved aside."""
        with self.leases.acquire(execution_id) as lease:
            execution = self.components.execution_store.get(execution_id)
            if execution is None or not execution.state.is_terminal:
                return ()  # unknown, or a live execution: its own worker applies it
            applied = self.cancellations.apply(execution, lease)
            for report in applied.reports:
                _LOG.warning("%s", report)
            return applied.reports


def failed_release(store: ExecutionStore, execution: Execution) -> Operation | None:
    """The claim release of an ordinary failure, once it was begun."""
    return store.operation(operation_key(K.RELEASE_TASK, execution.id, execution.attempt, "failed"))


def needs_attention(store: ExecutionStore, execution: Execution) -> bool:
    """Whether a terminal execution still has work: unsettled operations or live sandboxes."""
    if any(o.status in _UNFINISHED for o in store.operations(execution.id)):
        return True
    rows = store.resources(execution_id=execution.id, statuses=set(_LIVE))
    if any(r.kind is ResourceKind.CONTAINER for r in rows):
        return True
    if execution.state is S.SUCCEEDED:  # its final workspace must be gone
        return any(
            r.attempt == execution.attempt and r.kind is ResourceKind.WORKSPACE for r in rows
        )
    if execution.state is S.FAILED:
        return _failed_needs_attention(store, execution)
    if execution.state is S.CANCELLED and cancellation_accepted(store, execution.id):
        # Cancelled on request: a claim it held must be released (ADR-0025 §5).
        return (
            held_claim(store, execution.id)
            and store.operation(
                operation_key(K.RELEASE_TASK, execution.id, execution.attempt, CANCEL_STEP)
            )
            is None
        )
    return False


def _failed_needs_attention(store: ExecutionStore, execution: Execution) -> bool:
    """Whether a FAILED execution still has its claim to release or its note to post."""
    if failed_release(store, execution) is not None:
        # Only an ordinary failure takes this release, never a blocked one (``finish``),
        # so its history is not read again on every later pass (#147).
        return False
    if blocked.failed_for_protected_path(store, execution) and blocked.resolution(store, execution):
        # A maintainer resolved it (ADR-0031 §3): its claim release must succeed.
        return not blocked.release_settled(store, execution)
    if blocked_for_maintainer(store, execution):
        # ADR-0031 §3: the claim is kept; only the note remains to be posted.
        return store.operation(operation_key(K.POST_UPDATE, execution.id, execution.attempt,
                                             BLOCKED_STEP)) is None  # fmt: skip
    return True  # its claim must be released


BLOCKED_STEP = "blocked"


def blocked_for_maintainer(store: ExecutionStore, execution: Execution) -> bool:
    """A FAILED execution whose candidate touched a safety control (ADR-0031 §3),
    not yet resolved by a maintainer: its task keeps Ilmar's claim and is never
    retried, picked or published."""
    return blocked.failed_for_protected_path(store, execution) and (
        blocked.resolution(store, execution) is None
    )


def held_claim(store: ExecutionStore, execution_id: str) -> bool:
    """Whether this execution claimed its task on the tracker."""
    return any(
        o.kind is K.CLAIM_TASK
        and o.status is ST.SUCCEEDED
        and o.result.get("outcome") == ClaimOutcome.CLAIMED.value
        for o in store.operations(execution_id)
    )


def recorded_never_transient(operation: Operation | None) -> str | None:
    """The never-transient error class an operation recorded, if any.

    The journal records such failures as ``FAILED`` with the class as the
    note (older records: ``AMBIGUOUS``). Recovery must end the execution
    for these, exactly as the uninterrupted path does, and never abandon
    and retry them (ADR-0021, ADR-0022).
    """
    if operation is None or operation.status not in (ST.FAILED, ST.AMBIGUOUS):
        return None
    return operation.note if operation.note in _NEVER_TRANSIENT_NAMES else None


def final_cost_micros(ran: bool, spend: ModelSpend, uncertain: str | None, reserved: int) -> int:
    """What an attempt finally counts as, once its spend is settled (ADR-0029
    amendment of 2026-12-31): nothing if its agent never ran; what the gateway
    charged if the record is complete; otherwise the reservation, or what is
    charged plus what is unsettled if that is higher."""
    if not ran:
        return 0
    if uncertain is None:
        return spend.charged_micros
    return max(reserved, spend.charged_micros + spend.unsettled_micros)


def ended_attempt_cost(ran: bool, gateway: bool, reserved: int) -> int | None:
    """The final cost of an attempt that ends unsettled by any gateway (ADR-0029
    amendment of 2026-12-31): nothing if its agent never ran; the reservation if
    there is no gateway; ``None`` behind a gateway, where only the settlement of
    its spend writes the cost (see :func:`final_cost_micros`)."""
    if not ran:
        return 0
    return None if gateway else reserved


class _Run:
    """One worker run. Holds no state a step depends on: everything is re-read."""

    def __init__(
        self, worker: ExecutionWorker, lease: ExecutionLease, execution_id: str, task: Task | None
    ) -> None:
        self.w = worker
        self.lease = lease
        self.id = execution_id
        self.task = task
        self.cancel_failures = 0
        self.read_at_pass_start = False
        self.notices: list[str] = []
        """Inbox entries moved aside during this run, for the operator (ADR-0025 §1a)."""
        self.watch_failure: str | None = None
        """Set when the watcher stopped the agent because its suspension check
        failed; the ``suspension-check-failed`` suspension is then written."""

    # -- durable state --------------------------------------------------------------

    @property
    def store(self) -> ExecutionStore:
        return self.w.components.execution_store

    def current(self) -> Execution:
        found = self.store.get(self.id)
        if found is None:
            raise LedgerIntegrityError(f"execution {self.id} vanished")
        return found

    def op(self, execution: Execution, kind: OperationKind, step: str = "") -> Operation | None:
        return self.store.operation(operation_key(kind, self.id, execution.attempt, step))

    def ops(self, execution: Execution, kind: OperationKind) -> list[Operation]:
        return [
            o
            for o in self.store.operations(self.id)
            if o.kind is kind and o.attempt == execution.attempt
        ]

    def row(self, execution: Execution, kind: ResourceKind, name: str) -> Resource | None:
        return self.store.resource(resource_key(kind, self.id, execution.attempt, name))

    def owner(self, execution: Execution) -> ResourceOwner:
        """The attempt's owner, from the ledger: its token is on the attempt directory row."""
        top = self.row(
            execution,
            ResourceKind.WORKSPACE,
            str(self.w.components.layout.attempt_dir(self.id, execution.attempt)),
        )
        if top is None:
            raise LedgerIntegrityError(f"{self.id}: attempt {execution.attempt} has no owner token")
        return ResourceOwner(
            self.w.components.instance_id, self.id, execution.attempt, top.owner_token
        )

    def require_task(self) -> Task:
        if self.task is None:
            raise _BlockedError("the task no longer exists on the tracker")
        return self.task

    def move(
        self, target: ExecutionState, reason: str, *, code: str | None = None, **values: str
    ) -> Execution:
        changes = self.transition_to(target, reason, code=code, **values)
        self.w.effects.journal.record(changes, lease=self.lease, execution_id=self.id)
        ((updated, _),) = changes.applied
        return updated

    def transition_to(
        self, target: ExecutionState, reason: str, *, code: str | None = None, **values: str
    ) -> Commit:
        """``code`` is the stable reason code of a failure, cancellation or retry.

        Entering RETRY_WAIT records when the next attempt may start: the
        backoff after this attempt, from the same ``now`` as the transition."""
        current = self.current()
        if target is S.PROVISIONING and self.w.kill_switch():
            self.suspend_for_kill_switch()  # ADR-0029 §4: before each container start
        if target is S.PROVISIONING and self.w.process_stop.is_set():
            raise _WaitingError("Ilmar is stopping")  # nothing written
        # Starting an attempt admits new work: its time is the clock's own, never
        # raised to the execution's last update, so the store can refuse it if the
        # clock stepped back (ADR-0028 §3). Every other move keeps time monotonic.
        now = (
            self.w.clock()
            if target is S.PROVISIONING
            else not_before(self.w.clock(), current.updated_at)
        )
        retry_at = (
            self.w.retry_backoff.not_before(now, current.attempt)
            if target is S.RETRY_WAIT
            else None
        )
        updated, transition = self.w.machine.advance(
            current, target, now=now, reason=reason, retry_not_before=retry_at, **values
        )
        cleared: tuple[Event, ...] = ()
        if target.is_terminal:  # a terminal execution closes its open observation (§3a)
            cleared = self.clearing(observed=None)
        charges: tuple[Charge, ...] = ()
        if target is S.PROVISIONING and self.w.budget is not None:
            # ADR-0029 §2: the reservation is committed with the attempt's start,
            # before any container exists; the store admits it or refuses both.
            charges = (Charge(self.id, updated.attempt, ChargeKind.RESERVATION,
                              self.w.budget.reserve_micros, transition.at),)  # fmt: skip
        finals = self.final_cost_at_end(current, target, transition.at)
        suspend = None
        if code == "provider-refused" and self.store.suspension() is None:
            # ADR-0029 §5: a spend-limit, billing or authentication refusal
            # suspends all new work, in the same commit as the failure.
            suspend = Suspension(SuspensionReason.PROVIDER_CAP, now, detail="the model provider "
                                 f"refused execution {self.id}")  # fmt: skip
        elif (
            target in (S.RETRY_WAIT, S.FAILED)
            and current.state is S.RUNNING_AGENT
            and self.outage_continues(current)
            and self.store.suspension() is None
        ):
            suspend = Suspension(
                SuspensionReason.PROVIDER_UNAVAILABLE, now,
                detail=f"{OUTAGE_LIMIT} agent runs in a row met a provider outage, the last in "
                f"execution {self.id}")  # fmt: skip
        return Commit(
            applied=((updated, transition),),
            reasons={self.id: code} if code is not None else {},
            extra_events=cleared,
            charges=charges,
            final_costs=finals,
            budget=self.w.budget if charges else None,
            suspend=suspend,
        )

    def final_cost_at_end(
        self, current: Execution, target: ExecutionState, at: datetime
    ) -> tuple[FinalCost, ...]:
        """The final cost of the attempt that ends in this transition, if no gateway
        settles it. Written in the same commit, once, while its reservation is open."""
        if target is not S.RETRY_WAIT and not target.is_terminal:
            return ()
        reserved = self.open_reservation(current.attempt)
        if reserved is None:
            return ()
        amount = ended_attempt_cost(
            self.agent_ran(current.attempt), self.gateway_attempt(), reserved
        )
        if amount is None:
            return ()
        return (FinalCost(self.id, current.attempt, amount, at),)

    def met_outage(self, execution_id: str, attempt: int) -> bool:
        run = self.store.operation(operation_key(K.RUN_AGENT, execution_id, attempt))
        return (
            run is not None
            and run.status is ST.SUCCEEDED
            and run.result.get("outcome") == AgentOutcome.PROVIDER_UNAVAILABLE.value
        )

    def outage_continues(self, current: Execution) -> bool:
        """Whether this agent run and the ones just before it, of any task, all met a
        provider outage (ADR-0029 §5, #193). Read from the store, so a restart does
        not forget it. A resume does not reset it: until a run gets an answer, one
        more outage suspends again."""
        if not self.met_outage(self.id, current.attempt):
            return False
        ended = last_agent_runs(self.store, self.id, OUTAGE_LIMIT - 1)
        return len(ended) == OUTAGE_LIMIT - 1 and all(
            execution is not None and attempt is not None and self.met_outage(execution, attempt)
            for execution, attempt in ended
        )

    def suspension_reason(self) -> str | None:
        """Why new work must stop now, if it must: for the watcher (ADR-0029 §3, §4)."""
        if self.w.kill_switch():
            return SuspensionReason.KILL_SWITCH.value
        held = self.store.suspension()
        return None if held is None else held.reason.value

    def suspend_for_kill_switch(self) -> NoReturn:
        """Record the ``kill-switch`` suspension (unless one is in force) and stop:
        nothing of the new attempt is written (ADR-0029 §4)."""
        self.record_kill_switch()
        reason = SuspensionReason.KILL_SWITCH.value
        raise SuspendedError("the kill switch is engaged", reason=reason)

    def record_kill_switch(self) -> None:
        """Write the ``kill-switch`` suspension unless one is already in force."""
        self.record_suspension(SuspensionReason.KILL_SWITCH, "the kill-switch file exists")

    # -- model spend through the gateway (P5 part 2b) ----------------------------------

    def gateway_attempt(self) -> bool:
        return self.w.components.agent_sandbox.network is NetworkPolicy.GATEWAY

    def spend_settled(self, attempt: int) -> bool:
        return any(
            e.attempt == attempt
            for e in self.store.events(
                execution_id=self.id, types=(EventType.EXECUTION_MODEL_SPEND,)
            )
        )

    def agent_ran(self, attempt: int) -> bool:
        """Whether attempt ``attempt``'s agent run was ever begun. Before it, no
        request could reach the gateway: the throwaway route token is handed to
        the sandbox only by that step (ADR-0037 §1)."""
        return self.store.operation(operation_key(K.RUN_AGENT, self.id, attempt)) is not None

    def remove_attempt_sandbox(self, resource: Resource) -> None:
        """Remove a sandbox of this execution, settling its gateway's spend first
        (ADR-0039): no path removes a ``GATEWAY`` agent sandbox unsettled."""
        if resource.name == container_name(
            self.w.components.instance_id, self.id, resource.attempt
        ):
            self.settle_spend(resource.attempt, resource.name)
        self.w.effects.remove_sandbox(self.current(), self.lease, resource=resource)

    def settle_spend(self, attempt: int, name: str) -> None:
        """Settle what the gateway recorded for ``attempt`` into the ledger, once,
        before its sandbox (and the gateway's record with it) is removed.

        First the sandbox is quiesced (``close-gateway``): its agent is stopped
        and confirmed stopped, the gateway admits nothing more and, after a
        bounded drain, writes its final record. Then the record is read. One
        commit holds an ``execution.model_spend`` event; the attempt's final cost
        (see :func:`final_cost_micros`), which counts instead of the reservation
        from then on; and, when the cost is not known in full, a
        ``spend-uncertain`` suspension of all new work (unless another suspension
        is in force: the event alone then keeps ``ilmar resume`` from lifting it
        without a spend review). The reservation itself is never lowered.

        Uncertain: a quiescence that cannot be confirmed, an incomplete,
        inconsistent or unreadable record, an untrusted report, a request never
        settled, or a record already gone. Any other error is recorded as
        uncertain too, and then raised."""
        if not self.gateway_attempt() or self.spend_settled(attempt):
            return
        spend: ModelSpend | None = None
        uncertain: str | None = None
        unexpected: Exception | None = None
        row = self.store.resource(resource_key(ResourceKind.CONTAINER, self.id, attempt, name))
        if not self.agent_ran(attempt):
            spend = ModelSpend(requests=0, charged_micros=0)  # no token was ever handed out
        elif row is None or row.status in (R.RELEASED, R.QUARANTINED):
            uncertain = "the gateway's record was gone before it was settled"
        else:
            owner = ResourceOwner(
                self.w.components.instance_id, row.execution_id, row.attempt, row.owner_token
            )
            try:
                if not self.w.effects.close_model_gateway(self.current(), self.lease, resource=row):
                    uncertain = "the sandbox had no gateway record to settle"
                else:
                    spend = self.w.components.container_runtime.model_spend(name, owner=owner)
                    uncertain = spend.uncertain
            except (ProviderError, ContainmentError, OwnershipConflictError) as error:
                uncertain = f"{type(error).__name__}: {error}"
            except Exception as error:  # noqa: BLE001 - raised again once the spend is recorded
                uncertain, unexpected = f"an unexpected {type(error).__name__}", error
        self.record_spend(attempt, spend or ModelSpend(requests=0, charged_micros=0), uncertain)
        if unexpected is not None:
            raise unexpected

    def open_reservation(self, attempt: int) -> int | None:
        """The stored reservation of ``attempt``, or ``None`` if it has none or
        already has a final cost. The stored amount is read, not the configured one."""
        if self.store.final_cost(self.id, attempt) is not None:
            return None
        for charge in self.store.charges(self.id):
            if charge.attempt == attempt and charge.kind is ChargeKind.RESERVATION:
                return charge.amount_micros
        return None

    def record_spend(self, attempt: int, spend: ModelSpend, uncertain: str | None) -> None:
        """Write the settled spend of ``attempt`` in one commit: its
        ``execution.model_spend`` event, its final cost while the reservation is
        open (:func:`final_cost_micros`), and a ``spend-uncertain`` suspension
        when the spend is uncertain and none is in force."""
        reserved = self.w.budget.reserve_micros if self.w.budget is not None else 0
        now = self.w.clock()
        extra = spend.extra(reserved)  # noqa: S610 - ModelSpend.extra, not Django
        stored = self.open_reservation(attempt)
        final: tuple[FinalCost, ...] = ()
        if stored is not None:
            amount = final_cost_micros(self.agent_ran(attempt), spend, uncertain, stored)
            final = (FinalCost(self.id, attempt, amount, now),)
        estimates: dict[str, int] = {}
        if spend.from_bill and spend.smallest_margin is not None:
            estimates = {"from_bill": spend.from_bill, "smallest_margin": spend.smallest_margin}
        event = Event.create(
            EventType.EXECUTION_MODEL_SPEND, at=now, instance=self.w.components.instance_id,
            epoch=self.w.effects.fence.epoch, actor=COORDINATOR,
            pass_id=self.w.effects.events.pass_id, execution=self.id, attempt=attempt,
            reason=SuspensionReason.SPEND_UNCERTAIN.value if uncertain else "model-spend-settled",
            data={"requests": spend.requests, "charged_micros": spend.charged_micros,
                  "unsettled_micros": spend.unsettled_micros,
                  "overrun_micros": spend.overrun_micros, "extra_micros": extra,
                  **estimates},
        )  # fmt: skip
        suspend = None
        if uncertain is not None and self.store.suspension() is None:
            detail = f"execution {self.id} attempt {attempt}: {uncertain}"[:300]
            suspend = Suspension(SuspensionReason.SPEND_UNCERTAIN, now, detail=detail)
        self.w.effects.journal.record(
            Commit(extra_events=(event,), final_costs=final, suspend=suspend),
            lease=self.lease, execution_id=self.id,
        )  # fmt: skip

    def record_suspension(self, reason: SuspensionReason, detail: str) -> None:
        """Write a suspension unless one is already in force.

        The store refuses a second suspension, so a refusal with one in force is
        a concurrent suspension, not a fault. Any other failure propagates: the
        attempt is not ended, and the pass stops (fail closed)."""
        suspension = Suspension(reason, self.w.clock(), detail=detail)
        try:
            self.w.effects.journal.record(
                Commit(suspend=suspension), lease=self.lease, execution_id=self.id
            )
        except LedgerIntegrityError:
            if self.store.suspension() is None:  # not a concurrent suspension: a real fault
                raise

    # -- the loop -------------------------------------------------------------------

    def drive(self) -> WorkerResult:
        result = self._drive()
        if not self.notices:
            return result
        notices = "; ".join(self.notices)
        detail = f"{result.detail} (inbox: {notices})" if result.detail else f"inbox: {notices}"
        return WorkerResult(result.execution_id, result.outcome, detail, code=result.code)

    def _drive(self) -> WorkerResult:
        while True:
            ended = self._turn()
            if ended is not None:
                return ended

    def _turn(self) -> WorkerResult | None:
        """One pass of the loop: None when the run goes on, else the result that ends it."""
        execution = self.current()
        try:
            return self.advance(execution)
        except _DRIVE_ERRORS as error:
            return self._after_error(error)

    def _after_error(self, error: BaseException) -> WorkerResult | None:
        """What an error raised by a step does to the run. The clauses are tried in order,
        so the first one that names the error decides."""
        if isinstance(error, TransientError):
            return self.retry_or_fail(str(error), code=error.code)
        if isinstance(error, (_DeterministicError, DeterministicError)):
            return self.fail(str(error), code=error.code)
        if isinstance(error, _BlockedError):
            return WorkerResult(self.id, Outcome.BLOCKED, error.reason)
        if isinstance(error, _WaitingError):
            return WorkerResult(self.id, Outcome.WAITING, error.reason)
        return self._after_later_error(error)

    def _after_later_error(self, error: BaseException) -> WorkerResult | None:
        """The rest of ``_after_error``: the clauses that come after the first four."""
        if isinstance(error, ClockBehindError):  # the store refused the attempt: nothing written
            return WorkerResult(self.id, Outcome.WAITING, str(error))
        if isinstance(error, (BudgetExhaustedError, SuspendedError)):  # nothing written
            return WorkerResult(self.id, Outcome.SUSPENDED, str(error), code=error.reason)
        if isinstance(error, _DETERMINISTIC):
            return self.fail(f"{type(error).__name__}: {error}", code=reason_for_error(error))
        if isinstance(error, ContainmentError):
            return self._containment(error)
        return WorkerResult(self.id, Outcome.BLOCKED, f"{type(error).__name__}: {error}",
                            code=failure_code(error))  # fmt: skip

    def _containment(self, error: ContainmentError) -> WorkerResult | None:
        if self.cancel_pending():
            # The sandbox is quarantined; the ending settles the rest, then
            # CANCELLED, and finish keeps the claim (ADR-0025 §3).
            return self.cancel_instead(f"containment: {error}", code="containment-unconfirmed")
        if not self.current().state.is_terminal:
            self.fail(f"containment: {error}", code="containment-unconfirmed")
        return WorkerResult(self.id, Outcome.BLOCKED, "a sandbox could not be removed",
                            code="containment-unconfirmed")  # fmt: skip

    def advance(self, execution: Execution) -> WorkerResult | None:
        """One loop iteration: the safe point, then the step (or the ending)."""
        if execution.state.is_terminal:
            self.apply_inbox()  # a request that arrived too late: already-terminal
            return self.finish(self.current())
        try:
            if not self.read_at_pass_start:  # the start of this pass (ADR-0026 §2)
                self.read_at_pass_start = True
                self.cancel_point(tracker=True)
            else:
                self.cancel_point()
            self.step(execution)
        except _CancelledError:
            self.end_cancelled()
        return None

    def step(self, execution: Execution) -> None:
        state = execution.state
        if state is S.QUEUED:
            self.claim(execution)
        elif state in (S.CLAIMED, S.RETRY_WAIT):
            self.wait_for_attempt(execution)
            self.cancel_point(tracker=True)  # before a new attempt (ADR-0026 §2)
            self.move(S.PROVISIONING, "provisioning a new attempt")
        elif state is S.PROVISIONING:
            self.provision(execution)
        elif state is S.RUNNING_AGENT:
            self.run_agent(execution)
        elif state is S.VERIFYING:
            self.verify(execution)
        elif state is S.PUBLISHING:
            self.publish(execution)
        else:  # pragma: no cover - every non-terminal state is handled above
            raise LedgerIntegrityError(f"unexpected state {state.value}")

    def wait_for_attempt(self, execution: Execution) -> None:
        """End this run unless a new attempt may start now (ADR-0028): the clock is
        not behind the latest persisted time, and a retry's backoff is over. The
        store refuses the attempt otherwise, too (``ClockBehindError``)."""
        reason = attempt_wait_reason(
            execution, self.w.clock(), latest_update=self.store.latest_update()
        )
        if reason is not None:
            raise _WaitingError(reason)

    # -- QUEUED ---------------------------------------------------------------------

    def claim(self, execution: Execution) -> None:
        def then(result: Mapping[str, str]) -> Commit:
            outcome = ClaimOutcome(result["outcome"])
            if outcome is ClaimOutcome.CLAIMED:
                return self.transition_to(S.CLAIMED, "claimed")
            return self.transition_to(
                S.CANCELLED, f"not claimed: {outcome.value}", code=reason_for_claim(outcome)
            )

        self.clear_before_claim_write(execution)
        self.w.effects.claim(execution, self.lease, then=then)  # repeatable

    # -- PROVISIONING ---------------------------------------------------------------

    def provision(self, execution: Execution) -> None:
        layout, effects = self.w.components.layout, self.w.effects
        create, checkout = (
            self.op(execution, K.CREATE_WORKSPACE),
            self.op(execution, K.CHECKOUT_BASE),
        )
        for operation, kind, path in (
            (create, K.CREATE_WORKSPACE, layout.attempt_dir(self.id, execution.attempt)),
            (checkout, K.CHECKOUT_BASE, layout.agent_workspace(self.id, execution.attempt)),
        ):
            never = recorded_never_transient(operation)
            if operation is not None and operation.status in _UNFINISHED:
                effects.settle_directory_step(execution, self.lease, kind=kind, path=path)
                if never:
                    raise _never(f"{kind.value} failed", never)
                raise TransientError("provisioning was interrupted", code="interrupted")
            if operation is not None and operation.status is ST.FAILED:
                if never:
                    raise _never(f"{kind.value} failed", never)
                if operation.note == ABANDONED:  # a crash, then another before retrying
                    raise TransientError("provisioning was interrupted", code="interrupted")
                raise _DeterministicError(
                    f"{kind.value} failed",
                    code="checkout-failed" if kind is K.CHECKOUT_BASE else "unexpected-error",
                )
        if create is None:
            effects.create_attempt_directory(execution, self.lease, owner_token=self.w.new_token())
            self.cancel_point()
        branch = branch_name(execution.task)
        effects.checkout(
            self.current(),
            self.lease,
            owner_token=self.owner(execution).token,
            branch=branch,
            then=lambda r: self.transition_to(
                S.RUNNING_AGENT, "workspace ready", base_revision=r["base_revision"], branch=branch
            ),
        )

    # -- RUNNING_AGENT --------------------------------------------------------------

    def run_agent(self, execution: Execution) -> None:
        name = container_name(self.w.components.instance_id, self.id, execution.attempt)
        start = self.op(execution, K.START_CONTAINER, name)
        run = self.op(execution, K.RUN_AGENT)
        if self.op(execution, K.FREEZE_CANDIDATE) is None and start is None:
            self.cancel_point(tracker=True)  # before the agent run (ADR-0026 §2)
            self.fresh_agent_run(self.current(), name)
            return
        sandbox = self.row(execution, ResourceKind.CONTAINER, name)
        self._fail_if_recorded_never(start, run, sandbox)
        if run is None:
            self._restart_before_agent(start, sandbox, name)
        # A restart after the agent ran: the old agent may still be running. The
        # sandbox is quiesced and its spend settled while the gateway's record
        # still exists; a record already gone is uncertain (fail closed).
        self._restart_after_agent(execution, run, sandbox, name)
        result = self._agent_result(run)
        self._raise_if_stopped(run, result)
        self._raise_for_transient_outcome(result)
        self._raise_for_deterministic_outcome(result)
        self._raise_unless_freezable(result)
        self.freeze(self.current(), name)

    def _fail_if_recorded_never(
        self, start: Operation | None, run: Operation | None, sandbox: Resource | None
    ) -> None:
        never = recorded_never_transient(start) or recorded_never_transient(run)
        if never:  # recorded before the crash: fail, as the uninterrupted path does
            if sandbox is not None:
                self.remove_attempt_sandbox(sandbox)
            raise _never("the agent step failed", never)

    def _restart_before_agent(
        self, start: Operation | None, sandbox: Resource | None, name: str
    ) -> NoReturn:
        # A crash after the sandbox was created and before the agent ran: the
        # sandbox is never reused (ADR-0022). Remove it and start over.
        if sandbox is not None:
            self.remove_attempt_sandbox(sandbox)
        if start is not None and start.status in _UNFINISHED:
            self.w.effects.settle_start(self.current(), self.lease, name=name)
        raise TransientError("interrupted before the agent ran", code="interrupted")

    def _restart_after_agent(
        self, execution: Execution, run: Operation, sandbox: Resource | None, name: str
    ) -> None:
        self.settle_spend(execution.attempt, name)
        if run.status in _UNFINISHED:
            self.w.effects.abandon_agent_run(self.current(), self.lease)
            if sandbox is not None:
                self.remove_attempt_sandbox(sandbox)
            raise TransientError("interrupted while the agent ran", code="interrupted")
        if sandbox is not None:  # the sandbox must be confirmed gone before freezing
            self.remove_attempt_sandbox(sandbox)

    def _agent_result(self, run: Operation) -> AgentResult:
        if run.status is ST.FAILED:
            raise TransientError("the agent run was interrupted", code="interrupted")
        return AgentResult(
            AgentOutcome(run.result["outcome"]),
            run.result.get("summary", ""),
            int(run.result["exit_code"]) if run.result.get("exit_code") else None,
        )

    def _raise_if_stopped(self, run: Operation, result: AgentResult) -> None:
        if run.result.get("stopped") and result.outcome in (
            AgentOutcome.CANCELLED,
            AgentOutcome.FAILED,  # its command ended by the same signal
        ):
            self.cancel_point(tracker=True)  # a person's cancellation still wins
            raise TransientError("Ilmar was stopped while the agent ran", code="interrupted")

    def _raise_for_transient_outcome(self, result: AgentResult) -> None:
        if result.outcome is AgentOutcome.TIMED_OUT:
            raise TransientError("the agent timed out", code="agent-timed-out")
        if result.outcome is AgentOutcome.STALLED:  # ADR-0035 §3: retried after backoff
            raise TransientError("the agent showed no progress", code="agent-stalled")
        if result.outcome is AgentOutcome.RATE_LIMITED:  # ADR-0029 §5: an attempt, then backoff
            raise TransientError(
                "the provider rate-limited the agent", code="provider-rate-limited"
            )
        if result.outcome is AgentOutcome.PROVIDER_UNAVAILABLE:  # #193: like a rate limit
            raise TransientError("the model provider was unavailable", code="provider-unavailable")

    def _raise_for_deterministic_outcome(self, result: AgentResult) -> None:
        if result.outcome is AgentOutcome.BUDGET_USED:
            raise _DeterministicError(
                "the attempt used up its model budget", code="attempt-budget-used"
            )
        if result.outcome is AgentOutcome.PROVIDER_REFUSED:
            # ADR-0029 §5: spend cap, billing or authentication: never retried.
            # #18 makes this a durable suspension of all new work.
            raise _DeterministicError(
                f"the provider refused the agent: {result.summary[:200]}", code="provider-refused"
            )
        if result.outcome is AgentOutcome.FAILED:
            raise _DeterministicError(
                f"the agent failed: {result.summary[:200]}", code="agent-failed"
            )

    def _raise_unless_freezable(self, result: AgentResult) -> None:
        self.cancel_point(tracker=True)  # never frozen once a cancellation is accepted
        if result.outcome is AgentOutcome.CANCELLED and (
            # The watcher's check failed: the suspension it wrote is in force, and
            # the check is not trusted to say so again.
            self.watch_failure is not None or self.suspension_reason() is not None
        ):
            # Stopped while a suspension is in force, and no human cancellation is
            # pending or recorded (the safe point above would have ended it). Not
            # frozen; retried, with a fresh reservation, only after ``ilmar resume``.
            # A stop with neither still fails closed below.
            raise TransientError(
                "the agent run was interrupted by a suspension", code="suspension-interrupted"
            )
        if result.outcome is not AgentOutcome.COMPLETED:
            # A cancelled run's output never becomes a candidate (ADR-0025 §2). A
            # stopped run whose request was not recorded fails closed.
            raise _DeterministicError(
                f"the agent run ended {result.outcome.value}; nothing is frozen",
                code="cancel-requested",
            )

    def fresh_agent_run(self, execution: Execution, name: str) -> None:
        """Start the sandbox and run the agent in one step: a crash in between is abandoned."""
        c, effects = self.w.components, self.w.effects
        owner = self.owner(execution)
        workspace = c.layout.agent_workspace(self.id, execution.attempt)
        checkout = self.op(execution, K.CHECKOUT_BASE)
        if checkout is None or checkout.status is not ST.SUCCEEDED:
            raise LedgerIntegrityError(f"{self.id} has no completed checkout")
        identity = parse_identity(checkout.result["identity"])
        request = self.request()  # before the sandbox: if this read fails, nothing is started
        handle = effects.start_agent_sandbox(
            execution, self.lease, owner=owner, workspace=workspace, identity=identity
        )
        watcher = Watcher(self.w.cancellations.read, self.id, interval=self.w.watch_interval,
                          suspended=self.suspension_reason)  # fmt: skip
        with self.w.process_stop.listening(watcher.signal):
            try:
                self.cancel_point()  # a started sandbox is removed; the agent never runs
                with watcher:  # writes nothing; sets the stop signal for a valid request only
                    effects.run_agent(self.current(), self.lease, handle=handle,
                                      request=request, stop=watcher.signal,
                                      stopped=self.w.process_stop.is_set)  # fmt: skip
            finally:
                sandbox = self.row(execution, ResourceKind.CONTAINER, name)
                if sandbox is not None:  # ADR-0039: settled (quiesced, then read) first
                    self.remove_attempt_sandbox(sandbox)
                if watcher.request is not None:  # recorded as validated, right after the run
                    self.apply_inbox(validated=watcher.request)
                elif watcher.suspended_by == SuspensionReason.KILL_SWITCH.value:
                    self.record_kill_switch()  # durable before the attempt is ended
                elif watcher.suspended_by == SUSPENSION_CHECK_FAILED:
                    # #122 review: the whole instance is suspended, durably, before the
                    # attempt is ended; it is preserved for a retry after resume.
                    self.watch_failure = type(watcher.check_error).__name__
                    self.record_suspension(
                        SuspensionReason.SUSPENSION_CHECK_FAILED,
                        f"the suspension check failed while an agent ran ({self.watch_failure})",
                    )

    def freeze(self, execution: Execution, name: str) -> None:
        sandbox = self.row(execution, ResourceKind.CONTAINER, name)
        if sandbox is None or sandbox.status is not R.RELEASED:
            raise LedgerIntegrityError(
                f"{self.id}: never freeze before the sandbox is confirmed gone"
            )
        workspace = self.w.components.layout.agent_workspace(self.id, execution.attempt)
        recorded = self.row(execution, ResourceKind.WORKSPACE, str(workspace))
        try:
            found = directory_identity(workspace, root=self.w.components.layout.workspaces_root)
        except OwnershipConflictError as error:  # planted in our own state: a human decides
            raise LedgerIntegrityError(
                f"{self.id}: the agent workspace is not the recorded one"
            ) from error
        if (
            recorded is None
            or found is None
            or recorded.identity != f"{found.device}:{found.inode}"
        ):
            raise LedgerIntegrityError(f"{self.id}: the agent workspace is not the recorded one")
        prior = self.op(execution, K.FREEZE_CANDIDATE)
        if prior is not None and prior.status is ST.FAILED:
            raise _DeterministicError(
                "the agent's output could not be frozen safely", code="candidate-rejected"
            )

        def then(r: Mapping[str, str]) -> Commit:
            if r["changed_path_count"] == "0":
                return self.transition_to(
                    S.FAILED, "the agent changed nothing", code="no-changes",
                    error="the agent changed nothing",
                )  # fmt: skip
            return self.transition_to(
                S.VERIFYING, "candidate frozen", candidate_revision=r["revision"]
            )

        task = self.require_task()
        self.w.effects.freeze(  # repeatable and deterministic
            execution,
            self.lease,
            message=f"Ilmar candidate for {task.ref.key} ({self.id}, attempt {execution.attempt})",
            then=then,
        )

    # -- VERIFYING ------------------------------------------------------------------

    def verify(self, execution: Execution) -> None:
        effects = self.w.effects
        candidate = effects.load_candidate(execution)  # rebuilt and checked, never remembered
        run_op = self.op(execution, K.RUN_AGENT)
        if run_op is None or run_op.status is not ST.SUCCEEDED:
            raise LedgerIntegrityError(f"{self.id}: verifying without a recorded agent run")
        agent_result = AgentResult(
            AgentOutcome(run_op.result["outcome"]), run_op.result.get("summary", ""), None
        )

        then = self._verdict_commit
        runs, never = self._verify_runs(execution)
        if self._settle_interrupted(candidate, runs, never, then):
            return
        if never is not None:
            raise _never("verification failed", never)
        tried = len(runs)
        if tried >= LATE_TRIES:
            raise _BlockedError(
                f"verification infrastructure failed {LATE_TRIES} times; the frozen candidate "
                "is kept"
            )
        self.cancel_point(tracker=True)  # no verification run starts once one is accepted
        try:
            effects.verify(
                self.current(),
                self.lease,
                candidate=candidate,
                agent_result=agent_result,
                owner=self.owner(execution),
                run=tried + 1,
                then=then,
            )
        except TransientError:
            return  # the same frozen candidate is verified again, as the next run

    def _verdict_commit(self, r: Mapping[str, str]) -> Commit:
        """What a verification verdict does: publish the candidate, or fail the execution."""
        verdict = Verdict(r["verdict"])
        if verdict.publishable:
            return self.transition_to(S.PUBLISHING, f"verified: {verdict.value}")
        reason, code = _REJECTIONS.get(verdict, _CHECKS_FAILED)
        if verdict is Verdict.REJECTED_PROTECTED_PATH:  # the event names the paths
            reason = f"{reason} ({r.get('safety_controls', 'paths in the evidence')})"
        return self.transition_to(S.FAILED, reason, code=code, error=reason)

    def _verify_runs(self, execution: Execution) -> tuple[list[Operation], str | None]:
        """The verification runs, oldest first, and the reason of the first one recorded as
        never transient (None when there is none)."""
        runs = sorted(self.ops(execution, K.VERIFY), key=lambda o: int(o.key.rsplit("run-", 1)[1]))
        never = next((n for o in runs if (n := recorded_never_transient(o))), None)
        return runs, never

    def _settle_interrupted(
        self,
        candidate: CandidateRevision,
        runs: list[Operation],
        never: str | None,
        then: Callable[[Mapping[str, str]], Commit],
    ) -> bool:
        """Settle the unfinished verification runs, oldest first. True when one of them was
        settled as the result, so nothing else happens in this call."""
        effects = self.w.effects
        for operation in runs:
            if operation.status in _UNFINISHED:
                number = int(operation.key.rsplit("run-", 1)[1])
                if never is None and effects.settle_verify(
                    self.current(), self.lease, run=number, candidate=candidate, then=then
                ):
                    return True
                if never is not None:  # its sandboxes go; its outcome does not count
                    effects.settle_verify(
                        self.current(), self.lease, run=number, candidate=candidate,
                        then=lambda _r: Commit(),
                    )  # fmt: skip
        return False

    # -- PUBLISHING -----------------------------------------------------------------

    def publish(self, execution: Execution) -> None:
        candidate = self.w.effects.load_candidate(execution)
        evidence = self.latest_evidence(execution)
        self._check_publishable(candidate, evidence)
        branch = execution.branch or branch_name(execution.task)
        task = self.require_task()
        description = describe(task, evidence, correction_of(self.store, execution))
        self._scan_request_text(branch, task, description)
        expected_head = self._checkout_head(execution)
        if not self._ensure_pushed(execution, branch, expected_head):
            return  # pushed again next loop, under a new key
        self.apply_inbox()  # a publish intent exists: a request now is recorded too-late
        self._check_branch_head(candidate, branch)
        self._open_change_request(execution, candidate, evidence, task, branch, description)

    def _check_publishable(self, candidate: CandidateRevision, evidence: EvidenceRecord) -> None:
        """Everything that must hold before anything leaves: the evidence, the policy and
        the safety controls. Nothing is pushed while any of it fails."""
        c = self.w.components
        if (evidence.candidate_revision, evidence.base_revision) != (
            candidate.revision,
            candidate.base_revision,
        ) or not evidence.verdict.publishable:
            raise LedgerIntegrityError(f"{self.id}: the latest evidence does not allow publishing")
        if evidence.policy_digest != c.verification.digest():
            # The policy changed since this run (for example while Ilmar was down).
            # Evidence only proves what it checked: a human decides (ADR-0022).
            raise _BlockedError(
                "the verification policy changed since the candidate was verified; "
                "it is not published on the old evidence"
            )
        # ADR-0031 §2: checked again immediately before publication, from the running
        # release's policy (equal to the verified one, above). Symbolic-link targets
        # were judged on the verification checkout of this same frozen candidate.
        hit = touched(candidate.changed_paths, c.verification.safety_controls)
        if hit:
            shown = ", ".join(c.secret_scanner.shown_path(p) for p in hit)
            raise _DeterministicError(
                f"{_REJECTIONS[Verdict.REJECTED_PROTECTED_PATH][0]} (safety-controls: {shown})",
                code="protected-path",
            )

    def _scan_request_text(self, branch: str, task: Task, description: str) -> None:
        found = self.w.components.secret_scanner.scan_text(
            f"{branch}\n{task.title}\n{description}", where="the change request"
        )
        if found:  # before the first push: neither the branch nor the text leaves
            names = ", ".join(sorted({f.name for f in found}))
            raise _DeterministicError(
                f"the change request text contains a configured secret ({names}); "
                "nothing is published",
                code="candidate-secret",
            )

    def _checkout_head(self, execution: Execution) -> str | None:
        checkout = self.op(execution, K.CHECKOUT_BASE)
        if checkout is None or checkout.status is not ST.SUCCEEDED:
            raise LedgerIntegrityError(f"{self.id} has no recorded checkout")
        return checkout.result["branch_head"] or None

    def _ensure_pushed(self, execution: Execution, branch: str, expected_head: str | None) -> bool:
        """Settle the earlier pushes, then push if none landed. False: the push failed for
        now and the loop comes back to it."""
        effects = self.w.effects
        pushes = self.ops(execution, K.PUBLISH_REVISION)
        pushed = any(o.status is ST.SUCCEEDED for o in pushes)
        for operation in pushes:
            if operation.status in _UNFINISHED:
                step = operation.key.split(":", 3)[3] if operation.key.count(":") == 3 else ""
                pushed = (
                    effects.settle_publish(
                        execution, self.lease, step=step, branch=branch, expected_head=expected_head
                    )
                    or pushed
                )
        if not pushes:
            self.cancel_point(tracker=True)  # before the first push; after it, too late
        if pushed:
            return True
        failed = sum(
            1 for o in self.ops(self.current(), K.PUBLISH_REVISION) if o.status is ST.FAILED
        )
        if failed >= LATE_TRIES:
            raise _BlockedError(
                f"the push failed {LATE_TRIES} times; the verified candidate is kept"
            )
        try:
            effects.publish(
                self.current(),
                self.lease,
                branch=branch,
                expected_head=expected_head,
                step=f"retry-{failed}" if failed else "",
            )
        except TransientError:
            return False
        return True

    def _check_branch_head(self, candidate: CandidateRevision, branch: str) -> None:
        head = self.w.components.source_control.branch_head(
            self.w.components.target.repository, branch
        )  # read only
        if head != candidate.revision:
            raise _BlockedError(
                f"{branch} moved after the push; a human must decide (never overwritten)"
            )
        upsert = self.op(self.current(), K.UPSERT_CHANGE_REQUEST)
        if upsert is not None and upsert.status is ST.SUCCEEDED:
            raise _BlockedError(
                f"{branch} moved while the change request was opened; it does not show the "
                "verified candidate, so the execution is not complete"
            )

    def _open_change_request(
        self,
        execution: Execution,
        candidate: CandidateRevision,
        evidence: EvidenceRecord,
        task: Task,
        branch: str,
        description: str,
    ) -> None:
        c = self.w.components
        labels = (REVIEW_LABEL,) if evidence.verdict is Verdict.PUBLISH_FOR_REVIEW else ()
        spec = ChangeRequestSpec(
            repository=c.target.repository,
            source_branch=branch,
            target_branch=c.target.base_branch,
            title=task.title,
            description=description,
            task=task.ref,
            labels=labels,
        )

        def then(r: Mapping[str, str]) -> Commit:
            if r["head_after"] != r["verified"]:
                return Commit()  # the change request exists but no longer shows it
            return self.transition_to(
                S.SUCCEEDED, "change request published", change_request_url=r["url"]
            )

        self.w.effects.upsert_change_request(  # repeatable, keyed by branch
            self.current(),
            self.lease,
            spec=spec,
            owner_token=self.owner(execution).token,
            verified=candidate.revision,
            then=then,
        )

    def latest_evidence(self, execution: Execution) -> EvidenceRecord:
        verified = [o for o in self.ops(execution, K.VERIFY) if o.status is ST.SUCCEEDED]
        if len(verified) != 1:
            raise LedgerIntegrityError(f"{self.id}: expected exactly one successful verification")
        run = int(verified[0].key.rsplit("run-", 1)[1])
        records = [
            e
            for e in self.store.evidence(self.id)
            if e.attempt == execution.attempt and e.run == run
        ]
        if len(records) != 1 or records[0].digest() != verified[0].result.get("evidence_digest"):
            raise LedgerIntegrityError(f"{self.id}: the verified run's evidence is not intact")
        return records[0]

    # -- endings --------------------------------------------------------------------

    def retry_or_fail(self, reason: str, *, code: str) -> WorkerResult | None:
        execution = self.current()
        if self.cancel_pending():  # never a new attempt once a cancellation is accepted
            return self.cancel_instead(reason, code=code)
        if self.op(execution, K.FREEZE_CANDIDATE) is not None:
            # Never a new agent run once this attempt froze a candidate.
            return WorkerResult(
                self.id, Outcome.BLOCKED, f"a transient failure after freezing: {reason}", code=code
            )
        if self.w.machine.retries_remaining(execution) > 0 and execution.state is not S.QUEUED:
            self.move(S.RETRY_WAIT, f"transient: {reason}", code=code, error=reason)
        else:
            return self.fail(f"attempts exhausted: {reason}", code="attempts-exhausted")
        return None

    def fail(self, reason: str, *, code: str) -> WorkerResult | None:
        if self.cancel_pending():  # a cancellation never turns into a failure (ADR-0025 §3)
            return self.cancel_instead(reason, code=code)
        if not self.current().state.is_terminal:
            self.move(S.FAILED, reason, code=code, error=reason)
        return None

    def cancel_instead(self, reason: str, *, code: str) -> WorkerResult | None:
        """A failure while a cancellation is pending. It never becomes FAILED, a retry
        or a bare CANCELLED transition: the loop runs the whole ending again
        (reconciliation, ownership-verified sandbox removal), at most
        ``CANCEL_TRIES`` times in this pass, then reports BLOCKED and leaves the
        execution as it is for the next pass."""
        self.cancel_failures += 1
        _LOG.warning("%s: cancelling failed (%s): %s", self.id, code, reason)
        if self.cancel_failures < CANCEL_TRIES:
            return None
        detail = f"the cancellation could not complete yet: {reason}"
        return WorkerResult(self.id, Outcome.BLOCKED, detail, code=code)

    # -- cancellation (ADR-0025) ----------------------------------------------------

    def apply_inbox(self, *, validated: CancelRequest | None = None) -> None:
        """Record this execution's request, if any, and clean up the inbox entry."""
        applied = self.w.cancellations.apply(self.current(), self.lease, validated=validated)
        for report in applied.reports:
            _LOG.warning("%s", report)
            self.notices.append(report)

    def cancel_pending(self) -> bool:
        return not self.current().state.is_terminal and cancellation_accepted(self.store, self.id)

    def cancel_point(self, *, tracker: bool = False) -> None:
        """A safe point: apply a request from the inbox, then, where ADR-0026 §2 says
        so, read the task's standing and act on it; stop if a cancellation is
        accepted."""
        self.apply_inbox()
        if tracker and not self.cancel_pending():
            self.tracker_point()
        if self.cancel_pending():
            raise _CancelledError

    # -- tracker reconciliation (ADR-0026) ------------------------------------------

    def tracker_point(self) -> None:
        """Read the task's standing afresh and act on it (ADR-0026 §3, §3a).

        Never for a terminal execution, and never once a publish intent exists:
        from then on the change-request follow-up decides the claim. A read that
        fails raises ``ProviderError``: nothing is decided, and the execution is
        blocked for this pass.
        """
        execution = self.current()
        if execution.state.is_terminal or self.publish_intended():
            return
        self.settle_restores()
        standing = self.w.components.task_provider.standing(execution.task)  # read only
        if standing.standing is Standing.HELD:
            self.record(self.clearing(observed="claim-present"))  # the claim reappeared
            if standing.label_missing and standing.claim is not None:
                self.restore(standing.claim)
            return
        if standing.standing is Standing.CLAIM_LOST:
            self.lost_claim()
            return
        reason = standing.reason or ""  # INELIGIBLE, CLAIMED_BY_OTHER, GONE: at once
        self.decide(reason, cleared=self.clearing(observed=reason))

    def publish_intended(self) -> bool:
        return any(o.kind is K.PUBLISH_REVISION for o in self.store.operations(self.id))

    def lost_claim(self) -> None:
        """§3a: record a first observation, or confirm one recorded in an earlier pass."""
        events = self.store.events(execution_id=self.id)
        write = tracker.claim_write(events, self.store.operations(self.id))
        current = self.w.effects.events.pass_id
        observation = tracker.open_observation(events)
        if observation is not None and tracker.confirms(observation, write, events, current):
            self.decide(tracker.LOST, cleared=self.clearing(observed=tracker.LOST))
            return
        changes: list[Event] = []
        if observation is not None:
            if not tracker.stale(observation, write):
                return  # recorded in this pass: it waits for a later one
            changes += self.clearing(observed=None)  # it can never confirm: closed
        if (
            write is not None
            and write.claim_id is not None
            and tracker.may_observe(write, current)
            and not tracker.observed_in_pass(events, current)
        ):
            changes.append(
                tracker.claim_lost(
                    self.context(),
                    self.id,
                    state="observed",
                    claim=write.claim_id,
                    observed=tracker.LOST,
                )
            )
        self.record(tuple(changes))

    def decide(self, reason: str, *, cleared: tuple[Event, ...]) -> None:
        """Record the tracker's cancellation decision, with any clearing, in one commit."""
        current = self.w.effects.events.pass_id
        if any(
            e.actor.kind is tracker.COORDINATOR.kind and e.reason == reason and e.pass_id == current
            for e in cancel_requests(self.store, self.id)
        ):
            return  # one recording per pass and decision
        decided = self.w.cancellations.decide(self.current())
        event = tracker.decision(self.context(), self.id, reason=reason, decided=decided)
        self.record((*cleared, event))

    def clearing(self, *, observed: str | None) -> tuple[Event, ...]:
        """The ``cleared`` event that closes the open observation, if there is one."""
        observation = tracker.open_observation(
            self.store.events(execution_id=self.id, types=(EventType.EXECUTION_CLAIM_LOST,))
        )
        if observation is None:
            return ()
        claim = str(observation.data.get("claim"))
        return (
            tracker.claim_lost(self.context(), self.id, state="cleared", claim=claim,
                               observed=observed),
        )  # fmt: skip

    def clear_before_claim_write(self, execution: Execution) -> None:
        """Any commit of the claim operation resets an open observation (§3a). A
        repeated intent takes no extra changes, so the clearing is committed on its
        own just before; a crash in between only clears."""
        claim = self.op(execution, K.CLAIM_TASK)
        if claim is None or claim.status in _UNFINISHED:
            self.record(self.clearing(observed=None))

    def settle_restores(self) -> None:
        """Perform an interrupted label restore again, from its recorded intent."""
        for operation in self.ops(self.current(), K.RESTORE_CLAIM_LABEL):
            if operation.status in _UNFINISHED:
                step = operation.key.split(":", 3)[3]
                self.restore(claim_from_intent(operation.intent), step=step)

    def restore(self, claim: HeldClaim, *, step: str | None = None) -> None:
        """``restore-claim-label``: never a claim and never a decision (§5)."""
        execution = self.current()
        if step is None:
            step = str(len(self.ops(execution, K.RESTORE_CLAIM_LABEL)) + 1)
        try:
            self.w.effects.restore_label(execution, self.lease, claim=claim, step=step)
        except ClaimChangedError:
            _LOG.warning("%s: the claim changed; its label was not restored", self.id)

    def record(self, events: tuple[Event, ...]) -> None:
        if events:
            self.w.effects.journal.record(
                Commit(extra_events=events), lease=self.lease, execution_id=self.id
            )

    def context(self) -> EventContext:
        return self.w.effects.events.context(self.w.effects.fence)

    def end_cancelled(self) -> None:
        """Undo what the current state started (ADR-0025 §3), then CANCELLED."""
        execution = self.current()
        if execution.state.is_terminal:
            return
        self._settle_state_work(execution)
        self.sweep_sandboxes()  # journaled, ownership-verified removal of every live sandbox
        quarantined = any(  # a resolved one was verified gone by a person (ADR-0042)
            r.kind is ResourceKind.CONTAINER for r in unresolved(self.store, self.id)
        )
        if execution.state is S.RUNNING_AGENT and not quarantined:
            # Settling these says the sandbox is gone; with a quarantined one it is
            # not known, so they stay for the human who resolves the quarantine.
            self._abandon_agent(execution)
        self.end_cancelled_now()

    def _settle_state_work(self, execution: Execution) -> None:
        """The unfinished work of the state the execution is in, settled before the sweep."""
        state = execution.state
        if state is S.QUEUED:
            self._settle_queued_claim(execution)
        elif state is S.PROVISIONING:
            self._settle_provisioning(execution)
        elif state is S.VERIFYING:
            self._settle_verifying(execution)

    def _settle_queued_claim(self, execution: Execution) -> None:
        claim = self.op(execution, K.CLAIM_TASK)
        if claim is not None and claim.status in _UNFINISHED:  # repeatable: settled first
            self.w.effects.claim(execution, self.lease, then=lambda _r: Commit())

    def _settle_provisioning(self, execution: Execution) -> None:
        c, effects = self.w.components, self.w.effects
        for kind, path in (
            (K.CREATE_WORKSPACE, c.layout.attempt_dir(self.id, execution.attempt)),
            (K.CHECKOUT_BASE, c.layout.agent_workspace(self.id, execution.attempt)),
        ):
            operation = self.op(execution, kind)
            if operation is not None and operation.status in _UNFINISHED:
                effects.settle_directory_step(self.current(), self.lease, kind=kind, path=path)

    def _settle_verifying(self, execution: Execution) -> None:
        effects = self.w.effects
        unfinished = [o for o in self.ops(execution, K.VERIFY) if o.status in _UNFINISHED]
        if unfinished:
            candidate = effects.load_candidate(execution)
            for operation in unfinished:  # its sandboxes go; its outcome does not count
                effects.settle_verify(
                    self.current(), self.lease, run=int(operation.key.rsplit("run-", 1)[1]),
                    candidate=candidate, then=lambda _r: Commit(),
                )  # fmt: skip

    def _abandon_agent(self, execution: Execution) -> None:
        """The agent's container start and run are settled; only ever without a quarantine."""
        effects = self.w.effects
        name = container_name(self.w.components.instance_id, self.id, execution.attempt)
        start = self.op(execution, K.START_CONTAINER, name)
        if start is not None and start.status in _UNFINISHED:
            effects.settle_start(self.current(), self.lease, name=name)
        run = self.op(execution, K.RUN_AGENT)
        if run is not None and run.status in _UNFINISHED:
            effects.abandon_agent_run(self.current(), self.lease)

    def end_cancelled_now(self) -> None:
        """The transition itself, only ever after the ending above; ``finish`` then
        posts the note and releases the claim, or keeps it (quarantine). It carries
        the accepted decision's reason code (ADR-0026 §3)."""
        if not self.current().state.is_terminal:
            code = self.cancel_reason()
            reason = (
                "cancelled on request"
                if code == "cancel-requested"
                else f"cancelled: {tracker.EXPLANATIONS[code]}"
            )
            self.move(S.CANCELLED, reason, code=code)

    def cancel_reason(self) -> str:
        return tracker.accepted_reason(cancel_requests(self.store, self.id)) or "cancel-requested"

    def finish(self, execution: Execution) -> WorkerResult:
        self.settle_restores()  # an interrupted label restore is finished, never left open
        execution = self.current()
        self._settle_unfinished_notes(execution)
        self.sweep_sandboxes()
        # ADR-0042: a quarantined resource a person has resolved no longer holds it.
        quarantined = bool(unresolved(self.store, self.id))
        if execution.state is S.SUCCEEDED:
            return self._finish_succeeded(execution, quarantined=quarantined)
        if execution.state is S.FAILED:
            return self._finish_failed(execution, quarantined=quarantined)
        if cancellation_accepted(self.store, self.id):  # cancelled on request (ADR-0025 §3)
            if quarantined:  # a human must look: the claim stays
                return self.quarantine_remains()
            self._release_cancelled(execution)
        code = self.recorded_code(EventType.EXECUTION_TRANSITIONED, S.CANCELLED)
        detail = self.recorded_reason(S.CANCELLED) or execution.last_error or ""
        return WorkerResult(self.id, Outcome.CANCELLED, detail, code=code)

    def _settle_unfinished_notes(self, execution: Execution) -> None:
        """Posts and label changes that were interrupted are finished; the rest stay as they are."""
        effects = self.w.effects
        for operation in self.store.operations(self.id):  # informational notes are not repeated
            if operation.kind is K.POST_UPDATE and operation.status in _UNFINISHED:
                step = operation.key.split(":", 3)[3]
                effects.settle_post(execution, self.lease, step=step)
            if operation.kind is K.TAKE_RETRY_LABEL and operation.status in _UNFINISHED:
                # Interrupted (ADR-0052 §2): a label still there is taken now.
                record = blocked.retry_record(
                    execution, now=self.w.clock(), instance=self.w.components.instance_id,
                    epoch=effects.fence.epoch,
                )  # fmt: skip
                effects.take_retry_label(
                    execution, self.lease, step=operation.key.split(":", 3)[3], record=record
                )

    def _finish_succeeded(self, execution: Execution, *, quarantined: bool) -> WorkerResult:
        self.note(
            execution,
            "published",
            f"Ilmar published a verified change: {execution.change_request_url}",
        )
        self.delete_final_workspace(self.current())
        if quarantined:
            return self.quarantine_remains()
        return WorkerResult(self.id, Outcome.PUBLISHED, execution.change_request_url or "")

    def _finish_failed(self, execution: Execution, *, quarantined: bool) -> WorkerResult:
        if quarantined:  # a human must look: the claim stays
            return self.quarantine_remains()
        reason = execution.last_error or "failed"
        decision = blocked.resolution(self.store, execution)
        if decision is not None and blocked.failed_for_protected_path(self.store, execution):
            # A maintainer's release or abandon (ADR-0031 §3): the claim release
            # its command journaled is performed, or repeated, here.
            # Pinned to the claim recorded in its intent; a replacement is never touched.
            self.w.effects.release_pinned(self.current(), self.lease, step=blocked.step(decision))
            return WorkerResult(self.id, Outcome.FAILED, reason, code=blocked.REASONS[decision])
        if blocked_for_maintainer(self.store, execution):  # ADR-0031 §3: claim kept
            self.note(
                execution,
                BLOCKED_STEP,
                "Ilmar stopped: the change touches protected safety controls. It was not "
                "pushed; a maintainer must resolve this task.",
            )
            return WorkerResult(self.id, Outcome.FAILED, reason, code="protected-path")
        if corrected_run(self.store, execution) is not None:
            # A task with a change request is never taken again: no label would help.
            advice = "The change request stays open as it was."
        else:
            label = self.w.components.task_provider.retry_label
            advice = f"To have it tried again, add the label `{label}`."
        self.note(
            execution,
            "failed",
            f"Ilmar could not complete this: {reason}\n\n{self.why_nothing_changed(execution)}"
            f"{advice}",
        )
        self.w.effects.release(self.current(), self.lease, step="failed")  # repeatable
        code = self.recorded_code(EventType.EXECUTION_TRANSITIONED, S.FAILED)
        return WorkerResult(self.id, Outcome.FAILED, reason, code=code)

    def _release_cancelled(self, execution: Execution) -> None:
        """A cancelled execution that was claimed tells the task and releases the claim;
        one that was never claimed has nothing to tell or release."""
        if held_claim(self.store, self.id):
            why = self.cancel_reason()
            if why != "task-gone":  # nothing to post on a task that no longer exists
                message = f"Ilmar stopped working on this task: {tracker.EXPLANATIONS[why]}."
                self.note(execution, CANCEL_STEP, message)
            self.w.effects.release(self.current(), self.lease, step=CANCEL_STEP)  # repeatable

    def why_nothing_changed(self, execution: Execution) -> str:
        """The agent's own words when it left no change (#251): it may have stopped
        because the task needs a file that is held back, and nothing else shows that."""
        if self.recorded_code(EventType.EXECUTION_TRANSITIONED, S.FAILED) != "no-changes":
            return ""
        run = self.op(execution, K.RUN_AGENT)
        summary = "" if run is None else run.result.get("summary", "").strip()
        if not summary:
            return ""
        quoted = "\n".join(f"> {line}" for line in summary.splitlines())
        return f"Reported by the agent (not verified):\n\n{quoted}\n\n"

    def quarantine_remains(self) -> WorkerResult:
        code = self.recorded_code(EventType.RESOURCE_QUARANTINED)
        return WorkerResult(self.id, Outcome.BLOCKED, "quarantined resources remain", code=code)

    def recorded_code(self, kind: EventType, state: ExecutionState | None = None) -> str | None:
        """The reason code of this execution's latest ``kind`` event (into ``state``):
        read from the durable events, so a later pass reports the code of a failure
        recorded before a crash."""
        for event in reversed(self.store.events(execution_id=self.id, types=(kind,))):
            if state is None or event.data.get("to") == state.value:
                return event.reason
        return None

    def recorded_reason(self, state: ExecutionState) -> str | None:
        """The reason of this execution's latest transition into ``state``."""
        for transition in reversed(self.store.history(self.id)):
            if transition.to_state is state:
                return transition.reason
        return None

    def note(self, execution: Execution, step: str, message: str) -> None:
        if self.op(execution, K.POST_UPDATE, step) is None:
            self.w.effects.post_update(self.current(), self.lease, step=step, message=message)

    def sweep_sandboxes(self) -> None:
        """Remove every sandbox of this execution the ledger does not show as gone."""
        for row in self.store.resources(execution_id=self.id, statuses=set(_LIVE)):
            if row.kind is ResourceKind.CONTAINER:
                self.remove_attempt_sandbox(row)

    def delete_final_workspace(self, execution: Execution) -> None:
        deletions = self.ops(execution, K.DELETE_WORKSPACE)
        for operation in deletions:
            if operation.status in _UNFINISHED:
                step = operation.key.split(":", 3)[3] if operation.key.count(":") == 3 else ""
                if self.w.effects.settle_delete(execution, self.lease, step=step):
                    return
        if any(o.status is ST.SUCCEEDED for o in self.ops(execution, K.DELETE_WORKSPACE)):
            return
        failed = sum(1 for o in self.ops(execution, K.DELETE_WORKSPACE) if o.status is ST.FAILED)
        if failed >= LATE_TRIES:
            raise _BlockedError("the workspace could not be deleted")
        self.w.effects.delete_attempt(
            self.current(), self.lease, step=f"retry-{failed}" if failed else ""
        )

    def request(self) -> AgentRequest:
        task = self.require_task()
        policy = self.w.components.verification
        return AgentRequest(
            task=task,
            instructions=instructions(
                task,
                (*policy.safety_controls, *policy.ci_config_paths),
                standards(policy.commands),
                self.failed_checks_text(),
            ),
            timeout_seconds=self.w.agent_timeout,
            stall_timeout_seconds=self.w.stall_timeout,
        )

    def failed_checks_text(self) -> str:
        """The failed checks of the files a correction starts from (#347). Nothing for a
        first run, or when no check failed on that revision."""
        execution = self.current()
        if corrected_run(self.store, execution) is None:
            return ""
        if execution.base_revision is None:
            raise LedgerIntegrityError(f"{self.id} is a correction without a base revision")
        c = self.w.components
        outputs = c.source_control.failure_output(
            c.target.repository, revision=execution.base_revision
        )
        return correction_text(outputs, c.secret_scanner)


def _never(what: str, name: str) -> _DeterministicError:
    """A recorded never-transient failure: the execution ends with that class's code."""
    return _DeterministicError(f"{what}: {name}", code=_NEVER_TRANSIENT_CODES[name])


def instructions(
    task: Task, held_back: Iterable[str] = (), standard: str = "", correction: str = ""
) -> str:
    """What the agent is told. ``standard`` is the text of ADR-0055, and ``correction``
    the failed checks of an earlier attempt (#347). Both stand after the rules and before
    the task. ``held_back`` are the patterns that stop a change
    (#246). Naming them only spares the agent a wasted run: the checks decide. They
    compare paths, not meaning, so the agent is also told not to work around them
    (#251); that is a request, and review is what catches it."""
    listed = ", ".join(f"`{pattern}`" for pattern in dict.fromkeys(held_back))
    files = (
        "- Leave these files as they are: do not add, change, move or delete any of them. "
        "One such change, however small, and none of your work is used. If the task needs "
        "one changed, do the rest and say in your summary which file needs what. Do not get "
        "the same effect another way, such as in another file, a copy or an override. If "
        "the task cannot be done without changing one, stop and say so. In this "
        "list, a name ending in `/` means everything in that directory, `*` any part of a "
        f"name, and `**/` any directory or none: {listed}\n"
        if listed
        else ""
    )
    sections = "".join(f"{part}\n\n" for part in (standard, correction) if part)
    return (
        "Make the change the following task asks for, in this repository. "
        "Do not change CI configuration. Your work will be verified independently.\n\n"
        "- Do not commit, push or open a pull request: Ilmar does that with the files "
        "you leave.\n"
        "- Change only what the task needs.\n"
        f"{files}"
        "- A test you add must fail if the behaviour it covers breaks.\n"
        "- Claim only what you ran or checked, and say what you did not.\n"
        "- End with a summary of the change, in at most 1,500 characters.\n\n"
        f"{sections}"
        f"Task: {task.title}\n\n{task.description}"
    )


_CHECKS_FAILED = ("verification checks failed", "verification-failed")
_REJECTIONS = {
    Verdict.REJECTED_CI_CONFIG: (
        "CI configuration changed: a human must take over",
        "ci-config-changed",
    ),
    # The variable names and paths are in the evidence; the tracker note says only this.
    Verdict.REJECTED_PROTECTED_PATH: (
        "the candidate touches protected safety controls; it is never pushed, and a "
        "maintainer must resolve the task",
        "protected-path",
    ),
    Verdict.REJECTED_CANDIDATE_SECRET: (
        "the candidate contains one of this deployment's secrets; it is never published",
        "candidate-secret",
    ),
}


def describe(task: Task, evidence: EvidenceRecord, correction: Correction | None = None) -> str:
    """The change request's text: what Ilmar verified, and what the agent merely reported.
    A correction says which change request it corrects and what was reported before."""
    passed = [c.name for c in evidence.checks if c.passed]
    title = (
        f"Ilmar correction for: {task.title}" if correction else f"Ilmar change for: {task.title}"
    )
    lines = [
        title,
        "",
        f"- Verdict: `{evidence.verdict.value}` ({evidence.independence.value})",
        f"- Candidate: `{evidence.candidate_revision}` on `{evidence.base_revision}`",
    ]
    if correction is not None:
        lines.append(f"- Corrects: `{correction.corrects}`")
    lines.append(f"- Checks passed: {', '.join(passed) or 'none'}")
    if evidence.requires_human_review:
        lines.append(f"- Needs human review: {'; '.join(evidence.review_reasons)}")
    lines += ["", "Reported by the agent (not verified):", "", evidence.agent_report.summary]
    if task.url:
        lines += ["", f"Task: {task.url}"]
    if correction is not None and correction.reports:
        lines += ["", "Before this correction, the agent reported (not verified):"]
        for report in correction.reports:
            lines += ["", report]
    return "\n".join(lines)


def last_agent_runs(
    store: ExecutionStore, execution_id: str, count: int, *, span: int = 256
) -> list[tuple[str | None, int | None]]:
    """``(execution, attempt)`` of the last ``count`` agent runs that ended, of any
    task, oldest first. ``execution_id`` is a recent execution: its last transition
    is where the search starts. It goes back in growing steps of ``span`` events, so
    its cost does not grow with the history (ADR-0045)."""
    moves = (EventType.EXECUTION_TRANSITIONED,)
    own = store.events(execution_id=execution_id, types=moves)
    newest = (own[-1].seq or 0) if own else 0
    while True:
        after = max(0, newest - span)
        ended = [
            (e.execution, e.attempt)
            for e in store.events(after_seq=after, types=moves)
            if e.data["from"] == S.RUNNING_AGENT.value
        ]
        if len(ended) >= count or after == 0:
            return ended[-count:]
        span *= 4

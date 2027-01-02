# SPDX-License-Identifier: Apache-2.0
"""In-process fakes of the provider ports, for tests.

The fakes are themselves checked against the contract suites, so tests that
use them exercise the same behaviour a real adapter must provide.
"""

from __future__ import annotations

import dataclasses
import hashlib
import itertools
import json
import os
import stat
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from ilmar.domain.agent import AgentOutcome, AgentRequest, AgentResult
from ilmar.domain.budget import ModelSpend
from ilmar.domain.changes import (
    CandidateRevision,
    ChangeRequest,
    ChangeRequestSpec,
    ChangeRequestState,
    CheckOutput,
    ChecksSummary,
    CheckState,
    RepositoryIdentity,
    RepositoryRef,
)
from ilmar.domain.errors import (
    CandidateRejectedError,
    ContainmentError,
    LeaseConflictError,
    NonFastForwardError,
    OwnershipConflictError,
    PolicyViolationError,
    ProviderError,
)
from ilmar.domain.tasks import (
    Claim,
    ClaimOutcome,
    ClearResult,
    HeldClaim,
    ReleaseResult,
    RestoreResult,
    RetryRequest,
    Standing,
    Task,
    TaskRef,
    TaskStanding,
)
from ilmar.domain.workspace import (
    CommandResult,
    ContainerHandle,
    ContainerInfo,
    ContainerSpec,
    DirectoryIdentity,
    ModelAccess,
    NetworkPolicy,
    ResourceOwner,
    SandboxPart,
    StopSignal,
)
from ilmar.ports.container_runtime import ContainerRuntime, StreamConsumer
from stream_support import consume, parse_emit


@dataclass
class FakeClaim:
    """One claim object on the fake tracker: what a GitHub claim comment holds."""

    object_id: str
    instance: str
    token: str
    author: str


@dataclass
class _TrackedTask:
    task: Task
    open: bool = True
    eligible: bool = True  # the eligible label is present
    excluded: bool = False
    human: bool = False  # a human claim label
    assigned: bool = False  # an assignee: a claim only where skip_assigned says so
    label: bool = False  # the claim label Ilmar owns
    gone: bool = False
    claims: list[FakeClaim] = field(default_factory=list)
    updates: list[str] = field(default_factory=list)


class FakeTaskProvider:
    """A task tracker held in memory. ``worker`` identifies this factory's instance,
    ``identity`` the account it writes as (ADR-0026 §6).

    Claims are objects with an immutable id, an instance, a token and an author,
    as on GitHub; only an object written by ``identity`` that names ``worker`` is
    this instance's own. ``writes`` records every write this provider made, and
    ``hooks`` run at the named points of the targeted writes (adversarial tests).
    """

    def __init__(
        self,
        tasks: Iterable[Task] = (),
        *,
        name: str = "fake",
        worker: str = "ilmar",
        identity: str = "ilmar-bot",
        skip_assigned: bool = True,
    ):
        self._name = name
        self.skip_assigned = skip_assigned
        self._worker = worker
        self._identity = identity
        self._tasks: dict[TaskRef, _TrackedTask] = {}
        self._ids = itertools.count(1)
        self._tokens = itertools.count(1)
        self.writes: list[tuple[str, str, str]] = []  # (what, task, claim object or "")
        self.retry_labels: dict[TaskRef, str | None] = {}  # who added it
        self.retry_stuck: set[TaskRef] = set()  # the label cannot be removed
        self.standing_reads: list[TaskRef] = []
        self.unreadable: set[TaskRef] = set()  # standing raises: an uncertain read
        self.lagging: dict[TaskRef, int] = {}  # reads that do not see our claims yet
        self.hidden_others: dict[TaskRef, int] = {}  # reads blind to others' claims
        self.stray_reads = 0
        self.stray_unreadable = False  # stray_labels raises: an uncertain read
        self.hooks: dict[str, list[Callable[[HeldClaim], None]]] = {}
        self.before_standing: list[Callable[[TaskRef], None]] = []  # may raise ProviderError
        # clear_label's points: "reread" (before it), "label" (the non-atomic window
        # between its final re-read and the removal); stray_labels': "listed".
        self.stray_hooks: dict[str, list[Callable[[TaskRef], None]]] = {}
        for task in tasks:
            self.add(task)

    @property
    def name(self) -> str:
        return self._name

    # -- test helpers ----------------------------------------------------

    def add(self, task: Task) -> None:
        if task.ref.provider != self._name:
            raise ValueError("task belongs to a different provider")
        self._tasks[task.ref] = _TrackedTask(task)

    def tracked(self, ref: TaskRef) -> _TrackedTask:
        return self._tasks[ref]

    def refs(self) -> tuple[TaskRef, ...]:
        return tuple(self._tasks)

    def add_retry_label(self, ref: TaskRef, by: str | None = "maintainer") -> None:
        self.retry_labels[ref] = by

    def claim_as(self, ref: TaskRef, worker: str, *, author: str | None = None) -> FakeClaim:
        """A claim object written by someone else (``author``, by default ``worker``)."""
        claim = FakeClaim(self._object_id(), worker, self._token(), author or worker)
        self._tasks[ref].claims.append(claim)
        self._tasks[ref].label = True
        return claim

    def forge(self, ref: TaskRef, *, token: str | None = None, author: str = "mallory") -> None:
        """A copy of this instance's marker, written by another account."""
        tracked = self._tasks[ref]
        tracked.claims.append(
            FakeClaim(self._object_id(), self._worker, token or self._token(), author)
        )

    def own_claims(self, ref: TaskRef) -> list[FakeClaim]:
        return [c for c in self._tasks[ref].claims if self._authentic(c)]

    def close(self, ref: TaskRef) -> None:
        self._tasks[ref].open = False

    def updates(self, ref: TaskRef) -> Sequence[str]:
        return tuple(self._tasks[ref].updates)

    def _object_id(self) -> str:
        return f"o-{next(self._ids)}"

    def _token(self) -> str:
        return f"t{next(self._tokens):031x}"

    def _authentic(self, claim: FakeClaim) -> bool:
        return claim.instance == self._worker and claim.author == self._identity

    def _human(self, tracked: _TrackedTask) -> bool:
        """A human claim: a human claim label, or an assignee where that is one."""
        return tracked.human or (tracked.assigned and self.skip_assigned)

    def _seen(self, ref: TaskRef, tracked: _TrackedTask) -> list[FakeClaim]:
        """The claim comments this read sees: another party's may lag (ADR-0026 §6)."""
        if self.hidden_others.get(ref, 0) > 0:
            self.hidden_others[ref] -= 1
            return [c for c in tracked.claims if self._authentic(c)]
        return list(tracked.claims)

    def _hook(self, point: str, claim: HeldClaim) -> None:
        for hook in list(self.hooks.get(point, ())):
            hook(claim)

    # -- TaskProvider ----------------------------------------------------

    def list_eligible(self) -> Sequence[Task]:
        return tuple(
            dataclasses.replace(t.task, retry_requested=ref in self.retry_labels)
            for ref, t in self._tasks.items()
            if t.open and not t.gone and t.eligible and not t.excluded and not self._human(t)
            and not t.label and not self._seen(ref, t)
        )  # fmt: skip

    def get(self, ref: TaskRef) -> Task | None:
        tracked = self._tasks.get(ref)
        return None if tracked is None or tracked.gone else tracked.task

    @property
    def retry_label(self) -> str:
        return "ilmar:retry"

    def take_retry_request(self, ref: TaskRef) -> RetryRequest | None:
        if ref not in self.retry_labels or ref not in {t.ref for t in self.list_eligible()}:
            return None
        by = self.retry_labels[ref]
        self._drop_retry_label(ref)
        return RetryRequest(self.retry_label, by)

    def _drop_retry_label(self, ref: TaskRef) -> None:
        if ref not in self.retry_labels:
            return
        if ref in self.retry_stuck:
            raise ProviderError("the retry label could not be removed")
        self._write("remove-retry-label", ref)
        del self.retry_labels[ref]

    def claim(self, ref: TaskRef) -> Claim:
        tracked = self._tasks.get(ref)
        if tracked is None or tracked.gone or not tracked.open:
            return Claim(ClaimOutcome.NOT_ELIGIBLE)
        seen = self._seen(ref, tracked)
        own = [c for c in seen if self._authentic(c)]
        if self._human(tracked) or len(own) != len(seen):
            return Claim(ClaimOutcome.CLAIMED_BY_OTHER)
        if own:
            self._drop_retry_label(ref)
            self._write("label", ref)
            tracked.label = True
            return Claim(ClaimOutcome.CLAIMED, own[0].token, own[0].object_id)
        if tracked.label:
            return Claim(ClaimOutcome.CLAIMED_BY_OTHER)
        if not tracked.eligible or tracked.excluded:
            return Claim(ClaimOutcome.NOT_ELIGIBLE)
        self._drop_retry_label(ref)
        claim = FakeClaim(self._object_id(), self._worker, self._token(), self._identity)
        self._write("post-claim", ref, claim.object_id)
        tracked.claims.append(claim)
        tracked.label = True
        return Claim(ClaimOutcome.CLAIMED, claim.token, claim.object_id)

    def release(self, ref: TaskRef) -> None:
        tracked = self._tasks.get(ref)
        if tracked is None or tracked.gone:
            return
        own = [c for c in tracked.claims if self._authentic(c)]
        for claim in own:
            self._write("delete-claim", ref, claim.object_id)
            tracked.claims.remove(claim)
        # With ours deleted (or already gone), Ilmar's label goes once no claim of
        # anyone remains; as on GitHub, a human claim keeps it only if ours was gone.
        if tracked.label and not tracked.claims and (own or not self._human(tracked)):
            self._write("unlabel", ref)
            tracked.label = False

    def post_update(self, ref: TaskRef, message: str) -> None:
        tracked = self._tasks.get(ref)
        if tracked is None or tracked.gone:
            raise ProviderError(f"unknown task {ref}")
        self._write("note", ref)
        tracked.updates.append(message)

    def standing(self, ref: TaskRef) -> TaskStanding:  # noqa: C901 - older than the size limit
        self.standing_reads.append(ref)
        for hook in list(self.before_standing):
            hook(ref)
        if ref in self.unreadable:
            raise ProviderError(f"cannot read {ref}")
        tracked = self._tasks.get(ref)
        if tracked is None or tracked.gone:
            return TaskStanding(Standing.GONE, "task-gone")
        lagging = self.lagging.get(ref, 0) > 0
        if lagging:
            self.lagging[ref] -= 1
        seen = self._seen(ref, tracked)
        own = [] if lagging else [c for c in seen if self._authentic(c)]
        others = [c for c in seen if not self._authentic(c)]
        reasons = set()
        if not tracked.open:
            reasons.add("task-closed")
        if not tracked.eligible:
            reasons.add("task-unlabelled")
        if tracked.excluded:
            reasons.add("task-excluded")
        if self._human(tracked):
            reasons.add("task-claimed-by-human")
        if others:
            reasons.add("task-claimed-by-other-instance")
        if not own:
            reasons.add("task-claim-lost")
        if reasons:
            return TaskStanding.decisive(reasons)
        first = own[0]
        return TaskStanding(
            Standing.HELD,
            claim=HeldClaim(ref, first.token, first.object_id),
            label_missing=not tracked.label,
        )

    def held_claims(self) -> Sequence[HeldClaim]:
        return tuple(
            HeldClaim(ref, c.token, c.object_id)
            for ref, t in self._tasks.items()
            if t.label and not t.gone
            for c in t.claims
            if self._authentic(c)
        )

    def release_claim(self, claim: HeldClaim) -> ReleaseResult:
        self._hook("reread", claim)
        tracked, found = self._object(claim)
        if found is None:
            result = ReleaseResult.ABSENT
        elif not self._still_ours(found, claim):
            return ReleaseResult.CHANGED
        else:
            self._hook("delete", claim)
            assert tracked is not None
            if found in tracked.claims:
                self._write("delete-claim", claim.ref, found.object_id)
                tracked.claims.remove(found)
            result = ReleaseResult.RELEASED
        self._hook("label", claim)
        tracked = self._tasks.get(claim.ref)
        remains = tracked is None or tracked.gone or bool(tracked.claims) or self._human(tracked)
        if tracked is not None and tracked.label and not remains:
            self._write("unlabel", claim.ref)
            tracked.label = False
        return result

    def restore_label(self, claim: HeldClaim) -> RestoreResult:
        self._hook("reread", claim)
        tracked, found = self._object(claim)
        if found is None:
            return RestoreResult.ABSENT
        if not self._still_ours(found, claim):
            return RestoreResult.CHANGED
        self._hook("label", claim)
        assert tracked is not None
        self._write("label", claim.ref)
        tracked.label = True
        return RestoreResult.RESTORED

    def stray_labels(self) -> Sequence[TaskRef]:
        self.stray_reads += 1
        if self.stray_unreadable:
            raise ProviderError("cannot list the claim label")
        listed = tuple(
            ref
            for ref, t in self._tasks.items()
            if t.label and not t.gone and not self._seen(ref, t) and not self._human(t)
        )
        for ref in listed:
            self._stray_hook("listed", ref)
        return listed

    def _stray_hook(self, point: str, ref: TaskRef) -> None:
        for hook in list(self.stray_hooks.get(point, ())):
            hook(ref)

    def clear_label(self, ref: TaskRef) -> ClearResult:
        self._stray_hook("reread", ref)
        tracked = self._tasks.get(ref)
        if tracked is None or tracked.gone or not tracked.label:
            return ClearResult.ABSENT
        if self._seen(ref, tracked) or self._human(tracked):
            return ClearResult.KEPT
        self._stray_hook("label", ref)  # the non-atomic window
        self._write("clear-label", ref)
        tracked.label = False
        return ClearResult.CLEARED

    def _object(self, claim: HeldClaim) -> tuple[_TrackedTask | None, FakeClaim | None]:
        tracked = self._tasks.get(claim.ref)
        if tracked is None or tracked.gone:
            return None, None
        found = next((c for c in tracked.claims if c.object_id == claim.object_id), None)
        return tracked, found

    def _still_ours(self, found: FakeClaim, claim: HeldClaim) -> bool:
        return self._authentic(found) and found.token == claim.claim_id

    def _write(self, what: str, ref: TaskRef, obj: str = "") -> None:
        self.writes.append((what, str(ref), obj))


ProgramHandler = Callable[[Sequence[str], float, Mapping[str, str]], CommandResult]


@dataclass
class _FakeContainer:
    spec: ContainerSpec
    handle: ContainerHandle
    owner: ResourceOwner | None
    running: bool = True


class FakeContainerRuntime:
    """Simulates a sandbox by interpreting a tiny command language.

    Supported ``argv`` forms:

    * ``["echo", text]`` prints ``text`` and a newline;
    * ``["exit", code]`` exits with ``int(code)``;
    * ``["sleep", seconds]`` takes ``float(seconds)`` of simulated time;
    * ``["write", relative_path, content]`` writes a file into the workspace;
    * ``[program, ...]`` for any program registered with :meth:`register`.
    """

    def __init__(self, *, name: str = "fake", allow_unrestricted_network: bool = False) -> None:
        self._name = name
        self._allow_unrestricted = allow_unrestricted_network
        self._ids = itertools.count(1)
        self._containers: dict[str, _FakeContainer] = {}  # by immutable id
        self._programs: dict[str, ProgramHandler] = {}
        self.fail_removal = False  # tests: removal after a timeout or stop is unconfirmed
        self.quarantined: set[DirectoryIdentity] = set()
        self.commands: list[tuple[str, tuple[str, ...]]] = []
        self.started_specs: list[ContainerSpec] = []  # every spec start() accepted, in order
        self.model_routes: dict[str, ModelAccess] = {}  # GATEWAY sandboxes, by id
        self.model_spends: dict[str, ModelSpend | Exception] = {}
        # Gateways that outlived their ended sandbox, by name, until removed.
        self.kept_gateways: dict[str, ResourceOwner | None] = {}
        """What ``model_spend`` reports for a GATEWAY sandbox, by name; by default
        nothing was spent. An exception is raised instead (an unreadable record)."""
        self.spend_reads: list[str] = []
        self.gateway_closes: list[str] = []  # every close_model_gateway call, by name
        self.closed_gateways: set[str] = set()
        self.close_failures: dict[str, Exception] = {}

    @property
    def name(self) -> str:
        return self._name

    # -- test helpers ----------------------------------------------------

    def register(self, program: str, handler: ProgramHandler) -> None:
        self._programs[program] = handler

    def create_foreign(self, spec: ContainerSpec, owner: ResourceOwner | None) -> ContainerHandle:
        """Simulate a container someone else created under ``spec.name``."""
        return self._create(spec, owner)

    # -- ContainerRuntime ------------------------------------------------

    def start(self, spec: ContainerSpec) -> ContainerHandle:  # noqa: C901 - older than the size limit
        if spec.network is NetworkPolicy.UNRESTRICTED and not self._allow_unrestricted:
            raise PolicyViolationError("unrestricted network is not permitted here")
        if not spec.host_workspace.is_dir():
            raise ProviderError(f"workspace does not exist: {spec.host_workspace}")
        info = spec.host_workspace.lstat()
        if (
            spec.host_workspace.is_symlink()
            or DirectoryIdentity(info.st_dev, info.st_ino) != spec.workspace_identity
        ):
            raise OwnershipConflictError(f"{spec.host_workspace} is not the recorded workspace")
        if spec.workspace_identity in self.quarantined:
            if self.fail_removal:
                raise ContainmentError(
                    f"{spec.host_workspace} is quarantined: an earlier sandbox on it could "
                    "not be confirmed removed",
                    container_id="",
                    name=spec.name,
                )
            for leftover in [c for c in self._containers.values()
                             if c.spec.workspace_identity == spec.workspace_identity]:  # fmt: skip
                del self._containers[leftover.handle.id]
            self.quarantined.discard(spec.workspace_identity)
        existing = self._by_name(spec.name)
        if existing is not None:
            if existing.owner != spec.owner:
                raise OwnershipConflictError(f"container {spec.name} is owned by someone else")
            del self._containers[existing.handle.id]
        self.started_specs.append(spec)
        return self._create(spec, spec.owner)

    def sandbox_parts(self, name: str) -> tuple[SandboxPart, ...]:
        found = self._by_name(name)
        if found is None:
            return ()
        return (SandboxPart("container", name, found.spec.owner),)

    def find(self, name: str) -> ContainerInfo | None:
        found = self._by_name(name)
        if found is None:
            return None
        return ContainerInfo(handle=found.handle, owner=found.owner, running=found.running)

    def run(  # noqa: C901 - older than the size limit
        self,
        handle: ContainerHandle,
        argv: Sequence[str],
        *,
        timeout_seconds: float,
        env: Mapping[str, str] | None = None,
        stop: StopSignal | None = None,
        idle_timeout_seconds: float | None = None,
        stdout_consumer: StreamConsumer | None = None,
    ) -> CommandResult:
        if idle_timeout_seconds is not None and (
            stdout_consumer is None or idle_timeout_seconds <= 0
        ):
            raise ValueError("idle_timeout_seconds must be positive and needs a stdout consumer")
        container = self._containers.get(handle.id)
        if container is None or not container.running:
            raise ProviderError(f"container is not running: {handle.id}")
        if stop is not None and stop.is_set():  # stopped before it started: nothing runs
            self._remove_after_kill(handle)
            return CommandResult(-9, "", "", 0.0, cancelled=True)
        self.commands.append((handle.id, tuple(argv)))
        if argv and argv[0] == "emit":
            lines, silence = parse_emit(argv)
            data, result = "".join(lines).encode(), CommandResult(0, "", "", silence)
        else:
            result = self._interpret(container.spec, argv, timeout_seconds, env, stop)
            data, silence = result.stdout.encode(), 0.0
        if stdout_consumer is not None and not result.ended_early:
            # The runtime keeps no standard output when a consumer takes it (ADR-0035).
            ended = consume(
                stdout_consumer,
                data,
                silence=silence,
                idle_timeout=idle_timeout_seconds,
                timeout=timeout_seconds,
            )
            flags = {
                "rejected": {"rejected": True},
                "stalled": {"stalled": True},
                "timed-out": {"timed_out": True},
            }.get(ended)
            result = (
                dataclasses.replace(result, stdout="")
                if flags is None
                else CommandResult(-9, "", result.stderr, result.duration_seconds, **flags)
            )
        elif argv and argv[0] == "emit" and silence >= timeout_seconds:
            result = CommandResult(-9, "", "", timeout_seconds, timed_out=True)
        elif argv and argv[0] == "emit":
            result = dataclasses.replace(result, stdout=data.decode())
        if result.ended_early:  # the whole container goes (port contract)
            self._remove_after_kill(handle)
        return result

    def _remove_after_kill(self, handle: ContainerHandle) -> None:
        """What a timeout or a stop does to the sandbox; ``fail_removal`` makes it
        unconfirmed, which is containment, not a result (port contract)."""
        if self.fail_removal:
            self.quarantined.add(self._containers[handle.id].spec.workspace_identity)
            raise ContainmentError(
                f"container {handle.name} could not be confirmed removed",
                container_id=handle.id,
                name=handle.name,
            )
        spec = self._containers.pop(handle.id).spec
        if spec.network is NetworkPolicy.GATEWAY:  # its record is not read yet
            self.kept_gateways[handle.name] = spec.owner

    def _interpret(  # noqa: C901 - older than the size limit
        self,
        spec: ContainerSpec,
        argv: Sequence[str],
        timeout_seconds: float,
        env: Mapping[str, str] | None,
        stop: StopSignal | None = None,
    ) -> CommandResult:
        if argv and argv[0] in self._programs:
            return self._programs[argv[0]](argv, timeout_seconds, dict(env or {}))
        match list(argv):
            case ["echo", text]:
                return CommandResult(0, f"{text}\n", "", 0.0)
            case ["exit", code]:
                return CommandResult(int(code), "", "", 0.0)
            case ["sleep", seconds]:
                duration = float(seconds)
                # Simulated time: the stop signal is looked at once per second.
                for second in range(int(min(duration, timeout_seconds)) + 1):
                    if stop is not None and stop.is_set():
                        return CommandResult(-9, "", "", float(second), cancelled=True)
                if duration > timeout_seconds:
                    return CommandResult(-9, "", "", timeout_seconds, timed_out=True)
                return CommandResult(0, "", "", duration)
            case ["write", relative, content]:
                target = (spec.host_workspace / relative).resolve()
                if not target.is_relative_to(spec.host_workspace.resolve()):
                    return CommandResult(1, "", "path escapes workspace\n", 0.0)
                target.parent.mkdir(parents=True, exist_ok=True)  # like an agent would
                target.write_text(content)
                return CommandResult(0, "", "", 0.0)
            case _:
                return CommandResult(127, "", f"unknown command: {argv!r}\n", 0.0)

    def is_running(self, handle: ContainerHandle) -> bool:
        container = self._containers.get(handle.id)
        return container is not None and container.running

    def close_model_gateway(self, name: str, *, owner: ResourceOwner) -> bool:
        """Stops the agent (kept, not removed) and closes the gateway, as Podman does.
        ``close_failures[name]`` is raised instead (an unconfirmed stop)."""
        self.gateway_closes.append(name)
        if isinstance(failure := self.close_failures.get(name), Exception):
            raise failure
        container = self._by_name(name)
        if container is None and name in self.kept_gateways:
            if self.kept_gateways[name] != owner:
                raise OwnershipConflictError(f"the gateway of {name} is owned by someone else")
        elif container is None or container.spec.network is not NetworkPolicy.GATEWAY:
            return False
        else:
            if container.spec.owner != owner:
                raise OwnershipConflictError(f"container {name} is owned by someone else")
            container.running = False
        self.closed_gateways.add(name)
        return True

    def model_spend(self, name: str, *, owner: ResourceOwner) -> ModelSpend:
        self.spend_reads.append(name)
        container = self._by_name(name)
        if container is None and name in self.kept_gateways:
            found_owner, running = self.kept_gateways[name], False
        elif container is None or container.spec.network is not NetworkPolicy.GATEWAY:
            raise ProviderError(f"no model gateway of this sandbox to read: {name}")
        else:
            found_owner, running = container.spec.owner, container.running
        if found_owner != owner:
            raise ProviderError("the gateway belongs to another owner")
        if running or name not in self.closed_gateways:
            raise ProviderError("the gateway wrote no final record: it may be incomplete")
        found = self.model_spends.get(name, ModelSpend(requests=0, charged_micros=0))
        if isinstance(found, Exception):
            raise found
        return found

    def model_access(self, handle: ContainerHandle) -> ModelAccess | None:
        container = self._containers.get(handle.id)
        if container is None or container.spec.network is not NetworkPolicy.GATEWAY:
            return None
        return self.model_routes.setdefault(
            handle.id, ModelAccess("http://10.89.0.2:8080", f"fake-gateway-token-{handle.id:0>16}")
        )

    def remove_owned(self, name: str, *, owner: ResourceOwner) -> bool:
        found = self._by_name(name)
        if found is None:
            if name not in self.kept_gateways:
                return False
            if self.kept_gateways[name] != owner:
                raise OwnershipConflictError(f"{name} is not owned by the recorded execution")
            del self.kept_gateways[name]
            return True
        if found.owner != owner:
            raise OwnershipConflictError(f"{name} is not owned by the recorded execution")
        del self._containers[found.handle.id]
        return True

    def stop(self, handle: ContainerHandle, *, owner: ResourceOwner) -> None:
        container = self._containers.get(handle.id)
        if container is None:
            return
        if container.owner != owner:
            raise OwnershipConflictError(f"container {handle.name} is owned by someone else")
        del self._containers[handle.id]

    # -- internals -------------------------------------------------------

    def _by_name(self, name: str) -> _FakeContainer | None:
        return next((c for c in self._containers.values() if c.handle.name == name), None)

    def _create(self, spec: ContainerSpec, owner: ResourceOwner | None) -> ContainerHandle:
        handle = ContainerHandle(runtime=self._name, id=f"fake-{next(self._ids)}", name=spec.name)
        self._containers[handle.id] = _FakeContainer(spec=spec, handle=handle, owner=owner)
        return handle


# ---------------------------------------------------------------------------
# Source control
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Entry:
    """One tracked path: a regular file (``data``) or a symlink (``link``)."""

    data: bytes | None = None
    link: str | None = None
    executable: bool = False


Tree = dict[str, _Entry]


@dataclass
class _ChangeRequestRecord:
    request: ChangeRequest
    title: str
    description: str
    ilmar_marker: bool
    checks: ChecksSummary = field(default_factory=lambda: ChecksSummary(CheckState.NONE))
    labels: set[str] = field(default_factory=set)
    state: ChangeRequestState = ChangeRequestState.OPEN


_MAX_UPDATES = 50  # as in the GitHub adapter (ADR-0048)


class FakeSourceControl:
    """An in-memory source-control platform with content-addressed revisions.

    It never runs git or anything else from a workspace, so it trivially
    satisfies the "nothing in the workspace is executed" rule; real adapters
    prove that rule against real git with the same contract.
    """

    MARKER = "<!-- ilmar -->"

    def __init__(self, *, name: str = "fake") -> None:
        self._name = name
        self.repository_ids: dict[str, int | RepositoryIdentity] | Exception = {}
        """``repository_id`` by slug; an exception is raised instead."""
        self._revisions: dict[str, Tree] = {}
        self._parents: dict[str, str | None] = {}
        self._second_parents: dict[str, str] = {}  # only merges have one
        self._frozen: set[str] = set()  # like refs/ilmar/candidates/* in the real adapter
        self._branches: dict[tuple[RepositoryRef, str], str] = {}
        self._change_requests: dict[tuple[RepositoryRef, str], _ChangeRequestRecord] = {}
        self._keys = itertools.count(1)
        self.pushes: list[tuple[RepositoryRef, str, str]] = []
        self._failure_outputs: dict[tuple[RepositoryRef, str], tuple[CheckOutput, ...]] = {}

    @property
    def name(self) -> str:
        return self._name

    # -- test helpers ----------------------------------------------------

    def seed(self, repository: RepositoryRef, branch: str, files: Mapping[str, str]) -> str:
        tree = {path: _Entry(data=text.encode()) for path, text in files.items()}
        revision = self._store(None, tree, "seed")
        self._branches[(repository, branch)] = revision
        return revision

    def push_external(
        self, repository: RepositoryRef, branch: str, files: Mapping[str, str]
    ) -> str:
        """Simulate someone else moving ``branch``."""
        base = self._branches[(repository, branch)]
        tree = dict(self._revisions[base])
        tree.update({path: _Entry(data=text.encode()) for path, text in files.items()})
        revision = self._store(base, tree, "external")
        self._branches[(repository, branch)] = revision
        return revision

    def update_from_base(self, repository: RepositoryRef, branch: str, *, base_branch: str) -> str:
        """Merge ``base_branch`` into ``branch`` as a merge commit, as the merge rule does."""
        current = self._branches[(repository, branch)]
        base = self._branches[(repository, base_branch)]
        tree = {**self._revisions[current], **self._revisions[base]}
        revision = self._store(current, tree, f"merge {base}")
        self._second_parents.setdefault(revision, base)
        self._branches[(repository, branch)] = revision
        return revision

    def open_foreign_change_request(self, repository: RepositoryRef, source_branch: str) -> None:
        request = ChangeRequest(
            repository=repository,
            key=str(next(self._keys)),
            url=f"https://example.invalid/cr/{source_branch}",
            source_branch=source_branch,
            target_branch="main",
        )
        self._change_requests[(repository, source_branch)] = _ChangeRequestRecord(
            request, "human title", "opened by a person", ilmar_marker=False
        )

    def set_failure_output(
        self, repository: RepositoryRef, revision: str, outputs: tuple[CheckOutput, ...]
    ) -> None:
        """What ``failure_output`` answers for ``revision``; nothing is set by default."""
        self._failure_outputs[(repository, revision)] = outputs

    def set_checks(self, change_request: ChangeRequest, summary: ChecksSummary) -> None:
        key = (change_request.repository, change_request.source_branch)
        self._change_requests[key].checks = summary

    def change_request_text(self, repository: RepositoryRef, source_branch: str) -> tuple[str, str]:
        record = self._change_requests[(repository, source_branch)]
        return record.title, record.description

    # -- SourceControlProvider -------------------------------------------

    def repository_identity(self, repository: RepositoryRef) -> RepositoryIdentity:
        if isinstance(self.repository_ids, Exception):
            raise self.repository_ids
        found = self.repository_ids.get(repository.slug)
        if found is None:
            raise ProviderError(f"unknown repository: {repository.slug}")
        return found if isinstance(found, RepositoryIdentity) else RepositoryIdentity(found)

    def branch_head(self, repository: RepositoryRef, branch: str) -> str | None:
        return self._branches.get((repository, branch))

    def checkout(
        self, repository: RepositoryRef, *, base_branch: str, branch: str, destination: Path
    ) -> str:
        if destination.exists():
            raise ProviderError(f"destination exists: {destination}")
        head = self._branches.get((repository, branch)) or self._branches.get(
            (repository, base_branch)
        )
        if head is None:
            raise ProviderError(f"unknown base branch: {base_branch}")
        self._materialise(self._revisions[head], destination)
        return head

    def freeze_candidate(
        self, repository: RepositoryRef, *, base_revision: str, workspace: Path, message: str
    ) -> CandidateRevision:
        base = self._revisions.get(base_revision)
        if base is None:
            raise ProviderError(f"unknown base revision: {base_revision}")
        tree = _read_tree(workspace)
        changed = sorted(path for path in set(base) | set(tree) if base.get(path) != tree.get(path))
        revision = self._store(base_revision, tree, message)
        self._frozen.add(revision)
        return CandidateRevision(revision, base_revision, tuple(changed))

    def load_candidate(
        self, repository: RepositoryRef, *, base_revision: str, revision: str
    ) -> CandidateRevision:
        tree, base = self._revisions.get(revision), self._revisions.get(base_revision)
        if (
            revision not in self._frozen
            or tree is None
            or base is None
            or self._parents.get(revision) != base_revision
        ):
            raise CandidateRejectedError(f"{revision} is not a candidate frozen on {base_revision}")
        changed = sorted(path for path in set(base) | set(tree) if base.get(path) != tree.get(path))
        return CandidateRevision(revision, base_revision, tuple(changed))

    def checkout_revision(
        self, repository: RepositoryRef, *, revision: str, destination: Path
    ) -> None:
        if destination.exists():
            raise ProviderError(f"destination exists: {destination}")
        tree = self._revisions.get(revision)
        if tree is None:
            raise ProviderError(f"unknown revision: {revision}")
        self._materialise(tree, destination)

    def publish_revision(
        self,
        repository: RepositoryRef,
        *,
        revision: str,
        branch: str,
        expected_head: str | None,
    ) -> None:
        if revision not in self._revisions:
            raise ProviderError(f"unknown revision: {revision}")
        head = self._branches.get((repository, branch))
        if head == revision:
            return
        if head != expected_head:
            raise LeaseConflictError(f"{branch} is at {head}, expected {expected_head}")
        if head is not None and not self._descends_from(revision, head):
            raise NonFastForwardError(f"{revision} does not descend from {branch} at {head}")
        self._branches[(repository, branch)] = revision
        self.pushes.append((repository, branch, revision))

    def upsert_change_request(self, spec: ChangeRequestSpec) -> ChangeRequest:
        key = (spec.repository, spec.source_branch)
        record = self._change_requests.get(key)
        if record is not None and record.state is not ChangeRequestState.OPEN:
            record = None  # like GitHub: only open change requests are updated
        description = f"{spec.description}\n\n{self.MARKER} task={spec.task}"
        if record is not None:
            if not record.ilmar_marker:
                raise OwnershipConflictError(
                    f"change request on {spec.source_branch} was not opened by Ilmar"
                )
            record.title, record.description = spec.title, description
            record.labels |= set(spec.labels)
            record.request = dataclasses.replace(
                record.request, labels=tuple(sorted(record.labels))
            )
            return record.request
        request = ChangeRequest(
            repository=spec.repository,
            key=str(next(self._keys)),
            url=f"https://example.invalid/cr/{spec.source_branch}",
            source_branch=spec.source_branch,
            target_branch=spec.target_branch,
            labels=tuple(sorted(set(spec.labels))),
        )
        self._change_requests[key] = _ChangeRequestRecord(
            request, spec.title, description, ilmar_marker=True, labels=set(spec.labels)
        )
        return request

    def add_labels(self, change_request: ChangeRequest, labels: Sequence[str]) -> None:
        record = self._change_requests[(change_request.repository, change_request.source_branch)]
        record.labels |= set(labels)
        record.request = dataclasses.replace(record.request, labels=tuple(sorted(record.labels)))

    def finish_change_request(self, change_request: ChangeRequest, *, merged: bool) -> None:
        """Simulate a human merging or closing a change request."""
        key = (change_request.repository, change_request.source_branch)
        self._change_requests[key].state = (
            ChangeRequestState.MERGED if merged else ChangeRequestState.CLOSED
        )

    def change_request_state(self, change_request: ChangeRequest) -> ChangeRequestState:
        record = self._change_requests.get(
            (change_request.repository, change_request.source_branch)
        )
        if record is None or record.request.key != change_request.key:
            raise ProviderError(f"unknown change request: {change_request.key}")
        return record.state

    def checks(self, change_request: ChangeRequest) -> ChecksSummary:
        record = self._change_requests.get(
            (change_request.repository, change_request.source_branch)
        )
        if record is None or record.request.key != change_request.key:
            raise ProviderError(f"unknown change request: {change_request.key}")
        return record.checks

    def failure_output(
        self, repository: RepositoryRef, *, revision: str
    ) -> tuple[CheckOutput, ...]:
        return self._failure_outputs.get((repository, revision), ())

    def only_updates_since(
        self, repository: RepositoryRef, *, published: str, head: str, base_branch: str
    ) -> bool:
        base = self._branches.get((repository, base_branch))
        if base is None or published not in self._revisions or head not in self._revisions:
            return False
        current = head
        for _ in range(_MAX_UPDATES + 1):
            if current == published:
                return True
            first, second = self._parents.get(current), self._second_parents.get(current)
            if first is None or second is None or not self._is_ancestor(second, base):
                return False
            current = first
        return False

    # -- internals -------------------------------------------------------

    def _is_ancestor(self, candidate: str, revision: str) -> bool:
        pending, seen = [revision], set()
        while pending:
            current = pending.pop()
            if current == candidate:
                return True
            if current not in seen:
                seen.add(current)
                parents = (self._parents.get(current), self._second_parents.get(current))
                pending.extend(p for p in parents if p is not None)
        return False

    def _store(self, parent: str | None, tree: Tree, message: str) -> str:
        digest = hashlib.sha256()
        digest.update(f"{parent}\0{message}\0".encode())
        for path in sorted(tree):
            entry = tree[path]
            digest.update(path.encode() + b"\0")
            digest.update(b"L" + entry.link.encode() if entry.link is not None else b"F")
            digest.update(hashlib.sha256(entry.data or b"").digest())
            digest.update(b"x" if entry.executable else b"-")
        revision = digest.hexdigest()[:40]
        self._revisions.setdefault(revision, dict(tree))
        self._parents.setdefault(revision, parent)
        return revision

    def _descends_from(self, revision: str, ancestor: str) -> bool:
        current: str | None = revision
        while current is not None:
            if current == ancestor:
                return True
            current = self._parents.get(current)
        return False

    @staticmethod
    def _materialise(tree: Tree, destination: Path) -> None:
        destination.mkdir(parents=True)
        for path, entry in sorted(tree.items()):
            target = destination / path
            target.parent.mkdir(parents=True, exist_ok=True)
            if entry.link is not None:
                target.symlink_to(entry.link)
            else:
                target.write_bytes(entry.data or b"")
                target.chmod(0o755 if entry.executable else 0o644)


def _read_tree(workspace: Path) -> Tree:  # noqa: C901 - older than the size limit
    """Read a workspace as plain data: never follow links, never execute anything."""
    tree: Tree = {}
    for directory, subdirs, files in os.walk(workspace, followlinks=False):
        relative_dir = Path(directory).relative_to(workspace)
        if relative_dir == Path("."):
            subdirs[:] = [d for d in subdirs if d != ".git"]
            files[:] = [f for f in files if f != ".git"]
        for name in [*subdirs, *files]:
            if name == ".git":
                raise CandidateRejectedError(f"nested repository at {relative_dir / name}")
        for name in list(subdirs):
            if (Path(directory) / name).is_symlink():
                subdirs.remove(name)
                files.append(name)
        for name in files:
            full = Path(directory) / name
            relative = (relative_dir / name).as_posix()
            info = full.lstat()
            if stat.S_ISLNK(info.st_mode):
                tree[relative] = _Entry(link=os.readlink(full))
            elif stat.S_ISREG(info.st_mode):
                tree[relative] = _Entry(
                    data=full.read_bytes(), executable=bool(info.st_mode & 0o111)
                )
            else:
                raise CandidateRejectedError(f"special file not allowed: {relative}")
    return tree


# ---------------------------------------------------------------------------
# Agent runner
# ---------------------------------------------------------------------------


class FakeAgentRunner:
    """Runs a ``fake-agent`` program in the container and parses its JSON result.

    The fake agent prints one JSON object on its last stdout line:
    ``{"type": "result", "is_error": bool, "summary": str}``. COMPLETED needs
    both exit status 0 and a parsed, non-error result (F-021).
    """

    PROGRAM = "fake-agent"

    @property
    def name(self) -> str:
        return "fake"

    def run(
        self,
        runtime: ContainerRuntime,
        container: ContainerHandle,
        request: AgentRequest,
        *,
        stop: StopSignal | None = None,
    ) -> AgentResult:
        result = runtime.run(
            container,
            [self.PROGRAM, "--print", request.instructions],
            timeout_seconds=request.timeout_seconds,
            stop=stop,
        )
        if result.cancelled:
            return AgentResult(AgentOutcome.CANCELLED, "agent stopped on request", None)
        if result.timed_out:
            return AgentResult(AgentOutcome.TIMED_OUT, "agent timed out", result.exit_code)
        if result.stalled:
            return AgentResult(AgentOutcome.STALLED, "agent showed no progress", result.exit_code)
        parsed = _parse_result(result.stdout)
        if parsed is None:
            return AgentResult(AgentOutcome.FAILED, "no structured result", result.exit_code)
        is_error, summary = parsed
        ok = result.exit_code == 0 and not is_error
        outcome = AgentOutcome.COMPLETED if ok else AgentOutcome.FAILED
        return AgentResult(outcome, summary, result.exit_code)


def _parse_result(stdout: str) -> tuple[bool, str] | None:
    lines = [line for line in stdout.splitlines() if line.strip()]
    if not lines:
        return None
    try:
        data = json.loads(lines[-1])
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or data.get("type") != "result":
        return None
    is_error, summary = data.get("is_error"), data.get("summary")
    if not isinstance(is_error, bool) or not isinstance(summary, str):
        return None
    return is_error, summary

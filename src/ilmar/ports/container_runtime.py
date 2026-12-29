# SPDX-License-Identifier: Apache-2.0
"""Port for isolated execution environments."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Protocol

from ilmar.domain.budget import ModelSpend
from ilmar.domain.workspace import (
    CommandResult,
    ContainerHandle,
    ContainerInfo,
    ContainerSpec,
    ModelAccess,
    ResourceOwner,
    SandboxPart,
    StopSignal,
    StreamVerdict,
)


class StreamConsumer(Protocol):
    """Takes a command's standard output as it arrives (ADR-0035 §8).

    Called from one reader thread at a time, never concurrently. It must keep
    its own state bounded, whatever the stream's length.
    """

    def feed(self, chunk: bytes) -> StreamVerdict: ...

    def close(self) -> StreamVerdict:
        """The stream ended (the command exited or was ended)."""
        ...


class ContainerRuntime(Protocol):
    """Starts sandboxes and runs commands in them.

    Contract (see ``tests/contracts/container_runtime.py``):

    * Containers carry their ``ResourceOwner``. Replacing or removing one
      requires presenting an equal owner; otherwise ``OwnershipConflictError``
      is raised and the container is left untouched (ADR-0012).
    * Operations act on ``ContainerHandle.id``, never on the name, so a
      container that was replaced in between is not affected.
    * ``run`` reports the command's exit code and output; a non-zero exit is a
      normal result, not an exception.
    * A command that exceeds ``timeout_seconds`` is reported with
      ``timed_out=True``, and the whole container is stopped and removed: a
      runtime cannot always find every process a command started, and nothing
      may keep writing to the workspace afterwards (ADR-0014). The handle is
      stale from then on. If removal of the container, or of any resource the
      runtime created for it (such as an egress proxy or network), cannot be
      confirmed, ``run`` raises ``ContainmentError`` instead. The runtime then
      refuses to mount that workspace again, under any container name, until a
      later ``stop`` or ``start`` confirms every one of them is gone. ``stop``
      reports a partial teardown the same way.
    * A ``stop`` signal that is set before or while a command runs (checked at
      least once a second) is handled **exactly like a timeout**: only the
      runtime's own client process group is killed, the whole sandbox with its
      companion resources is removed by the id the handle holds, and the result
      has ``cancelled=True``. An unconfirmed removal raises ``ContainmentError``
      and quarantines the workspace, as on a timeout. A signal set before the
      command starts runs nothing. A signal that is never set changes nothing.
    * One exception to "the whole sandbox": when ``run`` ends a ``GATEWAY``
      sandbox early (timeout, stop, stall or rejected stream), only the
      sandbox's own container goes. Its gateway and private network stay, so
      that the spend can still be read (ADR-0039): ``close_model_gateway`` and
      ``model_spend`` work as after a normal run, and ``remove_owned`` removes
      what is left.
    * ``NetworkPolicy.UNRESTRICTED`` is refused with ``PolicyViolationError``
      unless the runtime was explicitly configured to permit it (a trusted or
      development deployment). A ``ContainerSpec`` alone never grants it.
    * ``stop`` is idempotent and removes the container. ``is_running`` is
      ``False`` afterwards, and ``run`` raises ``ProviderError``.
    * Only ``spec.host_workspace`` is shared with the host, and only if it
      still has ``spec.workspace_identity``. Otherwise ``start`` raises
      ``OwnershipConflictError`` and starts nothing.
    """

    @property
    def name(self) -> str: ...

    def start(self, spec: ContainerSpec) -> ContainerHandle:
        """Create and start ``spec.name`` owned by ``spec.owner``.

        If a container with that name exists and is owned by ``spec.owner``, it
        is removed and replaced. If it has any other owner, or none,
        ``OwnershipConflictError`` is raised and nothing changes.

        With ``spec.lifetime_seconds`` set, the runtime stops the container (and
        anything it started for it) no later than that long after it starts. The
        runtime enforces this on its own side: it must hold even if the calling
        process is killed (ADR-0029 §1). A runtime that cannot do this raises
        ``ProviderError`` instead of starting the container.

        Each of ``spec.sealed_paths`` becomes an empty directory that processes
        in the container can neither remove nor rename, and, unless it is
        writable, cannot create anything in (ADR-0036). A runtime that cannot
        seal them raises ``ProviderError`` instead of starting the container.
        """
        ...

    def find(self, name: str) -> ContainerInfo | None:
        """Look up a container by name, running or not."""
        ...

    def run(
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
        """Run ``argv`` in the container with ``env`` added for this command only.

        ``stop``: see the contract above.

        ``stdout_consumer`` (ADR-0035 §4, §8): every byte of standard output is
        given to ``consumer.feed`` as it is read, and ``consumer.close`` is called
        once at its end. The runtime then keeps **no** standard-output text
        (``CommandResult.stdout`` is empty). A ``VIOLATION`` verdict ends the
        command at once, as a timeout does, and the result is ``rejected``.
        ``idle_timeout_seconds`` needs a consumer: when no ``PROGRESS`` verdict
        arrives for that long (counted from the start), the command is ended the
        same way and the result is ``stalled``. Whichever ending comes first wins.

        ``env`` is where a credential goes (the model key: ADR-0006). An adapter
        must keep it out of anything the runtime persists or shows: not the
        command line, not a file, not the runtime's own records of the command
        (ADR-0023). ``ContainerSpec.env``, by contrast, becomes part of the
        container's definition and never carries a secret.
        """
        ...

    def is_running(self, handle: ContainerHandle) -> bool: ...

    def model_access(self, handle: ContainerHandle) -> ModelAccess | None:
        """How the ``GATEWAY`` sandbox ``handle`` reaches the model (ADR-0037 §1).

        ``None`` for any other sandbox, and for one this runtime object did not
        start: the throwaway token lives only in the memory of the runtime that
        made it, so a restarted coordinator cannot reuse a sandbox's route. The
        caller passes the token only through ``run(env=...)``.
        """
        ...

    def close_model_gateway(self, name: str, *, owner: ResourceOwner) -> bool:
        """Quiesce the ``GATEWAY`` sandbox ``name`` before its spend is read (ADR-0039).

        Stops the sandbox's own container, so the agent can send nothing more,
        and confirms it stopped; the sandbox is not removed. Then tells the
        sandbox's gateway to admit nothing more and, once requests in flight
        have settled or a bounded drain has passed, to write its final record.

        Works from durable data (the name and owner in the ledger), so a
        restarted coordinator can do it. Idempotent. Returns ``False`` if the
        sandbox has no gateway (any more).

        * ``OwnershipConflictError`` if either container has another owner;
          nothing is touched.
        * ``ContainmentError`` if the stop cannot be confirmed.
        """
        ...

    def model_spend(self, name: str, *, owner: ResourceOwner) -> ModelSpend:
        """What the ``GATEWAY`` sandbox ``name``'s gateway settled for its model
        requests, read from the gateway's own record (its log, kept until the
        sandbox is removed). Called after ``close_model_gateway`` and before the
        sandbox is removed, also by a restarted coordinator. Changes nothing.

        Waits a bounded time for the gateway's final record. Raises
        ``ProviderError`` unless the record is complete and consistent: the
        agent's container still running, no gateway owned by ``owner``, a line
        that does not parse, missing lines, a gateway that restarted, or no
        final record in time. The caller then treats the spend as uncertain."""
        ...

    def sandbox_parts(self, name: str) -> tuple[SandboxPart, ...]:
        """Every part of the sandbox ``name`` that still exists, whoever owns it:
        its container, any sidecar, its network (ADR-0042). Empty when none
        remains. Changes nothing; raises ``ProviderError`` when it cannot tell."""
        ...

    def remove_owned(self, name: str, *, owner: ResourceOwner) -> bool:
        """Remove the sandbox named ``name`` and everything that belongs to it (ADR-0022).

        Works from durable data only (the name and the owner recorded in the
        ledger), so a restarted coordinator can clean up what a crashed one
        left. It removes the container *and* any companion resources the
        runtime created for it (for Podman: the egress proxy and the network).

        * Returns ``False`` if nothing with that name exists, ``True`` after
          removing something.
        * Fails closed before touching anything: if any of those resources
          carries another owner, or no complete owner, or a name matches more
          than one resource, ``OwnershipConflictError`` is raised and all are
          left as they are.
        * Raises ``ContainmentError`` if a removal cannot be confirmed.
        """
        ...

    def stop(self, handle: ContainerHandle, *, owner: ResourceOwner) -> None:
        """Stop and remove the container ``handle.id`` if it is owned by ``owner``.

        Idempotent if the container no longer exists. A different owner raises
        ``OwnershipConflictError`` and the container is left untouched.
        """
        ...

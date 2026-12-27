# SPDX-License-Identifier: Apache-2.0
"""Port for issue trackers and other sources of work."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from ilmar.domain.tasks import (
    Claim,
    ClearResult,
    HeldClaim,
    ReleaseResult,
    RestoreResult,
    RetryRequest,
    Task,
    TaskRef,
    TaskStanding,
)


class TaskProvider(Protocol):
    """Discovers tasks and manages their lifecycle on the tracker.

    Contract (see ``tests/contracts/task_provider.py``):

    * ``list_eligible`` returns only tasks this factory may start. A task that
      is claimed by someone else is not eligible.
    * ``claim`` is idempotent for the claimant: claiming a task already held by
      this factory returns ``CLAIMED`` again, with the same claim id.
    * ``release`` is idempotent and makes a claimed task eligible again unless
      it became ineligible for another reason.
    * A claim counts as this factory's only when it is authentic: written by
      the provider's own identity and naming this instance (ADR-0026 §6).
    * ``standing`` and ``held_claims`` never write, and every call reads the
      tracker afresh: no response is reused across calls (ADR-0026 §1).
      Uncertainty raises ``ProviderError``; it is never an outcome.
    * ``release_claim`` and ``restore_label`` act on exactly the one claim
      object they are given, re-read by its id first (ADR-0026 §5).
    * ``stray_labels`` never writes and reads afresh; ``clear_label`` re-reads
      the issue and removes only the claim label, and only if no claim of
      anyone and no human claim is present (ADR-0027 §1).
    * ``list_eligible`` marks a task that carries the retry label.
      ``take_retry_request`` re-reads the task, removes that label, confirms it
      is gone and only then returns the request; ``claim`` removes it too, so
      a label seen after a failed execution was added after it (ADR-0052).
    * Every ``TaskRef`` this provider returns has ``provider == self.name``.
    """

    @property
    def name(self) -> str: ...

    def list_eligible(self) -> Sequence[Task]: ...

    def get(self, ref: TaskRef) -> Task | None:
        """Return the task, or ``None`` if it no longer exists."""
        ...

    @property
    def retry_label(self) -> str:
        """The label a person adds to ask for a failed task to be tried again."""
        ...

    def take_retry_request(self, ref: TaskRef) -> RetryRequest | None:
        """Remove the retry label from an eligible task and report it; ``None``
        if there is none to take. Raises if the label cannot be confirmed gone."""
        ...

    def claim(self, ref: TaskRef) -> Claim: ...

    def release(self, ref: TaskRef) -> None: ...

    def post_update(self, ref: TaskRef, message: str) -> None:
        """Leave a human-readable progress note on the task."""
        ...

    def standing(self, ref: TaskRef) -> TaskStanding:
        """Whether the task is still wanted and held by this instance; read-only."""
        ...

    def held_claims(self) -> Sequence[HeldClaim]:
        """Every task on which this instance holds an authentic claim; read-only."""
        ...

    def release_claim(self, claim: HeldClaim) -> ReleaseResult:
        """Delete exactly ``claim``'s object if it is still this instance's
        authentic claim with that token; then drop the claim label only if no
        claim of anyone remains."""
        ...

    def stray_labels(self) -> Sequence[TaskRef]:
        """Tasks carrying the claim label with no claim comment of anyone and no
        human claim; read-only (ADR-0027 §1)."""
        ...

    def clear_label(self, ref: TaskRef) -> ClearResult:
        """Remove only the claim label, after a fresh re-read finds no claim of
        anyone and no human claim (ADR-0027 §1)."""
        ...

    def restore_label(self, claim: HeldClaim) -> RestoreResult:
        """Add only the claim label beside exactly ``claim``'s object, if it is
        still this instance's authentic claim with that token."""
        ...

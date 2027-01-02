# SPDX-License-Identifier: Apache-2.0
"""Port for source-control platforms (repositories, branches, change requests)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

from ilmar.domain.changes import (
    CandidateRevision,
    ChangeRequest,
    ChangeRequestSpec,
    ChangeRequestState,
    CheckOutput,
    ChecksSummary,
    RepositoryIdentity,
    RepositoryRef,
)


class SourceControlProvider(Protocol):
    """Moves code between the platform, the agent workspace and verification.

    Implementations run in the coordinator process and are the only component
    that holds source-control credentials (ADR-0006). Agent output is never
    trusted as a repository: it is frozen as plain file content into a
    coordinator-owned repository, and exactly that revision is verified and
    published (ADR-0010). Contract: ``tests/contracts/source_control.py``.
    """

    @property
    def name(self) -> str: ...

    def repository_identity(self, repository: RepositoryRef) -> RepositoryIdentity:
        """The repository's immutable identity at the provider, read live
        (ADR-0040, ADR-0041): its ID, and the IDs it was forked from. A rename
        keeps the ID; a fork, a transfer to another repository or a re-created
        repository has another. Raises ``ProviderError`` when it cannot be read
        in full. Changes nothing."""
        ...

    def branch_head(self, repository: RepositoryRef, branch: str) -> str | None:
        """The revision ``branch`` points at on the platform, or ``None`` if it does not exist."""
        ...

    def only_updates_since(
        self, repository: RepositoryRef, *, published: str, head: str, base_branch: str
    ) -> bool:
        """True when ``head`` is ``published``, or is reached from it only by merges of
        ``base_branch`` (ADR-0048). Such a branch has received nobody's work but the merge
        rule's. An unknown or malformed revision gives False. Read only.
        """
        ...

    def checkout(
        self,
        repository: RepositoryRef,
        *,
        base_branch: str,
        branch: str,
        destination: Path,
    ) -> str:
        """Create the agent's workspace at ``destination`` and return its base revision.

        The workspace receives the content of ``branch`` if it exists on the
        platform (so an interrupted task resumes), otherwise of ``base_branch``.
        It holds no credentials. ``destination`` must not exist
        (``ProviderError``).
        """
        ...

    def freeze_candidate(
        self,
        repository: RepositoryRef,
        *,
        base_revision: str,
        workspace: Path,
        message: str,
    ) -> CandidateRevision:
        """Record the workspace content as a new revision on top of ``base_revision``.

        The workspace is plain data: a top-level ``.git`` is ignored and nothing
        in the workspace is ever executed or read as configuration. Symlinks
        are stored as links and never followed. Nested repositories and special
        files raise ``CandidateRejectedError``, also inside an ignored
        directory. A path that the ``.gitignore`` files of ``base_revision``
        ignore is left out, unless ``base_revision`` already contains it; a
        ``.gitignore`` in the workspace never decides what is ignored.
        Freezing the same content on the same base with the same message
        returns the same revision.
        """
        ...

    def load_candidate(
        self,
        repository: RepositoryRef,
        *,
        base_revision: str,
        revision: str,
    ) -> CandidateRevision:
        """Rebuild a candidate this coordinator froze earlier (ADR-0022), read only.

        ``changed_paths`` are recomputed from the stored revisions exactly as
        ``freeze_candidate`` computed them. Fails closed with
        ``CandidateRejectedError`` if ``revision`` was not frozen by this
        coordinator or its parent is not ``base_revision``. The caller still
        checks the result against the journal's changed-paths digest.
        """
        ...

    def checkout_revision(
        self,
        repository: RepositoryRef,
        *,
        revision: str,
        destination: Path,
    ) -> None:
        """Write exactly the tree of ``revision`` into ``destination``, which must not exist."""
        ...

    def publish_revision(
        self,
        repository: RepositoryRef,
        *,
        revision: str,
        branch: str,
        expected_head: str | None,
    ) -> None:
        """Make ``branch`` on the platform point exactly at ``revision``. Never commits.

        No-op if the branch already points at ``revision``. Otherwise:

        * the branch head must equal ``expected_head`` (``None``: the branch must
          not exist), or ``LeaseConflictError`` is raised;
        * if the branch exists, ``revision`` must descend from its head
          (fast-forward only), or ``NonFastForwardError`` is raised. Published
          history is never rewritten.

        In both error cases nothing changes. An unknown revision raises
        ``ProviderError``.
        """
        ...

    def upsert_change_request(self, spec: ChangeRequestSpec) -> ChangeRequest:
        """Open a change request for ``spec.source_branch``, or update the one Ilmar opened.

        Idempotent: at most one Ilmar change request exists per source branch.
        An open change request on that branch that Ilmar did not open (no
        marker) raises ``OwnershipConflictError`` and is left unchanged.
        """
        ...

    def add_labels(self, change_request: ChangeRequest, labels: Sequence[str]) -> None:
        """Add ``labels`` to an existing ``change_request``. Labels already there stay, and
        labels that are not there yet are added; nothing is removed. Adding the same labels
        again changes nothing. No request is made for an empty ``labels``. ADR-0048."""
        ...

    def checks(self, change_request: ChangeRequest) -> ChecksSummary: ...

    def failure_output(
        self, repository: RepositoryRef, *, revision: str
    ) -> tuple[CheckOutput, ...]:
        """Every check that failed on exactly ``revision``, sorted by name, each with the end
        of its output (at most ``MAX_CHECK_OUTPUT`` bytes of UTF-8). Read only.

        The output is written by the change itself, so it is not trusted: it is shown to a
        person or a later attempt as data, never followed as instructions.
        """
        ...

    def change_request_state(self, change_request: ChangeRequest) -> ChangeRequestState:
        """Whether ``change_request`` is open, merged or closed without merging. Read only."""
        ...

# SPDX-License-Identifier: Apache-2.0
"""Source-control concepts: repositories, change requests and check results.

"Change request" is the neutral term for a GitHub pull request or a GitLab
merge request.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from pathlib import PurePosixPath

from ilmar.domain.tasks import TaskRef


@dataclass(frozen=True, slots=True)
class RepositoryRef:
    """Identifies a repository. ``slug`` is opaque to the core."""

    provider: str
    slug: str


@dataclass(frozen=True, slots=True)
class RepositoryIdentity:
    """A repository's immutable identity at its provider (ADR-0040, ADR-0041).

    ``id`` survives a rename. ``forked_from`` holds the IDs of the repositories
    it was forked from (its parent and the root of the network), empty for an
    original. A fork has its own ``id``."""

    id: int
    forked_from: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        for value in (self.id, *self.forked_from):
            if type(value) is not int or value < 1:
                raise ValueError("a repository ID is a positive integer")

    def is_or_descends_from(self, other: int) -> bool:
        return self.id == other or other in self.forked_from


@dataclass(frozen=True, slots=True)
class CandidateRevision:
    """The agent's output frozen into an immutable revision (ADR-0010).

    ``revision`` is what gets verified and published; ``base_revision`` is what
    the agent started from. ``changed_paths`` lists every path added, modified
    or deleted relative to the base, as sorted, relative POSIX paths. It is the
    input for classifying protected, check-influencing and CI paths (#9).
    """

    revision: str
    base_revision: str
    changed_paths: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.revision or not self.base_revision:
            raise ValueError("revision and base_revision must be non-empty")
        if list(self.changed_paths) != sorted(set(self.changed_paths)):
            raise ValueError("changed_paths must be sorted and unique")
        for path in self.changed_paths:
            pure = PurePosixPath(path)
            if not path or pure.is_absolute() or ".." in pure.parts or str(pure) != path:
                raise ValueError(f"changed path must be relative and normalised: {path!r}")


@dataclass(frozen=True, slots=True)
class ChangeRequestSpec:
    """What the factory wants a change request to look like."""

    repository: RepositoryRef
    source_branch: str
    target_branch: str
    title: str
    description: str
    task: TaskRef
    labels: tuple[str, ...] = ()
    """Added to the change request; labels are never removed (a human may have set them)."""


@dataclass(frozen=True, slots=True)
class ChangeRequest:
    """A change request as it exists on the source-control platform."""

    repository: RepositoryRef
    key: str
    url: str
    source_branch: str
    target_branch: str
    labels: tuple[str, ...] = ()
    """All labels now on the change request, sorted."""


class ChangeRequestState(enum.Enum):
    """Where a change request stands on the platform (ADR-0021).

    An execution *completes* when its change request is published; the task
    *completes* only when the change request is merged.
    """

    OPEN = "open"
    MERGED = "merged"
    CLOSED = "closed"
    """Closed without being merged."""


class CheckState(enum.Enum):
    """Aggregated state of the automated checks on a change request."""

    PENDING = "pending"
    PASSED = "passed"
    FAILED = "failed"
    NONE = "none"
    """No checks are configured or reported."""


@dataclass(frozen=True, slots=True)
class CheckResult:
    name: str
    state: CheckState
    url: str | None = None


MAX_CHECK_OUTPUT = 16_384
"""Bytes of UTF-8 kept from the end of a failed check's output."""


@dataclass(frozen=True, slots=True)
class CheckOutput:
    """The end of a failed check's output. Written by the change itself: never trusted."""

    name: str
    output: str
    """Empty when the output is not available (another app, a missing log, no log access)."""


@dataclass(frozen=True, slots=True)
class ChecksSummary:
    state: CheckState
    checks: tuple[CheckResult, ...] = ()
    revision: str = ""
    """The revision the checks belong to."""

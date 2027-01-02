# SPDX-License-Identifier: Apache-2.0
"""When the last correction did not help, Ilmar says so once (ADR-0048, #362).

The helpers are those of ``test_corrections.py``, copied because test modules
cannot import each other. The labels are recorded by wrapping ``add_labels`` of the fake, so
the calls still happen.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from coordinator_support import REPO, Setup, make_setup, task
from ilmar.core.worker import REVIEW_LABEL
from ilmar.domain.changes import ChangeRequest, CheckResult, ChecksSummary, CheckState
from ilmar.domain.ledger import Resource, ResourceKind, ResourceStatus

FAILED_CHECK = (CheckResult("ci", CheckState.FAILED),)


def change_requests(setup: Setup) -> list[Resource]:
    """The active change requests, oldest first."""
    return [
        r
        for r in setup.store.resources(statuses={ResourceStatus.ACTIVE})
        if r.kind is ResourceKind.CHANGE_REQUEST
    ]


def answer(
    setup: Setup,
    resource: Resource,
    checks: Sequence[CheckResult],
    revision: str | None = None,
) -> None:
    """What the platform says about the checks of ``resource``'s change request."""
    execution = setup.store.get(resource.execution_id)
    assert execution is not None
    assert execution.candidate_revision is not None
    request = ChangeRequest(REPO, resource.identity or "", "", resource.name, "main")
    summary = ChecksSummary(
        CheckState.FAILED, tuple(checks), revision or execution.candidate_revision
    )
    setup.scm.set_checks(request, summary)


def ready(tmp_path: Path) -> tuple[Setup, Resource]:
    """A first run whose change request is open, and whose checks failed: it may be corrected."""
    setup = make_setup(tmp_path)
    setup.coordinator().run_once()
    (resource,) = change_requests(setup)
    answer(setup, resource, FAILED_CHECK)
    return setup, resource


NOTE = (
    "The checks still fail after 1 correction(s). "
    "Ilmar stops here; the change request stays open for you."
)


def label_calls(setup: Setup, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """The labels of each ``add_labels`` call, in order."""
    calls: list[tuple[str, ...]] = []
    add_labels = setup.scm.add_labels

    def record(change_request: ChangeRequest, labels: Sequence[str]) -> None:
        calls.append(tuple(labels))
        add_labels(change_request, labels)

    monkeypatch.setattr(setup.scm, "add_labels", record)
    return calls


def checks_asked(setup: Setup, monkeypatch: pytest.MonkeyPatch) -> list[ChangeRequest]:
    """The change requests whose checks are asked for, in order."""
    asked: list[ChangeRequest] = []
    checks = setup.scm.checks

    def record(change_request: ChangeRequest) -> ChecksSummary:
        asked.append(change_request)
        return checks(change_request)

    monkeypatch.setattr(setup.scm, "checks", record)
    return asked


def notes(setup: Setup) -> list[str]:
    """The notes of the give-up message on the task."""
    return [u for u in setup.tasks.updates(task("1").ref) if u == NOTE]


def test_after_the_last_correction_one_note_and_the_label_are_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup, _ = ready(tmp_path)
    calls = label_calls(setup, monkeypatch)
    asked = checks_asked(setup, monkeypatch)
    coordinator = setup.coordinator(max_corrections=1)
    coordinator.run_once()  # the one correction
    answer(setup, change_requests(setup)[0], FAILED_CHECK)
    coordinator.run_once()  # the last correction did not help
    assert notes(setup) == [NOTE]
    assert calls == [(REVIEW_LABEL,)]
    asked.clear()
    for _ in range(3):
        coordinator.run_once()
    assert notes(setup) == [NOTE]
    assert calls == [(REVIEW_LABEL,)]
    assert asked == []  # once said, the checks are not asked again


def test_no_note_while_a_correction_is_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup, _ = ready(tmp_path)
    calls = label_calls(setup, monkeypatch)
    coordinator = setup.coordinator(max_corrections=2)
    coordinator.run_once()  # the first correction
    answer(setup, change_requests(setup)[0], FAILED_CHECK)
    coordinator.run_once()  # a second correction is left, so it starts
    assert len(setup.agent.requests) == 3
    assert notes(setup) == []
    assert calls == []


def test_no_note_while_a_check_still_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    setup, _ = ready(tmp_path)
    calls = label_calls(setup, monkeypatch)
    coordinator = setup.coordinator(max_corrections=1)
    coordinator.run_once()  # the one correction
    pending = (FAILED_CHECK[0], CheckResult("lint", CheckState.PENDING))
    answer(setup, change_requests(setup)[0], pending)
    coordinator.run_once()
    assert len(setup.agent.requests) == 2
    assert notes(setup) == []
    assert calls == []


def test_no_note_after_the_checks_passed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    setup, _ = ready(tmp_path)
    calls = label_calls(setup, monkeypatch)
    coordinator = setup.coordinator(max_corrections=1)
    coordinator.run_once()  # the one correction
    answer(setup, change_requests(setup)[0], (CheckResult("ci", CheckState.PASSED),))
    coordinator.run_once()
    assert notes(setup) == []
    assert calls == []


def test_with_no_corrections_allowed_nothing_is_said(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup, _ = ready(tmp_path)
    calls = label_calls(setup, monkeypatch)
    coordinator = setup.coordinator()
    for _ in range(2):
        coordinator.run_once()
    assert notes(setup) == []
    assert calls == []

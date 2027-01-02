# SPDX-License-Identifier: Apache-2.0
"""Corrections are started by the coordinator, and only when allowed (ADR-0048, #350).

The helpers and the way a change request is made to fail come from
``test_next_correction.py``: a first run is published, its checks are answered as failed,
and the next pass may start a correction.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from coordinator_support import REPO, Setup, make_setup, task
from ilmar.core.gate_review import open_change_requests
from ilmar.domain.changes import ChangeRequest, CheckOutput, CheckResult, ChecksSummary, CheckState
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


def test_a_failed_change_gets_a_second_commit_on_the_same_change_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup, resource = ready(tmp_path)

    def failed(repository: object, *, revision: str) -> tuple[CheckOutput, ...]:
        return (CheckOutput("ci", "E   assert 1 == 2"),)

    monkeypatch.setattr(setup.scm, "failure_output", failed)
    setup.coordinator(max_corrections=1).run_once()
    assert len(setup.agent.requests) == 2
    request = setup.agent.requests[1]
    assert request.task.ref == task("1").ref
    assert "ci" in request.instructions
    assert "| E   assert 1 == 2" in request.instructions
    (same,) = change_requests(setup)
    assert same.identity == resource.identity
    setup.coordinator(max_corrections=1).run_once()
    assert open_change_requests(setup.store) == 1


def test_after_the_limit_of_corrections_no_other_is_started(tmp_path: Path) -> None:
    setup, _ = ready(tmp_path)
    coordinator = setup.coordinator(max_corrections=2)
    for _ in range(2):
        coordinator.run_once()
        answer(setup, change_requests(setup)[0], FAILED_CHECK)
    coordinator.run_once()
    assert len(setup.agent.requests) == 3


def test_with_no_corrections_allowed_none_is_started(tmp_path: Path) -> None:
    setup, _ = ready(tmp_path)
    setup.coordinator().run_once()
    assert len(setup.agent.requests) == 1


def test_a_correction_starts_although_the_limit_on_open_change_requests_is_reached(
    tmp_path: Path,
) -> None:
    setup, _ = ready(tmp_path)
    assert open_change_requests(setup.store) == 1
    setup.coordinator(max_corrections=1, max_open_change_requests=1).run_once()
    assert len(setup.agent.requests) == 2


def test_a_correction_goes_before_a_new_task(tmp_path: Path) -> None:
    setup = make_setup(tmp_path, tasks=(task("1"), task("2")))
    setup.coordinator(max_corrections=1).run_once()
    answer(setup, change_requests(setup)[0], FAILED_CHECK)
    setup.coordinator(max_corrections=1).run_once()
    assert [r.task.ref for r in setup.agent.requests] == [task("1").ref, task("1").ref]


def test_with_the_kill_switch_on_no_correction_is_started(tmp_path: Path) -> None:
    setup, _ = ready(tmp_path)
    setup.coordinator(max_corrections=1, kill_switch=lambda: True).run_once()
    assert len(setup.agent.requests) == 1

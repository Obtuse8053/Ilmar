# SPDX-License-Identifier: Apache-2.0
"""A correction stopped midway is continued by the next pass, never doubled (ADR-0048, #350).

The helpers are those of ``test_corrections.py``.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from coordinator_support import REPO, Setup, make_setup
from ilmar.domain.changes import ChangeRequest, CheckResult, ChecksSummary, CheckState
from ilmar.domain.execution import ExecutionState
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


def test_an_interrupted_correction_is_continued_and_no_second_one_is_started(
    tmp_path: Path,
) -> None:
    setup, _ = ready(tmp_path)
    stop_once = {"armed": True}

    def stopped() -> None:
        if stop_once["armed"]:
            stop_once["armed"] = False
            raise KeyboardInterrupt

    setup.agent.during = stopped
    with pytest.raises(KeyboardInterrupt):
        setup.coordinator(max_corrections=1).run_once()
    assert len(setup.agent.requests) == 2  # the correction has started

    setup.agent.during = None
    setup.coordinator(max_corrections=1).run_once()
    assert len(setup.agent.requests) == 3
    assert "ci" in setup.agent.requests[2].instructions  # the correction is run again
    executions = setup.store.list_in_states(tuple(ExecutionState))
    assert len(executions) == 2  # the interrupted one and the first run; no second correction

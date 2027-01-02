# SPDX-License-Identifier: Apache-2.0
"""The retry label on a task whose corrections failed (ADR-0052, ADR-0048)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from coordinator_support import REPO, Setup, make_setup, task
from ilmar.domain.agent import AgentOutcome
from ilmar.domain.changes import ChangeRequest, CheckResult, ChecksSummary, CheckState
from ilmar.domain.execution import ExecutionState as S
from ilmar.domain.ledger import Resource, ResourceKind, ResourceStatus

REF = task("1").ref
WORKS = (AgentOutcome.COMPLETED, {"src/app.py": "print('fixed')\n"})
AGAIN = (AgentOutcome.COMPLETED, {"src/app.py": "print('fixed again')\n"})
FAILS: tuple[AgentOutcome, dict[str, str]] = (AgentOutcome.BUDGET_USED, {})
FAILED_CHECK = (CheckResult("ci", CheckState.FAILED),)


def change_requests(setup: Setup) -> list[Resource]:
    return [
        r
        for r in setup.store.resources(statuses={ResourceStatus.ACTIVE})
        if r.kind is ResourceKind.CHANGE_REQUEST
    ]


def answer(setup: Setup, checks: Sequence[CheckResult]) -> None:
    (resource,) = change_requests(setup)
    execution = setup.store.get(resource.execution_id)
    assert execution is not None
    assert execution.candidate_revision is not None
    request = ChangeRequest(REPO, resource.identity or "", "", resource.name, "main")
    summary = ChecksSummary(CheckState.FAILED, tuple(checks), execution.candidate_revision)
    setup.scm.set_checks(request, summary)


def states(setup: Setup) -> list[S]:
    found = setup.store.list_in_states(set(S))
    return [e.state for e in sorted(found, key=lambda e: (e.created_at, e.id))]


def passes(setup: Setup, number: int, *, max_corrections: int = 1) -> None:
    coordinator = setup.coordinator(max_corrections=max_corrections)
    for _ in range(number):
        coordinator.run_once()


@pytest.fixture
def used(tmp_path: Path) -> Setup:
    """A published change with failed checks, whose one correction failed."""
    setup = make_setup(tmp_path, tasks=[task("1")])
    setup.agent.plan = [WORKS, FAILS, AGAIN]
    setup.coordinator().run_once()
    answer(setup, FAILED_CHECK)
    passes(setup, 3)
    assert states(setup) == [S.SUCCEEDED, S.FAILED]
    return setup


def test_the_label_allows_the_corrections_again_on_the_same_change_request(used: Setup) -> None:
    before = change_requests(used)[0].identity
    used.tasks.add_retry_label(REF, "alice")
    passes(used, 2)
    assert states(used) == [S.SUCCEEDED, S.FAILED, S.SUCCEEDED]
    assert REF not in used.tasks.retry_labels
    assert {r.identity for r in change_requests(used)} == {before}


def test_one_label_gives_no_more_than_the_limit(used: Setup) -> None:
    used.agent.plan = [WORKS, FAILS, FAILS, AGAIN]
    used.tasks.add_retry_label(REF)
    passes(used, 5)
    assert states(used) == [S.SUCCEEDED, S.FAILED, S.FAILED]


def test_a_second_label_works_too(used: Setup) -> None:
    used.agent.plan = [WORKS, FAILS, FAILS, AGAIN]
    used.tasks.add_retry_label(REF)
    passes(used, 5)
    used.tasks.add_retry_label(REF)
    passes(used, 3)
    assert states(used) == [S.SUCCEEDED, S.FAILED, S.FAILED, S.SUCCEEDED]


def test_without_corrections_the_label_stays(used: Setup) -> None:
    used.tasks.add_retry_label(REF)
    passes(used, 2, max_corrections=0)
    assert states(used) == [S.SUCCEEDED, S.FAILED]
    assert REF in used.tasks.retry_labels


def test_a_closed_change_request_leaves_the_label_alone(used: Setup) -> None:
    (resource,) = change_requests(used)
    request = ChangeRequest(REPO, resource.identity or "", "", resource.name, "main")
    used.scm.finish_change_request(request, merged=False)
    used.tasks.add_retry_label(REF)
    passes(used, 3)
    assert states(used) == [S.SUCCEEDED, S.FAILED]
    assert REF in used.tasks.retry_labels

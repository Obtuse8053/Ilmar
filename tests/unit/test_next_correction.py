# SPDX-License-Identifier: Apache-2.0
"""Which open change request may be corrected now (ADR-0048, #349).

Each test starts from a change request that may be corrected and changes one answer,
so that every question of ``next_correction`` is seen to allow and to refuse.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from coordinator_support import REPO, Setup, make_setup, task
from ilmar.core.corrections import next_correction
from ilmar.core.event_context import new_pass_id
from ilmar.core.worker import needs_attention
from ilmar.domain.changes import ChangeRequest, CheckResult, ChecksSummary, CheckState
from ilmar.domain.errors import ProviderError, ProviderUnavailableError
from ilmar.domain.events import EventContext
from ilmar.domain.execution import Execution, ExecutionState, Transition
from ilmar.domain.ledger import Commit, Resource, ResourceKind, ResourceStatus
from ilmar.domain.tasks import Task
from ilmar.ports.execution_store import ExecutionStore

FAILED_CHECK = (CheckResult("ci", CheckState.FAILED),)


def nothing_needs_attention(store: ExecutionStore, execution: Execution) -> bool:
    return False


def ask(setup: Setup, *, limit: int = 5) -> Task | None:
    return next_correction(setup.components, limit=limit, needs_attention=nothing_needs_attention)


def seed(setup: Setup, changes: Commit) -> None:
    """Write records as a pass would, so that their events belong to a pass."""
    context = EventContext(
        at=setup.clock(),
        instance="inst",
        epoch=setup.ownership.fence.epoch,
        pass_id=new_pass_id(),
    )
    setup.store.commit(setup.ownership.fence, changes, context=context)


def newer_run(
    setup: Setup,
    execution_id: str,
    state: ExecutionState,
    *,
    reason: str = "",
    minutes: int = 5,
) -> None:
    """A run of the task of ``e1``, created after it, in ``state`` with ``reason``."""
    first = setup.store.get("e1")
    assert first is not None
    at = first.created_at + timedelta(minutes=minutes)
    run = Execution(
        id=execution_id,
        task=first.task,
        state=state,
        attempt=1,
        version=1,
        created_at=at,
        updated_at=at,
    )
    seed(setup, Commit(created=((run, Transition(execution_id, None, state, at, reason)),)))


def failed_with(setup: Setup, execution_id: str, code: str) -> None:
    """A run of the task that was queued and then failed with ``code``: only a transition
    out of a state gives the ``execution.transitioned`` event that carries the code."""
    newer_run(setup, execution_id, ExecutionState.QUEUED)
    queued = setup.store.get(execution_id)
    assert queued is not None
    at = queued.updated_at + timedelta(minutes=1)
    failed = replace(queued, state=ExecutionState.FAILED, version=2, updated_at=at)
    move = Transition(execution_id, ExecutionState.QUEUED, ExecutionState.FAILED, at, code)
    seed(setup, Commit(applied=((failed, move),), reasons={execution_id: code}))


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


def test_a_change_request_whose_checks_failed_may_be_corrected(tmp_path: Path) -> None:
    setup, _ = ready(tmp_path)
    result = ask(setup)
    assert result is not None
    assert result.ref == task("1").ref


def test_an_older_success_is_refused_once_a_newer_one_exists(tmp_path: Path) -> None:
    setup, _ = ready(tmp_path)
    newer_run(setup, "e2", ExecutionState.SUCCEEDED)
    assert ask(setup) is None


# -- question 1: nothing of the task is active or needs attention --------------------


def test_an_active_run_of_the_task_refuses(tmp_path: Path) -> None:
    setup, _ = ready(tmp_path)
    newer_run(setup, "e2", ExecutionState.QUEUED)
    assert ask(setup) is None


def test_a_run_that_needs_attention_refuses(tmp_path: Path) -> None:
    setup, _ = ready(tmp_path)

    def attention(store: ExecutionStore, execution: Execution) -> bool:
        return True

    result = next_correction(setup.components, limit=5, needs_attention=attention)
    assert result is None


# -- question 2: fewer than `limit` runs newer than the first success -----------------


def test_fewer_newer_runs_than_the_limit_allow(tmp_path: Path) -> None:
    setup, _ = ready(tmp_path)
    newer_run(setup, "e2", ExecutionState.FAILED, reason="checks-failed")
    assert ask(setup, limit=2) is not None


@pytest.mark.parametrize(
    "states",
    [
        (ExecutionState.FAILED, ExecutionState.FAILED),
        (ExecutionState.FAILED, ExecutionState.CANCELLED),
    ],
    ids=["two-failed", "failed-and-cancelled"],
)
def test_as_many_newer_runs_as_the_limit_refuse(
    tmp_path: Path, states: tuple[ExecutionState, ExecutionState]
) -> None:
    setup, _ = ready(tmp_path)
    for number, state in enumerate(states, start=2):
        newer_run(setup, f"e{number}", state, reason="checks-failed", minutes=number)
    assert ask(setup, limit=2) is None


def test_a_limit_of_zero_asks_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    setup, _ = ready(tmp_path)

    def must_not_be_asked(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("asked with a limit of zero")

    monkeypatch.setattr(setup.scm, "checks", must_not_be_asked)
    monkeypatch.setattr(setup.tasks, "standing", must_not_be_asked)
    assert ask(setup, limit=0) is None


# -- question 3: no run of the task ended with a refused code ------------------------


def test_a_run_with_an_ordinary_failure_code_allows(tmp_path: Path) -> None:
    setup, _ = ready(tmp_path)
    failed_with(setup, "e2", "no-changes")
    assert ask(setup) is not None


@pytest.mark.parametrize("code", ["protected-path", "candidate-secret", "ci-config-changed"])
def test_a_run_that_ended_with_a_refused_code_refuses(tmp_path: Path, code: str) -> None:
    setup, _ = ready(tmp_path)
    failed_with(setup, "e2", code)
    assert ask(setup) is None


# -- question 4: at least one check failed and none is still pending -----------------


def test_checks_with_a_failure_and_no_pending_check_allow(tmp_path: Path) -> None:
    setup, resource = ready(tmp_path)
    answer(
        setup,
        resource,
        (CheckResult("ci", CheckState.FAILED), CheckResult("lint", CheckState.PASSED)),
    )
    assert ask(setup) is not None


@pytest.mark.parametrize(
    "checks",
    [
        (CheckResult("ci", CheckState.PASSED),),
        (CheckResult("ci", CheckState.FAILED), CheckResult("lint", CheckState.PENDING)),
        (),
    ],
    ids=["all-passed", "failed-and-pending", "no-checks"],
)
def test_checks_without_a_failure_or_with_a_pending_one_refuse(
    tmp_path: Path, checks: tuple[CheckResult, ...]
) -> None:
    setup, resource = ready(tmp_path)
    answer(setup, resource, checks)
    assert ask(setup) is None


# -- question 5: the checks belong to the candidate revision, or only merges differ ---


def test_checks_on_another_revision_refuse(tmp_path: Path) -> None:
    setup, resource = ready(tmp_path)
    answer(setup, resource, FAILED_CHECK, revision="not-a-known-revision")
    assert ask(setup) is None


def test_checks_on_a_revision_that_only_merges_the_base_allow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup, resource = ready(tmp_path)
    execution = setup.store.get(resource.execution_id)
    assert execution is not None
    assert execution.candidate_revision is not None
    asked: list[tuple[str, str, str]] = []

    def only_merges(repository: Any, *, published: str, head: str, base_branch: str) -> bool:
        asked.append((published, head, base_branch))
        return True

    monkeypatch.setattr(setup.scm, "only_updates_since", only_merges)
    answer(setup, resource, FAILED_CHECK, revision="merged-head")
    assert ask(setup) is not None
    assert asked == [(execution.candidate_revision, "merged-head", "main")]


# -- question 6: the tracker holds the task, or gave its lost claim back -------------


def test_a_task_claimed_by_another_refuses(tmp_path: Path) -> None:
    setup, _ = ready(tmp_path)
    setup.tasks.claim_as(task("1").ref, "someone-else")
    assert ask(setup) is None


def test_a_closed_task_refuses(tmp_path: Path) -> None:
    setup, _ = ready(tmp_path)
    setup.tasks.close(task("1").ref)
    assert ask(setup) is None


def test_a_lost_claim_of_the_task_allows(tmp_path: Path) -> None:
    setup, _ = ready(tmp_path)
    tracked = setup.tasks.tracked(task("1").ref)
    own = setup.tasks.own_claims(task("1").ref)
    tracked.claims = [c for c in tracked.claims if c not in own]
    result = ask(setup)
    assert result is not None
    assert result.ref == task("1").ref


# -- provider errors, order and what is written --------------------------------------


def two_ready_tasks(tmp_path: Path) -> tuple[Setup, list[Resource]]:
    setup = make_setup(tmp_path, tasks=(task("1"), task("2")))
    setup.coordinator().run_once()
    setup.coordinator().run_once()
    resources = change_requests(setup)
    assert len(resources) == 2
    for resource in resources:
        answer(setup, resource, FAILED_CHECK)
    return setup, resources


def test_the_oldest_change_request_is_corrected_first(tmp_path: Path) -> None:
    setup, _ = two_ready_tasks(tmp_path)
    result = ask(setup)
    assert result is not None
    assert result.ref == task("1").ref


def test_a_skipped_change_request_does_not_stop_the_next(tmp_path: Path) -> None:
    setup, resources = two_ready_tasks(tmp_path)
    answer(setup, resources[0], (CheckResult("ci", CheckState.PASSED),))
    result = ask(setup)
    assert result is not None
    assert result.ref == task("2").ref


def test_a_provider_error_skips_only_that_change_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup, resources = two_ready_tasks(tmp_path)
    asked = setup.scm.checks

    def checks(change_request: ChangeRequest) -> ChecksSummary:
        if change_request.key == resources[0].identity:
            raise ProviderError("injected: the change request cannot be read")
        return asked(change_request)

    monkeypatch.setattr(setup.scm, "checks", checks)
    result = ask(setup)
    assert result is not None
    assert result.ref == task("2").ref


def test_an_unavailable_provider_is_raised(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    setup, _ = ready(tmp_path)

    def unavailable(change_request: ChangeRequest) -> ChecksSummary:
        raise ProviderUnavailableError("injected: the platform is down")

    monkeypatch.setattr(setup.scm, "checks", unavailable)
    with pytest.raises(ProviderUnavailableError):
        ask(setup)


def test_asking_writes_nothing(tmp_path: Path) -> None:
    setup, _ = ready(tmp_path)
    events = setup.store.events()
    resources = setup.store.resources()
    executions = setup.store.list_in_states(tuple(ExecutionState))
    writes = len(setup.tasks.writes)
    assert ask(setup) is not None
    assert setup.store.events() == events
    assert setup.store.resources() == resources
    assert setup.store.list_in_states(tuple(ExecutionState)) == executions
    assert len(setup.tasks.writes) == writes


def test_the_worker_needs_attention_is_the_argument_that_is_used(tmp_path: Path) -> None:
    setup, _ = ready(tmp_path)
    assert next_correction(setup.components, limit=5, needs_attention=needs_attention) is not None

# SPDX-License-Identifier: Apache-2.0
"""A newer run took over a change request: the older execution stops following it (ADR-0048).

A later run for the same task starts from the task's branch and updates the same change
request. The older resource is then only closed in the ledger: it is not counted as open,
not followed up at the provider, and not counted again as merged or closed.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from coordinator_support import REPO, Setup, make_setup, task
from ilmar.core.event_context import new_pass_id
from ilmar.core.gate_review import activity, attended_finished, open_change_requests
from ilmar.domain.changes import ChangeRequest
from ilmar.domain.events import EventContext
from ilmar.domain.execution import Execution, ExecutionState, Transition
from ilmar.domain.gates import GateEvidence, GateRecord
from ilmar.domain.ledger import Commit, Resource, ResourceKind, ResourceStatus

NEWER = "e9"  # the later run; the first run is e1
TAKEN_OVER_BY_NEWER = "taken over by e9"
EVIDENCE = GateEvidence(
    mode="supervised",
    repository_id=987654321,
    repository="someone/project",
    agent_version="2.1.318",
    evidence="https://github.com/Obtuse8053/Ilmar/pull/130",
    evidence_commit="0123456789abcdef0123456789abcdef01234567",
    live_test="https://github.com/Obtuse8053/Ilmar/actions/runs/43567969214",
    fixture="tests/fixtures/claude_code_streams/2.1.318-recorded.json",
    fixture_sha256="a" * 64,
    gate1="https://github.com/Obtuse8053/Ilmar/issues/93",
)


def change_request(setup: Setup, execution_id: str) -> Resource:
    (resource,) = [
        r
        for r in setup.store.resources(execution_id=execution_id)
        if r.kind is ResourceKind.CHANGE_REQUEST
    ]
    return resource


def seed(setup: Setup, changes: Commit) -> None:
    """Write records as a pass would, so that their events belong to a pass."""
    context = EventContext(
        at=setup.clock(),
        instance="inst",
        epoch=setup.ownership.fence.epoch,
        pass_id=new_pass_id(),
    )
    setup.store.commit(setup.ownership.fence, changes, context=context)


def started(tmp_path: Path) -> tuple[Setup, Resource]:
    """The first run: a task whose change request is open and tracked."""
    setup = make_setup(tmp_path)
    setup.coordinator().run_once()
    return setup, change_request(setup, "e1")


def take_over(setup: Setup, older: Resource) -> None:
    """A later run of the same task that succeeded and updated the same change request."""
    first = setup.store.get(older.execution_id)
    assert first is not None
    at = first.created_at + timedelta(minutes=5)
    newer = Execution(
        id=NEWER,
        task=first.task,
        state=ExecutionState.SUCCEEDED,
        attempt=1,
        version=1,
        created_at=at,
        updated_at=at,
    )
    created = Transition(NEWER, None, ExecutionState.SUCCEEDED, at, "queued")
    seed(setup, Commit(created=((newer, created),)))
    intended = Resource.intended(
        ResourceKind.CHANGE_REQUEST, NEWER, 1, older.name, owner_token="tok-newer", now=at
    )
    seed(setup, Commit(resources=(intended,)))
    active = intended.moved(ResourceStatus.ACTIVE, now=at, identity=older.identity)
    seed(setup, Commit(resources=(active,)))


def finish(setup: Setup, change: Resource, *, merged: bool) -> None:
    """A person merged or closed the change request the runs share."""
    request = ChangeRequest(REPO, change.identity or "", "", change.name, "main")
    setup.scm.finish_change_request(request, merged=merged)


def count(writes: list[tuple[str, str, str]], what: str) -> int:
    return sum(1 for w in writes if w[0] == what)


def test_the_older_change_request_is_counted_once_after_the_next_pass(tmp_path: Path) -> None:
    setup, older = started(tmp_path)
    take_over(setup, older)
    assert open_change_requests(setup.store) == 2

    before = len(setup.tasks.writes)
    report = setup.coordinator().run_once()

    assert report.completed_tasks == ()
    assert open_change_requests(setup.store) == 1
    after = change_request(setup, "e1")
    assert after.status is ResourceStatus.RELEASED
    assert after.note == TAKEN_OVER_BY_NEWER
    assert change_request(setup, NEWER).status is ResourceStatus.ACTIVE
    # The claim stays, and nothing was posted or unlabelled: the provider was not asked.
    assert setup.tasks.writes[before:] == []


@pytest.mark.parametrize("merged", [True, False], ids=["merged", "closed"])
def test_the_newer_execution_alone_completes_the_task(tmp_path: Path, merged: bool) -> None:
    setup, older = started(tmp_path)
    take_over(setup, older)
    setup.coordinator().run_once()
    finish(setup, older, merged=merged)

    before = len(setup.tasks.writes)
    report = setup.coordinator().run_once()

    assert report.completed_tasks == ((NEWER,) if merged else ())
    assert change_request(setup, "e1").note == TAKEN_OVER_BY_NEWER
    assert change_request(setup, "e1").status is ResourceStatus.RELEASED
    assert change_request(setup, NEWER).status is ResourceStatus.RELEASED
    assert open_change_requests(setup.store) == 0
    # The claim is released once, by the newer execution only.
    assert count(setup.tasks.writes[before:], "delete-claim") == 1
    assert count(setup.tasks.writes[before:], "unlabel") == 1


@pytest.mark.parametrize("merged", [True, False], ids=["merged", "closed"])
def test_an_interrupted_hand_over_is_finished_by_the_next_pass(
    tmp_path: Path, merged: bool
) -> None:
    setup, older = started(tmp_path)
    take_over(setup, older)
    # The first of the two commits happened; the process stopped before the second.
    releasing = older.moved(ResourceStatus.RELEASING, now=setup.clock())
    seed(setup, Commit(resources=(releasing,)))
    finish(setup, older, merged=merged)

    report = setup.coordinator().run_once()

    assert report.completed_tasks == ((NEWER,) if merged else ())
    assert change_request(setup, "e1").status is ResourceStatus.RELEASED
    assert change_request(setup, "e1").note == TAKEN_OVER_BY_NEWER
    assert open_change_requests(setup.store) == 0


def test_another_tasks_change_request_is_not_touched(tmp_path: Path) -> None:
    setup = make_setup(tmp_path, tasks=(task("1"), task("2")))
    setup.coordinator().run_once()
    setup.coordinator().run_once()  # the second task gets its own run and change request
    by_task = {key: change_request(setup, _execution_of(setup, key)) for key in ("1", "2")}
    older = by_task["1"]
    other = by_task["2"]
    take_over(setup, older)

    before = len(setup.tasks.writes)
    setup.coordinator().run_once()

    assert change_request(setup, older.execution_id).status is ResourceStatus.RELEASED
    assert change_request(setup, other.execution_id).status is ResourceStatus.ACTIVE
    assert change_request(setup, other.execution_id).note == ""
    assert open_change_requests(setup.store) == 2  # the other task's and the newer run's
    other_task = str(task("2").ref)
    assert [w for w in setup.tasks.writes[before:] if w[1] == other_task] == []


def test_the_change_request_counts_once_as_merged(tmp_path: Path) -> None:
    setup, older = started(tmp_path)
    take_over(setup, older)
    finish(setup, older, merged=True)
    setup.coordinator().run_once()

    assert attended_finished(setup.store) == 1
    record = GateRecord(1, EVIDENCE, datetime(2026, 1, 1, tzinfo=UTC), "alice")
    seen = activity(setup.store, record)
    assert (seen.merged, seen.rejected) == (1, 0)


def _execution_of(setup: Setup, task_key: str) -> str:
    (execution,) = [
        e for e in setup.store.list_in_states(set(ExecutionState)) if e.task.key == task_key
    ]
    return execution.id

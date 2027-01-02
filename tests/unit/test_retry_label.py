# SPDX-License-Identifier: Apache-2.0
"""The retry label (ADR-0052): a person asks for a failed task to be tried again."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_support import Setup, make_setup, task
from ilmar.core import blocked
from ilmar.domain.agent import AgentOutcome
from ilmar.domain.events import EventType
from ilmar.domain.execution import Execution
from ilmar.domain.execution import ExecutionState as S
from ilmar.domain.ledger import OperationKind as K
from ilmar.domain.ledger import OperationStatus

REF = task("1").ref
FAILS: tuple[AgentOutcome, dict[str, str]] = (AgentOutcome.BUDGET_USED, {})  # never retried
WORKS = (AgentOutcome.COMPLETED, {"src/app.py": "print('fixed')\n"})


@pytest.fixture
def setup(tmp_path: Path) -> Setup:
    return make_setup(tmp_path, tasks=[task("1")])


def failed(setup: Setup) -> None:
    """Run the only task into a failure that no retry follows."""
    setup.agent.plan = [FAILS, WORKS]
    setup.coordinator().run_once()
    assert [e.state for e in setup.store.list_in_states(set(S))] == [S.FAILED]


def states(setup: Setup) -> list[S]:
    found = setup.store.list_in_states(set(S))
    return [e.state for e in sorted(found, key=lambda e: (e.created_at, e.id))]


def releases(setup: Setup) -> list[dict[str, object]]:
    return [
        {"actor": e.actor.encode(), **e.data}
        for e in setup.store.events()
        if e.type is EventType.EXECUTION_RETRY_REQUESTED
    ]


def test_the_note_on_a_failed_task_names_the_label(setup: Setup) -> None:
    failed(setup)
    assert "`ilmar:retry`" in setup.tasks.updates(REF)[-1]


def test_a_failed_task_is_not_tried_again_without_the_label(setup: Setup) -> None:
    failed(setup)
    setup.coordinator().run_once()
    assert states(setup) == [S.FAILED]


def test_the_label_gives_exactly_one_new_execution(setup: Setup) -> None:
    failed(setup)
    setup.tasks.add_retry_label(REF, "alice")
    setup.coordinator().run_once()
    assert states(setup) == [S.FAILED, S.SUCCEEDED]
    assert releases(setup) == [{
        "actor": {"kind": "human", "ref": "tracker-label"},
        "label": "ilmar:retry", "by": "alice",
    }]  # fmt: skip
    assert REF not in setup.tasks.retry_labels
    setup.coordinator().run_once()
    assert len(states(setup)) == 2


def test_a_second_failure_needs_a_new_label(setup: Setup) -> None:
    failed(setup)
    setup.tasks.add_retry_label(REF)
    setup.agent.plan = [FAILS, FAILS, WORKS]
    setup.coordinator().run_once()
    setup.coordinator().run_once()
    assert states(setup) == [S.FAILED, S.FAILED]


def test_a_label_that_cannot_be_removed_records_nothing(setup: Setup) -> None:
    failed(setup)
    setup.tasks.add_retry_label(REF)
    setup.tasks.retry_stuck.add(REF)
    report = setup.coordinator().run_once()
    assert "could not be removed" in report.summary
    assert states(setup) == [S.FAILED]
    assert releases(setup) == []
    setup.tasks.retry_stuck.clear()
    setup.coordinator().run_once()
    assert states(setup) == [S.FAILED, S.SUCCEEDED]


def test_claiming_a_task_removes_a_label_put_there_before(setup: Setup) -> None:
    setup.tasks.add_retry_label(REF)
    failed(setup)
    setup.coordinator().run_once()
    assert states(setup) == [S.FAILED]


def test_the_label_does_nothing_for_a_published_task(setup: Setup) -> None:
    setup.coordinator().run_once()
    setup.tasks.release(REF)
    setup.tasks.add_retry_label(REF)
    setup.coordinator().run_once()
    assert states(setup) == [S.SUCCEEDED]
    assert REF in setup.tasks.retry_labels


def test_an_interrupted_removal_is_finished_by_the_next_pass(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    failed(setup)
    setup.tasks.add_retry_label(REF)

    def crash(ref: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(setup.tasks, "take_retry_request", crash)
        with pytest.raises(KeyboardInterrupt):
            setup.coordinator().run_once()
    setup.coordinator().run_once()
    taken = [
        o.status
        for e in setup.store.list_in_states(set(S))
        for o in setup.store.operations(e.id)
        if o.kind is K.TAKE_RETRY_LABEL
    ]
    assert taken == [OperationStatus.SUCCEEDED]
    assert states(setup) == [S.FAILED, S.SUCCEEDED]


def test_a_pass_without_the_label_reads_no_failed_execution_history(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cost of a pass must not grow with the number of failed tasks (ADR-0045)."""
    failed(setup)
    asked: list[str] = []

    def reading(store: object, execution: Execution) -> bool:
        asked.append(execution.id)
        return False

    monkeypatch.setattr(blocked, "failed_for_protected_path", reading)
    setup.coordinator().run_once()
    assert asked == []

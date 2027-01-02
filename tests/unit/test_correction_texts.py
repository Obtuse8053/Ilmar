# SPDX-License-Identifier: Apache-2.0
"""Corrections (ADR-0048): which run a later run corrects, and what its text says.

A run for a task that already has a change request updates that change request.
Its text names the corrected revision and repeats what the earlier runs reported.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest

from coordinator_support import REPO, Setup, make_setup, task
from ilmar.adapters.memory import InMemoryExecutionStore
from ilmar.core.coordinator import PassReport
from ilmar.core.corrections import Correction, corrected_run, correction_of
from ilmar.core.secret_scan import SecretScanner
from ilmar.core.state_machine import ExecutionStateMachine
from ilmar.core.worker import Outcome, describe
from ilmar.domain.agent import AgentOutcome
from ilmar.domain.errors import LedgerIntegrityError
from ilmar.domain.execution import Execution, ExecutionState
from ilmar.domain.tasks import TaskRef
from ilmar.domain.verification import AgentReport, EvidenceRecord

from contracts.execution_store import BASE, CANDIDATE, evidence_record
from helpers import at

S = ExecutionState
MACHINE = ExecutionStateMachine(max_attempts=3)
TASK = TaskRef("fake", "1")
OTHER = TaskRef("fake", "2")
KEY = "sk-ant-correction-scan-0123456789"
SCANNER = SecretScanner({"ANTHROPIC_API_KEY": KEY})


@dataclass
class History:
    """Executions and evidence as the store holds them, for the history reads."""

    executions: list[Execution] = field(default_factory=list)
    records: dict[str, list[EvidenceRecord]] = field(default_factory=dict)

    def list_in_states(self, states: Collection[ExecutionState]) -> Sequence[Execution]:
        found = [e for e in self.executions if e.state in states]
        return sorted(found, key=lambda e: (e.created_at, e.id))

    def evidence(self, execution_id: str) -> Sequence[EvidenceRecord]:
        return self.records.get(execution_id, [])


def execution(
    execution_id: str,
    state: S,
    *,
    seconds: float,
    task_ref: TaskRef = TASK,
    attempt: int = 1,
) -> Execution:
    """A record with the fields the corrections read; no store is involved."""
    return Execution(
        id=execution_id,
        task=task_ref,
        state=state,
        attempt=attempt,
        version=1,
        created_at=at(seconds),
        updated_at=at(seconds + 1),
        base_revision=BASE,
        candidate_revision=CANDIDATE if state is S.SUCCEEDED else None,
    )


def report(execution_id: str, summary: str, *, attempt: int = 1) -> EvidenceRecord:
    record = evidence_record(execution_id, attempt=attempt)
    return replace(record, agent_report=AgentReport("completed", summary))


def test_no_earlier_success_means_no_correction() -> None:
    current = execution("e1", S.QUEUED, seconds=1)
    assert corrected_run(History([current]), current) is None


def test_one_earlier_success_is_the_corrected_run() -> None:
    first = execution("e1", S.SUCCEEDED, seconds=1)
    current = execution("e2", S.QUEUED, seconds=5)
    assert corrected_run(History([first, current]), current) == first


def test_the_newest_of_two_earlier_successes_is_the_corrected_run() -> None:
    first = execution("e1", S.SUCCEEDED, seconds=1)
    second = execution("e2", S.SUCCEEDED, seconds=3)
    current = execution("e3", S.QUEUED, seconds=5)
    assert corrected_run(History([second, first, current]), current) == second


def test_equal_times_are_ordered_by_id() -> None:
    first = execution("e1", S.SUCCEEDED, seconds=1)
    second = execution("e2", S.SUCCEEDED, seconds=1)
    current = execution("e3", S.QUEUED, seconds=5)
    assert corrected_run(History([first, second, current]), current) == second


def test_a_failed_or_cancelled_run_is_never_corrected() -> None:
    current = execution("e3", S.QUEUED, seconds=5)
    history = History(
        [
            execution("e1", S.FAILED, seconds=1),
            execution("e2", S.CANCELLED, seconds=2),
            current,
        ]
    )
    assert corrected_run(history, current) is None


def test_a_success_of_another_task_is_not_corrected() -> None:
    other = execution("e1", S.SUCCEEDED, seconds=1, task_ref=OTHER)
    current = execution("e2", S.QUEUED, seconds=5)
    assert corrected_run(History([other, current]), current) is None


def test_a_later_success_is_not_corrected() -> None:
    current = execution("e1", S.FAILED, seconds=1)
    later = execution("e2", S.SUCCEEDED, seconds=5)
    assert corrected_run(History([current, later]), current) is None


def test_the_reports_are_those_of_every_earlier_success_oldest_first() -> None:
    first = execution("e1", S.SUCCEEDED, seconds=1)
    second = execution("e2", S.SUCCEEDED, seconds=3)
    current = execution("e3", S.QUEUED, seconds=5)
    history = History(
        [first, second, current],
        {"e1": [report("e1", "first try")], "e2": [report("e2", "second try")]},
    )
    assert correction_of(history, current) == Correction(
        corrects=CANDIDATE, reports=("first try", "second try")
    )


def test_an_earlier_run_without_evidence_contributes_no_report() -> None:
    first = execution("e1", S.SUCCEEDED, seconds=1)
    current = execution("e2", S.QUEUED, seconds=5)
    assert correction_of(History([first, current]), current) == Correction(CANDIDATE, ())


def test_the_last_attempt_is_the_one_reported() -> None:
    done = execution("e1", S.SUCCEEDED, seconds=1, attempt=2)
    current = execution("e2", S.QUEUED, seconds=5)
    history = History(
        [done, current],
        {"e1": [report("e1", "attempt one", attempt=1), report("e1", "attempt two", attempt=2)]},
    )
    assert correction_of(history, current) == Correction(CANDIDATE, ("attempt two",))


def test_a_published_run_without_a_candidate_cannot_be_corrected() -> None:
    done = replace(execution("e1", S.SUCCEEDED, seconds=1), candidate_revision=None)
    current = execution("e2", S.QUEUED, seconds=5)
    with pytest.raises(LedgerIntegrityError):
        correction_of(History([done, current]), current)


def expected_text(title: str, *, corrects: str | None = None) -> str:
    """The text as the change request shows it, written out line by line."""
    lines = [f"Ilmar {title}", ""]
    lines.append("- Verdict: `rejected-checks-failed` (unchanged-checks)")
    lines.append(f"- Candidate: `{CANDIDATE}` on `{BASE}`")
    if corrects is not None:
        lines.append(f"- Corrects: `{corrects}`")
    lines.append("- Checks passed: ci-config-paths")
    lines += ["", "Reported by the agent (not verified):", "", "says it is done ünïcödé"]
    return "\n".join(lines)


def test_describe_without_a_correction_is_the_text_it_always_was() -> None:
    evidence = evidence_record("e1")
    text = describe(task("1"), evidence)
    assert text == expected_text("change for: Fix the bug")
    assert describe(task("1"), evidence, None) == text


def test_a_correction_names_the_corrected_revision_and_the_earlier_report() -> None:
    text = describe(task("1"), evidence_record("e3"), Correction(BASE, ("first try",)))
    assert text == (
        expected_text("correction for: Fix the bug", corrects=BASE)
        + "\n\nBefore this correction, the agent reported (not verified):\n\nfirst try"
    )


def test_a_correction_repeats_every_earlier_report_oldest_first() -> None:
    correction = Correction(CANDIDATE, ("first try", "second try"))
    text = describe(task("1"), evidence_record("e3"), correction)
    assert text.startswith("Ilmar correction for: Fix the bug\n")
    assert f"- Corrects: `{CANDIDATE}`" in text.splitlines()
    tail = text.split("Before this correction, the agent reported (not verified):\n")[1]
    assert tail == "\nfirst try\n\nsecond try"


def test_a_correction_without_reports_leaves_the_earlier_part_out() -> None:
    text = describe(task("1"), evidence_record("e3"), Correction(BASE, ()))
    assert "Before this correction" not in text
    assert text.startswith("Ilmar correction for: Fix the bug\n")


# -- through the coordinator ----------------------------------------------------------


def publish(
    folder: Path,
    store: InMemoryExecutionStore,
    *,
    summary: str,
    scanner: SecretScanner | None = None,
) -> tuple[Setup, PassReport]:
    """Run the coordinator once on ``store`` for the task, with ``summary`` as the report."""
    folder.mkdir()
    setup = make_setup(folder, store=store, secret_scanner=scanner)
    setup.agent.plan = [(AgentOutcome.COMPLETED, {"src/app.py": "print('fixed')\n"})]
    setup.agent.summary = summary
    return setup, setup.coordinator().run_once()


def published_store(tmp_path: Path, *, summary: str) -> tuple[InMemoryExecutionStore, str]:
    """A store in which the task was published once, with ``summary`` as its report."""
    store = InMemoryExecutionStore()
    _, run = publish(tmp_path / "first", store, summary=summary)
    assert [r.outcome for r in run.results] == [Outcome.PUBLISHED]
    return store, run.results[0].execution_id


def start_correction(
    tmp_path: Path, store: InMemoryExecutionStore, *, summary: str
) -> tuple[Setup, str]:
    """A later run of the task, started by the test. The intake never takes a task that
    already has a change request, so this is the only way to reach the correction path."""
    folder = tmp_path / "correction"
    folder.mkdir()
    setup = make_setup(folder, store=store, secret_scanner=SCANNER)
    setup.ids = (f"t{n}" for n in range(1, 10_000))  # tokens only; the execution is below
    latest = store.latest_update()  # the clock must not run behind the stored updates
    assert latest is not None
    setup.clock.now = latest
    setup.agent.plan = [(AgentOutcome.COMPLETED, {"src/app.py": "print('fixed')\n# again\n"})]
    setup.agent.summary = summary
    started, transition = MACHINE.start(TASK, execution_id="c1", now=setup.clock())
    store.create(started, transition, fence=store.fence())
    return setup, "c1"


@pytest.mark.events_unchecked  # the correction is started outside any pass (see above)
def test_a_correction_publishes_with_the_earlier_report_in_its_text(tmp_path: Path) -> None:
    store, _ = published_store(tmp_path, summary="first try")
    setup, correction_id = start_correction(tmp_path, store, summary="second try")
    run = setup.coordinator().run_once()
    assert [r.outcome for r in run.results] == [Outcome.PUBLISHED]
    done = setup.store.get(correction_id)
    assert done is not None
    assert done.branch is not None
    _, text = setup.scm.change_request_text(REPO, done.branch)
    assert text.startswith("Ilmar correction for: Fix the bug\n")
    assert "- Corrects: `" in text
    assert "Before this correction, the agent reported (not verified):\n\nfirst try\n" in text


@pytest.mark.events_unchecked  # the correction is started outside any pass (see above)
def test_a_secret_in_an_earlier_report_stops_the_correction(tmp_path: Path) -> None:
    store, _ = published_store(tmp_path, summary=f"I used {KEY} to test.")
    setup, correction_id = start_correction(tmp_path, store, summary="second try")
    run = setup.coordinator().run_once()
    assert [r.code for r in run.results] == ["candidate-secret"]
    assert not any(KEY in update for update in setup.tasks.updates(TASK))
    done = setup.store.get(correction_id)
    assert done is not None
    assert done.branch is not None
    assert setup.scm.branch_head(REPO, done.branch) is None  # never pushed


@pytest.mark.events_unchecked  # the correction is started outside any pass (see above)
def test_a_failed_correction_says_the_change_request_stays_open(tmp_path: Path) -> None:
    store, _ = published_store(tmp_path, summary="first try")
    setup, _ = start_correction(tmp_path, store, summary=f"I used {KEY}.")
    setup.coordinator().run_once()
    note = setup.tasks.updates(TASK)[-1]
    assert note.endswith("The change request stays open as it was.")
    assert "add the label" not in note


def test_a_failed_first_run_still_asks_for_the_retry_label(tmp_path: Path) -> None:
    setup = make_setup(tmp_path, secret_scanner=SCANNER)
    setup.agent.plan = [(AgentOutcome.COMPLETED, {"src/app.py": "1\n"})]
    setup.agent.summary = f"I used {KEY}."
    setup.coordinator().run_once()
    note = setup.tasks.updates(TASK)[-1]
    assert "To have it tried again, add the label" in note
    assert "stays open" not in note

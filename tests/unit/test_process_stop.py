# SPDX-License-Identifier: Apache-2.0
"""Stopping Ilmar's process stops the agent it started (#238).

* SIGTERM, SIGINT or SIGHUP while an agent runs sets the agent's stop signal.
* The attempt is interrupted: nothing is frozen, it is retried like a crash, and
  the same process starts nothing new.
* A person's cancellation still wins, and a finished run is still a finished run.
"""

from __future__ import annotations

import signal
import threading
from collections.abc import Iterator
from pathlib import Path
from types import FrameType

import pytest

from coordinator_support import Setup, make_setup, task
from ilmar.adapters.sqlite import SQLiteExecutionStore
from ilmar.core.coordinator import ExitCode
from ilmar.core.process_stop import SIGNALS, ProcessStop
from ilmar.domain.agent import AgentOutcome, AgentRequest, AgentResult
from ilmar.domain.events import EventType
from ilmar.domain.execution import ExecutionState
from ilmar.domain.ledger import OperationKind
from ilmar.domain.workspace import ContainerHandle, StopSignal
from ilmar.ports.container_runtime import ContainerRuntime
from unit.test_cancel_coordinator import FIXED, submit

S = ExecutionState


class StoppedAgent:
    """An agent during whose run the process receives ``number``."""

    def __init__(self, setup: Setup, number: int, outcome: AgentOutcome) -> None:
        self.setup = setup
        self.number = number
        self.outcome = outcome
        self.cancel = False
        self.runs = 0
        self.heard = False

    @property
    def name(self) -> str:
        return "stopped"

    def run(
        self,
        runtime: ContainerRuntime,
        container: ContainerHandle,
        request: AgentRequest,
        *,
        stop: StopSignal | None = None,
    ) -> AgentResult:
        self.runs += 1
        if self.cancel:
            submit(self.setup, "e1")
        signal.raise_signal(self.number)
        assert stop is not None
        self.heard = stop.is_set()
        if self.outcome is AgentOutcome.COMPLETED:
            runtime.run(container, ["write", "src/app.py", FIXED["src/app.py"]],
                        timeout_seconds=10)  # fmt: skip
        return AgentResult(self.outcome, "stopped", None)


@pytest.fixture(autouse=True)
def program_handlers() -> Iterator[list[int]]:
    """The signals the program itself hears, so no test ends the test process."""
    heard: list[int] = []

    def handler(number: int, frame: FrameType | None) -> None:
        heard.append(number)

    before = {number: signal.signal(number, handler) for number in SIGNALS}
    yield heard
    for number, previous in before.items():
        signal.signal(number, previous)


@pytest.fixture
def setup(tmp_path: Path) -> Iterator[Setup]:
    store = SQLiteExecutionStore(tmp_path / "executions.sqlite3")
    made = make_setup(tmp_path, tasks=(task("1"), task("2")), store=store)
    yield made
    made.ownership.release()
    store.close()


def run_stopped(setup: Setup, number: int, outcome: AgentOutcome) -> StoppedAgent:
    agent = StoppedAgent(setup, number, outcome)
    setup.components.agent_runner = agent
    return agent


def last_reason(setup: Setup) -> str | None:
    codes = [e.reason for e in setup.store.events(execution_id="e1")
             if e.type is EventType.EXECUTION_TRANSITIONED]  # fmt: skip
    return codes[-1]


@pytest.mark.parametrize("number", SIGNALS)
@pytest.mark.parametrize("outcome", [AgentOutcome.CANCELLED, AgentOutcome.FAILED])
def test_a_stop_during_an_agent_run_interrupts_the_attempt(
    setup: Setup, number: signal.Signals, outcome: AgentOutcome
) -> None:
    agent = run_stopped(setup, number, outcome)
    handler = signal.getsignal(number)
    coordinator = setup.coordinator()  # no backoff: only the stop keeps the retry waiting
    report = coordinator.run_once()
    assert agent.heard
    assert report.code is ExitCode.SUCCESS, report.summary
    execution = setup.store.get("e1")
    assert execution is not None
    assert (execution.state, execution.attempt) == (S.RETRY_WAIT, 1)
    assert last_reason(setup) == "interrupted"
    assert OperationKind.FREEZE_CANDIDATE not in {o.kind for o in setup.store.operations("e1")}
    assert signal.getsignal(number) is handler  # given back
    coordinator.run_once()  # the same process: no new attempt and no new task
    assert agent.runs == 1
    assert setup.store.get("e2") is None


def test_the_program_still_hears_the_signal(setup: Setup, program_handlers: list[int]) -> None:
    run_stopped(setup, signal.SIGTERM, AgentOutcome.CANCELLED)
    setup.coordinator().run_once()
    assert program_handlers == [signal.SIGTERM]  # the loop learns that it must stop


def test_a_persons_cancellation_wins(setup: Setup) -> None:
    agent = run_stopped(setup, signal.SIGTERM, AgentOutcome.CANCELLED)
    agent.cancel = True
    setup.coordinator().run_once()
    execution = setup.store.get("e1")
    assert execution is not None
    assert execution.state is S.CANCELLED


def test_a_run_that_finished_anyway_is_kept(setup: Setup) -> None:
    run_stopped(setup, signal.SIGTERM, AgentOutcome.COMPLETED)
    coordinator = setup.coordinator()
    coordinator.run_once()
    execution = setup.store.get("e1")
    assert execution is not None
    assert execution.state is S.SUCCEEDED
    coordinator.run_once()
    assert setup.store.get("e2") is None


def test_an_ignored_signal_stays_ignored() -> None:
    signal.signal(signal.SIGHUP, signal.SIG_IGN)  # as under nohup; the fixture restores it
    stop, agent = ProcessStop(), threading.Event()
    with stop.listening(agent):
        signal.raise_signal(signal.SIGHUP)
    assert not agent.is_set()
    assert not stop.is_set()


def test_an_interrupt_does_not_raise_inside_the_run() -> None:
    signal.signal(signal.SIGINT, signal.default_int_handler)
    stop, agent = ProcessStop(), threading.Event()
    with stop.listening(agent):
        signal.raise_signal(signal.SIGINT)
    assert agent.is_set()
    assert stop.is_set()
    later = threading.Event()
    with stop.listening(later):
        assert later.is_set()  # asked once, an agent does not start to work again


def test_another_thread_listens_to_nothing() -> None:
    before = signal.getsignal(signal.SIGTERM)
    seen: list[object] = []

    def work() -> None:
        with ProcessStop().listening(threading.Event()):
            seen.append(signal.getsignal(signal.SIGTERM))

    thread = threading.Thread(target=work)
    thread.start()
    thread.join()
    assert seen == [before]

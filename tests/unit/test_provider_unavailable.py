# SPDX-License-Identifier: Apache-2.0
"""GitHub cannot answer now (ProviderUnavailableError): the client says so, the loop waits
and asks again, and a pass that cannot read its claims or labels starts nothing."""

from __future__ import annotations

import http.client
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from coordinator_support import make_setup, task
from ilmar.adapters.github.client import (
    GitHubClient,
    HttpRequest,
    HttpResponse,
    urllib_transport,
)
from ilmar.core.coordinator import ExitCode
from ilmar.core.loop import WAIT, LoopFacts, Unavailable, loop_blocker, run_loop
from ilmar.core.worker import Outcome
from ilmar.domain.changes import RepositoryIdentity
from ilmar.domain.errors import ProviderError, ProviderUnavailableError
from ilmar.domain.execution import ExecutionState
from ilmar.domain.gates import GateEvidence, GateRecord

from fake_github import TOKEN

NOT_ENABLED, SUSPENDED = 3, 78
NOW = datetime(2026, 3, 1, 12, tzinfo=UTC)
REPO_ID = 987654321
EVIDENCE = GateEvidence(
    mode="supervised", repository_id=REPO_ID, repository="someone/ilmar-disposable",
    agent_version="2.1.318", evidence="https://github.com/Obtuse8053/Ilmar/pull/130",
    evidence_commit="0123456789abcdef0123456789abcdef01234567",
    live_test="https://github.com/Obtuse8053/Ilmar/actions/runs/43567969214",
    fixture="tests/fixtures/claude_code_streams/2.1.318-recorded.json",
    fixture_sha256="a" * 64, gate1="https://github.com/Obtuse8053/Ilmar/issues/93",
)  # fmt: skip
GATE = GateRecord(1, EVIDENCE, NOW, "alice")


def facts(**changes: Any) -> LoopFacts:
    base = LoopFacts(
        configuration="sha256:aa", started_with="sha256:aa", mode="supervised",
        expected_version="2.1.318", repository_id=REPO_ID,
        live_repository=RepositoryIdentity(REPO_ID), gates=(GATE,), kill_switch_engaged=False,
        suspension=None, latest_update=NOW, now=NOW,
    )  # fmt: skip
    return replace(base, **changes)


def _answer(status: int, headers: dict[str, str] | None = None) -> GitHubClient:
    def transport(request: HttpRequest) -> HttpResponse:
        return HttpResponse(status, headers or {}, b'{"message": "x"}')

    return GitHubClient(TOKEN, transport=transport)


@pytest.mark.parametrize("status", [500, 503, 429])
def test_server_errors_and_the_request_limit_are_unavailable(status: int) -> None:
    with pytest.raises(ProviderUnavailableError):
        _answer(status).request("GET", "/repos/o/r")


def test_a_rate_limit_403_is_unavailable() -> None:
    with pytest.raises(ProviderUnavailableError):
        _answer(403, {"x-ratelimit-remaining": "0"}).request("GET", "/repos/o/r")


@pytest.mark.parametrize("status", [401, 404, 403])
def test_other_answers_stay_plain_provider_errors(status: int) -> None:
    with pytest.raises(ProviderError) as info:
        _answer(status).request("GET", "/repos/o/r")
    assert not isinstance(info.value, ProviderUnavailableError)


class _Refusing:
    def __init__(self, error: BaseException) -> None:
        self._error = error

    def open(self, *_args: Any, **_kwargs: Any) -> Any:
        raise self._error


@pytest.mark.parametrize("error", [urllib.error.URLError("refused"), TimeoutError()])
def test_a_request_that_gets_no_answer_is_unavailable(
    monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_a, **_k: _Refusing(error))
    client = GitHubClient(TOKEN, transport=urllib_transport)
    with pytest.raises(ProviderUnavailableError, match="GitHub request failed"):
        client.request("GET", "/repos/o/r")


@pytest.mark.parametrize(
    "error",
    [
        http.client.RemoteDisconnected("closed"),
        ConnectionResetError(),
        http.client.IncompleteRead(b""),
    ],
)
def test_a_connection_dropped_without_an_answer_is_unavailable(
    monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_a, **_k: _Refusing(error))
    client = GitHubClient(TOKEN, transport=urllib_transport)
    with pytest.raises(ProviderUnavailableError, match="GitHub request failed"):
        client.request("GET", "/repos/o/r")


# -- the loop ---------------------------------------------------------------------------


class _Clock(threading.Event):
    """Records each wait instead of waiting; its wait answers ``True`` (a signal) once
    ``limit`` waits have been made, which ends the loop."""

    def __init__(self, limit: int) -> None:
        super().__init__()
        self.limit = limit
        self.waits: list[float] = []

    def is_set(self) -> bool:
        return False

    def wait(self, timeout: float | None = None) -> bool:
        self.waits.append(float(timeout or 0.0))
        return len(self.waits) >= self.limit


WAITING = (WAIT, "GitHub cannot answer now")
END = (NOT_ENABLED, "end of script")


def run_scripted(
    checks: list[tuple[int, str] | None],
    *,
    poll_interval: float = 1.0,
    pending: Callable[[], bool] | None = None,
    slice_seconds: float = 5.0,
) -> tuple[int, list[float], list[str], list[int]]:
    """Scripted checks; the script's end refuses with 3. Returns the exit code, the waits,
    the lines reported, and how many waits had been made when each pass ran."""
    clock = _Clock(limit=500)
    script = list(checks)
    lines: list[str] = []
    passes_at: list[int] = []

    def check() -> tuple[int, str] | None:
        return script.pop(0) if script else END

    def run_pass() -> int:
        passes_at.append(len(clock.waits))
        return 0

    code = run_loop(
        check=check, run_pass=run_pass, poll_interval=poll_interval, stop=clock,
        report=lines.append, pending=pending, slice_seconds=slice_seconds,
    )  # fmt: skip
    return code, clock.waits, lines, passes_at


def test_the_loop_waits_60_doubling_to_900_and_runs_no_pass_meanwhile() -> None:
    checks: list[tuple[int, str] | None] = [WAITING] * 6 + [None]
    code, waits, lines, passes_at = run_scripted(checks)
    assert waits[:6] == [60.0, 120.0, 240.0, 480.0, 900.0, 900.0]
    assert passes_at == [6]  # the one pass ran only after all six waits
    assert sum(line.startswith("waiting:") for line in lines) == 1
    assert code == NOT_ENABLED  # the script then refuses; the loop ends there


def test_the_next_failure_starts_at_60_seconds_again() -> None:
    checks: list[tuple[int, str] | None] = [WAITING, WAITING, None, WAITING]
    _, waits, _, passes_at = run_scripted(checks)
    assert waits == [60.0, 120.0, 1.0, 60.0]
    assert passes_at == [2]


def test_a_wait_is_never_shorter_than_the_poll_interval() -> None:
    _, waits, _, _ = run_scripted([WAITING], poll_interval=300.0)
    assert waits[0] == 300.0


def test_a_pending_request_ends_the_wait_early() -> None:
    code, waits, _, passes_at = run_scripted([WAITING], pending=lambda: True)
    assert waits == [5.0]  # one slice, then the check runs again
    assert passes_at == []
    assert code == NOT_ENABLED


def refused_code(checked: LoopFacts) -> int:
    refused = loop_blocker(checked)
    assert refused is not None
    return refused[0]


def test_the_id_unavailable_alone_makes_the_loop_wait() -> None:
    assert refused_code(facts(live_repository=Unavailable("timed out"))) == WAIT


def test_a_changed_configuration_and_the_kill_switch_still_refuse_first() -> None:
    unavailable = Unavailable("timed out")
    killed = facts(live_repository=unavailable, kill_switch_engaged=True)
    assert refused_code(killed) == SUSPENDED
    changed = facts(live_repository=unavailable, configuration="sha256:bb")
    assert refused_code(changed) == NOT_ENABLED


def test_an_id_unreadable_for_another_reason_still_ends_the_loop() -> None:
    assert refused_code(facts(live_repository="GitHub GET /repositories/1: not found")) == (
        NOT_ENABLED
    )


# -- a pass ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "words"),
    [("held_claims", "held claims"), ("stray_labels", "stray labels")],
)
def test_a_claim_or_label_read_that_cannot_be_answered_waits_and_exits_0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str, words: str
) -> None:
    setup = make_setup(tmp_path, tasks=[task("1")])

    def unavailable(*_args: Any) -> Any:
        raise ProviderUnavailableError("GitHub request failed: TimeoutError")

    monkeypatch.setattr(setup.tasks, method, unavailable)
    report = setup.coordinator().run_once()
    assert int(report.code) == int(ExitCode.SUCCESS)
    waiting = [r for r in report.results if r.outcome is Outcome.WAITING]
    assert len(waiting) == 1
    assert f"{words} could not be read" in waiting[0].detail
    assert Outcome.BLOCKED not in [r.outcome for r in report.results]


def test_an_eligible_list_that_cannot_be_answered_raises_and_starts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # run_pass in cli_loop turns this error into a pass that exits 0 (not covered here).
    setup = make_setup(tmp_path, tasks=[task("1")])

    def unavailable() -> Any:
        raise ProviderUnavailableError("GitHub request failed: TimeoutError")

    monkeypatch.setattr(setup.tasks, "list_eligible", unavailable)
    with pytest.raises(ProviderUnavailableError):
        setup.coordinator().run_once()
    assert list(setup.store.list_in_states(set(ExecutionState))) == []

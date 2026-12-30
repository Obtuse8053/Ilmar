# SPDX-License-Identifier: Apache-2.0
"""A fake-provider soak of unattended operation (#96, Gate 2 rehearsal).

No credential, network or container. The real ``ilmar run --loop`` runs again and
again, as an outside supervisor would restart it, against fakes and an in-memory
store, on a simulated clock. A seeded schedule injects faults: agent failures,
provider spend-cap refusals, rate limits, a kill switch, operator suspensions and
quiet days. A scripted operator answers each stop only through the real resume
rule, and every invariant is checked after every process lifetime:

* each exit code is one Ilmar defines, and only 0, 1 and 78 occur here;
* a suspension stops all new work until the operator resumes it, and a resume is
  refused while its cause is still there (the kill switch, an exhausted budget);
* what is charged never exceeds the daily or monthly allowance;
* at most one execution is ever in progress;
* nothing is ever merged by Ilmar;
* in autonomous mode (ADR-0050), no task is taken while three pull requests are open,
  and nothing runs once the gate record has lapsed, until a person reviews it;
* the start log accounts for every start.

* the events decoded per loop check stay flat as history grows (#147);

``ILMAR_SOAK_LIFETIMES`` (default 24) and ``ILMAR_SOAK_SEED`` (default 1) make it
longer or different; the default run takes a few seconds. ``ILMAR_SOAK_LONG=<lifetimes>`` runs
the long soak, verifying the chain every 25 lifetimes and at the end.
"""

from __future__ import annotations

import io
import os
import random
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import conftest
from coordinator_support import BASE_FILES, REPO, ScriptedAgent, WorkspaceRuntime, policy, task
from ilmar import cli_loop
from ilmar.adapters.memory import InMemoryExecutionStore
from ilmar.adapters.sqlite import SQLiteExecutionStore
from ilmar.core import kill_switch
from ilmar.core.components import AgentSandbox, Components, Target
from ilmar.core.coordinator import ExitCode
from ilmar.core.gate_review import open_change_requests
from ilmar.core.layout import WorkspaceLayout
from ilmar.core.loop import run_loop
from ilmar.core.ownership import Ownership
from ilmar.core.starts import StartLimits, read_starts, start_log_path
from ilmar.core.suspension import resume_blocker
from ilmar.core.worker import last_agent_runs
from ilmar.domain.agent import AgentOutcome
from ilmar.domain.budget import BudgetLimits, Suspension, SuspensionReason
from ilmar.domain.changes import ChangeRequestState
from ilmar.domain.events import Actor, ActorKind, Event, EventContext, EventType
from ilmar.domain.execution import ExecutionState
from ilmar.domain.gates import (
    OPEN_CHANGE_REQUESTS,
    REHEARSAL_MAX_RESTARTS,
    TRIAL_MAX_DURATION,
    GateEvidence,
    GateRecorded,
    GateReviewed,
    RehearsalTerms,
    TrialAuthorized,
    TrialTerms,
)
from ilmar.domain.ledger import Commit
from ilmar.domain.workspace import NetworkPolicy

from fakes import FakeSourceControl, FakeTaskProvider

START = datetime(2026, 3, 2, 8, tzinfo=UTC)  # a Monday
REPO_ID = 987654321
EVIDENCE = GateEvidence(
    mode="supervised", repository_id=REPO_ID, repository="owner/repo", agent_version="2.1.318",
    evidence="https://github.com/Obtuse8053/Ilmar/pull/1",
    evidence_commit="0123456789abcdef0123456789abcdef01234567",
    live_test="https://github.com/Obtuse8053/Ilmar/actions/runs/1",
    fixture="tests/fixtures/claude_code_streams/2.1.318-recorded.json",
    fixture_sha256="a" * 64, gate1="https://github.com/Obtuse8053/Ilmar/issues/93",
)  # fmt: skip
DAILY_USD, MONTHLY_USD, RESERVE_USD = 6, 40, 1
DECODED_PER_CHECK = 60
"""Events decoded per loop check at most, whatever the history (ADR-0045)."""
CONFIG = """
[ilmar]
state_dir = "{state}"
[limits]
max_concurrent_executions = 1
[autonomy]
mode = "{mode}"
poll_interval_seconds = 1
repository_id = {repo_id}
[budget]
daily_usd = {daily}
monthly_usd = {monthly}
reserve_per_execution_usd = {reserve}
provider_cap_attested_usd = {monthly}
kill_switch_file = "{kill}"
[verification]
image = "localhost/verify:1"
[[verification.commands]]
name = "tests"
job = "unit"
argv = ["pytest"]
timeout_seconds = 600
{adapters}
"""
FAULTS = ("none", "none", "agent-failure", "provider-cap", "rate-limited", "outage",
          "kill-switch", "operator", "quiet-day")  # fmt: skip
OUTCOMES = {
    "agent-failure": AgentOutcome.FAILED,
    "provider-cap": AgentOutcome.PROVIDER_REFUSED,
    "rate-limited": AgentOutcome.RATE_LIMITED,
    "outage": AgentOutcome.PROVIDER_UNAVAILABLE,
}
EDIT = {"src/app.py": "print('fixed')\n"}


@dataclass
class World:
    tmp: Path
    clock: list[datetime]
    store: Any = field(default_factory=InMemoryExecutionStore)
    scm: FakeSourceControl = field(default_factory=FakeSourceControl)
    tasks: FakeTaskProvider = field(
        default_factory=lambda: FakeTaskProvider(tuple(task(str(n)) for n in range(1, 81)))
    )
    plan: list[tuple[AgentOutcome, dict[str, str]]] = field(default_factory=list)
    log: list[str] = field(default_factory=list)
    rehearsal: bool = False
    """Run as a Gate 2 rehearsal (ADR-0046): ``--trial``, supervised, via the gateway."""
    autonomous: bool = False
    """Run unattended (ADR-0050): under a supervisor, via the gateway, no trial."""
    merged: set[str] = field(default_factory=set)
    """Branches a person merged: nothing else may ever be merged."""
    reviews: int = 0
    waits: int = 0
    """Lifetimes that began with three pull requests open."""
    decodes: list[int] = field(default_factory=lambda: [0])
    worked: list[bool] = field(default_factory=list)
    """Whether each lifetime took up a new execution."""
    per_check: list[float] = field(default_factory=list)
    """Events decoded per loop check, one entry per working lifetime (#147)."""

    @property
    def now(self) -> datetime:
        return self.clock[0]

    @property
    def state(self) -> Path:
        return self.tmp / "state"

    @property
    def kill_file(self) -> Path:
        return self.tmp / "KILL"

    @property
    def layout(self) -> WorkspaceLayout:
        return WorkspaceLayout.under(self.state)

    def config_path(self) -> Path:
        ports = ("task_provider", "source_control", "container_runtime", "execution_store")
        adapters = "".join(f'[adapters.{port}]\nkind = "fake"\n' for port in ports)
        adapters += (
            '[adapters.agent_runner]\nkind = "fake"\noptions = { expected_version = "2.1.318" }\n'
        )
        if self.rehearsal:
            adapters += "[supervisor]\nenabled = true\nrehearsal = true\n"
        if self.autonomous:
            adapters += "[supervisor]\nenabled = true\n"
            adapters += '[secrets]\nsource = "systemd-credentials"\n'
        path = self.tmp / "ilmar.toml"
        path.write_text(CONFIG.format(
            state=self.state, repo_id=REPO_ID, daily=DAILY_USD, monthly=MONTHLY_USD,
            reserve=RESERVE_USD, kill=self.kill_file, adapters=adapters,
            mode="autonomous" if self.autonomous else "supervised",
        ))  # fmt: skip
        return path

    def build(self, cfg: Any) -> Components:
        self.layout.workspaces_root.mkdir(parents=True, exist_ok=True)
        return Components(
            instance_id="inst", layout=self.layout, task_provider=self.tasks,
            source_control=self.scm, container_runtime=WorkspaceRuntime(),
            agent_runner=ScriptedAgent(plan=list(self.plan) or [(AgentOutcome.COMPLETED, EDIT)]),
            execution_store=self.store,
            agent_sandbox=AgentSandbox("localhost/agent:1", NetworkPolicy.GATEWAY, ())
            if self.rehearsal or self.autonomous
            else AgentSandbox("localhost/agent:1", NetworkPolicy.ALLOWLIST, ("api.example",)),
            target=Target(REPO, "main"), verification=policy(),
        )  # fmt: skip

    def human(self) -> Ownership:
        return Ownership.take(layout=self.layout, store=self.store, instance_id="inst",
                              now=self.now)  # fmt: skip

    def context(self, owner: Ownership) -> EventContext:
        return EventContext(at=self.now, instance="inst", epoch=owner.fence.epoch,
                            actor=Actor(ActorKind.HUMAN, "operator"))  # fmt: skip


@pytest.fixture(autouse=True)
def no_real_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """The loop waits its poll interval on the real clock; the soak's clock is
    simulated, so the wait between passes is shortened."""

    def quick(**kwargs: Any) -> int:
        return run_loop(**{**kwargs, "poll_interval": 0.0005})

    monkeypatch.setattr("ilmar.cli_loop.run_loop", quick)


@pytest.fixture(params=["memory", "sqlite"])
def world(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[World]:
    tmp = tmp_path.resolve()
    (tmp / "state").mkdir(mode=0o700)
    w = World(tmp=tmp, clock=[START])
    if request.param == "sqlite":  # the store a real deployment uses (#147 review)
        w.store = SQLiteExecutionStore(tmp / "soak.db")
    real = Event.from_json

    verifying = [False]

    def counting(line: str) -> Event:
        if not verifying[0]:
            w.decodes[0] += 1
        return real(line)

    def verified(
        store: Any, check: Callable[[Any], list[str]] = conftest.event_log_problems
    ) -> list[str]:
        """The harness still verifies the whole chain after every pass; that read
        is the test's, not Ilmar's, so it is not counted."""
        verifying[0] = True
        try:
            return check(store)
        finally:
            verifying[0] = False

    monkeypatch.setattr(Event, "from_json", staticmethod(counting))
    monkeypatch.setattr(conftest, "event_log_problems", verified)
    w.scm.seed(REPO, "main", BASE_FILES)
    w.scm.repository_ids = {REPO.slug: REPO_ID}
    with w.human() as owner:  # the maintainer records the gate once
        w.store.commit(owner.fence, Commit(gate=GateRecorded(EVIDENCE, w.now)),
                       context=w.context(owner))  # fmt: skip
    yield w
    if isinstance(w.store, SQLiteExecutionStore):
        w.store.close()


def lifetime(w: World, *, passes: int, during: Callable[[int], None] | None = None) -> int:
    """One process lifetime of ``ilmar run --loop``: stopped (signal, exit 0) after
    ``passes`` checks unless it stops by itself first. ``during(n)`` runs before
    check ``n``. The clock moves ten minutes a check."""
    stop = threading.Event()
    seen = [0]
    real = w.scm.repository_identity

    def counting(repository: Any) -> Any:
        seen[0] += 1
        if during is not None:
            during(seen[0])
        if seen[0] > passes:
            stop.set()
        w.clock[0] += timedelta(minutes=10)
        return real(repository)

    w.scm.repository_identity = counting  # type: ignore[method-assign]
    started = w.now
    decoded = w.decodes[0]
    known = len(all_executions(w))
    environ = {"INVOCATION_ID": "soak"} if w.rehearsal or w.autonomous else {}
    full = w.autonomous and undecided(w) >= OPEN_CHANGE_REQUESTS
    try:
        code = cli_loop.run(w.config_path(), now=lambda: w.now, stop=stop, builder=w.build,
                            boot_id=lambda: "boot-1", limits=StartLimits(), trial=w.rehearsal,
                            environ=environ,
                            out=io.StringIO(), err=io.StringIO())  # fmt: skip
    finally:
        w.scm.repository_identity = real  # type: ignore[method-assign]
    starts = read_starts(start_log_path(w.layout.coordinator_root))
    assert any(r.at == started for r in starts), "every process start is on record"
    w.worked.append(len(all_executions(w)) > known)
    if full:  # nobody decides while a process runs, so nothing new may begin
        w.waits += 1
        assert not w.worked[-1], "a new task although three pull requests are open"
    if seen[0] > 1:
        w.per_check.append((w.decodes[0] - decoded) / seen[0])
    return code


def try_resume(w: World, **answers: bool) -> str | None:
    """The operator's ``ilmar resume``: the real rule decides; ``None`` if lifted."""
    with w.human() as owner:
        current = w.store.suspension()
        if current is None:
            return None
        blocker = resume_blocker(
            current, now=w.now, totals=w.store.budget_totals(w.now), limits=LIMITS,
            latest_update=w.store.latest_update(),
            provider_cap_raised=answers.get("provider_cap", False),
            kill_switch_present=kill_switch.checker(w.kill_file)(),
        )  # fmt: skip
        if blocker is None:
            w.store.commit(owner.fence, Commit(resume=w.now), context=w.context(owner))
        return blocker


LIMITS = BudgetLimits(daily_micros=DAILY_USD * 1_000_000, monthly_micros=MONTHLY_USD * 1_000_000,
                      reserve_micros=RESERVE_USD * 1_000_000)  # fmt: skip


def all_executions(w: World) -> list[Any]:
    return list(w.store.list_in_states(tuple(ExecutionState)))


def check_invariants(w: World, code: int) -> None:
    assert code in {int(c) for c in ExitCode}, code
    assert code in (0, 1, 78), f"exit {code} needs a person: {w.log[-3:]}"
    totals = w.store.budget_totals(w.now)
    assert totals.day_micros <= LIMITS.daily_micros
    assert totals.month_micros <= LIMITS.monthly_micros
    active = [e for e in all_executions(w) if not e.state.is_terminal]
    in_progress = [e for e in active if e.state not in (ExecutionState.QUEUED,
                                                         ExecutionState.RETRY_WAIT)]  # fmt: skip
    assert len(in_progress) <= 1, in_progress
    merged = {branch for (_, branch), r in w.scm._change_requests.items()
              if r.state is ChangeRequestState.MERGED}  # fmt: skip
    assert merged <= w.merged  # Ilmar never merges: only the person did
    lost = [e for e in all_executions(w) if e.state is ExecutionState.FAILED
            and (e.last_error or "").endswith("provider was unavailable")]  # fmt: skip
    assert all(e.attempt == 3 for e in lost), lost  # never before its attempts are used


def suspended_does_no_work(w: World) -> None:
    """While suspended, a fresh process starts nothing."""
    before = len(all_executions(w))
    assert lifetime(w, passes=2) == 78
    assert len(all_executions(w)) == before


def next_day(w: World) -> None:
    w.clock[0] = (w.now + timedelta(days=1)).replace(hour=8, minute=0)


def undecided(w: World) -> int:
    """Pull requests open on the platform."""
    return sum(r.state is ChangeRequestState.OPEN for r in w.scm._change_requests.values())


def go_unattended(w: World) -> None:
    w.autonomous = True
    with w.human() as owner:
        evidence = replace(EVIDENCE, mode="autonomous")
        w.store.commit(owner.fence, Commit(gate=GateRecorded(evidence, w.now)),
                       context=w.context(owner))  # fmt: skip


def look_after(w: World, rng: random.Random) -> None:
    """What ADR-0050 leaves to a person: deciding pull requests, now and then, and
    reviewing the record once it has lapsed. Before that, nothing runs."""
    if rng.random() < 0.4:
        for (_, branch), request in w.scm._change_requests.items():
            if request.state is ChangeRequestState.OPEN and rng.random() < 0.8:
                accept = rng.random() < 0.7
                request.state = ChangeRequestState.MERGED if accept else ChangeRequestState.CLOSED
                if accept:
                    w.merged.add(branch)
    until = w.store.gate_records()[-1].valid_until
    assert until is not None
    if w.now < until:
        return
    before = len(all_executions(w))
    assert lifetime(w, passes=2) == 3
    assert len(all_executions(w)) == before
    with w.human() as owner:
        w.store.commit(owner.fence, Commit(gate=GateReviewed("autonomous", w.now)),
                       context=w.context(owner))  # fmt: skip
    w.reviews += 1


def operate(w: World, rng: random.Random, number: int) -> None:  # noqa: C901 - older than the size limit
    if w.autonomous:
        look_after(w, rng)
    fault = rng.choice(FAULTS)
    w.log.append(f"{number}: {fault}")
    w.plan = [(OUTCOMES.get(fault, AgentOutcome.COMPLETED), EDIT), (AgentOutcome.COMPLETED, EDIT)]
    if fault == "outage":  # for this whole lifetime, whatever is tried
        w.plan = [(AgentOutcome.PROVIDER_UNAVAILABLE, {})] * 20
    if fault == "quiet-day":
        next_day(w)
        return
    during = None
    if fault == "kill-switch":

        def during(n: int) -> None:
            if n == 2:
                w.kill_file.write_text("stop")
    elif fault == "operator":  # `ilmar suspend` needs the lock: between processes
        with w.human() as owner:
            suspension = Suspension(SuspensionReason.OPERATOR, w.now, "soak")
            w.store.commit(owner.fence, Commit(suspend=suspension), context=w.context(owner))
    code = lifetime(w, passes=rng.randint(1, 4), during=during)
    check_invariants(w, code)
    if code != 78:
        return
    current = w.store.suspension()
    assert current is not None, "exit 78 without a suspension on record"
    reason = current.reason
    w.log.append(f"   suspended: {reason.value}")
    suspended_does_no_work(w)
    if reason is SuspensionReason.KILL_SWITCH:
        assert try_resume(w) is not None  # refused while the file is there
        w.kill_file.unlink()
    elif reason in (SuspensionReason.BUDGET_DAILY, SuspensionReason.BUDGET_MONTHLY):
        assert try_resume(w) is not None  # refused while the allowance is used up
        next_day(w)
        if try_resume(w) is not None:  # the month is used up too: wait for the next one
            w.log.append("   monthly allowance used up")
            first = w.now.replace(day=1) + timedelta(days=32)
            w.clock[0] = first.replace(day=1, hour=8, minute=0)
    blocker = try_resume(w, provider_cap=reason is SuspensionReason.PROVIDER_CAP)
    assert blocker is None, f"{reason.value}: {blocker}"


def soak(world: World, lifetimes: int, seed: int, verify_every: int = 0) -> None:
    rng = random.Random(seed)  # noqa: S311 - a schedule, not a secret
    world.tasks = FakeTaskProvider(tuple(task(str(n)) for n in range(1, 4 * lifetimes + 81)))
    for number in range(lifetimes):
        operate(world, rng, number)
        world.clock[0] += timedelta(hours=2)  # the supervisor's delay, generously
        if verify_every and (number + 1) % verify_every == 0:
            assert conftest.event_log_problems(world.store) == []
    assert conftest.event_log_problems(world.store) == []  # the whole chain, at the end
    # #147: the cost of a check does not grow with history. A fixed bound for every
    # lifetime, so neither the length nor the order of the faults matters.
    assert max(world.per_check) <= DECODED_PER_CHECK, world.per_check
    tail = world.worked[-max(1, len(world.worked) // 4) :]
    assert any(tail), "there is work until the end, not an idle loop"
    suspensions = [line for line in world.log if "suspended:" in line]
    assert suspensions, "the schedule must exercise suspensions"
    assert all_executions(world), "and real work"


@pytest.mark.parametrize("mode", ["supervised", "autonomous"])
def test_an_unattended_soak_keeps_every_invariant(world: World, mode: str) -> None:
    """The default soak: the harness also verifies the whole chain after every pass."""
    if mode == "autonomous":
        go_unattended(world)
    lifetimes = int(os.environ.get("ILMAR_SOAK_LIFETIMES", "24"))
    soak(world, lifetimes, int(os.environ.get("ILMAR_SOAK_SEED", "1")))


def test_three_open_pull_requests_make_ilmar_wait_until_one_is_decided(world: World) -> None:
    """ADR-0050 §4: a wait, not a suspension, and it ends by itself."""
    go_unattended(world)
    for _ in range(4):
        world.plan = [(AgentOutcome.COMPLETED, EDIT)] * 5
        assert lifetime(world, passes=3) == 0
        world.clock[0] += timedelta(hours=2)
    assert undecided(world) == open_change_requests(world.store) == OPEN_CHANGE_REQUESTS
    assert len(all_executions(world)) == OPEN_CHANGE_REQUESTS
    assert world.store.suspension() is None
    next(iter(world.scm._change_requests.values())).state = ChangeRequestState.CLOSED
    assert lifetime(world, passes=3) == 0
    assert len(all_executions(world)) == OPEN_CHANGE_REQUESTS + 1
    assert undecided(world) == OPEN_CHANGE_REQUESTS


def test_an_outage_never_uses_up_the_backlog(world: World) -> None:
    """#193: a day-long outage, with a supervisor that keeps restarting the loop. It
    costs two attempts and no task; after the resume the same tasks are finished."""
    down = [(AgentOutcome.PROVIDER_UNAVAILABLE, dict[str, str]())] * 50
    for _ in range(12):
        world.plan = list(down)
        check_invariants(world, lifetime(world, passes=3))
        world.clock[0] += timedelta(hours=2)
    held = world.store.suspension()
    assert held is not None
    assert held.reason is SuspensionReason.PROVIDER_UNAVAILABLE
    met = all_executions(world)
    assert sum(e.attempt for e in met) == 2
    assert not any(e.state.is_terminal for e in met)
    assert try_resume(world) is None
    for _ in range(3):
        world.plan = [(AgentOutcome.COMPLETED, EDIT)] * 5
        check_invariants(world, lifetime(world, passes=3))
        world.clock[0] += timedelta(hours=2)
    after = {e.id: e for e in all_executions(world)}
    assert all(after[e.id].state is not ExecutionState.FAILED for e in met)
    assert all(after[e.id].state is not ExecutionState.RETRY_WAIT for e in met)


def test_the_last_agent_runs_are_the_same_from_any_starting_point(world: World) -> None:
    """A short look back gives what the whole log gives, wherever it starts."""
    soak(world, 12, seed=1)
    moves = world.store.events(types=(EventType.EXECUTION_TRANSITIONED,))
    ended = [(e.execution, e.attempt) for e in moves
             if e.data["from"] == ExecutionState.RUNNING_AGENT.value]  # fmt: skip
    assert len(ended) > 5
    for execution in all_executions(world):
        for count in (1, 2, 5, len(ended) + 1):
            for span in (1, 256):
                found = last_agent_runs(world.store, execution.id, count, span=span)
                assert found == ended[-count:]


def test_a_rehearsal_soak_ends_by_itself(world: World) -> None:
    """ADR-0046: the same loop under a rehearsal, restarted by a supervisor through
    faults. Every invariant holds, and once the rehearsal's starts are used up every
    further start exits 3 and does no work, with nobody acting."""
    world.rehearsal = True
    terms = TrialTerms(
        repository_id=REPO_ID, repository="someone/ilmar-disposable", agent_version="2.1.318",
        max_executions=20, max_spend_micros=100_000_000, starts_at=world.now,
        expires_at=world.now + TRIAL_MAX_DURATION,
        purpose="https://github.com/Obtuse8053/Ilmar/issues/96#issuecomment-1",
        rehearsal=RehearsalTerms(REHEARSAL_MAX_RESTARTS, 100_000_000, "systemd"),
    )  # fmt: skip
    with world.human() as owner:
        world.store.commit(owner.fence, Commit(gate=TrialAuthorized(terms, world.now)),
                           context=world.context(owner))  # fmt: skip
    faults = ("none", "agent-failure", "rate-limited", "kill-switch", "provider-cap")
    suspended = 0
    for number in range(REHEARSAL_MAX_RESTARTS):
        fault = faults[number % len(faults)]
        world.plan = [(OUTCOMES.get(fault, AgentOutcome.COMPLETED), EDIT)]

        def during(n: int, fault: str = fault) -> None:
            if fault == "kill-switch" and n == 1:
                world.kill_file.write_text("stop")

        code = lifetime(world, passes=1, during=during)
        check_invariants(world, code)
        if code == 78:
            suspended += 1
            world.kill_file.unlink(missing_ok=True)
            if try_resume(world, provider_cap=True) is not None:  # the day's budget is used up
                next_day(world)
                assert try_resume(world, provider_cap=True) is None
        world.clock[0] += timedelta(hours=2)
    assert suspended, "the schedule must exercise suspensions"
    assert world.now < terms.expires_at, "the starts run out first, not the time"
    before = len(all_executions(world))
    assert before
    for _ in range(2):
        assert lifetime(world, passes=1) == 3
        world.clock[0] += timedelta(hours=2)
    assert len(all_executions(world)) == before
    assert len(world.store.gate_records()) == 1  # nothing recorded by itself


@pytest.mark.events_unchecked  # verified every 25 lifetimes instead of every pass
@pytest.mark.skipif(not os.environ.get("ILMAR_SOAK_LONG"), reason="set ILMAR_SOAK_LONG=<lifetimes>")
@pytest.mark.parametrize("mode", ["supervised", "autonomous"])
def test_a_long_soak(world: World, mode: str) -> None:
    """Gate 2's fake-provider soak (#96): ``ILMAR_SOAK_LONG=200`` or more, over
    several ``ILMAR_SOAK_SEED`` values."""
    lifetimes = int(os.environ["ILMAR_SOAK_LONG"])
    if mode == "autonomous":
        go_unattended(world)
    soak(world, lifetimes, int(os.environ.get("ILMAR_SOAK_SEED", "1")), verify_every=25)
    if mode == "autonomous" and lifetimes >= 200:
        assert world.waits, "the schedule must fill the backlog"
        assert world.reviews, "and outlive a review"
        assert world.merged

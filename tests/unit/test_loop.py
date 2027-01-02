# SPDX-License-Identifier: Apache-2.0
"""``ilmar run --loop`` (#91 part 3; ADR-0030 §1, §3, ADR-0033, ADR-0040).

* Each missing condition refuses with its exit code and reason: 3 when loop
  mode is not enabled (mode, gate record, its repository or agent version,
  the live repository's immutable ID), 78 when suspended (kill switch,
  suspension, clock).
* A revoked record, a suspension or a kill switch stops the loop at the next
  check; a signal stops it cleanly (0); it never restarts itself.
* The start is recorded before anything else; a restart loop suspends (78).
* Two loops on one store: the second is refused (3).
"""

from __future__ import annotations

import io
import os
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from conftest import event_log_problems
from coordinator_support import BASE_FILES, REPO, ScriptedAgent, WorkspaceRuntime, policy, task
from ilmar import cli_loop
from ilmar.adapters.memory import InMemoryExecutionStore
from ilmar.core import operator_requests
from ilmar.core.components import AgentSandbox, Components, Target
from ilmar.core.layout import WorkspaceLayout
from ilmar.core.loop import LoopFacts, TrialUse, _target_blocker, loop_blocker, run_loop
from ilmar.core.ownership import Ownership
from ilmar.core.starts import StartLimits, read_starts, start_log_path
from ilmar.domain.budget import Suspension, SuspensionReason
from ilmar.domain.changes import RepositoryIdentity
from ilmar.domain.errors import FencingError
from ilmar.domain.events import Actor, ActorKind, EventContext
from ilmar.domain.gates import (
    ILMAR_REPOSITORY_ID,
    GateChange,
    GateEvidence,
    GateRecord,
    GateRecorded,
    GateRevoked,
    RehearsalTerms,
    TrialAuthorized,
    TrialCap,
    TrialRecord,
    TrialRevoked,
    TrialTerms,
)
from ilmar.domain.ledger import Commit
from ilmar.domain.workspace import NetworkPolicy

from fakes import FakeSourceControl, FakeTaskProvider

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


# -- the checks -------------------------------------------------------------------------


def test_every_condition_holding_allows_a_pass() -> None:
    assert loop_blocker(facts()) is None


@pytest.mark.parametrize(
    ("changes", "code", "reason"),
    [
        ({"configuration": "sha256:bb"}, 3, "configuration changed"),
        ({"configuration": "unreadable: No such file or directory"}, 3, "configuration changed"),
        ({"mode": "manual"}, 3, "needs \"supervised\""),
        ({"gates": ()}, 3, "no active supervised gate record"),
        ({"gates": (replace(GATE, revoked_at=NOW, revoked_by="bob"),)}, 3, "no active"),
        ({"repository_id": 111}, 3, "gate record is for repository 987654321"),
        ({"expected_version": "2.1.319"}, 3, "for agent 2.1.318"),
        ({"expected_version": None}, 3, "for agent 2.1.318"),
        ({"live_repository": RepositoryIdentity(111)}, 3, "a fork or another repository"),
        ({"live_repository": "404 Not Found"}, 3, "cannot be read"),
        ({"kill_switch_engaged": True}, 78, "kill switch"),
        ({"suspension": Suspension(SuspensionReason.OPERATOR, NOW)}, 78, "operator-suspended"),
        ({"now": NOW - timedelta(seconds=1)}, 78, "clock is behind"),
    ],
)  # fmt: skip
def test_each_missing_condition_refuses_with_its_code(
    changes: dict[str, Any], code: int, reason: str
) -> None:
    refused = loop_blocker(facts(**changes))
    assert refused is not None
    assert refused[0] == code
    assert reason in refused[1]


# -- the loop ---------------------------------------------------------------------------


def drive(checks: list[tuple[int, str] | None], codes: list[int]) -> tuple[int, int, list[str]]:
    passes: list[int] = [0]
    lines: list[str] = []
    stop = threading.Event()

    def check() -> tuple[int, str] | None:
        if not checks:
            stop.set()
            return None
        return checks.pop(0)

    def run_pass() -> int:
        passes[0] += 1
        return codes.pop(0) if codes else 0

    code = run_loop(check=check, run_pass=run_pass, poll_interval=0.001, stop=stop,
                    report=lines.append)  # fmt: skip
    return code, passes[0], lines


def test_passes_run_one_after_another_until_a_check_refuses() -> None:
    code, passes, lines = drive([None, None, (3, "revoked")], [0, 1])
    assert (code, passes) == (3, 2)  # a failed execution (1) is not a reason to stop
    assert lines == ["loop stopped: revoked"]


@pytest.mark.parametrize("bad", [2, 3, 78])
def test_a_pass_needing_a_person_ends_the_loop(bad: int) -> None:
    code, passes, _ = drive([None, None, None], [0, bad, 0])
    assert (code, passes) == (bad, 2)


def test_a_signal_stops_the_loop_cleanly() -> None:
    stop = threading.Event()
    stop.set()
    assert run_loop(check=lambda: None, run_pass=lambda: 0, poll_interval=60, stop=stop,
                    report=lambda _: None) == 0  # fmt: skip


# -- the command ------------------------------------------------------------------------

CONFIG = """
[ilmar]
state_dir = "{state}"
[limits]
max_concurrent_executions = 1
[autonomy]
mode = "{mode}"
poll_interval_seconds = 1
repository_id = 987654321
[budget]
daily_usd = 20.0
monthly_usd = 100.0
reserve_per_execution_usd = 1.0
provider_cap_attested_usd = 100.0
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


@pytest.fixture
def world(tmp_path: Path) -> dict[str, Any]:
    tmp = tmp_path.resolve()
    (tmp / "state").mkdir(mode=0o700)
    ports = ("task_provider", "source_control", "container_runtime", "execution_store")
    adapters = "".join(f'[adapters.{port}]\nkind = "fake"\n' for port in ports)
    adapters += '[adapters.agent_runner]\nkind = "fake"\n'
    adapters += 'options = { expected_version = "2.1.318" }\n'
    store = InMemoryExecutionStore()
    scm = FakeSourceControl()
    scm.seed(REPO, "main", BASE_FILES)
    scm.repository_ids = {REPO.slug: REPO_ID}
    return {"tmp": tmp, "adapters": adapters, "store": store, "scm": scm}


def config(world: dict[str, Any], mode: str = "supervised") -> Path:
    path: Path = world["tmp"] / "ilmar.toml"
    text = CONFIG.format(state=world["tmp"] / "state", mode=mode, kill=world["tmp"] / "KILL",
                         adapters=world["adapters"])  # fmt: skip
    path.write_text(world.get("extra", "") + text)
    return path


def builder(world: dict[str, Any]) -> Callable[[Any], Components]:
    def build(cfg: Any) -> Components:
        layout = WorkspaceLayout.under(cfg.state_dir)
        layout.workspaces_root.mkdir(parents=True, exist_ok=True)
        return Components(
            instance_id="inst", layout=layout, task_provider=FakeTaskProvider((task("1"),)),
            source_control=world["scm"], container_runtime=WorkspaceRuntime(),
            agent_runner=world.get("agent") or ScriptedAgent(), execution_store=world["store"],
            agent_sandbox=world.get("sandbox") or AgentSandbox(
                "localhost/agent:1", NetworkPolicy.ALLOWLIST, ("api.example",)),
            target=Target(REPO, "main"), verification=policy(),
        )  # fmt: skip

    return build


def gate(world: dict[str, Any], change: GateChange) -> None:
    store = world["store"]
    layout = WorkspaceLayout.under(world["tmp"] / "state")
    with Ownership.take(layout=layout, store=store, instance_id="inst", now=NOW) as owner:
        context = EventContext(at=NOW, instance="inst", epoch=owner.fence.epoch,
                               actor=Actor(ActorKind.HUMAN, "alice"))  # fmt: skip
        store.commit(owner.fence, Commit(gate=change), context=context)


ANY_RATE = StartLimits(min_interval_seconds=0)


def loop(world: dict[str, Any], *, passes: int = 1, mode: str = "supervised",
         limits: StartLimits = ANY_RATE,
         between: Callable[[Path], None] | None = None,
         environ: dict[str, str] | None = None) -> tuple[int, str]:  # fmt: skip
    """``between(config)`` runs right before the second check, after one pass."""
    stop = threading.Event()
    seen = [0]
    real = world["scm"].repository_identity
    path = world["tmp"] / "ilmar.toml"

    def counting(repository: Any) -> RepositoryIdentity:  # stops the loop after ``passes`` checks
        seen[0] += 1
        if seen[0] == 2 and between is not None:
            between(path)
        if seen[0] > passes:
            stop.set()
        found: RepositoryIdentity = real(repository)
        return found

    world["scm"].repository_identity = counting
    err = io.StringIO()
    try:
        code = cli_loop.run(config(world, mode), now=lambda: NOW, stop=stop,
                            builder=builder(world), boot_id=lambda: "boot-1", limits=limits,
                            environ=environ or {}, out=io.StringIO(), err=err)  # fmt: skip
    finally:
        world["scm"].repository_identity = real
    return code, err.getvalue()


def worked(world: dict[str, Any]) -> bool:
    return any(e.type.value == "execution.created" for e in world["store"].events())


def test_manual_mode_never_loops_and_records_no_start(world: dict[str, Any]) -> None:
    code, err = loop(world, mode="manual")
    assert code == 3
    assert "--once` is unchanged" in err
    assert not start_log_path(world["tmp"] / "state" / "coordinator").exists()


def test_supervised_without_a_gate_record_is_not_enabled(world: dict[str, Any]) -> None:
    code, err = loop(world)
    assert (code, "no active supervised gate record" in err) == (3, True)
    assert start_log_path(world["tmp"] / "state" / "coordinator").exists()  # recorded first


def test_with_a_gate_the_loop_runs_passes_until_stopped(world: dict[str, Any]) -> None:
    gate(world, GateRecorded(EVIDENCE, NOW))
    code, err = loop(world, passes=2)
    assert code == 0
    assert "stopped by a signal" in err
    assert worked(world)  # a pass did work


def test_a_fork_is_never_the_approved_target(world: dict[str, Any]) -> None:
    gate(world, GateRecorded(EVIDENCE, NOW))
    world["scm"].repository_ids = {REPO.slug: 111}  # same name, another repository
    code, err = loop(world)
    assert (code, "a fork or another repository" in err) == (3, True)
    assert not worked(world)


def test_a_revoked_record_disables_the_loop(world: dict[str, Any]) -> None:
    gate(world, GateRecorded(EVIDENCE, NOW))
    gate(world, GateRevoked("supervised", NOW))
    code, _ = loop(world)
    assert code == 3


def test_the_kill_switch_between_passes_suspends(world: dict[str, Any]) -> None:
    gate(world, GateRecorded(EVIDENCE, NOW))
    (world["tmp"] / "KILL").write_text("")
    code, err = loop(world)
    assert (code, "kill switch" in err) == (78, True)
    assert held(world) is SuspensionReason.KILL_SWITCH
    recorded = [e for e in world["store"].events() if e.type.value == "instance.suspended"]
    assert [e.reason for e in recorded] == ["kill-switch"]  # once, with its event
    assert event_log_problems(world["store"]) == []
    assert not worked(world)


def held(world: dict[str, Any]) -> SuspensionReason | None:
    found = world["store"].suspension()
    return None if found is None else found.reason


def test_the_kill_switch_engaged_after_a_pass_is_recorded(world: dict[str, Any]) -> None:
    """#209: an idle loop is nearly always between passes."""
    gate(world, GateRecorded(EVIDENCE, NOW))
    kill = world["tmp"] / "KILL"
    assert loop(world, passes=3, between=lambda _: kill.touch())[0] == 78
    assert held(world) is SuspensionReason.KILL_SWITCH


def test_after_the_kill_switch_only_a_resume_starts_the_loop_again(world: dict[str, Any]) -> None:
    gate(world, GateRecorded(EVIDENCE, NOW))
    kill = world["tmp"] / "KILL"
    kill.touch()
    assert loop(world)[0] == 78
    kill.unlink()
    code, err = loop(world)
    assert (code, "suspended (kill-switch)" in err) == (78, True)
    assert not worked(world)


def test_the_kill_switch_is_recorded_when_another_check_refuses_too(
    world: dict[str, Any],
) -> None:
    gate(world, GateRecorded(EVIDENCE, NOW))
    world["scm"].repository_ids = {REPO.slug: 111}  # refused with 3, for another reason
    (world["tmp"] / "KILL").touch()
    assert loop(world)[0] == 3
    assert held(world) is SuspensionReason.KILL_SWITCH


def test_the_kill_switch_keeps_an_earlier_suspension(world: dict[str, Any]) -> None:
    gate(world, GateRecorded(EVIDENCE, NOW))
    uncertain_spend(world, also=SuspensionReason.OPERATOR)
    (world["tmp"] / "KILL").touch()
    assert loop(world)[0] == 78
    assert held(world) is SuspensionReason.OPERATOR


@pytest.mark.parametrize(
    ("fault", "code"), [(RuntimeError("disk full"), 78), (FencingError("a newer owner"), 3)]
)
def test_the_kill_switch_stops_the_loop_even_if_it_cannot_be_recorded(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, fault: Exception, code: int
) -> None:
    gate(world, GateRecorded(EVIDENCE, NOW))
    kill = world["tmp"] / "KILL"
    real = world["store"].commit

    def commit(fence: Any, changes: Commit, **more: Any) -> None:
        if changes.suspend is not None:
            raise fault
        real(fence, changes, **more)

    monkeypatch.setattr(world["store"], "commit", commit)
    kill.touch()
    stopped, err = loop(world)
    assert (stopped, "could not be recorded" in err) == (code, True)
    assert not worked(world)


def test_a_restart_loop_suspends_before_any_work(world: dict[str, Any]) -> None:
    gate(world, GateRecorded(EVIDENCE, NOW))
    tight = StartLimits(min_interval_seconds=3600)
    assert loop(world, limits=tight)[0] == 0
    code, err = loop(world, limits=tight)
    assert (code, "restart loop" in err) == (78, True)
    held = world["store"].suspension()
    assert held is not None
    assert held.reason is SuspensionReason.RESTART_LOOP
    assert event_log_problems(world["store"]) == []


def test_two_loops_on_one_store_have_one_owner(world: dict[str, Any]) -> None:
    gate(world, GateRecorded(EVIDENCE, NOW))
    layout = WorkspaceLayout.under(world["tmp"] / "state")
    with Ownership.take(layout=layout, store=world["store"], instance_id="inst", now=NOW):
        code, err = loop(world)
    assert (code, "is another loop running" in err) == (3, True)


def _to_manual(path: Path) -> None:
    path.write_text(path.read_text().replace('mode = "supervised"', 'mode = "manual"'))


def _corrupt(path: Path) -> None:
    path.write_text("[autonomy\n")


def _remove(path: Path) -> None:
    path.unlink()


def _same_meaning(path: Path) -> None:  # even a harmless edit is never applied live
    path.write_text(path.read_text() + "\n# a comment\n")


@pytest.mark.parametrize("change", [_to_manual, _corrupt, _remove, _same_meaning])
def test_a_configuration_change_while_running_stops_before_the_next_pass(
    world: dict[str, Any], change: Callable[[Path], None]
) -> None:
    gate(world, GateRecorded(EVIDENCE, NOW))
    code, err = loop(world, passes=3, between=change)
    assert code == 3
    assert "configuration changed, vanished or cannot be read" in err
    created = [e for e in world["store"].events() if e.type.value == "execution.created"]
    assert len(created) == 1  # the first pass ran; no pass after the change


# -- uncertain spend cannot be bypassed (ADR-0039 with ADR-0040) -------------------------


def uncertain_spend(world: dict[str, Any], *, also: SuspensionReason | None) -> None:
    """An uncertain settlement, as the worker records it, while ``also`` (another
    suspension) may already be in force."""
    from ilmar.domain.events import COORDINATOR, Event, EventType
    from ilmar.domain.execution import Execution, ExecutionState, Transition
    from ilmar.domain.tasks import TaskRef

    store = world["store"]
    layout = WorkspaceLayout.under(world["tmp"] / "state")
    with Ownership.take(layout=layout, store=store, instance_id="inst", now=NOW) as owner:
        queued = Execution("x1", TaskRef("fake", "9"), ExecutionState.QUEUED, 1, 1, NOW, NOW)
        store.commit(owner.fence, Commit(created=(
            (queued, Transition("x1", None, ExecutionState.QUEUED, NOW, "queued")),)))  # fmt: skip
        if also is not None:
            store.commit(owner.fence, Commit(suspend=Suspension(also, NOW)))
        spend = Event.create(
            EventType.EXECUTION_MODEL_SPEND, at=NOW, instance="inst", epoch=owner.fence.epoch,
            actor=COORDINATOR, pass_id="p-0123456789", execution="x1", attempt=1,
            reason="spend-uncertain",
            data={"requests": 1, "charged_micros": 0, "unsettled_micros": 1,
                  "overrun_micros": 0, "extra_micros": 0},
        )  # fmt: skip
        suspend = None if also else Suspension(SuspensionReason.SPEND_UNCERTAIN, NOW)
        store.commit(owner.fence, Commit(extra_events=(spend,), suspend=suspend))


@pytest.mark.parametrize(
    "also", [None, SuspensionReason.OPERATOR, SuspensionReason.KILL_SWITCH,
             SuspensionReason.RESTART_LOOP, SuspensionReason.CLOCK_ANOMALY],
)  # fmt: skip
def test_unreviewed_uncertain_spend_keeps_the_loop_stopped_whatever_the_suspension(
    world: dict[str, Any], also: SuspensionReason | None
) -> None:
    """The loop relies on the suspension. Every way to clear one is
    ``ilmar resume`` (see the architecture test), and it refuses, whatever the
    suspension's reason, until the spend is reviewed: so the loop never runs
    another pass over unreviewed uncertain spend."""
    from ilmar.core.suspension import resume_blocker, unreviewed_spend
    from ilmar.domain.budget import BudgetTotals

    gate(world, GateRecorded(EVIDENCE, NOW))
    uncertain_spend(world, also=also)
    held = world["store"].suspension()
    assert held is not None
    pending = unreviewed_spend(world["store"].events())
    assert len(pending) == 1
    for flags in ({}, {"provider_cap_raised": True, "check_fault_resolved": True}):
        blocker = resume_blocker(
            held, now=NOW + timedelta(days=2), totals=BudgetTotals(), limits=None,
            latest_update=NOW, kill_switch_present=False, restart_breach=None,
            unreviewed=len(pending), **{"provider_cap_raised": False, **flags},
        )  # fmt: skip
        assert blocker is not None
        assert "--provider-spend-reviewed" in blocker
    code, err = loop(world)
    assert (code, "suspended" in err) == (78, True)
    assert not worked_beyond(world, "x1")


def worked_beyond(world: dict[str, Any], *known: str) -> bool:
    return any(e.type.value == "execution.created" and e.execution not in known
               for e in world["store"].events())  # fmt: skip


# -- supervision is off by default (ADR-0043 §3) --------------------------------------


def test_under_systemd_the_loop_refuses_while_supervision_is_off(world: dict[str, Any]) -> None:
    code, err = loop(world, environ={"INVOCATION_ID": "0123456789abcdef"})
    assert code == 3  # never restarted by the unit
    assert "[supervisor] enabled is not true" in err
    assert not worked(world)
    # The start is on record before the refusal: a supervisor that restarts
    # exit 3 anyway is still bounded by the log.
    records = read_starts(start_log_path(world["tmp"] / "state" / "coordinator"))
    assert len(records) == 1


def test_every_refused_start_is_still_counted(world: dict[str, Any]) -> None:
    """A supervisor that restarts exit 3 anyway does no work, and every one of
    its starts is on record for the start log's limits."""
    for count in (1, 2, 3):
        code, _ = loop(world, environ={"INVOCATION_ID": "x"})
        assert code == 3
        records = read_starts(start_log_path(world["tmp"] / "state" / "coordinator"))
        assert len(records) == count
    assert not worked(world)


# -- the Gate 1 trial (ADR-0041) ----------------------------------------------------------

TERMS = TrialTerms(
    repository_id=REPO_ID, repository="someone/ilmar-disposable", agent_version="2.1.318",
    max_executions=2, max_spend_micros=3_000_000, starts_at=NOW - timedelta(hours=1),
    expires_at=NOW + timedelta(hours=1), purpose="https://github.com/Obtuse8053/Ilmar/issues/93",
)  # fmt: skip
TRIAL = TrialRecord(1, TERMS, "alice")


def use(record: TrialRecord | None = TRIAL, **changes: Any) -> TrialUse:
    base = TrialUse(record=record, latest=TRIAL, executions=0, spent_micros=0,
                    reserve_micros=1_000_000)  # fmt: skip
    return replace(base, **changes)


def test_a_trial_in_force_allows_a_trial_pass_without_a_gate() -> None:
    assert loop_blocker(facts(gates=(), trial=use())) is None


@pytest.mark.parametrize(
    ("trial", "reason"),
    [
        (use(record=None, latest=None), "none was authorized"),
        (use(record=None, latest=replace(TRIAL, revoked_at=NOW, revoked_by="bob")), "revoked"),
        (use(record=None, latest=replace(TRIAL, terms=replace(
            TERMS, expires_at=NOW - timedelta(seconds=1)))), "expired"),
        (use(executions=2), "execution(s) are used up"),
        (use(spent_micros=2_000_001), "spending cap"),
    ],
)  # fmt: skip
def test_a_trial_out_of_force_or_used_up_refuses(trial: TrialUse, reason: str) -> None:
    refused = loop_blocker(facts(gates=(GATE,), trial=trial))  # a gate never substitutes
    assert refused is not None
    assert refused[0] == 3
    assert reason in refused[1]


def test_a_trial_never_authorizes_the_permanent_loop() -> None:
    refused = loop_blocker(facts(gates=(), trial=None))
    assert refused == (3, "no active supervised gate record (ilmar gate record)")


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"repository_id": 111}, 3), ({"live_repository": RepositoryIdentity(111)}, 3),
        ({"expected_version": "2.1.319"}, 3), ({"kill_switch_engaged": True}, 78),
        ({"suspension": Suspension(SuspensionReason.OPERATOR, NOW)}, 78),
        ({"configuration": "sha256:bb"}, 3),
    ],
)  # fmt: skip
def test_a_trial_keeps_every_other_mode_1_rule(changes: dict[str, Any], code: int) -> None:
    refused = loop_blocker(facts(gates=(), trial=use(), **changes))
    assert refused is not None
    assert refused[0] == code


def trial_loop(world: dict[str, Any], *, passes: int = 1, at: datetime = NOW,
               between: Callable[[Path], None] | None = None) -> tuple[int, str]:  # fmt: skip
    stop = threading.Event()
    seen = [0]
    real = world["scm"].repository_identity
    path = world["tmp"] / "ilmar.toml"

    def counting(repository: Any) -> RepositoryIdentity:
        seen[0] += 1
        if seen[0] == 2 and between is not None:
            between(path)
        if seen[0] > passes:
            stop.set()
        found: RepositoryIdentity = real(repository)
        return found

    world["scm"].repository_identity = counting
    err = io.StringIO()
    try:
        code = cli_loop.run(config(world), trial=True, now=lambda: at, stop=stop,
                            builder=builder(world), boot_id=lambda: "boot-1", limits=ANY_RATE,
                            out=io.StringIO(), err=err)  # fmt: skip
    finally:
        world["scm"].repository_identity = real
    return code, err.getvalue()


def test_the_trial_loop_runs_under_a_trial_and_stops_at_its_execution_limit(
    world: dict[str, Any],
) -> None:
    gate(world, TrialAuthorized(replace(TERMS, max_executions=1), NOW))
    code, err = trial_loop(world, passes=5)
    assert code == 3
    assert "execution(s) are used up" in err
    assert worked(world)
    assert world["store"].gate_records() == ()  # no gate was ever written


def test_the_trial_expires_without_anyone_acting(world: dict[str, Any]) -> None:
    gate(world, TrialAuthorized(TERMS, NOW))
    code, err = trial_loop(world, at=NOW + timedelta(hours=2))
    assert (code, "expired" in err) == (3, True)
    assert not worked(world)


def test_a_revoked_trial_stops_the_trial_loop(world: dict[str, Any]) -> None:
    gate(world, TrialAuthorized(TERMS, NOW))
    gate(world, TrialRevoked(NOW))
    code, err = trial_loop(world)
    assert (code, "revoked" in err) == (3, True)


def test_the_kill_switch_stops_the_trial_loop(world: dict[str, Any]) -> None:
    gate(world, TrialAuthorized(TERMS, NOW))
    (world["tmp"] / "KILL").write_text("")
    assert trial_loop(world)[0] == 78
    assert held(world) is SuspensionReason.KILL_SWITCH


def test_a_suspension_stops_the_trial_loop(world: dict[str, Any]) -> None:
    gate(world, TrialAuthorized(TERMS, NOW))
    uncertain_spend(world, also=SuspensionReason.OPERATOR)
    assert trial_loop(world)[0] == 78


def test_the_spending_cap_counts_reservations_made_under_the_trial(
    world: dict[str, Any],
) -> None:
    gate(world, TrialAuthorized(replace(TERMS, max_spend_micros=1_500_000), NOW))
    code, err = trial_loop(world, passes=5)  # 1 USD per attempt: only one fits
    assert (code, "spending cap" in err) == (3, True)


def leave_request(world: dict[str, Any], kind: str, **values: Any) -> Callable[[Path], None]:
    """What ``ilmar gate end-trial`` or ``ilmar suspend`` does while the loop holds
    the lock (ADR-0047 §1), run between two checks of a live loop."""

    def submit(_: Path) -> None:
        layout = WorkspaceLayout.under(world["tmp"] / "state")
        inbox = operator_requests.open_operator_inbox(layout, create=True)
        try:
            operator_requests.submit(inbox, kind, "bob", now=NOW, **values)
        finally:
            os.close(inbox)

    return submit


def test_an_end_trial_request_stops_a_running_trial_loop(world: dict[str, Any]) -> None:
    """#168: revocation reaches the running loop, which then stops with exit 3."""
    gate(world, TrialAuthorized(TERMS, NOW))
    code, err = trial_loop(world, passes=3, between=leave_request(world, "end-trial", trial=1))
    assert code == 3
    assert "operator request: end-trial by bob" in err
    assert "applied (trial #1)" in err
    assert "revoked" in err
    (trial,) = world["store"].trial_records()
    assert trial.revoked_by == "bob"
    assert not (world["tmp"] / "state" / "coordinator" / "requests" / "operator"
                / "end-trial.json").exists()  # fmt: skip


def test_a_suspend_request_stops_a_running_trial_loop(world: dict[str, Any]) -> None:
    gate(world, TrialAuthorized(TERMS, NOW))
    code, err = trial_loop(world, passes=3,
                           between=leave_request(world, "suspend", note="look at it"))  # fmt: skip
    assert code == 78
    assert "operator request: suspend by bob" in err
    held = world["store"].suspension()
    assert held == Suspension(SuspensionReason.OPERATOR, NOW, "look at it")


def test_a_pending_request_ends_the_wait_between_passes() -> None:
    """ADR-0047 §3: a request is noticed within a slice, not after the whole wait."""
    stop = threading.Event()
    checks = [0]
    asked = [0]

    def check() -> tuple[int, str] | None:
        checks[0] += 1
        return (3, "revoked") if checks[0] == 2 else None

    def pending() -> bool:
        asked[0] += 1
        return True

    started = time.monotonic()
    code = run_loop(check=check, run_pass=lambda: 0, poll_interval=60, stop=stop,
                    report=lambda _: None, pending=pending, slice_seconds=0.01)  # fmt: skip
    assert (code, checks[0], asked[0]) == (3, 2, 1)
    assert time.monotonic() - started < 5  # not the 60-second poll interval


def test_without_anything_pending_the_whole_interval_is_waited() -> None:
    stop = threading.Event()
    asked = [0]

    def pending() -> bool:
        asked[0] += 1
        if asked[0] == 4:
            stop.set()
        return False

    code = run_loop(check=lambda: None, run_pass=lambda: 0, poll_interval=0.05, stop=stop,
                    report=lambda _: None, pending=pending, slice_seconds=0.01)  # fmt: skip
    assert code == 0
    assert asked[0] >= 4


def test_a_permanent_loop_ignores_a_trial(world: dict[str, Any]) -> None:
    gate(world, TrialAuthorized(TERMS, NOW))
    code, err = loop(world)
    assert (code, "no active supervised gate record" in err) == (3, True)
    assert not worked(world)


# -- Ilmar's own repository, by immutable ID (ADR-0030 §5, #132 review) -----------------


@pytest.mark.parametrize(
    "live",
    [RepositoryIdentity(ILMAR_REPOSITORY_ID),
     RepositoryIdentity(REPO_ID, (ILMAR_REPOSITORY_ID,)),  # a fork of Ilmar, renamed
     RepositoryIdentity(REPO_ID, (555, ILMAR_REPOSITORY_ID))],  # a fork of a fork
)  # fmt: skip
def test_ilmar_or_any_fork_of_it_is_never_the_live_target(live: RepositoryIdentity) -> None:
    for trial in (None, use()):
        refused = loop_blocker(facts(live_repository=live, trial=trial,
                                     gates=() if trial else (GATE,)))  # fmt: skip
        assert refused is not None
        assert refused[0] == 3
        assert "Ilmar's own repository, or a fork of it" in refused[1]


def _own_gate(mode: str) -> GateRecord:
    evidence = replace(EVIDENCE, mode=mode, repository_id=ILMAR_REPOSITORY_ID)
    return replace(GATE, evidence=evidence)


@pytest.mark.parametrize(
    ("live", "allowed"),
    [(RepositoryIdentity(ILMAR_REPOSITORY_ID), True),
     (RepositoryIdentity(REPO_ID, (ILMAR_REPOSITORY_ID,)), False),
     (RepositoryIdentity(REPO_ID), False)],
    ids=["itself", "a fork", "another one"],
)  # fmt: skip
def test_the_live_target_may_be_ilmar_itself_but_never_a_fork(
    live: RepositoryIdentity, allowed: bool
) -> None:
    """ADR-0054: ``autonomous`` mode, with the gates recorded for that very repository."""
    given = facts(mode="autonomous", repository_id=ILMAR_REPOSITORY_ID, live_repository=live)
    assert (_target_blocker(given, ILMAR_REPOSITORY_ID) is None) is allowed
    supervised = replace(given, mode="supervised")
    assert _target_blocker(supervised, ILMAR_REPOSITORY_ID) is not None


@pytest.mark.parametrize("mode", ["supervised", "autonomous"])
def test_a_gate_record_may_name_ilmar_itself(mode: str) -> None:
    assert _own_gate(mode).evidence.repository_id == ILMAR_REPOSITORY_ID


def test_a_trial_never_names_ilmar() -> None:
    with pytest.raises(ValueError, match="own repository"):
        replace(TERMS, repository_id=ILMAR_REPOSITORY_ID, repository="someone/renamed")


# -- the cap at every admission, past the pre-pass check (ADR-0041 §5) -------------------


def test_admissions_beyond_the_trial_are_refused_by_the_store_not_only_the_check(
    world: dict[str, Any],
) -> None:
    """The coordinator is driven directly, with no pre-pass check at all: the
    store still refuses the second task's admission under a one-execution trial."""
    from ilmar.cli_loop import make_coordinator
    from ilmar.config import load_config
    from ilmar.core.trial_admission import TrialAdmissionStore, admits_work

    gate(world, TrialAuthorized(replace(TERMS, max_executions=1), NOW))
    cfg = load_config(config(world))
    components = builder(world)(cfg)
    components.task_provider = FakeTaskProvider((task("1"), task("2")))
    real = world["store"]
    (record,) = real.trial_records()
    components.execution_store = TrialAdmissionStore(real, TrialCap.of(record))
    with Ownership.take(layout=components.layout, store=components.execution_store,
                        instance_id="inst", now=NOW) as owner:  # fmt: skip
        coordinator = make_coordinator(cfg, components, owner, lambda: NOW)
        first = coordinator.run_once()
        second = coordinator.run_once()
    created = [e for e in real.events() if e.type.value == "execution.created"]
    assert len(created) == 1
    refused = [r for r in (*first.results, *second.results) if r.code == "trial-limit"]
    assert refused, [r.line() for r in (*first.results, *second.results)]
    assert admits_work(Commit()) is False


# -- the Gate 2 rehearsal (ADR-0046) ------------------------------------------------------

REHEARSAL = replace(
    TERMS, purpose="https://github.com/Obtuse8053/Ilmar/issues/96#issuecomment-1",
    starts_at=NOW, expires_at=NOW + timedelta(hours=72), max_executions=20,
    max_spend_micros=10_000_000,
    rehearsal=RehearsalTerms(max_restarts=3, workspace_cap_micros=10_000_000,
                             supervisor="systemd"),
)  # fmt: skip
GATEWAY = AgentSandbox("localhost/agent:1", NetworkPolicy.GATEWAY, ())
SYSTEMD = {"INVOCATION_ID": "0123456789abcdef"}


class Crash(BaseException):
    """The process dies in the middle of a pass."""


@pytest.fixture
def rehearsing(world: dict[str, Any]) -> dict[str, Any]:
    """Gate 1 recorded, a rehearsal in force, the gateway and its configuration."""
    world["extra"] = "[supervisor]\nenabled = true\nrehearsal = true\n"
    world["sandbox"] = GATEWAY
    gate(world, GateRecorded(EVIDENCE, NOW))
    gate(world, TrialAuthorized(REHEARSAL, NOW))
    return world


def rehearse(
    world: dict[str, Any], *, trial: bool = True, at: datetime = NOW, passes: int = 1,
    limits: StartLimits = ANY_RATE, between: Callable[[], None] | None = None,
) -> tuple[int, str]:  # fmt: skip
    """One start of the loop by systemd; ``between`` runs before the second check."""
    stop = threading.Event()
    seen = [0]
    real = world["scm"].repository_identity

    def counting(repository: Any) -> RepositoryIdentity:
        seen[0] += 1
        if seen[0] == 2 and between is not None:
            between()
        if seen[0] > passes:
            stop.set()
        found: RepositoryIdentity = real(repository)
        return found

    world["scm"].repository_identity = counting
    err = io.StringIO()
    try:
        code = cli_loop.run(config(world), trial=trial, now=lambda: at, stop=stop,
                            builder=builder(world), boot_id=lambda: "boot-1", limits=limits,
                            environ=SYSTEMD, out=io.StringIO(), err=err)  # fmt: skip
    finally:
        world["scm"].repository_identity = real
    return code, err.getvalue()


def test_a_rehearsal_runs_under_systemd_through_the_gateway(rehearsing: dict[str, Any]) -> None:
    code, err = rehearse(rehearsing)
    assert (code, worked(rehearsing)) == (0, True), err
    assert len(rehearsing["store"].gate_records()) == 1  # nothing recorded by itself


def test_the_permanent_loop_never_runs_on_a_rehearsal(rehearsing: dict[str, Any]) -> None:
    """Neither with the rehearsal's configuration, nor, without it, on its record."""
    code, err = rehearse(rehearsing, trial=False)
    assert (code, "runs only with `ilmar run --loop --trial`" in err) == (3, True), err
    rehearsing["extra"] = ""
    gate(rehearsing, GateRevoked("supervised", NOW))
    code, err = loop(rehearsing)
    assert (code, "no active supervised gate record" in err) == (3, True), err
    assert not worked(rehearsing)


def test_one_pass_by_hand_refuses_the_rehearsal_configuration(
    rehearsing: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    from ilmar.cli import main

    assert main(["run", "--once", "--config", str(config(rehearsing))]) == 3
    assert "runs only with `ilmar run --loop --trial`" in capsys.readouterr().err


def test_a_rehearsal_never_runs_with_the_model_key_in_the_sandbox(
    rehearsing: dict[str, Any],
) -> None:
    rehearsing["sandbox"] = None  # the allow-listed route, which gives the agent the key
    code, err = rehearse(rehearsing)
    assert (code, "needs the model gateway" in err) == (3, True), err
    assert not worked(rehearsing)


def test_a_rehearsal_needs_its_own_configuration(rehearsing: dict[str, Any]) -> None:
    rehearsing["extra"] = ""
    code, err = trial_loop(rehearsing)
    assert (code, "needs [supervisor] rehearsal = true" in err) == (3, True), err
    assert not worked(rehearsing)


@pytest.mark.parametrize("ordinary", [False, True], ids=["nothing", "a-gate-1-trial"])
def test_only_a_rehearsal_in_force_will_do(world: dict[str, Any], ordinary: bool) -> None:
    world["extra"] = "[supervisor]\nenabled = true\nrehearsal = true\n"
    world["sandbox"] = GATEWAY
    gate(world, GateRecorded(EVIDENCE, NOW))
    if ordinary:
        gate(world, TrialAuthorized(TERMS, NOW))
    code, err = rehearse(world)
    why = "is not a Gate 2 rehearsal" if ordinary else "none was authorized"
    assert (code, why in err) == (3, True), err
    assert not worked(world)


def test_an_expired_rehearsal_does_nothing(rehearsing: dict[str, Any]) -> None:
    code, err = rehearse(rehearsing, at=NOW + timedelta(hours=72))
    assert (code, "expired" in err) == (3, True), err
    assert not worked(rehearsing)


def test_a_revoked_rehearsal_does_nothing(rehearsing: dict[str, Any]) -> None:
    gate(rehearsing, TrialRevoked(NOW))
    code, err = rehearse(rehearsing)
    assert (code, "was revoked" in err) == (3, True), err
    assert not worked(rehearsing)


def test_revoking_a_rehearsal_stops_the_running_loop(rehearsing: dict[str, Any]) -> None:
    submit = leave_request(rehearsing, "end-trial", trial=1)
    code, err = rehearse(rehearsing, passes=5, between=lambda: submit(Path()))
    assert (code, "was revoked" in err) == (3, True), err


def test_revoking_gate_1_ends_the_rehearsal(rehearsing: dict[str, Any]) -> None:
    gate(rehearsing, GateRevoked("supervised", NOW))
    code, err = rehearse(rehearsing)
    assert (code, "needs an unrevoked Gate 1 record" in err) == (3, True), err
    assert not worked(rehearsing)


@pytest.mark.parametrize(
    ("gate1", "why"),
    [({"repository_id": 111}, "is for repository 111"),
     ({"agent_version": "2.1.319"}, "is for agent 2.1.319")],
)  # fmt: skip
def test_the_gate_1_record_must_be_for_the_same_target(gate1: dict[str, Any], why: str) -> None:
    held = replace(GATE, evidence=replace(EVIDENCE, **gate1))
    trial = use(TrialRecord(1, REHEARSAL, "alice"))
    assert loop_blocker(facts(trial=trial, rehearsal=True)) is None
    refused = loop_blocker(facts(trial=trial, rehearsal=True, gates=(held,)))
    assert refused is not None
    assert (refused[0], why in refused[1]) == (3, True)


def test_a_rehearsal_for_another_repository_than_the_configured_one() -> None:
    refused = loop_blocker(facts(
        trial=use(TrialRecord(1, REHEARSAL, "alice")), rehearsal=True, repository_id=111,
    ))  # fmt: skip
    assert refused == (3, f"the trial authorization is for repository {REPO_ID}, not the "
                       "configured 111")  # fmt: skip


def test_a_crash_is_restarted_within_the_backoff_until_the_starts_are_used_up(
    rehearsing: dict[str, Any],
) -> None:
    """The start log's own limits apply, and the rehearsal's on top of them: three
    starts, then exit 3, which the unit never restarts."""

    def die() -> None:
        raise Crash

    rehearsing["agent"] = ScriptedAgent(during=die)
    with pytest.raises(Crash):
        rehearse(rehearsing, limits=StartLimits())
    rehearsing["agent"] = None
    second = NOW + timedelta(minutes=10)
    code, err = rehearse(rehearsing, at=second, limits=StartLimits())
    assert code == 0, err  # the supervisor's restart recovers and goes on
    assert rehearse(rehearsing, at=second + timedelta(hours=1), limits=StartLimits())[0] == 0
    before = len(tuple(rehearsing["store"].events()))
    code, err = rehearse(rehearsing, at=second + timedelta(hours=8), limits=StartLimits())
    assert (code, "the rehearsal's 3 start(s) are used up" in err) == (3, True), err
    after = [e.type.value for e in rehearsing["store"].events()][before:]
    assert not any(kind.startswith("execution.") for kind in after)


def test_a_restart_faster_than_the_backoff_still_suspends(rehearsing: dict[str, Any]) -> None:
    assert rehearse(rehearsing, limits=StartLimits())[0] == 0
    code, err = rehearse(rehearsing, at=NOW + timedelta(seconds=30), limits=StartLimits())
    assert (code, "restart loop" in err) == (78, True), err


def test_starts_of_the_first_day_still_count_on_the_third(rehearsing: dict[str, Any]) -> None:
    """The start log forgets old starts; never one a rehearsal still counts."""
    for hours in (0, 1, 2):
        assert rehearse(rehearsing, at=NOW + timedelta(hours=hours))[0] == 0
    code, err = rehearse(rehearsing, at=NOW + timedelta(hours=71))
    assert (code, "start(s) are used up" in err) == (3, True), err
    log = start_log_path(rehearsing["tmp"] / "state" / "coordinator")
    assert len(read_starts(log)) == 4


def test_an_ordinary_trials_stored_terms_are_unchanged() -> None:
    """Records and events written before ADR-0046 read and encode as they did."""
    text = TERMS.to_json()
    assert "rehearsal" not in text
    assert "kind" not in text
    assert TrialTerms.from_json(text) == TERMS
    assert TrialTerms.from_json(REHEARSAL.to_json()) == REHEARSAL
    with pytest.raises(ValueError, match="not understood"):
        TrialTerms.from_json(text[:-1] + ',"kind":"gate2-rehearsal"}')
    with pytest.raises(ValueError, match="unknown kind"):
        TrialTerms.from_json(REHEARSAL.to_json().replace("gate2-rehearsal", "gate9"))


# -- autonomous mode (ADR-0050) -----------------------------------------------------------------

DAY = timedelta(days=1)
GATE_2 = GateRecord(2, replace(EVIDENCE, mode="autonomous"), NOW, "alice")


def autonomous(**changes: Any) -> LoopFacts:
    return facts(**{"mode": "autonomous", "gates": (GATE, GATE_2), **changes})


def test_both_gates_in_force_allow_an_autonomous_pass() -> None:
    assert loop_blocker(autonomous()) is None
    assert loop_blocker(autonomous(now=NOW + 90 * DAY - timedelta(seconds=1))) is None


TRIAL_USE = TrialUse(record=None, latest=None, executions=0, spent_micros=0, reserve_micros=1)


@pytest.mark.parametrize(
    ("changes", "code", "reason"),
    [
        ({"gates": (GATE,)}, 3, "no active autonomous gate record"),
        ({"gates": (GATE_2,)}, 3, "needs an active Gate 1 record"),
        ({"gates": (GATE, replace(GATE_2, revoked_at=NOW, revoked_by="bob"))}, 3,
         "no active autonomous"),
        ({"gates": (replace(GATE, revoked_at=NOW, revoked_by="bob"), GATE_2)}, 3,
         "needs an active Gate 1 record"),
        ({"gates": (replace(GATE, revoked_at=NOW, revoked_by="bob"), GATE_2,
                    replace(GATE, seq=3))}, 3, "recorded again after"),
        ({"gates": (GATE, replace(GATE_2, evidence=replace(
            GATE_2.evidence, agent_version="2.1.400")))}, 3, "for agent 2.1.318, not 2.1.400"),
        ({"now": NOW + 90 * DAY}, 3, "lapsed on 2026-05-30"),
        ({"trial": TRIAL_USE}, 3, 'only with [autonomy] mode = "supervised"'),
        ({"repository_id": 111}, 3, "gate record is for repository 987654321"),
        ({"expected_version": "2.1.319"}, 3, "for agent 2.1.318"),
        ({"live_repository": RepositoryIdentity(111)}, 3, "a fork or another repository"),
        ({"kill_switch_engaged": True}, 78, "kill switch"),
        ({"suspension": Suspension(SuspensionReason.OPERATOR, NOW)}, 78, "operator-suspended"),
    ],
)  # fmt: skip
def test_each_missing_autonomous_condition_refuses(
    changes: dict[str, Any], code: int, reason: str
) -> None:
    refused = loop_blocker(autonomous(**changes))
    assert refused is not None
    assert (refused[0], reason in refused[1]) == (code, True), refused


def test_a_review_moves_the_end() -> None:
    reviewed = replace(GATE_2, reviewed_at=NOW + 80 * DAY, reviewed_by="alice")
    gates = (GATE, reviewed)
    assert loop_blocker(autonomous(gates=gates, now=NOW + 169 * DAY)) is None
    refused = loop_blocker(autonomous(gates=gates, now=NOW + 170 * DAY))
    assert refused is not None


def test_an_autonomous_record_does_not_open_supervised_mode() -> None:
    refused = loop_blocker(facts(gates=(GATE_2,)))
    assert refused is not None
    assert "no active supervised gate record" in refused[1]


@pytest.fixture
def unattended(world: dict[str, Any]) -> dict[str, Any]:
    world["adapters"] += "[supervisor]\nenabled = true\n"
    world["adapters"] += '[secrets]\nsource = "systemd-credentials"\n'
    world["sandbox"] = AgentSandbox("localhost/agent:1", NetworkPolicy.GATEWAY, ())
    gate(world, GateRecorded(EVIDENCE, NOW))
    return world


def test_autonomous_mode_works_under_systemd_only_with_its_own_record(
    unattended: dict[str, Any],
) -> None:
    under = {"INVOCATION_ID": "x"}
    code, err = loop(unattended, mode="autonomous", environ=under)
    assert (code, "no active autonomous gate record" in err) == (3, True)
    assert not worked(unattended)
    gate(unattended, GateRecorded(GATE_2.evidence, NOW))
    code, err = loop(unattended, mode="autonomous", environ=under)
    assert code == 0, err
    assert worked(unattended)
    assert "notice:" not in err  # its end is far away


def test_autonomous_mode_never_runs_with_the_key_in_the_sandbox(
    unattended: dict[str, Any],
) -> None:
    gate(unattended, GateRecorded(GATE_2.evidence, NOW))
    unattended["sandbox"] = AgentSandbox(
        "localhost/agent:1", NetworkPolicy.ALLOWLIST, ("api.example",)
    )
    code, err = loop(unattended, mode="autonomous")
    assert (code, "needs the model gateway" in err) == (3, True)
    assert not worked(unattended)


def test_a_trial_never_runs_in_autonomous_mode(unattended: dict[str, Any]) -> None:
    gate(unattended, GateRecorded(GATE_2.evidence, NOW))
    err = io.StringIO()
    code = cli_loop.run(config(unattended, "autonomous"), trial=True, now=lambda: NOW,
                        builder=builder(unattended), boot_id=lambda: "b", environ={},
                        out=io.StringIO(), err=err)  # fmt: skip
    assert (code, "--trial runs only" in err.getvalue()) == (3, True)
    assert not worked(unattended)


def test_a_revocation_between_passes_stops_an_autonomous_loop(
    unattended: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    gate(unattended, GateRecorded(GATE_2.evidence, NOW))
    store = unattended["store"]
    real = store.gate_records

    def revoke(_: Path) -> None:
        gone = [replace(g, revoked_at=NOW, revoked_by="bob") if g.seq == 1 else g for g in real()]
        monkeypatch.setattr(store, "gate_records", lambda: gone)

    code, err = loop(unattended, mode="autonomous", passes=3, between=revoke)
    assert (code, "needs an active Gate 1 record" in err) == (3, True)


def test_the_end_of_the_record_is_announced_once_a_day(unattended: dict[str, Any]) -> None:
    early = NOW - 80 * DAY
    store = unattended["store"]
    store._gates.clear()
    store._gates += [replace(GATE, recorded_at=early), replace(GATE_2, recorded_at=early)]
    code, err = loop(unattended, mode="autonomous", passes=3)
    assert code == 0, err
    assert err.count("notice: the autonomous gate record lapses on 2026-03-11") == 1

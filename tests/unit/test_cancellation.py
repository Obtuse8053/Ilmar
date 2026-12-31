# SPDX-License-Identifier: Apache-2.0
"""Applying cancellation requests (#16 part 1, ADR-0025 §1a and §4).

* the lease holder alone records ``execution.cancel_requested``, once per
  request, in a fenced commit, with the decision ADR-0025 defines;
* cleanup is rename first, verify after: a concurrent change is preserved in
  ``rejected/`` and reported, never deleted and never applied;
* invalid entries are set aside, crash leftovers settled, I11 holds throughout;
* a stale fence or a released lease records nothing and touches no file.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import multiprocessing
import os
import stat
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from ilmar.adapters.sqlite import SQLiteExecutionStore
from ilmar.core import cancel_inbox as fs
from ilmar.core.cancellation import Cancellations
from ilmar.core.journal import Journal
from ilmar.core.layout import WorkspaceLayout
from ilmar.core.ownership import ExecutionLease, ExecutionLeases, Ownership
from ilmar.core.state_machine import ExecutionStateMachine
from ilmar.domain.errors import FencingError, LedgerIntegrityError
from ilmar.domain.event_history import verify_lines
from ilmar.domain.events import Actor, ActorKind, Event, EventType
from ilmar.domain.execution import Execution, ExecutionState
from ilmar.domain.ledger import Commit, Operation, OperationKind
from ilmar.domain.tasks import TaskRef

from helpers import at

MACHINE = ExecutionStateMachine(max_attempts=3)
FINAL = fs.final_name("e1")


@dataclass
class World:
    layout: WorkspaceLayout
    store: SQLiteExecutionStore
    ownership: Ownership
    journal: Journal
    leases: ExecutionLeases
    lease: ExecutionLease
    windows: dict[str, Callable[[], None]]

    def cancellations(self, journal: Journal | None = None) -> Cancellations:
        tokens = (f"{n:032x}" for n in itertools.count(1))
        return Cancellations(
            store=self.store,
            journal=journal or self.journal,
            layout=self.layout,
            new_token=lambda: next(tokens),
            window=self._window,
        )

    def _window(self, name: str) -> None:
        action = self.windows.pop(name, None)
        if action is not None:
            action()

    @property
    def box(self) -> Path:
        return self.layout.coordinator_root.joinpath(*fs.INBOX_PARTS)

    def inbox(self) -> int:
        return fs.open_inbox(self.layout.coordinator_root, create=True)

    def submit(self, actor: str = "alice") -> fs.CancelRequest:
        fd = self.inbox()
        try:
            submission = fs.submit(fd, "e1", actor, now=at(5))
        finally:
            os.close(fd)
        assert submission.created
        return submission.request

    def execution(self) -> Execution:
        found = self.store.get("e1")
        assert found is not None
        return found

    def requests(self) -> list[Event]:
        return [e for e in self.store.events(execution_id="e1")
                if e.type is EventType.EXECUTION_CANCEL_REQUESTED]  # fmt: skip

    def names(self) -> list[str]:
        return sorted(os.listdir(self.box)) if self.box.exists() else []

    def rejected(self) -> list[str]:
        directory = self.box / fs.REJECTED
        return sorted(os.listdir(directory)) if directory.exists() else []

    def check_i11(self) -> None:
        report = verify_lines(*self.store.history_snapshot())
        assert report.failures == (), report.failures


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    state = tmp_path.resolve() / "state"
    state.mkdir()
    layout = WorkspaceLayout.under(state)
    store = SQLiteExecutionStore(tmp_path / "executions.sqlite3")
    ownership = Ownership.take(layout=layout, store=store, instance_id="inst", now=at(0))
    journal = Journal(store=store, ownership=ownership, clock=lambda: at(10))
    execution, transition = MACHINE.start(TaskRef("fake", "1"), execution_id="e1", now=at(1))
    store.create(execution, transition, fence=ownership.fence)
    leases = ExecutionLeases()
    lease = leases.acquire("e1")
    yield World(layout, store, ownership, journal, leases, lease, {})
    ownership.release()
    store.close()


# -- decisions and recording --------------------------------------------------------------


def test_a_request_is_accepted_recorded_once_and_removed(world: World) -> None:
    request = world.submit()
    applied = world.cancellations().apply(world.execution(), world.lease)
    assert (applied.decision, applied.recorded, applied.reports) == ("accepted", True, ())
    (event,) = world.requests()
    assert event.data == {"request": request.request_id, "decision": "accepted"}
    assert (event.actor.kind.value, event.actor.ref) == ("human", "alice")
    assert event.reason == "cancel-requested"
    assert (event.instance, event.epoch) == ("inst", world.ownership.fence.epoch)
    assert world.names() == []
    assert world.execution().state is ExecutionState.QUEUED  # recording changes no row
    world.check_i11()


def test_applying_again_records_nothing_more(world: World) -> None:
    request = world.submit()
    cancellations = world.cancellations()
    cancellations.apply(world.execution(), world.lease)
    again = cancellations.apply(world.execution(), world.lease, validated=request)
    assert (again.decision, again.recorded) == ("accepted", False)
    assert len(world.requests()) == 1
    assert cancellations.apply(world.execution(), world.lease) == type(again)()


def test_the_request_the_watcher_validated_is_recorded_after_its_name_is_gone(
    world: World,
) -> None:
    request = world.submit()
    os.unlink(world.box / FINAL)
    applied = world.cancellations().apply(world.execution(), world.lease, validated=request)
    assert (applied.decision, applied.recorded) == ("accepted", True)
    assert world.requests()[0].data["request"] == request.request_id


def test_a_request_for_a_finished_execution_is_already_terminal(world: World) -> None:
    updated, step = MACHINE.advance(world.execution(), ExecutionState.FAILED, now=at(2),
                                    reason="r", error="gave up")  # fmt: skip
    failed = Commit(applied=((updated, step),), reasons={"e1": "agent-failed"})
    world.journal.record(failed, lease=world.lease, execution_id="e1")
    world.submit()
    applied = world.cancellations().apply(world.execution(), world.lease)
    assert applied.decision == "already-terminal"
    assert world.names() == []
    world.check_i11()


def test_a_request_after_a_publish_intent_is_too_late(world: World) -> None:
    fence = world.ownership.fence
    publish = Operation.intended(OperationKind.PUBLISH_REVISION, "e1", 1, fence=fence, now=at(3))
    world.journal.record(Commit(operations=(publish,)), lease=world.lease, execution_id="e1")
    world.submit()
    applied = world.cancellations().apply(world.execution(), world.lease)
    assert applied.decision == "too-late"
    assert not world.cancellations().accepted("e1")
    world.check_i11()


def test_a_second_request_after_an_accepted_one_is_a_duplicate(world: World) -> None:
    cancellations = world.cancellations()
    world.submit("alice")
    cancellations.apply(world.execution(), world.lease)
    second = world.submit("bob")
    applied = cancellations.apply(world.execution(), world.lease)
    assert (applied.decision, applied.recorded) == ("duplicate", True)
    assert [e.data["decision"] for e in world.requests()] == ["accepted", "duplicate"]
    assert world.requests()[1].data["request"] == second.request_id
    assert world.names() == []


# -- invalid entries and the watcher's read -----------------------------------------------


def test_an_invalid_entry_is_set_aside_reported_and_never_applied(world: World) -> None:
    fd = world.inbox()
    os.close(fd)
    junk = world.box / FINAL
    junk.write_text('{"schema":"ilmar.cancel-request/1","force":true}')
    junk.chmod(0o600)
    applied = world.cancellations().apply(world.execution(), world.lease)
    assert applied.decision is None
    assert world.requests() == []
    (report,) = applied.reports
    assert "rejected/" in report
    assert world.names() == [fs.REJECTED]
    (kept,) = world.rejected()
    assert (world.box / fs.REJECTED / kept).read_text().endswith('"force":true}')


def test_a_symlink_is_set_aside_without_touching_its_target(world: World, tmp_path: Path) -> None:
    os.close(world.inbox())
    target = tmp_path / "precious.json"
    target.write_text("keep me")
    (world.box / FINAL).symlink_to(target)
    applied = world.cancellations().apply(world.execution(), world.lease)
    assert world.requests() == []
    assert applied.reports
    assert target.read_text() == "keep me"
    (kept,) = world.rejected()
    assert (world.box / fs.REJECTED / kept).is_symlink()


def test_the_watcher_read_never_writes_or_creates(world: World) -> None:
    cancellations = world.cancellations()
    assert cancellations.read("e1").empty
    assert not world.box.parent.exists()  # reading did not create the inbox
    os.close(world.inbox())
    os.mkfifo(world.box / FINAL, 0o600)
    before = world.names()
    assert cancellations.read("e1").problem == "not a regular file"
    assert world.names() == before


# -- races: rename first, verify after ----------------------------------------------------


def _valid_file(world: World, path: Path, request_id: str, actor: str = "mallory") -> None:
    fields = {"schema": fs.SCHEMA, "request": request_id, "execution": "e1", "actor": actor,
              "written_at": "2026-11-09T10:00:00Z"}  # fmt: skip
    path.write_text(fs.encode(fields))
    path.chmod(0o600)


def test_a_request_replaced_after_validation_is_preserved_not_deleted(world: World) -> None:
    first = world.submit()
    other = "q-" + "b" * 32

    def replace() -> None:  # a same-user writer replaces the name after the read
        staged = world.box / "staged"
        _valid_file(world, staged, other)
        os.replace(staged, world.box / FINAL)

    world.windows["recorded"] = replace
    applied = world.cancellations().apply(world.execution(), world.lease)
    assert applied.decision == "accepted"
    assert [e.data["request"] for e in world.requests()] == [first.request_id]
    (report,) = applied.reports
    assert other in report
    assert "resubmit" in report
    (kept,) = world.rejected()
    assert other in (world.box / fs.REJECTED / kept).read_text()  # preserved, not deleted


def test_a_private_name_changed_before_verification_is_preserved(world: World) -> None:
    world.submit()

    def tamper() -> None:
        (applying,), _ = fs.leftovers(fd := world.inbox(), "e1")
        os.close(fd)
        _valid_file(world, world.box / applying, "q-" + "c" * 32)

    world.windows["taken"] = tamper
    applied = world.cancellations().apply(world.execution(), world.lease)
    assert len(applied.reports) == 1
    assert len(world.rejected()) == 1
    assert [n for n in world.names() if n != fs.REJECTED] == []


def test_a_request_removed_after_validation_is_still_recorded(world: World) -> None:
    request = world.submit()
    world.windows["validated"] = lambda: os.unlink(world.box / FINAL)
    applied = world.cancellations().apply(world.execution(), world.lease)
    assert (applied.decision, applied.recorded, applied.reports) == ("accepted", True, ())
    assert world.requests()[0].data["request"] == request.request_id


def test_no_request_is_lost_while_submitters_race_the_applier(world: World) -> None:
    """Every published request ends recorded or preserved on disk, never deleted
    unrecorded, however submissions interleave with apply."""
    published: list[str] = []
    failures: list[str] = []
    stop = threading.Event()

    def submitter() -> None:
        fd = world.inbox()
        try:
            while not stop.is_set():
                try:
                    submission = fs.submit(fd, "e1", "alice", now=at(5))
                except fs.InvalidEntryError as error:  # three removed temporary names
                    failures.append(str(error))
                    continue
                if submission.created:
                    published.append(submission.request.request_id)
        finally:
            os.close(fd)

    thread = threading.Thread(target=submitter)
    thread.start()
    cancellations = world.cancellations()
    deadline = time.monotonic() + 30
    passes = 0
    try:
        # On a loaded machine 200 passes can end before the second submission: go on
        # until there were two, or the submitter died, or the time is up.
        while passes < 200 or (
            len(published) < 2 and thread.is_alive() and time.monotonic() < deadline
        ):
            cancellations.apply(world.execution(), world.lease)
            passes += 1
    finally:
        stop.set()
        thread.join()
    cancellations.apply(world.execution(), world.lease)  # settle the last one
    recorded = {str(e.data["request"]) for e in world.requests()}
    on_disk = set()
    for name in world.rejected():
        on_disk.add((world.box / fs.REJECTED / name).read_text())
    for request_id in published:
        assert request_id in recorded or any(request_id in text for text in on_disk), request_id
    assert len(published) > 1
    assert [f for f in failures if "kept changing" not in f] == []  # never anything else
    assert [n for n in world.names() if n != fs.REJECTED] == []
    world.check_i11()


# -- crash leftovers ----------------------------------------------------------------------


def test_a_leftover_private_name_of_a_recorded_request_is_removed(world: World) -> None:
    request = world.submit()
    world.cancellations().apply(world.execution(), world.lease, validated=request)
    # As if the worker crashed after recording and renaming, before unlinking:
    _valid_file(world, world.box / fs.applying_name("e1", "f" * 32), request.request_id)
    applied = world.cancellations().apply(world.execution(), world.lease)
    assert applied.reports == ()
    assert world.names() == []


def test_a_leftover_private_name_of_an_unrecorded_request_is_preserved(world: World) -> None:
    os.close(world.inbox())
    _valid_file(world, world.box / fs.applying_name("e1", "f" * 32), "q-" + "d" * 32)
    applied = world.cancellations().apply(world.execution(), world.lease)
    (report,) = applied.reports
    assert "q-" + "d" * 32 in report
    assert world.requests() == []
    assert len(world.rejected()) == 1


def test_a_submitter_crash_leftover_is_applied_and_both_names_removed(world: World) -> None:
    os.close(world.inbox())
    request_id = "q-" + "e" * 32
    temporary = world.box / fs.temporary_name("e1", request_id)
    _valid_file(world, temporary, request_id, actor="alice")
    os.link(temporary, world.box / FINAL)
    applied = world.cancellations().apply(world.execution(), world.lease)
    assert (applied.decision, applied.reports) == ("accepted", ())
    assert world.names() == []


def test_an_inert_temporary_file_stays_until_a_request_is_accepted(world: World) -> None:
    os.close(world.inbox())
    temporary = world.box / fs.temporary_name("e1", "q-" + "1" * 32)
    temporary.write_text("half")
    temporary.chmod(0o600)
    cancellations = world.cancellations()
    cancellations.apply(world.execution(), world.lease)
    assert world.names() == [temporary.name]  # maybe a live submitter's: left alone
    world.submit()
    cancellations.apply(world.execution(), world.lease)
    cancellations.apply(world.execution(), world.lease)
    assert world.names() == []


# -- fencing ------------------------------------------------------------------------------


def test_a_released_lease_records_nothing_and_touches_no_file(world: World) -> None:
    world.submit()
    before = (world.names(), (world.box / FINAL).read_bytes())
    world.lease.release()
    with pytest.raises(FencingError):
        world.cancellations().apply(world.execution(), world.lease)
    assert world.requests() == []
    assert (world.names(), (world.box / FINAL).read_bytes()) == before


def test_a_superseded_coordinator_records_nothing_and_touches_no_file(world: World) -> None:
    world.submit()
    before = (world.names(), (world.box / FINAL).read_bytes())
    stale = world.cancellations()
    world.ownership.release()
    successor = Ownership.take(layout=world.layout, store=world.store, instance_id="inst",
                               now=at(20))  # fmt: skip
    try:
        with pytest.raises(FencingError):
            stale.apply(world.execution(), world.lease)
        assert world.requests() == []
        assert (world.names(), (world.box / FINAL).read_bytes()) == before
    finally:
        successor.release()


def test_a_cancel_event_for_another_execution_is_refused_by_the_journal(world: World) -> None:
    fence = world.ownership.fence
    other, transition = MACHINE.start(TaskRef("fake", "2"), execution_id="e2", now=at(1))
    world.store.create(other, transition, fence=fence)
    context = world.journal.events.context(fence)
    event = Event.create(
        EventType.EXECUTION_CANCEL_REQUESTED, at=context.at, instance=context.instance,
        epoch=context.epoch, actor=Actor(ActorKind.HUMAN, "alice"), execution="e2",
        reason="cancel-requested", data={"request": "q-" + "a" * 32, "decision": "accepted"},
    )  # fmt: skip
    before = world.store.events()
    with pytest.raises(LedgerIntegrityError, match="cannot change records of e2"):
        world.journal.record(Commit(extra_events=(event,)), lease=world.lease, execution_id="e1")
    assert world.store.events() == before


# -- ADR-0025 acceptance (audit of #16) ---------------------------------------------------

_FORK = multiprocessing.get_context("fork")
PROTOCOL_STEPS = ["created", "written", "synced", "linked", "unlinked"]


def _crash_submitting(root: str, step: str) -> None:
    def crash(name: str) -> None:
        if name == step:
            os._exit(9)

    fs._step = crash
    fd = fs.open_inbox(Path(root), create=True)
    fs.submit(fd, "e1", "alice", now=at(5))
    os._exit(0)


@pytest.mark.parametrize("step", PROTOCOL_STEPS)
def test_a_submitter_killed_at_any_step_then_the_worker_applies_at_most_one(
    world: World, step: str
) -> None:
    os.close(world.inbox())
    child = _FORK.Process(target=_crash_submitting, args=(str(world.layout.coordinator_root), step))
    child.start()
    child.join(30)
    assert child.exitcode == 9
    published = PROTOCOL_STEPS.index(step) >= PROTOCOL_STEPS.index("linked")
    names = world.names()
    assert ("e1.json" in names) == published  # nothing, an inert temporary file, or one request
    cancellations = world.cancellations()
    applied = cancellations.apply(world.execution(), world.lease)
    assert len(world.requests()) == int(published)
    assert applied.reports == ()
    if published:  # applied; its companion temporary name (same inode) is removed too
        assert world.names() == []
    else:  # an inert temporary file may be a live submitter's: kept until a request is applied
        assert [n for n in world.names() if not n.startswith(".tmp-")] == []
        world.submit("bob")  # a later submission behaves as specified
        cancellations.apply(world.execution(), world.lease)
        assert [e.actor.ref for e in world.requests()] == ["bob"]
        cancellations.apply(world.execution(), world.lease)  # the next safe point
        assert world.names() == []  # the inert leftover goes once a request was applied
    world.check_i11()


class Crash(BaseException):
    """A worker death: no handler below the test catches it."""


def test_a_worker_killed_between_the_two_removals_records_once_and_cleans_up(
    world: World,
) -> None:
    """The submitter's crash leftover (final and temporary name, one inode): the
    worker removes the private name, dies before the companion; the next apply
    records nothing more and removes the companion."""
    os.close(world.inbox())
    request_id = "q-" + "e" * 32
    temporary = world.box / fs.temporary_name("e1", request_id)
    _valid_file(world, temporary, request_id, actor="alice")
    os.link(temporary, world.box / FINAL)
    cancellations = world.cancellations()
    original = cancellations._remove_companion

    def die(fd: int, execution: Any, request: Any) -> None:
        raise Crash

    cancellations._remove_companion = die  # type: ignore[method-assign]
    with pytest.raises(Crash):
        cancellations.apply(world.execution(), world.lease)
    assert len(world.requests()) == 1
    assert world.names() == [temporary.name]  # the private name is gone, the companion stays
    cancellations._remove_companion = original  # type: ignore[method-assign]
    applied = cancellations.apply(world.execution(), world.lease)
    assert applied.reports == ()
    assert len(world.requests()) == 1  # recorded once
    assert world.names() == []
    world.check_i11()


# The check-then-unlink race: every window, every concurrent change (ADR-0025 §1a).

WINDOWS = ["validated", "recorded", "taken", "verified"]


@dataclass
class Made:
    """What a concurrent change put in the inbox, to find it again afterwards."""

    kind: str
    fingerprint: object = None


def _replace_with(world: World, kind: str, tmp: Path) -> Made:
    staged = world.box / ".staged"
    if kind == "valid":
        _valid_file(world, staged, "q-" + "b" * 32, actor="mallory")
        made = Made(kind, staged.read_bytes())
    elif kind == "invalid":
        staged.write_text('{"not":"a request"}')
        staged.chmod(0o600)
        made = Made(kind, staged.read_bytes())
    elif kind == "symlink":
        target = tmp / "valid-elsewhere.json"
        _valid_file(world, target, "q-" + "c" * 32)
        staged.symlink_to(target)
        made = Made(kind, str(target))
    else:
        os.mkfifo(staged, 0o600)
        made = Made(kind)
    os.replace(staged, world.box / FINAL)  # the concurrent writer's own rename
    return made


def _found(world: World, made: Made) -> list[str]:
    """Where an entry that change made is now: the final name or under rejected/."""
    places = [world.box / FINAL] + [world.box / fs.REJECTED / n for n in world.rejected()]
    return [str(path) for path in places if os.path.lexists(path) and _is(path, made)]


def _is(path: Path, made: Made) -> bool:
    if made.kind == "symlink":
        return path.is_symlink() and os.readlink(path) == made.fingerprint
    if made.kind == "fifo":
        return stat.S_ISFIFO(path.lstat().st_mode)
    regular = path.is_file() and not path.is_symlink()
    return regular and path.read_bytes() == made.fingerprint


CHANGES = ["valid", "invalid", "symlink", "fifo", "delete", "remove-companion"]


@pytest.mark.parametrize("change", CHANGES)
@pytest.mark.parametrize("window", WINDOWS)
def test_every_window_and_concurrent_change(
    world: World, tmp_path: Path, window: str, change: str
) -> None:
    os.close(world.inbox())
    # The validated request is a submitter's crash leftover, so a companion exists.
    request_id = "q-" + "a" * 32
    temporary = world.box / fs.temporary_name("e1", request_id)
    _valid_file(world, temporary, request_id, actor="alice")
    os.link(temporary, world.box / FINAL)
    target = tmp_path / "valid-elsewhere.json"
    made: list[Made] = []

    def act() -> None:
        if change == "delete":
            with contextlib.suppress(FileNotFoundError):
                os.unlink(world.box / FINAL)
        elif change == "remove-companion":  # as its own CLI would
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary)
        else:
            made.append(_replace_with(world, change, tmp_path))

    world.windows[window] = act
    events_before = len(world.store.events(execution_id="e1"))
    applied = world.cancellations().apply(world.execution(), world.lease)
    # The validated request is recorded exactly once, and no other event.
    (event,) = world.requests()
    assert (event.data["request"], event.actor.ref) == (request_id, "alice")
    assert len(world.store.events(execution_id="e1")) == events_before + 1
    # Every entry that was not verified survives, at the final name or under rejected/.
    for entry in made:
        assert len(_found(world, entry)) == 1, (entry, world.names(), world.rejected())
        moved_aside = any(fs.REJECTED in place for place in _found(world, entry))
        if moved_aside:
            assert any("rejected/" in report for report in applied.reports)
    if target.exists():  # no symlink target is touched
        assert fs.SCHEMA in target.read_text()
    assert not os.path.lexists(temporary)  # the verified request's companion is gone
    world.check_i11()


def test_a_tight_loop_of_mixed_entries_loses_nothing(world: World, tmp_path: Path) -> None:  # noqa: C901, PLR0915 - older than the size limit
    """A writer creates entries of every kind at the final name as fast as it can
    while the worker applies and cleans up. Every entry is accounted for: valid
    requests recorded once (and only then deleted), everything else preserved;
    nothing unvalidated is recorded, no symlink target is touched."""
    os.close(world.inbox())
    created: list[Made] = []
    valid_ids: list[str] = []
    stop = threading.Event()
    counter = itertools.count()

    def writer() -> None:
        while not stop.is_set():
            n = next(counter)
            kind = ("valid", "invalid", "symlink", "fifo")[n % 4]
            staged = world.box / f".staged-{n}"
            if kind == "valid":
                request_id = f"q-{n:032x}"
                _valid_file(world, staged, request_id)
                entry = Made(kind, staged.read_bytes())
            elif kind == "invalid":
                staged.write_text(f'{{"n":{n}}}')
                staged.chmod(0o600)
                entry = Made(kind, staged.read_bytes())
            elif kind == "symlink":
                target = tmp_path / f"target-{n}.json"
                _valid_file(world, target, f"q-{n:032x}")
                staged.symlink_to(target)
                entry = Made(kind, str(target))
            else:
                os.mkfifo(staged, 0o600)
                entry = Made(kind, n)
            try:
                os.link(staged, world.box / FINAL, follow_symlinks=False)
            except FileExistsError:
                os.unlink(staged)
                continue
            os.unlink(staged)
            created.append(entry)
            if kind == "valid":
                valid_ids.append(f"q-{n:032x}")

    thread = threading.Thread(target=writer)
    thread.start()
    cancellations = world.cancellations()
    try:
        for _ in range(300):
            cancellations.apply(world.execution(), world.lease)
        # A slow machine may give the writer too little time in 300 rounds:
        # keep going until it has made enough entries, for 60 seconds at most.
        deadline = time.monotonic() + 60
        while len(created) <= 20 and time.monotonic() < deadline:
            cancellations.apply(world.execution(), world.lease)
    finally:
        stop.set()
        thread.join()
    cancellations.apply(world.execution(), world.lease)  # settle the last entry
    recorded = [str(e.data["request"]) for e in world.requests()]
    assert len(recorded) == len(set(recorded))  # never twice
    assert set(recorded) <= set(valid_ids)  # nothing unvalidated
    assert len(created) > 20, f"only {len(created)} entries after 60 seconds"
    rejected = world.box / fs.REJECTED
    kept = sorted(os.listdir(rejected)) if rejected.exists() else []
    fifos = sum(1 for n in kept if stat.S_ISFIFO((rejected / n).lstat().st_mode))
    links = {os.readlink(rejected / n) for n in kept if (rejected / n).is_symlink()}
    contents = {(rejected / n).read_bytes() for n in kept if (rejected / n).is_file()
                and not (rejected / n).is_symlink()}  # fmt: skip
    for entry in created:
        if entry.kind == "valid":
            request_id = json.loads(entry.fingerprint)["request"]  # type: ignore[arg-type]
            assert request_id in recorded or entry.fingerprint in contents, request_id
        elif entry.kind == "invalid":
            assert entry.fingerprint in contents
        elif entry.kind == "symlink":
            assert entry.fingerprint in links
            assert fs.SCHEMA in Path(str(entry.fingerprint)).read_text()  # untouched
    assert fifos == sum(1 for e in created if e.kind == "fifo")
    assert [n for n in world.names() if n != fs.REJECTED] == []
    world.check_i11()

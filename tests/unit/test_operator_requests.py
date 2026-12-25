# SPDX-License-Identifier: Apache-2.0
"""Requests a person leaves for a running loop (ADR-0047, #168).

The inbox follows ADR-0025's rules; the owner applies a request in one fenced
commit, with the person as the actor, and declines one that no longer applies.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ilmar.adapters.memory import InMemoryExecutionStore
from ilmar.core import cancel_inbox
from ilmar.core import operator_requests as requests
from ilmar.core.layout import WorkspaceLayout
from ilmar.core.ownership import Ownership
from ilmar.domain.budget import Suspension, SuspensionReason
from ilmar.domain.errors import FencingError
from ilmar.domain.events import Actor, ActorKind, EventContext, EventType
from ilmar.domain.gates import TrialAuthorized, TrialTerms
from ilmar.domain.ledger import Commit

NOW = datetime(2026, 3, 1, 12, tzinfo=UTC)
TERMS = TrialTerms(
    repository_id=987654321, repository="someone/ilmar-disposable", agent_version="2.1.318",
    max_executions=2, max_spend_micros=3_000_000, starts_at=NOW - timedelta(hours=1),
    expires_at=NOW + timedelta(hours=1), purpose="https://github.com/Obtuse8053/Ilmar/issues/93",
)  # fmt: skip


@pytest.fixture
def root(tmp_path: Path) -> Path:
    state = tmp_path.resolve() / "state"
    state.mkdir(mode=0o700)
    layout = WorkspaceLayout.under(state)
    layout.coordinator_root.mkdir(mode=0o700)
    return layout.coordinator_root


@pytest.fixture
def inbox(root: Path) -> Iterator[int]:
    fd = requests.open_operator_inbox(WorkspaceLayout.under(root.parent), create=True)
    try:
        yield fd
    finally:
        os.close(fd)


@pytest.fixture
def store() -> InMemoryExecutionStore:
    return InMemoryExecutionStore()


def owner(root: Path, store: InMemoryExecutionStore) -> Ownership:
    return Ownership.take(layout=WorkspaceLayout.under(root.parent), store=store,
                          instance_id="inst", now=NOW)  # fmt: skip


def authorize(root: Path, store: InMemoryExecutionStore) -> None:
    with owner(root, store) as held:
        context = EventContext(at=NOW, instance="inst", epoch=held.fence.epoch,
                               actor=Actor(ActorKind.HUMAN, "alice"))  # fmt: skip
        store.commit(held.fence, Commit(gate=TrialAuthorized(TERMS, NOW)), context=context)


def apply(root: Path, store: InMemoryExecutionStore, inbox: int) -> tuple[requests.Outcome, ...]:
    with owner(root, store) as held:
        return requests.apply_pending(store, held, inbox, instance_id="inst", now=lambda: NOW)


def names(inbox: int) -> set[str]:
    return set(os.listdir(inbox))


# -- submitting and reading ----------------------------------------------------------------


def test_a_request_is_published_once_and_read_back(inbox: int) -> None:
    first = requests.submit(inbox, "end-trial", "alice", now=NOW, trial=5)
    second = requests.submit(inbox, "end-trial", "bob", now=NOW, trial=5)
    assert first.created
    assert not second.created
    assert second.request.request_id == first.request.request_id  # the first wins
    read = requests.read_request(inbox, "end-trial").request
    assert read is not None
    assert (read.actor, read.trial, read.note) == ("alice", 5, None)
    assert names(inbox) == {"end-trial.json"}  # no temporary name is left
    assert requests.pending(inbox)


def test_each_kind_has_its_own_name(inbox: int) -> None:
    requests.submit(inbox, "end-trial", "alice", now=NOW, trial=1)
    requests.submit(inbox, "suspend", "bob", now=NOW, note="maintenance")
    assert names(inbox) == {"end-trial.json", "suspend.json"}
    suspend = requests.read_request(inbox, "suspend").request
    assert suspend is not None
    assert (suspend.actor, suspend.note, suspend.trial) == ("bob", "maintenance", None)


@pytest.mark.parametrize(
    ("kind", "values"),
    [
        ("end-trial", {"trial": None}),
        ("end-trial", {"trial": 0}),
        ("suspend", {"note": "bell\x07"}),
        ("suspend", {"note": "x" * 201}),
        ("restart", {}),
    ],
)  # fmt: skip
def test_invalid_input_is_refused_before_anything_is_written(
    inbox: int, kind: str, values: dict[str, object]
) -> None:
    with pytest.raises(ValueError, match=r"trial|note|kind"):
        requests.submit(inbox, kind, "alice", now=NOW, **values)  # type: ignore[arg-type]
    assert names(inbox) == set()


def test_an_invalid_actor_is_refused(inbox: int) -> None:
    with pytest.raises(ValueError, match="--as"):
        requests.submit(inbox, "suspend", "Alice", now=NOW, note="")


def test_concurrent_submitters_agree_on_one_request(inbox: int) -> None:
    results: list[requests.Submission] = []
    lock = threading.Lock()

    def submitter(actor: str) -> None:
        found = requests.submit(inbox, "suspend", actor, now=NOW, note="")
        with lock:
            results.append(found)

    threads = [threading.Thread(target=submitter, args=(f"p{i}",)) for i in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(r.created for r in results) == 1
    assert len({(r.request.request_id, r.request.actor) for r in results}) == 1
    assert names(inbox) == {"suspend.json"}


def write_entry(inbox: int, name: str, content: bytes, mode: int = 0o600) -> None:
    fd = os.open(name, os.O_CREAT | os.O_WRONLY | os.O_EXCL, mode, dir_fd=inbox)
    try:
        os.write(fd, content)
        os.fchmod(fd, mode)
    finally:
        os.close(fd)


def valid_bytes(**changes: str) -> bytes:
    fields = {
        "schema": "ilmar.suspend-request/1", "request": "q-" + "a" * 32, "actor": "alice",
        "note": "", "written_at": "2026-03-01T12:00:00Z", **changes,
    }  # fmt: skip
    return cancel_inbox.encode(fields).encode()


@pytest.mark.parametrize(
    "content",
    [
        b"not json",
        valid_bytes(schema="ilmar.cancel-request/1"),
        valid_bytes(actor="Alice"),
        valid_bytes(request="q-1"),
        valid_bytes(note="\x07"),
        valid_bytes()[:-1] + b',"extra":"x"}',
        valid_bytes().replace(b":", b": ", 1),  # not canonical
        b"x" * 2000,
    ],
)  # fmt: skip
def test_a_malformed_entry_is_never_a_request(inbox: int, content: bytes) -> None:
    write_entry(inbox, "suspend.json", content)
    reading = requests.read_request(inbox, "suspend")
    assert reading.request is None
    assert reading.problem is not None


def test_an_entry_open_to_others_or_a_symlink_is_never_a_request(inbox: int) -> None:
    write_entry(inbox, "suspend.json", valid_bytes(), mode=0o644)
    assert requests.read_request(inbox, "suspend").problem == "open to other users (mode 644)"
    os.symlink("/etc/passwd", "end-trial.json", dir_fd=inbox)
    assert requests.read_request(inbox, "end-trial").problem == "a symlink at the request name"


def test_a_foreign_hard_link_is_never_a_request(inbox: int, tmp_path: Path) -> None:
    write_entry(inbox, "suspend.json", valid_bytes())
    os.link("suspend.json", "elsewhere", src_dir_fd=inbox, dst_dir_fd=inbox)
    assert "hard link" in str(requests.read_request(inbox, "suspend").problem)


def test_an_inbox_open_to_others_is_refused(root: Path) -> None:
    layout = WorkspaceLayout.under(root.parent)
    os.close(requests.open_operator_inbox(layout, create=True))
    (root / "requests" / "operator").chmod(0o750)
    with pytest.raises(requests.UnsafeInboxError):
        requests.open_operator_inbox(layout, create=False)


def test_the_operator_inbox_is_apart_from_the_cancel_inbox(root: Path) -> None:
    os.close(requests.open_operator_inbox(WorkspaceLayout.under(root.parent), create=True))
    assert (root / "requests" / "operator").is_dir()
    assert not (root / "requests" / "cancel").exists()


# -- applying ------------------------------------------------------------------------------


def test_an_end_trial_request_revokes_the_trial_as_the_person(
    root: Path, store: InMemoryExecutionStore, inbox: int
) -> None:
    authorize(root, store)
    submitted = requests.submit(inbox, "end-trial", "bob", now=NOW, trial=1)
    (outcome,) = apply(root, store, inbox)
    assert (outcome.decision, outcome.actor) == ("applied", "bob")
    (trial,) = store.trial_records()
    assert (trial.revoked_at, trial.revoked_by) == (NOW, "bob")
    (event,) = [e for e in store.events() if e.type is EventType.INSTANCE_TRIAL_REVOKED]
    assert (event.actor.kind, event.actor.ref) == (ActorKind.HUMAN, "bob")
    assert dict(event.data) == {"record_seq": 1, "request": submitted.request.request_id}
    assert names(inbox) == set()  # removed only after the commit


def test_a_suspend_request_suspends_with_the_note(
    root: Path, store: InMemoryExecutionStore, inbox: int
) -> None:
    submitted = requests.submit(inbox, "suspend", "carol", now=NOW, note="disk full")
    (outcome,) = apply(root, store, inbox)
    assert outcome.decision == "applied"
    assert store.suspension() == Suspension(SuspensionReason.OPERATOR, NOW, "disk full")
    (event,) = [e for e in store.events() if e.type is EventType.INSTANCE_SUSPENDED]
    assert (event.reason, event.actor.ref) == ("operator-suspended", "carol")
    assert dict(event.data) == {"request": submitted.request.request_id}


def declined(store: InMemoryExecutionStore) -> list[tuple[str | None, str | None, object]]:
    return [(e.reason, e.actor.ref, dict(e.data)) for e in store.events()
            if e.type is EventType.INSTANCE_REQUEST_DECLINED]  # fmt: skip


def test_a_request_for_another_trial_is_declined_as_stale(
    root: Path, store: InMemoryExecutionStore, inbox: int
) -> None:
    authorize(root, store)
    submitted = requests.submit(inbox, "end-trial", "bob", now=NOW, trial=7)
    (outcome,) = apply(root, store, inbox)
    assert outcome.decision == "stale"
    assert store.trial_records()[0].revoked_at is None  # never acted on
    request_id = submitted.request.request_id
    assert declined(store) == [("stale", "bob", {"request": request_id, "kind": "end-trial"})]
    assert names(inbox) == set()


def test_an_end_trial_request_with_no_trial_in_force_is_stale(
    root: Path, store: InMemoryExecutionStore, inbox: int
) -> None:
    requests.submit(inbox, "end-trial", "bob", now=NOW, trial=1)
    assert apply(root, store, inbox)[0].decision == "stale"


def test_a_suspend_request_while_suspended_is_declined(
    root: Path, store: InMemoryExecutionStore, inbox: int
) -> None:
    with owner(root, store) as held:
        store.commit(held.fence, Commit(suspend=Suspension(SuspensionReason.KILL_SWITCH, NOW)))
    requests.submit(inbox, "suspend", "bob", now=NOW, note="")
    assert apply(root, store, inbox)[0].decision == "already-suspended"
    held_now = store.suspension()
    assert held_now is not None
    assert held_now.reason is SuspensionReason.KILL_SWITCH


def test_a_file_left_after_its_commit_is_declined_as_a_duplicate(
    root: Path, store: InMemoryExecutionStore, inbox: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crash after the commit, before the file is removed (ADR-0047 §5)."""
    submitted = requests.submit(inbox, "suspend", "bob", now=NOW, note="")

    def crash(*_: object, **__: object) -> None:
        raise OSError("crashed before the file was removed")

    monkeypatch.setattr(requests, "_remove", crash)
    with pytest.raises(OSError, match="crashed"):
        apply(root, store, inbox)
    assert store.suspension() is not None
    monkeypatch.undo()
    with owner(root, store) as held:
        store.commit(held.fence, Commit(resume=NOW), context=EventContext(
            at=NOW, instance="inst", epoch=held.fence.epoch,
            actor=Actor(ActorKind.HUMAN, "bob")))  # fmt: skip
    (outcome,) = apply(root, store, inbox)
    assert outcome.decision == "duplicate"  # recorded once, never applied twice
    assert store.suspension() is None
    request_id = submitted.request.request_id
    assert declined(store) == [("duplicate", "bob", {"request": request_id, "kind": "suspend"})]


def test_an_invalid_entry_is_set_aside_and_never_applied(
    root: Path, store: InMemoryExecutionStore, inbox: int
) -> None:
    write_entry(inbox, "suspend.json", b"not json")
    (outcome,) = apply(root, store, inbox)
    assert outcome.decision == "set-aside"
    assert store.suspension() is None
    assert names(inbox) == {"rejected"}
    assert len(os.listdir(root / "requests" / "operator" / "rejected")) == 1


def test_a_fenced_out_owner_applies_nothing_and_leaves_the_file(
    root: Path, store: InMemoryExecutionStore, inbox: int
) -> None:
    requests.submit(inbox, "suspend", "bob", now=NOW, note="")
    stale = owner(root, store)
    stale.release()
    with owner(root, store):  # another owner claimed the store: a new epoch
        pass
    with pytest.raises(FencingError):
        requests.apply_pending(store, stale, inbox, instance_id="inst", now=lambda: NOW)
    assert store.suspension() is None
    assert names(inbox) == {"suspend.json"}


def test_nothing_waiting_is_nothing_to_do(
    root: Path, store: InMemoryExecutionStore, inbox: int
) -> None:
    assert not requests.pending(inbox)
    assert apply(root, store, inbox) == ()
    assert declined(store) == []
    assert store.suspension() is None

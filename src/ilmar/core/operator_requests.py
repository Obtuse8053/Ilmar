# SPDX-License-Identifier: Apache-2.0
"""Requests a person leaves for a running loop (ADR-0047, #168).

``ilmar gate end-trial`` and ``ilmar suspend`` need the instance lock, which a
running ``ilmar run --loop`` holds for its whole life. When the lock is held,
they *submit* a request here instead, and the loop *applies* it between passes,
under its own fence, with the person as the actor.

* **The inbox** is ``<coordinator_root>/requests/operator/``. Every filesystem
  operation goes through :mod:`ilmar.core.cancel_inbox`'s audited routines
  (ADR-0025 §1a and §1b, generalised for ADR-0047 §2): no symlink at any
  level, mode 0700, owned by the account running Ilmar, never mountable into a
  sandbox. This module never opens, reads or links an inbox file itself.
* **The names** are fixed, one per kind: ``end-trial.json`` and
  ``suspend.json``. The first request of a kind wins; nothing is overwritten.
* **Reading** (:func:`read_request`) never writes and never raises for a bad
  entry: anything that fails a check is "no request", with a problem.
* **Applying** (:func:`apply_pending`) is done only by the loop that owns the
  instance: one fenced commit per request, then the file is removed (rename
  first, verify after). A request that no longer applies is declined and
  recorded (``instance.request_declined``); an invalid entry is moved aside to
  ``rejected/`` and never acted on.
"""

from __future__ import annotations

import contextlib
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from ilmar.core import cancel_inbox
from ilmar.core.cancel_inbox import InvalidEntryError, UnsafeInboxError
from ilmar.core.layout import WorkspaceLayout
from ilmar.core.ownership import Ownership
from ilmar.domain.budget import Suspension, SuspensionReason
from ilmar.domain.events import (
    OPERATOR_REQUEST_KINDS,
    Actor,
    ActorKind,
    Event,
    EventContext,
    EventType,
)
from ilmar.domain.gates import TrialRevoked, trial_in_force
from ilmar.domain.ledger import Commit
from ilmar.ports.execution_store import ExecutionStore

__all__ = [
    "END_TRIAL",
    "KINDS",
    "SUSPEND",
    "InvalidEntryError",
    "OperatorRequest",
    "Outcome",
    "Reading",
    "Submission",
    "UnsafeInboxError",
    "apply_pending",
    "open_operator_inbox",
    "pending",
    "read_request",
    "submit",
]

END_TRIAL, SUSPEND = "end-trial", "suspend"
KINDS = OPERATOR_REQUEST_KINDS
INBOX_PARTS = ("requests", "operator")
NOTE_LIMIT = 200
SCHEMAS = {END_TRIAL: "ilmar.end-trial-request/1", SUSPEND: "ilmar.suspend-request/1"}
_KEYS = {
    END_TRIAL: frozenset({"schema", "request", "actor", "trial", "written_at"}),
    SUSPEND: frozenset({"schema", "request", "actor", "note", "written_at"}),
}
_TRIAL = re.compile(r"^[1-9][0-9]{0,15}$")
_REQUESTED = (
    EventType.INSTANCE_SUSPENDED,
    EventType.INSTANCE_TRIAL_REVOKED,
    EventType.INSTANCE_REQUEST_DECLINED,
)


@dataclass(frozen=True, slots=True)
class OperatorRequest:
    """A request that passed every check, with the identity it was read from."""

    kind: str
    request_id: str
    actor: str
    written_at: str
    trial: int | None  # end-trial: the trial it revokes
    note: str | None  # suspend: the note recorded with the suspension
    digest: str
    device: int
    inode: int


@dataclass(frozen=True, slots=True)
class Reading:
    """What :func:`read_request` found: a request, nothing, or a problem."""

    request: OperatorRequest | None = None
    problem: str | None = None

    @property
    def empty(self) -> bool:
        return self.request is None and self.problem is None


@dataclass(frozen=True, slots=True)
class Submission:
    request: OperatorRequest
    created: bool  # False: an earlier request of this kind stands, unchanged


@dataclass(frozen=True, slots=True)
class Outcome:
    """What the loop did with one entry: ``applied``, a declined reason code, or
    ``set-aside`` for an entry that was not a valid request."""

    kind: str
    decision: str
    request_id: str | None = None
    actor: str | None = None
    detail: str = ""

    def describe(self) -> str:
        who = f" by {self.actor} ({self.request_id})" if self.actor else ""
        detail = f" ({self.detail})" if self.detail else ""
        return f"{self.kind}{who}: {self.decision}{detail}"


def _check_kind(kind: str) -> None:
    if kind not in KINDS:
        raise ValueError(f"not an operator request kind: {kind!r}")


def note_ok(note: str) -> bool:
    """The rule ``ilmar suspend`` applies to ``--note``: printable, at most 200."""
    return len(note) <= NOTE_LIMIT and note.isprintable()


# -- opening ------------------------------------------------------------------------------


def open_operator_inbox(layout: WorkspaceLayout, *, create: bool, uid: int | None = None) -> int:
    """A descriptor of the layout's ``coordinator_root/requests/operator``, opened by
    ADR-0025's rules. Raises :class:`UnsafeInboxError` or ``FileNotFoundError``."""
    return cancel_inbox.open_inbox(
        layout.coordinator_root, create=create, uid=uid, parts=INBOX_PARTS
    )


def pending(inbox: int) -> bool:
    """Whether anything occupies a request name: a cheap look, never followed."""
    return any(cancel_inbox.occupied(inbox, kind) for kind in KINDS)


# -- validation ---------------------------------------------------------------------------


def read_request(inbox: int, kind: str, *, uid: int | None = None) -> Reading:
    """Whether a valid request of ``kind`` stands. Never writes, never raises for a
    bad entry."""
    _check_kind(kind)
    found, problem = cancel_inbox.read_validated(
        inbox, cancel_inbox.final_name(kind), kind, lambda raw: _parse(raw, kind),
        inbox=inbox, uid=uid,
    )  # fmt: skip
    if found is None:
        return Reading(problem=problem)
    return Reading(_request(kind, found.fields, found.digest, found.device, found.inode))


def _request(
    kind: str, fields: dict[str, str], digest: str, device: int, inode: int
) -> OperatorRequest:
    return OperatorRequest(
        kind=kind,
        request_id=fields["request"],
        actor=fields["actor"],
        written_at=fields["written_at"],
        trial=int(fields["trial"]) if kind == END_TRIAL else None,
        note=fields["note"] if kind == SUSPEND else None,
        digest=digest,
        device=device,
        inode=inode,
    )


def _parse(raw: bytes, kind: str) -> tuple[dict[str, str] | None, str | None]:
    value, problem = cancel_inbox.parse_strict(raw)
    if value is None:
        return None, problem
    if set(value) != _KEYS[kind]:
        return None, "not a request: unexpected keys"
    if value["schema"] != SCHEMAS[kind]:
        return None, "an unknown request schema"
    if kind == END_TRIAL and not _TRIAL.match(value["trial"]):
        return None, "a malformed trial number"
    if kind == SUSPEND and not note_ok(value["note"]):
        return None, "a note that is too long or not printable"
    problem = cancel_inbox.well_formed(value, raw)
    if problem is not None:
        return None, problem
    return value, None


# -- submission: the first request of a kind wins ------------------------------------------


def _checked_extra(kind: str, trial: int | None, note: str | None) -> dict[str, str]:
    """The field that only this kind carries, checked before anything is written."""
    if kind == END_TRIAL:
        if trial is None or not _TRIAL.match(str(trial)):
            raise ValueError("an end-trial request names the trial it revokes")
        return {"trial": str(trial)}
    if note is None or not note_ok(note):
        raise ValueError("--note must be printable text of at most 200 characters")
    return {"note": note}


def _encode_entry(fields: dict[str, str]) -> bytes:
    data = cancel_inbox.encode(fields).encode("utf-8")
    if len(data) > cancel_inbox.MAX_BYTES:
        raise ValueError("the request would be larger than 1 KiB")
    return data


def _standing_submission(inbox: int, kind: str, uid: int | None) -> Submission | None:
    """The answer when the name is already taken: the request that stands, ``None``
    to try again, or :class:`InvalidEntryError` for an entry that is not a request."""
    standing = read_request(inbox, kind, uid=uid)
    if standing.request is not None:
        return Submission(standing.request, created=False)
    if standing.empty:
        return None  # taken and removed meanwhile: try again
    raise InvalidEntryError(
        f"the inbox holds an invalid {kind} entry ({standing.problem}); the running "
        "loop will move it aside"
    ) from None


def submit(
    inbox: int,
    kind: str,
    actor: str,
    *,
    now: datetime,
    trial: int | None = None,
    note: str | None = None,
    uid: int | None = None,
    new_id: Callable[[], str] = cancel_inbox.new_request_id,
) -> Submission:
    """Publish a request of ``kind`` unless one is already there.

    Raises :class:`InvalidEntryError` when something other than a valid request
    holds the name (it is left untouched), :class:`UnsafeInboxError` when the
    filesystem cannot make hard links, and ``ValueError`` for invalid input."""
    _check_kind(kind)
    if not cancel_inbox.actor_ok(actor):
        raise ValueError("--as must be a short lower-case label, such as 'alice'")
    extra = _checked_extra(kind, trial, note)
    for _ in range(3):
        request_id = new_id()
        fields = {
            "schema": SCHEMAS[kind],
            "request": request_id,
            "actor": actor,
            "written_at": now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            **extra,
        }
        data = _encode_entry(fields)
        try:
            published = cancel_inbox.publish_entry(inbox, kind, request_id, data)
        except FileExistsError:
            answer = _standing_submission(inbox, kind, uid)
            if answer is not None:
                return answer
            continue
        if published is None:
            continue
        mine = _request(kind, fields, published.digest, published.device, published.inode)
        return Submission(mine, created=True)
    raise InvalidEntryError(f"the {kind} request entry kept changing; try again")


# -- applying: only the owner, between passes ----------------------------------------------


def apply_pending(
    store: ExecutionStore,
    ownership: Ownership,
    inbox: int,
    *,
    instance_id: str,
    now: Callable[[], datetime],
    token: Callable[[], str] = cancel_inbox.new_token,
    uid: int | None = None,
) -> tuple[Outcome, ...]:
    """Apply every standing request, one fenced commit each (ADR-0047 §3).

    ``store`` is the real execution store, never a trial admission wrapper. A
    ``FencingError`` propagates: a coordinator that lost ownership applies
    nothing, and the files stay for the next owner."""
    outcomes = []
    for kind in KINDS:
        reading = read_request(inbox, kind, uid=uid)
        if reading.empty:
            continue
        request = reading.request
        if request is None:
            outcomes.append(_set_aside(inbox, kind, str(reading.problem), token()))
            continue
        at = now()
        decision = _decide(store, request, at)
        context = EventContext(at=at, instance=instance_id, epoch=ownership.fence.epoch,
                               actor=Actor(ActorKind.HUMAN, request.actor),
                               request=request.request_id)  # fmt: skip
        if decision is None:
            if kind == END_TRIAL:
                commit = Commit(gate=TrialRevoked(at))
            else:
                suspension = Suspension(SuspensionReason.OPERATOR, at, request.note or "")
                commit = Commit(suspend=suspension)
        else:
            declined = Event.create(
                EventType.INSTANCE_REQUEST_DECLINED, at=at, instance=instance_id,
                epoch=ownership.fence.epoch, actor=context.actor, reason=decision,
                data={"request": request.request_id, "kind": kind},
            )  # fmt: skip
            commit = Commit(extra_events=(declined,))
        ownership.check()
        store.commit(ownership.fence, commit, context=context)
        _remove(inbox, request, token())
        detail = f"trial #{request.trial}" if kind == END_TRIAL else ""
        outcomes.append(Outcome(kind, decision or "applied", request.request_id, request.actor,
                                detail))  # fmt: skip
    return tuple(outcomes)


def _decide(store: ExecutionStore, request: OperatorRequest, at: datetime) -> str | None:
    """``None`` to apply the request, or why it is declined."""
    for event in store.events(types=_REQUESTED):
        if event.data.get("request") == request.request_id:
            return "duplicate"
    if request.kind == END_TRIAL:
        trial = trial_in_force(store.trial_records(), at)
        return None if trial is not None and trial.seq == request.trial else "stale"
    return None if store.suspension() is None else "already-suspended"


def _remove(inbox: int, request: OperatorRequest, token: str) -> None:
    """Rename first, verify after (ADR-0025 §1a): delete only the file that was read."""
    private = cancel_inbox.take(inbox, request.kind, token=token)
    if private is not None:
        identity = cancel_inbox.identify(inbox, private)
        read = (request.device, request.inode, request.digest)
        if identity is not None and (identity.device, identity.inode, identity.digest) == read:
            cancel_inbox.remove(inbox, private)
        else:  # not what was applied: keep it, out of the way, for a person to look at
            cancel_inbox.set_aside(inbox, private, request.kind, token=cancel_inbox.new_token())
    cancel_inbox.remove(inbox, cancel_inbox.temporary_name(request.kind, request.request_id))
    os.fsync(inbox)


def _set_aside(inbox: int, kind: str, problem: str, token: str) -> Outcome:
    with contextlib.suppress(FileNotFoundError):
        where = cancel_inbox.set_aside(inbox, cancel_inbox.final_name(kind), kind, token=token)
        os.fsync(inbox)
        return Outcome(kind, "set-aside", detail=f"{problem}; moved to {where}")
    return Outcome(kind, "set-aside", detail=f"{problem}; already gone")

# SPDX-License-Identifier: Apache-2.0
"""Gate records (ADR-0030 §2, ADR-0040): a person's statement that a mode's gate passed.

A gate record binds a mode to the evidence it rests on:

* the approved target, by its **immutable** repository ID (a rename keeps it;
  a fork has another), with the name it had when recorded, for people;
* the one agent version the evidence is for (an exact ``x.y.z``);
* the merged pull request that holds the gate evidence, and the immutable
  commit SHA a person reviewed it at (a URL alone can change meaning);
* the pinned-version live test run a person verified as passed;
* the *recorded* stream fixture for that same version, by path and SHA-256
  (ADR-0035: a synthetic fixture never counts);
* the Gate 1 record (#93).

Only a person writes one, with ``ilmar gate record``; nothing in the
coordinator does. A revocation is recorded, never a deletion.

**What Ilmar checks and what a person must.** Ilmar checks the *form* of every
field and, on the host, the fixture's provenance, version and digest. It does
not check that the live run passed, that Gate 1 passed, that the evidence PR
says what it should, or that the commit is the reviewed one: the person who
records the gate verifies those, and the record says who did.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta

GATED_MODES = ("supervised", "autonomous")
"""The modes a gate record may be written for. ``manual`` needs none."""
AUTONOMOUS = "autonomous"
GATE_VALID_FOR = timedelta(days=90)
"""ADR-0050 §3: how long an ``autonomous`` record holds after it is recorded or
last reviewed. A ``supervised`` one does not expire."""
REVIEW_NOTICE = timedelta(days=14)
"""ADR-0050 §3: how long before that Ilmar starts to say so."""
OPEN_CHANGE_REQUESTS = 3
"""ADR-0050 §4: with this many of its pull requests open, Ilmar takes no new task."""
ATTENDED_EXECUTIONS = 5
"""ADR-0050 §2: finished executions a repository other than the rehearsed one needs."""
ILMAR_REPOSITORY_ID = 1441625109
"""Ilmar's own repository on GitHub (Obtuse8053/Ilmar), by its immutable ID.
No gate record, trial or Mode 1 configuration may name it, and the loop refuses
it, or any fork of it, as the live target (ADR-0030 §5, ADR-0041). Its name is
refused too, as defence in depth."""

_VERSION = re.compile(r"^\d{1,4}\.\d{1,4}\.\d{1,6}$")
_REPOSITORY = re.compile(r"^[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}$")
_GITHUB = r"^https://github\.com/[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}/"
PULL_URL = re.compile(_GITHUB + r"pull/\d{1,9}$")
RUN_URL = re.compile(_GITHUB + r"actions/runs/\d{1,20}(/attempts/\d{1,4})?$")
GATE1_URL = re.compile(_GITHUB + r"(issues|pull)/\d{1,9}(#issuecomment-\d{1,20})?$")
FIXTURE_PATH = re.compile(r"^tests/fixtures/[A-Za-z0-9_./-]{1,200}\.json$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
COMMIT = re.compile(r"^[0-9a-f]{40}$")


@dataclass(frozen=True, slots=True)
class GateEvidence:
    """What a gate record states. Every field is checked; nothing is free text."""

    mode: str
    repository_id: int
    repository: str
    agent_version: str
    evidence: str
    evidence_commit: str
    live_test: str
    fixture: str
    fixture_sha256: str
    gate1: str

    def __post_init__(self) -> None:
        if self.mode not in GATED_MODES:
            raise ValueError(f"no gate is recorded for mode {self.mode!r}")
        if type(self.repository_id) is not int or not 0 < self.repository_id < 2**53:
            raise ValueError("repository_id must be a positive integer")
        if self.repository_id == ILMAR_REPOSITORY_ID:
            raise ValueError("a gate is never recorded for Ilmar's own repository")
        checks = (
            ("repository", _REPOSITORY, "owner/name"),
            ("agent_version", _VERSION, "an exact x.y.z"),
            ("evidence", PULL_URL, "a GitHub pull request URL"),
            ("evidence_commit", COMMIT, "a full 40-character lower-case commit SHA"),
            ("live_test", RUN_URL, "a GitHub Actions run URL"),
            ("fixture", FIXTURE_PATH, "a JSON file under tests/fixtures/"),
            ("fixture_sha256", SHA256, "64 lower-case hex digits"),
            ("gate1", GATE1_URL, "a GitHub issue, pull request or comment URL"),
        )
        for name, pattern, what in checks:
            value = getattr(self, name)
            if not isinstance(value, str) or not pattern.match(value):
                raise ValueError(f"{name} must be {what}")
        if ".." in self.fixture.split("/"):
            raise ValueError("fixture must not leave tests/fixtures/")

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, text: str) -> GateEvidence:
        data = json.loads(text)
        if not isinstance(data, dict) or set(data) != set(cls.__slots__):
            raise ValueError("a gate record's evidence is not understood")
        return cls(**data)


@dataclass(frozen=True, slots=True)
class GateRecord:
    """One stored gate record. ``seq`` orders them; a revoked one stays."""

    seq: int
    evidence: GateEvidence
    recorded_at: datetime
    recorded_by: str
    revoked_at: datetime | None = None
    revoked_by: str | None = None
    reviewed_at: datetime | None = None
    """When a person last reviewed it (ADR-0050 §3)."""
    reviewed_by: str | None = None

    @property
    def active(self) -> bool:
        return self.revoked_at is None

    @property
    def valid_until(self) -> datetime | None:
        """When it lapses unless a person reviews it; ``None`` if it does not."""
        if self.evidence.mode != AUTONOMOUS:
            return None
        return (self.reviewed_at or self.recorded_at) + GATE_VALID_FOR


@dataclass(frozen=True, slots=True)
class GateRecorded:
    """A commit's change: record ``evidence`` at ``at`` (the actor is the commit's)."""

    evidence: GateEvidence
    at: datetime


@dataclass(frozen=True, slots=True)
class GateRevoked:
    """A commit's change: revoke the active record of ``mode`` at ``at``."""

    mode: str
    at: datetime

    def __post_init__(self) -> None:
        if self.mode not in GATED_MODES:
            raise ValueError(f"no gate is recorded for mode {self.mode!r}")


@dataclass(frozen=True, slots=True)
class GateReviewed:
    """A commit's change: a person reviewed the active record of ``mode`` at ``at``,
    which holds for :data:`GATE_VALID_FOR` from then (ADR-0050 §3)."""

    mode: str
    at: datetime

    def __post_init__(self) -> None:
        if self.mode != AUTONOMOUS:
            raise ValueError(f"a {self.mode!r} gate record is not reviewed: it does not expire")


def active_gate(records: Iterable[GateRecord], mode: str) -> GateRecord | None:
    """The unrevoked record of ``mode``, if there is one (at most one exists)."""
    found = [r for r in records if r.evidence.mode == mode and r.active]
    if len(found) > 1:
        raise ValueError(f"more than one active gate record for {mode!r}")
    return found[0] if found else None


# -- trial authorization (ADR-0041) -------------------------------------------------------

TRIAL_MAX_EXECUTIONS = 20
TRIAL_MAX_DURATION = timedelta(hours=72)
TRIAL_MODE = "supervised-trial"
"""Not a mode of ``[autonomy]``: ``ilmar run --loop --trial`` under ``supervised``."""


REHEARSAL_KIND = "gate2-rehearsal"
REHEARSAL_MAX_RESTARTS = 10
REHEARSAL_SUPERVISORS = ("systemd",)
REHEARSAL_AUTHORIZATION = re.compile(
    r"^https://github\.com/Obtuse8053/Ilmar/issues/96#issuecomment-\d{1,20}$"
)
"""A maintainer's comment on #96, naming the repository and every limit (ADR-0046 §2)."""


@dataclass(frozen=True, slots=True)
class RehearsalTerms:
    """What makes a trial a Gate 2 rehearsal (ADR-0046 §1): the loop may run under a
    supervisor, through the model gateway, within these further bounds."""

    max_restarts: int
    """Starts of the loop recorded in the start log while the rehearsal is in
    force, the first one included."""
    workspace_cap_micros: int
    """The person's statement of the provider workspace's spend cap."""
    supervisor: str
    """Which supervisor the person says they installed themselves."""

    def __post_init__(self) -> None:
        if type(self.max_restarts) is not int or not 1 <= self.max_restarts <= (
            REHEARSAL_MAX_RESTARTS
        ):
            raise ValueError(f"max_restarts must be 1 to {REHEARSAL_MAX_RESTARTS}")
        if type(self.workspace_cap_micros) is not int or self.workspace_cap_micros < 1:
            raise ValueError("workspace_cap_micros must be positive")
        if self.supervisor not in REHEARSAL_SUPERVISORS:
            raise ValueError(f"supervisor must be one of {', '.join(REHEARSAL_SUPERVISORS)}")


@dataclass(frozen=True, slots=True)
class TrialTerms:
    """A person's time-boxed, bounded authorization to run the supervised loop on
    one dedicated disposable repository, for the Gate 1 live run (ADR-0041).

    It is never a gate record and never satisfies ``ilmar run --loop``; only
    ``--loop --trial`` accepts it, and only within these terms."""

    repository_id: int
    repository: str
    agent_version: str
    max_executions: int
    max_spend_micros: int
    starts_at: datetime
    expires_at: datetime
    purpose: str
    """The Gate 1 issue or comment this trial is for; for a rehearsal, the
    maintainer's comment on #96 that authorizes it."""
    rehearsal: RehearsalTerms | None = None
    """Set for a Gate 2 rehearsal (ADR-0046), ``None`` for an ordinary trial."""

    def __post_init__(self) -> None:
        self._check_repository()
        if not isinstance(self.agent_version, str) or not _VERSION.match(self.agent_version):
            raise ValueError("agent_version must be an exact x.y.z")
        self._check_limits()
        if not isinstance(self.purpose, str) or not GATE1_URL.match(self.purpose):
            raise ValueError("purpose must be the Gate 1 issue, pull request or comment URL")
        if self.rehearsal is None:
            return
        if not REHEARSAL_AUTHORIZATION.match(self.purpose):
            raise ValueError("a rehearsal's authorization must be the URL of a comment on "
                             "https://github.com/Obtuse8053/Ilmar/issues/96")  # fmt: skip
        if self.max_spend_micros > self.rehearsal.workspace_cap_micros:
            raise ValueError("max_spend_micros may not exceed the attested workspace cap")

    def _check_repository(self) -> None:
        if type(self.repository_id) is not int or not 0 < self.repository_id < 2**53:
            raise ValueError("repository_id must be a positive integer")
        if self.repository_id == ILMAR_REPOSITORY_ID:
            raise ValueError("a trial never runs on Ilmar's own repository")
        if not isinstance(self.repository, str) or not _REPOSITORY.match(self.repository):
            raise ValueError("repository must be owner/name")
        if self.repository.lower() == "obtuse8053/ilmar":
            raise ValueError("a trial never runs on Ilmar's own repository")

    def _check_limits(self) -> None:
        if type(self.max_executions) is not int or not 0 < self.max_executions <= (
            TRIAL_MAX_EXECUTIONS
        ):
            raise ValueError(f"max_executions must be 1 to {TRIAL_MAX_EXECUTIONS}")
        if type(self.max_spend_micros) is not int or self.max_spend_micros < 1:
            raise ValueError("max_spend_micros must be positive")
        if self.starts_at.tzinfo is None or self.expires_at.tzinfo is None:
            raise ValueError("trial times must be timezone-aware")
        if not timedelta(0) < self.expires_at - self.starts_at <= TRIAL_MAX_DURATION:
            raise ValueError("a trial lasts more than nothing and at most 72 hours")

    def to_json(self) -> str:
        """An ordinary trial's JSON has no rehearsal key at all, so records written
        before ADR-0046 are read and re-encoded unchanged. A rehearsal's has every
        one, and an older Ilmar refuses it as terms it does not understand."""
        data = asdict(self)
        rehearsal = data.pop("rehearsal")
        if rehearsal is not None:
            data |= {"kind": REHEARSAL_KIND, **rehearsal}
        data["starts_at"] = self.starts_at.astimezone(UTC).isoformat()
        data["expires_at"] = self.expires_at.astimezone(UTC).isoformat()
        return json.dumps(data, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, text: str) -> TrialTerms:
        data = json.loads(text)
        trial = set(cls.__slots__) - {"rehearsal"}
        extra = set(RehearsalTerms.__slots__)
        if not isinstance(data, dict) or set(data) not in (trial, trial | extra | {"kind"}):
            raise ValueError("a trial's terms are not understood")
        if "kind" in data:
            if data.pop("kind") != REHEARSAL_KIND:
                raise ValueError("a trial of an unknown kind")
            data["rehearsal"] = RehearsalTerms(**{key: data.pop(key) for key in extra})
        data["starts_at"] = datetime.fromisoformat(data["starts_at"])
        data["expires_at"] = datetime.fromisoformat(data["expires_at"])
        return cls(**data)


@dataclass(frozen=True, slots=True)
class TrialRecord:
    seq: int
    terms: TrialTerms
    authorized_by: str
    revoked_at: datetime | None = None
    revoked_by: str | None = None

    def in_force(self, now: datetime) -> bool:
        """Unrevoked, started and not yet expired: expiry needs no one to act."""
        return self.revoked_at is None and self.terms.starts_at <= now < self.terms.expires_at


@dataclass(frozen=True, slots=True)
class TrialAuthorized:
    terms: TrialTerms
    at: datetime


@dataclass(frozen=True, slots=True)
class TrialRevoked:
    at: datetime


def trial_in_force(records: Iterable[TrialRecord], now: datetime) -> TrialRecord | None:
    found = [r for r in records if r.in_force(now)]
    if len(found) > 1:
        raise ValueError("more than one trial authorization in force")
    return found[0] if found else None


def unrevoked_trial(records: Iterable[TrialRecord]) -> TrialRecord | None:
    """The newest unrevoked trial, expired or not (a revocation's target)."""
    found = [r for r in records if r.revoked_at is None]
    return found[-1] if found else None


def rehearsal_blocker(terms: TrialTerms, gates: Iterable[GateRecord]) -> str | None:
    """Why a rehearsal lacks the Gate 1 record it needs (ADR-0046 §1), or ``None``;
    always ``None`` for an ordinary trial. The record must be unrevoked and, as the
    permanent loop requires of it, name this repository ID and agent version."""
    if terms.rehearsal is None:
        return None
    gate = active_gate(gates, "supervised")
    if gate is None:
        return "a Gate 2 rehearsal needs an unrevoked Gate 1 record (ilmar gate record)"
    if gate.evidence.repository_id != terms.repository_id:
        return (f"the Gate 1 record is for repository {gate.evidence.repository_id}, not the "
                f"rehearsal's {terms.repository_id}")  # fmt: skip
    if gate.evidence.agent_version != terms.agent_version:
        return (f"the Gate 1 record is for agent {gate.evidence.agent_version}, not the "
                f"rehearsal's {terms.agent_version}")  # fmt: skip
    return None


def gate1_blocker(evidence: GateEvidence, gates: Iterable[GateRecord]) -> str | None:
    """Why an ``autonomous`` record cannot be written: it needs an active Gate 1 record
    for the same repository ID and agent version (ADR-0050 §1). ``None`` for another mode."""
    if evidence.mode != AUTONOMOUS:
        return None
    gate = active_gate(gates, "supervised")
    if gate is None:
        return "an autonomous gate record needs an active Gate 1 record (--mode supervised)"
    if gate.evidence.repository_id != evidence.repository_id:
        return (f"the Gate 1 record is for repository {gate.evidence.repository_id}, not "
                f"{evidence.repository_id}")  # fmt: skip
    if gate.evidence.agent_version != evidence.agent_version:
        return (f"the Gate 1 record is for agent {gate.evidence.agent_version}, not "
                f"{evidence.agent_version}")  # fmt: skip
    return None


def autonomous_blocker(gates: Iterable[GateRecord], now: datetime) -> str | None:
    """Why no ``autonomous`` record is in force (ADR-0050 §1, §3 and §6), or ``None``:
    it must be active, rest on the Gate 1 record active now, and not be overdue."""
    records = tuple(gates)
    gate = active_gate(records, AUTONOMOUS)
    if gate is None:
        return "no active autonomous gate record (ilmar gate record --mode autonomous)"
    if (missing := gate1_blocker(gate.evidence, records)) is not None:
        return missing
    gate1 = active_gate(records, "supervised")
    if gate1 is not None and gate1.seq > gate.seq:
        return ("Gate 1 was recorded again after the autonomous gate, which ended with the "
                "old record: record the autonomous gate again")  # fmt: skip
    if gate.valid_until is not None and now >= gate.valid_until:
        return (f"the autonomous gate record lapsed on {gate.valid_until.date().isoformat()}: "
                "a person must review it (ilmar gate review)")  # fmt: skip
    return None


def review_notice(gates: Iterable[GateRecord], now: datetime) -> str | None:
    """Two weeks before an ``autonomous`` record lapses, what to say about it."""
    gate = active_gate(gates, AUTONOMOUS)
    if gate is None or gate.valid_until is None or now < gate.valid_until - REVIEW_NOTICE:
        return None
    return (f"the autonomous gate record lapses on {gate.valid_until.date().isoformat()}: "
            "review it with `ilmar gate review`, or Ilmar stops then")  # fmt: skip


GateChange = GateRecorded | GateRevoked | GateReviewed | TrialAuthorized | TrialRevoked


@dataclass(frozen=True, slots=True)
class TrialCap:
    """What ``--loop --trial`` attaches to every commit that admits work (ADR-0041 §5).

    The store checks it in the same transaction as the admission: the trial is
    still unrevoked and has these exact terms; the admission falls inside its
    window; and executions created and money reserved or charged since it
    started stay within its limits. So no path, recovery included, admits past
    a trial's bounds, whatever the loop's own pre-pass check saw."""

    trial_seq: int
    since: datetime
    expires_at: datetime
    max_executions: int
    max_spend_micros: int

    @classmethod
    def of(cls, record: TrialRecord) -> TrialCap:
        t = record.terms
        return cls(record.seq, t.starts_at, t.expires_at, t.max_executions, t.max_spend_micros)

    def matches(self, record: TrialRecord) -> bool:
        return TrialCap.of(record) == self

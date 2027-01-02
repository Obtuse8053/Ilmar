# SPDX-License-Identifier: Apache-2.0
"""``ilmar gate record|review|revoke|show`` (ADR-0030 §2, ADR-0040, ADR-0050, #91).

A gate record is a person's statement that a mode's gate passed, bound to its
evidence. ``record`` and ``revoke`` take the instance lock and write one
fenced commit as the person named by ``--as``; the store refuses any other
writer. They open only the execution store: no tracker, forge, container
runtime or secret. ``show`` only reads.

``record`` checks the form of every field, and what it can on the host:

* the stream fixture is read from ``--fixture`` (a path inside this checkout,
  under ``tests/fixtures/``): it must say ``"provenance": "recorded"`` and be
  for the same ``--agent-version``; its SHA-256 is recorded;
* ``--repository-id`` must equal ``[autonomy] repository_id`` when the
  configuration sets one.

It does **not** verify that the live run passed, that Gate 1 passed, or what
the evidence PR and ``--evidence-commit`` contain. The person recording the
gate verifies those by hand, before recording; the record names them.

An ``autonomous`` record (ADR-0050) also needs an active ``supervised`` one for the
same repository and agent, and either a Gate 2 rehearsal of that repository or
five attended executions in it. It holds for 90 days; ``review`` shows what
happened since and extends it by 90 days from that day.

Exit codes: 0 done; 3 configuration problem, refused input or the instance in
use.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TextIO, cast

from ilmar.adapters.registry import event_reader, store_writer
from ilmar.config import IlmarConfig, load_config
from ilmar.core import gate_review, operator_requests
from ilmar.core.layout import WorkspaceLayout
from ilmar.core.ownership import Ownership
from ilmar.domain.budget import micros_to_usd
from ilmar.domain.errors import (
    ConfigError,
    FencingError,
    InstanceLockedError,
    LedgerIntegrityError,
)
from ilmar.domain.events import Actor, ActorKind, EventContext
from ilmar.domain.gates import (
    AUTONOMOUS,
    GATED_MODES,
    REHEARSAL_KIND,
    REHEARSAL_MAX_RESTARTS,
    REHEARSAL_SUPERVISORS,
    TRIAL_MAX_DURATION,
    GateChange,
    GateEvidence,
    GateRecord,
    GateRecorded,
    GateReviewed,
    GateRevoked,
    RehearsalTerms,
    TrialAuthorized,
    TrialRevoked,
    TrialTerms,
    active_gate,
    unrevoked_trial,
)
from ilmar.domain.ledger import Commit
from ilmar.ports.execution_store import ExecutionStore

OK, CONFIGURATION = 0, 3
_FIXTURE_LIMIT = 4 * 1024 * 1024


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    gate = commands.add_parser("gate", help="record, revoke or show gate records (ADR-0030)")
    actions = gate.add_subparsers(dest="gate_command", required=True)
    record = actions.add_parser("record", help="record that a mode's gate passed")
    revoke = actions.add_parser("revoke", help="revoke a mode's gate record")
    review = actions.add_parser(
        "review", help="show what happened under the autonomous gate record and extend it by "
        "90 days (ADR-0050)")  # fmt: skip
    show = actions.add_parser("show", help="list every gate record and trial authorization")
    trial = actions.add_parser(
        "trial", help="authorize a bounded, expiring loop trial for the Gate 1 run (ADR-0041)"
    )
    end = actions.add_parser("end-trial", help="revoke the trial authorization")
    rehearsal = actions.add_parser(
        "rehearsal", help="authorize a bounded, expiring Gate 2 rehearsal under a supervisor "
        "(ADR-0046); every limit must be given")  # fmt: skip
    for parser in (record, revoke, review, show, trial, end, rehearsal):
        parser.add_argument("--config", required=True, help="the configuration file")
    for parser in (review, trial, end, rehearsal):
        parser.add_argument(
            "--as",
            dest="actor",
            required=True,
            metavar="NAME",
            help="who, recorded with the event (a short lower-case label)",
        )
    for parser in (trial, rehearsal):
        parser.add_argument(
            "--repository-id",
            required=True,
            type=int,
            help="the disposable repository's immutable GitHub ID",
        )
        parser.add_argument("--repository", required=True, help="its owner/name today")
        parser.add_argument("--agent-version", required=True, help="the exact x.y.z to run")
        parser.add_argument("--max-executions", required=True, type=int, help="at most 20")
        parser.add_argument(
            "--max-spend-usd",
            required=True,
            type=float,
            help="reservations and charges under the trial, in USD",
        )
        parser.add_argument("--disposable", action="store_true", required=True,
                            help="you confirm the repository is dedicated and disposable, with "
                            "no credentials in its content, history or workflows")  # fmt: skip
    trial.add_argument("--hours", required=True, type=float, help="until expiry; at most 72")
    trial.add_argument("--purpose", required=True, help="the Gate 1 issue or comment URL")
    rehearsal.add_argument("--authorization", required=True, metavar="URL",
                           help="the maintainer's comment on #96 naming the repository ID, the "
                           "expiry and every limit")  # fmt: skip
    rehearsal.add_argument("--expires-in", required=True, type=_hours, dest="hours",
                           metavar="HOURS",
                           help="until expiry, such as 48h; at most 72h")  # fmt: skip
    rehearsal.add_argument("--max-restarts", required=True, type=int,
                           help="starts of the loop while it is in force, the first one "
                           f"included; 1 to {REHEARSAL_MAX_RESTARTS}")  # fmt: skip
    rehearsal.add_argument("--workspace-cap-usd", required=True, type=float,
                           help="the provider workspace's spend cap, "
                           "as you verified it")  # fmt: skip
    rehearsal.add_argument("--supervisor", required=True, choices=REHEARSAL_SUPERVISORS,
                           help="you installed this supervisor's unit yourself")  # fmt: skip
    for parser in (record, revoke):
        parser.add_argument(
            "--as",
            dest="actor",
            required=True,
            metavar="NAME",
            help="who, recorded with the event (a short lower-case label)",
        )
        parser.add_argument("--mode", required=True, choices=GATED_MODES)
    record.add_argument(
        "--repository-id",
        required=True,
        type=int,
        help="the approved target's immutable GitHub repository ID",
    )
    record.add_argument("--repository", required=True, help="its owner/name today")
    record.add_argument(
        "--agent-version", required=True, help="the exact x.y.z the evidence is for"
    )
    record.add_argument("--evidence", required=True, help="the merged PR with the gate evidence")
    record.add_argument("--evidence-commit", required=True,
                        help="the full commit SHA you reviewed that evidence at")  # fmt: skip
    record.add_argument("--live-test", required=True, help="the passed pinned-version live run")
    record.add_argument(
        "--fixture",
        required=True,
        type=Path,
        help="the reviewed recorded stream fixture, under tests/fixtures/",
    )
    record.add_argument("--gate1", required=True, help="the Gate 1 record (#93)")  # fmt: skip


def _hours(text: str) -> float:
    """``48h``: a bare number is refused, so nobody means minutes or days by it."""
    if not re.fullmatch(r"\d{1,3}(\.\d{1,2})?h", text):
        raise argparse.ArgumentTypeError("give hours, such as 48h")
    return float(text[:-1])


@dataclass(frozen=True)
class _Outcome:
    """What the owned part of ``run`` leaves: an exit code to return as it is, or else the
    record that ``review`` showed (the one it extends), to print after the commit."""

    exit_code: int | None = None
    reviewed: GateRecord | None = None


def run(
    args: argparse.Namespace,
    *,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    checkout: Path | None = None,
) -> int:
    """``checkout`` is the directory ``--fixture`` is relative to (the current one)."""
    try:
        config = load_config(Path(args.config))
    except ConfigError as exc:
        print(f"error: {exc}", file=err)
        return CONFIGURATION
    if args.gate_command == "show":
        return _show(config, out=out, err=err)
    try:
        actor = Actor(ActorKind.HUMAN, args.actor)
    except ValueError as exc:
        print(f"error: --as: {exc}", file=err)
        return CONFIGURATION
    at = now()
    gate = _gate_change(args, config, at, checkout=checkout, err=err)
    if gate is None:
        return CONFIGURATION
    try:
        layout, open_store = store_writer(config)
    except ConfigError as exc:
        print(f"error: {exc}", file=err)
        return CONFIGURATION
    config.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    store = cast(ExecutionStore, open_store())
    try:
        outcome = _commit_owned(config, store, layout, gate, actor, args, at, out=out, err=err)
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()
    if outcome.exit_code is not None:
        return outcome.exit_code
    _print_result(gate, args, outcome.reviewed, at, out=out)
    return OK


def _gate_change(
    args: argparse.Namespace,
    config: IlmarConfig,
    at: datetime,
    *,
    checkout: Path | None,
    err: TextIO,
) -> GateChange | None:
    """The change the command asks for, or None once the refusal has been printed."""
    if args.gate_command in ("trial", "rehearsal"):
        try:
            terms = _terms(args, config, at)
        except ValueError as exc:
            print(f"error: {exc}", file=err)
            return None
        return TrialAuthorized(terms, at)
    if args.gate_command == "end-trial":
        return TrialRevoked(at)
    if args.gate_command == "record":
        return _recorded_gate(args, config, at, checkout=checkout, err=err)
    if args.gate_command == "review":
        return GateReviewed(AUTONOMOUS, at)
    return GateRevoked(args.mode, at)


def _recorded_gate(
    args: argparse.Namespace,
    config: IlmarConfig,
    at: datetime,
    *,
    checkout: Path | None,
    err: TextIO,
) -> GateRecorded | None:
    """The gate record for ``record``, checked against the configured repository."""
    try:
        evidence = _evidence(args, root=checkout or Path.cwd())
    except ValueError as exc:
        print(f"error: {exc}", file=err)
        return None
    expected = config.autonomy.repository_id
    if expected is not None and expected != evidence.repository_id:
        print(f"error: --repository-id {evidence.repository_id} is not the configured "
              f"[autonomy] repository_id {expected}", file=err)  # fmt: skip
        return None
    if evidence.mode == AUTONOMOUS and expected is None:
        print("error: an autonomous gate record needs [autonomy] repository_id", file=err)
        return None
    return GateRecorded(evidence, at)


def _commit_owned(
    config: IlmarConfig,
    store: ExecutionStore,
    layout: WorkspaceLayout,
    gate: GateChange,
    actor: Actor,
    args: argparse.Namespace,
    at: datetime,
    *,
    out: TextIO,
    err: TextIO,
) -> _Outcome:
    """Takes the instance, then commits the change while it is owned."""
    try:
        ownership = Ownership.take(
            layout=layout, store=store, instance_id=config.instance_id, now=at
        )
    except InstanceLockedError as exc:
        if isinstance(gate, TrialRevoked):  # ADR-0047: ask the running loop instead
            code = _request_end_trial(config, layout, args.actor, at, out=out, err=err)
            return _Outcome(exit_code=code)
        return _Outcome(exit_code=_report_not_owned(exc, err))
    except (FencingError, OSError) as exc:
        return _Outcome(exit_code=_report_not_owned(exc, err))
    with ownership:
        return _commit_with_fence(store, ownership, config, gate, actor, at, out=out, err=err)


def _report_not_owned(exc: Exception, err: TextIO) -> int:
    print(f"error: cannot own this instance (is a coordinator running?): {exc}", file=err)
    return CONFIGURATION


def _commit_with_fence(
    store: ExecutionStore,
    ownership: Ownership,
    config: IlmarConfig,
    gate: GateChange,
    actor: Actor,
    at: datetime,
    *,
    out: TextIO,
    err: TextIO,
) -> _Outcome:
    """The checks that need the instance owned, then the commit itself."""
    if isinstance(gate, GateRecorded):
        blocker = gate_review.record_blocker(store, gate.evidence)
        if blocker is not None:
            print(f"error: {blocker}", file=err)
            return _Outcome(exit_code=CONFIGURATION)
    reviewed = (
        active_gate(store.gate_records(), AUTONOMOUS) if isinstance(gate, GateReviewed) else None
    )
    if reviewed is not None:
        _print_activity(gate_review.activity(store, reviewed), reviewed, out=out)
    context = EventContext(
        at=at, instance=config.instance_id, epoch=ownership.fence.epoch, actor=actor
    )
    try:
        store.commit(ownership.fence, Commit(gate=gate), context=context)
    except LedgerIntegrityError as exc:
        print(f"error: {exc}", file=err)
        return _Outcome(exit_code=CONFIGURATION)
    return _Outcome(reviewed=reviewed)


def _print_result(
    gate: GateChange,
    args: argparse.Namespace,
    reviewed: GateRecord | None,
    at: datetime,
    *,
    out: TextIO,
) -> None:
    """What the person who ran the command is told once the change is committed."""
    if isinstance(gate, TrialAuthorized):
        _print_authorized(gate.terms, args.actor, out=out)
    elif isinstance(gate, TrialRevoked):
        print("revoked: the trial authorization (no loop was running)", file=out)
    elif isinstance(gate, GateRecorded):
        print(f"recorded: the {args.mode} gate, for repository {gate.evidence.repository_id} "
              f"and agent {gate.evidence.agent_version}, by {args.actor}. Ilmar checked the "
              "form and the fixture only; the live run and Gate 1 are as you verified them.",
              file=out)  # fmt: skip
        if gate.evidence.mode == AUTONOMOUS:
            print(f"It holds until {_day(GateRecord(0, gate.evidence, at, args.actor))}, unless "
                  "you review it before (ilmar gate review).", file=out)  # fmt: skip
    elif isinstance(gate, GateReviewed):
        if reviewed:
            extended = GateRecord(0, reviewed.evidence, at, args.actor)
            print(f"reviewed by {args.actor}: the autonomous gate record now holds until "
                  f"{_day(extended)}", file=out)  # fmt: skip
    else:
        print(f"revoked: the {args.mode} gate record; the mode is off at the next check",
              file=out)  # fmt: skip


def _print_authorized(t: TrialTerms, actor: str, *, out: TextIO) -> None:
    what = "trial" if t.rehearsal is None else "Gate 2 rehearsal"
    print(f"authorized: {what} for repository {t.repository_id} ({t.repository}), agent "
          f"{t.agent_version}, at most {t.max_executions} execution(s) and "
          f"{t.max_spend_micros / 1_000_000:.2f} USD, until {t.expires_at.isoformat()}, "
          f"{_rehearsal_text(t)}by {actor}. Only `ilmar run --loop --trial` "
          "accepts it; it is not a gate record and authorizes nothing else.",
          file=out)  # fmt: skip


def _day(record: GateRecord) -> str:
    until = record.valid_until
    return "" if until is None else f"{until.date().isoformat()} (UTC)"


def _print_activity(a: gate_review.Activity, record: GateRecord, *, out: TextIO) -> None:
    """What the person reviewing should have seen, before the review is written."""
    stops = ", ".join(f"{reason} {count}x" for reason, count in a.suspensions) or "none"
    print(f"Repository {record.evidence.repository_id} ({record.evidence.repository}) since "
          f"{a.since.date().isoformat()}:\n"
          f"  executions      {a.executions}, of which failed {a.failed}\n"
          f"  pull requests   {a.merged} merged, {a.rejected} closed without merging, "
          f"{a.waiting} still open\n"
          f"  spending        {a.charged_micros / 1_000_000:.2f} USD reserved or charged\n"
          f"  suspensions     {stops}", file=out)  # fmt: skip


def _request_end_trial(
    config: IlmarConfig,
    layout: WorkspaceLayout,
    actor: str,
    at: datetime,
    *,
    out: TextIO,
    err: TextIO,
) -> int:
    """A loop holds the instance lock: leave a request it applies at its next check
    (ADR-0047 §1). The store is only read here."""
    try:
        reader = event_reader(config)()
    except (ConfigError, OSError, sqlite3.Error) as exc:
        print(f"error: the execution store cannot be read: {exc}", file=err)
        return CONFIGURATION
    try:
        trial = unrevoked_trial(reader.trial_records())  # type: ignore[attr-defined]
    finally:
        reader.close()  # type: ignore[attr-defined]
    if trial is None:
        print("error: there is no unrevoked trial authorization to end", file=err)
        return CONFIGURATION
    try:
        inbox = operator_requests.open_operator_inbox(layout, create=True)
        try:
            submitted = operator_requests.submit(
                inbox, operator_requests.END_TRIAL, actor, now=at, trial=trial.seq
            )
        finally:
            os.close(inbox)
    except (operator_requests.UnsafeInboxError, operator_requests.InvalidEntryError,
            ValueError, OSError) as exc:  # fmt: skip
        print(f"error: the request could not be left for the running loop: {exc}", file=err)
        return CONFIGURATION
    request = submitted.request
    if submitted.created:
        print(f"requested ({request.request_id}): revoke trial #{trial.seq}. A loop is "
              "running; it applies the request at its next check (after the current pass, "
              "or within seconds while it waits) and then stops with exit 3", file=out)  # fmt: skip
    else:
        print(f"already requested ({request.request_id}, by {request.actor}): revoke trial "
              f"#{request.trial}; the running loop applies it at its next check",
              file=out)  # fmt: skip
    return OK


def _evidence(args: argparse.Namespace, *, root: Path) -> GateEvidence:
    """The record's evidence, with the fixture checked and digested here."""
    relative = Path(args.fixture)
    if relative.is_absolute():
        raise ValueError("--fixture must be a path inside this checkout, under tests/fixtures/")
    path = (root / relative).resolve()
    if not path.is_relative_to((root / "tests" / "fixtures").resolve()):
        raise ValueError("--fixture must be under tests/fixtures/ in this checkout")
    try:
        content = path.read_bytes()[: _FIXTURE_LIMIT + 1]
    except OSError as exc:
        raise ValueError(f"--fixture cannot be read: {exc.strerror}") from None
    if len(content) > _FIXTURE_LIMIT:
        raise ValueError("--fixture is too large")
    try:
        fixture = json.loads(content)
    except ValueError:
        raise ValueError("--fixture is not JSON") from None
    if not isinstance(fixture, dict) or fixture.get("provenance") != "recorded":
        raise ValueError('--fixture must be a recorded fixture ("provenance": "recorded")')
    if fixture.get("claude_code_version") != args.agent_version:
        raise ValueError("--fixture is for another agent version than --agent-version")
    return GateEvidence(
        mode=args.mode, repository_id=args.repository_id, repository=args.repository,
        agent_version=args.agent_version, evidence=args.evidence,
        evidence_commit=args.evidence_commit, live_test=args.live_test,
        fixture=relative.as_posix(), fixture_sha256=hashlib.sha256(content).hexdigest(),
        gate1=args.gate1,
    )  # fmt: skip


def _terms(args: argparse.Namespace, config: IlmarConfig, at: datetime) -> TrialTerms:
    """The trial's terms, checked against the configuration (ADR-0041)."""
    if config.autonomy.mode != "supervised":
        raise ValueError('a trial needs [autonomy] mode = "supervised" (all of Mode 1\'s rules)')
    if config.autonomy.repository_id != args.repository_id:
        raise ValueError(f"--repository-id {args.repository_id} is not the configured "
                         f"[autonomy] repository_id {config.autonomy.repository_id}")  # fmt: skip
    if config.budget is None:
        raise ValueError("a trial needs a [budget]")
    if not (math.isfinite(args.max_spend_usd) and math.isfinite(args.hours)):
        raise ValueError("--max-spend-usd and --hours must be finite")
    spend = math.ceil(args.max_spend_usd * 1_000_000)
    _check_spend(
        spend, config.budget.provider_cap_attested_micros, config.budget.limits.reserve_micros
    )
    rehearsing = args.gate_command == "rehearsal"
    _check_hours(args.hours, rehearsing)
    rehearsal = (
        _rehearsal_terms(args, config.budget.provider_cap_attested_micros, spend)
        if rehearsing
        else None
    )
    return TrialTerms(
        repository_id=args.repository_id, repository=args.repository,
        agent_version=args.agent_version, max_executions=args.max_executions,
        max_spend_micros=spend, starts_at=at, expires_at=at + timedelta(hours=args.hours),
        purpose=args.authorization if rehearsing else args.purpose, rehearsal=rehearsal,
    )  # fmt: skip


def _check_spend(spend: int, attested: int, reserve: int) -> None:
    if spend > attested:
        raise ValueError("--max-spend-usd may not exceed the attested provider cap")
    if spend < reserve:
        raise ValueError("--max-spend-usd is below one attempt's reservation")


def _check_hours(hours: float, rehearsing: bool) -> None:
    if not 0 < hours <= TRIAL_MAX_DURATION.total_seconds() / 3600:
        flag = "--expires-in" if rehearsing else "--hours"
        raise ValueError(f"{flag} must be more than 0 and at most 72")


def _rehearsal_terms(args: argparse.Namespace, attested: int, spend: int) -> RehearsalTerms:
    """A rehearsal's workspace cap and restarts, checked against the spend (ADR-0041)."""
    if not math.isfinite(args.workspace_cap_usd):
        raise ValueError("--workspace-cap-usd must be finite")
    cap = round(args.workspace_cap_usd * 1_000_000)
    if cap > attested:
        raise ValueError("--workspace-cap-usd may not exceed [budget] provider_cap_attested_usd")
    if spend > cap:
        raise ValueError("--max-spend-usd may not exceed --workspace-cap-usd")
    return RehearsalTerms(args.max_restarts, cap, args.supervisor)


def _rehearsal_text(terms: TrialTerms) -> str:
    """A rehearsal's further terms, for a person to read; nothing for another trial."""
    r = terms.rehearsal
    if r is None:
        return ""
    return (f"at most {r.max_restarts} start(s) under {r.supervisor}, workspace cap "
            f"{r.workspace_cap_micros / 1_000_000:.2f} USD, ")  # fmt: skip


def _usd(micros: int) -> str:
    """``8``, ``2.50`` or ``2.123456``: whole dollars bare, otherwise at least two
    decimals, and never rounded (``micros_to_usd``, as ``ilmar budget`` shows)."""
    text = micros_to_usd(micros)
    whole, _, cents = text.partition(".")
    return text if not cents or len(cents) >= 2 else f"{whole}.{cents}0"


def _show(config: IlmarConfig, *, out: TextIO, err: TextIO) -> int:
    try:
        opener = event_reader(config)
    except ConfigError as exc:
        print(f"error: {exc}", file=err)
        return CONFIGURATION
    try:
        store = opener()
    except FileNotFoundError:  # nothing was ever written here (#170)
        print("no execution store yet: no gate records", file=out)
        return OK
    except (OSError, sqlite3.Error) as exc:  # it exists, but cannot be opened: say so
        print(f"error: the execution store cannot be read: {exc}", file=err)
        return CONFIGURATION
    try:
        records = store.gate_records()  # type: ignore[attr-defined]
        trials = store.trial_records()  # type: ignore[attr-defined]
    except sqlite3.Error as exc:
        print(f"error: the execution store cannot be read: {exc}", file=err)
        return CONFIGURATION
    finally:
        store.close()  # type: ignore[attr-defined]
    for t in trials:
        state = (f"revoked {t.revoked_at.isoformat()} by {t.revoked_by}"
                 if t.revoked_at is not None else "unrevoked")  # fmt: skip
        kind = "" if t.terms.rehearsal is None else f" ({REHEARSAL_KIND})"
        print(f"trial #{t.seq}{kind} {state}: repository {t.terms.repository_id} "
              f"({t.terms.repository}), agent {t.terms.agent_version}, "
              f"{t.terms.max_executions} execution(s), {_usd(t.terms.max_spend_micros)} USD, "
              f"{t.terms.starts_at.isoformat()} to {t.terms.expires_at.isoformat()}, "
              f"{_rehearsal_text(t.terms)}by {t.authorized_by}; for {t.terms.purpose}",
              file=out)  # fmt: skip
    if not records:
        print("no gate records", file=out)
    for r in records:
        state = "active" if r.active else f"revoked {r.revoked_at.isoformat()} by {r.revoked_by}"
        e = r.evidence
        print(f"#{r.seq} {e.mode} {state}: repository {e.repository_id} ({e.repository}), "
              f"agent {e.agent_version}, recorded {r.recorded_at.isoformat()} by "
              f"{r.recorded_by}; evidence {e.evidence} at {e.evidence_commit}; "
              f"live test {e.live_test}; "
              f"fixture {e.fixture} sha256:{e.fixture_sha256}; gate 1 {e.gate1}"
              + (f"; last reviewed {r.reviewed_at.isoformat()} by {r.reviewed_by}"
                 if r.reviewed_at is not None else "")
              + (f"; holds until {_day(r)}" if r.active and r.valid_until is not None else ""),
              file=out)  # fmt: skip
    return OK

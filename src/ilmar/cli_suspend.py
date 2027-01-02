# SPDX-License-Identifier: Apache-2.0
"""``ilmar suspend``, ``ilmar resume`` and ``ilmar budget`` (ADR-0029 §3, #18).

``suspend`` and ``resume`` take the instance lock and write the durable
suspension record with its event, in one fenced commit. They open only the
execution store: no tracker, forge, container runtime or secret. While a loop
runs, the lock is held: ``suspend`` then leaves a request the loop applies at
its next check (ADR-0047), and ``resume`` reports that the instance is in use
(a suspended loop has already stopped). ``budget`` only reads.

Exit codes:

======  =============================================================
0       done, or requested from the running loop (or, for ``budget``,
        nothing suspended)
3       configuration problem, an execution store that exists but cannot be
        read, or (``resume``) the instance is in use
78      ``resume`` refused: the cause is not gone; ``budget``: suspended
======  =============================================================
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO, cast

from ilmar.adapters.registry import event_reader, store_writer
from ilmar.cli_loop import start_limits
from ilmar.config import IlmarConfig, load_config
from ilmar.core import kill_switch, operator_requests
from ilmar.core.layout import WorkspaceLayout
from ilmar.core.ownership import Ownership
from ilmar.core.starts import breach_if_started, read_starts, start_log_path
from ilmar.core.suspension import SPEND_EVENTS, resume_blocker, spend_reviews, unreviewed_spend
from ilmar.domain.budget import Suspension, SuspensionReason, micros_to_usd
from ilmar.domain.errors import (
    ConfigError,
    FencingError,
    InstanceLockedError,
    LedgerIntegrityError,
    StartLogError,
)
from ilmar.domain.events import Actor, ActorKind, EventContext
from ilmar.domain.ledger import Commit
from ilmar.ports.execution_store import ExecutionStore

OK, CONFIGURATION, SUSPENDED = 0, 3, 78
_DETAIL_LIMIT = 200


def add_parsers(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    suspend = commands.add_parser("suspend", help="stop all new work until 'ilmar resume'")
    suspend.add_argument("--config", required=True, help="the configuration file")
    suspend.add_argument("--note", default="", help="a short note recorded with it")
    suspend.add_argument(
        "--as",
        dest="actor",
        required=True,
        metavar="NAME",
        help="who suspends, recorded with the event (a short lower-case label)",
    )
    resume = commands.add_parser("resume", help="lift a suspension whose cause is gone")
    resume.add_argument("--config", required=True, help="the configuration file")
    resume.add_argument(
        "--as",
        dest="actor",
        required=True,
        metavar="NAME",
        help="who resumes, recorded with the event (a short lower-case label)",
    )
    resume.add_argument(
        "--provider-cap-resolved",
        action="store_true",
        help="for a provider-cap suspension: you confirm the provider's cause is resolved",
    )
    resume.add_argument(
        "--check-fault-resolved",
        action="store_true",
        help="for a suspension-check-failed suspension: you confirm its cause is fixed; "
        "the check must also succeed now",
    )
    resume.add_argument(
        "--provider-spend-reviewed",
        action="store_true",
        help="for uncertain gateway spend: you checked the model provider's own usage "
        "and billing for the attempts listed",
    )
    budget = commands.add_parser("budget", help="show charges, allowances and any suspension")
    budget.add_argument("--config", required=True, help="the configuration file")


def run(
    args: argparse.Namespace,
    *,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> int:
    try:
        config = load_config(Path(args.config))
    except ConfigError as exc:
        print(f"error: {exc}", file=err)
        return CONFIGURATION
    if args.command == "budget":
        return _status(config, out=out, err=err, now=now())
    try:
        actor = Actor(ActorKind.HUMAN, args.actor)
    except ValueError as exc:
        print(f"error: --as: {exc}", file=err)
        return CONFIGURATION
    try:
        layout, open_store = store_writer(config)
    except ConfigError as exc:
        print(f"error: {exc}", file=err)
        return CONFIGURATION
    config.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        store = cast(ExecutionStore, open_store())  # the execution_store port, checked by plan
    except (OSError, sqlite3.Error) as exc:
        return _unreadable(exc, err=err)
    try:
        return _take_and_run(args, config, layout, store, actor, out=out, err=err, now=now)
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()


def _take_and_run(
    args: argparse.Namespace,
    config: IlmarConfig,
    layout: WorkspaceLayout,
    store: ExecutionStore,
    actor: Actor,
    *,
    out: TextIO,
    err: TextIO,
    now: Callable[[], datetime],
) -> int:
    try:
        ownership = Ownership.take(
            layout=layout, store=store, instance_id=config.instance_id, now=now()
        )
    except InstanceLockedError as exc:
        if args.command == "suspend":  # ADR-0047: ask the running loop instead
            return _request_suspend(config, layout, args, now(), out=out, err=err)
        print(
            f"error: cannot own this instance (is a coordinator running?): {exc}; a "
            "suspended loop has stopped, so resume once it has",
            file=err,
        )
        return CONFIGURATION
    except (FencingError, OSError) as exc:
        print(f"error: cannot own this instance (is a coordinator running?): {exc}", file=err)
        return CONFIGURATION
    except sqlite3.Error as exc:
        return _unreadable(exc, err=err)
    with ownership:
        return _owned(args, config, layout, store, ownership, actor, out=out, err=err, now=now)


def _owned(
    args: argparse.Namespace,
    config: IlmarConfig,
    layout: WorkspaceLayout,
    store: ExecutionStore,
    ownership: Ownership,
    actor: Actor,
    *,
    out: TextIO,
    err: TextIO,
    now: Callable[[], datetime],
) -> int:
    """Everything here runs while the instance is owned; the commit is the last step."""
    context = EventContext(
        at=now(), instance=config.instance_id, epoch=ownership.fence.epoch, actor=actor
    )
    try:
        current = store.suspension()
    except (OSError, sqlite3.Error) as exc:
        return _unreadable(exc, err=err)
    if args.command == "suspend":
        return _suspend(args, store, ownership, context, current, out=out, err=err)
    if current is None:
        print("not suspended", file=out)
        return OK
    return _resume(args, config, layout, store, ownership, context, current, out=out, err=err)


def _suspend(
    args: argparse.Namespace,
    store: ExecutionStore,
    ownership: Ownership,
    context: EventContext,
    current: Suspension | None,
    *,
    out: TextIO,
    err: TextIO,
) -> int:
    if current is not None:
        print(f"already suspended: {current.reason.value} since {current.since}", file=out)
        return OK
    note = args.note[:_DETAIL_LIMIT]
    if not note.isprintable():
        print("error: --note must be printable text", file=err)
        return CONFIGURATION
    commit = Commit(suspend=Suspension(SuspensionReason.OPERATOR, context.at, note))
    store.commit(ownership.fence, commit, context=context)
    print("suspended: no new work starts until 'ilmar resume'", file=out)
    return OK


def _resume(
    args: argparse.Namespace,
    config: IlmarConfig,
    layout: WorkspaceLayout,
    store: ExecutionStore,
    ownership: Ownership,
    context: EventContext,
    current: Suspension,
    *,
    out: TextIO,
    err: TextIO,
) -> int:
    at = context.at
    limits = config.budget.limits if config.budget else None
    restart_breach = _restart_breach(config, layout, current, at)
    try:
        pending = unreviewed_spend(store.events(types=SPEND_EVENTS))
        totals = store.budget_totals(at)
        latest = store.latest_update()
    except (OSError, sqlite3.Error) as exc:
        return _unreadable(exc, err=err)
    blocker = resume_blocker(
        current,
        now=at,
        totals=totals,
        limits=limits,
        latest_update=latest,
        provider_cap_raised=args.provider_cap_resolved,
        check_fault_resolved=args.check_fault_resolved,
        kill_switch_present=kill_switch.checker(
            config.budget.kill_switch_file if config.budget else None
        )(),
        restart_breach=restart_breach,
        unreviewed=len(pending),
        spend_reviewed=args.provider_spend_reviewed,
    )
    for event in pending:
        print(
            f"uncertain gateway spend: execution {event.execution} attempt {event.attempt}",
            file=err,
        )
    if blocker is not None:
        print(f"still suspended ({current.reason.value}): {blocker}", file=err)
        return SUSPENDED
    reviews = spend_reviews(
        pending,
        at=at,
        instance=config.instance_id,
        epoch=ownership.fence.epoch,
        actor=context.actor,
    )
    try:
        store.commit(ownership.fence, Commit(resume=at, extra_events=reviews), context=context)
    except LedgerIntegrityError as exc:
        print(f"error: {exc}", file=err)
        return CONFIGURATION
    print(f"resumed: the {current.reason.value} suspension is lifted", file=out)
    return OK


def _restart_breach(
    config: IlmarConfig, layout: WorkspaceLayout, current: Suspension, at: datetime
) -> str | None:
    """Only a restart-loop suspension is judged against the start log."""
    if current.reason is not SuspensionReason.RESTART_LOOP:
        return None
    try:
        return breach_if_started(
            read_starts(start_log_path(layout.coordinator_root)),
            now=at,
            limits=start_limits(config),
        )
    except StartLogError as exc:
        return f"an unusable start log ({exc})"


def _unreadable(exc: BaseException, *, err: TextIO) -> int:
    """The store exists (or was asked for) but cannot be opened or read: exit 3."""
    print(f"error: the execution store cannot be read: {exc}", file=err)
    return CONFIGURATION


def _request_suspend(
    config: IlmarConfig,
    layout: WorkspaceLayout,
    args: argparse.Namespace,
    at: datetime,
    *,
    out: TextIO,
    err: TextIO,
) -> int:
    """A loop holds the instance lock: leave a request it applies at its next check
    (ADR-0047 §1). The store is only read here."""
    note = args.note[:_DETAIL_LIMIT]
    if not note.isprintable():
        print("error: --note must be printable text", file=err)
        return CONFIGURATION
    try:
        reader = event_reader(config)()
    except (ConfigError, OSError, sqlite3.Error) as exc:
        print(f"error: the execution store cannot be read: {exc}", file=err)
        return CONFIGURATION
    try:
        try:
            current = reader.suspension()  # type: ignore[attr-defined]
        except (OSError, sqlite3.Error) as exc:
            return _unreadable(exc, err=err)
    finally:
        reader.close()  # type: ignore[attr-defined]
    if current is not None:
        print(f"already suspended: {current.reason.value} since {current.since}", file=out)
        return OK
    try:
        inbox = operator_requests.open_operator_inbox(layout, create=True)
        try:
            submitted = operator_requests.submit(
                inbox, operator_requests.SUSPEND, args.actor, now=at, note=note
            )
        finally:
            os.close(inbox)
    except (operator_requests.UnsafeInboxError, operator_requests.InvalidEntryError,
            ValueError, OSError) as exc:  # fmt: skip
        print(f"error: the request could not be left for the running loop: {exc}", file=err)
        return CONFIGURATION
    request = submitted.request
    if submitted.created:
        print(f"requested ({request.request_id}): suspend. A loop is running; it applies the "
              "request at its next check (after the current pass, or within seconds while it "
              "waits) and then stops with exit 78. To stop a running agent at once, use the "
              "kill switch", file=out)  # fmt: skip
    else:
        print(f"already requested ({request.request_id}, by {request.actor}): suspend; the "
              "running loop applies it at its next check", file=out)  # fmt: skip
    return OK


def _spend_line(label: str, *, spent: int, total: int, allowance: int) -> str:
    """What is final, what is still reserved, and what of the allowance is free.
    ``total`` is final amounts plus open reservations; free is never below 0."""
    reserved = total - spent
    free = max(0, allowance - total)
    return (
        f"{label}: {micros_to_usd(spent)} USD spent, {micros_to_usd(reserved)} USD reserved, "
        f"{micros_to_usd(free)} of {micros_to_usd(allowance)} USD free"
    )


def _status(config: IlmarConfig, *, out: TextIO, err: TextIO, now: datetime) -> int:
    try:
        opener = event_reader(config)
    except ConfigError as exc:
        print(f"error: {exc}", file=err)
        return CONFIGURATION
    try:
        store = opener()
    except FileNotFoundError:  # nothing was ever written here
        print("no execution store yet: nothing has been charged, and nothing is suspended",
              file=out)  # fmt: skip
        return OK
    except (OSError, sqlite3.Error) as exc:  # it exists, but cannot be opened: say so
        print(f"error: the execution store cannot be read: {exc}", file=err)
        return CONFIGURATION
    try:
        suspension = store.suspension()  # type: ignore[attr-defined]
        totals = store.budget_totals(now)  # type: ignore[attr-defined]
        pending = unreviewed_spend(store.events(types=SPEND_EVENTS))  # type: ignore[attr-defined]
    except (OSError, sqlite3.Error) as exc:
        print(f"error: the execution store cannot be read: {exc}", file=err)
        return CONFIGURATION
    finally:
        store.close()  # type: ignore[attr-defined]
    if config.budget is None:
        print("budget: none configured (no reservations are charged)", file=out)
    else:
        limits = config.budget.limits
        day = _spend_line(
            "today (UTC)",
            spent=totals.day_spent_micros,
            total=totals.day_micros,
            allowance=limits.daily_micros,
        )
        month = _spend_line(
            "this month",
            spent=totals.month_spent_micros,
            total=totals.month_micros,
            allowance=limits.monthly_micros,
        )
        print(day, file=out)
        print(month, file=out)
        print(f"reservation per attempt: {micros_to_usd(limits.reserve_micros)} USD", file=out)
    for event in pending:  # ADR-0039: blocks every resume until reviewed
        print(f"uncertain gateway spend awaiting review: execution {event.execution} "
              f"attempt {event.attempt}", file=out)  # fmt: skip
    if suspension is None:
        print("not suspended", file=out)
        return OK
    note = f" ({suspension.detail})" if suspension.detail else ""
    print(f"suspended: {suspension.reason.value} since {suspension.since.isoformat()}{note}",
          file=out)  # fmt: skip
    return SUSPENDED

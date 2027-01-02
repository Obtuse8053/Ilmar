# SPDX-License-Identifier: Apache-2.0
"""``ilmar run --loop`` (#91; ADR-0030 §1, §3, ADR-0033, ADR-0040, ADR-0050).

Order, each step fail closed:

1. Read the configuration. Without ``[autonomy] mode`` ``supervised`` or
   ``autonomous``, exit 3 before anything is written.
2. **Record this start** in the durable start log, before the store is opened
   or anything is contacted (ADR-0033). An unusable log exits 78; a restart
   loop writes the ``restart-loop`` suspension (when the store opens) and
   exits 78.
3. Build the deployment and take the instance lock once, for the whole loop.
   A second loop on the same store is refused here (exit 3).
4. Before every pass, read the facts fresh: the configuration file's digest
   (any change, removal or unreadable file stops the loop: it is never
   reloaded), the active gate record, the live
   repository ID, the kill switch, the suspension and the clock
   (:func:`ilmar.core.loop.loop_blocker`). Any refusal ends the loop with its
   code, except a GitHub that cannot answer now: then no pass runs and the loop
   waits and checks again. An engaged kill switch is first written down as the ``kill-switch``
   suspension (ADR-0029 §4), so only ``ilmar resume`` starts work again.
5. Run one coordinator pass, then wait ``poll_interval_seconds``. SIGTERM or
   SIGINT stop the loop at the next wait (exit 0). The loop never restarts
   itself.
"""

from __future__ import annotations

import hashlib
import os
import signal
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from ilmar.adapters.registry import build
from ilmar.config import LOOP_MODES, IlmarConfig, load_config
from ilmar.core import kill_switch, operator_requests
from ilmar.core.components import Components
from ilmar.core.coordinator import Coordinator, ExitCode
from ilmar.core.event_context import PassEvents
from ilmar.core.layout import WorkspaceLayout
from ilmar.core.loop import LoopFacts, TrialUse, Unavailable, loop_blocker, run_loop
from ilmar.core.ownership import Ownership
from ilmar.core.safe_fs import ensure_directory, require_canonical_root
from ilmar.core.starts import (
    StartLimits,
    StartRecord,
    account_start,
    read_starts,
    start_log_path,
    starts_since,
)
from ilmar.core.state_machine import RetryBackoff
from ilmar.core.trial_admission import TrialAdmissionStore
from ilmar.domain.budget import Suspension, SuspensionReason
from ilmar.domain.changes import RepositoryIdentity
from ilmar.domain.errors import (
    ConfigError,
    FencingError,
    LedgerIntegrityError,
    OwnershipConflictError,
    ProviderError,
    ProviderUnavailableError,
    StartLogError,
)
from ilmar.domain.events import EventType
from ilmar.domain.gates import (
    AUTONOMOUS,
    OPEN_CHANGE_REQUESTS,
    TrialCap,
    review_notice,
    trial_in_force,
)
from ilmar.domain.ledger import Commit
from ilmar.domain.workspace import NetworkPolicy

BOOT_ID = Path("/proc/sys/kernel/random/boot_id")


def make_coordinator(
    config: IlmarConfig,
    components: Components,
    ownership: Ownership,
    clock: Callable[[], datetime],
    *,
    max_open_change_requests: int | None = None,
    wait_for_next_day: bool = False,
) -> Coordinator:
    """The coordinator ``ilmar run`` drives, once or in a loop."""
    ensure_directory(
        components.layout.workspaces_root, root=components.layout.coordinator_root.parent
    )
    require_canonical_root(components.layout.workspaces_root)
    return Coordinator.create(
        components,
        ownership,
        max_attempts=config.limits.max_attempts,
        agent_timeout_seconds=config.limits.agent_timeout_seconds,
        retry_backoff=RetryBackoff(
            config.limits.retry_backoff_base_seconds, config.limits.retry_backoff_max_seconds
        ),
        stall_timeout_seconds=config.limits.stall_timeout_seconds,
        execution_wall_seconds=config.limits.execution_wall_seconds,
        budget=config.budget.limits if config.budget else None,
        kill_switch=kill_switch.checker(config.budget.kill_switch_file if config.budget else None),
        clock=clock,
        max_open_change_requests=max_open_change_requests,
        wait_for_next_day=wait_for_next_day,
        max_corrections=config.limits.max_corrections,
    )


def run(  # noqa: C901, PLR0915 - older than the size limit
    path: Path,
    *,
    trial: bool = False,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    stop: threading.Event | None = None,
    builder: Callable[[IlmarConfig], Any] = build,
    boot_id: Callable[[], str] | None = None,
    limits: StartLimits | None = None,
    environ: Mapping[str, str] | None = None,
    out: Any = None,
    err: Any = None,
) -> int:
    out = out or sys.stdout
    err = err or sys.stderr
    started_with = configuration_digest(path)
    try:
        config = load_config(path)
    except ConfigError as exc:
        print(f"error: {exc}", file=err)
        return int(ExitCode.CONFIGURATION)
    if configuration_digest(path) != started_with:  # changed while it was read
        print("error: the configuration changed while it was read", file=err)
        return int(ExitCode.CONFIGURATION)
    if config.autonomy.mode not in LOOP_MODES:
        print('error: loop mode needs [autonomy] mode = "supervised" or "autonomous" (it is '
              f'"{config.autonomy.mode}"); `ilmar run --once` is unchanged', file=err)  # fmt: skip
        return int(ExitCode.CONFIGURATION)
    autonomous = config.autonomy.mode == AUTONOMOUS
    if autonomous and trial:
        print('error: --trial runs only with [autonomy] mode = "supervised" (ADR-0041)', file=err)
        return int(ExitCode.CONFIGURATION)
    layout = WorkspaceLayout.under(config.state_dir)
    try:
        layout.coordinator_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        breach = account_start(
            layout.coordinator_root, now=now(), boot_id=(boot_id or _boot_id)(),
            limits=limits or start_limits(config),
        )  # fmt: skip
        starts = read_starts(start_log_path(layout.coordinator_root)) if trial else ()
    except (StartLogError, OSError) as exc:
        print(f"error: the start log is unusable; nothing started: {exc}", file=err)
        return int(ExitCode.SUSPENDED)
    if under_systemd(os.environ if environ is None else environ) and not config.supervisor.enabled:
        # ADR-0043 §3: supervision is off by default. The start is on record; a
        # supervisor never restarts exit 3.
        print("error: started by systemd, but [supervisor] enabled is not true: supervisor "
              "restarts are off (ADR-0043); nothing started. If you started it by hand, your "
              "terminal inherited INVOCATION_ID from systemd: unset it first.",
              file=err)  # fmt: skip
        return int(ExitCode.CONFIGURATION)
    if config.supervisor.rehearsal and not trial:
        # ADR-0046 §3: what this setting lifts, it lifts for the trial loop alone.
        print("error: [supervisor] rehearsal = true runs only with `ilmar run --loop --trial` "
              "(ADR-0046); nothing started", file=err)  # fmt: skip
        return int(ExitCode.CONFIGURATION)
    try:
        components = builder(config)
    except ConfigError as exc:
        print(f"error: {exc}", file=err)
        return int(ExitCode.CONFIGURATION)
    stop = stop or _signal_stop()
    with components:
        gateway = components.agent_sandbox.network is NetworkPolicy.GATEWAY
        if autonomous and not gateway:
            print("error: autonomous mode needs the model gateway (model_route = "
                  '"gateway"): the model key never enters the sandbox (ADR-0050)',
                  file=err)  # fmt: skip
            return int(ExitCode.CONFIGURATION)
        if config.supervisor.rehearsal and not gateway:
            print("error: a Gate 2 rehearsal needs the model gateway (model_route = "
                  '"gateway"): it never runs with the model key inside the sandbox (ADR-0046)',
                  file=err)  # fmt: skip
            return int(ExitCode.CONFIGURATION)
        try:
            ownership = Ownership.take(layout=components.layout, store=components.execution_store,
                                       instance_id=components.instance_id, now=now())  # fmt: skip
        except (FencingError, OwnershipConflictError, OSError) as exc:
            print(f"error: cannot own this instance (is another loop running?): {exc}", file=err)
            return int(ExitCode.CONFIGURATION)
        with ownership:
            store = components.execution_store
            if breach is not None:
                _suspend(store, ownership, SuspensionReason.RESTART_LOOP, breach, now())
                print(f"suspended: restart loop ({breach})", file=err)
                return int(ExitCode.SUSPENDED)
            cap: TrialCap | None = None
            if trial:
                # ADR-0041 §5: every admission, from every path, carries the cap of
                # the trial in force now, and the store checks it atomically.
                in_force = trial_in_force(store.trial_records(), now())
                cap = TrialCap.of(in_force) if in_force is not None else None
                if cap is not None:
                    components.execution_store = TrialAdmissionStore(store, cap)
            coordinator = make_coordinator(
                config, components, ownership, now,
                max_open_change_requests=OPEN_CHANGE_REQUESTS if autonomous else None,
                wait_for_next_day=autonomous,
            )  # fmt: skip
            announced: list[date] = []
            engaged = kill_switch.checker(config.budget.kill_switch_file if config.budget else None)
            inbox = _operator_inbox(components.layout, err)

            def apply_requests() -> tuple[int, str] | None:
                """ADR-0047 §3: a person's requests, applied by this owner under its
                fence before the check that then acts on them."""
                if inbox is None:
                    return None
                try:
                    applied = operator_requests.apply_pending(
                        store, ownership, inbox, instance_id=components.instance_id, now=now
                    )
                except (FencingError, OwnershipConflictError) as exc:
                    return 3, f"ownership lost: {exc}"
                except (LedgerIntegrityError, OSError) as exc:
                    return 3, f"an operator request could not be applied: {exc}"
                for outcome in applied:
                    print(f"operator request: {outcome.describe()}", file=err)
                return None

            def pending() -> bool:
                try:
                    waiting = inbox is not None and operator_requests.pending(inbox)
                except OSError:
                    waiting = True  # let the check look, and fail closed there
                return waiting or engaged()

            def check() -> tuple[int, str] | None:
                if (refused := apply_requests()) is not None:
                    return refused
                try:
                    live: RepositoryIdentity | str | Unavailable = (
                        components.source_control.repository_identity(components.target.repository)
                    )
                except ProviderUnavailableError as exc:
                    live = Unavailable(str(exc)[:200])
                except ProviderError as exc:
                    live = str(exc)[:200]
                killed = engaged()
                if killed and (failed := _suspend_for_kill_switch(store, ownership, now())):
                    return failed
                runner = config.adapters.get("agent_runner")
                version = runner.options.get("expected_version") if runner else None
                use = trial_use(store, config, now(), starts=starts) if trial else None
                if (
                    use is not None
                    and use.record is not None
                    and (cap is None or use.record.seq != cap.trial_seq)
                ):
                    return (
                        3,
                        "a different trial is in force than the one this loop started "
                        "under; restart the loop",
                    )
                gates, at = store.gate_records(), now()
                refused = loop_blocker(LoopFacts(
                    configuration=configuration_digest(path), started_with=started_with,
                    mode=config.autonomy.mode,
                    expected_version=version if isinstance(version, str) else None,
                    repository_id=config.autonomy.repository_id, live_repository=live,
                    gates=gates, kill_switch_engaged=killed,
                    suspension=store.suspension(),
                    latest_update=store.latest_update(), now=at,
                    trial=use, rehearsal=config.supervisor.rehearsal,
                ))  # fmt: skip
                if refused is None and autonomous and at.date() not in announced[-1:]:
                    notice = review_notice(gates, at)
                    if notice is not None:  # once a day, from two weeks before
                        announced.append(at.date())
                        print(f"notice: {notice}", file=err)
                return refused

            def run_pass() -> int:
                try:
                    report = coordinator.run_once()
                except ProviderUnavailableError as exc:
                    print(f"GitHub cannot answer now; this pass starts nothing: {exc}", file=err)
                    return 0
                except (FencingError, OwnershipConflictError) as exc:
                    print(f"error: ownership lost: {exc}", file=err)
                    return int(ExitCode.CONFIGURATION)
                except Exception as exc:  # noqa: BLE001 - the process boundary: no false outcome
                    print(f"error: unexpected {type(exc).__name__}; the journal shows where "
                          "work stopped and a human must look", file=err)  # fmt: skip
                    return int(ExitCode.BLOCKED)
                print(report.summary, file=out)
                return int(report.code)

            try:
                return run_loop(
                    check=check, run_pass=run_pass,
                    poll_interval=config.autonomy.poll_interval_seconds,
                    stop=stop, report=lambda line: print(line, file=err), pending=pending,
                )  # fmt: skip
            finally:
                if inbox is not None:
                    os.close(inbox)


def trial_use(
    store: Any, config: IlmarConfig, at: datetime, *, starts: Sequence[StartRecord] = ()
) -> TrialUse:
    """The trial in force and what was used under it (ADR-0041), from the store and,
    for a rehearsal's starts, the start log as this loop found it when it started."""
    records = store.trial_records()
    record = trial_in_force(records, at)
    executions = spent = 0
    if record is not None:
        since = record.terms.starts_at
        # ADR-0045: only what the trial counts, and only after its own record.
        usage = (EventType.EXECUTION_CREATED, EventType.BUDGET_RESERVED, EventType.BUDGET_CHARGED)
        for event in store.events(after_seq=record.seq, types=usage):
            when = datetime.strptime(event.at, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
            if when < since:
                continue
            if event.type is EventType.EXECUTION_CREATED:
                executions += 1
            elif event.type in (EventType.BUDGET_RESERVED, EventType.BUDGET_CHARGED):
                spent += int(event.data.get("amount_micros", 0))
    reserve = config.budget.limits.reserve_micros if config.budget else 0
    return TrialUse(record=record, latest=records[-1] if records else None,
                    executions=executions, spent_micros=spent, reserve_micros=reserve,
                    starts=starts_since(starts, record.terms.starts_at) if record else 0,
                    )  # fmt: skip


def _operator_inbox(layout: WorkspaceLayout, err: Any) -> int | None:
    """The inbox for a person's requests (ADR-0047), created if missing. An unsafe
    inbox is reported and ignored, as ADR-0025 does: nothing in it is applied."""
    try:
        return operator_requests.open_operator_inbox(layout, create=True)
    except (operator_requests.UnsafeInboxError, OSError) as exc:
        print(f"warning: the operator request inbox is ignored: {exc}", file=err)
        return None


def configuration_digest(path: Path) -> str:
    """``sha256:<hex>`` of the configuration file's bytes, or why it cannot be read.
    The loop never reloads its configuration: any difference stops it."""
    try:
        return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        return f"unreadable: {exc.strerror or type(exc).__name__}"


def _suspend_for_kill_switch(
    store: Any, ownership: Ownership, at: datetime
) -> tuple[int, str] | None:
    """Record the ``kill-switch`` suspension (ADR-0029 §4). Whatever goes wrong, the
    loop stops: the refusal to stop with, or ``None`` once a suspension is in force."""
    try:
        _suspend(store, ownership, SuspensionReason.KILL_SWITCH,
                 "the kill switch is engaged or cannot be checked", at)  # fmt: skip
    except (FencingError, OwnershipConflictError) as exc:
        return int(ExitCode.CONFIGURATION), (
            f"the kill switch is engaged, and its suspension could not be recorded: "
            f"ownership lost: {exc}"
        )
    except Exception as exc:  # noqa: BLE001 - the switch must stop the loop even so
        return int(ExitCode.SUSPENDED), (
            "the kill switch is engaged, but its suspension could not be recorded "
            f"({type(exc).__name__}): run `ilmar suspend` before you remove the file"
        )
    return None


def _suspend(
    store: Any, ownership: Ownership, reason: SuspensionReason, detail: str, at: datetime
) -> None:
    """Write a suspension unless one is already in force. It is written outside every
    coordinator pass, so its event gets a pass id of its own (ADR-0024)."""
    if store.suspension() is not None:
        return
    try:
        store.commit(
            ownership.fence,
            Commit(suspend=Suspension(reason, at, detail=detail[:200])),
            context=PassEvents(clock=lambda: at).context(ownership.fence),
        )
    except LedgerIntegrityError:
        if store.suspension() is None:
            raise


def start_limits(config: IlmarConfig) -> StartLimits:
    """The start log's limits, from ``[supervisor]`` (ADR-0043 §2)."""
    policy = config.supervisor
    return StartLimits(
        min_interval_seconds=policy.min_interval_seconds, per_hour=policy.per_hour,
        per_day=policy.per_day, backoff_max_seconds=policy.backoff_max_seconds,
        cooldown_seconds=policy.cooldown_seconds,
    )  # fmt: skip


def under_systemd(environ: Mapping[str, str]) -> bool:
    """Whether systemd started this process: it sets ``INVOCATION_ID`` for every
    unit it runs. Another supervisor is not detected (ADR-0043, Consequences)."""
    return bool(environ.get("INVOCATION_ID"))


def _boot_id() -> str:
    try:
        return BOOT_ID.read_text().strip()[:64] or "unknown"
    except OSError:
        return "unknown"


def _signal_stop() -> threading.Event:
    stop = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stop.set())
    return stop

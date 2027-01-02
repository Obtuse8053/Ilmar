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
from dataclasses import dataclass, field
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
    GateRecord,
    TrialCap,
    review_notice,
    trial_in_force,
)
from ilmar.domain.ledger import Commit
from ilmar.domain.workspace import NetworkPolicy
from ilmar.ports.execution_store import ExecutionStore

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


@dataclass(frozen=True)
class _Started:
    """What the start log says about this start: a restart-loop breach, if any, and the
    starts on record for a trial's loop (ADR-0046)."""

    breach: str | None
    starts: tuple[StartRecord, ...]


@dataclass(eq=False)
class _Watch:
    """What the loop reads and does between passes: the store, the ownership, the inbox
    for a person's requests (ADR-0047), and the facts this start was made under."""

    components: Components
    config: IlmarConfig
    path: Path
    started_with: str
    store: ExecutionStore
    ownership: Ownership
    inbox: int | None
    engaged: Callable[[], bool]
    now: Callable[[], datetime]
    err: Any
    trial: bool
    cap: TrialCap | None
    starts: tuple[StartRecord, ...]
    autonomous: bool
    announced: list[date] = field(default_factory=list)

    def apply_requests(self) -> tuple[int, str] | None:
        """ADR-0047 §3: a person's requests, applied by this owner under its fence before
        the check that then acts on them."""
        if self.inbox is None:
            return None
        try:
            applied = operator_requests.apply_pending(
                self.store, self.ownership, self.inbox,
                instance_id=self.components.instance_id, now=self.now,
            )  # fmt: skip
        except (FencingError, OwnershipConflictError) as exc:
            return 3, f"ownership lost: {exc}"
        except (LedgerIntegrityError, OSError) as exc:
            return 3, f"an operator request could not be applied: {exc}"
        for outcome in applied:
            print(f"operator request: {outcome.describe()}", file=self.err)
        return None

    def pending(self) -> bool:
        """Whether anything waits for the check: a request, or an engaged kill switch."""
        try:
            waiting = self.inbox is not None and operator_requests.pending(self.inbox)
        except OSError:
            waiting = True  # let the check look, and fail closed there
        return waiting or self.engaged()

    def check(self) -> tuple[int, str] | None:
        """The facts read fresh before every pass; the refusal that ends the loop, or
        ``None`` to run one."""
        if (refused := self.apply_requests()) is not None:
            return refused
        live = self._live_repository()
        killed = self.engaged()
        if killed and (failed := _suspend_for_kill_switch(self.store, self.ownership, self.now())):
            return failed
        use = self._current_trial()
        if (refused := self._other_trial(use)) is not None:
            return refused
        gates, at = self.store.gate_records(), self.now()
        refused = loop_blocker(LoopFacts(
            configuration=configuration_digest(self.path), started_with=self.started_with,
            mode=self.config.autonomy.mode,
            expected_version=_expected_version(self.config),
            repository_id=self.config.autonomy.repository_id, live_repository=live,
            gates=gates, kill_switch_engaged=killed,
            suspension=self.store.suspension(),
            latest_update=self.store.latest_update(), now=at,
            trial=use, rehearsal=self.config.supervisor.rehearsal,
        ))  # fmt: skip
        if refused is None and self.autonomous and at.date() not in self.announced[-1:]:
            self._announce_review(gates, at)
        return refused

    def _live_repository(self) -> RepositoryIdentity | str | Unavailable:
        """The identity of the repository as it is now, or why it cannot be read."""
        try:
            return self.components.source_control.repository_identity(
                self.components.target.repository
            )
        except ProviderUnavailableError as exc:
            return Unavailable(str(exc)[:200])
        except ProviderError as exc:
            return str(exc)[:200]

    def _current_trial(self) -> TrialUse | None:
        """The trial in force and what was used under it (ADR-0041), for a trial's loop."""
        if not self.trial:
            return None
        return trial_use(self.store, self.config, self.now(), starts=self.starts)

    def _other_trial(self, use: TrialUse | None) -> tuple[int, str] | None:
        """Refuse when the trial in force is not the one this loop started under."""
        if (
            use is not None
            and use.record is not None
            and (self.cap is None or use.record.seq != self.cap.trial_seq)
        ):
            return (
                3,
                "a different trial is in force than the one this loop started "
                "under; restart the loop",
            )
        return None

    def _announce_review(self, gates: Sequence[GateRecord], at: datetime) -> None:
        """Print the notice about a review, at most once a day."""
        notice = review_notice(gates, at)
        if notice is not None:  # once a day, from two weeks before
            self.announced.append(at.date())
            print(f"notice: {notice}", file=self.err)


def _load_loop_config(path: Path, started_with: str, *, trial: bool, err: Any) -> IlmarConfig | int:
    """The configuration, or the exit code of what loop mode cannot run with. Nothing is
    written before this."""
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
    if config.autonomy.mode == AUTONOMOUS and trial:
        print('error: --trial runs only with [autonomy] mode = "supervised" (ADR-0041)', file=err)
        return int(ExitCode.CONFIGURATION)
    return config


def _record_start(
    config: IlmarConfig,
    layout: WorkspaceLayout,
    *,
    trial: bool,
    now: Callable[[], datetime],
    boot_id: Callable[[], str] | None,
    limits: StartLimits | None,
    err: Any,
) -> _Started | int:
    """Record this start before anything else can refuse it (ADR-0033). An unusable start
    log exits 78: nothing started."""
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
    return _Started(breach=breach, starts=starts)


def _refuse_unsupervised_start(
    config: IlmarConfig, *, trial: bool, environ: Mapping[str, str] | None, err: Any
) -> int | None:
    """The refusal of a start that the supervisor policy does not allow, or ``None``."""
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
    return None


def _build_components(
    config: IlmarConfig, builder: Callable[[IlmarConfig], Any], err: Any
) -> Components | int:
    """The components of this configuration, or the exit code of its refusal."""
    try:
        components: Components = builder(config)
    except ConfigError as exc:
        print(f"error: {exc}", file=err)
        return int(ExitCode.CONFIGURATION)
    return components


def _refuse_without_gateway(
    config: IlmarConfig, components: Components, *, autonomous: bool, err: Any
) -> int | None:
    """The refusal of a mode that needs the model gateway, or ``None``."""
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
    return None


def _take_ownership(
    components: Components, now: Callable[[], datetime], err: Any
) -> Ownership | int:
    """The ownership of this instance for the whole loop, or the exit code of its refusal."""
    try:
        return Ownership.take(layout=components.layout, store=components.execution_store,
                              instance_id=components.instance_id, now=now())  # fmt: skip
    except (FencingError, OwnershipConflictError, OSError) as exc:
        print(f"error: cannot own this instance (is another loop running?): {exc}", file=err)
        return int(ExitCode.CONFIGURATION)


def _trial_cap(
    store: ExecutionStore, *, trial: bool, now: Callable[[], datetime]
) -> TrialCap | None:
    """The cap of the trial in force now, for a trial's loop; ``None`` otherwise."""
    if not trial:
        return None
    in_force = trial_in_force(store.trial_records(), now())
    return TrialCap.of(in_force) if in_force is not None else None


def _admission_store(store: ExecutionStore, cap: TrialCap | None) -> ExecutionStore:
    """The store that checks the trial's cap on every admission, or the store itself."""
    return TrialAdmissionStore(store, cap) if cap is not None else store


def _expected_version(config: IlmarConfig) -> str | None:
    """The agent runner's expected version, when the configuration names one."""
    runner = config.adapters.get("agent_runner")
    version = runner.options.get("expected_version") if runner else None
    return version if isinstance(version, str) else None


def _run_pass(coordinator: Coordinator, out: Any, err: Any) -> int:
    """One coordinator pass, reported; the code it returns is the pass's outcome."""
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


def _close_inbox(inbox: int | None) -> None:
    """Close the operator inbox, if one was opened."""
    if inbox is not None:
        os.close(inbox)


def run(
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
    loaded = _load_loop_config(path, started_with, trial=trial, err=err)
    if isinstance(loaded, int):
        return loaded
    config = loaded
    autonomous = config.autonomy.mode == AUTONOMOUS
    layout = WorkspaceLayout.under(config.state_dir)
    started = _record_start(
        config, layout, trial=trial, now=now, boot_id=boot_id, limits=limits, err=err
    )
    if isinstance(started, int):
        return started
    refused = _refuse_unsupervised_start(config, trial=trial, environ=environ, err=err)
    if refused is not None:
        return refused
    built = _build_components(config, builder, err)
    if isinstance(built, int):
        return built
    components = built
    stop = stop or _signal_stop()
    with components:
        refused = _refuse_without_gateway(config, components, autonomous=autonomous, err=err)
        if refused is not None:
            return refused
        taken = _take_ownership(components, now, err)
        if isinstance(taken, int):
            return taken
        with taken:
            store = components.execution_store
            if started.breach is not None:
                _suspend(store, taken, SuspensionReason.RESTART_LOOP, started.breach, now())
                print(f"suspended: restart loop ({started.breach})", file=err)
                return int(ExitCode.SUSPENDED)
            # ADR-0041 §5: every admission, from every path, carries the cap of the trial
            # in force now, and the store checks it atomically.
            cap = _trial_cap(store, trial=trial, now=now)
            components.execution_store = _admission_store(store, cap)
            coordinator = make_coordinator(
                config, components, taken, now,
                max_open_change_requests=OPEN_CHANGE_REQUESTS if autonomous else None,
                wait_for_next_day=autonomous,
            )  # fmt: skip
            engaged = kill_switch.checker(config.budget.kill_switch_file if config.budget else None)
            inbox = _operator_inbox(components.layout, err)
            watch = _Watch(
                components=components,
                config=config,
                path=path,
                started_with=started_with,
                store=store,
                ownership=taken,
                inbox=inbox,
                engaged=engaged,
                now=now,
                err=err,
                trial=trial,
                cap=cap,
                starts=started.starts,
                autonomous=autonomous,
            )
            try:
                return run_loop(
                    check=watch.check, run_pass=lambda: _run_pass(coordinator, out, err),
                    poll_interval=config.autonomy.poll_interval_seconds,
                    stop=stop, report=lambda line: print(line, file=err), pending=watch.pending,
                )  # fmt: skip
            finally:
                _close_inbox(inbox)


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

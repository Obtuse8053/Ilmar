# SPDX-License-Identifier: Apache-2.0
"""Command-line entry point."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from ilmar import (
    __version__,
    cli_blocked,
    cli_cancel,
    cli_events,
    cli_gate,
    cli_loop,
    cli_project,
    cli_quarantine,
    cli_suspend,
)
from ilmar.adapters.credentials import read_credentials
from ilmar.adapters.registry import build, plan
from ilmar.cli_loop import make_coordinator
from ilmar.config import load_config
from ilmar.core.coordinator import ExitCode
from ilmar.core.ownership import Ownership
from ilmar.domain.budget import micros_to_usd
from ilmar.domain.errors import ConfigError, FencingError, OwnershipConflictError

RUN_MODE_REQUIRED = (
    "choose `ilmar run --once` (one pass, run by a person who watches it) or "
    '`ilmar run --loop` (Mode 1: needs [autonomy] mode = "supervised" and an active '
    "gate record, ADR-0030)"
)


# Commands that document exit 3 for a usage or configuration problem. argparse exits 2
# for every usage error, so for these commands a usage error is mapped to 3 here.
# `run`, `config`, no command and an unknown command keep argparse's 2.
USAGE_IS_CONFIGURATION = frozenset(
    {
        "events",
        "cancel",
        "suspend",
        "resume",
        "budget",
        "blocked",
        "gate",
        "project",
        "quarantine",
    }
)


def main(argv: Sequence[str] | None = None) -> int:  # noqa: C901 - older than the size limit
    parser = _build_parser()
    words = list(sys.argv[1:] if argv is None else argv)
    try:
        args = parser.parse_args(words)
    except SystemExit as stop:
        if stop.code == 2 and words[:1] and words[0] in USAGE_IS_CONFIGURATION:
            return int(ExitCode.CONFIGURATION)
        raise
    if args.command == "events":
        return cli_events.run(args)
    if args.command == "cancel":
        return cli_cancel.run(args)
    if args.command in ("suspend", "resume", "budget"):
        return cli_suspend.run(args)
    if args.command == "blocked":
        return cli_blocked.run(args)
    if args.command == "gate":
        return cli_gate.run(args)
    if args.command == "project":
        return cli_project.run(args)
    if args.command == "quarantine":
        return cli_quarantine.run(args)
    if args.command == "config":
        return _config_validate(Path(args.path), check_environment=args.check_environment)
    if args.command == "run":
        if args.trial and not args.loop:
            print("error: --trial runs only with --loop", file=sys.stderr)
            return int(ExitCode.CONFIGURATION)
        if args.loop:
            return cli_loop.run(Path(args.config), trial=args.trial)
        if not args.once:
            print(f"error: {RUN_MODE_REQUIRED}", file=sys.stderr)
            return int(ExitCode.CONFIGURATION)
        return _run_once(Path(args.config))
    parser.print_help()
    return 2


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ilmar", description="Autonomous software factory.")
    parser.add_argument("--version", action="version", version=f"ilmar {__version__}")
    commands = parser.add_subparsers(dest="command")

    config = commands.add_parser("config", help="work with configuration files")
    config_commands = config.add_subparsers(dest="config_command", required=True)
    validate = config_commands.add_parser("validate", help="check a configuration file")
    validate.add_argument("path", nargs="?", default="ilmar.toml")

    run = commands.add_parser("run", help="process work (needs the instance lock)")
    how = run.add_mutually_exclusive_group()
    how.add_argument("--once", action="store_true", help="one pass, then exit")
    how.add_argument(
        "--loop",
        action="store_true",
        help="passes until stopped, suspended or refused (Mode 1 only; ADR-0030)",
    )
    run.add_argument(
        "--trial",
        action="store_true",
        help="with --loop: run under a bounded, expiring trial authorization instead of a "
        "gate record, on the disposable repository only (ADR-0041)",
    )
    run.add_argument(
        "--config",
        required=True,
        help="the configuration file; required, never taken from the working directory",
    )
    cli_events.add_parser(commands)
    cli_cancel.add_parser(commands)
    cli_suspend.add_parsers(commands)
    cli_blocked.add_parser(commands)
    cli_gate.add_parser(commands)
    cli_quarantine.add_parser(commands)
    cli_project.add_parser(commands)
    validate.add_argument(
        "--check-environment",
        action="store_true",
        help="also check that every referenced secret variable is set (values are never shown)",
    )
    return parser


def _config_validate(path: Path, *, check_environment: bool = False) -> int:  # noqa: C901 - older than the size limit
    """Validate structure, every adapter's options and the rules between ports.

    Nothing is created. ``--check-environment`` checks that each named secret
    is present: set in the environment, or, with systemd credentials, a usable
    file in ``$CREDENTIALS_DIRECTORY``. No value is ever printed.
    """
    try:
        config = load_config(path)
        blueprint = plan(config)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"{path}: OK")
    for port, kind in blueprint.kinds.items():
        print(f"  {port}: {kind}")
    target = blueprint.target
    print(f"  target: {target.repository.provider}:{target.repository.slug} ({target.base_branch})")
    sandbox = blueprint.agent_sandbox
    hosts = ", ".join(sandbox.allowed_hosts) or "none"
    print(f"  agent sandbox: {sandbox.image}, network {sandbox.network.value} ({hosts})")
    policy = blueprint.context.verification
    names = ", ".join(c.name for c in policy.commands)
    print(f"  verification: {names} ({policy.digest()})")
    print(f"  mode: {config.autonomy.mode}")
    if config.budget is None:
        print("  budget: none")
    else:
        limits = config.budget.limits
        print(
            f"  budget: {micros_to_usd(limits.daily_micros)} USD a day, "
            f"{micros_to_usd(limits.monthly_micros)} USD a month, "
            f"{micros_to_usd(limits.reserve_micros)} USD reserved per attempt"
        )
    systemd = config.credentials_from == "systemd-credentials"
    origin = "systemd credentials" if systemd else "environment"
    if not check_environment:
        print(f"  secrets read from the {origin}: {', '.join(blueprint.environment) or 'none'}")
        return 0
    if systemd:
        # Only inside the unit does $CREDENTIALS_DIRECTORY exist. Each file is
        # checked as Ilmar would read it; the value is never printed.
        try:
            read_credentials(blueprint.environment, environ=os.environ)
        except ConfigError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        for name in blueprint.environment:
            print(f"  secret {name}: set (systemd credential)")
        return 0
    missing = [name for name in blueprint.environment if not os.environ.get(name)]
    for name in blueprint.environment:
        print(f"  secret {name}: {'missing' if name in missing else 'set'}")
    if missing:
        print(f"error: not set: {', '.join(missing)}", file=sys.stderr)
        return 1
    return 0


def _run_once(path: Path) -> int:
    """One coordinator pass. Exit codes: 0 success, 1 failure, 2 blocked, 3 configuration."""
    try:
        config = load_config(path)
        if config.supervisor.rehearsal:  # ADR-0046 §3: lifted for the trial loop alone
            raise ConfigError(
                "[supervisor] rehearsal = true runs only with `ilmar run --loop --trial` (ADR-0046)"
            )
        config.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        components = build(config)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return int(ExitCode.CONFIGURATION)
    with components:
        try:
            ownership = Ownership.take(
                layout=components.layout,
                store=components.execution_store,
                instance_id=components.instance_id,
                now=_now(),
            )
        except (FencingError, OwnershipConflictError, OSError) as exc:
            print(f"error: cannot own this instance: {exc}", file=sys.stderr)
            return int(ExitCode.CONFIGURATION)
        with ownership:
            try:
                coordinator = make_coordinator(config, components, ownership, _now)
                report = coordinator.run_once()
            except FencingError as exc:
                print(f"error: ownership lost: {exc}", file=sys.stderr)
                return int(ExitCode.CONFIGURATION)
            except OwnershipConflictError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return int(ExitCode.CONFIGURATION)
            except Exception as exc:  # noqa: BLE001 - the process boundary: no false outcome
                print(
                    f"error: unexpected {type(exc).__name__}; the journal shows where work "
                    "stopped and a human must look",
                    file=sys.stderr,
                )
                return int(ExitCode.BLOCKED)
    print(report.summary)
    for execution_id in report.completed_tasks:
        print(f"task completed (change request merged): {execution_id}")
    return int(report.code)


def _now() -> datetime:
    return datetime.now(UTC)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

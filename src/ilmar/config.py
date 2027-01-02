# SPDX-License-Identifier: Apache-2.0
"""Loading and validating ``ilmar.toml``.

The file has these sections::

    [ilmar]                      # general settings: state_dir, instance_id
    [limits]                     # execution limits
    [adapters.<port>]            # one table per port: kind + options
    [verification]               # the verification policy (ADR-0010, ADR-0018)
    [[verification.commands]]    # one per check: name, argv, timeout, required, job

The verification policy lives here, never in the repository being changed.
Its path classes can only be *extended* (``extra_*``); the built-in protected,
check-influencing and CI-configuration paths always apply.

``[verification]`` may name a recipe (``recipe`` and ``toolchain``, together) instead
of copying its checks; the checks then come from the running release (ADR-0056 §3).

This module validates structure. Adapter kinds and their options are
validated by the adapter registry (``ilmar.adapters.registry``, ADR-0019),
which ``ilmar config validate`` also runs. Option keys that look like
secrets are rejected unless they end in ``_env``, which means "the name of an
environment variable" (ADR-0007).
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

from ilmar.domain.budget import BudgetLimits, usd_to_micros
from ilmar.domain.errors import ConfigError
from ilmar.domain.gates import ILMAR_REPOSITORY_ID
from ilmar.domain.recipes import RECIPES, Recipe
from ilmar.domain.safety_controls import ILMAR_REPOSITORY as ILMAR_PROTECTED_PATHS
from ilmar.domain.safety_controls import safety_controls
from ilmar.domain.verification import (
    DEFAULT_CHECK_INFLUENCING_PATHS,
    DEFAULT_CI_CONFIG_PATHS,
    DEFAULT_JOB,
    DEFAULT_PROTECTED_PATHS,
    RuleFiles,
    VerificationCommand,
    VerificationPolicy,
)
from ilmar.domain.workspace import ResourceLimits

STANDARDS_FOLDER = Path(__file__).resolve().parent / "standards"

PORT_NAMES: tuple[str, ...] = (
    "task_provider",
    "source_control",
    "container_runtime",
    "agent_runner",
    "execution_store",
)

_SECRET_LIKE = re.compile(
    r"(token|secret|password|passwd|api[_-]?key|private[_-]?key|credential)", re.IGNORECASE
)
_KIND = re.compile(r"^[a-z][a-z0-9-]*$")
DEFAULT_INSTANCE_ID = "default"


@dataclass(frozen=True, slots=True)
class AdapterConfig:
    kind: str
    options: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))


WALL_MARGIN_SECONDS = 600.0
"""Default ``execution_wall_seconds`` beyond ``agent_timeout_seconds``; equal to
``ilmar.core.lifetimes.DEFAULT_WALL_MARGIN_SECONDS`` (checked by a test)."""


@dataclass(frozen=True, slots=True)
class Limits:
    max_attempts: int = 3
    max_concurrent_executions: int = 1
    agent_timeout_seconds: float = 3600.0
    retry_backoff_base_seconds: float = 300.0
    """Wait after the first failed attempt; doubled per attempt (#13, ADR-0028)."""
    retry_backoff_max_seconds: float = 21600.0
    """The longest wait between attempts."""
    stall_timeout_seconds: float = 900.0
    """End an agent run with no progress for this long (ADR-0035 §3); at most
    ``agent_timeout_seconds``. A single long tool step may legitimately be silent."""
    execution_wall_seconds: float = 3600.0 + 600.0
    """The agent sandbox's hard lifetime, enforced by the container runtime even
    if Ilmar is killed (ADR-0029 §1, #90); at least ``agent_timeout_seconds``.
    Unset, it is ``agent_timeout_seconds`` plus 600."""
    max_corrections: int = 0
    """ADR-0048 (#14): how many corrections a change request gets after its checks
    failed, from 0 (none) to 2. Turning it on needs the GitHub token to read the
    logs of the failed checks (``docs/operations/supervisor.md``)."""


@dataclass(frozen=True, slots=True)
class Budget:
    """``[budget]`` (ADR-0029 §2): accounting allowances, not cost limits.

    Each attempt is charged ``reserve_per_execution_usd`` as it starts and is
    admitted only within ``daily_usd`` and ``monthly_usd`` (UTC). The provider's
    workspace spend limit is the hard cost limit; ``provider_cap_attested_usd``
    is the operator's statement of it and may not exceed ``monthly_usd``.
    """

    limits: BudgetLimits
    provider_cap_attested_micros: int
    kill_switch_file: Path | None = None
    """ADR-0029 §4: while this file exists, Ilmar suspends with ``kill-switch``.
    Outside the workspaces and coordinator repositories, so no sandbox can
    create or remove it."""


@dataclass(frozen=True, slots=True)
class Autonomy:
    """``[autonomy]`` (ADR-0030): which operating mode this deployment asks for.

    ``manual`` (the default) is ``ilmar run --once`` only. ``supervised`` is
    Mode 1. Asking for it is one of three opt-ins: the loop (#91) also needs an
    unrevoked gate record and the fail-closed start checks, and stays disabled
    until all hold. ``autonomous`` is Mode 2 (ADR-0050): the same rules and more,
    and a gate record of its own. ``self-hosting`` is refused here.
    """

    mode: str = "manual"
    poll_interval_seconds: float = 60.0
    """ADR-0030 §3: how long the loop waits between passes."""
    repository_id: int | None = None
    """ADR-0040: the approved target's immutable GitHub repository ID. Required
    in ``supervised``; the gate record and the live repository must match it,
    so a rename keeps the approval and a fork never inherits it."""


@dataclass(frozen=True, slots=True)
class Supervisor:
    """``[supervisor]`` (ADR-0043): restarts by an outside supervisor (systemd).

    Off by default. It can be turned on in ``autonomous`` mode, which requires it
    and needs its own gate (ADR-0050), and for a Gate 2 rehearsal. The
    limits may only be made stricter than these defaults; loosening one needs a
    new ADR."""

    enabled: bool = False
    rehearsal: bool = False
    """ADR-0046 §3: this configuration is for a Gate 2 rehearsal. It lets
    ``enabled`` and the gateway route load in ``supervised`` mode, and then only
    ``ilmar run --loop --trial``, with a rehearsal in force, does any work."""
    min_interval_seconds: float = 60.0
    backoff_max_seconds: float = 3600.0
    cooldown_seconds: float = 21600.0
    per_hour: int = 6
    per_day: int = 20


SUPERVISOR_MODES: tuple[str, ...] = ("autonomous",)
"""Operating modes in which ``[supervisor] enabled = true`` is allowed (ADR-0043
§3, ADR-0050 §1)."""

MODES = ("manual", "supervised", "autonomous")
LOOP_MODES = ("supervised", "autonomous")
"""Modes in which ``ilmar run --loop`` may run, each with its gate record."""
LATER_MODES = ("self-hosting",)
ILMAR_REPOSITORY = "obtuse8053/ilmar"
"""Ilmar's own repository. As a target it has its own conditions (ADR-0054 §4)."""


@dataclass(frozen=True, slots=True)
class IlmarConfig:
    state_dir: Path
    limits: Limits
    adapters: Mapping[str, AdapterConfig]
    verification: VerificationPolicy | None = None
    """``None`` when the file has no ``[verification]``; nothing can be verified then."""
    budget: Budget | None = None
    """``None`` without ``[budget]``: no reservations (manual operation only)."""
    instance_id: str = DEFAULT_INSTANCE_ID
    autonomy: Autonomy = Autonomy()
    """Without ``[autonomy]``: manual operation."""
    credentials_from: str = "environment"
    """``[secrets] source``: where the secrets the adapters name are read from.
    ``environment`` (the default) or ``systemd-credentials`` (the unit's
    ``$CREDENTIALS_DIRECTORY``, by the same names; no fallback)."""
    supervisor: Supervisor = Supervisor()
    """Without ``[supervisor]``: no supervisor restarts (ADR-0043)."""
    base_dir: Path | None = None
    """The directory relative option paths resolve against (the file's directory)."""
    source: Path | None = None
    """The file this configuration was read from, if any."""


def load_config(path: Path) -> IlmarConfig:
    """Read and validate a TOML file. Relative paths resolve against its directory."""
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError:
        raise ConfigError(f"configuration file not found: {path}") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: invalid TOML: {exc}") from exc
    return parse_config(data, base_dir=path.resolve().parent, source=path.resolve())


def parse_config(
    data: Mapping[str, Any], *, base_dir: Path, source: Path | None = None
) -> IlmarConfig:
    """Validate already-parsed configuration data."""
    _reject_unknown(
        data,
        {
            "ilmar",
            "limits",
            "adapters",
            "verification",
            "budget",
            "autonomy",
            "secrets",
            "supervisor",
        },
        "top level",
    )

    general = _table(data, "ilmar", "[ilmar]")
    _reject_unknown(general, {"state_dir", "instance_id"}, "[ilmar]")
    instance_id = general.get("instance_id", DEFAULT_INSTANCE_ID)
    if not isinstance(instance_id, str) or not instance_id:
        raise ConfigError("[ilmar] instance_id must be a non-empty string")
    state_dir_raw = general.get("state_dir", ".ilmar")
    if not isinstance(state_dir_raw, str) or not state_dir_raw:
        raise ConfigError("[ilmar] state_dir must be a non-empty string")
    state_dir = Path(state_dir_raw)
    if not state_dir.is_absolute():
        state_dir = base_dir / state_dir

    config = IlmarConfig(
        state_dir=state_dir,
        limits=_parse_limits(_table(data, "limits", "[limits]")),
        adapters=_parse_adapters(_table(data, "adapters", "[adapters]")),
        verification=(
            _parse_verification(_table(data, "verification", "[verification]"))
            if "verification" in data
            else None
        ),
        budget=(
            _parse_budget(
                _table(data, "budget", "[budget]"), base_dir=base_dir, state_dir=state_dir
            )
            if "budget" in data
            else None
        ),
        instance_id=instance_id,
        autonomy=_parse_autonomy(_table(data, "autonomy", "[autonomy]")),
        credentials_from=_parse_secrets(_table(data, "secrets", "[secrets]")),
        supervisor=_parse_supervisor(_table(data, "supervisor", "[supervisor]")),
        base_dir=base_dir,
        source=source,
    )
    _check_mode(config)
    if targets_ilmar(config):
        _check_own_repository(config)
    return config


def _check_mode(config: IlmarConfig) -> None:
    """What each operating mode needs, and which modes the supervisor may run in."""
    if config.autonomy.mode in LOOP_MODES:
        _check_supervised(config)
    if config.autonomy.mode == "autonomous":
        _check_autonomous(config)
    if config.supervisor.rehearsal and config.autonomy.mode != "supervised":
        raise ConfigError(
            f"[supervisor] rehearsal = true is not available in mode {config.autonomy.mode!r}: "
            'a Gate 2 rehearsal runs under every rule of "supervised" (ADR-0046)'
        )
    if (
        config.supervisor.enabled
        and not config.supervisor.rehearsal
        and config.autonomy.mode not in SUPERVISOR_MODES
    ):
        raise ConfigError(
            f"[supervisor] enabled = true is not available in mode {config.autonomy.mode!r}: "
            "supervisor restarts need Mode 2 and its gate (ADR-0043), or a Gate 2 rehearsal "
            "(ADR-0046)"
        )


SECRET_SOURCES = ("environment", "systemd-credentials")


def _parse_secrets(raw: Mapping[str, Any]) -> str:
    _reject_unknown(raw, {"source"}, "[secrets]")
    source = raw.get("source", "environment")
    if source not in SECRET_SOURCES:
        raise ConfigError(f"[secrets] source must be one of {', '.join(SECRET_SOURCES)}")
    return str(source)


_SUPERVISOR_FLOORS: dict[str, tuple[float, float]] = {
    # key: (lowest allowed, highest allowed). The defaults are the loosest values.
    "min_interval_seconds": (60.0, 86400.0),
    "backoff_max_seconds": (60.0, 86400.0),
    "cooldown_seconds": (60.0, 7 * 86400.0),
    "per_hour": (1, 6),
    "per_day": (1, 20),
}


def _parse_supervisor(raw: Mapping[str, Any]) -> Supervisor:
    """ADR-0043 §2: every limit may only be stricter than its default."""
    _reject_unknown(raw, {"enabled", "rehearsal", *_SUPERVISOR_FLOORS}, "[supervisor]")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigError("[supervisor] enabled must be true or false")
    rehearsal = raw.get("rehearsal", False)
    if not isinstance(rehearsal, bool):
        raise ConfigError("[supervisor] rehearsal must be true or false")
    defaults = Supervisor()
    values: dict[str, float | int] = {}
    for key in _SUPERVISOR_FLOORS:
        values[key] = _supervisor_limit(raw, key, getattr(defaults, key))
    _check_supervisor_limits(values, defaults)
    return Supervisor(
        enabled=enabled,
        rehearsal=rehearsal,
        min_interval_seconds=values["min_interval_seconds"],
        backoff_max_seconds=values["backoff_max_seconds"],
        cooldown_seconds=values["cooldown_seconds"],
        per_hour=int(values["per_hour"]),
        per_day=int(values["per_day"]),
    )


def _supervisor_limit(raw: Mapping[str, Any], key: str, default: float | int) -> float | int:
    """Reads one limit and checks its type and its allowed range."""
    low, high = _SUPERVISOR_FLOORS[key]
    value = raw.get(key, default)
    integral = key.startswith("per_")
    if isinstance(value, bool) or not isinstance(value, int if integral else (int, float)):
        kind = "an integer" if integral else "a number of seconds"
        raise ConfigError(f"[supervisor] {key} must be {kind}")
    if not low <= value <= high or (isinstance(value, float) and not math.isfinite(value)):
        raise ConfigError(
            f"[supervisor] {key} must be between {low:g} and {high:g} "
            "(only stricter than the default; ADR-0043)"
        )
    return value if integral else float(value)


def _check_supervisor_limits(values: Mapping[str, float | int], defaults: Supervisor) -> None:
    """Compares the limits with each other and with their defaults (ADR-0043 §2)."""
    if values["backoff_max_seconds"] < values["min_interval_seconds"]:
        raise ConfigError("[supervisor] backoff_max_seconds must be at least min_interval_seconds")
    if values["backoff_max_seconds"] < defaults.backoff_max_seconds:
        # A shorter cap makes restarts faster: looser, not stricter.
        raise ConfigError(
            "[supervisor] backoff_max_seconds may not be below its default of "
            f"{defaults.backoff_max_seconds:g} (only stricter; ADR-0043)"
        )
    if values["cooldown_seconds"] < max(values["backoff_max_seconds"], defaults.cooldown_seconds):
        raise ConfigError(
            "[supervisor] cooldown_seconds must be at least backoff_max_seconds and its "
            f"default of {defaults.cooldown_seconds:g} (only stricter; ADR-0043)"
        )


def _parse_autonomy(raw: Mapping[str, Any]) -> Autonomy:
    _reject_unknown(raw, {"mode", "poll_interval_seconds", "repository_id"}, "[autonomy]")
    repository_id = raw.get("repository_id")
    if repository_id is not None and (
        type(repository_id) is not int or not 0 < repository_id < 2**53
    ):
        raise ConfigError("[autonomy] repository_id must be a positive integer")
    mode = raw.get("mode", "manual")
    if mode in LATER_MODES:
        raise ConfigError(
            f"[autonomy] mode {mode!r} is not available: it needs a later gate (ADR-0030)"
        )
    if mode not in MODES:
        raise ConfigError(f"[autonomy] mode must be one of {', '.join(MODES)}")
    interval = raw.get("poll_interval_seconds", 60.0)
    if (
        isinstance(interval, bool)
        or not isinstance(interval, int | float)
        or not math.isfinite(interval)
        or not 1 <= interval <= 86_400
    ):
        raise ConfigError("[autonomy] poll_interval_seconds must be between 1 and 86400")
    return Autonomy(mode=mode, poll_interval_seconds=float(interval), repository_id=repository_id)


def _check_supervised(config: IlmarConfig) -> None:
    """Mode 1's own rules, which Mode 2 keeps, refused here so they never reach a
    running loop."""
    where = f'[autonomy] mode = "{config.autonomy.mode}"'
    if config.autonomy.repository_id is None:
        raise ConfigError(
            f"{where} needs [autonomy] repository_id: the approved target's immutable "
            "repository ID (ADR-0040)"
        )
    if config.limits.max_concurrent_executions != 1:
        raise ConfigError(f"{where} needs [limits] max_concurrent_executions = 1 (ADR-0029)")
    if config.budget is None or config.budget.kill_switch_file is None:
        raise ConfigError(f"{where} needs a [budget] with kill_switch_file (ADR-0029 §6)")
    if config.verification is None:
        raise ConfigError(f"{where} needs [verification]: nothing unverified is published")
    runner = config.adapters.get("agent_runner")
    version = runner.options.get("expected_version") if runner is not None else None
    if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ConfigError(
            f"{where} needs [adapters.agent_runner] expected_version as an exact x.y.z "
            "(ADR-0035): the gate evidence is for one pinned version"
        )


def _repositories(config: IlmarConfig) -> set[str]:
    return {str(a.options.get("repository", "")).lower() for a in config.adapters.values()}


def targets_ilmar(config: IlmarConfig) -> bool:
    """Whether the target is Ilmar's own repository, by its ID or its name."""
    by_id = config.autonomy.repository_id == ILMAR_REPOSITORY_ID
    return by_id or ILMAR_REPOSITORY in _repositories(config)


def _check_own_repository(config: IlmarConfig) -> None:
    """ADR-0054 §4, in every mode. The gateway is checked with the adapters (``registry``),
    and forks of Ilmar are refused live, by the loop."""
    where = "Ilmar's own repository as the target"
    if config.autonomy.mode == "supervised":
        raise ConfigError(f'[autonomy] mode = "supervised" refuses {where} (ADR-0054)')
    if _repositories(config) - {"", ILMAR_REPOSITORY} or (
        config.autonomy.repository_id not in {None, ILMAR_REPOSITORY_ID}
    ):
        raise ConfigError(f"{where}: [autonomy] repository_id and the adapters name another one")
    policy = config.verification
    if policy is None or not set(ILMAR_PROTECTED_PATHS) <= set(policy.protected_paths):
        raise ConfigError(f"{where} needs [verification] self_repository = true (ADR-0054)")
    tasks = config.adapters.get("task_provider")
    if tasks is None or not tasks.options.get("task_authors"):
        raise ConfigError(
            f"{where} needs [adapters.task_provider] task_authors: anyone can open an issue "
            "there, and change its text after it was labelled (ADR-0054)"
        )


def _check_autonomous(config: IlmarConfig) -> None:
    """ADR-0050 §1: what unattended operation needs on top of Mode 1's rules. The
    gateway and its network are checked with the adapters (``registry``)."""
    where = '[autonomy] mode = "autonomous"'
    if not config.supervisor.enabled:
        raise ConfigError(f"{where} needs [supervisor] enabled = true (ADR-0050)")
    if config.credentials_from != "systemd-credentials":
        raise ConfigError(
            f'{where} needs [secrets] source = "systemd-credentials": nobody is there to '
            "enter a key (ADR-0050)"
        )
    if config.verification is None or not any(c.required for c in config.verification.commands):
        raise ConfigError(f"{where} needs at least one required [[verification.commands]] check")


_BUDGET_KEYS = (
    "daily_usd",
    "monthly_usd",
    "reserve_per_execution_usd",
    "provider_cap_attested_usd",
)
_OPTIONAL_BUDGET_KEYS = ("kill_switch_file",)


def _parse_budget(raw: Mapping[str, Any], *, base_dir: Path, state_dir: Path) -> Budget:
    """Every allowance is required and positive: a missing or zero value fails closed."""
    _reject_unknown(raw, {*_BUDGET_KEYS, *_OPTIONAL_BUDGET_KEYS}, "[budget]")
    micros: dict[str, int] = {}
    for key in _BUDGET_KEYS:
        if key not in raw:
            raise ConfigError(f"[budget] {key} is required")
        value = raw[key]
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ConfigError(f"[budget] {key} must be a number of US dollars")
        try:
            micros[key] = usd_to_micros(value)
        except ValueError as exc:
            raise ConfigError(f"[budget] {key}: {exc}") from None
        if micros[key] <= 0:
            raise ConfigError(f"[budget] {key} must be greater than zero")
    try:
        limits = BudgetLimits(
            daily_micros=micros["daily_usd"],
            monthly_micros=micros["monthly_usd"],
            reserve_micros=micros["reserve_per_execution_usd"],
        )
    except ValueError:
        raise ConfigError(
            "[budget] needs reserve_per_execution_usd <= daily_usd <= monthly_usd"
        ) from None
    if micros["provider_cap_attested_usd"] > limits.monthly_micros:
        raise ConfigError("[budget] provider_cap_attested_usd must not exceed monthly_usd")
    kill = _kill_switch_file(raw.get("kill_switch_file"), base_dir=base_dir, state_dir=state_dir)
    return Budget(limits, micros["provider_cap_attested_usd"], kill)


def _kill_switch_file(raw: object, *, base_dir: Path, state_dir: Path) -> Path | None:
    """ADR-0029 §4: outside every workspace, repository and sandbox mount.

    Checked lexically on normalised absolute paths: the file may not lie under
    the workspaces root or the coordinator's repositories (both under the
    state directory, ``WorkspaceLayout.under``)."""
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw:
        raise ConfigError("[budget] kill_switch_file must be a non-empty path")
    path = Path(os.path.normpath(raw if os.path.isabs(raw) else base_dir / raw))
    state = Path(os.path.normpath(state_dir))
    for forbidden in (state / "workspaces", state / "coordinator" / "repos"):
        if path == forbidden or forbidden in path.parents:
            raise ConfigError(
                f"[budget] kill_switch_file must be outside {forbidden}: a sandbox could reach it"
            )
    return path


def _parse_verification(raw: Mapping[str, Any]) -> VerificationPolicy:
    where = "[verification]"
    _reject_unknown(
        raw,
        {
            "image",
            "commands",
            "recipe",
            "toolchain",
            "extra_protected_paths",
            "extra_check_influencing_paths",
            "extra_ci_config_paths",
            "self_repository",
            "extra_safety_controls",
            "memory_mb",
            "cpus",
            "max_processes",
        },
        where,
    )
    image = raw.get("image")
    if not isinstance(image, str) or not image:
        raise ConfigError(f"{where} image must be a non-empty string")
    recipe = _recipe(raw, where)
    commands = _verification_commands(raw, recipe, where)
    rules = rule_files(recipe.name) if recipe is not None else None
    self_repository = raw.get("self_repository", False)
    if not isinstance(self_repository, bool):
        raise ConfigError(f"{where} self_repository must be true or false")
    limits = _resource_limits(raw)
    try:
        return VerificationPolicy(
            image=image,
            commands=commands,
            protected_paths=DEFAULT_PROTECTED_PATHS
            + (ILMAR_PROTECTED_PATHS if self_repository else ())
            + _patterns(raw, "extra_protected_paths"),
            check_influencing_paths=_check_influencing_paths(raw, recipe),
            ci_config_paths=DEFAULT_CI_CONFIG_PATHS + _patterns(raw, "extra_ci_config_paths"),
            limits=ResourceLimits(**limits),
            safety_controls=safety_controls(_patterns(raw, "extra_safety_controls")),
            rules=rules,
        )
    except ValueError as exc:
        raise ConfigError(f"{where}: {exc}") from None


def rule_files(language: str, folder: Path = STANDARDS_FOLDER) -> RuleFiles:
    """Ilmar's rule files for ``language`` (ADR-0056 §4). The digest covers every file below
    ``folder / language`` except the ``.md`` instructions, so a changed rule changes the policy."""
    language_folder = folder / language
    if not language_folder.is_dir():
        raise ConfigError(
            f"no rule files for language {language!r}: {language_folder} is not a folder"
        )
    return RuleFiles(folder=folder, digest=_rules_digest(language_folder, folder))


def _rules_digest(language_folder: Path, folder: Path) -> str:
    """``sha256:`` over each rule file: its path relative to ``folder``, then its own digest."""
    digest = hashlib.sha256()
    paths = sorted(
        path.relative_to(folder)
        for path in language_folder.rglob("*")
        if path.is_file() and not path.name.endswith(".md")
    )
    for relative in paths:
        content = _read_rule_file(folder / relative)
        line = f"{relative.as_posix()}\0{hashlib.sha256(content).hexdigest()}\n"
        digest.update(line.encode("utf-8"))
    return f"sha256:{digest.hexdigest()}"


def _read_rule_file(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise ConfigError(f"cannot read rule file {path}: {exc}") from exc


def _recipe(raw: Mapping[str, Any], where: str) -> Recipe | None:
    """Reads ``recipe`` and ``toolchain``, which are set together or not at all (ADR-0056 §3)."""
    if "recipe" not in raw and "toolchain" not in raw:
        return None
    if "recipe" not in raw or "toolchain" not in raw:
        missing = "toolchain" if "recipe" in raw else "recipe"
        raise ConfigError(
            f"{where} {missing} is missing: recipe and toolchain must be set together"
        )
    recipe = _known_recipe(raw["recipe"], where)
    if "commands" in raw:
        raise ConfigError(
            f"{where} commands cannot be set next to recipe: the recipe supplies the checks; "
            "remove commands or remove recipe"
        )
    toolchain = raw["toolchain"]
    if toolchain != recipe.toolchain:
        raise ConfigError(
            f"{where} toolchain {toolchain!r} is not the toolchain of recipe {recipe.name!r} "
            f"({recipe.toolchain!r}): the images of this configuration were made for the old "
            "version, so the repository must be prepared again (see "
            "docs/operations/project-setup.md)"
        )
    return recipe


def _known_recipe(name: Any, where: str) -> Recipe:
    for recipe in RECIPES:
        if recipe.name == name:
            return recipe
    known = ", ".join(recipe.name for recipe in RECIPES)
    raise ConfigError(f"{where} recipe {name!r} is unknown; the recipes are: {known}")


def _verification_commands(
    raw: Mapping[str, Any], recipe: Recipe | None, where: str
) -> tuple[VerificationCommand, ...]:
    """The recipe's checks, each in a job named after the recipe, or the copied commands."""
    if recipe is not None:
        return tuple(replace(check, job=recipe.name) for check in recipe.checks)
    commands_raw = raw.get("commands", [])
    if not isinstance(commands_raw, list) or not commands_raw:
        raise ConfigError(f"{where} needs at least one [[verification.commands]] table")
    return tuple(
        _parse_verification_command(entry, f"[[verification.commands]] #{index + 1}")
        for index, entry in enumerate(commands_raw)
    )


def _check_influencing_paths(raw: Mapping[str, Any], recipe: Recipe | None) -> tuple[str, ...]:
    """Built-in paths, then the recipe's, then the operator's additions (ADR-0056 §3)."""
    recipe_paths = recipe.check_influencing if recipe is not None else ()
    return (
        DEFAULT_CHECK_INFLUENCING_PATHS
        + recipe_paths
        + _patterns(raw, "extra_check_influencing_paths")
    )


def _parse_verification_command(entry: Any, at: str) -> VerificationCommand:
    """Reads one ``[[verification.commands]]`` table; ``at`` names it in messages."""
    if not isinstance(entry, Mapping):
        raise ConfigError(f"{at} must be a table")
    _reject_unknown(entry, {"name", "argv", "timeout_seconds", "required", "job"}, at)
    argv = _command_argv(entry, at)
    timeout = _command_timeout(entry, at)
    required = _command_required(entry, at)
    try:
        return VerificationCommand(
            str(entry.get("name", "")),
            argv,
            timeout,
            required,
            str(entry.get("job", DEFAULT_JOB)),
        )
    except ValueError as exc:
        raise ConfigError(f"{at}: {exc}") from None


def _command_argv(entry: Mapping[str, Any], at: str) -> tuple[str, ...]:
    argv = entry.get("argv")
    if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
        raise ConfigError(f"{at} argv must be a list of strings")
    return tuple(argv)


def _command_timeout(entry: Mapping[str, Any], at: str) -> float:
    timeout = entry.get("timeout_seconds", 600)
    if isinstance(timeout, bool) or not isinstance(timeout, int | float):
        raise ConfigError(f"{at} timeout_seconds must be a number")
    return float(timeout)


def _command_required(entry: Mapping[str, Any], at: str) -> bool:
    required = entry.get("required", True)
    if not isinstance(required, bool):
        raise ConfigError(f"{at} required must be true or false")
    return required


def _resource_limits(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Reads the optional container limits that were set; ``ResourceLimits`` checks their sign."""
    limits: dict[str, Any] = {}
    for key in ("memory_mb", "max_processes"):
        if key in raw:
            limits[key] = _positive_int(raw, key, 1)
    if "cpus" in raw:
        cpus = raw["cpus"]
        if isinstance(cpus, bool) or not isinstance(cpus, int | float) or cpus <= 0:
            raise ConfigError("[verification] cpus must be a positive number")
        limits["cpus"] = float(cpus)
    return limits


def _patterns(raw: Mapping[str, Any], key: str) -> tuple[str, ...]:
    value = raw.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ConfigError(f"[verification] {key} must be a list of non-empty strings")
    return tuple(value)


def _parse_limits(raw: Mapping[str, Any]) -> Limits:
    defaults = Limits()
    _reject_unknown(
        raw,
        {
            "max_attempts",
            "max_concurrent_executions",
            "agent_timeout_seconds",
            "retry_backoff_base_seconds",
            "retry_backoff_max_seconds",
            "stall_timeout_seconds",
            "execution_wall_seconds",
            "max_corrections",
        },
        "[limits]",
    )
    max_attempts = _positive_int(raw, "max_attempts", defaults.max_attempts)
    corrections = _corrections(raw, defaults.max_corrections)
    max_concurrent = _positive_int(
        raw, "max_concurrent_executions", defaults.max_concurrent_executions
    )
    timeout = raw.get("agent_timeout_seconds", defaults.agent_timeout_seconds)
    if isinstance(timeout, bool) or not isinstance(timeout, int | float) or timeout <= 0:
        raise ConfigError("[limits] agent_timeout_seconds must be a positive number")
    base = _positive_number(raw, "retry_backoff_base_seconds", defaults.retry_backoff_base_seconds)
    cap = _positive_number(raw, "retry_backoff_max_seconds", defaults.retry_backoff_max_seconds)
    if cap < base:
        raise ConfigError(
            "[limits] retry_backoff_max_seconds must not be less than retry_backoff_base_seconds"
        )
    stall = _positive_number(raw, "stall_timeout_seconds", defaults.stall_timeout_seconds)
    if stall > float(timeout):
        raise ConfigError(
            "[limits] stall_timeout_seconds must not be greater than agent_timeout_seconds"
        )
    wall = _positive_number(raw, "execution_wall_seconds", float(timeout) + WALL_MARGIN_SECONDS)
    if wall < float(timeout):
        raise ConfigError(
            "[limits] execution_wall_seconds must not be less than agent_timeout_seconds"
        )
    return Limits(
        max_attempts=max_attempts,
        max_concurrent_executions=max_concurrent,
        agent_timeout_seconds=float(timeout),
        retry_backoff_base_seconds=base,
        retry_backoff_max_seconds=cap,
        stall_timeout_seconds=stall,
        execution_wall_seconds=wall,
        max_corrections=corrections,
    )


def _corrections(raw: Mapping[str, Any], default: int) -> int:
    """ADR-0048: a whole number from 0 to 2. ``true`` is not 1."""
    value = raw.get("max_corrections", default)
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 2:
        raise ConfigError("[limits] max_corrections must be a whole number from 0 to 2")
    return value


def _positive_number(raw: Mapping[str, Any], key: str, default: float) -> float:
    value = raw.get(key, default)
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ConfigError(f"[limits] {key} must be a positive, finite number")
    return float(value)


def _parse_adapters(raw: Mapping[str, Any]) -> Mapping[str, AdapterConfig]:
    _reject_unknown(raw, set(PORT_NAMES), "[adapters]")
    missing = [port for port in PORT_NAMES if port not in raw]
    if missing:
        raise ConfigError(f"[adapters] is missing: {', '.join(missing)}")

    adapters: dict[str, AdapterConfig] = {}
    for port in PORT_NAMES:
        section = f"[adapters.{port}]"
        table = _table(raw, port, section)
        _reject_unknown(table, {"kind", "options"}, section)
        kind = table.get("kind")
        if not isinstance(kind, str) or not _KIND.match(kind):
            raise ConfigError(f"{section} kind must be a lowercase identifier like 'github'")
        options = _table(table, "options", f"{section} options")
        _reject_inline_secrets(options, f"{section} options")
        adapters[port] = AdapterConfig(kind=kind, options=MappingProxyType(dict(options)))
    return MappingProxyType(adapters)


def _reject_inline_secrets(options: Mapping[str, Any], where: str) -> None:
    for key, value in options.items():
        if isinstance(value, Mapping):
            _reject_inline_secrets(value, f"{where}.{key}")
        elif _SECRET_LIKE.search(key) and not key.endswith("_env"):
            raise ConfigError(
                f"{where}: '{key}' looks like a secret. Put the secret in an environment "
                f"variable and reference it with '{key}_env' instead."
            )


def _table(data: Mapping[str, Any], key: str, where: str) -> Mapping[str, Any]:
    value = data.get(key, {})
    if not isinstance(value, Mapping):
        raise ConfigError(f"{where} must be a table")
    return value


def _reject_unknown(data: Mapping[str, Any], allowed: set[str], where: str) -> None:
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ConfigError(f"{where}: unknown key(s): {', '.join(unknown)}")


def _positive_int(data: Mapping[str, Any], key: str, default: int) -> int:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ConfigError(f"{key} must be a positive integer")
    return value

# SPDX-License-Identifier: Apache-2.0
"""``[autonomy]`` (ADR-0030, #91): the operating mode a deployment asks for.

Asking for ``supervised`` is one opt-in of three; the loop itself is not in
this change. Configuration validation refuses the later modes, and Mode 1
configurations that break its own rules: more than one execution at a time,
no kill switch, no verification, an unpinned agent version, or Ilmar's own
repository as the target.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from ilmar.config import PORT_NAMES, Autonomy, parse_config, targets_ilmar
from ilmar.domain.errors import ConfigError

BASE = Path("/srv/ilmar")


def supervised(**autonomy: Any) -> dict[str, Any]:
    adapters: dict[str, Any] = {port: {"kind": "fake"} for port in PORT_NAMES}
    adapters["agent_runner"]["options"] = {"expected_version": "2.1.318"}
    adapters["task_provider"]["options"] = {"repository": "someone/ilmar-disposable"}
    return {
        "adapters": adapters,
        "autonomy": {"mode": "supervised", "repository_id": 987654321, **autonomy},
        "budget": {"daily_usd": 2.0, "monthly_usd": 10.0, "reserve_per_execution_usd": 1.0,
                   "provider_cap_attested_usd": 10.0, "kill_switch_file": "/etc/ilmar/KILL"},
        "verification": {"image": "localhost/verify:1", "commands": [
            {"name": "tests", "job": "unit", "argv": ["pytest"], "timeout_seconds": 600}]},
    }  # fmt: skip


def test_without_autonomy_the_mode_is_manual() -> None:
    data = supervised()
    del data["autonomy"]
    assert parse_config(data, base_dir=BASE).autonomy == Autonomy("manual", 60.0, None)


def test_a_complete_supervised_configuration_is_accepted() -> None:
    config = parse_config(supervised(poll_interval_seconds=30), base_dir=BASE)
    assert config.autonomy == Autonomy("supervised", 30.0, 987654321)


def test_the_later_mode_is_refused() -> None:
    with pytest.raises(ConfigError, match="needs a later gate"):
        parse_config(supervised(mode="self-hosting"), base_dir=BASE)


def autonomous() -> dict[str, Any]:
    data = supervised(mode="autonomous")
    data["supervisor"] = {"enabled": True}
    data["secrets"] = {"source": "systemd-credentials"}
    return data


def test_a_complete_autonomous_configuration_is_accepted() -> None:
    config = parse_config(autonomous(), base_dir=BASE)
    assert (config.autonomy.mode, config.supervisor.enabled) == ("autonomous", True)


def _no_required_check(data: dict[str, Any]) -> None:
    data["verification"]["commands"][0]["required"] = False


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda d: d.pop("supervisor"), "enabled = true"),
        (lambda d: d["supervisor"].update(enabled=False), "enabled = true"),
        (lambda d: d["supervisor"].update(rehearsal=True), "not available in mode 'autonomous'"),
        (lambda d: d.pop("secrets"), "systemd-credentials"),
        (lambda d: d["secrets"].update(source="environment"), "systemd-credentials"),
        (_no_required_check, "required"),
    ],
)  # fmt: skip
def test_autonomous_refuses_what_unattended_operation_does_not_allow(
    mutate: Any, message: str
) -> None:
    data = autonomous()
    mutate(data)
    with pytest.raises(ConfigError, match=message):
        parse_config(data, base_dir=BASE)


@pytest.mark.parametrize(
    ("autonomy", "message"),
    [
        ({"mode": "loop"}, "mode must be one of"),
        ({"mode": True}, "mode must be one of"),
        ({"poll_interval_seconds": 0}, "between 1 and 86400"),
        ({"poll_interval_seconds": True}, "between 1 and 86400"),
        ({"poll_interval_seconds": float("inf")}, "between 1 and 86400"),
        ({"restart": True}, "unknown"),
        ({"repository_id": "987654321"}, "positive integer"),
        ({"repository_id": 0}, "positive integer"),
        ({"repository_id": True}, "positive integer"),
    ],
)
def test_bad_autonomy_settings_are_refused(autonomy: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_config(supervised(**autonomy), base_dir=BASE)


def _without_kill_switch(data: dict[str, Any]) -> None:
    del data["budget"]["kill_switch_file"]


def _unpinned(data: dict[str, Any]) -> None:
    data["adapters"]["agent_runner"]["options"] = {"expected_version": "2.1"}


@pytest.mark.parametrize("mode", ["supervised", "autonomous"])
def test_a_copy_of_ilmar_may_run_with_ilmars_own_protected_paths(mode: str) -> None:
    """ADR-0053: the flag only adds protection; Ilmar itself is refused by ID and name."""
    data = supervised() if mode == "supervised" else autonomous()
    data["verification"].update(self_repository=True)
    policy = parse_config(data, base_dir=BASE).verification
    assert policy is not None
    assert "src/ilmar/domain/budget.py" in policy.safety_controls


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda d: d["autonomy"].pop("repository_id"), "repository_id"),
        (lambda d: d["autonomy"].update(repository_id=1441625109), "own repository"),
        (lambda d: d.update(limits={"max_concurrent_executions": 2}),
         "max_concurrent_executions = 1"),
        (lambda d: d.pop("budget"), "kill_switch_file"),
        (_without_kill_switch, "kill_switch_file"),
        (lambda d: d.pop("verification"), "needs \\[verification\\]"),
        (lambda d: d["adapters"]["agent_runner"].pop("options"), "exact x.y.z"),
        (_unpinned, "exact x.y.z"),
        (lambda d: d["adapters"]["source_control"].update(
            options={"repository": "Obtuse8053/Ilmar"}), "own repository"),
    ],
)  # fmt: skip
@pytest.mark.parametrize("mode", ["supervised", "autonomous"])
def test_a_loop_mode_refuses_what_mode_1_does_not_allow(
    mutate: Any, message: str, mode: str
) -> None:
    data = supervised() if mode == "supervised" else autonomous()
    mutate(data)
    with pytest.raises(ConfigError, match=message):
        parse_config(data, base_dir=BASE)


def test_manual_mode_keeps_today_s_rules() -> None:
    """Nothing above is checked in manual mode: ``--once`` is unchanged."""
    data = supervised(mode="manual")
    data["limits"] = {"max_concurrent_executions": 2}
    del data["budget"]
    assert parse_config(data, base_dir=BASE).autonomy.mode == "manual"


# -- Ilmar's own repository (ADR-0054 §4) -----------------------------------------------


def own(mode: str) -> dict[str, Any]:
    data = autonomous() if mode == "autonomous" else supervised(mode=mode)
    data["autonomy"].update(repository_id=1441625109)
    data["verification"].update(self_repository=True)
    for port in ("task_provider", "source_control"):
        data["adapters"][port].setdefault("options", {}).update(repository="Obtuse8053/Ilmar")
    data["adapters"]["task_provider"]["options"].update(task_authors=["alice"])
    return data


@pytest.mark.parametrize("mode", ["manual", "autonomous"])
def test_ilmars_own_repository_is_a_target_with_its_conditions(mode: str) -> None:
    assert targets_ilmar(parse_config(own(mode), base_dir=BASE))


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda d: d["verification"].update(self_repository=False), "self_repository = true"),
        (lambda d: d["adapters"]["task_provider"]["options"].pop("task_authors"), "task_authors"),
        (lambda d: d["adapters"]["task_provider"]["options"].update(task_authors=[]),
         "task_authors"),
        (lambda d: d["autonomy"].update(repository_id=987654321), "name another one"),
        (lambda d: d["adapters"]["source_control"]["options"].update(repository="someone/other"),
         "name another one"),
    ],
)  # fmt: skip
@pytest.mark.parametrize("mode", ["manual", "autonomous"])
def test_ilmars_own_repository_is_refused_without_a_condition(
    mutate: Any, message: str, mode: str
) -> None:
    data = own(mode)
    mutate(data)
    with pytest.raises(ConfigError, match=message):
        parse_config(data, base_dir=BASE)


@pytest.mark.parametrize("by", ["id", "name"])
def test_manual_mode_knows_ilmars_own_repository_by_its_id_or_its_name(by: str) -> None:
    data = own("manual")
    data["verification"].update(self_repository=False)
    if by == "name":
        del data["autonomy"]["repository_id"]
        data["adapters"]["source_control"]["options"]["repository"] = "obtuse8053/ILMAR"
    else:
        for port in ("task_provider", "source_control"):
            del data["adapters"][port]["options"]["repository"]
    with pytest.raises(ConfigError, match="self_repository = true"):
        parse_config(data, base_dir=BASE)


def test_supervised_mode_never_targets_ilmars_own_repository() -> None:
    with pytest.raises(ConfigError, match='"supervised" refuses Ilmar'):
        parse_config(own("supervised"), base_dir=BASE)

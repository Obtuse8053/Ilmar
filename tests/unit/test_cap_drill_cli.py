# SPDX-License-Identifier: Apache-2.0
"""Regression: every Ilmar command the cap drills run is one Ilmar accepts.

Run 46176906328 (the second cap test) stopped at its first Ilmar command,
``ilmar config validate --check-environment --config FILE``: ``config
validate`` takes the file as its argument, and argparse refused ``--config``.
The unit tests faked the subprocess and accepted any argument list, so nothing
checked the commands against Ilmar's own parser. The record also showed
``"stop": null`` although Ilmar never ran.

These tests check each command the drills build against the real parser, run
the commands that work offline against the real drill configuration, and check
that a stopped coordinator step leaves a stop reason in the record.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy

import cap_drill
import cap_drill_refusal as ref
from unit.test_cap_drill import INPUTS as DRILL_INPUTS
from unit.test_cap_drill import KEY, SECRETS, TOKEN, parse_ilmar
from unit.test_cap_drill import FakeGitHub as Hub
from unit.test_cap_drill_refusal import INPUTS, Model, classify, router

ROOT = Path(__file__).resolve().parents[2]
CONFIG = Path("/tmp/drill/ilmar.cap-drill.toml")


@pytest.mark.parametrize("command", cap_drill.ILMAR_COMMANDS)
def test_ilmar_accepts_every_command_with_the_configuration_where_it_reads_it(
    command: tuple[str, ...],
) -> None:
    args = parse_ilmar(cap_drill.ilmar_argv(CONFIG, *command))
    assert args.command == command[0]
    read = args.path if command[0] == "config" else args.config
    assert read == str(CONFIG)


def test_the_failing_form_is_the_one_ilmar_refuses() -> None:
    with pytest.raises(AssertionError, match="does not accept"):
        parse_ilmar(["config", "validate", "--check-environment", "--config", str(CONFIG)])


def test_only_the_drills_own_commands_are_built() -> None:
    with pytest.raises(cap_drill.DrillError, match="not one of"):
        cap_drill.ilmar_argv(CONFIG, "run", "--loop")


def test_through_ilmar_runs_only_commands_ilmar_accepts(tmp_path: Path) -> None:
    """Every command the coordinator step sends, in the order it sends them."""
    sent: list[list[str]] = []
    log: list[dict[str, Any]] = []

    def run(argv: list[str], **kwargs: Any) -> Any:
        if argv[0] == "podman":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        assert argv[:3] == [sys.executable, "-m", "ilmar"]
        parse_ilmar(argv[3:])
        sent.append(argv[3:])
        command = argv[3]
        if command == "run" and not log:
            log.extend([{"type": "execution.created"}, {"type": "budget.reserved"},
                        {"type": "execution.transitioned", "reason": "provider-refused"},
                        {"type": "instance.suspended", "reason": "provider-cap"}])  # fmt: skip
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        if command in ("run", "budget"):
            return SimpleNamespace(returncode=78, stdout="suspended: provider-cap", stderr="")
        if command == "events":
            return SimpleNamespace(returncode=0, stdout="\n".join(json.dumps(e) for e in log),
                                   stderr="")  # fmt: skip
        return SimpleNamespace(returncode=0, stdout="OK", stderr="")

    hub = Hub()
    env = {cap_drill.KEY_ENV: KEY, cap_drill.GITHUB_ENV: TOKEN, "PATH": "/usr/bin"}
    out = cap_drill.through_ilmar(
        run=run, http=hub, env=env, inputs=DRILL_INPUTS | {"issue": "7"},
        state={"preflight": {"limit_cents": "10"}}, work=tmp_path, refused=True,
    )  # fmt: skip
    assert out["failed_checks"] == []
    config = str(tmp_path / "ilmar.cap-drill.toml")
    assert sent == [
        ["config", "validate", config, "--check-environment"],
        ["run", "--once", "--config", config],
        ["events", "--config", config],
        ["budget", "--config", config],
        ["run", "--once", "--config", config],
        ["events", "--config", config],
    ]


# -- the real CLI, offline: what the drills' configurations and commands do ------------------


def drill_config(tmp_path: Path, limit: Decimal, reserve: Decimal) -> Path:
    path = tmp_path / "ilmar.cap-drill.toml"
    path.write_text(cap_drill.drill_config(
        cap_drill.GATE1_CONFIG.read_text(), state_dir=tmp_path / "state", repository_id=4242,
        model=cap_drill.DEFAULT_MODEL, limit_cents=limit, reserve_cents=reserve,
    ))  # fmt: skip
    return path


PACKAGES = Path(sqlalchemy.__file__).parents[1]


def ilmar(config: Path, *command: str, **extra: str) -> subprocess.CompletedProcess[str]:
    """``python -m ilmar`` as the workflow runs it: the checkout's ``src/`` and the store's
    packages (ADR-0057) on the path, no installed Ilmar."""
    env = {"PATH": os.environ.get("PATH", "/usr/bin"), "HOME": str(config.parent),
           "PYTHONPATH": f"{ROOT / 'src'}:{PACKAGES}", **extra}  # fmt: skip
    return subprocess.run([sys.executable, "-S", "-m", "ilmar",  # noqa: S603
                           *cap_drill.ilmar_argv(config, *command)],
                          capture_output=True, text=True, env=env, check=False,
                          cwd=config.parent, timeout=120)  # fmt: skip


DRILLS = {
    # the drill -> Ilmar's budget and reservation for it, in cents
    "the first drill": (Decimal(100), Decimal(DRILL_INPUTS["ilmar_reserve_cents"])),
    "the refusal test": (ref.ILMAR_BUDGET_CENTS, ref.ILMAR_BUDGET_CENTS),
}


@pytest.mark.parametrize(("limit", "reserve"), DRILLS.values(), ids=list(DRILLS))
def test_the_real_cli_validates_the_drill_configuration(
    tmp_path: Path, limit: Decimal, reserve: Decimal
) -> None:
    config = drill_config(tmp_path, limit, reserve)
    secrets = {cap_drill.KEY_ENV: "set", cap_drill.GITHUB_ENV: "set"}
    done = ilmar(config, "config", "validate", "--check-environment", **secrets)
    assert done.returncode == 0, done.stderr
    assert f"{config}: OK" in done.stdout
    assert f"secret {cap_drill.KEY_ENV}: set" in done.stdout
    missing = ilmar(config, "config", "validate", "--check-environment")
    assert missing.returncode == 1  # without the secrets the step stops before any label


def test_the_real_cli_reads_budget_and_events_of_a_fresh_drill(tmp_path: Path) -> None:
    config = drill_config(tmp_path, ref.ILMAR_BUDGET_CENTS, ref.ILMAR_BUDGET_CENTS)
    budget = ilmar(config, "budget")
    assert budget.returncode == 0, budget.stderr
    assert "nothing has been charged" in budget.stdout
    events = ilmar(config, "events")
    # No store before the first pass: 3, which the drill reports (it reads events only after).
    assert events.returncode == 3
    assert "unrecognized arguments" not in events.stderr + budget.stderr


# -- a stopped coordinator step leaves its reason in the record ------------------------------


def refusing_validation(argv: list[str], **kwargs: Any) -> Any:
    if argv[0] == "podman":
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    parse_ilmar(argv[3:])
    if argv[3] == "config":
        return SimpleNamespace(returncode=1, stdout="", stderr="error: not set: CAP_DRILL_KEY")
    raise AssertionError(f"Ilmar ran after its configuration was refused: {argv}")


def test_a_refused_configuration_is_the_refusal_tests_stop(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"marked": "https://github.com/Obtuse8053/Ilmar/actions/runs/10",
                                 "precheck": {}}))  # fmt: skip
    hub = Hub()
    env = INPUTS | SECRETS | {"GITHUB_RUN_ID": "10", "PATH": "/usr/bin"}
    code = ref.main(["through-ilmar", "--state", str(state)], environ=env,
                    http=router(Model(), hub), run=refusing_validation,
                    classify=classify)  # fmt: skip
    assert code == 1
    saved = json.loads(state.read_text())
    assert saved["stop"]["result"] == "inconclusive"
    assert "Ilmar's coordinator stopped" in saved["stop"]["message"]
    assert "configuration is invalid" in saved["stop"]["message"]
    assert KEY not in json.dumps(saved)
    assert not [c for c in hub.calls if c[0] == "POST" and c[1].endswith("/labels")]
    record = ref.record(saved, ref.read_inputs(env), env)
    assert record["result"] == "inconclusive"
    assert record["stop"]
    # later stages refuse, as for any stop
    assert ref.main(["through-ilmar", "--state", str(state)], environ=env,
                    http=router(Model(), Hub()), run=refusing_validation,
                    classify=classify) == 1  # fmt: skip


def test_a_refused_configuration_is_the_first_drills_stop(tmp_path: Path) -> None:
    state = {"exhaust": {"end": "spend-limit-refused"}, "preflight": {"limit_cents": "100"}}
    secrets = list(SECRETS.values())
    with pytest.raises(cap_drill.DrillError, match="configuration is invalid") as raised:
        cap_drill.through_ilmar(run=refusing_validation, http=Hub(),
                                env={cap_drill.KEY_ENV: KEY, cap_drill.GITHUB_ENV: TOKEN},
                                inputs=DRILL_INPUTS | {"issue": "7"}, state=state,
                                work=tmp_path)  # fmt: skip
    cap_drill.record_stop(state, "Ilmar's coordinator", raised.value, secrets)
    first = dict(state["stop"])
    cap_drill.record_stop(state, "later", cap_drill.DrillError("other"), secrets)
    assert state["stop"] == first  # an existing stop is kept
    assert first["result"] == "inconclusive"

# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from pathlib import Path

import pytest

from ilmar import __version__
from ilmar.cli import main

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])
    assert exit_info.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_validate_example_configuration(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["config", "validate", str(REPO_ROOT / "ilmar.example.toml")]) == 0
    out = capsys.readouterr().out
    assert "OK" in out
    assert "task_provider: github" in out


def test_validate_reports_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "ilmar.toml"
    path.write_text('[adapters.task_provider]\nkind = "github"\n')
    assert main(["config", "validate", str(path)]) == 1
    assert "missing" in capsys.readouterr().err


def test_no_command_prints_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 2
    assert "usage" in capsys.readouterr().out


def test_validate_shows_target_sandbox_and_secret_names_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_VISIBLE-IF-LEAKED")
    assert main(["config", "validate", str(REPO_ROOT / "ilmar.example.toml")]) == 0
    out = capsys.readouterr().out
    assert "target: github:your-account/your-project (main)" in out
    assert "network allowlist (api.anthropic.com)" in out
    assert "secrets read from the environment: ANTHROPIC_API_KEY, GITHUB_TOKEN" in out
    assert "ghp_VISIBLE-IF-LEAKED" not in out


def test_check_environment_reports_missing_secrets_without_values(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_VISIBLE-IF-LEAKED")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    path = str(REPO_ROOT / "ilmar.example.toml")
    assert main(["config", "validate", "--check-environment", path]) == 1
    captured = capsys.readouterr()
    assert "secret GITHUB_TOKEN: set" in captured.out
    assert "secret ANTHROPIC_API_KEY: missing" in captured.out
    assert "not set: ANTHROPIC_API_KEY" in captured.err
    assert "ghp_VISIBLE-IF-LEAKED" not in captured.out + captured.err
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-x")
    assert main(["config", "validate", "--check-environment", path]) == 0


def test_validate_runs_the_adapter_checks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = (REPO_ROOT / "ilmar.example.toml").read_text()
    path = tmp_path / "ilmar.toml"
    path.write_text(text.replace('kind = "podman"', 'kind = "docker"'))
    assert main(["config", "validate", str(path)]) == 1
    assert "kind 'docker' is not known" in capsys.readouterr().err


def test_validate_requires_a_verification_policy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = (REPO_ROOT / "ilmar.example.toml").read_text()
    path = tmp_path / "ilmar.toml"
    path.write_text(text.split("[verification]")[0])
    assert main(["config", "validate", str(path)]) == 1
    assert "[verification] is required" in capsys.readouterr().err


def test_run_needs_an_explicit_configuration(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as info:
        main(["run", "--once"])
    assert info.value.code == 2  # argparse usage error, before anything happens
    capsys.readouterr()


def test_run_needs_once_or_loop(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """#11d, #91: without --once or --loop nothing is read or started."""
    missing = tmp_path / "never-read.toml"
    assert main(["run", "--config", str(missing)]) == 3
    error = capsys.readouterr().err
    assert "--once" in error
    assert "--loop" in error
    assert not missing.exists()


def test_once_and_loop_exclude_each_other(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        main(["run", "--once", "--loop", "--config", str(tmp_path / "x.toml")])


def test_run_with_an_invalid_configuration_exits_3(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "ilmar.toml"
    path.write_text("[adapters.task_provider]\nkind = 'github'\n")
    path.chmod(0o600)
    assert main(["run", "--once", "--config", str(path)]) == 3
    assert "error" in capsys.readouterr().err


def runnable_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The example configuration with stand-in executables and local paths."""
    import stat

    tools = tmp_path / "bin"
    tools.mkdir()
    for name in ("podman", "git"):
        (tools / name).write_text("#!/bin/sh\nexit 99\n")
        (tools / name).chmod(stat.S_IRWXU)
    text = (REPO_ROOT / "ilmar.example.toml").read_text()
    text = text.replace('state_dir = ".ilmar"', f'state_dir = "{tmp_path / "state"}"')
    text = text.replace(
        "options = { proxy_image", f'options = {{ podman = "{tools / "podman"}", proxy_image', 1
    )
    text = text.replace(
        'base_branch = "main", token_env',
        f'base_branch = "main", git = "{tools / "git"}", token_env',
        1,
    )
    text = text.replace('path = ".ilmar/executions.sqlite3"', f'path = "{tmp_path / "db.sqlite3"}"')
    config = tmp_path / "ilmar.toml"
    config.write_text(text)
    config.chmod(0o600)
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_test-token-x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key-y")
    (tmp_path / "state").mkdir()
    return config


def test_run_on_a_locked_instance_exits_3_and_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ilmar.core.layout import WorkspaceLayout
    from ilmar.core.ownership import InstanceLock

    config = runnable_config(tmp_path, monkeypatch)
    held = InstanceLock.acquire(WorkspaceLayout.under((tmp_path / "state").resolve()))
    try:
        assert main(["run", "--once", "--config", str(config)]) == 3
        assert "another coordinator" in capsys.readouterr().err
    finally:
        held.release()


def test_run_reports_an_unexpected_error_as_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ilmar.core.coordinator import Coordinator

    config = runnable_config(tmp_path, monkeypatch)

    def broken(self: Coordinator) -> None:
        raise RuntimeError("a bug")

    monkeypatch.setattr(Coordinator, "run_once", broken)
    assert main(["run", "--once", "--config", str(config)]) == 2
    assert "unexpected RuntimeError" in capsys.readouterr().err


def test_run_prints_each_stable_reason_code_beside_its_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#17: the status output carries the stable code; the readable detail stays."""
    from ilmar.core.coordinator import Coordinator, ExitCode, PassReport
    from ilmar.core.worker import Outcome, WorkerResult

    config = runnable_config(tmp_path, monkeypatch)
    result = WorkerResult("e1", Outcome.FAILED, "OwnershipConflictError: foreign labels",
                          code="resource-ownership-conflict")  # fmt: skip

    def one_pass(self: Coordinator) -> PassReport:
        return PassReport(ExitCode.FAILURE, result.line(), (result,))

    monkeypatch.setattr(Coordinator, "run_once", one_pass)
    assert main(["run", "--once", "--config", str(config)]) == 1
    printed = capsys.readouterr().out
    assert "e1: failed [resource-ownership-conflict] OwnershipConflictError: foreign" in printed


# A mistyped command in these seven commands exits 3 (documented), not argparse's 2.
USAGE_ERROR_ARGV: list[list[str]] = [
    ["suspend"],  # missing --config
    ["suspend", "--config", "ilmar.toml", "--bogus"],  # unknown option
    ["resume"],
    ["resume", "--config", "ilmar.toml", "--bogus"],
    ["budget"],
    ["budget", "--config", "ilmar.toml", "--bogus"],
    ["blocked"],  # missing action
    ["blocked", "list", "--bogus"],
    ["gate"],  # missing gate command
    ["gate", "show", "--bogus"],
    ["project"],  # missing project command
    ["project", "show", "--bogus"],
    ["quarantine"],  # missing action
    ["quarantine", "list", "--bogus"],
]


@pytest.mark.parametrize("argv", USAGE_ERROR_ARGV, ids=" ".join)
def test_usage_error_in_a_documented_command_exits_3(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(argv) == 3
    assert "usage" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv", [["suspend", "--help"], ["blocked", "--help"], ["--help"]], ids=" ".join
)
def test_help_still_exits_0(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(argv)
    assert exit_info.value.code == 0
    assert "usage" in capsys.readouterr().out


def test_run_usage_error_still_exits_2(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["run"])  # missing --config: argparse's usage exit stays 2
    assert exit_info.value.code == 2
    capsys.readouterr()


def test_config_usage_error_still_exits_2(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["config"])  # missing subcommand: argparse's usage exit stays 2
    assert exit_info.value.code == 2
    capsys.readouterr()


def test_unknown_command_still_exits_2(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["frobnicate"])
    assert exit_info.value.code == 2
    capsys.readouterr()


def test_no_command_still_exits_2(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 2
    capsys.readouterr()

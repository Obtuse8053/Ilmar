# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from pathlib import Path

import pytest

from ilmar.cli import main

REPO_ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = REPO_ROOT / "ilmar.example.toml"

BUDGET = """
[budget]
daily_usd = 12.5
monthly_usd = 24
reserve_per_execution_usd = 2.25
provider_cap_attested_usd = 10
kill_switch_file = "KILL"
"""


def _write(tmp_path: Path, extra: str) -> str:
    path = tmp_path / "ilmar.toml"
    path.write_text(EXAMPLE.read_text(encoding="utf-8") + extra, encoding="utf-8")
    return str(path)


def test_validate_shows_mode_and_budget_limits(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path, BUDGET)
    assert main(["config", "validate", path]) == 0
    lines = capsys.readouterr().out.splitlines()
    verification = next(i for i, line in enumerate(lines) if line.startswith("  verification:"))
    assert lines[verification + 1] == "  mode: manual"
    assert lines[verification + 2] == (
        "  budget: 12.5 USD a day, 24 USD a month, 2.25 USD reserved per attempt"
    )


def test_validate_shows_the_configured_mode(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Mode 1 refuses Ilmar's own repository as its target, so retarget the example.
    text = EXAMPLE.read_text(encoding="utf-8").replace("Obtuse8053/Ilmar", "Obtuse8053/disposable")
    text = text.replace(
        'api_key_env = "ANTHROPIC_API_KEY" }',
        'api_key_env = "ANTHROPIC_API_KEY", expected_version = "1.2.3" }',
    )
    text += '\n[autonomy]\nmode = "supervised"\nrepository_id = 987654321\n' + BUDGET
    path = tmp_path / "ilmar.toml"
    path.write_text(text, encoding="utf-8")
    assert main(["config", "validate", str(path)]) == 0
    out = capsys.readouterr().out
    assert "  mode: supervised\n" in out
    assert "  budget: 12.5 USD a day, 24 USD a month, 2.25 USD reserved per attempt" in out


def test_validate_without_a_budget_says_none(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path, "")
    assert main(["config", "validate", path]) == 0
    out = capsys.readouterr().out
    assert "  budget: none\n" in out
    assert "  mode: manual\n" in out
    assert "USD a day" not in out

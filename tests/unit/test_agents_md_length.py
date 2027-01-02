# SPDX-License-Identifier: Apache-2.0
"""``AGENTS.md`` stays short: details belong in ``docs/``."""

from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
AGENTS_MD = REPO_ROOT / "AGENTS.md"
MAX_LINES = 250


def check_length(path: Path, max_lines: int = MAX_LINES) -> None:
    """Fail when the file at ``path`` has more than ``max_lines`` lines."""
    count = len(path.read_text(encoding="utf-8").splitlines())
    if count > max_lines:
        pytest.fail(
            f"{path.name} has {count} lines, more than the limit of {max_lines}. "
            "Keep it short: move details into docs/ and link to them."
        )


def test_agents_md_has_at_most_250_lines() -> None:
    check_length(AGENTS_MD)


def test_the_check_rejects_a_file_over_the_limit(tmp_path: Path) -> None:
    long_file = tmp_path / "AGENTS.md"
    long_file.write_text("line\n" * (MAX_LINES + 1), encoding="utf-8")
    with pytest.raises(pytest.fail.Exception, match="move details into docs/"):
        check_length(long_file)


def test_the_check_accepts_a_file_at_the_limit(tmp_path: Path) -> None:
    exact = tmp_path / "AGENTS.md"
    exact.write_text("line\n" * MAX_LINES, encoding="utf-8")
    check_length(exact)

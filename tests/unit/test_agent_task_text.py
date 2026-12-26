# SPDX-License-Identifier: Apache-2.0
"""What the agent is told, and how its summary reaches the change request."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_support import REPO, make_setup, task
from ilmar.core.worker import Outcome, instructions
from ilmar.domain.agent import AgentOutcome


def test_the_instructions_carry_the_rules_and_the_task() -> None:
    wanted = task("1")
    text = instructions(wanted)
    assert "Do not commit, push or open a pull request" in text
    assert "Do not change CI configuration" in text
    assert text.endswith(f"Task: {wanted.title}\n\n{wanted.description}")


def described(tmp_path: Path, summary: str) -> str:
    """The change request text after one published task with this agent summary."""
    setup = make_setup(tmp_path)
    setup.agent.plan = [(AgentOutcome.COMPLETED, {"src/app.py": "print('fixed')\n"})]
    setup.agent.summary = summary
    report = setup.coordinator().run_once()
    assert [r.outcome for r in report.results] == [Outcome.PUBLISHED]
    execution = setup.store.get("e1")
    assert execution is not None
    return setup.scm.change_request_text(REPO, execution.branch or "")[1]


@pytest.mark.parametrize("length", [1500, 2000])
def test_a_summary_within_the_limit_is_shown_whole(tmp_path: Path, length: int) -> None:
    summary = "a" * (length - 4) + " end"
    text = described(tmp_path, summary)
    assert summary in text
    assert "\u2026" not in text


def test_a_longer_summary_is_cut_and_says_so(tmp_path: Path) -> None:
    text = described(tmp_path, "a" * 2500)
    assert "a" * 1999 + "\u2026" in text
    assert "a" * 2000 not in text

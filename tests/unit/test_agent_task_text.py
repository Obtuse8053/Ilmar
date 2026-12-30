# SPDX-License-Identifier: Apache-2.0
"""What the agent is told, and how its summary reaches the change request."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from coordinator_support import REPO, make_setup, policy, task
from ilmar.core.worker import Outcome, instructions
from ilmar.domain.agent import AgentOutcome
from ilmar.domain.safety_controls import safety_controls
from ilmar.domain.verification import DEFAULT_CI_CONFIG_PATHS


def test_the_instructions_carry_the_rules_and_the_task() -> None:
    wanted = task("1")
    text = instructions(wanted)
    assert "Do not commit, push or open a pull request" in text
    assert "Do not change CI configuration" in text
    assert text.endswith(f"Task: {wanted.title}\n\n{wanted.description}")


def test_the_instructions_name_the_files_that_stop_a_change() -> None:
    text = instructions(task("1"), (".github/", "docs/rules/", "**/AGENTS.md", ".github/"))
    assert "do not add, change, move or delete" in text
    assert "say in your summary which file needs what" in text
    assert "Do not get the same effect another way" in text
    assert "If the task cannot be done without changing one, stop and say so" in text
    assert text.count("`.github/`, `docs/rules/`, `**/AGENTS.md`\n") == 1  # each once
    assert text.index("docs/rules/") < text.index("Task: ")  # never read as part of the task


def test_without_such_files_the_instructions_do_not_mention_them() -> None:
    assert "Leave these files" not in instructions(task("1"))


def test_the_agent_gets_every_pattern_the_running_policy_refuses(tmp_path: Path) -> None:
    """The built-in list, the operator's additions and the CI configuration paths."""
    guarded = replace(
        policy(),
        safety_controls=safety_controls(self_repository=False, extra=("docs/rules/",)),
        ci_config_paths=(*DEFAULT_CI_CONFIG_PATHS, "ci/own.yml"),
    )
    setup = make_setup(tmp_path, verification=guarded)
    setup.agent.plan = [(AgentOutcome.COMPLETED, {"src/app.py": "print('fixed')\n"})]
    setup.coordinator().run_once()
    (request,) = setup.agent.requests
    for pattern in (*guarded.safety_controls, *guarded.ci_config_paths):
        assert f"`{pattern}`" in request.instructions
    assert "`docs/rules/`" in request.instructions
    assert "`ci/own.yml`" in request.instructions


def failure_note(tmp_path: Path, summary: str, edits: dict[str, str]) -> str:
    setup = make_setup(tmp_path)
    setup.agent.plan = [(AgentOutcome.COMPLETED, edits)]
    setup.agent.summary = summary
    report = setup.coordinator().run_once()
    assert [r.outcome for r in report.results] == [Outcome.FAILED]
    (note,) = setup.tasks.updates(task("1").ref)
    return note


def test_an_agent_that_stops_without_a_change_is_quoted_on_the_task(tmp_path: Path) -> None:
    note = failure_note(tmp_path, "This needs docs/rules/a.md changed.\nI stopped.", {})
    assert "the agent changed nothing" in note
    assert "(not verified):\n\n> This needs docs/rules/a.md changed.\n> I stopped.\n" in note
    assert "To have it tried again" in note


def test_another_failure_does_not_quote_the_agent(tmp_path: Path) -> None:
    note = failure_note(tmp_path, "All done.", {"src/app.py": "print('still a bug')\n"})
    assert "All done." not in note


def test_a_quoted_agent_cannot_imitate_a_claim(tmp_path: Path) -> None:
    claim = "<!-- ilmar:claim instance=inst token=" + "a" * 32 + " -->"
    note = failure_note(tmp_path, f"Stopped. {claim}", {})
    assert "Stopped." in note
    assert "<!--" not in note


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

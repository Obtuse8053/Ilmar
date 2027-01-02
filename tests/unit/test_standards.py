# SPDX-License-Identifier: Apache-2.0
"""The standards the agent gets with every task (ADR-0055)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from coordinator_support import make_setup, policy, task
from ilmar.core.standards import GENERAL, LANGUAGES, standards
from ilmar.core.worker import instructions
from ilmar.domain.agent import AgentOutcome
from ilmar.domain.recipes import RECIPES, Recipe
from ilmar.domain.verification import VerificationCommand

FOLDER = Path(__file__).resolve().parents[2] / "src" / "ilmar" / "standards"
PYTEST = VerificationCommand("tests", ("pytest",), 60.0)
CARGO = VerificationCommand("tests", ("/usr/local/bin/cargo", "test"), 60.0)


def test_every_repository_gets_the_general_part() -> None:
    general = (FOLDER / GENERAL).read_text(encoding="utf-8").strip()
    assert standards() == standards([PYTEST]) == general
    for heading in ("## Design and decisions", "## Code", "## Tests", "## Sources"):
        assert heading in general


def test_a_language_adds_its_part_once() -> None:
    text = standards([PYTEST, CARGO, CARGO])
    assert text.startswith(standards())
    assert text.count("## Rust") == 1
    assert "## Rust" not in standards([PYTEST])


@pytest.mark.parametrize("recipe", RECIPES, ids=lambda recipe: recipe.name)
def test_every_recipe_has_a_part(recipe: Recipe) -> None:
    assert recipe.tool in LANGUAGES


def test_every_file_is_used_and_the_text_stays_short() -> None:
    """The limit of ADR-0055 §2 holds for the general part with any one language."""
    # Ruff writes its cache beside python/ruff.toml, which is a config file; that is not a standard.
    files = {
        path.relative_to(FOLDER).as_posix()
        for path in FOLDER.rglob("*")
        if path.is_file() and ".ruff_cache" not in path.relative_to(FOLDER).parts
    }
    assert files == {
        GENERAL,
        "rules.toml",
        "python/ruff.toml",
        "rust/clippy.toml",
        *LANGUAGES.values(),
    }
    for tool in LANGUAGES:
        assert len(standards([VerificationCommand("check", (tool,), 60.0)])) < 4000


def test_the_standards_stand_between_the_rules_and_the_task() -> None:
    wanted = task("1")
    text = instructions(wanted, (".github/",), "# Standards\n\nBe clear.")
    assert text.index("`.github/`") < text.index("# Standards") < text.index("Task: ")
    assert text.endswith(f"Be clear.\n\nTask: {wanted.title}\n\n{wanted.description}")
    assert "\n\n\n" not in instructions(wanted)


def test_a_run_passes_the_standards_of_its_checks_to_the_agent(tmp_path: Path) -> None:
    guarded = replace(policy(), commands=(*policy().commands, replace(CARGO, name="cargo")))
    setup = make_setup(tmp_path, verification=guarded)
    setup.agent.plan = [(AgentOutcome.COMPLETED, {"src/app.py": "print('fixed')\n"})]
    setup.coordinator().run_once()
    (request,) = setup.agent.requests
    assert standards(guarded.commands) in request.instructions
    assert "## Rust" in request.instructions

# SPDX-License-Identifier: Apache-2.0
"""Every rule says what it becomes in each language (ADR-0056 §5)."""

from __future__ import annotations

import tomllib
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

FOLDER = Path(__file__).resolve().parents[2] / "src" / "ilmar" / "standards"
KINDS = ("rules", "instruction", "reason")
ALLOWED = {*KINDS, "limits"}


def normalise(text: str) -> str:
    return " ".join(text.split())


def load(path: Path) -> dict[str, Any]:
    with path.open("rb") as file:
        loaded: dict[str, Any] = tomllib.load(file)
    return loaded


def check_entries(
    rules: Mapping[str, Any], folders: set[str], general: str, texts: Mapping[str, str]
) -> list[str]:
    """Problems with the purpose and the languages of each entry, and with each language's cell."""
    problems: list[str] = []
    for name, entry in rules.items():
        if not isinstance(entry.get("purpose"), str) or not entry["purpose"].strip():
            problems.append(f"{name}: no purpose")
        languages = {key for key in entry if key != "purpose"}
        if languages != folders:
            problems.append(f"{name}: languages {sorted(languages)} are not {sorted(folders)}")
        for language in languages & folders:
            problems.extend(check_cell(name, language, entry[language], general, texts[language]))
    return problems


def check_cell(name: str, language: str, cell: Any, general: str, text: str) -> list[str]:
    where = f"{name}/{language}"
    if not isinstance(cell, Mapping):
        return [f"{where}: not a table"]
    problems = [f"{where}: unknown key {key}" for key in cell if key not in ALLOWED]
    kinds = [kind for kind in KINDS if kind in cell]
    if len(kinds) != 1:
        problems.append(f"{where}: needs exactly one of rules, instruction, reason, has {kinds}")
    for kind in kinds:
        if not cell[kind]:
            problems.append(f"{where}: {kind} is empty")
    if cell.get("instruction"):
        wanted = normalise(cell["instruction"])
        if wanted not in normalise(general) and wanted not in normalise(text):
            problems.append(f"{where}: instruction is not in general.md or in the language's file")
    return problems


def python_rules(rules: Mapping[str, Any]) -> list[str]:
    return [rule for entry in rules.values() for rule in entry.get("python", {}).get("rules", [])]


def check_select(rules: Mapping[str, Any], select: list[str]) -> list[str]:
    listed = python_rules(rules)
    problems = [f"{rule} is in two entries" for rule, count in Counter(listed).items() if count > 1]
    if Counter(select) != Counter(listed):
        problems.append(f"select {sorted(select)} is not the rules {sorted(listed)}")
    return problems


def check_limits(rules: Mapping[str, Any], ruff: Mapping[str, Any]) -> list[str]:
    limits: dict[str, object] = {}
    problems: list[str] = []
    for entry in rules.values():
        for key, value in entry.get("python", {}).get("limits", {}).items():
            if key in limits and limits[key] != value:
                problems.append(f"{key} is given two values")
            limits[key] = value
    lint = ruff.get("lint", {})
    expected = {
        "line-length": ruff.get("line-length"),
        "max-complexity": lint.get("mccabe", {}).get("max-complexity"),
        "max-statements": lint.get("pylint", {}).get("max-statements"),
        "ban-relative-imports": lint.get("flake8-tidy-imports", {}).get("ban-relative-imports"),
    }
    if limits != expected:
        problems.append(f"limits {limits} are not the ruff settings {expected}")
    return problems


def folders() -> set[str]:
    return {path.name for path in FOLDER.iterdir() if path.is_dir() and path.name[:1] != "_"}


def sources() -> tuple[str, dict[str, str]]:
    general = (FOLDER / "general.md").read_text(encoding="utf-8")
    texts = {
        name: (FOLDER / name / "instructions.md").read_text(encoding="utf-8") for name in folders()
    }
    return general, texts


def test_every_rule_has_a_purpose_and_every_language_folder_is_named() -> None:
    general, texts = sources()
    rules = load(FOLDER / "rules.toml")
    assert check_entries(rules, folders(), general, texts) == []


def test_every_language_has_exactly_one_of_rules_instruction_or_reason() -> None:
    general, texts = sources()
    rules = load(FOLDER / "rules.toml")
    assert not [p for p in check_entries(rules, folders(), general, texts) if "needs exactly" in p]


def test_ruff_selects_exactly_the_python_rules_once() -> None:
    rules = load(FOLDER / "rules.toml")
    ruff = load(FOLDER / "python" / "ruff.toml")
    assert check_select(rules, ruff["lint"]["select"]) == []


def test_python_limits_are_the_ruff_settings() -> None:
    rules = load(FOLDER / "rules.toml")
    ruff = load(FOLDER / "python" / "ruff.toml")
    assert check_limits(rules, ruff) == []


BROKEN_CELLS: list[tuple[str, dict[str, Any], str]] = [
    ("no rules, instruction or reason", {}, "needs exactly one"),
    ("two of them", {"rules": ["E"], "reason": "x"}, "needs exactly one"),
    ("empty rules", {"rules": []}, "rules is empty"),
    ("empty reason", {"reason": ""}, "reason is empty"),
    ("instruction not in the standards", {"instruction": "Never do this."}, "not in general.md"),
]


@pytest.mark.parametrize(
    ("case", "cell", "expected"), BROKEN_CELLS, ids=[c[0] for c in BROKEN_CELLS]
)
def test_a_broken_cell_is_reported(case: str, cell: dict[str, Any], expected: str) -> None:
    problems = check_cell("rule", "python", cell, "General text.", "## Python\n\nText.")
    assert any(expected in problem for problem in problems), case


def test_a_missing_language_or_purpose_is_reported() -> None:
    rules = {"rule": {"python": {"rules": ["E"]}}}
    problems = check_entries(rules, {"python", "rust"}, "", {"python": "", "rust": ""})
    assert "rule: no purpose" in problems
    assert any("languages ['python'] are not" in problem for problem in problems)


def test_a_rule_in_two_entries_or_missing_from_select_is_reported() -> None:
    rules = {"a": {"python": {"rules": ["E", "W"]}}, "b": {"python": {"rules": ["E"]}}}
    problems = check_select(rules, ["E", "W", "F"])
    assert "E is in two entries" in problems
    assert any("is not the rules" in problem for problem in problems)


def test_a_limit_that_differs_from_ruff_is_reported() -> None:
    rules = {"layout": {"python": {"rules": ["E"], "limits": {"line-length": 120}}}}
    ruff = {"line-length": 100}
    problems = check_limits(rules, ruff)
    assert len(problems) == 1
    assert problems[0].startswith("limits {'line-length': 120}")

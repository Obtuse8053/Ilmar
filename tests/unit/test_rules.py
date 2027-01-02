# SPDX-License-Identifier: Apache-2.0
"""Each rule says what it becomes in each language (ADR-0056 §5)."""

from __future__ import annotations

import tomllib
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ilmar.domain import recipes
from ilmar.domain.verification import STANDARDS_CHECK

FOLDER = Path(__file__).resolve().parents[2] / "src" / "ilmar" / "standards"
KINDS = ("rules", "instruction", "reason")
PYTHON = "python"
RUST = "rust"

Rules = dict[str, Any]
Ruff = dict[str, Any]
Data = tuple[Rules, Ruff, set[str], str, dict[str, str]]


def normal(text: str) -> str:
    """The text with every run of white space as one space."""
    return " ".join(text.split())


def is_empty(value: Any) -> bool:
    items = [value] if isinstance(value, str) else list(value)
    return not any(str(item).strip() for item in items)


def language_problems(
    rule: str, language: str, table: dict[str, Any], general: str, part: str
) -> list[str]:
    kinds = [kind for kind in KINDS if kind in table]
    if len(kinds) != 1:
        return [f"{rule}/{language}: needs exactly one of {', '.join(KINDS)}, has {kinds}"]
    kind = kinds[0]
    if is_empty(table[kind]):
        return [f"{rule}/{language}: {kind} is empty"]
    if kind == "instruction":
        text = normal(table[kind])
        if text not in general and text not in part:
            return [f"{rule}/{language}: instruction stands in neither general.md nor its part"]
    return []


def entry_problems(
    rule: str, entry: dict[str, Any], folders: set[str], general: str, parts: dict[str, str]
) -> list[str]:
    found: list[str] = []
    if not str(entry.get("purpose", "")).strip():
        found.append(f"{rule}: no purpose")
    languages = set(entry) - {"purpose"}
    if languages != folders:
        found.append(f"{rule}: languages {sorted(languages)} are not the folders {sorted(folders)}")
    for language in sorted(languages & folders):
        found += language_problems(rule, language, entry[language], general, parts[language])
    return found


def python_parts(rules: Rules) -> tuple[Counter[str], list[tuple[str, Any]]]:
    """The Python rules of all entries, and their limits as (name, value) pairs."""
    listed: Counter[str] = Counter()
    pairs: list[tuple[str, Any]] = []
    for entry in rules.values():
        table = entry.get(PYTHON, {})
        listed.update(table.get("rules", []))
        pairs.extend(table.get("limits", {}).items())
    return listed, pairs


def expected_limits(ruff: Ruff) -> dict[str, Any]:
    lint = ruff["lint"]
    return {
        "line-length": ruff["line-length"],
        "max-complexity": lint["mccabe"]["max-complexity"],
        "max-statements": lint["pylint"]["max-statements"],
        "ban-relative-imports": lint["flake8-tidy-imports"]["ban-relative-imports"],
    }


def python_problems(rules: Rules, ruff: Ruff) -> list[str]:
    listed, pairs = python_parts(rules)
    found = [f"rule {rule} stands in two entries" for rule, n in listed.items() if n > 1]
    select = set(ruff["lint"]["select"])
    if select != set(listed):
        found.append(f"select {sorted(select)} is not the rules {sorted(listed)}")
    expected = expected_limits(ruff)
    if len(pairs) != len(expected) or dict(pairs) != expected:
        found.append(f"limits {pairs} are not {expected}")
    return found


def rust_limits(rules: Rules) -> list[tuple[str, Any]]:
    """The Rust limits of all entries, as (name, value) pairs."""
    pairs: list[tuple[str, Any]] = []
    for entry in rules.values():
        pairs.extend(entry.get(RUST, {}).get("limits", {}).items())
    return pairs


def rust_problems(rules: Rules, clippy: dict[str, Any]) -> list[str]:
    pairs = rust_limits(rules)
    if len(pairs) != len(clippy) or dict(pairs) != clippy:
        return [f"rust limits {pairs} are not the clippy limits {clippy}"]
    return []


def problems(
    rules: Rules, ruff: Ruff, folders: set[str], general: str, parts: dict[str, str]
) -> list[str]:
    found = [
        problem
        for rule, entry in rules.items()
        for problem in entry_problems(rule, entry, folders, general, parts)
    ]
    return found + python_problems(rules, ruff)


def load(name: str) -> dict[str, Any]:
    with (FOLDER / name).open("rb") as handle:
        return tomllib.load(handle)


def read(name: str) -> str:
    path = FOLDER / name
    return normal(path.read_text(encoding="utf-8")) if path.is_file() else ""


def real_problems() -> list[str]:
    folders = {path.name for path in FOLDER.iterdir() if path.is_dir()}
    parts = {folder: read(f"{folder}/instructions.md") for folder in folders}
    return problems(
        load("rules.toml"), load("python/ruff.toml"), folders, read("general.md"), parts
    )


def sample() -> Data:
    rules: Rules = {
        "small": {
            "purpose": "Small.",
            "python": {"rules": ["C901"], "limits": {"max-complexity": 8}},
            "rust": {"instruction": "A function does one thing"},
        },
        "layout": {
            "purpose": "Laid out.",
            "python": {
                "rules": ["E"],
                "limits": {"line-length": 100, "max-statements": 50, "ban-relative-imports": "all"},
            },
            "rust": {"rules": ["rustfmt"]},
        },
    }
    ruff: Ruff = {
        "line-length": 100,
        "lint": {
            "select": ["C901", "E"],
            "mccabe": {"max-complexity": 8},
            "pylint": {"max-statements": 50},
            "flake8-tidy-imports": {"ban-relative-imports": "all"},
        },
    }
    general = "A function does one thing and stays short."
    return rules, ruff, {"python", "rust"}, general, {"python": "", "rust": ""}


def test_the_rules_say_what_each_rule_becomes_in_each_language() -> None:
    assert real_problems() == []


def test_the_sample_is_valid() -> None:
    assert problems(*sample()) == []


Change = Callable[[Rules, Ruff], object]


@pytest.mark.parametrize(
    ("change", "fragment"),
    [
        (lambda r, q: r["small"].pop("purpose"), "no purpose"),
        (lambda r, q: r["small"].pop("rust"), "are not the folders"),
        (lambda r, q: r["small"].update(ruby={"rules": ["X"]}), "are not the folders"),
        (lambda r, q: r["layout"]["rust"].update(reason="Not needed."), "exactly one"),
        (lambda r, q: r["layout"]["rust"].pop("rules"), "exactly one"),
        (lambda r, q: r["layout"]["rust"].update(rules=[]), "is empty"),
        (lambda r, q: r["small"]["rust"].update(instruction="Never do this."), "neither"),
        (lambda r, q: q["lint"].update(select=["C901"]), "select"),
        (lambda r, q: r["layout"]["python"]["rules"].append("C901"), "two entries"),
        (lambda r, q: r["layout"]["python"]["limits"].update({"max-complexity": 8}), "limits"),
        (lambda r, q: r["layout"]["python"]["limits"].pop("line-length"), "limits"),
    ],
)
def test_a_broken_rule_fails(change: Change, fragment: str) -> None:
    rules, ruff, folders, general, parts = sample()
    change(rules, ruff)
    found = problems(rules, ruff, folders, general, parts)
    assert any(fragment in problem for problem in found), found


def rust_sample() -> tuple[Rules, dict[str, Any]]:
    rules: Rules = {
        "small": {
            "purpose": "Small.",
            "rust": {
                "rules": ["clippy::too_many_lines"],
                "limits": {"too-many-lines-threshold": 60, "cognitive-complexity-threshold": 8},
            },
        },
    }
    clippy: dict[str, Any] = {"cognitive-complexity-threshold": 8, "too-many-lines-threshold": 60}
    return rules, clippy


def test_the_rust_limits_are_the_clippy_limits() -> None:
    assert rust_problems(load("rules.toml"), load("rust/clippy.toml")) == []


def test_the_rust_sample_is_valid() -> None:
    assert rust_problems(*rust_sample()) == []


@pytest.mark.parametrize(
    ("change", "fragment"),
    [
        (lambda r, c: c.pop("too-many-lines-threshold"), "not the clippy"),
        (
            lambda r, c: r["small"]["rust"]["limits"].pop("too-many-lines-threshold"),
            "not the clippy",
        ),
        (lambda r, c: c.update({"too-many-lines-threshold": 50}), "not the clippy"),
        (
            lambda r, c: r["small"]["rust"]["limits"].update({"cognitive-complexity-threshold": 9}),
            "not the clippy",
        ),
        (
            lambda r, c: r.update(
                other={"purpose": "Other.", "rust": {"limits": {"too-many-lines-threshold": 60}}}
            ),
            "not the clippy",
        ),
    ],
)
def test_a_broken_rust_limit_fails(
    change: Callable[[Rules, dict[str, Any]], object], fragment: str
) -> None:
    rules, clippy = rust_sample()
    change(rules, clippy)
    found = rust_problems(rules, clippy)
    assert any(fragment in problem for problem in found), found


def rust_limited_rules(rules: Rules) -> set[str]:
    """The Rust rules of the entries that have limits."""
    found: set[str] = set()
    for entry in rules.values():
        table = entry.get(RUST, {})
        if table.get("limits"):
            found.update(table.get("rules", []))
    return found


def turned_on(argv: tuple[str, ...]) -> set[str]:
    """The lint names that the command turns on with -D."""
    return {argv[i + 1] for i, arg in enumerate(argv[:-1]) if arg == "-D"}


def test_the_standards_check_turns_on_the_rust_rules_that_have_limits() -> None:
    (check,) = [c for c in recipes.RUST.checks if c.name == STANDARDS_CHECK]
    assert turned_on(check.argv) == rust_limited_rules(load("rules.toml"))

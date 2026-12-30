# SPDX-License-Identifier: Apache-2.0
"""The pin of each GitHub action, read from the workflows themselves (#98).

A workflow pins an action as ``uses: <owner>/<name>@<commit> # <version>``.
The tests of a workflow take the expected pin from here instead of repeating
it, so an update that sets the new pin in every workflow passes, while one
that changes a single workflow still fails: each action has exactly one pin
over all files in ``.github/workflows/``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

WORKFLOW_DIR = Path(__file__).resolve().parents[2] / ".github" / "workflows"
USES = re.compile(r"^\s*(?:- )?uses: ([\w.-]+/[\w./-]+)@(\S+(?: # \S+)?)\s*$", re.MULTILINE)


def read_workflows(directory: Path = WORKFLOW_DIR) -> dict[str, str]:
    """Every workflow file, by file name."""
    files = sorted([*directory.glob("*.yml"), *directory.glob("*.yaml")])
    return {path.name: path.read_text() for path in files}


def pins(workflows: Mapping[str, str]) -> dict[str, dict[str, list[str]]]:
    """For each action, each pin it has and the files that use that pin."""
    found: dict[str, dict[str, list[str]]] = {}
    for name, text in sorted(workflows.items()):
        for action, pin in USES.findall(text):
            files = found.setdefault(action, {}).setdefault(pin, [])
            if name not in files:
                files.append(name)
    return found


def pin_problems(workflows: Mapping[str, str]) -> list[str]:
    """One message for each action pinned more than one way, naming the files."""
    problems = []
    for action, by_pin in sorted(pins(workflows).items()):
        if len(by_pin) != 1:
            where = "; ".join(f"{pin} in {', '.join(files)}" for pin, files in by_pin.items())
            problems.append(f"{action} has {len(by_pin)} pins: {where}")
    return problems


def pin_of(action: str, workflows: Mapping[str, str]) -> str:
    """The one pin of ``action`` (``<commit> # <version>``); fails if there is not one."""
    by_pin = pins(workflows).get(action, {})
    if len(by_pin) != 1:
        problems = [p for p in pin_problems(workflows) if p.startswith(f"{action} ")]
        raise AssertionError(problems or [f"{action} is not used in any workflow"])
    (pin,) = by_pin
    return pin


def uses(action: str, workflows: Mapping[str, str]) -> str:
    """The ``uses:`` line of a step of ``action``, as the workflows pin it."""
    return f"uses: {action}@{pin_of(action, workflows)}"

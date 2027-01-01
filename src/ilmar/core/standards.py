# SPDX-License-Identifier: Apache-2.0
"""The standards the agent gets with every task, in every repository (ADR-0055).

They are part of this release and never read from the target repository, whose own
instructions the agent finds in its checkout.
"""

from __future__ import annotations

from collections.abc import Iterable
from importlib.resources import files
from pathlib import PurePosixPath

from ilmar.domain.verification import VerificationCommand

GENERAL = "general.md"
LANGUAGES = {"cargo": "rust/instructions.md", "ruff": "python/instructions.md"}
"""The tool of a check in the approved policy, and the part for its language."""


def standards(commands: Iterable[VerificationCommand] = ()) -> str:
    """The general part, and the part of each language that ``commands`` check."""
    tools = {PurePosixPath(command.argv[0]).name for command in commands}
    names = [GENERAL, *(part for tool, part in LANGUAGES.items() if tool in tools)]
    folder = files("ilmar") / "standards"
    return "\n\n".join((folder / name).read_text(encoding="utf-8").strip() for name in names)

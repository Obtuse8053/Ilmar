# SPDX-License-Identifier: Apache-2.0
"""Only a person writes a gate record (ADR-0030 §2, ADR-0040).

No code path inside Ilmar builds a gate change except ``ilmar gate``
(``cli_gate.py``). The store also refuses any gate change whose actor is not a
person; this test keeps the coordinator from even trying.

One narrow exception (ADR-0047): the operator request applier
(``core/operator_requests.py``) builds a trial *revocation*, and only that,
from a person's validated request, recorded with that person as the actor. It
never builds a gate record, a gate revocation or a trial authorization.

Read statically with ``ast``, like the dependency rules.
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "ilmar"
CHANGES = {"GateRecorded", "GateReviewed", "GateRevoked", "TrialAuthorized", "TrialRevoked"}
WRITERS = {
    SRC / "cli_gate.py": CHANGES,
    SRC / "core" / "operator_requests.py": {"TrialRevoked"},  # ADR-0047
}
_GATE_KEYWORD = "Commit(gate=...)"


def _gate_changes(path: Path) -> list[tuple[int, str]]:
    """Every gate change ``path`` builds: the class it calls, or ``Commit(gate=...)``."""
    tree = ast.parse(path.read_text(), filename=str(path))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
            if name in CHANGES:
                found.append((node.lineno, str(name)))
        if isinstance(node, ast.keyword) and node.arg == "gate":
            found.append((node.value.lineno, _GATE_KEYWORD))
    return found


def test_only_the_gate_command_writes_a_gate_record() -> None:
    found = {
        str(path.relative_to(SRC)): changes
        for path in sorted(SRC.rglob("*.py"))
        if path not in WRITERS and (changes := _gate_changes(path))
    }
    assert found == {}


def test_the_gate_command_does_write_one() -> None:
    assert _gate_changes(SRC / "cli_gate.py")


def test_the_request_applier_only_ever_revokes_a_trial() -> None:
    built = {name for _, name in _gate_changes(SRC / "core" / "operator_requests.py")}
    assert built == {"TrialRevoked", _GATE_KEYWORD}

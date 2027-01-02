# SPDX-License-Identifier: Apache-2.0
"""ADR-0031 §1 and §5, amended by ADR-0053 (#92, #98): CI and git configuration are
never pushed. A change to the governance files, the tests that hold the rules, or the
parts of Ilmar's code that hold the sandbox, the credentials, spending, stopping and the
gates may be proposed, and waits for the maintainer.
Neither the lists nor the verification policy have a candidate-side source.

* **The same list twice.** The merge rule in ``.github/`` cannot import this package,
  so it has its own copy. **It is what makes such a change wait**, so here it must hold
  everything on Ilmar's own list, and every entry must exist.
* **Explicit requirements.** ``REQUIRED`` names paths that must stay
  protected whatever the list's shape.
* The list is constants in a module with no file, network or environment
  access. The policy is built in exactly one place, the configuration loader,
  from the running release's list and the operator's configuration.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from ilmar.domain.safety_controls import ILMAR_REPOSITORY, safety_controls, touched

import merge_rule

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "ilmar"
LIST_MODULE = SRC / "domain" / "safety_controls.py"
NEVER_PUSHED = safety_controls()
PROTECTED = (*NEVER_PUSHED, *ILMAR_REPOSITORY)

REQUIRED = (
    "AGENTS.md",
    "CLAUDE.md",
    "docs/AGENTS.md",
    "src/ilmar/core/CLAUDE.md",
    ".claude/settings.json",
    ".mcp.json",
    "tests/live_harness.py",  # runs with real credentials
    "tests/integration/test_claude_code_live.py",
    "tests/fixtures/claude_code_streams/recorded.json",  # gate evidence
    # The first list (part 1).
    ".github/workflows/ci.yml",
    "MANIFEST.md",
    "tests/architecture/test_safety_controls.py",
    "tests/contracts/source_control.py",
    "tests/conftest.py",
    "pyproject.toml",
    "requirements/live.txt",
    "uv.lock",
    "scripts/live_ci.py",
    "images/claude-code/Containerfile",
    "deploy/systemd/ilmar.service",
    "deploy/systemd/ilmar-podman.service",
    "src/ilmar/domain/safety_controls.py",
    # ADR-0053 §2.
    "src/ilmar/adapters/podman/runtime.py",  # the sandbox
    "src/ilmar/adapters/podman/model_gateway.py",
    "src/ilmar/adapters/podman/new_module.py",
    "src/ilmar/adapters/credentials.py",
    "src/ilmar/adapters/claude_code/credential_route.py",
    "src/ilmar/core/secret_scan.py",
    "src/ilmar/adapters/github/source_control.py",  # refuses to push CI configuration
    "src/ilmar/domain/budget.py",
    "src/ilmar/core/suspension.py",
    "src/ilmar/core/kill_switch.py",
    "src/ilmar/domain/gates.py",
    "src/ilmar/standards/general.md",
    "src/ilmar/core/standards.py",
    "src/ilmar/domain/recipes.py",
)


def test_every_required_path_is_protected() -> None:
    missing = [p for p in REQUIRED if not touched([p], PROTECTED)]
    assert missing == [], f"ADR-0031 §1: these must be protected: {missing}"


def test_the_merge_rule_holds_every_required_path() -> None:
    """Ilmar may push these, except the first list, so only the merge rule holds them."""
    free = [p for p in REQUIRED if not merge_rule.is_listed(p)]
    assert free == [], f"ADR-0053: these would merge without the maintainer: {free}"


@pytest.mark.parametrize("pattern", ILMAR_REPOSITORY)
def test_the_merge_rule_holds_everything_on_ilmars_own_list(pattern: str) -> None:
    for start in ("", "deep/er/") if pattern.startswith("**/") else ("",):
        path = start + pattern.removeprefix("**/")
        assert merge_rule.is_listed(f"{path}new" if path.endswith("/") else path)


def test_only_ci_and_git_configuration_is_never_pushed() -> None:
    """GitHub may run a changed workflow as soon as the pull request opens."""
    assert touched([".github/workflows/ci.yml", "a/.gitattributes", ".gitmodules"], NEVER_PUSHED)
    assert touched(["src/ilmar/domain/budget.py", "AGENTS.md"], NEVER_PUSHED) == ()


def test_the_merge_rule_lists_the_same_code() -> None:
    code = {p for p in ILMAR_REPOSITORY if p.startswith("src/")}
    assert code == {p for p in merge_rule.LISTED_PATHS if p.startswith("src/")}


def test_ilmars_own_list_has_every_listed_path_except_the_decisions() -> None:
    """Those are flagged only where the operator adds them (``extra_protected_paths``)."""
    unflagged = [p for p in merge_rule.LISTED_PATHS if not touched([p, f"{p}x"], PROTECTED)]
    assert unflagged == ["docs/architecture/decisions/"]


@pytest.mark.parametrize("entry", [p for p in ILMAR_REPOSITORY if "*" not in p])
def test_every_entry_exists(entry: str) -> None:
    """A listed module that moved would otherwise lose its protection unnoticed."""
    if entry in {".claude/", ".mcp.json"}:
        pytest.skip("listed so that it cannot be added")
    assert (ROOT / entry).is_dir() if entry.endswith("/") else (ROOT / entry).is_file()


@pytest.mark.parametrize("path", ["src/ilmar/core/worker.py", "src/ilmar/new.py", "docs/a.md"])
def test_the_rest_is_not_protected(path: str) -> None:
    assert touched([path], PROTECTED) == ()


def test_the_list_protects_itself() -> None:
    assert touched(["src/ilmar/domain/safety_controls.py"], PROTECTED)
    assert "tests/architecture/" in ILMAR_REPOSITORY


def test_the_list_module_reads_nothing_from_outside() -> None:
    tree = ast.parse(LIST_MODULE.read_text())
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        (node.module or "").split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
    }
    assert imported <= {"__future__", "collections", "posixpath", "ilmar"}, imported
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    attributes = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    for forbidden in ("open", "Path", "environ", "getenv", "read_text", "read_bytes"):
        assert forbidden not in names | attributes, forbidden


def test_the_policy_and_the_list_are_built_only_by_the_configuration_loader() -> None:
    built: dict[str, list[str]] = {"VerificationPolicy(": [], "safety_controls(": []}
    for path in SRC.rglob("*.py"):
        text = path.read_text()
        for call, found in built.items():
            if re.search(rf"(?<![\w.]){re.escape(call)}", text.replace(f"def {call}", "")):
                found.append(str(path.relative_to(SRC)))
    assert built["VerificationPolicy("] == ["config.py"]
    assert built["safety_controls("] == ["config.py"]


def test_the_configuration_loader_takes_no_candidate_or_workspace_path() -> None:
    """The loader reads the operator's configuration file only: no function in
    config.py names a workspace, a candidate or a checkout."""
    tree = ast.parse((SRC / "config.py").read_text())
    arguments = {
        a.arg
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        for a in node.args.args + node.args.kwonlyargs
    }
    assert not {a for a in arguments if re.search(r"workspace|candidate|checkout", a)}

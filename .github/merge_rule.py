# SPDX-License-Identifier: Apache-2.0
"""ADR-0053 §1: which open pull requests may merge without review.

The scheduled workflow ``merge-rule.yml`` runs this from ``main``. It reads each
open pull request through ``gh api`` and says whether the rule would merge it, and
why not. Only with ``--merge`` does it merge. The workflow passes that in a job of its
own, which runs only while the repository variable ``ILMAR_MERGE`` is ``on``; the
reporting job's token can only read (docs/operations/merging.md).

It never checks out or runs code from a pull request. It imports nothing from
``src/ilmar``, and it is in ``.github/``, a listed path, so a change to this rule
always waits for the maintainer. Whatever it cannot tell counts as a reason to wait.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

# ADR-0053 §2. A directory ends with "/".
LISTED_PATHS = (
    ".github/",
    "deploy/",
    "images/",
    "MANIFEST.md",
    "LICENSE",
    "NOTICE",
    "THIRD_PARTY_NOTICES.md",
    # What CI checks, and the decisions themselves.
    "pyproject.toml",
    "scripts/",
    "docs/architecture/decisions/",
    # Sandbox, gateway and credentials.
    "src/ilmar/adapters/podman/",
    "src/ilmar/adapters/credentials.py",
    "src/ilmar/adapters/claude_code/credential_route.py",
    "src/ilmar/core/secret_scan.py",
    # Spending, stopping and gates.
    "src/ilmar/domain/budget.py",
    "src/ilmar/core/suspension.py",
    "src/ilmar/core/kill_switch.py",
    "src/ilmar/domain/gates.py",
    "src/ilmar/domain/safety_controls.py",
)
# These steer an agent session from any directory, so they are listed at any depth.
LISTED_NAMES = ("AGENTS.md", "CLAUDE.md", ".claude", ".mcp.json")

# The jobs of ci.yml. Without this list, a pull request whose CI never started
# would have no failed check. tests/unit/test_merge_rule.py compares it with ci.yml.
CI_CHECKS = (
    "Checks (Python 3.11)",
    "Checks (Python 3.12)",
    "Checks (Python 3.13)",
    "Podman sandbox (runtime)",
    "Podman sandbox (agent)",
    "Podman sandbox (coordinator)",
    "Dependency licenses",
)

BRANCH_PREFIX = "ilmar/"  # ilmar.core.naming.branch_name
MARKER = "<!-- ilmar:change-request -->"  # ilmar.adapters.github.source_control.MARKER
_PER_PAGE = 100
_MAX_PAGES = 30
_SHOWN = 5
_NOT_PLAIN = re.compile(r"[^\w./ ()+-]", re.ASCII)

Api = Callable[[str], Any]


class RuleError(Exception):
    """GitHub's answer could not be read: the run fails and nothing is judged."""


def paths_of(file: Mapping[str, Any]) -> tuple[str, ...]:
    """Both sides of a rename."""
    return tuple(str(file[k]) for k in ("filename", "previous_filename") if file.get(k))


def is_listed(path: str) -> bool:
    return any(
        path.startswith(entry) if entry.endswith("/") else path == entry for entry in LISTED_PATHS
    ) or any(part in LISTED_NAMES for part in path.split("/"))


def edits_a_test(file: Mapping[str, Any]) -> bool:
    """Whether an existing line in ``tests/`` may have been changed or removed."""
    if not any(path.startswith("tests/") for path in paths_of(file)):
        return False
    status = file.get("status")
    if status == "added":
        return False
    if status == "renamed":
        return str(file.get("previous_filename") or "tests/").startswith("tests/")
    # A binary file or a mode change counts no lines, so it is not an addition.
    return not (
        status == "modified" and file.get("deletions") == 0 and (file.get("additions") or 0) > 0
    )


def not_from_ilmar(pull: Mapping[str, Any], repository: str, login: str) -> list[str]:
    head = pull.get("head") or {}
    same_repository = (head.get("repo") or {}).get("full_name") == repository
    if (
        same_repository
        and str(head.get("ref") or "").startswith(BRANCH_PREFIX)
        and MARKER in str(pull.get("body") or "")
        and login
        and (pull.get("user") or {}).get("login") == login
    ):
        return []
    return ["not opened by Ilmar"]


def not_green(
    runs: Sequence[Mapping[str, Any]], statuses: Sequence[Mapping[str, Any]]
) -> list[str]:
    bad = {str(run.get("name")) for run in runs if run.get("conclusion") != "success"}
    bad |= {str(s.get("context")) for s in statuses if s.get("state") != "success"}
    ran = {
        str(run.get("name"))
        for run in runs
        if (run.get("app") or {}).get("slug") == "github-actions"
    }
    reasons = []
    if bad:
        reasons.append(f"checks not green: {_some(bad)}")
    if missing := set(CI_CHECKS) - ran:
        reasons.append(f"checks missing: {_some(missing)}")
    return reasons


def held_files(files: Sequence[Mapping[str, Any]], expected: object) -> list[str]:
    reasons = []
    if not files or len(files) != expected:
        reasons.append("the list of changed files is empty or incomplete")
    if listed := {path for file in files for path in paths_of(file) if is_listed(path)}:
        reasons.append(f"listed paths: {_some(listed)}")
    if tests := {str(file.get("filename")) for file in files if edits_a_test(file)}:
        reasons.append(f"changes existing tests: {_some(tests)}")
    return reasons


def reasons_to_wait(api: Api, repository: str, number: int, login: str) -> list[str]:
    """Empty when the rule would merge the pull request."""
    where = f"repos/{repository}/pulls/{number}"
    pull = api(where)
    sha = _head(pull)
    reasons = not_from_ilmar(pull, repository, login)
    if pull.get("state") != "open" or pull.get("draft") is not False:
        reasons.append("closed or a draft")
    if (pull.get("base") or {}).get("ref") != "main":
        reasons.append("not for main")
    if api(f"repos/{repository}/compare/main...{sha}?per_page=1").get("behind_by") != 0:
        reasons.append("not up to date with main")
    commit = f"repos/{repository}/commits/{sha}"
    reasons += not_green(
        _pages(api, f"{commit}/check-runs", "check_runs"),
        _pages(api, f"{commit}/status", "statuses"),
    )
    reasons += held_files(_pages(api, f"{where}/files"), pull.get("changed_files"))
    if _head(api(where)) != sha:
        reasons.append("it changed while it was read")
    return reasons


def report(verdicts: Mapping[int, Sequence[str]], *, merging: bool) -> str:
    what = "merging is on" if merging else "report only, nothing was merged"
    lines = [
        f"## Merge rule (ADR-0053): {what}",
        "",
        "| Pull request | Verdict | Why |",
        "| --- | --- | --- |",
    ]
    for number, reasons in sorted(verdicts.items()):
        verdict = "waits" if reasons else "merged" if merging else "would merge"
        lines.append(f"| #{number} | {verdict} | {'; '.join(reasons) or 'every condition holds'} |")
    if not verdicts:
        lines.append("| none open | | |")
    return "\n".join(lines) + "\n"


def _number(pull: Mapping[str, Any]) -> int:
    return int(pull["number"])


def _head(pull: Mapping[str, Any]) -> str:
    sha = str((pull.get("head") or {}).get("sha") or "")
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise RuleError("a pull request has no head commit")
    return sha


def _some(names: Iterable[str]) -> str:
    """A few names. Anyone can choose a path, so nothing in it may act as markup."""
    ordered = sorted(names)
    shown = ", ".join(f"`{_NOT_PLAIN.sub('?', name)}`" for name in ordered[:_SHOWN])
    more = len(ordered) - _SHOWN
    return f"{shown} and {more} more" if more > 0 else shown


def _pages(api: Api, path: str, key: str | None = None) -> list[Any]:
    items: list[Any] = []
    for page in range(1, _MAX_PAGES + 1):
        body = api(f"{path}?per_page={_PER_PAGE}&page={page}")
        batch = body.get(key) if key else body
        if not isinstance(batch, list):
            raise RuleError(f"unexpected answer for {path}")
        items += batch
        if len(batch) < _PER_PAGE:
            return items
    raise RuleError(f"too many pages for {path}")


def gh(path: str, *arguments: str) -> Any:
    """A GET, unless ``arguments`` say otherwise."""
    done = subprocess.run(  # noqa: S603 - fixed program, no shell
        ["gh", "api", "--method", "GET", path, *arguments],  # noqa: S607 - the runner's gh
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if done.returncode != 0:
        raise RuleError(f"gh api {path} failed: {done.stderr.strip()[:200]}")
    return json.loads(done.stdout)


def merge(repository: str, number: int, sha: str) -> None:
    """Merge exactly ``sha``: GitHub refuses if the branch has moved."""
    fields = ("--method", "PUT", "-f", f"sha={sha}", "-f", "merge_method=merge")
    done = gh(f"repos/{repository}/pulls/{number}/merge", *fields)
    if done.get("merged") is not True:
        raise RuleError(f"#{number} was not merged")


def main(
    argv: Sequence[str] | None = None,
    api: Api = gh,
    env: Mapping[str, str] = os.environ,
    merge: Callable[[str, int, str], None] = merge,
) -> int:
    parser = argparse.ArgumentParser(description="The merge rule (ADR-0053).")
    parser.add_argument("--merge", action="store_true", help="merge, not only report")
    merging = parser.parse_args(argv).merge
    repository, login = env["GITHUB_REPOSITORY"], env["ILMAR_LOGIN"]
    verdicts: dict[int, list[str]] = {}
    failure = None
    try:
        # One at a time: after a merge, the others are no longer up to date with main.
        for pull in sorted(_pages(api, f"repos/{repository}/pulls"), key=_number):
            number = _number(pull)
            reasons = reasons_to_wait(api, repository, number, login)
            if merging and not reasons:
                merge(repository, number, _head(pull))
            verdicts[number] = reasons
    except (RuleError, subprocess.TimeoutExpired, ValueError) as error:
        failure = error
    if failure is not None and not merging:
        print(f"the merge rule could not decide: {failure}", file=sys.stderr)
        return 1
    text = report(verdicts, merging=merging)
    print(text)
    if summary := env.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as out:
            out.write(text)
    if failure is not None:  # what was merged before it is in the report
        print(f"the merge rule stopped: {failure}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

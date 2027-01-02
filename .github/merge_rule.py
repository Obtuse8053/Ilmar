# SPDX-License-Identifier: Apache-2.0
"""ADR-0053 §1: which open pull requests may merge without review.

The scheduled workflow ``merge-rule.yml`` runs this from ``main``. It reads each
open pull request through ``gh api`` and says whether the rule would merge it, and
why not. Only with ``--merge`` does it merge, and bring a change up to date with
``main`` when that is all it waits for. The workflow passes that in a job of its own,
which runs only while the repository variable ``ILMAR_MERGE`` is ``on``; the reporting
job's token can only read (docs/operations/merging.md).

It never checks out or runs code from a pull request. It imports nothing from
``src/ilmar``, and it is in ``.github/``, a listed path, so a change to this rule
always waits for the maintainer. Whatever it cannot tell counts as a reason to wait.
"""

from __future__ import annotations

import argparse
import ast
import itertools
import json
import os
import re
import subprocess
import sys
import time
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
    "requirements/",
    "uv.lock",
    "scripts/",
    "docs/architecture/decisions/",
    # The tests that hold the rules, and those that run with real credentials. A new file
    # here waits too.
    "tests/architecture/",
    "tests/contracts/",
    "tests/integration/",
    "tests/fixtures/claude_code_streams/",
    "tests/live_harness.py",
    # Sandbox, gateway and credentials.
    "src/ilmar/adapters/podman/",
    "src/ilmar/adapters/credentials.py",
    "src/ilmar/adapters/claude_code/credential_route.py",
    "src/ilmar/core/secret_scan.py",
    # It opens Ilmar's pull requests, and refuses to push a change to CI configuration.
    "src/ilmar/adapters/github/source_control.py",
    # Spending, stopping and gates.
    "src/ilmar/domain/budget.py",
    "src/ilmar/core/suspension.py",
    "src/ilmar/core/kill_switch.py",
    "src/ilmar/domain/gates.py",
    "src/ilmar/domain/safety_controls.py",
    # What every agent is told to work by (ADR-0055).
    "src/ilmar/standards/",
    "src/ilmar/core/standards.py",
    # What is checked in every repository (ADR-0056).
    "src/ilmar/domain/recipes.py",
)
# These work from any directory, so they are listed at any depth.
LISTED_NAMES = (
    # They steer an agent session.
    "AGENTS.md",
    "CLAUDE.md",
    ".claude",
    ".mcp.json",
    # They change what ruff, mypy or pytest checks, and most win over the root pyproject.toml.
    "conftest.py",
    "pyproject.toml",
    "ruff.toml",
    ".ruff.toml",
    "mypy.ini",
    ".mypy.ini",
    "pytest.ini",
    ".pytest.ini",
)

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
BEHIND = "not up to date with main"
# The end of the text that Ilmar writes itself (source_control.upsert_change_request). What
# the agent wrote comes before it, so it cannot name another issue.
_TASK = re.compile(
    r"\nTask: `(?P<slug>[^`\s]+)#(?P<number>[1-9]\d*)`\nCloses #(?P=number)\n\n"
    + re.escape(MARKER)
    + r"\s*\Z"
)
# What turns off a rule of ruff or mypy. "fmt: skip" only keeps a layout.
_SILENCER = re.compile(
    r"#\s*(?:noqa\b|type:\s*ignore|(?:ruff|flake8|mypy)\s*:)|\bno_type_check\b", re.IGNORECASE
)
# GitHub names the function or class above a change in the hunk's header. At the top of a
# file there is none.
_TOP_OF_FILE = re.compile(r"@@ -[\d,]+ \+[\d,]+ @@")
_PER_PAGE = 100
_MAX_PAGES = 30
_SHOWN = 5
_UPDATE_TRIES = 12
_UPDATE_WAIT = 5.0
_CI_TRIES = 60  # 20 minutes, the longest that a job of ci.yml may take
_CI_WAIT = 20.0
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
    """Whether an existing line in ``tests/`` may have been changed or removed. An import at
    the top of a file that only gains names does not count: new tests need it, and it
    weakens none."""
    if not any(path.startswith("tests/") for path in paths_of(file)):
        return False
    status = file.get("status")
    if status == "added":
        return False
    if status == "renamed":
        return str(file.get("previous_filename") or "tests/").startswith("tests/")
    # A binary file or a mode change counts no lines, so it is not an addition.
    if status != "modified" or not file.get("additions"):
        return True
    return file.get("deletions") != 0 and not only_adds_imports(file)


def only_adds_imports(file: Mapping[str, Any]) -> bool:
    """Whether each line that is gone was an import at the top of a Python file, and what
    stands in its place are imports that still have every name it had."""
    lines = str(file.get("patch") or "").split("\n")
    shown = tuple(sum(line.startswith(sign) for line in lines) for sign in "+-")
    # GitHub leaves out the patch of a large file: then nobody has seen the lines.
    if shown != (file.get("additions"), file.get("deletions")):
        return False
    return str(file.get("filename")).endswith(".py") and all(map(_keeps_imports, _replaced(lines)))


def _replaced(lines: Sequence[str]) -> list[tuple[bool, str, str]]:
    """Each run of changed lines where some are gone: whether it is at the top of the
    file, the lines that are gone, and the new ones."""
    found = []
    top = False
    for changed, run in itertools.groupby(lines, lambda line: line[:1] in ("+", "-")):
        block = list(run)
        if changed:
            old, new = ("\n".join(x[1:] for x in block if x[0] == sign) for sign in "-+")
            found += [(top, old, new)] if any(x[0] == "-" for x in block) else []
        for header in (line for line in block if line.startswith("@@")):
            top = _TOP_OF_FILE.fullmatch(header.rstrip()) is not None
    return found


def _keeps_imports(change: tuple[bool, str, str]) -> bool:
    top, old, new = change
    before, after = _imports(old), _imports(new)
    return bool(top and before and after and before <= after)


def _imports(text: str) -> frozenset[tuple[str | None, str, str | None]] | None:
    """What ``text`` imports: module, name and alias. ``None`` if it is anything else too."""
    try:
        body = ast.parse(text).body
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    found = set()
    for node in body:
        if not isinstance(node, ast.Import | ast.ImportFrom):
            return None
        module = None if isinstance(node, ast.Import) else "." * node.level + (node.module or "")
        found |= {(module, name.name, name.asname) for name in node.names}
    return frozenset(found)


def silences_a_check(file: Mapping[str, Any]) -> bool:
    """Whether a Python file gains a line that turns off a rule, or may have."""
    if not str(file.get("filename")).endswith((".py", ".pyi")):
        return False
    lines = str(file.get("patch") or "").split("\n")
    added = [line for line in lines if line.startswith("+")]
    # GitHub leaves out the patch of a large file: then nobody has seen the lines.
    return len(added) != file.get("additions") or any(map(_SILENCER.search, added))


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
    if silenced := {str(file.get("filename")) for file in files if silences_a_check(file)}:
        reasons.append(f"may silence a check: {_some(silenced)}")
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
        reasons.append(BEHIND)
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
    if arguments and not done.stdout.strip():
        return None  # an accepted request may answer with nothing
    return json.loads(done.stdout)


def merge(repository: str, number: int, sha: str) -> None:
    """Merge exactly ``sha``: GitHub refuses if the branch has moved."""
    fields = ("--method", "PUT", "-f", f"sha={sha}", "-f", "merge_method=merge")
    done = gh(f"repos/{repository}/pulls/{number}/merge", *fields)
    if done.get("merged") is not True:
        raise RuleError(f"#{number} was not merged")


def finished_task(pull: Mapping[str, Any], repository: str) -> int | None:
    """The issue of this repository that Ilmar's pull request finishes."""
    found = _TASK.search(str(pull.get("body") or "").replace("\r\n", "\n"))
    if found is None or found["slug"].casefold() != repository.casefold():
        return None
    return int(found["number"])


def close(repository: str, issue: int) -> None:
    """GitHub closes no linked issue when a workflow's own token does the merge."""
    fields = ("--method", "PATCH", "-f", "state=closed", "-f", "state_reason=completed")
    gh(f"repos/{repository}/issues/{issue}", *fields)


def update(
    repository: str,
    number: int,
    sha: str,
    branch: str,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Merge ``main`` into the branch if it is still at ``sha``, then start CI on it:
    GitHub starts no workflow for a push made with a workflow's own token."""
    where = f"repos/{repository}/pulls/{number}"
    gh(f"{where}/update-branch", "--method", "PUT", "-f", f"expected_head_sha={sha}")
    for _ in range(_UPDATE_TRIES):  # GitHub answers before the branch has moved
        sleep(_UPDATE_WAIT)
        if _head(gh(where)) != sha:
            dispatch = f"repos/{repository}/actions/workflows/ci.yml/dispatches"
            gh(dispatch, "--method", "POST", "-f", f"ref={branch}")
            return
    raise RuleError(f"#{number} did not move after its update")


def rerun(repository: str, number: int, sleep: Callable[[float], None] = time.sleep) -> None:
    """Start the rule again once CI has finished on the updated change.

    GitHub does not start it: CI was started with a workflow's own token. This run
    merges nothing more itself, because ILMAR_MERGE is only read when a run starts.
    """
    for _ in range(_CI_TRIES):
        sleep(_CI_WAIT)
        try:
            commit = f"repos/{repository}/commits/{_head(gh(f'repos/{repository}/pulls/{number}'))}"
            runs = _pages(gh, f"{commit}/check-runs", "check_runs")
        except (RuleError, subprocess.TimeoutExpired, ValueError):
            continue  # GitHub may answer the next time
        if set(CI_CHECKS) <= {str(r.get("name")) for r in runs if r.get("status") == "completed"}:
            dispatch = f"repos/{repository}/actions/workflows/merge-rule.yml/dispatches"
            gh(dispatch, "--method", "POST", "-f", "ref=main")
            return
    raise RuleError(f"CI did not finish on #{number}")


def main(  # noqa: C901 - older than the size limit
    argv: Sequence[str] | None = None,
    api: Api = gh,
    env: Mapping[str, str] = os.environ,
    merge: Callable[[str, int, str], None] = merge,
    update: Callable[[str, int, str, str], None] = update,
    close: Callable[[str, int], None] = close,
    rerun: Callable[[str, int], None] = rerun,
) -> int:
    parser = argparse.ArgumentParser(description="The merge rule (ADR-0053).")
    parser.add_argument("--merge", action="store_true", help="merge, not only report")
    merging = parser.parse_args(argv).merge
    repository, login = env["GITHUB_REPOSITORY"], env["ILMAR_LOGIN"]
    verdicts: dict[int, list[str]] = {}
    failure = None
    updated: int | None = None
    try:
        # One at a time: after a merge, the others are no longer up to date with main.
        # So one update a run is enough: that change merges first, then the next is updated.
        for pull in sorted(_pages(api, f"repos/{repository}/pulls"), key=_number):
            number = _number(pull)
            reasons = reasons_to_wait(api, repository, number, login)
            if merging and not reasons:
                merge(repository, number, _head(pull))
                if (task := finished_task(pull, repository)) is not None:
                    try:
                        close(repository, task)
                    except RuleError as error:  # it is merged all the same
                        print(f"task #{task} is still open: {error}", file=sys.stderr)
            elif merging and reasons == [BEHIND] and updated is None:
                try:
                    update(repository, number, _head(pull), str(pull["head"]["ref"]))
                except RuleError as error:  # a conflict, for example: the others go on
                    print(f"#{number} was not updated: {error}", file=sys.stderr)
                    reasons = [f"{BEHIND}, and it could not be updated"]
                else:
                    updated = number
                    reasons = [f"{BEHIND}: updated, CI runs again"]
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
    if updated is not None:
        try:
            rerun(repository, updated)
        except (RuleError, subprocess.TimeoutExpired, ValueError) as error:
            print(f"the hourly run goes on with #{updated}: {error}", file=sys.stderr)
    if failure is not None:  # what was merged before it is in the report
        print(f"the merge rule stopped: {failure}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

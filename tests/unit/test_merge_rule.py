# SPDX-License-Identifier: Apache-2.0
"""The merge rule and its workflow (ADR-0053 §1 and §2, #98)."""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path
from typing import Any

import pytest

from ilmar.adapters.github import source_control
from ilmar.core.naming import branch_name
from ilmar.domain.tasks import TaskRef

import merge_rule
from merge_rule import CI_CHECKS, LISTED_PATHS, edits_a_test, is_listed, reasons_to_wait

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = (ROOT / ".github" / "workflows" / "merge-rule.yml").read_text()
CI = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
REPO = "owner/ilmar"
SHA = "a" * 40


def changed(name: str, status: str = "modified", **more: Any) -> dict[str, Any]:
    return {"filename": name, "status": status, "additions": 3, "deletions": 1, **more}


class GitHub:
    """One open pull request that meets every condition, until a test changes it."""

    def __init__(self) -> None:
        self.pull: dict[str, Any] = {
            "number": 7,
            "state": "open",
            "draft": False,
            "body": f"Text\n\n{merge_rule.MARKER}\n",
            "user": {"login": "ilmar-bot"},
            "base": {"ref": "main"},
            "head": {"ref": "ilmar/task-7", "sha": SHA, "repo": {"full_name": REPO}},
        }
        self.files = [
            changed("src/ilmar/core/worker.py"),
            changed("tests/unit/test_new.py", "added", deletions=0),
        ]
        self.runs: list[dict[str, Any]] = [
            {"name": n, "conclusion": "success", "app": {"slug": "github-actions"}}
            for n in CI_CHECKS
        ]
        self.statuses: list[dict[str, Any]] = []
        self.behind: int | None = 0
        self.changed_files: int | None = None
        self.sha_at_the_end = SHA
        self.asked: list[str] = []

    def __call__(self, path: str) -> Any:
        self.asked.append(path)
        path, _, query = path.partition("?")
        page = int((re.findall(r"(?<!_)page=(\d+)", query) or ["1"])[0])
        window = slice((page - 1) * 100, page * 100)
        if path == f"repos/{REPO}/pulls":
            return [self.pull][window]
        if path == f"repos/{REPO}/pulls/7":
            count = len(self.files) if self.changed_files is None else self.changed_files
            again = self.asked.count(path) > 1
            head = {**self.pull["head"], "sha": self.sha_at_the_end if again else SHA}
            return {**self.pull, "head": head, "changed_files": count}
        if path == f"repos/{REPO}/pulls/7/files":
            return self.files[window]
        if path == f"repos/{REPO}/compare/main...{SHA}":
            return {"behind_by": self.behind}
        if path == f"repos/{REPO}/commits/{SHA}/check-runs":
            return {"check_runs": self.runs[window]}
        if path == f"repos/{REPO}/commits/{SHA}/status":
            return {"statuses": self.statuses[window]}
        raise AssertionError(path)

    def reasons(self) -> list[str]:
        return reasons_to_wait(self, REPO, 7, "ilmar-bot")


@pytest.fixture
def github() -> GitHub:
    return GitHub()


def test_a_routine_change_would_merge(github: GitHub) -> None:
    assert github.reasons() == []


# -- who opened it ---------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"body": None},
        {"user": {"login": "someone"}},
        {"head": {"ref": "feature", "sha": SHA, "repo": {"full_name": REPO}}},
        {"head": {"ref": "ilmar/task-7", "sha": SHA, "repo": {"full_name": "someone/ilmar"}}},
        {"head": {"ref": "ilmar/task-7", "sha": SHA, "repo": None}},  # a deleted fork
    ],
)
def test_a_pull_request_ilmar_did_not_open_waits(github: GitHub, change: dict[str, Any]) -> None:
    github.pull |= change
    assert github.reasons() == ["not opened by Ilmar"]


def test_an_unknown_login_matches_no_author(github: GitHub) -> None:
    github.pull["user"] = {"login": ""}
    assert reasons_to_wait(github, REPO, 7, "") == ["not opened by Ilmar"]


def test_the_marker_and_branch_prefix_are_the_ones_ilmar_uses() -> None:
    assert merge_rule.MARKER == source_control.MARKER
    assert branch_name(TaskRef("github", "o/r#7")).startswith(merge_rule.BRANCH_PREFIX)


# -- state, base and age ---------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"draft": True}, "closed or a draft"),
        ({"state": "closed"}, "closed or a draft"),
        ({"base": {"ref": "other"}}, "not for main"),
    ],
)
def test_state_and_base(github: GitHub, change: dict[str, Any], reason: str) -> None:
    github.pull |= change
    assert github.reasons() == [reason]


@pytest.mark.parametrize("behind", [1, None])
def test_one_behind_main_waits(github: GitHub, behind: int | None) -> None:
    github.behind = behind
    assert github.reasons() == ["not up to date with main"]


def test_a_push_while_it_is_read_waits(github: GitHub) -> None:
    github.sha_at_the_end = "b" * 40
    assert github.reasons() == ["it changed while it was read"]


# -- checks ----------------------------------------------------------------------


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "skipped", "neutral", None])
def test_a_check_that_is_not_green_waits(github: GitHub, conclusion: str | None) -> None:
    github.runs[0]["conclusion"] = conclusion
    assert github.reasons() == [f"checks not green: `{CI_CHECKS[0]}`"]


def test_ci_that_never_started_waits(github: GitHub) -> None:
    github.runs = []
    assert len(github.reasons()) == 1
    assert github.reasons()[0].startswith("checks missing: ")


def test_another_app_cannot_stand_in_for_ci(github: GitHub) -> None:
    github.runs[0]["app"] = {"slug": "other"}
    assert github.reasons() == [f"checks missing: `{CI_CHECKS[0]}`"]


def test_an_extra_check_or_status_must_be_green_too(github: GitHub) -> None:
    github.runs.append({"name": "Extra", "conclusion": "failure", "app": {"slug": "other"}})
    github.statuses.append({"context": "legacy", "state": "pending"})
    assert github.reasons() == ["checks not green: `Extra`, `legacy`"]


def test_a_failure_on_a_later_page_is_seen(github: GitHub) -> None:
    github.runs += [{"name": f"x{i}", "conclusion": "success"} for i in range(150)]
    github.runs.append({"name": "late", "conclusion": "failure"})
    assert github.reasons() == ["checks not green: `late`"]


def test_the_expected_checks_are_the_jobs_of_ci() -> None:
    versions = re.findall(r'"([\d.]+)"', re.findall(r"python-version: \[(.*)\]", CI)[0])
    parts = re.findall(r"^ +- part: (\w+)$", CI, re.M)
    names = re.findall(r"^    name: (.+)$", CI, re.M)
    expected = [
        name.replace(slot, value)
        for name in names
        for slot, values in (
            ("${{ matrix.python-version }}", versions),
            ("${{ matrix.part }}", parts),
            ("", [""]),
        )
        if (slot and slot in name) or (not slot and "${{" not in name)
        for value in values
    ]
    assert len(names) == len(re.findall(r"^  [\w-]+:$", CI.split("\njobs:\n", 1)[1], re.M))
    assert sorted(CI_CHECKS) == sorted(expected)


# -- files -----------------------------------------------------------------------


@pytest.mark.parametrize("entry", LISTED_PATHS)
def test_every_listed_path_exists_and_waits(github: GitHub, entry: str) -> None:
    """A listed file that moved would otherwise drop off the list unnoticed."""
    assert (ROOT / entry).is_dir() if entry.endswith("/") else (ROOT / entry).is_file()
    path = f"{entry}new" if entry.endswith("/") else entry
    github.files = [changed(path)]
    assert github.reasons() == [f"listed paths: `{path}`"]


@pytest.mark.parametrize(
    "path", ["AGENTS.md", "docs/CLAUDE.md", "src/.claude/settings.json", "tests/.mcp.json"]
)
def test_agent_instructions_are_listed_at_any_depth(path: str) -> None:
    assert is_listed(path)


@pytest.mark.parametrize(
    "path", ["src/ilmar/core/worker.py", "docs/deploy/a.md", "src/ilmar/domain/budget_view.py"]
)
def test_other_paths_are_not_listed(path: str) -> None:
    assert not is_listed(path)


def test_moving_a_listed_file_away_waits(github: GitHub) -> None:
    old = "src/ilmar/core/kill_switch.py"
    github.files = [changed("src/ilmar/core/other.py", "renamed", previous_filename=old)]
    assert github.reasons() == [f"listed paths: `{old}`"]


@pytest.mark.parametrize(
    ("file", "edits"),
    [
        (changed("tests/a.py", "added", deletions=0), False),
        (changed("tests/a.py", deletions=0), False),  # lines were only added
        (changed("tests/a.py", "renamed", previous_filename="scripts/a.py"), False),
        (changed("src/tests/a.py"), False),
        (changed("tests/a.py"), True),
        (changed("tests/a.py", "removed"), True),
        (changed("tests/b.py", "renamed", previous_filename="tests/a.py", deletions=0), True),
        (changed("old/a.py", "renamed", previous_filename="tests/a.py", deletions=0), True),
        (changed("tests/a.bin", additions=0, deletions=0), True),  # binary, or a mode change
        (changed("tests/a.py", "something new", deletions=0), True),
        ({"filename": "tests/a.py", "status": "modified"}, True),
    ],
)
def test_existing_tests(file: dict[str, Any], edits: bool) -> None:
    assert edits_a_test(file) is edits


def test_a_changed_test_waits(github: GitHub) -> None:
    github.files.append(changed("tests/unit/test_worker.py"))
    assert github.reasons() == ["changes existing tests: `tests/unit/test_worker.py`"]


def test_a_listed_file_on_a_later_page_is_seen(github: GitHub) -> None:
    github.files = [changed(f"docs/{i}.md") for i in range(120)] + [changed("deploy/x")]
    assert github.reasons() == ["listed paths: `deploy/x`"]


@pytest.mark.parametrize("count", [0, 3])
def test_an_incomplete_file_list_waits(github: GitHub, count: int) -> None:
    github.changed_files = count  # GitHub lists at most 3000 files
    assert github.reasons() == ["the list of changed files is empty or incomplete"]


def test_a_path_cannot_write_markup_into_the_report(github: GitHub) -> None:
    github.files = [changed("deploy/a`|<b>\n::error::[x](y)é")]
    assert github.reasons() == ["listed paths: `deploy/a???b????error???x?(y)?`"]


# -- the run ---------------------------------------------------------------------


def environment(tmp_path: Path) -> dict[str, str]:
    return {
        "GITHUB_REPOSITORY": REPO,
        "ILMAR_LOGIN": "ilmar-bot",
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
    }


def must_not_merge(*_: object) -> None:
    raise AssertionError("merged")


def run(api: merge_rule.Api, tmp_path: Path, *argv: str, merge: Any = must_not_merge) -> int:
    return merge_rule.main(argv, api, environment(tmp_path), merge)


def test_the_report_names_each_open_pull_request(github: GitHub, tmp_path: Path) -> None:
    assert run(github, tmp_path) == 0
    text = (tmp_path / "summary.md").read_text()
    assert "nothing was merged" in text
    assert "| #7 | would merge | every condition holds |" in text


def test_an_unreadable_answer_fails_the_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(lambda _path: {"message": "?"}, tmp_path) == 1
    assert "could not decide" in capsys.readouterr().err
    assert not (tmp_path / "summary.md").exists()


def test_the_rule_does_not_depend_on_code_that_can_merge_without_review() -> None:
    tree = ast.parse((ROOT / ".github" / "merge_rule.py").read_text())
    imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {str(n.module) for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert {name.split(".")[0] for name in imported} <= sys.stdlib_module_names


def job(name: str) -> str:
    return re.split(r"^  \w+:\n", WORKFLOW.split("\njobs:\n", 1)[1], flags=re.M)[
        ["report", "merge"].index(name) + 1
    ]


@pytest.mark.parametrize(
    ("name", "when", "writes", "command"),
    [
        ("report", "!=", set(), "python3 -I .github/merge_rule.py"),
        ("merge", "==", {"contents", "pull-requests"}, "python3 -I .github/merge_rule.py --merge"),
    ],
)
def test_only_the_job_that_must_be_turned_on_can_write(
    name: str, when: str, writes: set[str], command: str
) -> None:
    text = job(name)
    assert f"if: github.ref == 'refs/heads/main' && vars.ILMAR_MERGE {when} 'on'\n" in text
    granted = dict(re.findall(r"^      ([\w-]+): (read|write)$", text, re.M))
    assert set(granted) == {"contents", "pull-requests", "checks", "statuses"}
    assert {scope for scope, level in granted.items() if level == "write"} == writes
    assert re.findall(r"run: (.+)", text) == [command]


def test_the_workflow_has_these_two_jobs_and_never_takes_a_pull_requests_code() -> None:
    assert re.findall(r"^  (\w+):$", WORKFLOW.split("\njobs:\n", 1)[1], re.M) == ["report", "merge"]
    assert "permissions: {}" in WORKFLOW
    assert "secrets." not in WORKFLOW
    triggers = WORKFLOW.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert re.findall(r"^  (\w+):", triggers, re.M) == ["schedule", "workflow_dispatch"]
    assert "ref:" not in WORKFLOW  # the checkout takes main


# -- merging ---------------------------------------------------------------------


def test_it_merges_the_exact_commit_it_judged(github: GitHub, tmp_path: Path) -> None:
    merged: list[tuple[str, int, str]] = []
    assert run(github, tmp_path, "--merge", merge=lambda *a: merged.append(a)) == 0
    assert merged == [(REPO, 7, SHA)]
    text = (tmp_path / "summary.md").read_text()
    assert "merging is on" in text
    assert "| #7 | merged |" in text


def test_it_merges_nothing_that_waits(github: GitHub, tmp_path: Path) -> None:
    github.behind = 1
    assert run(github, tmp_path, "--merge") == 0  # the default merge fails the test
    assert "| #7 | waits | not up to date with main |" in (tmp_path / "summary.md").read_text()


def test_a_refused_merge_is_not_reported_as_merged(github: GitHub, tmp_path: Path) -> None:
    def refuse(*_: object) -> None:
        raise merge_rule.RuleError("the branch moved")

    assert run(github, tmp_path, "--merge", merge=refuse) == 1
    assert "| merged |" not in (tmp_path / "summary.md").read_text()


def test_the_merge_request_names_the_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[str, ...]] = []

    def answer(*arguments: str) -> dict[str, bool]:
        sent.append(arguments)
        return {"merged": len(sent) == 1}

    monkeypatch.setattr(merge_rule, "gh", answer)
    merge_rule.merge(REPO, 7, SHA)
    assert sent[0][:3] == (f"repos/{REPO}/pulls/7/merge", "--method", "PUT")
    assert f"sha={SHA}" in sent[0]
    with pytest.raises(merge_rule.RuleError, match="not merged"):
        merge_rule.merge(REPO, 7, SHA)

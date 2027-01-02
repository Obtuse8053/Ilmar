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


PATCH = "@@ -1,2 +1,4 @@\n import re\n-old = 1\n+new = 1\n+more = 2\n+most = 3"


def changed(name: str, status: str = "modified", **more: Any) -> dict[str, Any]:
    counts = {"additions": 3, "deletions": 1, "patch": PATCH}
    return {"filename": name, "status": status, **counts, **more}


def adding(line: str, name: str = "src/ilmar/core/worker.py") -> dict[str, Any]:
    return changed(name, additions=1, patch=f"@@ -1 +1,2 @@\n import re\n+{line}")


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
    parts = re.findall(r"^ +- part: (\w+)$", CI, re.MULTILINE)
    names = re.findall(r"^    name: (.+)$", CI, re.MULTILINE)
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
    assert len(names) == len(re.findall(r"^  [\w-]+:$", CI.split("\njobs:\n", 1)[1], re.MULTILINE))
    assert sorted(CI_CHECKS) == sorted(expected)


# -- files -----------------------------------------------------------------------


@pytest.mark.parametrize("entry", LISTED_PATHS)
def test_every_listed_path_exists_and_waits(github: GitHub, entry: str) -> None:
    """A listed file that moved would otherwise drop off the list unnoticed."""
    assert (ROOT / entry).is_dir() if entry.endswith("/") else (ROOT / entry).is_file()
    path = f"{entry}new" if entry.endswith("/") else entry
    github.files = [changed(path, "added", deletions=0)]
    assert github.reasons() == [f"listed paths: `{path}`"]


@pytest.mark.parametrize(
    "path", ["AGENTS.md", "docs/CLAUDE.md", "src/.claude/settings.json", "tests/.mcp.json"]
)
def test_agent_instructions_are_listed_at_any_depth(path: str) -> None:
    assert is_listed(path)


@pytest.mark.parametrize(
    "path",
    ["ruff.toml", "tests/.ruff.toml", "mypy.ini", "src/pyproject.toml", "tests/unit/conftest.py"],
)
def test_the_settings_of_the_checks_are_listed_at_any_depth(path: str) -> None:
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


def edited(old: str, new: str, *, below: str = "", **more: Any) -> dict[str, Any]:
    """An existing test file where ``new`` stands in the place of ``old``."""
    gone, added = old.split("\n") if old else [], new.split("\n") if new else []
    lines = [f"@@ -1,9 +1,9 @@{below}", " import re", *(f"-{x}" for x in gone)]
    lines += [*(f"+{x}" for x in added), " "]
    counts = {"additions": len(added), "deletions": len(gone), "patch": "\n".join(lines)}
    return changed("tests/unit/test_a.py", **{**counts, **more})


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("from a import b", "from a import b, c"),
        ("from a import b, c", "from a import (\n    b,\n    c,\n    d,\n)"),
        ("from a import (\n    b,\n)", "from a import b, c"),
        ("from a import b as x", "import os\nfrom a import b as x, c"),
        ("from .a import b\nimport os", "import os\nfrom .a import b, c"),
    ],
)
def test_an_import_that_only_gains_names_would_merge(github: GitHub, old: str, new: str) -> None:
    github.files = [edited(old, new)]
    assert github.reasons() == []


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("from a import b, c", "from a import b"),  # a name is gone
        ("from a import b", ""),
        ("from a import b", "from x import b, c"),  # the same name from elsewhere
        ("from a import b", "from .a import b, c"),
        ("from a import b", "from a import c as b"),
        ("from a import b as x", "from a import b, x"),
        ("import a", "from a import a"),
        ("from a import b", "from a import b, c\nb = None"),  # more than an import
        ("from a import b", "from a import b, c; b = None"),
        ("from a import b\nlimit = 8", "from a import b, c\nlimit = 9"),
        ("assert f() == 1", "assert f() == 2"),
        ("# a comment", "import os"),
        ("    b,", "    b, c,"),  # one line of an import: it cannot be told
        ("    from a import b", "    from a import b, c"),  # inside a function
    ],
)
def test_any_other_change_to_a_line_of_a_test_waits(github: GitHub, old: str, new: str) -> None:
    github.files = [edited(old, new)]
    assert github.reasons() == ["changes existing tests: `tests/unit/test_a.py`"]


@pytest.mark.parametrize(
    "more",
    [
        {"below": " def test_a() -> None:"},  # text inside a test can look like an import
        {"patch": None},
        {"additions": 2},  # GitHub did not show every line
        {"deletions": 2},
        {"filename": "tests/unit/data.txt"},
        {"status": "renamed", "previous_filename": "tests/unit/test_b.py"},
    ],
)
def test_an_import_that_cannot_be_judged_waits(more: dict[str, Any]) -> None:
    assert not edits_a_test(edited("from a import b", "from a import b, c"))
    assert edits_a_test(edited("from a import b", "from a import b, c", **more))


def test_one_other_line_makes_a_change_of_imports_wait() -> None:
    file = edited("from a import b", "from a import b, c")
    second = "\n@@ -9,2 +9,2 @@ def test_a() -> None:\n x = 1\n-assert x == 1\n+assert x"
    assert edits_a_test({**file, "additions": 2, "deletions": 2, "patch": file["patch"] + second})


def test_a_changed_test_waits(github: GitHub) -> None:
    github.files.append(changed("tests/unit/test_worker.py"))
    assert github.reasons() == ["changes existing tests: `tests/unit/test_worker.py`"]


@pytest.mark.parametrize(
    "line",
    [
        "x = f()  # noqa",
        "x = f()  #NOQA: S603 - a reason",
        "x = f()  # why # noqa: E501",
        "x = f()  # type: ignore[arg-type]",
        "x = f()  #type:ignore",
        "# ruff: noqa: F401",
        "# ruff: disable[E501]",
        "# flake8: noqa",
        "# mypy: ignore-errors",
        "@no_type_check",
    ],
)
@pytest.mark.parametrize("name", ["src/ilmar/core/worker.py", "tests/unit/test_new.py", "a.pyi"])
def test_a_change_that_silences_a_check_waits(github: GitHub, line: str, name: str) -> None:
    github.files = [{**adding(line, name), "deletions": 0}]
    assert github.reasons() == [f"may silence a check: `{name}`"]


@pytest.mark.parametrize(
    "file",
    [
        adding("x = f()  # fmt: skip"),
        adding("x = f()  # the type: ignored here"),
        adding("Do not write # noqa.", "docs/a.md"),
        # A silencer that was there before, or that is removed.
        changed("src/a.py", additions=1, patch="@@ -1,2 +1,2 @@\n f()  # noqa\n-g()  # noqa\n+g()"),
        # Moved without a changed line: GitHub then sends no patch.
        {"filename": "src/b.py", "status": "renamed", "previous_filename": "src/a.py",
         "additions": 0, "deletions": 0},
    ],
)  # fmt: skip
def test_a_change_that_silences_nothing_would_merge(github: GitHub, file: dict[str, Any]) -> None:
    github.files = [file]
    assert github.reasons() == []


@pytest.mark.parametrize("patch", [None, "", "@@ -1 +1,2 @@\n+only = 1"])
def test_lines_that_github_does_not_show_wait(github: GitHub, patch: str | None) -> None:
    github.files = [changed("src/ilmar/core/worker.py", patch=patch)]
    assert github.reasons() == ["may silence a check: `src/ilmar/core/worker.py`"]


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


def must_not_update(*_: object) -> None:
    raise AssertionError("updated")


def must_not_rerun(*_: object) -> None:
    raise AssertionError("started again")


def must_not_close(*_: object) -> None:
    raise AssertionError("closed")


def run(
    api: merge_rule.Api,
    tmp_path: Path,
    *argv: str,
    merge: Any = must_not_merge,
    update: Any = must_not_update,
    close: Any = must_not_close,
    rerun: Any = must_not_rerun,
) -> int:
    return merge_rule.main(argv, api, environment(tmp_path), merge, update, close, rerun)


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
    return re.split(r"^  \w+:\n", WORKFLOW.split("\njobs:\n", 1)[1], flags=re.MULTILINE)[
        ["report", "merge"].index(name) + 1
    ]


@pytest.mark.parametrize(
    ("name", "when", "writes", "command"),
    [
        ("report", "!=", set(), "python3 -I .github/merge_rule.py"),
        (
            "merge",
            "==",
            {"contents", "pull-requests", "actions", "issues"},
            "python3 -I .github/merge_rule.py --merge",
        ),
    ],
)
def test_only_the_job_that_must_be_turned_on_can_write(
    name: str, when: str, writes: set[str], command: str
) -> None:
    text = job(name)
    assert f"if: github.ref == 'refs/heads/main' && vars.ILMAR_MERGE {when} 'on'\n" in text
    granted = dict(re.findall(r"^      ([\w-]+): (read|write)\b", text, re.MULTILINE))
    assert set(granted) == {"contents", "pull-requests", "checks", "statuses"} | writes
    assert {scope for scope, level in granted.items() if level == "write"} == writes
    assert re.findall(r"run: (.+)", text) == [command]


def test_the_workflow_has_these_two_jobs_and_never_takes_a_pull_requests_code() -> None:
    assert re.findall(r"^  (\w+):$", WORKFLOW.split("\njobs:\n", 1)[1], re.MULTILINE) == [
        "report",
        "merge",
    ]
    assert "permissions: {}" in WORKFLOW
    assert "secrets." not in WORKFLOW
    triggers = WORKFLOW.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert re.findall(r"^  (\w+):", triggers, re.MULTILINE) == [
        "workflow_run",
        "schedule",
        "workflow_dispatch",
    ]
    assert f"workflows: [{re.findall('^name: (.+)$', CI, re.MULTILINE)[0]}]" in triggers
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
    github.pull["draft"] = True
    assert run(github, tmp_path, "--merge") == 0  # the default merge fails the test
    assert "| #7 | waits | closed or a draft |" in (tmp_path / "summary.md").read_text()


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


# -- bringing a change up to date ------------------------------------------------


def test_a_change_that_is_only_behind_is_updated(github: GitHub, tmp_path: Path) -> None:
    github.behind = 1
    done: list[tuple[object, ...]] = []
    code = run(
        github,
        tmp_path,
        "--merge",
        update=lambda *a: done.append(("update", *a)),
        rerun=lambda *a: done.append(("rerun", *a)),
    )
    assert code == 0
    assert done == [("update", REPO, 7, SHA, "ilmar/task-7"), ("rerun", REPO, 7)]
    assert (
        "| #7 | waits | not up to date with main: updated" in (tmp_path / "summary.md").read_text()
    )


def test_the_report_alone_updates_nothing(github: GitHub, tmp_path: Path) -> None:
    github.behind = 1
    assert run(github, tmp_path) == 0  # the default update fails the test


@pytest.mark.parametrize(
    "change",
    [{"draft": True}, {"user": {"login": "someone"}}, {"base": {"ref": "other"}}],
)
def test_a_change_that_would_wait_anyway_is_not_updated(
    github: GitHub, tmp_path: Path, change: dict[str, Any]
) -> None:
    github.behind = 1
    github.pull |= change
    assert run(github, tmp_path, "--merge") == 0


def test_a_change_with_red_checks_or_listed_files_is_not_updated(
    github: GitHub, tmp_path: Path
) -> None:
    github.behind = 1
    github.runs[0]["conclusion"] = "failure"
    assert run(github, tmp_path, "--merge") == 0
    github.runs[0]["conclusion"] = "success"
    github.files = [changed("deploy/x")]
    assert run(github, tmp_path, "--merge") == 0


def test_one_update_a_run(github: GitHub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pulls = [{**github.pull, "number": n} for n in (7, 8)]
    monkeypatch.setattr(merge_rule, "reasons_to_wait", lambda *_: [merge_rule.BEHIND])
    updated: list[int] = []

    def rerun(_repository: str, number: int) -> None:
        assert updated == [number] == [7]
        raise merge_rule.RuleError("CI did not finish")  # the hourly run goes on with it

    def update(*a: Any) -> None:
        updated.append(a[1])

    assert run(lambda _: pulls, tmp_path, "--merge", update=update, rerun=rerun) == 0
    assert updated == [7]


def test_a_failed_update_does_not_stop_the_others(
    github: GitHub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pulls = [{**github.pull, "number": n} for n in (7, 8)]
    monkeypatch.setattr(merge_rule, "reasons_to_wait", lambda *_: [merge_rule.BEHIND])

    def update(_repository: str, number: int, *_: object) -> None:
        if number == 7:
            raise merge_rule.RuleError("merge conflict")

    again: list[int] = []
    code = run(
        lambda _: pulls, tmp_path, "--merge", update=update, rerun=lambda *a: again.append(a[1])
    )
    assert code == 0
    assert again == [8]
    text = (tmp_path / "summary.md").read_text()
    assert "| #7 | waits | not up to date with main, and it could not be updated |" in text
    assert "| #8 | waits | not up to date with main: updated, CI runs again |" in text


def test_ci_starts_only_after_the_branch_moved(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[str, ...]] = []
    heads = [SHA, SHA, "b" * 40]

    def answer(*arguments: str) -> Any:
        sent.append(arguments)
        return {"head": {"sha": heads.pop(0)}} if len(arguments) == 1 else None

    monkeypatch.setattr(merge_rule, "gh", answer)
    merge_rule.update(REPO, 7, SHA, "ilmar/task-7", lambda _: None)
    pull = f"repos/{REPO}/pulls/7"
    assert [a[0] for a in sent] == [
        f"{pull}/update-branch",
        *[pull] * 3,
        f"repos/{REPO}/actions/workflows/ci.yml/dispatches",
    ]
    assert f"expected_head_sha={SHA}" in sent[0]
    assert "ref=ilmar/task-7" in sent[-1]


def test_a_branch_that_never_moves_starts_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[str, ...]] = []

    def answer(*arguments: str) -> Any:
        sent.append(arguments)
        return {"head": {"sha": SHA}}

    monkeypatch.setattr(merge_rule, "gh", answer)
    with pytest.raises(merge_rule.RuleError, match="did not move"):
        merge_rule.update(REPO, 7, SHA, "ilmar/task-7", lambda _: None)
    assert not any("dispatches" in a[0] for a in sent)


def ci_answers(
    monkeypatch: pytest.MonkeyPatch, polls: list[list[dict[str, Any]] | None]
) -> list[tuple[str, ...]]:
    """``polls``: the check runs at each look, or None when GitHub gives no answer."""
    sent: list[tuple[str, ...]] = []

    def answer(*arguments: str) -> Any:
        sent.append(arguments)
        if "/check-runs" in arguments[0]:
            if (runs := polls.pop(0) if len(polls) > 1 else polls[0]) is None:
                raise merge_rule.RuleError("no answer")
            return {"check_runs": runs}
        return {"head": {"sha": SHA}} if len(arguments) == 1 else None

    monkeypatch.setattr(merge_rule, "gh", answer)
    return sent


def test_the_rule_starts_again_when_ci_has_finished(monkeypatch: pytest.MonkeyPatch) -> None:
    done = [{"name": n, "status": "completed"} for n in CI_CHECKS]
    running = [*done[1:], {"name": CI_CHECKS[0], "status": "in_progress"}]
    sent = ci_answers(monkeypatch, [[], None, done[1:], running, done])
    waited: list[float] = []
    merge_rule.rerun(REPO, 7, waited.append)
    assert len(waited) == 5
    started = [a for a in sent if len(a) > 1]
    assert [a[0] for a in started] == [
        f"repos/{REPO}/actions/workflows/merge-rule.yml/dispatches",
    ]
    assert "ref=main" in started[0]
    assert "workflow_dispatch:" in WORKFLOW


def test_ci_that_never_finishes_starts_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = ci_answers(monkeypatch, [[]])
    waited: list[float] = []
    with pytest.raises(merge_rule.RuleError, match="did not finish"):
        merge_rule.rerun(REPO, 7, waited.append)
    assert not any(len(a) > 1 for a in sent)
    (minutes,) = re.findall(r"timeout-minutes: (\d+)", job("merge"))
    assert sum(waited) + 300 < int(minutes) * 60  # the job outlives its longest wait


def test_ci_can_be_started_by_the_rule() -> None:
    triggers = CI.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert "workflow_dispatch" in re.findall(r"^  (\w+):", triggers, re.MULTILINE)


# -- closing the finished task ---------------------------------------------------


def ilmars_text(task: str = f"{REPO}#5", closes: str = "Closes #5\n", before: str = "Text") -> str:
    """As ``source_control.upsert_change_request`` writes it."""
    return f"{before}\n\n---\nTask: `{task}`\n{closes}\n{merge_rule.MARKER}\n"


def test_a_merge_closes_the_finished_task(github: GitHub, tmp_path: Path) -> None:
    github.pull["body"] = ilmars_text()
    done: list[tuple[object, ...]] = []
    code = run(
        github,
        tmp_path,
        "--merge",
        merge=lambda *a: done.append(("merge", *a)),
        close=lambda *a: done.append(("close", *a)),
    )
    assert code == 0
    assert done == [("merge", REPO, 7, SHA), ("close", REPO, 5)]


def test_nothing_is_closed_without_a_merge(github: GitHub, tmp_path: Path) -> None:
    github.pull |= {"body": ilmars_text(), "draft": True}
    assert run(github, tmp_path, "--merge") == 0  # the default close fails the test


@pytest.mark.parametrize(
    "body",
    [
        f"Text\n\n{merge_rule.MARKER}\n",
        ilmars_text(task="someone/other#5"),
        ilmars_text(closes=""),
        ilmars_text(closes="Closes #6\n"),  # not the task that it names
        ilmars_text(closes="", before=f"Task: `{REPO}#9`\nCloses #9"),  # the agent wrote it
        ilmars_text() + "more",
    ],
)
def test_only_ilmars_own_last_lines_name_the_task(body: str) -> None:
    assert merge_rule.finished_task({"body": body}, REPO) is None


def test_the_agents_text_cannot_name_another_task() -> None:
    before = ilmars_text(task=f"{REPO}#9", closes="Closes #9\n")
    assert merge_rule.finished_task({"body": ilmars_text(before=before)}, REPO) == 5
    windows = ilmars_text().replace("\n", "\r\n")  # GitHub may answer with these
    assert merge_rule.finished_task({"body": windows}, REPO) == 5


def test_a_task_that_cannot_be_closed_does_not_undo_the_merge(
    github: GitHub, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    github.pull["body"] = ilmars_text()

    def refuse(*_: object) -> None:
        raise merge_rule.RuleError("no access")

    assert run(github, tmp_path, "--merge", merge=lambda *_: None, close=refuse) == 0
    assert "| #7 | merged |" in (tmp_path / "summary.md").read_text()
    assert "task #5 is still open" in capsys.readouterr().err

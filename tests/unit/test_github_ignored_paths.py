# SPDX-License-Identifier: Apache-2.0
"""freeze_candidate leaves out what the base revision's .gitignore files ignore (#98)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ilmar.adapters.github import GitHubClient
from ilmar.adapters.github.source_control import GitHubSourceControl
from ilmar.domain.changes import RepositoryRef
from ilmar.domain.errors import CandidateRejectedError

from fake_github import TOKEN, FakeGitHub
from git_support import PlainGit, write_files

REPO = RepositoryRef("github", "owner/repo")
BRANCH = "ilmar/task-1"


def _setup(tmp: Path, files: dict[str, str]) -> tuple[GitHubSourceControl, Path, str]:
    """A remote whose main branch holds ``files``; a fresh workspace of it and its base."""
    human = PlainGit(tmp / "human-home")
    bare = tmp / "remotes" / "owner" / "repo.git"
    bare.parent.mkdir(parents=True)
    human("init", "--quiet", "--bare", str(bare), cwd=tmp)
    seed = tmp / "seed"
    seed.mkdir()
    human("init", "--quiet", cwd=seed)
    write_files(seed, files)
    human("add", "-A", "--force", cwd=seed)
    human("commit", "--quiet", "-m", "base", cwd=seed)
    human("push", "--quiet", str(bare), "HEAD:refs/heads/main", cwd=seed)
    provider = GitHubSourceControl(
        GitHubClient(TOKEN, transport=FakeGitHub("owner/repo")),
        token=TOKEN,
        state_dir=tmp / "coordinator",
        git_base_url=f"file://{tmp / 'remotes'}",
        allowed_protocols=("file",),
    )
    workspace = tmp / "ws"
    base = provider.checkout(REPO, base_branch="main", branch=BRANCH, destination=workspace)
    return provider, workspace, base


def _published(provider: GitHubSourceControl, revision: str, tmp: Path) -> set[str]:
    out = tmp / f"out-{os.urandom(4).hex()}"
    provider.checkout_revision(REPO, revision=revision, destination=out)
    return {p.relative_to(out).as_posix() for p in out.rglob("*") if not p.is_dir()}


def _freeze(provider: GitHubSourceControl, workspace: Path, base: str) -> str:
    return provider.freeze_candidate(
        REPO, base_revision=base, workspace=workspace, message="m"
    ).revision


def test_an_ignored_directory_is_left_out(tmp_path: Path) -> None:
    tmp = tmp_path.resolve()
    provider, ws, base = _setup(tmp, {".gitignore": ".mypy_cache/\n", "a.py": "x\n"})
    write_files(ws, {".mypy_cache/3.12/a.json": "{}", "b.py": "y\n", "mypy_cache": "file\n"})
    candidate = provider.freeze_candidate(REPO, base_revision=base, workspace=ws, message="m")
    assert candidate.changed_paths == ("b.py", "mypy_cache")
    assert _published(provider, candidate.revision, tmp) == {
        ".gitignore",
        "a.py",
        "b.py",
        "mypy_cache",
    }


def test_a_nested_gitignore_applies_below_its_directory_only(tmp_path: Path) -> None:
    tmp = tmp_path.resolve()
    provider, ws, base = _setup(tmp, {"sub/.gitignore": "*.tmp\n", "sub/a": "a\n"})
    write_files(ws, {"sub/x.tmp": "1", "sub/deep/y.tmp": "2", "top.tmp": "3"})
    files = _published(provider, _freeze(provider, ws, base), tmp)
    assert files == {"sub/.gitignore", "sub/a", "top.tmp"}


def test_a_negated_pattern_keeps_the_path(tmp_path: Path) -> None:
    tmp = tmp_path.resolve()
    provider, ws, base = _setup(tmp, {".gitignore": "*.log\n!keep.log\n"})
    write_files(ws, {"drop.log": "1", "keep.log": "2", "d/keep.log": "3", "d/other.log": "4"})
    files = _published(provider, _freeze(provider, ws, base), tmp)
    assert files == {".gitignore", "keep.log", "d/keep.log"}


def test_a_tracked_file_that_matches_a_pattern_is_kept(tmp_path: Path) -> None:
    tmp = tmp_path.resolve()
    provider, ws, base = _setup(
        tmp, {".gitignore": "*.lock\nbuild/\n", "deps.lock": "v1\n", "build/keep.txt": "k\n"}
    )
    write_files(ws, {"deps.lock": "v2\n", "build/keep.txt": "k2\n", "build/new.txt": "n\n"})
    candidate = provider.freeze_candidate(REPO, base_revision=base, workspace=ws, message="m")
    assert candidate.changed_paths == ("build/keep.txt", "deps.lock")
    out = tmp / "out"
    provider.checkout_revision(REPO, revision=candidate.revision, destination=out)
    assert (out / "deps.lock").read_text() == "v2\n"
    assert not (out / "build" / "new.txt").exists()


def test_a_tracked_file_that_is_deleted_stays_deleted(tmp_path: Path) -> None:
    tmp = tmp_path.resolve()
    provider, ws, base = _setup(tmp, {".gitignore": "*.lock\n", "deps.lock": "v1\n"})
    (ws / "deps.lock").unlink()
    candidate = provider.freeze_candidate(REPO, base_revision=base, workspace=ws, message="m")
    assert candidate.changed_paths == ("deps.lock",)


def test_a_gitignore_the_agent_changed_does_not_decide(tmp_path: Path) -> None:
    tmp = tmp_path.resolve()
    provider, ws, base = _setup(tmp, {".gitignore": "cache/\n"})
    # The agent un-ignores cache/, ignores secret.txt, and adds a nested one.
    write_files(
        ws,
        {
            ".gitignore": "secret.txt\n",
            "cache/blob": "c",
            "secret.txt": "s",
            "sub/.gitignore": "*\n",
            "sub/file": "f",
        },
    )
    files = _published(provider, _freeze(provider, ws, base), tmp)
    assert files == {".gitignore", "secret.txt", "sub/.gitignore", "sub/file"}
    out = tmp / "check"
    provider.checkout_revision(REPO, revision=_freeze(provider, ws, base), destination=out)
    assert (out / ".gitignore").read_text() == "secret.txt\n"  # its edit is still content


def test_a_project_without_gitignore_keeps_everything(tmp_path: Path) -> None:
    tmp = tmp_path.resolve()
    provider, ws, base = _setup(tmp, {"a.py": "x\n"})
    write_files(ws, {".mypy_cache/x": "1", "b.log": "2"})
    files = _published(provider, _freeze(provider, ws, base), tmp)
    assert files == {"a.py", ".mypy_cache/x", "b.log"}


def test_names_are_matched_literally(tmp_path: Path) -> None:
    tmp = tmp_path.resolve()
    provider, ws, base = _setup(tmp, {".gitignore": "*.log\n"})
    names = [":(exclude)x.log", ":(glob)y", ":/z.log", "*", ":!a", "[ab].txt", "#hash", "a\\b.log"]
    write_files(ws, {name: name for name in names})
    files = _published(provider, _freeze(provider, ws, base), tmp)
    assert files == {".gitignore", ":(glob)y", "*", ":!a", "[ab].txt", "#hash"}


@pytest.mark.parametrize("name", [".GIT", ".Git"])
def test_rejections_still_apply_inside_an_ignored_directory(tmp_path: Path, name: str) -> None:
    tmp = tmp_path.resolve()
    provider, ws, base = _setup(tmp, {".gitignore": "cache/\n"})
    (ws / "cache" / name).mkdir(parents=True)
    with pytest.raises(CandidateRejectedError, match="nested repository"):
        _freeze(provider, ws, base)


def test_special_files_are_still_rejected_inside_an_ignored_directory(tmp_path: Path) -> None:
    tmp = tmp_path.resolve()
    provider, ws, base = _setup(tmp, {".gitignore": "cache/\n"})
    (ws / "cache").mkdir()
    os.mkfifo(ws / "cache" / "pipe")
    with pytest.raises(CandidateRejectedError, match="special file"):
        _freeze(provider, ws, base)


def test_the_result_is_deterministic(tmp_path: Path) -> None:
    tmp = tmp_path.resolve()
    provider, ws, base = _setup(tmp, {".gitignore": "cache/\n*.o\n"})
    write_files(ws, {"cache/a": "1", "x.o": "2", "src/y.c": "3"})
    assert _freeze(provider, ws, base) == _freeze(provider, ws, base)

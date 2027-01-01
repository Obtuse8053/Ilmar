# SPDX-License-Identifier: Apache-2.0
"""``ilmar project`` with stand-in images and sandboxes (ADR-0049)."""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import io
import json
import tomllib
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ilmar import cli_project
from ilmar.adapters.podman.images import Image
from ilmar.cli_project import OK, REFUSED, TRIAL_FAILED, Outcome
from ilmar.config import load_config
from ilmar.core.project_setup import fingerprint
from ilmar.domain.errors import ProviderError
from ilmar.domain.recipes import RUST
from ilmar.domain.verification import VerificationCommand

TEMPLATE = """
[ilmar]
state_dir = "{root}/old-state"
instance_id = "old"
[limits]
max_attempts = 2
max_concurrent_executions = 1
[autonomy]
mode = "supervised"
repository_id = 7
[adapters.task_provider]
kind = "github"
options = {{ repository = "someone/old", token_env = "GH" }}
[adapters.source_control]
kind = "github"
options = {{ repository = "someone/old", base_branch = "main", token_env = "GH" }}
[adapters.container_runtime]
kind = "podman"
options = {{ proxy_image = "docker.io/library/python@sha256:{digest}" }}
[adapters.agent_runner]
kind = "claude-code"
options = {{ image = "localhost/agent:1", api_key_env = "KEY", expected_version = "2.1.318" }}
[adapters.execution_store]
kind = "sqlite"
[verification]
image = "docker.io/library/python:3.12-alpine"
extra_protected_paths = ["old/"]
[[verification.commands]]
name = "old"
argv = ["old"]
[budget]
daily_usd = 12
monthly_usd = 24
reserve_per_execution_usd = 2
provider_cap_attested_usd = 10
kill_switch_file = "{root}/old-KILL"
"""


class FakeImages:
    def __init__(self) -> None:
        self.known = {"localhost/agent:1": self._image("agent")}
        self.contexts: dict[str, Mapping[str, str]] = {}
        self.stuck: set[str] = set()
        self.fail_build = ""

    @staticmethod
    def _image(seed: str) -> Image:
        value = "sha256:" + hashlib.sha256(seed.encode()).hexdigest()
        return Image(value, value)

    def find(self, reference: str) -> Image | None:
        name, at, digest = reference.partition("@")
        if at and reference not in self.known:
            matches = [i for r, i in self.known.items() if r.rpartition(":")[0] == name]
            return next((i for i in matches if i.digest == digest), None)
        return self.known.get(reference)

    def pull(self, reference: str) -> None:
        self.known[reference] = self._image(reference)

    def build(self, tag: str, files: Mapping[str, str]) -> Image:
        if self.fail_build and self.fail_build in tag:
            raise ProviderError("podman build failed")
        self.contexts[tag] = files
        self.known[tag] = self._image(tag + json.dumps(dict(files)))
        return self.known[tag]

    def remove(self, reference: str, *, force: bool = False) -> bool:
        if reference in self.stuck:
            raise ProviderError("in use")
        return self.known.pop(reference, None) is not None


class FakeSandbox:
    """Judges a directory by whether it holds a recipe's broken sample."""

    def __init__(self) -> None:
        self.blind = ""
        self.version = "2.1.318 (Claude Code)\n"
        self.directories: list[Path] = []

    def __call__(
        self, image: str, folder: Path, commands: Sequence[VerificationCommand]
    ) -> Outcome:
        self.directories.append(folder)
        if commands[0].name == "version":
            return Outcome({"version": 0}, self.version)
        exits = {}
        for command in commands:
            broken = RUST.broken[command.name]
            faulty = all(
                (folder / name).exists() and (folder / name).read_text() == text
                for name, text in broken.items()
            )
            exits[command.name] = 1 if faulty and command.name != self.blind else 0
        return Outcome(exits)


@dataclasses.dataclass
class World:
    root: Path
    images: FakeImages
    sandbox: FakeSandbox
    out: io.StringIO
    err: io.StringIO

    def run(self, *argv: str) -> int:
        parser = argparse.ArgumentParser()
        cli_project.add_parser(parser.add_subparsers())
        args = parser.parse_args(["project", *argv])
        return cli_project.run(
            args, out=self.out, err=self.err, images=self.images, sandbox=self.sandbox,
            now=lambda: datetime(2026, 1, 2, tzinfo=UTC),
        )  # fmt: skip

    def prepare(self, *more: str, repository: str = "someone/New_Thing") -> int:
        return self.run(
            "prepare", str(self.root / "repo"), "--repository", repository,
            "--like", str(self.root / "like.toml"), "--out", str(self.root / "out"),
            "--daily-usd", "4", "--monthly-usd", "10",
            "--state-dir", str(self.root / "state"), *more,
        )  # fmt: skip

    def proposal(self) -> dict[str, object]:
        data = json.loads((self.root / "out/proposal.json").read_text())
        assert isinstance(data, dict)
        return data

    def fingerprint(self) -> str:
        return self.out.getvalue().rpartition("Fingerprint: ")[2].split()[0]

    def approve(self, fingerprint: str | None = None, actor: str = "someone") -> int:
        return self.run("approve", str(self.root / "out"), "--as", actor,
                        "--to", str(self.root / "new.toml"),
                        "--fingerprint", fingerprint or self.fingerprint())  # fmt: skip

    def discard(self) -> int:
        return self.run("discard", str(self.root / "out"))


@pytest.fixture
def world(tmp_path: Path) -> World:
    root = tmp_path.resolve()
    (root / "like.toml").write_text(TEMPLATE.format(root=root, digest="a" * 64))
    (root / "repo").mkdir()
    (root / "repo/AGENTS.md").write_text("```sh\ncargo test --workspace\n```\n")
    return World(root, FakeImages(), FakeSandbox(), io.StringIO(), io.StringIO())


def test_one_command_and_one_approval_give_a_valid_configuration(world: World) -> None:
    assert world.prepare() == OK, world.err.getvalue()
    assert not (world.root / "new.toml").exists()
    assert sorted(p.name for p in (world.root / "out").iterdir()) == ["proposal.json"]
    assert world.approve() == OK, world.err.getvalue()
    path = world.root / "new.toml"
    config = load_config(path)
    assert path.stat().st_mode & 0o777 == 0o600
    assert config.instance_id == "new-thing"
    raw = tomllib.loads(path.read_text())
    assert raw["autonomy"] == {"mode": "manual"}
    assert "supervisor" not in raw
    assert "someone/old" not in path.read_text()
    assert "old/" not in path.read_text()
    policy = config.verification
    assert policy is not None
    assert [c.argv for c in policy.commands] == [c.argv for c in RUST.checks]
    assert all(c.required for c in policy.commands)
    assert "@sha256:" in policy.image


def test_the_repository_is_only_read(world: World) -> None:
    repo = world.root / "repo"
    (repo / "Cargo.toml").write_text("[workspace]\n")
    before = {p: p.read_bytes() for p in repo.iterdir()}
    assert world.prepare() == OK
    assert {p: p.read_bytes() for p in repo.iterdir()} == before
    assert repo not in world.sandbox.directories  # a copy is tried
    for context in world.images.contexts.values():
        assert "[workspace]" not in "".join(context.values())


@pytest.mark.parametrize("check", [c.name for c in RUST.checks])
def test_a_check_that_misses_its_fault_cannot_be_approved(world: World, check: str) -> None:
    world.sandbox.blind = check
    assert world.prepare() == TRIAL_FAILED
    assert "Fingerprint" not in world.out.getvalue()
    actual = fingerprint(world.proposal())
    assert world.approve(actual) == REFUSED
    assert not (world.root / "new.toml").exists()


def test_another_agent_version_fails_the_trial(world: World) -> None:
    world.sandbox.version = "2.1.3180 (Claude Code)"
    assert world.prepare() == TRIAL_FAILED


@pytest.mark.parametrize(
    "change",
    [
        lambda p: p.update(config=p["config"].replace("daily_usd = 4.0", "daily_usd = 9.0")),
        lambda p: p.update(repository="someone/else"),
        lambda p: p["images"]["agent"].update(id="sha256:" + "0" * 64),
        lambda p: p["trial"].pop(),
        lambda p: p.update(extra=1),
    ],
)
def test_any_change_after_the_summary_is_refused(
    world: World, change: Callable[[dict[str, object]], object]
) -> None:
    assert world.prepare() == OK
    proposal = world.proposal()
    change(proposal)
    (world.root / "out/proposal.json").write_text(json.dumps(proposal))
    assert world.approve() == REFUSED
    assert "fingerprint does not match" in world.err.getvalue()
    assert not (world.root / "new.toml").exists()


def test_a_replaced_image_is_refused(world: World) -> None:
    assert world.prepare() == OK
    tag = next(t for t in world.images.known if "-agent:" in t)
    world.images.build(tag, {"Containerfile": "FROM elsewhere"})
    assert world.approve() == REFUSED
    assert "not the one that was tried" in world.err.getvalue()


def test_approval_never_overwrites_and_happens_once(world: World) -> None:
    assert world.prepare() == OK
    (world.root / "new.toml").write_text("mine")
    assert world.approve() == REFUSED
    assert (world.root / "new.toml").read_text() == "mine"
    (world.root / "new.toml").unlink()
    assert world.approve() == OK
    (world.root / "new.toml").unlink()
    assert world.approve() == REFUSED


@pytest.mark.parametrize("actor", ["Not A Label", "", "UPPER"])
def test_an_approval_names_a_person(world: World, actor: str) -> None:
    assert world.prepare() == OK
    assert world.approve(actor=actor) == REFUSED


@pytest.mark.parametrize("approved", [False, True])
def test_discard_undoes_everything_and_prepare_can_run_again(world: World, approved: bool) -> None:
    before = dict(world.images.known), sorted(p.name for p in world.root.iterdir())
    for _ in range(2):
        assert world.prepare() == OK
        if approved:
            assert world.approve() == OK
        assert world.discard() == OK, world.err.getvalue()
        assert (dict(world.images.known), sorted(p.name for p in world.root.iterdir())) == before


def test_discard_keeps_a_base_image_that_was_there_before(world: World) -> None:
    world.images.pull(RUST.base_image)
    assert world.prepare() == OK
    assert world.discard() == OK
    assert RUST.base_image in world.images.known


def test_discard_refuses_what_was_used_or_changed(world: World) -> None:
    assert world.prepare() == OK
    assert world.approve() == OK
    images = dict(world.images.known)
    (world.root / "state").mkdir()
    assert world.discard() == REFUSED
    (world.root / "state").rmdir()
    (world.root / "new.toml").write_text("edited")
    assert world.discard() == REFUSED
    assert world.images.known == images
    assert (world.root / "new.toml").read_text() == "edited"


def test_discard_never_removes_an_image_ilmar_did_not_prepare(world: World) -> None:
    assert world.prepare() == OK
    proposal = world.proposal()
    proposal["tags"] = {"agent": "localhost/agent:1", "check": "localhost/agent:1"}
    (world.root / "out/proposal.json").write_text(json.dumps(proposal))
    assert world.discard() == REFUSED
    assert "localhost/agent:1" in world.images.known


def test_an_image_that_cannot_be_removed_leaves_the_proposal_for_another_try(world: World) -> None:
    assert world.prepare() == OK
    world.images.stuck = {next(t for t in world.images.known if "-check:" in t)}
    assert world.discard() == REFUSED
    world.images.stuck = set()
    assert world.discard() == OK


def test_a_failed_build_leaves_nothing_behind(world: World) -> None:
    before = dict(world.images.known)
    world.images.fail_build = "-agent"
    assert world.prepare() == REFUSED
    assert world.images.known == before
    assert not (world.root / "out").exists()


def test_a_preparation_that_was_killed_can_only_be_discarded(world: World) -> None:
    assert world.prepare() == OK
    proposal = world.proposal()
    keep = {k: proposal[k] for k in ("schema", "tags", "base_image", "base_fetched")}
    (world.root / "out/proposal.json").write_text(json.dumps(keep | {"complete": False}))
    assert world.approve("sha256:" + "0" * 64) == REFUSED
    assert world.discard() == OK


@pytest.mark.parametrize(
    "more",
    [
        ("--instance", "Bad Name"),
        ("--state-dir", "relative"),
        ("--base-branch", ""),
        ("--package", "x; rm"),
        ("--monthly-usd", "9"),  # below the attested provider cap
        ("--daily-usd", "nan"),
    ],
)
def test_a_bad_choice_is_refused_before_anything_is_built(
    world: World, more: tuple[str, ...]
) -> None:
    assert world.prepare(*more) == REFUSED
    assert not world.images.contexts
    assert not (world.root / "out").exists()


def test_a_bad_repository_name_or_a_used_instance_is_refused(world: World) -> None:
    assert world.prepare(repository='a/b"\nx') == REFUSED
    (world.root / "state").mkdir()
    assert world.prepare() == REFUSED
    assert not world.images.contexts


def test_a_failing_repository_is_a_note_and_not_a_failed_trial(world: World) -> None:
    repo = world.root / "repo"
    (repo / "Cargo.toml").write_text("[workspace]\n")
    (repo / "tests").mkdir()
    (repo / "tests/version.rs").write_text(RUST.broken["tests"]["tests/version.rs"])
    assert world.prepare() == OK
    assert "note  the repository as it is now" in world.out.getvalue()


def test_show_repeats_the_same_summary(world: World) -> None:
    assert world.prepare() == OK
    first = world.fingerprint()
    assert world.run("show", str(world.root / "out")) == OK
    assert world.fingerprint() == first

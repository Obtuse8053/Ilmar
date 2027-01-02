# SPDX-License-Identifier: Apache-2.0
"""``ilmar project``: prepare Ilmar for a new repository (ADR-0049, #211).

* ``prepare`` reads a checkout, builds a check image and an agent image, tries them in
  the normal sandbox and writes one proposal. It uses no model, no credential and no
  forge: a person clones the repository.
* ``show`` prints the summary again.
* ``approve`` writes the configuration, and only for the exact proposal whose
  fingerprint the person gives. Before that no configuration file exists.
* ``discard`` undoes all of it.

The coordinator never calls any of this. A prepared project runs in manual mode.

Exit codes: 0 done; 1 the trial failed, so it cannot be approved; 3 a configuration
problem, or refused.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TextIO

from ilmar.adapters.registry import plan
from ilmar.config import STANDARDS_FOLDER, IlmarConfig, load_config, parse_config
from ilmar.core.layout import WorkspaceLayout
from ilmar.core.project_setup import (
    Choices,
    Findings,
    Package,
    fingerprint,
    image_files,
    inspect_checkout,
    printable,
    project_config,
    render_toml,
)
from ilmar.core.safe_fs import ensure_directory
from ilmar.domain.errors import ConfigError, IlmarError
from ilmar.domain.events import Actor, ActorKind
from ilmar.domain.recipes import RECIPES, Recipe
from ilmar.domain.safety_controls import touched
from ilmar.domain.verification import VerificationCommand, VerificationPolicy
from ilmar.domain.workspace import ContainerSpec, NetworkPolicy, ResourceLimits, ResourceOwner

if TYPE_CHECKING:
    from ilmar.adapters.podman.images import Image  # adapters load only when used (ADR-0019)

OK, TRIAL_FAILED, REFUSED = 0, 1, 3
PROPOSAL, APPROVAL = "proposal.json", "approval.json"
SCHEMA = "ilmar.project/1"
_OWN_TAG = re.compile(r"localhost/ilmar-project-[a-z0-9-]+-(?:check|agent):\d{14}")
_COPY_IGNORED = (".git", "target", "node_modules", ".venv")


def add_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    project = commands.add_parser("project", help="prepare Ilmar for a new repository")
    actions = project.add_subparsers(dest="project_command", required=True)

    prepare = actions.add_parser(
        "prepare", help="work out, build and try what a repository needs; nothing is used yet"
    )
    prepare.add_argument("checkout", help="a clone of the repository; it is only read")
    prepare.add_argument("--repository", required=True, metavar="OWNER/NAME")
    prepare.add_argument(
        "--like",
        required=True,
        metavar="CONFIG",
        help="your working configuration: its adapters, prices, limits and credential source",
    )
    prepare.add_argument("--out", required=True, metavar="DIR", help="a new directory")
    prepare.add_argument("--daily-usd", required=True, type=float)
    prepare.add_argument("--monthly-usd", required=True, type=float)
    prepare.add_argument("--instance", help="default: the repository's name")
    prepare.add_argument("--state-dir", help="default: ~/.local/state/ilmar-<instance>")
    prepare.add_argument("--base-branch", default="main")
    prepare.add_argument(
        "--package",
        action="append",
        default=[],
        metavar="NAME[@VERSION]",
        help="also cache this registry package (repeatable)",
    )
    prepare.add_argument(
        "--protect", action="append", default=[], metavar="PATH",
        help="also hold back changes to this path for you (repeatable)",
    )  # fmt: skip

    show = actions.add_parser("show", help="print a proposal's summary")
    show.add_argument("directory")

    approve = actions.add_parser("approve", help="accept one exact proposal: writes the config")
    approve.add_argument("directory")
    approve.add_argument("--fingerprint", required=True, help="as `prepare` and `show` print it")
    approve.add_argument("--as", dest="actor", required=True, metavar="NAME")
    approve.add_argument("--to", required=True, metavar="CONFIG", help="a new file")

    discard = actions.add_parser("discard", help="undo a preparation: images, proposal, config")
    discard.add_argument("directory")


class Images(Protocol):
    def find(self, reference: str) -> Image | None: ...
    def pull(self, reference: str) -> None: ...
    def build(self, tag: str, files: Mapping[str, str]) -> Image: ...
    def remove(self, reference: str, *, force: bool = False) -> bool: ...


@dataclass(frozen=True, slots=True)
class Outcome:
    """How each command of one sandbox ended: its exit code, ``None`` for a timeout."""

    exits: Mapping[str, int | None]
    output: str = ""


Sandbox = Callable[[str, Path, Sequence[VerificationCommand]], Outcome]
"""Run commands in a fresh sandbox of an image, on a directory under the work root."""


def run(
    args: argparse.Namespace,
    *,
    out: TextIO | None = None,
    err: TextIO | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    images: Images | None = None,
    sandbox: Sandbox | None = None,
) -> int:
    out, err = out or sys.stdout, err or sys.stderr
    if images is None:
        from ilmar.adapters.podman.images import PodmanImages

        images = PodmanImages()
    try:
        if args.project_command == "prepare":
            return _prepare(args, out=out, at=now(), images=images, sandbox=sandbox)
        directory = Path(args.directory).resolve()
        if args.project_command == "discard":
            return _discard(directory, out=out, images=images)
        proposal = _load(directory)
        if args.project_command == "show":
            _summary(proposal, out)
            return OK
        return _approve(args, directory, proposal, out=out, at=now(), images=images)
    except (IlmarError, OSError, ValueError) as exc:
        print(f"error: {printable(str(exc), 600)}", file=err)
        return REFUSED


# -- prepare --------------------------------------------------------------------------


def _prepare(
    args: argparse.Namespace, *, out: TextIO, at: datetime, images: Images, sandbox: Sandbox | None
) -> int:
    template = _template(Path(args.like))
    instance = args.instance or _instance(args.repository)
    state = Path(args.state_dir or Path.home() / ".local/state" / f"ilmar-{instance}")
    choices = Choices(args.repository, instance, state, args.daily_usd, args.monthly_usd,
                      args.base_branch, tuple(args.protect))  # fmt: skip
    if state.exists():
        raise ConfigError(f"{state} exists: this instance has been used; choose another --instance")
    checkout = Path(args.checkout).resolve()
    findings = inspect_checkout(checkout)
    recipe = findings.recipe
    packages = _packages(args.package, findings)

    directory = Path(args.out).resolve()
    if directory == checkout or checkout in directory.parents:
        raise ConfigError("--out must be outside the checkout")
    placeholders = {"check": recipe.base_image, "agent": recipe.base_image}
    _configure(template, choices, recipe, directory, placeholders)  # before the slow part
    directory.mkdir(mode=0o700)  # refused if it exists: a proposal is never overwritten
    tags = _tags(instance, at)
    try:
        # What `discard` needs is on disk before anything is built.
        fetched = images.find(recipe.base_image) is None
        _write(directory / PROPOSAL, {
            "schema": SCHEMA, "complete": False, "tags": tags,
            "base_image": recipe.base_image, "base_fetched": fetched,
        })  # fmt: skip
        base = _agent_base(template, images)
        print(f"Found: {recipe.title}. Building two images; this can take some minutes.", file=out)
        if fetched:
            images.pull(recipe.base_image)
        check_files, agent_files = image_files(recipe, packages, base.id, tags["check"])
        built = {"check": images.build(tags["check"], check_files)}
        built["agent"] = images.build(tags["agent"], agent_files)
        pinned = {role: f"{tags[role].rpartition(':')[0]}@{built[role].digest}" for role in built}
        text, parsed = _configure(template, choices, recipe, directory, pinned)
        policy = parsed.verification
        if policy is None:  # pragma: no cover - project_config always writes one
            raise ConfigError("the prepared configuration has no [verification]")
        print("Trying them in the sandbox, without a network, a model or a key.", file=out)
        trial = _try(directory, instance, sandbox, policy, parsed, findings, checkout, pinned)
        proposal = {
            "schema": SCHEMA, "complete": True, "created": at.isoformat(),
            "repository": choices.repository, "instance": instance, "toolchain": recipe.title,
            "why": list(findings.evidence), "read": dict(findings.read), "tags": tags,
            "base_image": recipe.base_image, "base_fetched": fetched, "agent_base": base.id,
            "images": {r: {"reference": pinned[r], "id": built[r].id} for r in built},
            "containerfiles": {"check": check_files, "agent": agent_files},
            "packages": sorted({p.name + (f"@{p.version}" if p.version else "") for p in packages}),
            "covered": list(findings.covered), "not_used": list(findings.not_used),
            "gaps": list(findings.gaps), "trial": trial, "config": text,
        }  # fmt: skip
        _write(directory / PROPOSAL, proposal)
    except BaseException:
        if not _remove_images(images, tags, recipe.base_image if fetched else None):
            shutil.rmtree(directory, ignore_errors=True)  # else `discard` can try again
        raise
    _summary(proposal, out)
    return OK if _passed(proposal) else TRIAL_FAILED


def _template(path: Path) -> dict[str, Any]:
    load_config(path)  # refused here if it does not hold on its own
    template: dict[str, Any] = tomllib.loads(path.read_text(encoding="utf-8"))
    runtime_options = template["adapters"]["container_runtime"].get("options", {})
    if "gateway_policy" in runtime_options:  # relative to the template's own directory
        policy_file = path.resolve().parent / str(runtime_options["gateway_policy"])
        runtime_options["gateway_policy"] = str(policy_file)
    return template


def _packages(requested: Sequence[str], findings: Findings) -> tuple[Package, ...]:
    """The packages found in the checkout, except those asked for by name, then the asked ones."""
    asked = [Package.parse(text) for text in requested]
    named = {p.name for p in asked}
    return (*(p for p in findings.packages if p.name not in named), *asked)


def _tags(instance: str, at: datetime) -> dict[str, str]:
    stamp = at.strftime("%Y%m%d%H%M%S")
    return {
        role: f"localhost/ilmar-project-{instance}-{role}:{stamp}" for role in ("check", "agent")
    }


def _agent_base(template: Mapping[str, Any], images: Images) -> Image:
    agent_base = str(template["adapters"]["agent_runner"].get("options", {}).get("image", ""))
    base = images.find(agent_base)
    if base is None:
        raise ConfigError(f"the template's agent image is not on this machine: {agent_base}")
    return base


def _configure(
    template: Mapping[str, Any],
    choices: Choices,
    recipe: Recipe,
    directory: Path,
    images: Mapping[str, str],
) -> tuple[str, IlmarConfig]:
    text = render_toml(project_config(template, choices, recipe, check_image=images["check"],
                                      agent_image=images["agent"]))  # fmt: skip
    parsed = parse_config(tomllib.loads(text), base_dir=directory)
    plan(parsed)  # every adapter's options, as `ilmar config validate` checks them
    return text, parsed


def _try(
    directory: Path,
    instance: str,
    sandbox: Sandbox | None,
    policy: VerificationPolicy,
    parsed: IlmarConfig,
    findings: Findings,
    checkout: Path,
    images: Mapping[str, str],
) -> list[dict[str, Any]]:
    work = directory / "work"
    sandbox = sandbox or _podman_sandbox(work, instance)
    version = parsed.adapters["agent_runner"].options.get("expected_version")
    trial = _trial(work, sandbox, policy, findings, checkout, images, version)
    shutil.rmtree(work, ignore_errors=True)
    return trial


def _instance(repository: str) -> str:
    name = re.sub(r"[^a-z0-9]+", "-", repository.rpartition("/")[2].lower()).strip("-")[:31]
    return name if name[:1].isalpha() else f"p-{name}"[:31].strip("-")


def _trial(
    work: Path,
    sandbox: Sandbox,
    policy: VerificationPolicy,
    findings: Findings,
    checkout: Path,
    images: Mapping[str, str],
    agent_version: object,
) -> list[dict[str, Any]]:
    """Free proof that the checks work: a good sample passes, each check catches its own
    fault, protected paths are held back, and the agent has the same tools."""
    work.mkdir(mode=0o700)
    recipe, steps = findings.recipe, []
    names = [c.name for c in policy.commands]

    def attempt(step: str, image: str, files: Mapping[str, str]) -> Outcome:
        folder = work / re.sub(r"[^a-z]+", "-", step.lower())
        for name, content in files.items():
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(content, encoding="utf-8")
        return sandbox(image, folder, policy.commands)

    def record(step: str, passed: bool, detail: str = "", *, required: bool = True) -> None:
        steps.append({"step": step, "passed": passed, "required": required,
                      "detail": printable(detail, 400)})  # fmt: skip

    good = attempt("a correct sample", images["check"], recipe.sample)
    record("a correct sample passes every check", _all_zero(good, names), _exits(good))
    for name in names:
        files = {**recipe.sample, **recipe.broken[name]}
        result = attempt(f"broken {name}", images["check"], files)
        caught = result.exits.get(name) not in (0, None)
        others = all(result.exits.get(n) == 0 for n in names if n != name)
        record(f"a sample with a {name} fault is refused by that check", caught and others,
               _exits(result))  # fmt: skip
    agent = attempt("the agent", images["agent"], recipe.sample)
    record("the agent's image passes the same checks", _all_zero(agent, names), _exits(agent))
    if isinstance(agent_version, str):
        folder = work / "agent-version"
        folder.mkdir()
        asked = sandbox(images["agent"], folder, (
            VerificationCommand("version", ("claude", "--version"), 60.0),
        ))  # fmt: skip
        record(f"the agent is still version {agent_version}",
               asked.exits.get("version") == 0 and agent_version in asked.output.split(),
               asked.output)  # fmt: skip
    protected = [p.removeprefix("**/") + ("x" if p.endswith("/") else "")
                 for p in policy.safety_controls]  # fmt: skip
    missed = [p for p in protected if not touched([p], policy.safety_controls)]
    record("every protected path is held back", not missed, ", ".join(missed))
    if findings.has_code:
        copy = work / "current"
        shutil.copytree(
            checkout, copy, symlinks=True, ignore=shutil.ignore_patterns(*_COPY_IGNORED)
        )
        current = sandbox(images["check"], copy, policy.commands)
        record("the repository as it is now passes every check", _all_zero(current, names),
               _exits(current), required=False)  # fmt: skip
    return steps


def _all_zero(result: Outcome, names: Sequence[str]) -> bool:
    return all(result.exits.get(name) == 0 for name in names)


def _exits(result: Outcome) -> str:
    return ", ".join(
        f"{name}: {'timed out' if code is None else f'exit {code}'}"
        for name, code in result.exits.items()
    )


def _podman_sandbox(work: Path, instance: str) -> Sandbox:
    """The same rootless Podman sandbox as verification: no network and no credential."""
    from ilmar.adapters.podman import PodmanRuntime

    layout = WorkspaceLayout(work, work.parent / "coordinator")
    runtime = PodmanRuntime(layout=layout)
    owner = ResourceOwner(instance, "project-setup", 1, "project-setup")

    def attempt(image: str, folder: Path, commands: Sequence[VerificationCommand]) -> Outcome:
        name = f"ilmar-setup-{instance}-{folder.name}"
        handle = runtime.start(ContainerSpec(
            image=image, host_workspace=folder, name=name, owner=owner,
            workspace_identity=ensure_directory(folder, root=work), network=NetworkPolicy.NONE,
            limits=ResourceLimits(memory_mb=2048), standards_folder=STANDARDS_FOLDER,
            lifetime_seconds=sum(c.timeout_seconds for c in commands) + 120,
        ))  # fmt: skip
        exits: dict[str, int | None] = {}
        output = ""
        try:
            for command in commands:
                done = runtime.run(handle, command.argv, timeout_seconds=command.timeout_seconds)
                exits[command.name] = None if done.timed_out else done.exit_code
                output = done.stdout[-400:]
                if done.timed_out:
                    break  # the runtime has removed the sandbox
        finally:
            runtime.remove_owned(name, owner=owner)
        return Outcome(exits, output)

    return attempt


# -- show, approve, discard -----------------------------------------------------------


def _passed(proposal: Mapping[str, Any]) -> bool:
    trial = proposal["trial"]
    return bool(trial) and all(s["passed"] for s in trial if s["required"])


def _recipe_named(name: str) -> Recipe:
    for recipe in RECIPES:
        if recipe.name == name:
            return recipe
    raise ConfigError(f"the configuration names recipe {name!r}, which this Ilmar does not have")


def _summary(proposal: Mapping[str, Any], out: TextIO) -> None:
    config = tomllib.loads(proposal["config"])
    budget = config["budget"]

    def section(title: str, lines: Sequence[str]) -> None:
        if lines:
            print(f"\n{title}", file=out)
            for line in lines:
                print(f"  {printable(line, 300)}", file=out)

    print(f"\nProposal for {proposal['repository']} (instance {proposal['instance']})", file=out)
    section("Tools", [f"{proposal['toolchain']}, because of {', '.join(proposal['why'])}",
                      f"cached packages: {len(proposal['packages'])}"])  # fmt: skip
    recipe = _recipe_named(config["verification"]["recipe"])
    checks = [f"{c.name}: {' '.join(c.argv)}" for c in recipe.checks]
    checks.append(
        "A later version of Ilmar may add or change these checks: approving this "
        f"configuration approves recipe {recipe.name!r}, later versions included."
    )
    section("Checks on every change, without a network", checks)
    section("Held back for you", [", ".join(config["verification"]["extra_safety_controls"])])
    section("Limits", [
        f"USD {budget['daily_usd']:g} a day, USD {budget['monthly_usd']:g} a month, "
        f"USD {budget['reserve_per_execution_usd']:g} reserved per attempt",
        "started by hand only (manual mode)",
    ])  # fmt: skip
    section("Trial", [
        ("ok    " if s["passed"] else "FAIL  " if s["required"] else "note  ") + s["step"]
        + ("" if s["passed"] else f" ({s['detail']})")
        for s in proposal["trial"]
    ])  # fmt: skip
    section("The repository's own instructions, already covered", proposal["covered"])
    section("Named in its instructions, but NOT run by Ilmar", proposal["not_used"])
    section("Gaps", proposal["gaps"])
    if _passed(proposal):
        print(f"\nFingerprint: {fingerprint(proposal)}", file=out)
        print("Nothing is in use yet. `ilmar project approve` with this fingerprint accepts "
              "exactly this proposal; `ilmar project discard` removes it.", file=out)  # fmt: skip
    else:
        print("\nThe trial failed: this proposal cannot be approved.", file=out)


def _approve(
    args: argparse.Namespace, directory: Path, proposal: Mapping[str, Any], *,
    out: TextIO, at: datetime, images: Images,
) -> int:  # fmt: skip
    actor = Actor(ActorKind.HUMAN, args.actor)
    if (directory / APPROVAL).exists():
        raise ConfigError("this proposal is already approved")
    actual = fingerprint(proposal)
    if args.fingerprint != actual:
        raise ConfigError(f"the fingerprint does not match: this proposal is {actual}. "
                          "Read it with `ilmar project show`")  # fmt: skip
    if not _passed(proposal):
        raise ConfigError("its trial failed: it cannot be approved")
    for role, expected in proposal["images"].items():
        found = images.find(expected["reference"])
        if found is None or found.id != expected["id"]:
            raise ConfigError(f"the {role} image is not the one that was tried")
    target = Path(args.to).absolute()
    text = proposal["config"]
    plan(parse_config(tomllib.loads(text), base_dir=target.parent))
    _create(target, text)
    try:
        _create(directory / APPROVAL, json.dumps({
            "schema": SCHEMA, "fingerprint": actual, "approved_by": actor.ref,
            "approved_at": at.isoformat(), "config": str(target),
        }, indent=2) + "\n")  # fmt: skip
    except BaseException:
        target.unlink()
        raise
    print(f"Approved by {actor.ref}. The configuration is {target}.", file=out)
    print("Still yours to do: give Ilmar's token access to the repository, and start each run "
          f"with `ilmar run --once --config {target}`.", file=out)  # fmt: skip
    return OK


def _discard(directory: Path, *, out: TextIO, images: Images) -> int:
    proposal = _load(directory, complete=False)
    approval = directory / APPROVAL
    config: Path | None = None
    if approval.exists():
        record = json.loads(approval.read_text(encoding="utf-8"))
        config = Path(record["config"])
        settings = tomllib.loads(proposal["config"])
        state = settings["ilmar"]["state_dir"]
        if Path(state).exists():
            raise ConfigError(
                f"Ilmar has worked with this configuration: its records are in {state}, "
                "so nothing is removed"
            )
        if config.exists() and config.read_text(encoding="utf-8") != proposal["config"]:
            raise ConfigError(f"{config} was changed after its approval: nothing is removed")
    base = proposal["base_image"] if proposal["base_fetched"] else None
    tags = proposal["tags"]
    if not all(_OWN_TAG.fullmatch(tags[role]) for role in ("agent", "check")) or (
        base is not None and base not in {r.base_image for r in RECIPES}
    ):
        raise ConfigError("this proposal names images Ilmar did not prepare: nothing is removed")
    left = _remove_images(images, tags, base)
    if left:
        raise ConfigError("not removed, so the proposal stays; try again: " + "; ".join(left))
    if config is not None:
        config.unlink(missing_ok=True)
    for name in (APPROVAL, PROPOSAL):
        (directory / name).unlink(missing_ok=True)
    shutil.rmtree(directory / "work", ignore_errors=True)
    directory.rmdir()  # refused if it holds anything else
    print("Removed: the images, the proposal" + (" and the configuration." if config else "."),
          file=out)  # fmt: skip
    return OK


def _remove_images(images: Images, tags: Mapping[str, str], base: str | None) -> list[str]:
    """Remove what this preparation made and return what is left. A sandbox of its own two
    images goes too (``force``): only a trial that was killed leaves one."""
    left = []
    for reference in (tags["agent"], tags["check"], base):
        if reference is None:
            continue
        try:
            images.remove(reference, force=reference != base)
        except (IlmarError, OSError) as exc:
            left.append(f"{reference} ({printable(str(exc), 200)})")
    return left


# -- files ----------------------------------------------------------------------------


def _load(directory: Path, *, complete: bool = True) -> dict[str, Any]:
    path = directory / PROPOSAL
    try:
        proposal = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"no readable proposal in {directory}: {exc}") from None
    if not isinstance(proposal, dict) or proposal.get("schema") != SCHEMA:
        raise ConfigError(f"{path} is not a proposal of this version")
    if complete and proposal.get("complete") is not True:
        raise ConfigError("this preparation did not finish: discard it and prepare again")
    return proposal


def _create(path: Path, text: str) -> None:
    """A new private file; never an existing one, and never through a link."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)


def _write(path: Path, proposal: Mapping[str, Any]) -> None:
    fresh = path.with_suffix(".new")
    _create(fresh, json.dumps(proposal, indent=2, ensure_ascii=True) + "\n")
    os.replace(fresh, path)

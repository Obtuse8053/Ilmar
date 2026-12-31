# SPDX-License-Identifier: Apache-2.0
"""Preparing Ilmar for a new repository: the parts that decide (ADR-0049, #211).

Everything here is pure or only reads the checkout. Building images, the trial
and the approval are in ``ilmar.cli_project``.

**What a repository can influence.** Its files are data. They can only

* *select* a built-in :class:`Recipe`, by the build files they contain or the tool
  their instructions name;
* name registry packages, by a checked name and version from a lock file, to be
  cached in the images;
* be shown to a person, as cleaned text.

They can never write, change, skip or add a verification command, a path rule, a
limit, a network route or a line of a Containerfile. Those come from the recipe and
from the operator's own configuration.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import stat
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ilmar.domain.errors import ConfigError
from ilmar.domain.verification import VerificationCommand

INSTRUCTION_FILES = ("AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md", "README.md")
GOVERNANCE_PATHS = ("**/AGENTS.md", "**/CLAUDE.md", ".claude/", "MANIFEST.md", "LICENSE")
"""Held back for a person in every prepared project (ADR-0031 ``extra_safety_controls``)."""

_TEXT_LIMIT = 256 * 1024
_LOCK_LIMIT = 8 * 1024 * 1024
_MAX_PACKAGES = 2000
_MAX_STATED = 40
_PACKAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_VERSION = re.compile(r"\d{1,9}\.\d{1,9}\.\d{1,9}(?:[-+][0-9A-Za-z.+-]{1,64})?")
_CRATES_IO = "registry+https://github.com/rust-lang/crates.io-index"
_INSTANCE = re.compile(r"[a-z][a-z0-9-]{0,30}")
_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")
_IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,255}")
_SHELL_MARKS = frozenset("|&;<>$`(){}*?~\\\"'!#")


@dataclass(frozen=True, slots=True)
class Recipe:
    """One toolchain Ilmar knows: reviewed code, never read from a repository."""

    name: str
    title: str
    marker: str
    """The build file at the root that selects it."""
    tool: str
    """The command whose use in the instructions selects it too."""
    base_image: str
    """Pinned by digest."""
    checks: tuple[VerificationCommand, ...]
    check_influencing: tuple[str, ...]
    memory_mb: int
    sample: Mapping[str, str]
    """A small project on which every check passes."""
    broken: Mapping[str, Mapping[str, str]]
    """For each check, the files that make exactly that check fail."""


_RUST_LIB = "pub const VERSION: u32 = 1;\n"
_RUST_MAIN = 'fn main() {\n    println!("{}", sample::VERSION);\n}\n'
_RUST_TEST = "#[test]\nfn version() {\n    assert_eq!(sample::VERSION, 1);\n}\n"

RUST = Recipe(
    name="rust",
    title="Rust 1.100.1 (cargo, rustfmt, clippy)",
    marker="Cargo.toml",
    tool="cargo",
    base_image="docker.io/library/rust@sha256:"
    "47145dcd375f5f2a29b245a79009b5a341c6001cf42e9bff5f5e5ab9f4abf16a",
    checks=(
        VerificationCommand("format", ("cargo", "fmt", "--all", "--", "--check"), 120.0),
        VerificationCommand(
            "clippy",
            ("cargo", "clippy", "--workspace", "--all-targets", "--offline", "--locked", "--",
             "-D", "warnings"),
            900.0,
        ),
        VerificationCommand(
            "tests", ("cargo", "test", "--workspace", "--offline", "--locked"), 900.0
        ),
    ),
    check_influencing=("**/.cargo/", "**/clippy.toml", "**/.clippy.toml", "**/rustfmt.toml",
                       "**/.rustfmt.toml", "rust-toolchain", "rust-toolchain.toml",
                       "**/Cargo.toml", "**/build.rs"),
    memory_mb=2048,
    sample={
        "Cargo.toml": '[package]\nname = "sample"\nversion = "0.1.0"\nedition = "2021"\n',
        "Cargo.lock": 'version = 4\n\n[[package]]\nname = "sample"\nversion = "0.1.0"\n',
        "src/lib.rs": _RUST_LIB,
        "src/main.rs": _RUST_MAIN,
        "tests/version.rs": _RUST_TEST,
    },
    broken={
        "format": {"src/lib.rs": "pub  const VERSION : u32 = 1;\n"},
        "clippy": {
            "src/lib.rs": _RUST_LIB + "\npub fn one() -> u32 {\n    return 1;\n}\n",
        },
        "tests": {"tests/version.rs": _RUST_TEST.replace(", 1)", ", 2)")},
    },
)  # fmt: skip

RECIPES: tuple[Recipe, ...] = (RUST,)
OTHER_MARKERS = ("pyproject.toml", "setup.py", "package.json", "go.mod", "pom.xml",
                 "build.gradle", "Gemfile", "composer.json", "CMakeLists.txt")  # fmt: skip
"""Build files of toolchains without a recipe: named as a gap, never guessed at."""


@dataclass(frozen=True, slots=True)
class Package:
    name: str
    version: str | None = None

    def __post_init__(self) -> None:
        if not _PACKAGE.fullmatch(self.name):
            raise ValueError(f"not a package name: {printable(self.name, 80)!r}")
        if self.version is not None and not _VERSION.fullmatch(self.version):
            raise ValueError(f"not a full version of {self.name}: {printable(self.version, 80)!r}")

    @classmethod
    def parse(cls, text: str) -> Package:
        """``name`` or ``name@1.2.3``, as a person gives it."""
        name, at, version = text.partition("@")
        return cls(name, version if at else None)


@dataclass(frozen=True, slots=True)
class Findings:
    """What the checkout says about itself. Data for a person, apart from ``recipe``."""

    recipe: Recipe
    evidence: tuple[str, ...]
    read: Mapping[str, str]
    """The files read, with the digest of what was read."""
    packages: tuple[Package, ...]
    covered: tuple[str, ...]
    """Commands the instructions state that the recipe already runs."""
    not_used: tuple[str, ...]
    """Commands they state that Ilmar will *not* run."""
    gaps: tuple[str, ...]
    has_code: bool


def printable(text: str, limit: int = 200) -> str:
    """Repository text for a terminal: no control or invisible characters, bounded."""
    return "".join(c if c.isprintable() else "?" for c in text)[:limit]


def read_file(root: Path, name: str, limit: int) -> bytes | None:
    """A regular file directly in ``root``, or ``None``. Never follows a link."""
    try:
        fd = os.open(root / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        data = handle.read(limit + 1)
    return None if len(data) > limit else data


def stated_commands(text: str) -> tuple[tuple[str, ...], ...]:
    """The plain commands in a Markdown file's shell blocks. A line with any shell
    syntax is left out: it is shown nowhere as a command and run nowhere."""
    found: list[tuple[str, ...]] = []
    fence: str | None = None
    shell = False
    for raw in text.splitlines():
        line = raw.strip()
        if fence is None:
            if line.startswith(("```", "~~~")):
                fence = line[:3]
                shell = line[3:].strip().lower() in ("", "sh", "bash", "shell", "console")
            continue
        if line.startswith(fence):
            fence = None
            continue
        line = line.removeprefix("$ ").strip()
        if not shell or not line or _SHELL_MARKS & set(line):
            continue
        try:
            argv = tuple(shlex.split(line))
        except ValueError:
            continue
        if argv and argv not in found:
            found.append(argv)
    return tuple(found[:_MAX_STATED])


def inspect_checkout(root: Path) -> Findings:
    """Read the build files and the instructions; choose the one recipe they select."""
    if not root.is_dir():
        raise ConfigError(f"not a directory: {root}")
    read, stated = _read_instructions(root)
    chosen = _choose_recipes(root, stated)
    gaps = _other_toolchain_gaps(root)
    if not chosen:
        known = ", ".join(r.title for r in RECIPES)
        raise ConfigError(f"no known toolchain in this checkout (known: {known})")
    if len(chosen) > 1:
        raise ConfigError("more than one known toolchain in this checkout: not supported yet")
    recipe, why = chosen[0]
    has_code = read_file(root, recipe.marker, _TEXT_LIMIT) is not None
    if not has_code:
        gaps.append("there is no code yet, so the checks have run on a sample only")
    packages: tuple[Package, ...] = ()
    if recipe is RUST:
        rust_read, packages, rust_gaps = _rust_inputs(root, recipe, has_code)
        read |= rust_read
        gaps += rust_gaps
    covered, not_used = _compare_with_recipe(stated, recipe)
    return Findings(recipe, (why,), read, packages, tuple(covered), tuple(not_used),
                    tuple(gaps), has_code)  # fmt: skip


def _read_instructions(
    root: Path,
) -> tuple[dict[str, str], list[tuple[str, tuple[str, ...]]]]:
    """The digests of the instruction files that exist, and the commands they state."""
    read: dict[str, str] = {}
    stated: list[tuple[str, tuple[str, ...]]] = []
    for name in INSTRUCTION_FILES:
        data = read_file(root, name, _TEXT_LIMIT)
        if data is None:
            continue
        read[name] = _digest(data)
        stated += [(name, argv) for argv in stated_commands(data.decode("utf-8", "replace"))]
    return read, stated


def _choose_recipes(
    root: Path, stated: list[tuple[str, tuple[str, ...]]]
) -> list[tuple[Recipe, str]]:
    """Each recipe selected by its build file at the root, or else by its tool in the
    instructions, with the reason for the choice."""
    chosen: list[tuple[Recipe, str]] = []
    for recipe in RECIPES:
        if read_file(root, recipe.marker, _TEXT_LIMIT) is not None:
            chosen.append((recipe, f"{recipe.marker} at the root"))
        else:
            names = sorted({name for name, argv in stated if argv[0] == recipe.tool})
            if names:
                chosen.append((recipe, f"`{recipe.tool}` commands in {', '.join(names)}"))
    return chosen


def _other_toolchain_gaps(root: Path) -> list[str]:
    """Build files of toolchains Ilmar has no recipe for: named as gaps."""
    return [
        f"{marker} is there, but Ilmar has no recipe for it: that part of the project "
        "is not checked"
        for marker in OTHER_MARKERS
        if read_file(root, marker, _LOCK_LIMIT) is not None
    ]


def _rust_inputs(
    root: Path, recipe: Recipe, has_code: bool
) -> tuple[dict[str, str], tuple[Package, ...], list[str]]:
    """What Rust needs from the checkout: the crates of ``Cargo.lock`` (checked before they
    are cached) and the toolchain files, which are named as not followed."""
    read: dict[str, str] = {}
    gaps: list[str] = []
    packages: tuple[Package, ...] = ()
    lock = read_file(root, "Cargo.lock", _LOCK_LIMIT)
    if lock is not None:
        read["Cargo.lock"] = _digest(lock)
        packages, missing = locked_crates(lock)
        gaps += missing
    elif has_code:
        gaps.append("no readable Cargo.lock: every check needs one (--locked)")
    for name in ("rust-toolchain", "rust-toolchain.toml"):
        if (found := read_file(root, name, _TEXT_LIMIT)) is not None:
            read[name] = _digest(found)
            gaps.append(f"{name} is not followed: the checks use {recipe.title}")
    return read, packages, gaps


def _compare_with_recipe(
    stated: list[tuple[str, tuple[str, ...]]], recipe: Recipe
) -> tuple[list[str], list[str]]:
    """The stated commands the recipe already runs, and those of its tool it will not run."""
    ours = {c.argv: c.name for c in recipe.checks}
    covered: list[str] = []
    not_used: list[str] = []
    for name, argv in stated:
        text = printable(" ".join(argv))
        if (check := _same_check(argv, ours)) is not None:
            covered.append(f"{name}: {text} ({check})")
        elif argv[0] == recipe.tool:
            not_used.append(f"{name}: {text}")
    return covered, not_used


def _same_check(argv: tuple[str, ...], ours: Mapping[tuple[str, ...], str]) -> str | None:
    """The check that does at least what ``argv`` asks: equal, or equal with
    ``--offline`` and ``--locked`` added, which only make it stricter."""
    stricter = ("--offline", "--locked")
    plain = tuple(a for a in argv if a not in stricter)
    for command, name in ours.items():
        if tuple(a for a in command if a not in stricter) == plain:
            return name
    return None


def locked_crates(data: bytes) -> tuple[tuple[Package, ...], list[str]]:
    """The crates.io packages of a ``Cargo.lock``, and what cannot be cached."""
    try:
        entries = tomllib.loads(data.decode("utf-8")).get("package", [])
    except (UnicodeDecodeError, tomllib.TOMLDecodeError, RecursionError):
        return (), ["Cargo.lock cannot be read: no dependency is cached"]
    if not isinstance(entries, list) or len(entries) > _MAX_PACKAGES:
        return (), ["Cargo.lock lists too much or nothing usable: no dependency is cached"]
    packages: set[tuple[str, str]] = set()
    gaps: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict) or "source" not in entry:
            continue  # the project's own crates
        name, version = str(entry.get("name", "")), str(entry.get("version", ""))
        if entry["source"] != _CRATES_IO:
            gaps.append(f"{printable(name, 64)} is not from crates.io and is not cached")
            continue
        try:
            Package(name, version)
        except ValueError as exc:
            gaps.append(f"Cargo.lock: {exc}")
            continue
        packages.add((name, version))
    return tuple(Package(n, v) for n, v in sorted(packages)), gaps[:_MAX_STATED]


# -- images ---------------------------------------------------------------------------


def image_files(
    recipe: Recipe, packages: Iterable[Package], agent_base: str, check_image: str
) -> tuple[dict[str, str], dict[str, str]]:
    """The complete build contexts of the check image and the agent image. No file of
    the repository is in either: only package names and versions that were checked."""
    for image in (agent_base, check_image):
        if not _IMAGE.fullmatch(image):
            raise ConfigError(f"not an image reference: {printable(image)!r}")
    if recipe is not RUST:  # pragma: no cover - RECIPES holds nothing else
        raise ConfigError(f"no image for {recipe.name}")
    lines = []
    for number, package in enumerate(
        sorted(set(packages), key=lambda p: (p.name, p.version or ""))
    ):
        version = "*" if package.version is None else f"={package.version}"
        lines.append(f'd{number} = {{ package = "{package.name}", version = "{version}" }}\n')
    dependencies = "".join(lines)
    environment = (
        "RUSTUP_HOME=/usr/local/rustup CARGO_HOME=/usr/local/cargo RUSTUP_TOOLCHAIN=1.100.1 "
        "CARGO_NET_OFFLINE=true CARGO_TARGET_DIR=/tmp/target CARGO_INCREMENTAL=0 "
        "PATH=/usr/local/cargo/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    )
    check = {
        "Containerfile": f"""# Written by Ilmar (ADR-0049): the image of the independent checks.
FROM {recipe.base_image}
RUN rustup component add rustfmt clippy
COPY Cargo.toml /opt/ilmar-cache/Cargo.toml
RUN mkdir /opt/ilmar-cache/src && touch /opt/ilmar-cache/src/lib.rs \\
    && cd /opt/ilmar-cache && cargo fetch \\
    && chmod -R a+rX /usr/local/cargo /usr/local/rustup /opt/ilmar-cache
ENV {environment}
USER 1000:1000
WORKDIR /workspace
""",
        "Cargo.toml": '[package]\nname = "ilmar-cache"\nversion = "0.0.0"\nedition = "2021"\n\n'
        "[dependencies]\n" + dependencies,
    }
    agent = {
        "Containerfile": f"""# Written by Ilmar (ADR-0049): the agent image with the same tools.
FROM {check_image} AS tools
FROM {agent_base}
USER 0
RUN command -v cc >/dev/null || (apt-get update \\
    && apt-get install -y --no-install-recommends gcc libc6-dev && rm -rf /var/lib/apt/lists/*)
COPY --from=tools /usr/local/cargo /usr/local/cargo
COPY --from=tools /usr/local/rustup /usr/local/rustup
ENV {environment}
USER 1000:1000
WORKDIR /workspace
""",
    }
    return check, agent


# -- the configuration ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Choices:
    """What the person gives: never taken from the repository."""

    repository: str
    instance: str
    state_dir: Path
    daily_usd: float
    monthly_usd: float
    base_branch: str = "main"
    protect: tuple[str, ...] = field(default=())

    def __post_init__(self) -> None:
        if not _REPOSITORY.fullmatch(self.repository):
            raise ConfigError("the repository must look like owner/name")
        if not _INSTANCE.fullmatch(self.instance):
            raise ConfigError("the instance must be 1 to 31 lower-case letters, digits or hyphens")
        if not self.state_dir.is_absolute():
            raise ConfigError("the state directory must be an absolute path")


def project_config(
    template: Mapping[str, Any],
    choices: Choices,
    recipe: Recipe,
    *,
    check_image: str,
    agent_image: str,
) -> dict[str, Any]:
    """A manual-mode configuration for one repository. Limits, adapters, prices, the
    credential source and the reservation come from the operator's ``template``; its mode
    and supervisor settings do not carry over: a prepared project is never unattended."""
    adapters = json.loads(json.dumps(template["adapters"]))  # a deep copy
    state = str(choices.state_dir)
    if adapters["container_runtime"]["kind"] != "podman":
        raise ConfigError("the template must use the podman container runtime")
    for port in ("task_provider", "source_control"):
        options = adapters[port].setdefault("options", {})
        if "repository" not in options:
            raise ConfigError(f"the template's {port} names no repository")
        options["repository"] = choices.repository
    adapters["source_control"]["options"]["base_branch"] = choices.base_branch
    if "image" not in adapters["agent_runner"].get("options", {}):
        raise ConfigError("the template's agent_runner names no image")
    adapters["agent_runner"]["options"]["image"] = agent_image
    adapters["execution_store"] = {
        "kind": "sqlite", "options": {"path": f"{state}/executions.sqlite3"}
    }  # fmt: skip
    budget = dict(template.get("budget", {}))
    if not budget:
        raise ConfigError("the template needs a [budget]: a prepared project always has one")
    budget |= {
        "daily_usd": choices.daily_usd,
        "monthly_usd": choices.monthly_usd,
        "kill_switch_file": f"{state}-KILL",
    }
    config: dict[str, Any] = {
        "ilmar": {"state_dir": state, "instance_id": choices.instance},
        "limits": {**template.get("limits", {}), "max_concurrent_executions": 1},
        "autonomy": {"mode": "manual"},
        "adapters": adapters,
        "verification": {
            "image": check_image,
            "memory_mb": recipe.memory_mb,
            "extra_check_influencing_paths": list(recipe.check_influencing),
            "extra_safety_controls": list(dict.fromkeys((*GOVERNANCE_PATHS, *choices.protect))),
            "commands": [
                {"name": c.name, "job": recipe.name, "argv": list(c.argv),
                 "timeout_seconds": c.timeout_seconds}
                for c in recipe.checks
            ],
        },
        "budget": budget,
    }  # fmt: skip
    if "secrets" in template:
        config["secrets"] = dict(template["secrets"])
    return config


def render_toml(data: Mapping[str, Any]) -> str:
    """``data`` as TOML. Checked by reading it back: what is approved is what is used."""
    lines: list[str] = []
    _render_table(lines, (), data)
    text = "\n".join(lines).strip() + "\n"
    if tomllib.loads(text) != data:
        raise ConfigError("the configuration cannot be written as TOML")
    return text


def _render_table(lines: list[str], path: tuple[str, ...], table: Mapping[str, Any]) -> None:
    def is_tables(value: Any) -> bool:
        return isinstance(value, list) and bool(value) and all(isinstance(v, dict) for v in value)

    for key, value in table.items():
        if key != "options" and (isinstance(value, dict) or is_tables(value)):
            continue
        lines.append(f"{_key(key)} = {_value(value)}")
    for key, value in table.items():
        name = ".".join(_key(k) for k in (*path, key))
        if key != "options" and isinstance(value, dict):
            lines += ["", f"[{name}]"]
            _render_table(lines, (*path, key), value)
        elif is_tables(value):
            for entry in value:
                lines += ["", f"[[{name}]]"]
                _render_table(lines, (*path, key), entry)


def _key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else _value(key)


def _value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")
    if isinstance(value, list):
        return "[" + ", ".join(_value(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{_key(k)} = {_value(v)}" for k, v in value.items()) + " }"
    raise ConfigError(f"a {type(value).__name__} cannot be written as TOML")


# -- what a person approves -----------------------------------------------------------


def fingerprint(proposal: Mapping[str, Any]) -> str:
    """The digest a person approves: every field of the proposal is under it."""
    text = json.dumps(proposal, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return _digest(text.encode())


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()

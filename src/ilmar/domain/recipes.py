# SPDX-License-Identifier: Apache-2.0
"""The toolchains Ilmar knows, and the checks of each one (ADR-0049, ADR-0056).

A change here changes what is checked in every repository that uses the recipe, so
this file is on the list of ADR-0053 §2: such a change waits for a person.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from ilmar.domain.verification import STANDARDS_CHECK, VerificationCommand
from ilmar.domain.workspace import STANDARDS_MOUNT


@dataclass(frozen=True, slots=True)
class Recipe:
    """One toolchain Ilmar knows: reviewed code, never read from a repository."""

    name: str
    title: str
    marker: str
    """The build file at the root that selects it."""
    tool: str
    """The command whose use in the instructions selects it too."""
    toolchain: str
    """The version in ``base_image``. Both images of a prepared repository have it."""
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
# One if for each of 1 to 8: the sample for the standards check.
_RUST_MANY = (
    "pub fn many(a: u32) -> u32 {\n    let mut total = 0;\n"
    + "".join(f"    if a > {n} {{\n        total += 1;\n    }}\n" for n in range(1, 9))
    + "    total\n}\n"
)

RUST = Recipe(
    name="rust",
    title="Rust 1.100.1 (cargo, rustfmt, clippy)",
    marker="Cargo.toml",
    tool="cargo",
    toolchain="1.100.1",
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
            STANDARDS_CHECK,
            ("env", f"CLIPPY_CONF_DIR={STANDARDS_MOUNT / 'rust'}", "cargo", "clippy",
             "--workspace", "--all-targets", "--offline", "--locked", "--",
             "-D", "clippy::cognitive_complexity", "-D", "clippy::too_many_lines"),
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
        STANDARDS_CHECK: {"src/lib.rs": _RUST_LIB + "\n" + _RUST_MANY},
    },
)  # fmt: skip

RECIPES: tuple[Recipe, ...] = (RUST,)

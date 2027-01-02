# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import pytest

from ilmar.config import PORT_NAMES, STANDARDS_FOLDER, parse_config, rule_files
from ilmar.domain.errors import ConfigError
from ilmar.domain.recipes import RUST

BASE = Path("/srv/ilmar")


def with_verification(**section: Any) -> dict[str, Any]:
    data: dict[str, Any] = {"adapters": {port: {"kind": "fake"} for port in PORT_NAMES}}
    data["verification"] = {"image": "localhost/verify:1"} | section
    return data


def written_out_checks() -> list[dict[str, Any]]:
    return [
        {
            "name": check.name,
            "argv": list(check.argv),
            "timeout_seconds": check.timeout_seconds,
            "required": check.required,
            "job": RUST.name,
        }
        for check in RUST.checks
    ]


def test_recipe_gives_the_same_checks_and_paths_as_copying_them() -> None:
    by_recipe = parse_config(
        with_verification(recipe="rust", toolchain=RUST.toolchain), base_dir=BASE
    ).verification
    copied = parse_config(
        with_verification(
            commands=written_out_checks(),
            extra_check_influencing_paths=list(RUST.check_influencing),
        ),
        base_dir=BASE,
    ).verification
    assert by_recipe is not None
    assert copied is not None
    assert by_recipe.commands == copied.commands
    assert [c.job for c in by_recipe.commands] == [RUST.name] * len(RUST.checks)
    assert by_recipe.check_influencing_paths == copied.check_influencing_paths


@pytest.mark.parametrize(
    ("section", "message"),
    [
        ({"recipe": "java", "toolchain": "21"}, "recipe 'java' is unknown; the recipes are: rust"),
        ({"recipe": "rust"}, "toolchain is missing: recipe and toolchain must be set together"),
        ({"toolchain": "1.100.1"}, "recipe is missing: recipe and toolchain must be set together"),
        (
            {"recipe": "rust", "toolchain": "1.100.1", "commands": written_out_checks()},
            "commands cannot be set next to recipe",
        ),
        (
            {"recipe": "rust", "toolchain": "1.99.0"},
            "toolchain '1.99.0' is not the toolchain of recipe 'rust' ('1.100.1')",
        ),
    ],
)
def test_recipe_errors_say_what_is_wrong(section: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigError, match=re.escape(message)):
        parse_config(with_verification(**section), base_dir=BASE)


def test_toolchain_mismatch_points_to_project_setup() -> None:
    with pytest.raises(ConfigError, match=re.escape("docs/operations/project-setup.md")):
        parse_config(with_verification(recipe="rust", toolchain="1.99.0"), base_dir=BASE)


def test_a_recipe_names_ilmars_standards_folder() -> None:
    policy = parse_config(
        with_verification(recipe="rust", toolchain=RUST.toolchain), base_dir=BASE
    ).verification
    assert policy is not None
    assert policy.rules is not None
    assert policy.rules.folder == STANDARDS_FOLDER


def test_copied_checks_have_no_rule_files() -> None:
    policy = parse_config(
        with_verification(commands=written_out_checks()), base_dir=BASE
    ).verification
    assert policy is not None
    assert policy.rules is None


RULES: dict[str, bytes] = {"python/ruff.toml": b"select = ['E']\n", "python/sub/extra.toml": b"x\n"}


def make_standards(root: Path, files: dict[str, bytes]) -> Path:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return root


def test_digest_changes_when_a_rule_changes(tmp_path: Path) -> None:
    root = make_standards(tmp_path, RULES)
    before = rule_files("python", root).digest
    (root / "python" / "ruff.toml").write_bytes(b"select = ['F']\n")
    assert rule_files("python", root).digest != before


def test_digest_changes_when_a_rule_gets_another_name(tmp_path: Path) -> None:
    root = make_standards(tmp_path, RULES)
    before = rule_files("python", root).digest
    (root / "python" / "ruff.toml").rename(root / "python" / "other.toml")
    assert rule_files("python", root).digest != before


def test_digest_ignores_markdown_files(tmp_path: Path) -> None:
    root = make_standards(tmp_path, RULES | {"python/instructions.md": b"old"})
    before = rule_files("python", root).digest
    (root / "python" / "instructions.md").write_bytes(b"new")
    assert rule_files("python", root).digest == before


def test_digest_is_the_same_in_another_folder(tmp_path: Path) -> None:
    first = make_standards(tmp_path / "one", RULES)
    second = make_standards(tmp_path / "two", RULES)
    assert rule_files("python", first).digest == rule_files("python", second).digest


def test_digest_is_sha256_of_each_rule_path_and_its_digest(tmp_path: Path) -> None:
    root = make_standards(tmp_path, {"python/ruff.toml": b"x"})
    content = hashlib.sha256(b"x").hexdigest()
    expected = hashlib.sha256(f"python/ruff.toml\0{content}\n".encode()).hexdigest()
    assert rule_files("python", root).digest == f"sha256:{expected}"


def test_a_language_without_a_folder_is_a_config_error(tmp_path: Path) -> None:
    root = make_standards(tmp_path, RULES)
    with pytest.raises(ConfigError, match=re.escape(str(root / "java"))):
        rule_files("java", root)

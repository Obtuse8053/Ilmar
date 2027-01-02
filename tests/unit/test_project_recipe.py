# SPDX-License-Identifier: Apache-2.0
"""A prepared configuration names its recipe; the summary shows its checks (ADR-0056 §3)."""

from __future__ import annotations

import io
import tomllib
from pathlib import Path
from typing import Any

from ilmar.cli_project import _summary
from ilmar.config import load_config
from ilmar.core.project_setup import Choices, project_config, render_toml
from ilmar.domain.recipes import RUST

DIGEST = "sha256:" + "a" * 64

TEMPLATE = f"""
[limits]
max_attempts = 2

[autonomy]
mode = "supervised"

[adapters.task_provider]
kind = "github"
options = {{ repository = "someone/old", token_env = "GH" }}

[adapters.source_control]
kind = "github"
options = {{ repository = "someone/old", base_branch = "main", token_env = "GH" }}

[adapters.container_runtime]
kind = "podman"
options = {{ proxy_image = "docker.io/library/python@{DIGEST}" }}

[adapters.agent_runner]
kind = "claude-code"
options = {{ image = "localhost/agent:1", api_key_env = "KEY", expected_version = "2.1.318" }}

[adapters.execution_store]
kind = "sqlite"

[budget]
daily_usd = 12
monthly_usd = 24
reserve_per_execution_usd = 2
provider_cap_attested_usd = 10
"""


def _prepared(tmp_path: Path) -> dict[str, Any]:
    choices = Choices(
        repository="owner/name",
        instance="new-thing",
        state_dir=tmp_path / "state",
        daily_usd=4,
        monthly_usd=10,
    )
    return project_config(
        tomllib.loads(TEMPLATE),
        choices,
        RUST,
        check_image=f"docker.io/library/rust@{DIGEST}",
        agent_image=f"localhost/agent@{DIGEST}",
    )


def test_a_prepared_configuration_names_the_recipe_and_copies_no_command(tmp_path: Path) -> None:
    verification = _prepared(tmp_path)["verification"]
    assert verification["recipe"] == RUST.name
    assert verification["toolchain"] == RUST.toolchain
    assert "commands" not in verification
    assert "extra_check_influencing_paths" not in verification


def test_a_prepared_configuration_is_read_and_gives_the_recipes_checks(tmp_path: Path) -> None:
    path = tmp_path / "new.toml"
    path.write_text(render_toml(_prepared(tmp_path)))
    policy = load_config(path).verification
    assert policy is not None
    assert [c.argv for c in policy.commands] == [c.argv for c in RUST.checks]


def test_the_summary_shows_every_check_and_that_later_versions_are_approved_too(
    tmp_path: Path,
) -> None:
    proposal = {
        "repository": "owner/name",
        "instance": "new-thing",
        "toolchain": RUST.toolchain,
        "why": ["Cargo.toml"],
        "packages": [],
        "trial": [{"step": "build", "passed": True, "required": True, "detail": ""}],
        "covered": [],
        "not_used": [],
        "gaps": [],
        "config": render_toml(_prepared(tmp_path)),
    }
    out = io.StringIO()
    _summary(proposal, out)
    text = out.getvalue()
    for check in RUST.checks:
        assert f"{check.name}: {' '.join(check.argv)}" in text
    assert "later versions included" in text

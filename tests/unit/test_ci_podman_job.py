# SPDX-License-Identifier: Apache-2.0
"""Every real-Podman integration test runs in CI's required Podman job.

The job is split into parts, and each lists its test files explicitly. A new
Podman test file left off those lists would never run, and a required test
(such as the coordinator SIGKILL test, ADR-0029 §1) would look present while
proving nothing.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = (ROOT / ".github" / "workflows" / "ci.yml").read_text()


def test_every_podman_integration_file_is_in_exactly_one_part() -> None:
    listed = re.findall(r"tests/integration/(test_\w+\.py)", WORKFLOW)
    on_disk = {
        path.name
        for path in (ROOT / "tests" / "integration").glob("test_*.py")
        if "podman" in path.stem
    }
    assert on_disk, "no Podman integration tests found"
    assert sorted(listed) == sorted(on_disk)  # none missing, none listed twice


def test_every_part_runs_its_own_list() -> None:
    parts = re.findall(r"^          - part: \w+\n            tests: >-\n", WORKFLOW, re.MULTILINE)
    assert len(parts) == WORKFLOW.count("- part: ") > 1
    (run,) = re.findall(r"run: (pytest -m integration .*)", WORKFLOW)
    assert run.endswith(" ${{ matrix.tests }}")
    assert " --dist loadgroup " in run  # any other mode would spread every file


def test_only_files_with_container_names_per_worker_are_spread() -> None:
    """A spread file runs beside itself, so a fixed container name would clash. Every
    other file stays on one worker (tests/integration/conftest.py)."""
    spread = {
        path.name: path.read_text()
        for path in (ROOT / "tests" / "integration").glob("test_*.py")
        if "SPREAD_OVER_WORKERS = True" in path.read_text()
    }
    assert set(spread) == {
        "test_claude_code_podman.py",
        "test_podman_runtime.py",
        "test_sealed_paths_podman.py",
    }
    for name, source in spread.items():
        names = len(re.findall(r"""["']ilmar-it-""", source))
        own = len(re.findall(r"""per_worker\(f?["']ilmar-it-""", source))
        assert names == own, name


def test_the_sigkill_test_is_required_in_ci() -> None:
    assert "tests/integration/test_sigkill_podman.py" in WORKFLOW
    assert 'ILMAR_TEST_PODMAN_REQUIRED: "1"' in WORKFLOW

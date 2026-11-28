# SPDX-License-Identifier: Apache-2.0
"""Regression: every cap-drill step that needs Ilmar can import it, and crashes are recorded.

Run 46166484774 stopped in its free precheck with ``ModuleNotFoundError: No
module named 'ilmar'``: the steps' PYTHONPATH named only the locked
third-party wheels, while Ilmar itself is the checked-out ``src/`` (it is
never installed, as in live.yml). The precheck crashed instead of stopping, so
the record's stop reason was empty.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import cap_drill
import cap_drill_refusal as ref
from unit.test_cap_drill import ADMIN_KEY, DISPATCH, KEY, SECRETS

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = {
    "cap-drill.yml": "cap_drill.py",
    "cap-drill-refusal.yml": "cap_drill_refusal.py",
    "cap-drill-reconcile.yml": "cap_drill_reconcile.py",
}
NEEDS_ILMAR = {
    # stage -> why it needs Ilmar's own code
    ("cap-drill.yml", "exhaust"): "Ilmar's provider-error classifier",
    ("cap-drill.yml", "through-ilmar"): "python -m ilmar",
    ("cap-drill-refusal.yml", "precheck"): "Ilmar's provider-error classifier",
    ("cap-drill-refusal.yml", "through-ilmar"): "python -m ilmar, and the classifier",
}


def steps(workflow: str) -> list[tuple[str, str]]:
    text = (ROOT / ".github" / "workflows" / workflow).read_text()
    found = []
    for block in re.split(r"\n      - (?=name: |uses: )", text)[1:]:
        name = re.search(r"name: (.+)", block)
        found.append((name.group(1).strip() if name else "", block))
    return found


def stage_of(block: str, script: str) -> str | None:
    match = re.search(rf"scripts/{re.escape(script)} ([a-z-]+)", block)
    return match.group(1) if match else None


def pythonpath(block: str) -> str | None:
    match = re.search(r"\n\s+PYTHONPATH: (.+)", block)
    return match.group(1).strip() if match else None


def test_every_stage_that_needs_ilmar_has_the_checkout_on_its_path() -> None:
    seen = set()
    for workflow, script in WORKFLOWS.items():
        for name, block in steps(workflow):
            stage = stage_of(block, script)
            if (workflow, stage) in NEEDS_ILMAR:
                seen.add((workflow, stage))
                path = pythonpath(block)
                assert path is not None, (workflow, name)
                assert path.split(":")[0] == "${{ github.workspace }}/src", (workflow, name)
    assert seen == set(NEEDS_ILMAR)  # each such stage is in its workflow


def test_every_pythonpath_puts_the_checkout_first() -> None:
    for workflow in WORKFLOWS:
        for name, block in steps(workflow):
            path = pythonpath(block)
            if path is not None:
                assert path == "${{ github.workspace }}/src:${{ runner.temp }}/drill-site", name


def test_no_other_stage_imports_ilmar() -> None:
    """The stages that do not get the checkout on PYTHONPATH never import Ilmar."""
    sources = {s: (ROOT / "scripts" / s).read_text() for s in WORKFLOWS.values()}
    assert "ilmar_classify" not in sources["cap_drill_reconcile.py"]
    assert "from ilmar" not in sources["cap_drill_reconcile.py"]
    assert "from ilmar" not in sources["cap_drill_refusal.py"]
    # In cap_drill.py the only import of Ilmar is inside ilmar_classify; the
    # only stages that call it are exhaust (and through-ilmar via refusal).
    drill = sources["cap_drill.py"]
    assert drill.count("from ilmar") == 1
    assert re.search(r"def ilmar_classify\(.*\n.*from ilmar", drill)


def expanded(path: str, site: Path) -> str:
    return path.replace("${{ github.workspace }}", str(ROOT)).replace(
        "${{ runner.temp }}/drill-site", str(site)
    )


@pytest.mark.parametrize(
    "code",
    [
        ["-c", "import ilmar.adapters.claude_code.provider_errors as p; "
               "assert p.classify('400 You have reached your specified workspace API usage "
               "limits') is p.ProviderFailure.CAP"],
        ["-m", "ilmar", "--version"],
    ],
)  # fmt: skip
def test_the_workflow_path_imports_ilmar_without_an_installed_copy(
    code: list[str], tmp_path: Path
) -> None:
    site = tmp_path / "drill-site"
    site.mkdir()
    path = expanded("${{ github.workspace }}/src:${{ runner.temp }}/drill-site", site)
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": path}
    # -S: no site-packages, so the editable install of the test run cannot help
    done = subprocess.run([sys.executable, "-S", *code], env=env, cwd=tmp_path,  # noqa: S603
                          capture_output=True, text=True, check=False)  # fmt: skip
    assert done.returncode == 0, done.stderr


def test_the_old_path_could_not_import_ilmar(tmp_path: Path) -> None:
    site = tmp_path / "drill-site"
    site.mkdir()
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(site)}
    done = subprocess.run([sys.executable, "-S", "-c", "import ilmar"], env=env, cwd=tmp_path,
                          capture_output=True, text=True, check=False)  # fmt: skip
    assert done.returncode != 0
    assert "No module named 'ilmar'" in done.stderr


# -- crashes are recorded, sanitized ---------------------------------------------------------


def test_a_crash_in_the_refusal_precheck_is_recorded_not_left_empty(tmp_path: Path) -> None:
    from unit.test_cap_drill_refusal import INPUTS, NOW, Issue93, Model, anthropic, authorization

    del Issue93  # the authorization fixture reads it
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"authorization": authorization()}))
    http, _ = anthropic(Model())

    def broken(text: str) -> str | None:
        raise ModuleNotFoundError(f"No module named 'ilmar' (with {KEY})")

    code = ref.main(["precheck", "--state", str(state)], environ=INPUTS | SECRETS, http=http,
                    now=lambda: NOW, classify=broken)  # fmt: skip
    assert code == 1
    saved = json.loads(state.read_text())
    assert saved["stop"]["result"] == "inconclusive"
    assert "unexpected error in precheck: ModuleNotFoundError" in saved["stop"]["message"]
    assert KEY not in state.read_text()
    record = ref.record(saved, {"expected_sha": "a" * 40}, {"GITHUB_RUN_ID": "1"})
    assert record["result"] == "inconclusive"
    assert "ModuleNotFoundError" in str(record["stop"])
    # and every later stage refuses
    assert ref.main(["mark", "--state", str(state)], environ=INPUTS | {"GH_TOKEN": "t"}) == 1


def test_a_crash_in_the_drill_preflight_is_recorded(tmp_path: Path) -> None:
    state = tmp_path / "state.json"

    def broken(*args: Any) -> cap_drill.Response:
        raise KeyError(f"surprise {ADMIN_KEY}")

    env = DISPATCH | {cap_drill.KEY_ENV: KEY, cap_drill.ADMIN_ENV: ADMIN_KEY}
    assert cap_drill.main(["preflight", "--state", str(state)], environ=env, http=broken) == 1
    saved = json.loads(state.read_text())
    assert saved["stop"] == {"result": "inconclusive", "message": saved["stop"]["message"]}
    assert "unexpected error in preflight: KeyError" in saved["stop"]["message"]
    assert ADMIN_KEY not in state.read_text()
    assert cap_drill.main(["exhaust", "--state", str(state)], environ=env, http=broken) == 1


def test_a_recorded_stop_is_never_replaced(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"stop": {"result": "not-refused", "message": "first"}}))
    cap_drill.record_crash(state, "cost", RuntimeError("later"), [])
    assert json.loads(state.read_text())["stop"]["message"] == "first"


def test_a_crash_in_a_stateless_stage_writes_no_state(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    cap_drill.record_crash(state, "guard", RuntimeError("x"), [])
    assert not state.exists()

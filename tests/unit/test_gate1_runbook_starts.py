# SPDX-License-Identifier: Apache-2.0
"""``docs/operations/gate1-runbook.md`` states the loop's start limits before
step 7, as the Gate 1 configuration applies them, and counts the starts that
steps 7 and 8 make."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ilmar.cli_loop import start_limits
from ilmar.config import load_config
from ilmar.core.starts import StartLimits, StartRecord, breach

ROOT = Path(__file__).resolve().parents[2]
RUNBOOK = ROOT / "docs" / "operations" / "gate1-runbook.md"
SHIPPED = ROOT / "deploy" / "gate1" / "ilmar.gate1.toml"


def _section(text: str, start: str, end: str) -> str:
    begin = text.index(start)
    return text[begin : text.index(end, begin)]


def _limits(tmp_path: Path) -> StartLimits:
    path = tmp_path / "ilmar.gate1.toml"
    path.write_text(SHIPPED.read_text().replace("repository_id = 0", "repository_id = 123456"))
    return start_limits(load_config(path))


def test_the_limits_are_stated_before_step_7_as_the_gate1_configuration_applies_them(
    tmp_path: Path,
) -> None:
    limits = _limits(tmp_path)
    text = RUNBOOK.read_text()
    before = _section(text, "## 6.", "## 7.")
    assert "How restarts are bounded" in before
    assert f"at least {limits.min_interval_seconds:g} seconds between starts" in before
    assert f"at most {limits.per_hour} starts per hour" in before
    assert f"at most {limits.per_day} starts per UTC day" in before
    assert f"less than {limits.cooldown_seconds / 3600:g} hours" in before
    assert limits.backoff_max_seconds == 3600
    assert "up to one hour" in before
    assert "restart-loop" in before


def test_the_waits_the_runbook_gives_are_the_backoff_and_no_shorter(tmp_path: Path) -> None:
    limits = _limits(tmp_path)
    before = _section(RUNBOOK.read_text(), "## 6.", "## 7.")
    stated = re.search(r"the 3rd (\d+) minutes after\s+the 2nd, then ([\d, and]+) minutes", before)
    assert stated is not None
    waits = [1, int(stated.group(1))] + [int(n) for n in re.findall(r"\d+", stated.group(2))]
    for earlier, minutes in enumerate(waits, start=1):
        assert limits.required_gap(earlier) == timedelta(minutes=minutes)
    # Three starts at exactly those waits are accepted; one second less is refused.
    t0 = datetime(2026, 12, 29, 1, tzinfo=UTC)
    starts = [t0, t0 + timedelta(minutes=1), t0 + timedelta(minutes=3)]
    records = [StartRecord(at, "b") for at in starts]
    for n in range(1, 4):
        assert breach(records[:n], now=starts[n - 1], limits=limits) is None
    early = StartRecord(starts[2] - timedelta(seconds=1), "b")
    assert breach([*records[:2], early], now=early.at, limits=limits) is not None


def test_steps_7_and_8_count_their_starts_and_say_where_to_wait() -> None:
    text = RUNBOOK.read_text()
    assert "need **three starts**" in _section(text, "## 6.", "## 7.")
    step7 = _section(text, "## 7.", "## 8.")
    assert "**one start** (start 1 of 3)" in step7
    step8 = _section(text, "## 8.", "## 9.")
    kill = _section(step8, "1. **Kill switch.**", "2. **Revocation.**")
    assert "**start 2 of 3**" in kill
    assert "at least 1 minute after\n   start 1" in kill
    revocation = _section(step8, "2. **Revocation.**", "3. **Configuration change.**")
    assert "**no start**" in revocation
    change = step8[step8.index("3. **Configuration change.**") :]
    assert "**start 3 of 3**" in change
    assert "at least 2 minutes after start 2" in change
    assert "new trial" in change

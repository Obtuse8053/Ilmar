# SPDX-License-Identifier: Apache-2.0
"""``[limits] max_corrections`` (ADR-0048): read, checked, and passed to the coordinator."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ilmar import cli_loop
from ilmar.config import PORT_NAMES, parse_config
from ilmar.core.layout import WorkspaceLayout
from ilmar.domain.errors import ConfigError


def minimal() -> dict[str, Any]:
    return {"adapters": {port: {"kind": "fake"} for port in PORT_NAMES}}


def with_limit(value: Any) -> dict[str, Any]:
    data = minimal()
    data["limits"] = {"max_corrections": value}
    return data


def test_the_default_is_no_correction(tmp_path: Path) -> None:
    assert parse_config(minimal(), base_dir=tmp_path).limits.max_corrections == 0


@pytest.mark.parametrize("value", [0, 1, 2])
def test_the_whole_numbers_from_0_to_2_are_read(tmp_path: Path, value: int) -> None:
    config = parse_config(with_limit(value), base_dir=tmp_path)
    assert config.limits.max_corrections == value


@pytest.mark.parametrize("value", [-1, 3, 1.5, True, "one"])
def test_other_values_are_refused_with_the_key_name(tmp_path: Path, value: Any) -> None:
    with pytest.raises(ConfigError, match="max_corrections"):
        parse_config(with_limit(value), base_dir=tmp_path)


def test_make_coordinator_passes_the_number_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    class Recorder:
        @staticmethod
        def create(*args: Any, **kwargs: Any) -> str:
            seen.update(kwargs)
            return "coordinator"

    monkeypatch.setattr(cli_loop, "Coordinator", Recorder)
    config = parse_config(with_limit(2), base_dir=tmp_path)
    state = tmp_path / "state"
    state.mkdir()
    components: Any = SimpleNamespace(layout=WorkspaceLayout.under(state))
    now = datetime(2027, 1, 2, tzinfo=UTC)
    owner: Any = object()
    cli_loop.make_coordinator(config, components, owner, lambda: now)
    assert seen["max_corrections"] == 2

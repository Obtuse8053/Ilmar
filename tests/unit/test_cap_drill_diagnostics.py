# SPDX-License-Identifier: Apache-2.0
"""Regressions from the retry of the second cap test (run 46180732788).

Every free check passed and Ilmar ran, but its checks failed:

* **The first pass found no eligible task.** The ``ilmar:ready`` label was
  added just before, and GitHub's label listing lagged. The drill now waits,
  before Ilmar runs, until the issue is listed as Ilmar lists eligible work.
* **The one attempt failed retryably, not ``provider-refused``.** The drill
  configuration named the egress-proxy and verification image by its tag
  (``python:3.12-alpine``), while the live job pulls it only by its pinned
  digest. Podman keeps no tag for an image pulled by digest, and Ilmar runs
  with ``--pull=never``, so the sandbox's egress proxy could not start. The
  drill now names the images exactly as the live job loads them, and checks
  that each one is present before any label is added.
* **The record kept only event counts.** It now keeps Ilmar's events reduced
  to codes (type, reason, attempt, state names), never free text.

The runner's own classification was not the cause: the pinned Claude Code's
API refusals are already classified as ``provider-refused`` through the same
sealed, allow-listed sandbox (gateway-compat run 43648244399), and
``tests/integration/test_claude_code_gateway_compat.py`` now reproduces the
exact workspace-limit refusal through the real Claude Code.
"""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import cap_drill
import live_ci
from unit.test_cap_drill import INPUTS, KEY, TOKEN, FakeGitHub, parse_ilmar

AGENT = f"localhost/ilmar-claude-code:{cap_drill.CLAUDE_VERSION}"


def config_text(tmp_path: Path) -> str:
    return cap_drill.drill_config(
        cap_drill.GATE1_CONFIG.read_text(), state_dir=tmp_path / "state", repository_id=4242,
        model=cap_drill.DEFAULT_MODEL, limit_cents=Decimal(10),
        reserve_cents=Decimal(10),
    )  # fmt: skip


def test_the_drill_names_every_image_as_the_live_job_loads_it(tmp_path: Path) -> None:
    assert cap_drill.drill_images(config_text(tmp_path)) == [
        AGENT, live_ci.PROXY_IMAGE, live_ci.PROXY_IMAGE]  # fmt: skip


def test_the_live_job_loads_exactly_those_images(tmp_path: Path) -> None:
    archive = tmp_path / "claude-code.tar"
    archive.write_bytes(b"image")
    image_id = "c" * 64
    sent: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> Any:
        sent.append(argv)
        out = image_id if argv[1:3] == ["image", "inspect"] else ""
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    live_ci.load_images(archive, {"ILMAR_TEST_CLAUDE_VERSION": cap_drill.CLAUDE_VERSION,
                                  "ILMAR_IMAGE_ID": image_id,
                                  "ILMAR_IMAGE_SHA256": hashlib.sha256(b"image").hexdigest()},
                        run)  # fmt: skip
    tagged = [argv[-1] for argv in sent if argv[1] == "tag"]
    pulled = [argv[-1] for argv in sent if argv[1] == "pull"]
    assert set(cap_drill.drill_images(config_text(tmp_path))) == {*tagged, *pulled}


def test_the_tag_only_reference_is_gone(tmp_path: Path) -> None:
    text = config_text(tmp_path)
    assert '"docker.io/library/python:3.12-alpine"' not in text
    assert text.count(live_ci.PROXY_IMAGE) == 2


# -- through Ilmar: images present, the issue listed, the events kept -----------------------


class Ilmar:
    """``podman`` and ``python -m ilmar`` for :func:`cap_drill.through_ilmar`."""

    def __init__(self, missing: tuple[str, ...] = ()) -> None:
        self.missing = missing
        self.sent: list[list[str]] = []
        self.log: list[dict[str, Any]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> Any:
        self.sent.append(argv)
        if argv[0] == "podman":
            gone = argv[1:3] == ["image", "exists"] and argv[3] in self.missing
            return SimpleNamespace(returncode=1 if gone else 0, stdout="", stderr="")
        parse_ilmar(argv[3:])
        command = argv[3]
        if command == "run" and not self.log:
            self.log.extend([
                {"type": "execution.created", "execution": "x1", "attempt": 0,
                 "data": {"state": "queued"}},
                {"type": "budget.reserved", "attempt": 1, "reason": "budget-reserved",
                 "data": {"amount_micros": 100000, "day": "2026-11-28"}},
                {"type": "execution.transitioned", "attempt": 1, "reason": "provider-refused",
                 "message": "provider spend or usage limit: You have reached your ... limits",
                 "data": {"from": "running", "to": "failed", "version": 4}},
                {"type": "instance.suspended", "reason": "provider-cap",
                 "message": "the model provider refused execution x1",
                 "data": {"detail": "/var/tmp/secret-path sk-ant-api03-zzz"}},
            ])  # fmt: skip
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        if command in ("run", "budget"):
            return SimpleNamespace(returncode=78, stdout="suspended: provider-cap", stderr="")
        if command == "events":
            return SimpleNamespace(returncode=0,
                                   stdout="\n".join(json.dumps(e) for e in self.log),
                                   stderr="")  # fmt: skip
        return SimpleNamespace(returncode=0, stdout="OK", stderr="")

    def ran_ilmar(self) -> bool:
        return any(argv[3] == "run" for argv in self.sent if argv[0] != "podman")


def through(tmp_path: Path, ilmar: Ilmar, hub: FakeGitHub, sleeps: list[float]) -> Any:
    return cap_drill.through_ilmar(
        run=ilmar, http=hub, env={cap_drill.KEY_ENV: KEY, cap_drill.GITHUB_ENV: TOKEN},
        inputs=INPUTS, state={"preflight": {"limit_cents": "10"}}, work=tmp_path,
        refused=True, sleep=sleeps.append,
    )  # fmt: skip


def labelled(hub: FakeGitHub) -> bool:
    return any(m == "POST" and p.endswith("/labels") for m, p in hub.calls)


def test_a_missing_image_stops_the_drill_before_any_label(tmp_path: Path) -> None:
    ilmar, hub = Ilmar(missing=(live_ci.PROXY_IMAGE,)), FakeGitHub()
    with pytest.raises(cap_drill.DrillError, match="not loaded"):
        through(tmp_path, ilmar, hub, [])
    assert not labelled(hub)
    assert not ilmar.ran_ilmar()
    checked = [argv[3] for argv in ilmar.sent if argv[1:3] == ["image", "exists"]]
    assert checked == [AGENT, live_ci.PROXY_IMAGE]  # each image once


def test_the_drill_waits_until_the_issue_is_listed(tmp_path: Path) -> None:
    ilmar, hub = Ilmar(), FakeGitHub()
    sleeps: list[float] = []
    hub.lag = 2
    out = through(tmp_path, ilmar, hub, sleeps)
    assert out["label_waits"] == 2
    assert sleeps == [cap_drill.LABEL_WAIT_SECONDS] * 2
    assert out["failed_checks"] == []


def test_an_issue_never_listed_stops_before_ilmar_and_is_cleaned_up(tmp_path: Path) -> None:
    ilmar, hub = Ilmar(), FakeGitHub()
    sleeps: list[float] = []
    hub.lag = 10_000
    with pytest.raises(cap_drill.DrillError, match="never listed"):
        through(tmp_path, ilmar, hub, sleeps)
    assert len(sleeps) == cap_drill.LABEL_WAIT_TRIES
    assert not ilmar.ran_ilmar()
    assert hub.labels == set()  # the label was removed again


def test_the_record_keeps_ilmars_events_as_codes_only(tmp_path: Path) -> None:
    out = through(tmp_path, Ilmar(), FakeGitHub(), [])
    assert out["events"] == [
        {"type": "execution.created", "attempt": 0, "state": "queued"},
        {"type": "budget.reserved", "reason": "budget-reserved", "attempt": 1},
        {"type": "execution.transitioned", "reason": "provider-refused", "attempt": 1,
         "from": "running", "to": "failed"},
        {"type": "instance.suspended", "reason": "provider-cap"},
    ]  # fmt: skip
    text = json.dumps(out["events"])
    for leak in ("x1", "You have reached", "secret-path", "sk-ant", "refused execution"):
        assert leak not in text


def test_the_event_trail_drops_anything_that_is_not_a_code() -> None:
    trail = cap_drill.event_trail([
        {"type": "Execution Transitioned", "reason": "a" * 80, "attempt": True,
         "data": {"from": "/etc/passwd", "to": "done", "kind": "x y"}},
        "not an event", None,
        *({"type": "budget.reserved"} for _ in range(cap_drill.TRAIL_LIMIT + 5)),
    ])  # fmt: skip
    assert trail[0] == {"type": "budget.reserved"}
    assert len(trail) == cap_drill.TRAIL_LIMIT
    early = cap_drill.event_trail(
        [
            {
                "type": "Execution Transitioned",
                "reason": "a" * 80,
                "attempt": True,
                "data": {"from": "/etc/passwd", "to": "done", "kind": "x y"},
            }
        ]
    )
    assert early == [{"to": "done"}]

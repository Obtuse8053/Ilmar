# SPDX-License-Identifier: Apache-2.0
"""Retries of the second cap test (#93): only the latest attempt, once each.

Every attempt that used up a marker is listed in ``ATTEMPTS`` with its
evidence on #93:

* run 46176906328 stopped at its first Ilmar command, before any label or
  Ilmar run (fixed by #161); its retry was
* run 46180732788: Ilmar ran, but its sandbox could not start, because the
  proxy image was named by a tag the live job never pulls (fixed by #163).

A retry needs its own authorization naming the latest attempt
(``retry-of=46180732788``), written after that attempt's record. Every
attempt's marker and record must be on #93 exactly as posted, and no other
run may have started a paid step. The retry posts its own one-time marker.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import cap_drill
import cap_drill_refusal as ref
from unit.test_cap_drill import SHA

NOW = datetime(2026, 11, 28, 22, 0, tzinfo=UTC)
OBSERVED = NOW - timedelta(hours=1)
WRITTEN = NOW - timedelta(minutes=30)
RUNS = f"https://github.com/{cap_drill.UPSTREAM}/actions/runs"
FIRST, SECOND = ref.ATTEMPTS
RETRY_AUTH = (
    f"cap-drill-refusal: authorize {SHA} workspace=ilmar-cap-test allowance=0.25 "
    f"after={ref.FIRST_DRILL_RUN} retry-of={SECOND.run}"
)
ATTEST = (
    "cap-drill: attest workspace=ilmar-cap-test workspace_limit=1.00 workspace_spent=1.01 "
    f"org_limit=2.00 org_spent=1.33 resets=2026-12-01 observed={OBSERVED:%Y-%m-%dT%H:%MZ}"
)
INPUTS = {"CAP_DRILL_EXPECTED_SHA": SHA, "CAP_DRILL_ISSUE": "17",
          "CAP_DRILL_AUTHORIZATION":
              "https://github.com/Obtuse8053/Ilmar/issues/93#issuecomment-555"}  # fmt: skip
PAID = [{"name": "Mark this test's authorization as used on #93", "conclusion": "success"},
        {"name": "Ilmar's coordinator (refusal checked again just before)",
         "conclusion": "failure"}]  # fmt: skip


def posted(id_: int, body: str, at: str) -> dict[str, Any]:
    return {"id": id_, "body": body, "created_at": at, "updated_at": at}


def record(attempt: ref.Attempt, at: str) -> dict[str, Any]:
    data = {"run": f"{RUNS}/{attempt.run}", "result": attempt.result,
            "ilmar": {"run1_exit": 0} if attempt.ilmar_ran else {}}  # fmt: skip
    return posted(attempt.record_id, f"Cap refusal test record ({attempt.result}):\n\n"
                  f"```json\n{json.dumps(data, indent=2)}\n```\n", at)  # fmt: skip


class Issue93:
    """#93 as it stands after both attempts, and this workflow's runs."""

    def __init__(self, auth_body: str = f"{RETRY_AUTH}\n{ATTEST}\n") -> None:
        self.auth = posted(555, auth_body, cap_drill.iso(WRITTEN)) | {
            "issue_url": "https://api.github.com/repos/Obtuse8053/Ilmar/issues/93",
            "user": {"login": "Obtuse8053"}, "author_association": "OWNER"}  # fmt: skip
        self.comments = [
            posted(1, f"{cap_drill.MARKER} {RUNS}/{ref.FIRST_DRILL_RUN}", "2026-11-28T14:19:44Z"),
            posted(FIRST.marker_id, f"{FIRST.marker} {RUNS}/{FIRST.run}", "2026-11-28T18:39:47Z"),
            record(FIRST, "2026-11-28T18:40:30Z"),
            posted(SECOND.marker_id, f"{SECOND.marker} {RUNS}/{SECOND.run}",
                   "2026-11-28T19:22:58Z"),
            record(SECOND, "2026-11-28T19:23:40Z"),
        ]  # fmt: skip
        self.runs = [{"id": int(FIRST.run)}, {"id": int(SECOND.run)}, {"id": 46166484774}]
        self.steps = {FIRST.run: PAID, SECOND.run: PAID,
                      "46166484774": [{"name": "Precheck (free; the provider must be refusing "
                                               "now)", "conclusion": "failure"}]}  # fmt: skip

    def get(self, path: str, token: str) -> Any:
        if path.endswith("/issues/comments/555"):
            return self.auth
        if "/issues/93/comments" in path:
            return [dict(c) for c in self.comments]
        if "/cap-drill-refusal.yml/runs" in path:
            return {"workflow_runs": self.runs}
        if "/jobs" in path:
            run = path.split("/runs/")[1].split("/")[0]
            return {"jobs": [{"steps": self.steps.get(run, [])}]}
        raise AssertionError(path)

    def http(self, method: str, url: str, *rest: Any) -> cap_drill.Response:
        assert method == "POST", method
        assert url.endswith("/issues/93/comments"), url
        body = json.loads(rest[1] or b"{}")["body"]
        self.comments.append(posted(9_000 + len(self.comments), body, cap_drill.iso(NOW)))
        return 201, {}, b"{}"

    def edit(self, id_: int, **change: Any) -> None:
        for c in self.comments:
            if c["id"] == id_:
                c.update(change)


def authorization(hub: Issue93) -> dict[str, Any]:
    problems, found = ref.authorized(hub.get, "t", ref.read_inputs(INPUTS), NOW)
    assert problems == [], problems
    assert found is not None
    return found


def env() -> dict[str, str]:
    return INPUTS | {"GITHUB_RUN_ID": "20", "GITHUB_SERVER_URL": "https://github.com",
                     "GITHUB_REPOSITORY": cap_drill.UPSTREAM}  # fmt: skip


def test_the_attempts_are_the_runs_on_93() -> None:
    assert [a.run for a in ref.ATTEMPTS] == ["46176906328", "46180732788"]
    assert ref.LATEST is SECOND
    assert SECOND.marker == FIRST.retry_marker  # the second attempt was the first's retry
    prefixes = [ref.MARKER, FIRST.retry_marker, SECOND.retry_marker, cap_drill.MARKER]
    for i, one in enumerate(prefixes):  # no marker is mistaken for another
        assert not any(other.startswith(one) for other in prefixes[:i] + prefixes[i + 1 :])


def test_a_retry_of_the_latest_attempt_may_run_once() -> None:
    hub = Issue93()
    found = authorization(hub)
    assert found["retry_of"] == SECOND.run
    assert ref.check_once(hub.get, "t", env(), found) == []


def test_only_the_latest_attempt_may_be_retried() -> None:
    hub = Issue93(RETRY_AUTH.replace(SECOND.run, FIRST.run) + f"\n{ATTEST}\n")
    problems, _ = ref.authorized(hub.get, "t", ref.read_inputs(INPUTS), NOW)
    assert any(f"only the latest attempt, run {SECOND.run}" in p for p in problems)


def test_without_retry_of_the_marker_still_refuses() -> None:
    hub = Issue93(RETRY_AUTH.split(" retry-of=")[0] + f"\n{ATTEST}\n")
    found = authorization(hub)
    assert found["retry_of"] is None
    assert any("this test ran before" in p for p in ref.check_once(hub.get, "t", env(), found))


Change = Callable[[Issue93], object]


def drop(hub: Issue93, id_: int) -> None:
    hub.comments = [c for c in hub.comments if c["id"] != id_]


@pytest.mark.parametrize(
    ("change", "says"),
    [
        (lambda h: h.edit(FIRST.marker_id, updated_at="2026-11-28T20:00:00Z"),
         f"run {FIRST.run}'s marker"),
        (lambda h: h.edit(SECOND.marker_id, updated_at="2026-11-28T20:00:00Z"),
         f"run {SECOND.run}'s marker"),
        (lambda h: h.comments.append(posted(7, f"{ref.MARKER} {RUNS}/1", "2026-11-28T20:00:00Z")),
         f"run {FIRST.run}'s marker"),
        (lambda h: h.comments.append(posted(8, f"{SECOND.marker} {RUNS}/2",
                                            "2026-11-28T20:00:00Z")),
         f"run {SECOND.run}'s marker"),
        (lambda h: h.edit(FIRST.record_id, updated_at="2026-11-28T20:00:00Z"),
         f"run {FIRST.run}'s record"),
        (lambda h: h.edit(SECOND.record_id, updated_at="2026-11-28T20:00:00Z"),
         f"run {SECOND.run}'s record"),
        (lambda h: drop(h, SECOND.record_id), f"run {SECOND.run}'s record"),
        (lambda h: h.edit(FIRST.record_id, body=record(FIRST, "x")["body"].replace(
            '"ilmar": {}', '"ilmar": {"run1_exit": 0}')),
         f"run {FIRST.run}'s record"),  # it showed no Ilmar output
        (lambda h: h.edit(SECOND.record_id, created_at=cap_drill.iso(NOW),
                          updated_at=cap_drill.iso(NOW)), "written after"),
        (lambda h: h.comments.append(posted(9, f"{SECOND.retry_marker} {RUNS}/19",
                                            "2026-11-28T20:00:00Z")),
         f"run {SECOND.run} was retried before"),
        (lambda h: (h.runs.append({"id": 19}), h.steps.update({"19": PAID})),
         "run 19 already started a paid step"),
    ],
)  # fmt: skip
def test_the_retry_refuses_unless_every_attempts_evidence_is_intact(
    change: Change, says: str
) -> None:
    hub = Issue93()
    found = authorization(hub)
    change(hub)
    problems = ref.check_once(hub.get, "t", env(), found)
    assert any(says in p for p in problems), problems


def mark(tmp_path: Path, hub: Issue93) -> tuple[int, dict[str, Any]]:
    state = tmp_path / "state.json"
    if not state.exists():
        state.write_text(json.dumps({"precheck": {}, "disposable": {"ok": True},
                                     "authorization": authorization(hub)}))  # fmt: skip
    code = ref.main(["mark", "--state", str(state)], environ=env() | {"GH_TOKEN": "t"},
                    http=hub.http, get=hub.get)  # fmt: skip
    return code, json.loads(state.read_text())


def test_the_retry_posts_its_own_marker_once(tmp_path: Path) -> None:
    hub = Issue93()
    code, state = mark(tmp_path, hub)
    assert code == 0
    assert hub.comments[-1]["body"] == f"{SECOND.retry_marker} {RUNS}/20"
    assert state["marked"] == f"{RUNS}/20"
    for attempt in ref.ATTEMPTS:  # every earlier marker is untouched
        assert [c["body"] for c in hub.comments if c["body"].startswith(attempt.marker)] == [
            f"{attempt.marker} {RUNS}/{attempt.run}"]  # fmt: skip
    before = len(hub.comments)
    again = tmp_path / "again"
    again.mkdir()
    assert mark(again, hub)[0] == 1  # a second retry is refused
    assert len(hub.comments) == before


def test_the_record_names_the_retried_run() -> None:
    hub = Issue93()
    kept = ref.record({"authorization": authorization(hub)}, ref.read_inputs(INPUTS), env())
    assert kept["retry_of"] == f"{RUNS}/{SECOND.run}"
    assert ref.record({}, ref.read_inputs(INPUTS), env())["retry_of"] is None

# SPDX-License-Identifier: Apache-2.0
"""The one retry of the second cap test, after run 46176906328.

That run passed every free check and posted the test's one-time marker, then
stopped at its first Ilmar command (``config validate`` refused ``--config``)
before Ilmar ran. The retry is allowed once, only for that run, with its own
authorization (``retry-of=46176906328``), and only while that run's marker and
record are on #93 exactly as posted. It posts its own one-time retry marker.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import cap_drill
import cap_drill_refusal as ref
from unit.test_cap_drill import SHA

NOW = datetime(2026, 11, 28, 20, 0, tzinfo=UTC)
OBSERVED = NOW - timedelta(hours=1)
WRITTEN = NOW - timedelta(minutes=30)
RUNS = f"https://github.com/{cap_drill.UPSTREAM}/actions/runs"
RETRIED = f"{RUNS}/{ref.RETRY_OF}"
RETRY_AUTH = (
    f"cap-drill-refusal: authorize {SHA} workspace=ilmar-cap-test allowance=0.25 "
    f"after={ref.FIRST_DRILL_RUN} retry-of={ref.RETRY_OF}"
)
ATTEST = (
    "cap-drill: attest workspace=ilmar-cap-test workspace_limit=1.00 workspace_spent=1.01 "
    f"org_limit=2.00 org_spent=1.33 resets=2026-12-01 observed={OBSERVED:%Y-%m-%dT%H:%MZ}"
)
INPUTS = {"CAP_DRILL_EXPECTED_SHA": SHA, "CAP_DRILL_ISSUE": "16",
          "CAP_DRILL_AUTHORIZATION":
              "https://github.com/Obtuse8053/Ilmar/issues/93#issuecomment-555"}  # fmt: skip
RECORD: dict[str, Any] = {"run": RETRIED, "ilmar": {}, "result": "inconclusive", "stop": None}


def posted(id_: int, body: str, at: str) -> dict[str, Any]:
    return {"id": id_, "body": body, "created_at": at, "updated_at": at}


class Issue93:
    """#93 as it stands after run 46176906328, and this workflow's runs."""

    def __init__(self, auth_body: str = f"{RETRY_AUTH}\n{ATTEST}\n") -> None:
        self.auth = posted(555, auth_body, cap_drill.iso(WRITTEN)) | {
            "issue_url": "https://api.github.com/repos/Obtuse8053/Ilmar/issues/93",
            "user": {"login": "Obtuse8053"}, "author_association": "OWNER"}  # fmt: skip
        self.comments = [
            posted(1, f"{cap_drill.MARKER} {RUNS}/{ref.FIRST_DRILL_RUN}", "2026-11-28T14:19:44Z"),
            posted(ref.RETRY_EVIDENCE["marker"], f"{ref.MARKER} {RETRIED}",
                   "2026-11-28T18:39:47Z"),
            posted(ref.RETRY_EVIDENCE["record"], "Cap refusal test record (inconclusive):\n\n"
                   f"```json\n{json.dumps(RECORD, indent=2)}\n```\n", "2026-11-28T18:40:30Z"),
        ]  # fmt: skip
        self.runs = [{"id": int(ref.RETRY_OF)}, {"id": 46166484774}]
        self.steps = {ref.RETRY_OF: [{"name": "Mark this test's authorization as used on #93",
                                      "conclusion": "success"},
                                     {"name": "Ilmar's coordinator (refusal checked again "
                                              "just before)", "conclusion": "failure"}],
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


def authorization(hub: Issue93) -> dict[str, Any]:
    problems, found = ref.authorized(hub.get, "t", ref.read_inputs(INPUTS), NOW)
    assert problems == [], problems
    assert found is not None
    return found


def env() -> dict[str, str]:
    return INPUTS | {"GITHUB_RUN_ID": "20", "GITHUB_SERVER_URL": "https://github.com",
                     "GITHUB_REPOSITORY": cap_drill.UPSTREAM}  # fmt: skip


def test_a_retry_authorization_names_the_retried_run() -> None:
    found = authorization(Issue93())
    assert found["retry_of"] == ref.RETRY_OF
    assert found["allowance_cents"] == "25.00"


def test_only_run_46176906328_may_be_retried() -> None:
    hub = Issue93(RETRY_AUTH.replace(ref.RETRY_OF, "46166484774") + f"\n{ATTEST}\n")
    problems, _ = ref.authorized(hub.get, "t", ref.read_inputs(INPUTS), NOW)
    assert any("only run 46176906328" in p for p in problems)


def test_the_retry_may_run_once_on_intact_evidence() -> None:
    hub = Issue93()
    assert ref.check_once(hub.get, "t", env(), authorization(hub)) == []


def test_without_retry_of_the_marker_still_refuses() -> None:
    hub = Issue93(RETRY_AUTH.split(" retry-of=")[0] + f"\n{ATTEST}\n")
    found = authorization(hub)
    assert found["retry_of"] is None
    problems = ref.check_once(hub.get, "t", env(), found)
    assert any("this test ran before" in p for p in problems)


def edit(hub: Issue93, id_: int, **change: Any) -> None:
    for c in hub.comments:
        if c["id"] == id_:
            c.update(change)


@pytest.mark.parametrize(
    ("change", "says"),
    [
        (lambda h: edit(h, ref.RETRY_EVIDENCE["marker"], updated_at="2026-11-28T19:00:00Z"),
         "marker must be"),
        (lambda h: h.comments.append(posted(7, f"{ref.MARKER} {RUNS}/1", "2026-11-28T19:00:00Z")),
         "marker must be"),
        (lambda h: edit(h, ref.RETRY_EVIDENCE["record"], updated_at="2026-11-28T19:00:00Z"),
         "record must be"),
        (lambda h: h.comments.pop(), "record must be"),
        (lambda h: edit(h, ref.RETRY_EVIDENCE["record"], body=h.comments[2]["body"].replace(
            '"ilmar": {}', '"ilmar": {"run1_exit": 1}')), "record must be"),
        (lambda h: edit(h, ref.RETRY_EVIDENCE["record"], created_at=cap_drill.iso(NOW),
                        updated_at=cap_drill.iso(NOW)), "written after"),
        (lambda h: h.comments.append(posted(8, f"{ref.RETRY_MARKER} {RUNS}/19",
                                            "2026-11-28T19:00:00Z")), "the retry ran before"),
        (lambda h: (h.runs.append({"id": 19}), h.steps.update({"19": [
            {"name": "Ilmar's coordinator (refusal checked again just before)",
             "conclusion": "failure"}]})), "already started a paid step"),
    ],
)  # fmt: skip
def test_the_retry_refuses_unless_the_evidence_is_intact(change: Any, says: str) -> None:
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
    mine = f"{ref.RETRY_MARKER} {RUNS}/20"
    assert hub.comments[-1]["body"] == mine
    assert state["marked"] == f"{RUNS}/20"
    assert [c["body"] for c in hub.comments if c["body"].startswith(ref.MARKER)] == [
        f"{ref.MARKER} {RETRIED}"]  # the retried run's marker is untouched  # fmt: skip
    before = len(hub.comments)
    again = tmp_path / "again"
    again.mkdir()
    assert mark(again, hub)[0] == 1  # a second retry is refused
    assert len(hub.comments) == before


def test_the_retry_marker_is_not_the_tests_or_the_drills() -> None:
    assert not ref.RETRY_MARKER.startswith(ref.MARKER)
    assert not ref.RETRY_MARKER.startswith(cap_drill.MARKER)
    assert not cap_drill.AUTHORIZE.search(RETRY_AUTH)


def test_the_record_names_the_retried_run() -> None:
    hub = Issue93()
    record = ref.record({"authorization": authorization(hub)}, ref.read_inputs(INPUTS), env())
    assert record["retry_of"] == RETRIED
    plain = ref.record({}, ref.read_inputs(INPUTS), env())
    assert plain["retry_of"] is None

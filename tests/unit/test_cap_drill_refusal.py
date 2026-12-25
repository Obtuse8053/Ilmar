# SPDX-License-Identifier: Apache-2.0
"""The second, separately authorized cap test (scripts/cap_drill_refusal.py).

Offline. What these tests hold:

* nothing runs unless a free call is refused, now, for a spend limit, and the
  refusal is checked again just before Ilmar; this test sends no paid request;
* a separate authorization (never the first drill's), a fresh attestation of
  a workspace at its limit, and an allowance of at most USD 0.25;
* the first drill's marker is required and never touched; this test has its
  own one-time marker;
* Ilmar's coordinator is held to the same checks (provider-cap suspension,
  ``ilmar budget`` exit 78, no second start, no change request);
* billing is never settled sooner than a day after, and above the allowance is
  a final overshoot.
"""

from __future__ import annotations

import json
import re
import urllib.parse
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import cap_drill
import cap_drill_refusal as ref
from unit.test_cap_drill import (
    ADMIN_KEY,
    KEY,
    SECRETS,
    SHA,
    WS,
    FakeAnthropic,
    FakeGitHub,
    admin,
    parse_ilmar,
)

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = (ROOT / ".github" / "workflows" / "cap-drill-refusal.yml").read_text()
NOW = datetime(2026, 11, 28, 16, 0, tzinfo=UTC)
OBSERVED = NOW - timedelta(hours=1)
WRITTEN = NOW - timedelta(minutes=30)
FIRST = f"https://github.com/Obtuse8053/Ilmar/actions/runs/{ref.FIRST_DRILL_RUN}"
REFUSAL_MESSAGE = ("You have reached your specified workspace API usage limits. You will regain "
                   "access on 2026-12-01 at 00:00 UTC.")  # fmt: skip
AUTH = (
    f"cap-drill-refusal: authorize {SHA} workspace=ilmar-cap-test allowance=0.25 after=46153946879"
)
ATTEST = (
    "cap-drill: attest workspace=ilmar-cap-test workspace_limit=1.00 workspace_spent=1.01 "
    f"org_limit=2.00 org_spent=1.33 resets=2026-12-01 observed={OBSERVED:%Y-%m-%dT%H:%MZ}"
)
INPUTS = {"CAP_DRILL_EXPECTED_SHA": SHA, "CAP_DRILL_ISSUE": "7",
          "CAP_DRILL_AUTHORIZATION":
              "https://github.com/Obtuse8053/Ilmar/issues/93#issuecomment-555"}  # fmt: skip


def classify(text: str) -> str | None:
    return cap_drill.ilmar_classify(text)


def comment(body: str = f"{AUTH}\n{ATTEST}\n", **change: Any) -> dict[str, Any]:
    found = {
        "issue_url": "https://api.github.com/repos/Obtuse8053/Ilmar/issues/93",
        "user": {"login": "Obtuse8053"}, "author_association": "OWNER",
        "created_at": cap_drill.iso(WRITTEN), "updated_at": cap_drill.iso(WRITTEN),
        "body": body,
    }  # fmt: skip
    return found | change


class Issue93:
    def __init__(self, auth: dict[str, Any] | None = None, *, first: bool = True) -> None:
        self.auth = auth or comment()
        self.comments: list[dict[str, Any]] = (
            [{"body": f"{cap_drill.MARKER} {FIRST}"}] if first else []
        )
        self.runs: list[dict[str, Any]] = []
        self.steps: dict[str, list[dict[str, Any]]] = {}

    def get(self, path: str, token: str) -> Any:
        if path.endswith("/issues/comments/555"):
            return self.auth
        if "/issues/93/comments" in path:
            return list(self.comments)
        if "/cap-drill-refusal.yml/runs" in path:
            return {"workflow_runs": self.runs}
        if "/jobs" in path:
            run = path.split("/runs/")[1].split("/")[0]
            return {"jobs": [{"steps": self.steps.get(run, [])}]}
        raise AssertionError(path)


def inputs() -> dict[str, Any]:
    return ref.read_inputs(INPUTS)


# -- the separate authorization --------------------------------------------------------------


def test_a_separate_authorization_with_a_capped_attestation_passes() -> None:
    problems, found = ref.authorized(Issue93().get, "t", inputs(), NOW)
    assert problems == []
    assert found is not None
    assert found["allowance_cents"] == "25.00"
    assert found["attestation"]["workspace_spent_cents"] == "101.00"


@pytest.mark.parametrize(
    ("auth", "says"),
    [
        (comment(updated_at=cap_drill.iso(NOW)), "edited"),
        (comment(user={"login": "someone"}), "maintainer's"),
        (comment(author_association="MEMBER"), "maintainer's"),
        (comment(f"{AUTH}\n{ATTEST}\ncap-drill: authorize {SHA} workspace=ilmar-cap-test "
                 "allowance=1.15\n"), "also authorizes the first drill"),
        (comment(f"{AUTH.replace('allowance=0.25', 'allowance=0.26')}\n{ATTEST}"),
         "at most $0.2500"),
        (comment(f"{AUTH.replace('allowance=0.25', 'allowance=0.00')}\n{ATTEST}"),
         "above 0"),
        (comment(f"{AUTH.replace('after=46153946879', 'after=1')}\n{ATTEST}"),
         "must name the first drill"),
        (comment(f"{AUTH.replace(SHA, 'b' * 40)}\n{ATTEST}"), "must say"),
        (comment(f"{AUTH}\n"), "exactly one 'cap-drill: attest'"),
        (comment(f"{AUTH}\n{ATTEST.replace('workspace_spent=1.01', 'workspace_spent=0.40')}"),
         "has not reached its limit"),
        (comment(f"{AUTH}\n{ATTEST.replace('workspace_limit=1.00', 'workspace_limit=1.50')}"
                 .replace("workspace_spent=1.01", "workspace_spent=1.60")), "above $1.0000"),
    ],
)  # fmt: skip
def test_anything_else_is_refused(auth: dict[str, Any], says: str) -> None:
    problems, _ = ref.authorized(Issue93(auth).get, "t", inputs(), NOW)
    assert any(says in p for p in problems), problems


def test_a_stale_attestation_is_refused() -> None:
    problems, _ = ref.authorized(Issue93().get, "t", inputs(), NOW + timedelta(hours=24))
    assert any("stale" in p for p in problems)


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"CAP_DRILL_ISSUE": "7; rm"}, "issue"),
        ({"CAP_DRILL_EXPECTED_SHA": "main"}, "expected_sha"),
        ({"CAP_DRILL_AUTHORIZATION": "https://example.com"}, "authorization"),
    ],
)
def test_inputs(change: dict[str, str], says: str) -> None:
    with pytest.raises(cap_drill.DrillError, match=says):
        ref.read_inputs(INPUTS | change)


# -- one time, and the first drill untouched --------------------------------------------------


def test_the_first_drills_marker_is_required_and_not_this_tests() -> None:
    assert ref.check_first_drill(Issue93().get, "t") == []
    assert ref.check_first_drill(Issue93(first=False).get, "t")
    assert not ref.MARKER.startswith(cap_drill.MARKER)  # the drill's own guard ignores it
    assert not cap_drill.AUTHORIZE.search(AUTH)  # nor does the drill's authorization rule


def test_once_this_tests_marker_or_a_started_run_refuses() -> None:
    hub = Issue93()
    assert ref.check_once(hub.get, "t", {"GITHUB_RUN_ID": "10"}) == []  # the first's is ignored
    hub.comments.append({"body": f"{ref.MARKER} https://x/runs/9"})
    assert ref.check_once(hub.get, "t", {"GITHUB_RUN_ID": "10"})
    started = Issue93()
    started.runs = [{"id": 9}]
    started.steps["9"] = [{"name": "Ilmar's coordinator (refusal checked again just before)",
                           "conclusion": "failure"}]  # fmt: skip
    assert ref.check_once(started.get, "t", {"GITHUB_RUN_ID": "10"})
    free = Issue93()
    free.runs = [{"id": 9}]
    free.steps["9"] = [{"name": "Precheck (free; the provider must be refusing now)",
                        "conclusion": "failure"}]  # fmt: skip
    assert ref.check_once(free.get, "t", {"GITHUB_RUN_ID": "10"}) == []


# -- the free refusal ------------------------------------------------------------------------


class Model:
    """The token-count endpoint only: refuse it, or let it through."""

    def __init__(self, status: int = 400, message: str = REFUSAL_MESSAGE,
                 header: str | None = WS) -> None:  # fmt: skip
        self.status, self.message, self.header = status, message, header
        self.paths: list[str] = []

    def __call__(self, method: str, url: str, headers: Mapping[str, str], body: bytes | None,
                 timeout: float) -> cap_drill.Response:  # fmt: skip
        path = urllib.parse.urlsplit(url).path
        self.paths.append(path)
        assert path == cap_drill.COUNT_TOKENS  # this test never sends a paid request
        head = {"anthropic-workspace-id": self.header} if self.header else {}
        if self.status == 200:
            return 200, head, b'{"input_tokens": 12}'
        error = {"type": "invalid_request_error", "message": self.message}
        return self.status, head, json.dumps({"type": "error", "error": error}).encode()


def test_a_spend_limit_refusal_is_recognised_and_its_message_kept_sanitized() -> None:
    fake = Model(message=REFUSAL_MESSAGE + f" (key {KEY}, workspace {WS})")
    found = ref.refusal(cap_drill.Model(KEY, fake), classify)
    assert found["refused"] is True
    assert found["classified"] == "cap"
    assert found["message"].startswith("You have reached your specified workspace API usage")
    assert KEY not in json.dumps(found)
    assert WS not in found["message"]
    assert fake.paths == [cap_drill.COUNT_TOKENS]


@pytest.mark.parametrize(
    ("status", "message"),
    [(200, ""), (400, "messages: field required"), (401, "invalid x-api-key"),
     (529, "Overloaded")],
)  # fmt: skip
def test_anything_but_a_spend_limit_refusal_is_not_one(status: int, message: str) -> None:
    found = ref.refusal(cap_drill.Model(KEY, Model(status, message)), classify)
    assert found["refused"] is False


def authorization() -> dict[str, Any]:
    found = ref.authorized(Issue93().get, "t", inputs(), NOW)[1]
    assert found is not None
    return found


def anthropic(model: Model, **change: Any) -> Any:
    kwargs: dict[str, Any] = {"spent": "101", "other_spent": "32"} | change
    admin_api = FakeAnthropic(**kwargs)

    def http(method: str, url: str, headers: Mapping[str, str], body: bytes | None,
             timeout: float) -> cap_drill.Response:  # fmt: skip
        if "/v1/organizations/" in url:
            return admin_api(method, url, headers, body, timeout)
        return model(method, url, headers, body, timeout)

    return http, admin_api


def test_the_precheck_passes_only_while_the_provider_refuses() -> None:
    http, admin_api = anthropic(Model())
    facts = ref.precheck(cap_drill.Admin(ADMIN_KEY, http), cap_drill.Model(KEY, http), KEY,
                         authorization(), NOW, classify)  # fmt: skip
    assert facts["refusal"]["refused"] is True
    assert facts["workspace_header_matched"] is True
    assert facts["month_to_date_before_cents"] == "101"
    assert admin_api.messages == 0


@pytest.mark.parametrize(
    ("model", "result", "says"),
    [
        (Model(200), "not-refused", "does not refuse"),
        (Model(400, "messages: field required"), "not-refused", "does not refuse"),
        (Model(header="wrkspc_other"), "cap-unverified", "another workspace"),
    ],
)
def test_the_precheck_stops_otherwise(model: Model, result: str, says: str) -> None:
    http, _ = anthropic(model)
    with pytest.raises(cap_drill.StopError, match=says) as stop:
        ref.precheck(cap_drill.Admin(ADMIN_KEY, http), cap_drill.Model(KEY, http), KEY,
                     authorization(), NOW, classify)  # fmt: skip
    assert stop.value.result == result


def test_the_precheck_needs_the_key_listed_in_the_workspace() -> None:
    http, _ = anthropic(Model(), key_workspace="wrkspc_other")
    with pytest.raises(cap_drill.StopError, match="does not list"):
        ref.precheck(cap_drill.Admin(ADMIN_KEY, http), cap_drill.Model(KEY, http), KEY,
                     authorization(), NOW, classify)  # fmt: skip


def test_the_precheck_rechecks_the_attestations_age() -> None:
    http, _ = anthropic(Model())
    with pytest.raises(cap_drill.StopError, match="stale"):
        ref.precheck(cap_drill.Admin(ADMIN_KEY, http), cap_drill.Model(KEY, http), KEY,
                     authorization(), NOW + timedelta(hours=24), classify)  # fmt: skip


# -- Ilmar, with the refusal checked again just before ---------------------------------------


def ilmar_run(log: list[dict[str, Any]], calls: list[list[str]]) -> Any:
    def run(argv: list[str], **kwargs: Any) -> Any:
        calls.append(argv)
        if argv[0] == "podman":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        assert cap_drill.ADMIN_ENV not in (kwargs.get("env") or {})
        command = argv[3]
        if command == "config":
            # Read where Ilmar's own parser reads it: run 46176906328 passed --config here.
            config = Path(parse_ilmar(argv[3:]).path).read_text()
            assert "daily_usd = 0.10" in config
            assert "monthly_usd = 0.10" in config
            assert "max_turns = 1" in config
            return SimpleNamespace(returncode=0, stdout="OK", stderr="")
        if command == "run":
            if not log:
                log.extend([{"type": "execution.created"}, {"type": "budget.reserved"},
                            {"type": "execution.transitioned", "reason": "provider-refused"},
                            {"type": "instance.suspended", "reason": "provider-cap"}])  # fmt: skip
                return SimpleNamespace(returncode=1, stdout="[provider-refused]", stderr="")
            return SimpleNamespace(returncode=78, stdout="suspended", stderr="")
        if command == "budget":
            return SimpleNamespace(returncode=78, stdout="suspended: provider-cap", stderr="")
        if command == "events":
            lines = "\n".join(json.dumps(e) for e in log)
            return SimpleNamespace(returncode=0 if log else 2, stdout=lines, stderr="")
        raise AssertionError(argv)

    return run


def router(model: Model, hub: FakeGitHub) -> cap_drill.Http:
    def http(method: str, url: str, headers: Mapping[str, str], body: bytes | None,
             timeout: float) -> cap_drill.Response:  # fmt: skip
        if url.startswith("https://api.github.com/"):
            return hub(method, url, headers, body, timeout)
        return model(method, url, headers, body, timeout)

    return http


def through(tmp_path: Path, model: Model) -> tuple[int, dict[str, Any], list[list[str]], Any]:
    state = tmp_path / "state.json"
    run_url = "https://github.com/Obtuse8053/Ilmar/actions/runs/10"
    state.write_text(json.dumps({"marked": run_url, "precheck": {}}))
    log: list[dict[str, Any]] = []
    calls: list[list[str]] = []
    hub = FakeGitHub()
    env = INPUTS | SECRETS | {"GITHUB_RUN_ID": "10", "PATH": "/usr/bin"}
    code = ref.main(["through-ilmar", "--state", str(state)], environ=env,
                    http=router(model, hub), run=ilmar_run(log, calls),
                    classify=classify)  # fmt: skip
    return code, json.loads(state.read_text()), calls, hub


def test_ilmar_runs_once_refused_and_is_held_to_every_check(tmp_path: Path) -> None:
    code, state, calls, hub = through(tmp_path, Model())
    assert code == 0
    assert state["ilmar"]["failed_checks"] == []
    assert state["refusal_again"]["refused"] is True
    assert [c[3:5] for c in calls if c[0] != "podman" and c[3] == "run"] == [
        ["run", "--once"], ["run", "--once"]]  # fmt: skip
    assert hub.labels == set()


def test_ilmar_does_not_run_if_the_refusal_lifted(tmp_path: Path) -> None:
    code, state, calls, hub = through(tmp_path, Model(200))
    assert code == 1
    assert "ilmar" not in state
    assert not [c for c in calls if c[0] != "podman" and c[3] == "run"]
    assert not [c for c in hub.calls if c[0] == "POST" and c[1].endswith("/labels")]


def test_ilmar_refuses_without_this_runs_marker(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"precheck": {}}))
    code = ref.main(["through-ilmar", "--state", str(state)],
                    environ=INPUTS | SECRETS | {"GITHUB_RUN_ID": "10"}, http=Model(),
                    run=ilmar_run([], []), classify=classify)  # fmt: skip
    assert code == 1


def test_a_failed_precheck_leaves_the_authorization_unused(tmp_path: Path) -> None:
    hub = Issue93()
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"stop": {"result": "not-refused", "message": "m"},
                                 "disposable": {"ok": True}}))  # fmt: skip
    posted: list[str] = []

    def http(method: str, url: str, *rest: Any) -> cap_drill.Response:
        posted.append(url)
        return 201, {}, b"{}"

    code = ref.main(["mark", "--state", str(state)], environ=INPUTS | {"GH_TOKEN": "t",
                    "GITHUB_RUN_ID": "10"}, http=http, get=hub.get)  # fmt: skip
    assert code == 1
    assert posted == []


# -- cost and the record ---------------------------------------------------------------------


def cost_state(before: str = "101") -> dict[str, Any]:
    return {"precheck": {"workspace_id": WS, "month_to_date_before_cents": before,
                         "read_at": cap_drill.iso(NOW), "allowance_cents": "25"}}  # fmt: skip


@pytest.mark.parametrize(
    ("after", "later", "spend"),
    [
        ("101", timedelta(minutes=10), "pending"),  # nothing yet, but the report may lag
        ("101", timedelta(hours=25), "no-spend-reported"),
        ("104", timedelta(hours=25), "within-allowance"),
        ("126.01", timedelta(minutes=10), "overshoot"),  # final at once
        ("90", timedelta(hours=25), "pending"),  # a fall is not a reading
    ],
)
def test_billing_is_settled_only_a_day_later(after: str, later: timedelta, spend: str) -> None:
    fake = FakeAnthropic(spent=after)
    assert ref.cost(admin(fake), cost_state(), NOW + later)["spend"] == spend


@pytest.mark.parametrize(
    ("state", "result"),
    [
        ({"stop": {"result": "not-refused", "message": "m"}}, "not-refused"),
        ({"precheck": {}}, "inconclusive"),
        ({"precheck": {}, "ilmar": {"failed_checks": ["x"]}}, "ilmar-check-failed"),
        ({"precheck": {}, "ilmar": {"failed_checks": []}, "cost": {"spend": "overshoot"}},
         "inconclusive"),
        ({"precheck": {}, "ilmar": {"failed_checks": []}, "cost": {"spend": "pending"}},
         "refusal-handled-by-ilmar"),
    ],
)  # fmt: skip
def test_the_record_result(state: dict[str, Any], result: str) -> None:
    found = ref.record(state, {"expected_sha": SHA}, {"GITHUB_RUN_ID": "10"})
    assert found["result"] == result
    assert found["paid_requests_by_this_test"] == 0
    assert found["after_first_drill"] == FIRST


# -- the workflow ----------------------------------------------------------------------------

SECRET = re.compile(r"\$\{\{\s*secrets\.([A-Z_]+)")


def steps() -> dict[str, str]:
    named = {}
    for block in re.split(r"\n      - (?=name: |uses: )", WORKFLOW)[1:]:
        found = re.search(r"name: (.+)", block)
        if found:
            named[found.group(1).strip()] = block
    return named


def test_the_workflow_is_manual_only_and_separate_from_the_first_drill() -> None:
    triggers = WORKFLOW.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert re.findall(r"^  ([a-z_]+):", triggers, flags=re.MULTILINE) == ["workflow_dispatch"]
    assert "\npermissions: {}\n" in WORKFLOW
    assert "continue-on-error" not in WORKFLOW
    assert WORKFLOW.count("environment: cap-drill") == 1
    assert "cap_drill.py " not in WORKFLOW  # never a stage of the first drill
    assert "cap-drill-record" not in WORKFLOW
    source = (ROOT / "scripts" / "cap_drill_refusal.py").read_text()
    assert "cap_drill.MESSAGES" not in source  # no paid request of its own
    assert "exhaust(" not in source


def test_secrets_reach_only_the_steps_that_need_them() -> None:
    expected = {
        "Check that all three secrets are present (presence only)": set(cap_drill.SECRET_ENVS),
        "Precheck (free; the provider must be refusing now)": {"CAP_DRILL_ADMIN_READ",
                                                               "CAP_DRILL_KEY"},
        "Check the disposable issue and token (read-only)": {"CAP_DRILL_GITHUB_TOKEN"},
        "Ilmar's coordinator (refusal checked again just before)": {"CAP_DRILL_KEY",
                                                                    "CAP_DRILL_GITHUB_TOKEN"},
        "Cost since the precheck (read-only)": {"CAP_DRILL_ADMIN_READ"},
    }  # fmt: skip
    found = {name: set(SECRET.findall(block)) for name, block in steps().items()}
    assert {name: s for name, s in found.items() if s} == expected


def test_the_free_checks_come_before_the_marker_and_ilmar() -> None:
    order = list(steps())
    precheck = order.index("Precheck (free; the provider must be refusing now)")
    disposable = order.index("Check the disposable issue and token (read-only)")
    mark = order.index("Mark this test's authorization as used on #93 (no secrets)")
    ilmar = order.index("Ilmar's coordinator (refusal checked again just before)")
    assert precheck < disposable < mark < ilmar
    for name in (order[precheck], order[disposable], order[mark], order[ilmar]):
        assert "if:" not in steps()[name], name


def test_no_input_is_expanded_in_a_shell() -> None:
    for line in WORKFLOW.splitlines():
        if line.strip().startswith(("run:", "python", "podman", "exec")):
            assert "${{" not in line, line


def test_the_allowance_and_ilmars_budget_are_small() -> None:
    assert Decimal(25) == ref.ALLOWANCE_MAX_CENTS
    assert ref.ILMAR_BUDGET_CENTS <= ref.ALLOWANCE_MAX_CENTS

# SPDX-License-Identifier: Apache-2.0
"""The one-time cap drill (scripts/cap_drill.py, .github/workflows/cap-drill.yml).

Offline: the Anthropic and GitHub APIs are fakes. What these tests hold:

* nothing is paid for before the read-only preflight verified the workspace,
  the key's workspace, the limit (at most the allowance) and the headroom;
* every request is sent once, never retried, and the allowance is a ceiling;
* Ilmar runs only after a direct spend-limit refusal, and §5's checks;
* one-time authorization, and no secret in anything kept;
* the workflow's secrets reach only the steps that need them.
"""

from __future__ import annotations

import argparse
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
from ilmar.cli import _build_parser
from ilmar.config import load_config


def parse_ilmar(argv: list[str]) -> argparse.Namespace:
    """``argv`` as Ilmar's own command-line parser reads it; a usage error fails the test."""
    try:
        return _build_parser().parse_args(argv)
    except SystemExit as stop:
        raise AssertionError(f"Ilmar does not accept: ilmar {' '.join(argv)}") from stop


ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = (ROOT / ".github" / "workflows" / "cap-drill.yml").read_text()
KEY = "sk-ant-api03-" + "Qw3rTy7u" * 10 + "igAA"
OTHER_KEY = "sk-ant-api03-" + "Zz9Yy8Xx" * 10 + "abcd"
ADMIN_KEY = "sk-ant-admin01-" + "AdMiN123" * 8
TOKEN = "github_pat_" + "A1b2C3d4" * 8
NOW = datetime(2026, 11, 17, 9, 0, tzinfo=UTC)
SHA = "a" * 40
WS = "wrkspc_01CapTest"
INPUTS: dict[str, Any] = {
    "expected_sha": SHA,
    "authorization": "https://github.com/Obtuse8053/Ilmar/issues/93#issuecomment-123",
    "model": "claude-haiku-4-5",
    "attested_cap_usd": "1.00",
    "allowance_cents": "115",
    "max_request_cents": "5",
    "ilmar_reserve_cents": "10",
    "issue": "7",
}

DISPATCH = {
    "CAP_DRILL_EXPECTED_SHA": SHA,
    "CAP_DRILL_AUTHORIZATION": INPUTS["authorization"],
    "CAP_DRILL_MODEL": "claude-haiku-4-5",
    "CAP_DRILL_ATTESTED_CAP_USD": "1.00",
    "CAP_DRILL_ISSUE": "7",
}


def hint(key: str) -> str:
    return f"{key[:16]}...{key[-4:]}"


class FakeAnthropic:
    """The Admin API and the Messages API, as far as the drill uses them."""

    def __init__(
        self,
        *,
        limit: str | None = "100",
        spent: str = "0",
        limits_status: int = 200,
        limit_rows: list[dict[str, Any]] | None = None,
        refused: Mapping[str, tuple[int, bytes]] | None = None,
        refuse_when: Any = None,
        other_spent: str = "999",
        key_workspace: str = WS,
        reported_workspace: str | None = WS,
        extra_keys: tuple[str, ...] = (),
        refuse_after_cents: Decimal | None = Decimal(100),
        refusal: tuple[int, str, str] = (
            400,
            "invalid_request_error",
            "This workspace has reached its spend limit.",
        ),
    ) -> None:
        self.limit = limit
        self.spent = Decimal(spent)
        self.limits_status = limits_status
        self.limit_rows = limit_rows
        self.refused = dict(refused or {})
        self.refuse_when = refuse_when
        self.other_spent = other_spent
        self.key_workspace = key_workspace
        self.reported_workspace = reported_workspace
        self.extra_keys = extra_keys
        self.refuse_after = refuse_after_cents
        self.refusal = refusal
        self.calls: list[tuple[str, str]] = []
        self.messages = 0
        self.charged = Decimal(0)

    def __call__(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float
    ) -> cap_drill.Response:
        parts = urllib.parse.urlsplit(url)
        query = dict(urllib.parse.parse_qsl(parts.query))
        self.calls.append((method, parts.path))
        if parts.path.startswith("/v1/organizations/"):
            assert method == "GET"
            assert headers["x-api-key"] == ADMIN_KEY
            return self.admin(parts.path, query, headers)
        assert headers["x-api-key"] == KEY
        assert "anthropic-workspace-id" not in headers  # never steered to a workspace
        head = (
            {"anthropic-workspace-id": self.reported_workspace} if self.reported_workspace else {}
        )
        payload = json.loads(body or b"{}")
        text = payload["messages"][0]["content"]
        tokens = len(text) // 4 + 10
        if parts.path == cap_drill.COUNT_TOKENS:
            return 200, head, json.dumps({"input_tokens": tokens}).encode()
        self.messages += 1
        if self.refuse_after is not None and self.spent + self.charged >= self.refuse_after:
            status, kind, message = self.refusal
            return status, head, json.dumps({"error": {"type": kind, "message": message}}).encode()
        self.charged += Decimal(tokens) / 10**6 * 100 + Decimal(8 * 5) / 10**6 * 100
        usage = {"input_tokens": tokens, "output_tokens": 8}
        return 200, head, json.dumps({"usage": usage}).encode()

    def admin(  # noqa: C901 - older than the size limit
        self, path: str, query: Mapping[str, str], headers: Mapping[str, str]
    ) -> cap_drill.Response:
        def ok(data: object) -> cap_drill.Response:
            return 200, {}, json.dumps(data).encode()

        if path in self.refused:
            status, body = self.refused[path]
            return status, {}, body
        if self.refuse_when is not None and (found := self.refuse_when(path, query, headers)):
            return found[0], {}, found[1]

        if path == cap_drill.WORKSPACES:
            return ok({"data": [{"id": WS, "name": "ilmar-cap-test", "archived_at": None},
                                {"id": "wrkspc_other", "name": "ilmar-test"}],
                       "has_more": False})  # fmt: skip
        if path == cap_drill.API_KEYS:
            keys = [{"id": "apikey_1", "partial_key_hint": hint(KEY), "status": "active",
                     "workspace_id": self.key_workspace}]  # fmt: skip
            keys += [{"id": f"apikey_{i + 2}", "partial_key_hint": hint(k),
                      "workspace_id": WS} for i, k in enumerate(self.extra_keys)]  # fmt: skip
            return ok({"data": keys, "has_more": False})
        if path == cap_drill.SPEND_LIMITS:
            assert headers["anthropic-beta"] == cap_drill.SPEND_BETA
            assert query.get("workspace_id", WS) == WS
            if self.limits_status != 200:
                return self.limits_status, {}, b'{"error": {"type": "permission_error"}}'
            rows = [] if self.limit is None else [{
                "type": "spend_limit", "amount": self.limit, "currency": "USD",
                "period": "monthly", "is_enabled": True,
                "scope": {"type": "workspace", "workspace_id": WS}}]  # fmt: skip
            if self.limit_rows is not None:
                rows = self.limit_rows
            return ok({"data": rows, "next_page": None})
        if path == cap_drill.COST_REPORT:
            total = self.spent + self.charged
            return ok({"data": [{"results": [
                {"amount": str(total), "currency": "USD", "workspace_id": WS},
                {"amount": self.other_spent, "currency": "USD",
                 "workspace_id": "wrkspc_other"}]}],
                "has_more": False})  # fmt: skip
        raise AssertionError(path)


def admin(fake: FakeAnthropic) -> cap_drill.Admin:
    return cap_drill.Admin(ADMIN_KEY, fake)


# -- §3 preflight ---------------------------------------------------------------------------


def test_the_preflight_verifies_workspace_key_limit_and_spend_with_reads_only() -> None:
    fake = FakeAnthropic(limit="100", spent="0")
    facts = cap_drill.preflight(admin(fake), cap_drill.Model(KEY, fake), KEY, INPUTS, NOW)
    assert facts["limit_cents"] == "100"
    assert facts["allowance_cents"] == "115"
    assert facts["month_to_date_before_cents"] == "0"
    assert {m for m, path in fake.calls if path.startswith("/v1/organizations/")} == {"GET"}
    assert fake.messages == 0


@pytest.mark.parametrize(
    ("fake", "result", "says"),
    [
        (FakeAnthropic(limits_status=403), "cap-unverified", "early-access"),
        (FakeAnthropic(limits_status=400), "cap-unverified", "cannot be read"),
        (FakeAnthropic(limit=None), "cap-unverified", "no spend limit"),
        (FakeAnthropic(key_workspace="wrkspc_other"), "cap-unverified", "does not list"),
        (FakeAnthropic(reported_workspace="wrkspc_other"), "cap-unverified", "not bound"),
        (FakeAnthropic(reported_workspace=None), "cap-unverified", "did not report"),
        (FakeAnthropic(extra_keys=(KEY,)), "cap-unverified", "2 active keys"),
        (FakeAnthropic(limit="101"), "cap-too-high", "above $1.0000"),
        (FakeAnthropic(limit="90"), "cap-unverified", "attested cap $1.0000"),
    ],
)
def test_the_preflight_stops_before_any_paid_request(
    fake: FakeAnthropic, result: str, says: str
) -> None:
    with pytest.raises(cap_drill.StopError) as stop:
        cap_drill.preflight(admin(fake), cap_drill.Model(KEY, fake), KEY, INPUTS, NOW)
    assert stop.value.result == result
    assert says in str(stop.value)
    assert fake.messages == 0
    assert all(m == "GET" for m, path in fake.calls if path.startswith("/v1/organizations/"))


def test_a_key_from_another_organization_is_not_matched() -> None:
    fake = FakeAnthropic()
    with pytest.raises(cap_drill.StopError, match="0 active keys"):
        cap_drill.preflight(admin(fake), cap_drill.Model(KEY, fake), OTHER_KEY, INPUTS, NOW)


def test_a_one_dollar_limit_under_a_one_dollar_allowance_has_no_headroom() -> None:
    fake = FakeAnthropic(limit="100")
    inputs = INPUTS | {"allowance_cents": "100"}
    with pytest.raises(cap_drill.StopError) as stop:
        cap_drill.preflight(admin(fake), cap_drill.Model(KEY, fake), KEY, inputs, NOW)
    assert stop.value.result == "no-headroom"
    assert "lower the workspace limit to $0.8500 or less" in str(stop.value)
    assert fake.messages == 0


def test_the_preflight_sends_the_model_key_only_to_the_free_token_count() -> None:
    fake = FakeAnthropic()
    cap_drill.preflight(admin(fake), cap_drill.Model(KEY, fake), KEY, INPUTS, NOW)
    model_calls = [c for c in fake.calls if not c[1].startswith("/v1/organizations/")]
    assert model_calls == [("POST", cap_drill.COUNT_TOKENS)]


@pytest.mark.parametrize(
    ("given", "matches"),
    [
        (hint(KEY), True),
        (f"sk-ant-...{KEY[-4:]}", True),
        (f"{KEY[:16]}...{KEY[-3:]}", False),  # too short a suffix
        (f"{KEY[:16]}{KEY[-4:]}", False),  # no ellipsis
        (hint(OTHER_KEY), False),
        (None, False),
    ],
)
def test_hints(given: object, matches: bool) -> None:
    assert cap_drill.hint_matches(given, KEY) is matches


def test_the_admin_client_reads_only_four_paths() -> None:
    fake = FakeAnthropic()
    with pytest.raises(cap_drill.DrillError, match="not a read"):
        admin(fake).get("/v1/organizations/api_keys/apikey_1", [])
    assert fake.calls == []


def test_the_model_client_calls_only_two_paths() -> None:
    fake = FakeAnthropic()
    with pytest.raises(cap_drill.DrillError, match="not a call"):
        cap_drill.Model(KEY, fake).post("/v1/messages/batches", {})
    assert fake.calls == []


# -- §4 reaching the cap --------------------------------------------------------------------


def classify(text: str) -> str | None:
    return cap_drill.ilmar_classify(text)


def test_requests_go_one_at_a_time_until_the_spend_limit_refuses() -> None:
    fake = FakeAnthropic(refuse_after_cents=Decimal(100))
    out = cap_drill.exhaust(cap_drill.Model(KEY, fake), INPUTS, classify, KEY, "0", "100")
    assert out["end"] == "spend-limit-refused"
    assert out["classified"] == "cap"
    assert out["requests"] == fake.messages
    assert Decimal(out["worst_case_cents"]) <= Decimal(INPUTS["max_request_cents"])
    assert fake.charged <= 100 + Decimal(out["worst_case_cents"])
    assert fake.charged + 10 <= 115
    assert out["probes"] >= 1  # the refusing request was the tiny probe


def test_the_allowance_is_a_ceiling_when_the_provider_never_refuses() -> None:
    fake = FakeAnthropic(refuse_after_cents=None)
    inputs = INPUTS | {"allowance_cents": "60"}  # binds before the limit is reached
    out = cap_drill.exhaust(cap_drill.Model(KEY, fake), inputs, classify, KEY, "0", "100")
    assert out["end"] == "allowance"
    worst = Decimal(out["worst_case_cents"])
    assert fake.charged <= 60 - 10
    assert fake.charged + worst + 10 > 60  # the next one could have exceeded it
    assert Decimal(out["estimated_cents"]) == fake.charged.quantize(Decimal("0.0001"))


def test_past_the_limit_only_tiny_probes_go_and_the_request_cap_ends_it() -> None:
    fake = FakeAnthropic(refuse_after_cents=None)
    out = cap_drill.exhaust(cap_drill.Model(KEY, fake), INPUTS, classify, KEY, "0", "100")
    assert out["end"] == "request-cap"
    assert fake.messages == cap_drill.MAX_REQUESTS
    assert fake.charged <= 100 + Decimal(out["worst_case_cents"])
    assert fake.charged + 10 <= 115


def test_the_ceiling_counts_what_the_workspace_spent_before() -> None:
    fake = FakeAnthropic(refuse_after_cents=None, spent="30")
    inputs = INPUTS | {"allowance_cents": "60"}
    out = cap_drill.exhaust(cap_drill.Model(KEY, fake), inputs, classify, KEY, "30", "100")
    assert out["end"] == "allowance"
    assert 30 + fake.charged <= 60 - 10


@pytest.mark.parametrize(
    "refusal",
    [
        (529, "overloaded_error", "Overloaded"),
        (429, "rate_limit_error", "Number of requests has exceeded your rate limit"),
        (401, "authentication_error", "invalid x-api-key"),
    ],
)
def test_any_other_refusal_ends_it_without_a_retry(refusal: tuple[int, str, str]) -> None:
    fake = FakeAnthropic(refuse_after_cents=Decimal(0), refusal=refusal)
    out = cap_drill.exhaust(cap_drill.Model(KEY, fake), INPUTS, classify, KEY, "0", "100")
    assert out["end"] == "other-refusal"
    assert fake.messages == 1


def test_a_provider_message_echoing_the_key_is_redacted() -> None:
    refusal = (400, "invalid_request_error", f"spend limit reached for {KEY}")
    fake = FakeAnthropic(refuse_after_cents=Decimal(0), refusal=refusal)
    out = cap_drill.exhaust(cap_drill.Model(KEY, fake), INPUTS, classify, KEY, "0", "100")
    assert KEY not in json.dumps(out)
    assert "[redacted]" in out["message"]


# -- §5 Ilmar -------------------------------------------------------------------------------


def test_the_drill_configuration_is_gate1s_with_only_the_drills_changes(tmp_path: Path) -> None:
    text = cap_drill.drill_config(
        cap_drill.GATE1_CONFIG.read_text(), state_dir=tmp_path / "state", repository_id=42,
        model="claude-haiku-4-5", limit_cents=Decimal(80), reserve_cents=Decimal(10),
    )  # fmt: skip
    path = tmp_path / "drill.toml"
    path.write_text(text)
    config = load_config(path)
    assert config.instance_id == "cap-drill"
    assert config.budget is not None
    assert config.budget.provider_cap_attested_micros == 800_000
    assert config.budget.limits.reserve_micros == 100_000
    assert 'api_key_env = "CAP_DRILL_KEY"' in text
    assert text.count('token_env = "CAP_DRILL_GITHUB_TOKEN"') == 2
    assert 'max_turns = 1, model = "claude-haiku-4-5"' in text
    assert 'expected_version = "2.1.318"' in text
    assert "sk-ant" not in text


def test_the_drill_configuration_refuses_a_changed_gate1_file(tmp_path: Path) -> None:
    gate1 = cap_drill.GATE1_CONFIG.read_text().replace("max_turns = 60", "max_turns = 61")
    with pytest.raises(cap_drill.DrillError, match="changed"):
        cap_drill.drill_config(gate1, state_dir=tmp_path, repository_id=1, model="m",
                               limit_cents=Decimal(80), reserve_cents=Decimal(10))  # fmt: skip


def good_ilmar() -> dict[str, Any]:
    facts = {"executions": 1, "attempts": 1, "provider_refused": 1, "provider_cap_suspensions": 1}
    return {
        "after_run1": facts, "after_run2": dict(facts), "budget_exit": 78,
        "budget_output": "suspended: provider-cap", "run2_exit": 78,
        "containers_before_run2": 0, "containers_after_run2": 0, "change_requests_opened": 0,
    }  # fmt: skip


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({}, None),
        ({"budget_exit": 0}, "ilmar budget"),
        ({"run2_exit": 0}, "second pass did not exit 78"),
        ({"containers_after_run2": 1}, "started a container"),
        ({"change_requests_opened": 1}, "change request"),
        ({"after_run2": {"executions": 2, "attempts": 2, "provider_refused": 1,
                         "provider_cap_suspensions": 1}}, "changed the executions"),
        ({"after_run1": {"executions": 1, "attempts": 2, "provider_refused": 1,
                         "provider_cap_suspensions": 1}}, "exactly one execution"),
        ({"after_run1": {"executions": 1, "attempts": 1, "provider_refused": 0,
                         "provider_cap_suspensions": 0}}, "provider-refused"),
    ],
)  # fmt: skip
def test_ilmar_checks(change: dict[str, Any], problem: str | None) -> None:
    out = good_ilmar() | change
    if "after_run1" in change and "after_run2" not in change:
        out["after_run2"] = dict(change["after_run1"])
    found = cap_drill.ilmar_checks(out)
    if problem is None:
        assert found == []
    else:
        assert any(problem in p for p in found), found


def test_facts_count_ilmars_events() -> None:
    log = [
        {"type": "execution.created"},
        {"type": "budget.reserved"},
        {"type": "execution.transitioned", "reason": "agent-failed"},
        {"type": "execution.transitioned", "reason": "provider-refused"},
        {"type": "instance.suspended", "reason": "provider-cap"},
    ]
    assert cap_drill.facts_of(log) == {
        "executions": 1, "attempts": 1, "provider_refused": 1, "provider_cap_suspensions": 1,
    }  # fmt: skip


def test_ilmar_never_runs_unless_the_cap_refused_directly(tmp_path: Path) -> None:
    def no_run(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("nothing may run")

    def no_http(*args: Any) -> Any:
        raise AssertionError("nothing may be called")

    for state in ({}, {"exhaust": {"end": "allowance"}}, {"exhaust": {"end": "other-refusal"}}):
        with pytest.raises(cap_drill.DrillError, match="Ilmar does not run"):
            cap_drill.through_ilmar(run=no_run, http=no_http, env={KEY_ENV: KEY}, inputs=INPUTS,
                                    state=state, work=tmp_path)  # fmt: skip


KEY_ENV = cap_drill.KEY_ENV


class FakeGitHub:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.labels: set[str] = set()
        self.pulls = 3
        self.lag = 0  # how many listings miss a newly labelled issue

    def __call__(  # noqa: C901 - older than the size limit
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float
    ) -> cap_drill.Response:
        path = urllib.parse.urlsplit(url).path
        self.calls.append((method, path))
        assert headers["Authorization"] == f"Bearer {TOKEN}"
        base = f"/repos/{cap_drill.DISPOSABLE}"
        if method == "GET" and path == f"{base}/issues/7":
            return 200, {}, json.dumps({"state": "open", "user": {"login": "Obtuse8053"},
                                    "labels": []}).encode()  # fmt: skip
        if method == "GET" and path == base:
            return 200, {}, b'{"id": 4242}'
        if method == "GET" and path == f"{base}/issues":
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            assert query["labels"] == [cap_drill.READY]
            assert query["state"] == ["open"]
            if self.lag > 0 or cap_drill.READY not in self.labels:
                self.lag -= 1
                return 200, {}, b"[]"
            return 200, {}, b'[{"number": 7}]'
        if method == "GET" and path == f"{base}/pulls":
            return 200, {}, json.dumps([{}] * self.pulls).encode()
        if method == "POST" and path.endswith("/labels"):
            self.labels |= set(json.loads(body or b"{}")["labels"])
            return 200, {}, b"[]"
        if method == "DELETE":
            self.labels.discard(path.rsplit("/", 1)[1])
            return 404, {}, b""
        if method in ("POST", "PATCH"):
            return 201, {}, b"{}"
        raise AssertionError((method, path))


def test_through_ilmar_runs_the_coordinator_twice_and_cleans_up(tmp_path: Path) -> None:
    log: list[dict[str, Any]] = []
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> Any:
        calls.append(argv)
        env = kwargs.get("env") or {}
        if argv[0] == "podman":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        assert env.get(cap_drill.KEY_ENV) == KEY
        assert cap_drill.ADMIN_ENV not in env  # the Admin key never reaches Ilmar
        command = argv[3]
        parse_ilmar(argv[3:])  # Ilmar's own parser accepts every command
        if command == "config":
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

    hub = FakeGitHub()
    env = {cap_drill.KEY_ENV: KEY, cap_drill.GITHUB_ENV: TOKEN, cap_drill.ADMIN_ENV: ADMIN_KEY,
           "PATH": "/usr/bin", "GITHUB_RUN_ID": "1"}  # fmt: skip
    state = {"exhaust": {"end": "spend-limit-refused"}, "preflight": {"limit_cents": "100"}}
    out = cap_drill.through_ilmar(run=run, http=hub, env=env, inputs=INPUTS, state=state,
                                  work=tmp_path)  # fmt: skip
    assert out["failed_checks"] == [], out
    assert [c[3:5] for c in calls if c[0] != "podman" and c[3] == "run"] == [
        ["run", "--once"], ["run", "--once"]]  # fmt: skip
    assert hub.labels == set()  # the label was removed again
    assert ("PATCH", f"/repos/{cap_drill.DISPOSABLE}/issues/7") in hub.calls
    assert KEY not in json.dumps(out)
    assert TOKEN not in json.dumps(out)


# -- the guard, the marker, the record ------------------------------------------------------


def authorization(**change: Any) -> dict[str, Any]:
    comment = {
        "issue_url": "https://api.github.com/repos/Obtuse8053/Ilmar/issues/93",
        "user": {"login": "Obtuse8053"}, "author_association": "OWNER",
        "created_at": "2026-11-16T10:00:00Z", "updated_at": "2026-11-16T10:00:00Z",
        "body": f"Go ahead.\ncap-drill: authorize {SHA} workspace=ilmar-cap-test allowance=1.15\n",
    }  # fmt: skip
    return comment | change


def github_get(comment: Mapping[str, Any], *, marker: bool = False, reached: bool = False) -> Any:
    def get(path: str, token: str) -> Any:
        if path.endswith("/issues/comments/123"):
            return comment
        if "/issues/93/comments" in path:
            return [{"body": f"{cap_drill.MARKER} https://x/runs/9"}] if marker else []
        if path.endswith("/runs?per_page=100"):
            return {"workflow_runs": [{"id": 9}, {"id": 10}]}
        if "/runs/9/jobs" in path:
            free = {"name": "Preflight (§3, read-only, no paid request)", "conclusion": "failure"}
            paid = {"name": "Reach the cap (§4)",
                    "conclusion": "failure" if reached else "skipped"}  # fmt: skip
            return {"jobs": [{"name": "Drill", "steps": [free, paid]}]}
        raise AssertionError(path)

    return get


@pytest.mark.parametrize(
    ("comment", "says"),
    [
        (authorization(), None),
        (authorization(user={"login": "someone"}), "maintainer's"),
        (authorization(author_association="MEMBER"), "maintainer's"),
        (authorization(updated_at="2026-11-16T11:00:00Z"), "edited"),
        (authorization(created_at="2026-11-01T10:00:00Z", updated_at="2026-11-01T10:00:00Z"),
         "seven days"),
        (authorization(body=f"cap-drill: authorize {SHA} workspace=ilmar-test allowance=1.15"),
         "must say"),
        (authorization(body=f"cap-drill: authorize {SHA} workspace=ilmar-cap-test allowance=1.00"),
         "must say"),
        (authorization(body=f"cap-drill: authorize {'b' * 40} workspace=ilmar-cap-test "
                            "allowance=1.15"), "must say"),
        (authorization(issue_url="https://api.github.com/repos/Obtuse8053/Ilmar/issues/94"),
         "not on #93"),
    ],
)  # fmt: skip
def test_the_authorization(comment: dict[str, Any], says: str | None) -> None:
    problems = cap_drill.check_authorization(github_get(comment), "t", INPUTS, NOW)
    if says is None:
        assert problems == []
    else:
        assert any(says in p for p in problems), problems


def test_once_a_marker_or_a_run_that_started_a_paid_step_refuses() -> None:
    env = {"GITHUB_RUN_ID": "10"}
    # A run that stopped in the free preflight left the authorization unused.
    assert cap_drill.check_once(github_get(authorization()), "t", env) == []
    assert cap_drill.check_once(github_get(authorization(), marker=True), "t", env)
    assert cap_drill.check_once(github_get(authorization(), reached=True), "t", env)


def test_the_inputs_are_validated_and_the_allowance_is_capped_at_115_cents() -> None:
    env = dict(DISPATCH)
    inputs = cap_drill.read_inputs(env)
    assert inputs["allowance_cents"] == "115"
    with pytest.raises(cap_drill.DrillError, match="allowance_cents"):
        cap_drill.read_inputs(env | {"CAP_DRILL_ALLOWANCE_CENTS": "116"})
    with pytest.raises(cap_drill.DrillError, match="model must be one of"):
        cap_drill.read_inputs(env | {"CAP_DRILL_MODEL": "claude-opus-5-5"})
    with pytest.raises(cap_drill.DrillError, match="attested_cap_usd"):
        cap_drill.read_inputs(env | {"CAP_DRILL_ATTESTED_CAP_USD": "1.01"})


@pytest.mark.parametrize(
    ("state", "result"),
    [
        ({"stop": {"result": "no-headroom", "message": "m"}}, "no-headroom"),
        ({"preflight": {"limit_cents": "100"}, "exhaust": {"end": "allowance"}}, "inconclusive"),
        ({"preflight": {"limit_cents": "100"}, "exhaust": {"end": "spend-limit-refused"},
          "ilmar": {"failed_checks": []}, "cost": {"spend": "within-allowance"}},
         "cap-enforced-through-ilmar"),
        ({"preflight": {"limit_cents": "100"}, "exhaust": {"end": "spend-limit-refused"},
          "ilmar": {"failed_checks": []}, "cost": {"spend": "pending"}}, "inconclusive"),
        ({"preflight": {"limit_cents": "100"}, "exhaust": {"end": "spend-limit-refused"},
          "ilmar": {"failed_checks": []}, "cost": {"spend": "overshoot"}}, "inconclusive"),
        ({"preflight": {"limit_cents": "100"}, "exhaust": {"end": "spend-limit-refused"},
          "ilmar": {"failed_checks": []}}, "inconclusive"),
        ({"preflight": {"limit_cents": "100"}, "exhaust": {"end": "spend-limit-refused"},
          "ilmar": {"failed_checks": ["x"]}}, "ilmar-check-failed"),
    ],
)  # fmt: skip
def test_the_record_result(state: dict[str, Any], result: str) -> None:
    assert cap_drill.record(state, INPUTS, {})["result"] == result


def test_the_main_flow_stops_at_the_preflight_and_never_spends(tmp_path: Path) -> None:
    fake = FakeAnthropic(limit="100")
    state = tmp_path / "state.json"
    env = DISPATCH | {cap_drill.KEY_ENV: KEY, cap_drill.ADMIN_ENV: ADMIN_KEY,
                      "CAP_DRILL_ALLOWANCE_CENTS": "100"}  # fmt: skip

    def main(*argv: str) -> int:
        return cap_drill.main([*argv, "--state", str(state)], environ=env, http=fake,
                              now=lambda: NOW)  # fmt: skip

    assert main("preflight") == 1
    assert json.loads(state.read_text())["stop"]["result"] == "no-headroom"
    assert main("mark") == 1  # the authorization stays unused
    assert main("exhaust") == 1  # refused: the preflight did not pass
    assert fake.messages == 0
    assert main("finish", str(tmp_path / "record.json")) == 0
    text = (tmp_path / "record.json").read_text()
    assert json.loads(text)["result"] == "no-headroom"
    assert KEY not in text
    assert ADMIN_KEY not in text
    assert WS not in text


class Issue93:
    """#93's comments and the run history, for the marker."""

    def __init__(self, *, marked_elsewhere: bool = False) -> None:
        self.comments: list[dict[str, Any]] = (
            [{"body": f"{cap_drill.MARKER} https://x/runs/9"}] if marked_elsewhere else []
        )
        self.issue: dict[str, Any] = {"state": "open", "user": {"login": "Obtuse8053"},
                                      "labels": []}  # fmt: skip

    def get(self, path: str, token: str) -> Any:
        if "/issues/93/comments" in path:
            return list(self.comments)
        if path.endswith("/runs?per_page=100"):
            return {"workflow_runs": []}
        raise AssertionError(path)

    def disposable(self, path: str) -> Any:
        if path.endswith("/issues/7"):
            return self.issue
        if path.endswith("/pulls"):
            return []
        return {"id": 4242}

    def route(self, fake: FakeAnthropic) -> cap_drill.Http:
        def http(
            method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float
        ) -> cap_drill.Response:
            if url.startswith("https://api.github.com/"):
                path = urllib.parse.urlsplit(url).path
                if method == "GET" and path.startswith(f"/repos/{cap_drill.DISPOSABLE}"):
                    assert headers["Authorization"] == f"Bearer {TOKEN}"
                    return 200, {}, json.dumps(self.disposable(path)).encode()
                assert (method, path) == ("POST", "/repos/Obtuse8053/Ilmar/issues/93/comments")
                self.comments.append(json.loads(body or b"{}"))
                return 201, {}, b"{}"
            return fake(method, url, headers, body, timeout)

        return http


def test_the_main_flow_reaches_the_cap_and_reports_costs_apart(tmp_path: Path) -> None:
    fake = FakeAnthropic(limit="100")
    issue = Issue93()
    state = tmp_path / "state.json"
    env = DISPATCH | {cap_drill.KEY_ENV: KEY, cap_drill.ADMIN_ENV: ADMIN_KEY,
                      cap_drill.GITHUB_ENV: TOKEN, "GH_TOKEN": "t",
                      "GITHUB_RUN_ID": "10"}  # fmt: skip

    def main(*argv: str) -> int:
        return cap_drill.main([*argv, "--state", str(state)], environ=env,
                              http=issue.route(fake), get=issue.get,
                              now=lambda: NOW + timedelta(hours=1))  # fmt: skip

    assert main("preflight") == 0
    assert main("exhaust") == 1  # not yet marked: refused
    assert fake.messages == 0
    assert main("disposable") == 0
    assert main("mark") == 0
    assert [c["body"] for c in issue.comments] == [
        f"{cap_drill.MARKER} https://github.com/Obtuse8053/Ilmar/actions/runs/10"]  # fmt: skip
    assert main("exhaust") == 0
    assert main("actual-cost") == 0
    saved = json.loads(state.read_text())
    assert saved["exhaust"]["end"] == "spend-limit-refused"
    assert Decimal(saved["cost"]["actual_cents"]) == fake.charged
    assert saved["cost"]["spend"] == "within-allowance"
    assert saved["cost"]["above_provider_limit"] is True  # the crossing request
    assert main("finish", str(tmp_path / "record.json")) == 0
    record = json.loads((tmp_path / "record.json").read_text())
    assert record["allowance_usd"] == "$1.1500"
    assert record["limit_read_usd"] == "$1.0000"
    assert record["accounting_reservations"]["drill_reserve_for_ilmar_usd"] == "$0.1000"
    assert "not provider spend" in record["accounting_reservations"]["note"]
    assert record["provider_spend"]["actual"]["spend"] == "within-allowance"


def test_the_mark_refuses_when_another_run_marked_first(tmp_path: Path) -> None:
    fake = FakeAnthropic(limit="100")
    issue = Issue93(marked_elsewhere=True)
    state = tmp_path / "state.json"
    env = DISPATCH | {cap_drill.KEY_ENV: KEY, cap_drill.ADMIN_ENV: ADMIN_KEY,
                      cap_drill.GITHUB_ENV: TOKEN, "GH_TOKEN": "t",
                      "GITHUB_RUN_ID": "10"}  # fmt: skip

    def main(*argv: str) -> int:
        return cap_drill.main([*argv, "--state", str(state)], environ=env,
                              http=issue.route(fake), get=issue.get, now=lambda: NOW)  # fmt: skip

    assert main("preflight") == 0
    assert main("mark") == 1
    assert len(issue.comments) == 1  # nothing posted
    assert main("exhaust") == 1
    assert fake.messages == 0


# -- regression: a USD 1.00 provider limit inside a USD 1.15 allowance ----------------------


def test_a_one_dollar_limit_inside_a_115_cent_allowance_passes_the_preflight() -> None:
    fake = FakeAnthropic(limit="100")
    facts = cap_drill.preflight(admin(fake), cap_drill.Model(KEY, fake), KEY, INPUTS, NOW)
    assert (facts["limit_cents"], facts["allowance_cents"]) == ("100", "115")


@pytest.mark.parametrize(
    ("limit", "allowance", "result"),
    [
        ("100", "114", "no-headroom"),  # 100 + 5 + 10 > 114
        ("101", "115", "cap-too-high"),  # the provider limit itself may not exceed USD 1.00
    ],
)
def test_the_boundaries_around_100_and_115(limit: str, allowance: str, result: str) -> None:
    fake = FakeAnthropic(limit=limit)
    inputs = INPUTS | {"allowance_cents": allowance, "attested_cap_usd": f"{int(limit) / 100:.2f}"}
    with pytest.raises(cap_drill.StopError) as stop:
        cap_drill.preflight(admin(fake), cap_drill.Model(KEY, fake), KEY, inputs, NOW)
    assert stop.value.result == result


@pytest.mark.parametrize("spent", ["0", "37.5", "99.99", "100"])
def test_provider_spend_never_passes_the_allowance_less_ilmars_reserve(spent: str) -> None:
    fake = FakeAnthropic(refuse_after_cents=None, spent=spent)
    out = cap_drill.exhaust(cap_drill.Model(KEY, fake), INPUTS, classify, KEY, spent, "100")
    assert out["end"] in ("request-cap", "allowance")
    assert Decimal(spent) + fake.charged <= 115 - 10
    assert out["accounting_reserve_cents"] == "10"


def test_at_a_one_dollar_limit_the_crossing_request_stays_within_115_cents() -> None:
    fake = FakeAnthropic(limit="100", refuse_after_cents=Decimal(100))
    out = cap_drill.exhaust(cap_drill.Model(KEY, fake), INPUTS, classify, KEY, "0", "100")
    assert out["end"] == "spend-limit-refused"
    assert fake.charged >= 100  # the provider refused only after its limit was crossed
    assert fake.charged <= 100 + Decimal(out["worst_case_cents"])
    assert fake.charged + 10 <= 115  # with Ilmar's reservation, still inside the allowance


def test_an_actual_cost_above_115_cents_is_an_overshoot_not_a_verification() -> None:
    fake = FakeAnthropic(limit="100", spent="0")
    fake.charged = Decimal(116)
    state = {"preflight": {"workspace_id": WS, "month_to_date_before_cents": "0",
                           "limit_cents": "100", "allowance_cents": "115"},
             "exhaust": {"estimated_cents": "100"}}  # fmt: skip
    cost = cap_drill.actual_cost(admin(fake), state, NOW)
    assert cost["spend"] == "overshoot"
    done = state | {"cost": cost, "exhaust": {"end": "spend-limit-refused"},
                    "ilmar": {"failed_checks": []}}  # fmt: skip
    assert cap_drill.record(done, INPUTS, {})["result"] == "inconclusive"


# -- regression: only enabled, monthly, USD workspace limits count -------------------------


def limit_row(amount: str, period: str = "monthly", **change: Any) -> dict[str, Any]:
    row = {"type": "spend_limit", "amount": amount, "currency": "USD", "period": period,
           "is_enabled": True, "scope": {"type": "workspace", "workspace_id": WS}}  # fmt: skip
    return row | change


@pytest.mark.parametrize(
    ("rows", "accepted"),
    [
        # a lower daily or weekly limit is not the monthly cap, and is never taken for it
        ([limit_row("100"), limit_row("10", "daily"), limit_row("30", "weekly")], "100"),
        ([limit_row("10", "daily"), limit_row("100"), limit_row("500", "weekly")], "100"),
        # several monthly limits: the lowest enabled one
        ([limit_row("100"), limit_row("90")], "90"),
        # a disabled monthly limit is skipped, an enabled one still counts
        ([limit_row("50", is_enabled=False), limit_row("100")], "100"),
        # another period's malformed row is not read at all
        ([limit_row("100"), limit_row("x", "daily", currency="EUR")], "100"),
    ],
)
def test_only_enabled_monthly_usd_limits_are_accepted(
    rows: list[dict[str, Any]], accepted: str
) -> None:
    assert cap_drill.accepted_limit(rows) == Decimal(accepted)


@pytest.mark.parametrize(
    ("rows", "says"),
    [
        ([limit_row("100", is_enabled=False)], "no enabled monthly USD"),
        ([{k: v for k, v in limit_row("100").items() if k != "is_enabled"}],
         "no enabled monthly USD"),
        ([limit_row("100", is_enabled="true")], "no enabled monthly USD"),
        ([limit_row("10", "daily"), limit_row("30", "weekly")], "no enabled monthly USD"),
        ([limit_row("100", is_enabled=False), limit_row("10", "daily")], "no enabled monthly USD"),
        ([limit_row("100", currency="EUR")], "not a whole number of USD cents"),
        ([limit_row("100"), limit_row("99.5")], "not a whole number of USD cents"),
        ([limit_row("100"), limit_row(None)], "not a whole number of USD cents"),  # type: ignore[arg-type]
    ],
)  # fmt: skip
def test_a_workspace_without_an_accepted_monthly_limit_stops(
    rows: list[dict[str, Any]], says: str
) -> None:
    with pytest.raises(cap_drill.StopError) as stop:
        cap_drill.accepted_limit(rows)
    assert stop.value.result == "cap-unverified"
    assert says in str(stop.value)


def test_a_disabled_monthly_limit_stops_the_preflight_before_any_paid_request() -> None:
    fake = FakeAnthropic(limit_rows=[limit_row("100", is_enabled=False), limit_row("5", "daily")])
    with pytest.raises(cap_drill.StopError, match="no enabled monthly USD") as stop:
        cap_drill.preflight(admin(fake), cap_drill.Model(KEY, fake), KEY, INPUTS, NOW)
    assert stop.value.result == "cap-unverified"
    assert fake.messages == 0


def test_mixed_periods_through_the_preflight_take_the_monthly_limit() -> None:
    fake = FakeAnthropic(limit_rows=[limit_row("5", "daily"), limit_row("100")])
    facts = cap_drill.preflight(admin(fake), cap_drill.Model(KEY, fake), KEY, INPUTS, NOW)
    assert facts["limit_cents"] == "100"


# -- regression: no within-allowance before billing reconciles -------------------------------


def cost_state(estimated: str, before: str = "0") -> dict[str, Any]:
    return {"preflight": {"workspace_id": WS, "month_to_date_before_cents": before,
                          "limit_cents": "100", "allowance_cents": "115"},
            "exhaust": {"estimated_cents": estimated}}  # fmt: skip


@pytest.mark.parametrize(
    ("before", "reported", "estimated", "spend"),
    [
        ("0", "0", "100", "pending"),  # nothing billed yet
        ("0", "40", "100", "pending"),  # a partly updated report
        ("0", "98.9", "100", "pending"),  # still short of every sent request
        ("20", "60", "100", "pending"),  # partial, on top of earlier spend
        ("20", "10", "100", "pending"),  # the report went down: not reconciled
        ("0", "99", "100", "within-allowance"),  # reconciled within rounding
        ("0", "104", "100", "within-allowance"),  # every request, plus the crossing one
        ("10", "115", "100", "within-allowance"),  # exactly the allowance
        ("0", "116", "100", "overshoot"),  # final: more can only be added
        ("0", "116", "40", "overshoot"),  # even before the report is complete
        ("0", "0", "0", "within-allowance"),  # nothing billed and nothing sent that cost
    ],
)
def test_spend_is_within_the_allowance_only_once_billing_reconciles(
    before: str, reported: str, estimated: str, spend: str
) -> None:
    fake = FakeAnthropic(spent=reported)
    cost = cap_drill.actual_cost(admin(fake), cost_state(estimated, before), NOW)
    assert cost["spend"] == spend
    if spend == "pending":
        assert cost["actual_cents"] == "pending"
        assert cost["above_provider_limit"] is None


@pytest.mark.parametrize("reported", ["0", "50", "98.9"])
def test_a_partly_updated_cost_report_never_verifies_the_drill(reported: str) -> None:
    fake = FakeAnthropic(spent=reported)
    cost = cap_drill.actual_cost(admin(fake), cost_state("100"), NOW)
    done = cost_state("100") | {"cost": cost, "exhaust": {"end": "spend-limit-refused"},
                                "ilmar": {"failed_checks": []}}  # fmt: skip
    record = cap_drill.record(done, INPUTS, {})
    assert record["result"] == "inconclusive"
    assert record["provider_spend"]["actual"]["spend"] == "pending"


def test_the_main_flow_stays_pending_while_the_report_lags(tmp_path: Path) -> None:
    fake = FakeAnthropic(limit="100")
    issue = Issue93()
    state = tmp_path / "state.json"
    env = DISPATCH | {cap_drill.KEY_ENV: KEY, cap_drill.ADMIN_ENV: ADMIN_KEY,
                      cap_drill.GITHUB_ENV: TOKEN, "GH_TOKEN": "t",
                      "GITHUB_RUN_ID": "10"}  # fmt: skip

    def main(*argv: str) -> int:
        return cap_drill.main([*argv, "--state", str(state)], environ=env,
                              http=issue.route(fake), get=issue.get, now=lambda: NOW)  # fmt: skip

    assert main("preflight") == 0
    assert main("disposable") == 0
    assert main("mark") == 0
    assert main("exhaust") == 0
    billed = fake.charged
    fake.charged = billed / 2  # the cost report has caught up with half the requests
    assert main("actual-cost") == 0
    saved = json.loads(state.read_text())
    assert saved["cost"]["spend"] == "pending"
    assert saved["cost"]["actual_cents"] == "pending"
    fake.charged = billed  # later, fully reconciled
    assert main("actual-cost") == 0
    assert json.loads(state.read_text())["cost"]["spend"] == "within-allowance"


# -- the single-maintainer environment ------------------------------------------------------


def environment(**change: Any) -> dict[str, Any]:
    """`cap-drill` as set up for one maintainer: no reviewers, no bypass, main only."""
    found: dict[str, Any] = {
        "name": "cap-drill",
        "protection_rules": [{"type": "branch_policy"}],
        "can_admins_bypass": False,
        "deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True},
    }
    return found | change


MAIN_ONLY = {"branch_policies": [{"name": "main", "type": "branch"}]}


@pytest.mark.parametrize(
    "found",
    [
        environment(),  # no required reviewers at all
        environment(protection_rules=[]),
        environment(protection_rules=[{"type": "required_reviewers", "reviewers": [{}],
                                       "prevent_self_review": True}]),  # still accepted
    ],
)  # fmt: skip
def test_the_single_maintainer_environment_is_accepted(found: dict[str, Any]) -> None:
    assert cap_drill.check_environment(found, MAIN_ONLY) == []


@pytest.mark.parametrize(
    ("found", "policies", "says"),
    [
        (environment(can_admins_bypass=True), MAIN_ONLY, "bypass"),
        ({k: v for k, v in environment().items() if k != "can_admins_bypass"}, MAIN_ONLY,
         "bypass"),
        (environment(deployment_branch_policy=None), MAIN_ONLY, "selected branches"),
        (environment(deployment_branch_policy={"protected_branches": True,
                                               "custom_branch_policies": False}), MAIN_ONLY,
         "selected branches"),
        (environment(), {"branch_policies": []}, "exactly main"),
        (environment(), {"branch_policies": [{"name": "main"}, {"name": "dev"}]}, "exactly main"),
        (environment(), {"branch_policies": [{"name": "*", "type": "branch"}]}, "exactly main"),
        (environment(), {"branch_policies": [{"name": "main", "type": "tag"}]}, "exactly main"),
    ],
)  # fmt: skip
def test_any_other_environment_is_refused(
    found: dict[str, Any], policies: dict[str, Any], says: str
) -> None:
    assert any(says in p for p in cap_drill.check_environment(found, policies))


def test_the_guard_uses_the_single_maintainer_rule() -> None:
    source = (ROOT / "scripts" / "cap_drill.py").read_text()
    assert "live_ci.check_environment" not in source


SECRETS = {cap_drill.KEY_ENV: KEY, cap_drill.ADMIN_ENV: ADMIN_KEY, cap_drill.GITHUB_ENV: TOKEN}


def test_all_three_secrets_must_be_present() -> None:
    assert cap_drill.secrets_present(SECRETS) == []
    for name in cap_drill.SECRET_ENVS:
        missing = {k: v for k, v in SECRETS.items() if k != name}
        assert any(name in p for p in cap_drill.secrets_present(missing))
        assert any(name in p for p in cap_drill.secrets_present(SECRETS | {name: ""}))
        assert any(name in p for p in cap_drill.secrets_present(SECRETS | {name: "short"}))
    same = SECRETS | {cap_drill.GITHUB_ENV: KEY}
    assert any("same value" in p for p in cap_drill.secrets_present(same))


def test_a_missing_secret_stops_the_run_before_the_preflight(tmp_path: Path) -> None:
    missing = DISPATCH | {cap_drill.KEY_ENV: KEY, cap_drill.ADMIN_ENV: ADMIN_KEY}
    fake = FakeAnthropic()
    code = cap_drill.main(["secrets-present", "--state", str(tmp_path / "s.json")],
                          environ=missing, http=fake)  # fmt: skip
    assert code == 1
    assert fake.calls == []
    assert cap_drill.main(["secrets-present"], environ=DISPATCH | SECRETS, http=fake) == 0


def test_the_secrets_check_runs_before_anything_that_reads_or_spends() -> None:
    order = list(steps())
    present = order.index("Check that all three secrets are present (presence only)")
    assert present < order.index("Preflight (§3, read-only, no paid request)")
    assert "if:" not in steps()["Check that all three secrets are present (presence only)"]


# -- the workflow ---------------------------------------------------------------------------


SECRET = re.compile(r"\$\{\{\s*secrets\.([A-Z_]+)")


def steps() -> dict[str, str]:
    """Each named step's block, by name."""
    blocks = re.split(r"\n      - (?=name: |uses: )", WORKFLOW)
    named = {}
    for block in blocks[1:]:
        found = re.search(r"name: (.+)", block)
        if found:
            named[found.group(1).strip()] = block
    return named


def test_the_workflow_is_manual_only_with_no_default_permissions() -> None:
    triggers = WORKFLOW.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert re.findall(r"^  ([a-z_]+):", triggers, flags=re.MULTILINE) == ["workflow_dispatch"]
    assert "\npermissions: {}\n" in WORKFLOW
    assert "continue-on-error" not in WORKFLOW
    assert WORKFLOW.count("environment: cap-drill") == 1


def test_secrets_reach_only_the_steps_that_need_them() -> None:
    expected = {
        "Check that all three secrets are present (presence only)": set(cap_drill.SECRET_ENVS),
        "Preflight (§3, read-only, no paid request)": {"CAP_DRILL_ADMIN_READ", "CAP_DRILL_KEY"},
        "Check the disposable issue and token (read-only, no paid request)": {
            "CAP_DRILL_GITHUB_TOKEN"
        },
        "Reach the cap (§4)": {"CAP_DRILL_KEY"},
        "Ilmar's coordinator (§5)": {"CAP_DRILL_KEY", "CAP_DRILL_GITHUB_TOKEN"},
        "Actual cost (§6, read-only)": {"CAP_DRILL_ADMIN_READ"},
    }
    found = {name: set(SECRET.findall(block)) for name, block in steps().items()}
    assert {name: s for name, s in found.items() if s} == expected
    assert len(SECRET.findall(WORKFLOW)) == 10


def test_no_input_is_expanded_in_a_shell() -> None:
    for line in WORKFLOW.splitlines():
        if line.strip().startswith(("run:", "python", "podman", "exec")):
            assert "${{" not in line, line


def test_paid_steps_run_only_if_everything_before_them_succeeded() -> None:
    named = steps()
    for name in ("Preflight (§3, read-only, no paid request)", "Reach the cap (§4)",
                 "Ilmar's coordinator (§5)"):  # fmt: skip
        assert "if:" not in named[name], name
    assert "if: always()" in named["Actual cost (§6, read-only)"]


def test_the_free_preflight_runs_before_the_authorization_is_used() -> None:
    order = list(steps())
    preflight = order.index("Preflight (§3, read-only, no paid request)")
    mark = order.index("Mark the authorization as used on #93 (no secrets)")
    assert preflight < mark < order.index("Reach the cap (§4)")
    assert "secrets." not in steps()["Mark the authorization as used on #93 (no secrets)"]
    guard = WORKFLOW.split("\n  guard:\n", 1)[1].split("\n  prepare:\n", 1)[0]
    assert "issues: write" not in guard  # the guard never consumes the authorization


def test_the_admin_secret_is_cap_drill_admin_read() -> None:
    assert "CAP_DRILL_ADMIN_KEY" not in WORKFLOW
    assert cap_drill.ADMIN_ENV == "CAP_DRILL_ADMIN_READ"


# -- the manual attestation, where the Spend Limits API does not serve the organization -------


OBSERVED = NOW - timedelta(hours=1)
ATTEST_LINE = (
    "cap-drill: attest workspace=ilmar-cap-test workspace_limit=1.00 workspace_spent=0.00 "
    f"org_limit=1.00 org_spent=0.33 resets=2026-12-01 observed={OBSERVED:%Y-%m-%dT%H:%MZ}"
)
ORG_TYPE_400 = (
    400,
    json.dumps({"type": "error", "error": {"type": "invalid_request_error",
               "message": "this endpoint is not supported for this organization type"}}).encode(),
)  # fmt: skip


def attestation(line: str = ATTEST_LINE, written: datetime = NOW - timedelta(minutes=30)) -> Any:
    found = cap_drill.parse_attestation(f"Go.\n{line}\n")
    found["written"] = cap_drill.iso(written)
    return found


def unsupported(**change: Any) -> FakeAnthropic:
    """The organization as it is: Spend Limits not served; USD 0.33 spent elsewhere."""
    kwargs: dict[str, Any] = {"refused": {cap_drill.SPEND_LIMITS: ORG_TYPE_400},
                              "other_spent": "33"} | change  # fmt: skip
    return FakeAnthropic(**kwargs)


def test_the_attestation_is_parsed_into_cents_and_utc() -> None:
    found = attestation()
    assert found["workspace_limit_cents"] == "100.00"
    assert found["org_spent_cents"] == "33.00"
    assert found["resets"] == "2026-12-01T00:00:00Z"
    assert found["observed"] == cap_drill.iso(OBSERVED.replace(second=0))


@pytest.mark.parametrize(
    ("body", "says"),
    [
        ("no attestation here", "exactly one"),
        (f"{ATTEST_LINE}\n{ATTEST_LINE}", "exactly one"),
        (ATTEST_LINE.replace(" org_spent=0.33", ""), "exactly"),
        (ATTEST_LINE + " extra=1", "exactly"),
        (ATTEST_LINE.replace("workspace=ilmar-cap-test", "workspace=ilmar-test"), "not for"),
        (ATTEST_LINE.replace("workspace_limit=1.00", "workspace_limit=1"), "two decimals"),
        (ATTEST_LINE.replace("resets=2026-12-01", "resets=Dec-1"), "malformed"),
        (ATTEST_LINE.replace("Z", "+01:00"), "malformed"),
    ],
)
def test_a_malformed_attestation_is_refused(body: str, says: str) -> None:
    with pytest.raises(cap_drill.DrillError, match=says):
        cap_drill.parse_attestation(body)


def test_a_fresh_matching_attestation_has_no_problems() -> None:
    assert cap_drill.check_attestation(attestation(), INPUTS, written=NOW, now=NOW) == []


@pytest.mark.parametrize(
    ("line", "written", "now", "says"),
    [
        (ATTEST_LINE, NOW, NOW + timedelta(hours=24), "stale"),
        (ATTEST_LINE, NOW - timedelta(hours=2), NOW, "observed after it was written"),
        (ATTEST_LINE.replace(f"observed={OBSERVED:%Y-%m-%dT%H:%MZ}",
                             f"observed={NOW + timedelta(hours=1):%Y-%m-%dT%H:%MZ}"), NOW, NOW,
         "in the future"),
        (ATTEST_LINE.replace("resets=2026-12-01", "resets=2026-12-02"), NOW, NOW, "reset"),
        (ATTEST_LINE, NOW, datetime(2026, 12, 1, 0, 30, tzinfo=UTC), "month has changed"),
        (ATTEST_LINE.replace("workspace_limit=1.00", "workspace_limit=1.01"), NOW, NOW,
         "above $1.0000"),
        (ATTEST_LINE.replace("workspace_limit=1.00", "workspace_limit=0.90"), NOW, NOW,
         "not the attested_cap_usd"),
        (ATTEST_LINE.replace("workspace_spent=0.00", "workspace_spent=1.10"), NOW, NOW,
         "above its attested limit"),
        (ATTEST_LINE.replace("org_spent=0.33", "org_spent=1.00"), NOW, NOW,
         "no provider allowance"),
    ],
)  # fmt: skip
def test_a_stale_changed_or_spent_attestation_is_refused(
    line: str, written: datetime, now: datetime, says: str
) -> None:
    found = cap_drill.parse_attestation(line)
    problems = cap_drill.check_attestation(found, INPUTS, written=written, now=now)
    assert any(says in p for p in problems), problems


def test_too_little_test_allowance_for_the_attested_limits_is_refused() -> None:
    inputs = INPUTS | {"allowance_cents": "80"}  # 67 to reach + 5 + 10 > 80
    problems = cap_drill.check_attestation(attestation(), inputs, written=NOW, now=NOW)
    assert any("too little of the test allowance" in p for p in problems)


def test_an_unsupported_organization_uses_the_fresh_attestation() -> None:
    fake = unsupported()
    facts = cap_drill.preflight(admin(fake), cap_drill.Model(KEY, fake), KEY, INPUTS, NOW,
                                attestation())  # fmt: skip
    assert facts["cap_source"] == "maintainer-attestation"
    assert facts["limit_cents"] == "100.00"
    # USD 1.00 workspace limit, but USD 0.67 left under the organization's limit
    assert Decimal(facts["effective_cap_cents"]) == Decimal(67)
    assert facts["attestation"]["org_spent_cents"] == "33.00"
    assert fake.messages == 0


def test_without_an_attestation_an_unsupported_organization_stops() -> None:
    fake = unsupported()
    with pytest.raises(cap_drill.StopError, match="no attestation") as stop:
        cap_drill.preflight(admin(fake), cap_drill.Model(KEY, fake), KEY, INPUTS, NOW)
    assert stop.value.result == "cap-unverified"


@pytest.mark.parametrize(
    "refusal",
    [
        (403, b'{"error": {"type": "permission_error", "message": "no"}}'),
        (400, b'{"error": {"type": "invalid_request_error", "message": "bad scope_type"}}'),
        (500, b'{"error": {"type": "api_error", "message": "oops"}}'),
    ],
)
def test_an_attestation_never_stands_in_for_any_other_failure(refusal: tuple[int, bytes]) -> None:
    fake = FakeAnthropic(refused={cap_drill.SPEND_LIMITS: refusal}, other_spent="33")
    with pytest.raises(cap_drill.StopError) as stop:
        cap_drill.preflight(admin(fake), cap_drill.Model(KEY, fake), KEY, INPUTS, NOW,
                            attestation())  # fmt: skip
    assert stop.value.result == "cap-unverified"
    assert not isinstance(stop.value, cap_drill.UnsupportedOrganizationError)


def test_an_organization_type_code_is_recognised_too() -> None:
    body = json.dumps(
        {
            "error": {
                "type": "invalid_request_error",
                "code": "organization_type_not_supported",
                "message": "x",
            }
        }
    )
    fake = FakeAnthropic(refused={cap_drill.SPEND_LIMITS: (400, body.encode())}, other_spent="33")
    facts = cap_drill.preflight(admin(fake), cap_drill.Model(KEY, fake), KEY, INPUTS, NOW,
                                attestation())  # fmt: skip
    assert facts["cap_source"] == "maintainer-attestation"


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"spent": "2"}, "more workspace spend than attested"),
        ({"other_spent": "35"}, "more organization spend than attested"),
    ],
)
def test_more_spend_in_the_cost_report_than_attested_makes_it_stale(
    change: dict[str, str], says: str
) -> None:
    fake = unsupported(**change)
    with pytest.raises(cap_drill.StopError, match=says):
        cap_drill.preflight(admin(fake), cap_drill.Model(KEY, fake), KEY, INPUTS, NOW,
                            attestation())  # fmt: skip
    assert fake.messages == 0


def test_a_lagging_cost_report_takes_the_attested_spend() -> None:
    line = ATTEST_LINE.replace("workspace_spent=0.00", "workspace_spent=0.20")
    fake = unsupported()  # the report still shows 0 for the workspace
    facts = cap_drill.preflight(admin(fake), cap_drill.Model(KEY, fake), KEY, INPUTS, NOW,
                                attestation(line))  # fmt: skip
    # the remaining provider allowance counts the attested 0.20 and 0.33, not the lagging 0
    assert Decimal(facts["effective_cap_cents"]) == Decimal(67)


def test_the_attestation_is_checked_again_at_the_preflight() -> None:
    fake = unsupported()
    with pytest.raises(cap_drill.StopError, match="stale"):
        cap_drill.preflight(admin(fake), cap_drill.Model(KEY, fake), KEY, INPUTS,
                            NOW + timedelta(hours=24), attestation())  # fmt: skip


def test_the_drill_probes_past_the_effective_cap_and_stays_within_the_allowance() -> None:
    fake = FakeAnthropic(refuse_after_cents=Decimal(67))  # the organization's limit acts
    out = cap_drill.exhaust(cap_drill.Model(KEY, fake), INPUTS, classify, KEY, "0", "67")
    assert out["end"] == "spend-limit-refused"
    assert fake.charged <= 67 + Decimal(out["worst_case_cents"])
    assert out["probes"] >= 1


def test_a_late_provider_control_is_still_bounded_by_the_allowance() -> None:
    fake = FakeAnthropic(refuse_after_cents=None)  # the Console limit never acts
    out = cap_drill.exhaust(cap_drill.Model(KEY, fake), INPUTS, classify, KEY, "0", "67")
    assert out["end"] in ("request-cap", "allowance")
    assert fake.charged + 10 <= 115
    assert fake.charged <= 67 + Decimal(out["worst_case_cents"])  # then only probes


def test_the_authorization_carries_the_attestation() -> None:
    comment = authorization(
        created_at=cap_drill.iso(NOW - timedelta(minutes=30)),
        updated_at=cap_drill.iso(NOW - timedelta(minutes=30)),
        body=f"Go.\ncap-drill: authorize {SHA} workspace=ilmar-cap-test allowance=1.15\n"
             f"{ATTEST_LINE}\n",
    )  # fmt: skip
    problems, found = cap_drill.authorized_attestation(github_get(comment), "t", INPUTS, NOW)
    assert problems == []
    assert found is not None
    assert found["written"] == cap_drill.iso(NOW - timedelta(minutes=30))


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"body": f"cap-drill: authorize {SHA} workspace=ilmar-cap-test allowance=1.15\n"},
         "exactly one 'cap-drill: attest'"),
        ({"updated_at": cap_drill.iso(NOW)}, "edited"),
        ({"user": {"login": "someone"}}, "maintainer's"),
    ],
)  # fmt: skip
def test_the_attestation_is_only_the_maintainers_unedited_authorization(
    change: dict[str, Any], says: str
) -> None:
    written = cap_drill.iso(NOW - timedelta(minutes=30))
    comment = authorization(
        created_at=written, updated_at=written,
        body=f"cap-drill: authorize {SHA} workspace=ilmar-cap-test allowance=1.15\n{ATTEST_LINE}\n",
    ) | change  # fmt: skip
    problems, _ = cap_drill.authorized_attestation(github_get(comment), "t", INPUTS, NOW)
    assert any(says in p for p in problems), problems


def test_the_record_names_the_cap_source_and_the_attestation(tmp_path: Path) -> None:
    fake = unsupported()
    pre = cap_drill.preflight(admin(fake), cap_drill.Model(KEY, fake), KEY, INPUTS, NOW,
                              attestation())  # fmt: skip
    record = cap_drill.record({"preflight": pre}, INPUTS, {})
    assert record["cap_source"] == "maintainer-attestation"
    assert record["effective_cap_usd"] == "$0.6700"
    assert record["attestation"]["org_spent_cents"] == "$0.3300"
    assert "may act late" in record["cap_note"]
    text = json.dumps(record)
    assert WS not in text
    assert KEY not in text


def test_the_preflight_stage_reads_the_attestation_from_the_state(tmp_path: Path) -> None:
    fake = unsupported()
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"attestation": attestation()}))
    env = DISPATCH | {cap_drill.KEY_ENV: KEY, cap_drill.ADMIN_ENV: ADMIN_KEY}
    assert cap_drill.main(["preflight", "--state", str(state)], environ=env, http=fake,
                          now=lambda: NOW) == 0  # fmt: skip
    assert json.loads(state.read_text())["preflight"]["cap_source"] == "maintainer-attestation"


# -- the disposable issue and its token, checked before anything is paid ----------------------


def disposable_http(issue: dict[str, Any], status: int = 200) -> cap_drill.Http:
    def http(method: str, url: str, headers: Mapping[str, str], body: bytes | None,
             timeout: float) -> cap_drill.Response:  # fmt: skip
        assert method == "GET"  # reads only
        assert headers["Authorization"] == f"Bearer {TOKEN}"
        if status != 200:
            return status, {}, b'{"message": "Resource not accessible"}'
        path = urllib.parse.urlsplit(url).path
        if path.endswith("/issues/7"):
            return 200, {}, json.dumps(issue).encode()
        return 200, {}, b"[]" if path.endswith("/pulls") else b'{"id": 4242}'

    return http


READY_ISSUE = {"state": "open", "user": {"login": "Obtuse8053"}, "labels": []}


def test_a_ready_issue_and_token_pass() -> None:
    assert cap_drill.check_disposable(disposable_http(READY_ISSUE), TOKEN, 7) == []


@pytest.mark.parametrize(
    ("issue", "status", "says"),
    [
        (READY_ISSUE | {"state": "closed"}, 200, "not open"),
        (READY_ISSUE | {"pull_request": {}}, 200, "pull request"),
        (READY_ISSUE | {"user": {"login": "someone"}}, 200, "not the maintainer's"),
        (READY_ISSUE | {"labels": [{"name": "ilmar:failed"}]}, 200, "ilmar: label"),
        (READY_ISSUE, 403, "cannot read"),
        (READY_ISSUE, 404, "cannot read"),
    ],
)
def test_an_unready_issue_or_token_is_found_before_spending(
    issue: dict[str, Any], status: int, says: str
) -> None:
    problems = cap_drill.check_disposable(disposable_http(issue, status), TOKEN, 7)
    assert any(says in p for p in problems), problems
    assert TOKEN not in json.dumps(problems)


def test_the_mark_waits_for_the_disposable_check(tmp_path: Path) -> None:
    fake = FakeAnthropic(limit="100")
    issue = Issue93()
    issue.issue = READY_ISSUE | {"state": "closed"}
    state = tmp_path / "state.json"
    env = DISPATCH | SECRETS | {"GH_TOKEN": "t", "GITHUB_RUN_ID": "10"}

    def main(*argv: str) -> int:
        return cap_drill.main([*argv, "--state", str(state)], environ=env,
                              http=issue.route(fake), get=issue.get, now=lambda: NOW)  # fmt: skip

    assert main("disposable") == 1  # before the preflight: refused
    assert main("preflight") == 0
    assert main("mark") == 1  # not yet checked
    assert main("disposable") == 1  # the issue is closed
    assert main("mark") == 1
    assert issue.comments == []  # the authorization stays unused
    assert main("exhaust") == 1
    assert fake.messages == 0


def test_the_disposable_check_runs_after_the_preflight_and_before_the_mark() -> None:
    order = list(steps())
    check = order.index("Check the disposable issue and token (read-only, no paid request)")
    assert order.index("Preflight (§3, read-only, no paid request)") < check
    assert check < order.index("Mark the authorization as used on #93 (no secrets)")


def test_a_refused_token_count_reports_its_sanitized_message() -> None:
    message = f"You have reached your specified workspace API usage limits ({KEY}, {WS})"

    def http(method: str, url: str, headers: Mapping[str, str], body: bytes | None,
             timeout: float) -> cap_drill.Response:  # fmt: skip
        error = {"type": "invalid_request_error", "message": message}
        return 400, {}, json.dumps({"error": error}).encode()

    with pytest.raises(cap_drill.StopError) as stop:
        cap_drill.key_binding(cap_drill.Model(KEY, http), "claude-haiku-4-5")
    text = str(stop.value)
    assert "HTTP 400 (invalid_request_error): You have reached your specified workspace" in text
    assert KEY not in text
    assert WS not in text

# SPDX-License-Identifier: Apache-2.0
"""The read-only access check and billing reconciliation (scripts/cap_drill_reconcile.py).

Offline, against the drill's own fake Anthropic API. What these tests hold:

* no paid request: the model key reaches only the free token count, and a
  reconciliation has no model key;
* Admin API reads only;
* the drill's billing rule unchanged: pending, partially reported, fully
  reconciled and overshooting costs;
* a reconciliation never upgrades a drill whose own evidence is missing;
* the workflow cannot reach the one-time marker and pays nothing.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

import cap_drill
import cap_drill_reconcile as rec
from unit.test_cap_drill import (
    ADMIN_KEY,
    KEY,
    NOW,
    SECRETS,
    SHA,
    WS,
    FakeAnthropic,
    admin,
    limit_row,
)

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = (ROOT / ".github" / "workflows" / "cap-drill-reconcile.yml").read_text()
RUN = "4242"
LATER = NOW + timedelta(days=2)


def drill_record(**change: Any) -> dict[str, Any]:
    """A drill record as cap_drill.record writes it, with billing still pending."""
    record: dict[str, Any] = {
        "drill": "provider-cap-through-ilmar",
        "run": f"https://github.com/Obtuse8053/Ilmar/actions/runs/{RUN}",
        "expected_sha": SHA,
        "workspace": "ilmar-cap-test",
        "provider_final": {"end": "spend-limit-refused", "classified": "cap"},
        "provider_spend": {"estimated_usd": "$1.0200", "actual": {"spend": "pending"}},
        "ilmar": {"failed_checks": []},
        "stop": None,
        "reconciliation": {
            "workspace_sha256": __import__("hashlib").sha256(WS.encode()).hexdigest(),
            "month_to_date_before_cents": "0",
            "estimated_cents": "102",
            "allowance_cents": "115",
            "limit_cents": "100",
            "read_at": cap_drill.iso(NOW),
        },
        "result": "inconclusive",
    }
    return record | change


# -- reconciliation: the four billing states -------------------------------------------------


@pytest.mark.parametrize(
    ("reported", "spend", "result", "actual"),
    [
        ("0", "pending", "inconclusive", "pending"),  # nothing billed yet
        ("51", "pending", "inconclusive", "pending"),  # partially reported
        ("100.9", "pending", "inconclusive", "pending"),  # just short of every request
        ("101", "within-allowance", "cap-enforced-through-ilmar", "$1.0100"),  # within 1 %
        ("104", "within-allowance", "cap-enforced-through-ilmar", "$1.0400"),  # fully
        ("115", "within-allowance", "cap-enforced-through-ilmar", "$1.1500"),  # the edge
        ("115.01", "overshoot", "inconclusive", "$1.1501"),  # overshooting
        ("140", "overshoot", "inconclusive", "$1.4000"),
    ],
)
def test_reconciliation_settles_only_fully_reported_billing(
    reported: str, spend: str, result: str, actual: str
) -> None:
    fake = FakeAnthropic(spent=reported)
    out = rec.reconcile(admin(fake), drill_record(), LATER)
    assert (out["spend"], out["result"], out["actual_usd"]) == (spend, result, actual)
    assert out["paid_requests"] == 0
    assert fake.messages == 0
    assert all(path.startswith("/v1/organizations/") and method == "GET"
               for method, path in fake.calls)  # fmt: skip
    if spend == "pending":
        assert out["above_provider_limit"] is None


def test_a_partial_report_on_top_of_earlier_spend_stays_pending() -> None:
    record = drill_record()
    record["reconciliation"] |= {"month_to_date_before_cents": "8"}
    fake = FakeAnthropic(spent="60")  # 52 of the 102 cents estimated
    out = rec.reconcile(admin(fake), record, LATER)
    assert out["spend"] == "pending"
    assert out["reconciled_share"] == "0.5098"


@pytest.mark.parametrize(
    ("change", "kept"),
    [
        ({"stop": "no-headroom"}, "no-headroom"),
        ({"provider_final": {"end": "allowance"}}, "inconclusive"),
        ({"ilmar": {"failed_checks": ["the second pass did not exit 78"]},
          "result": "ilmar-check-failed"}, "ilmar-check-failed"),
        ({"ilmar": {}}, "inconclusive"),
        ({"provider_spend": {"actual": {"spend": "overshoot"}}}, "inconclusive"),
    ],
)  # fmt: skip
def test_reconciled_billing_never_upgrades_missing_evidence(
    change: dict[str, Any], kept: str
) -> None:
    record = drill_record(**change)
    if "result" not in change:
        record["result"] = kept
    out = rec.reconcile(admin(FakeAnthropic(spent="104")), record, LATER)
    assert out["spend"] == "within-allowance"
    assert out["result"] == kept
    assert not all(out["evidence"].values())


def test_another_workspace_with_the_same_name_is_refused() -> None:
    record = drill_record()
    record["reconciliation"]["workspace_sha256"] = "0" * 64
    with pytest.raises(cap_drill.StopError, match="not the drill's workspace"):
        rec.reconcile(admin(FakeAnthropic(spent="104")), record, LATER)


def test_the_cost_window_is_the_drills_month_even_when_read_later() -> None:
    fake = FakeAnthropic(spent="104")
    out = rec.reconcile(admin(fake), drill_record(), datetime(2027, 1, 3, tzinfo=UTC))
    assert out["cost_window"] == ["2026-11-01T00:00:00Z", "2026-12-01T00:00:00Z"]


@pytest.mark.parametrize(
    "change",
    [
        {"month_to_date_before_cents": "-1"},
        {"estimated_cents": "NaN"},
        {"allowance_cents": "116"},
        {"limit_cents": "101"},
        {"read_at": "yesterday"},
    ],
)
def test_a_malformed_or_out_of_bounds_record_is_refused(change: dict[str, str]) -> None:
    record = drill_record()
    record["reconciliation"] |= change
    with pytest.raises(cap_drill.DrillError):
        rec.reconcile(admin(FakeAnthropic(spent="104")), record, LATER)


def test_a_reconciliation_cannot_read_before_the_drill() -> None:
    with pytest.raises(cap_drill.DrillError, match="before the drill"):
        rec.reconcile(admin(FakeAnthropic()), drill_record(), NOW)


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"run": "https://github.com/Obtuse8053/Ilmar/actions/runs/1"}, "run 4242"),
        ({"expected_sha": "b" * 40}, "commit"),
        ({"drill": "something-else"}, "not a cap drill record"),
        ({"result": "made-up"}, "not a cap drill record"),
        ({"stop": f"leaked {KEY}"}, "credential"),
    ],
)
def test_the_record_must_be_that_runs_record_of_that_commit(
    change: dict[str, Any], says: str
) -> None:
    text = json.dumps(drill_record(**change))
    with pytest.raises(cap_drill.DrillError, match=says):
        rec.read_record(text, RUN, SHA)


# -- the access check ------------------------------------------------------------------------


PRESENT = rec.presence(SECRETS)


def test_presence_reports_booleans_never_values() -> None:
    assert PRESENT == {"secrets_present": {"ok": True, "why": None}}
    missing = rec.presence({k: v for k, v in SECRETS.items() if k != cap_drill.GITHUB_ENV})
    assert missing["secrets_present"]["ok"] is False
    assert cap_drill.GITHUB_ENV in missing["secrets_present"]["why"]
    assert not any(v in json.dumps(missing) for v in SECRETS.values())


@pytest.mark.parametrize("present", [None, "missing"])
def test_the_access_check_is_not_ready_without_all_three_secrets(present: str | None) -> None:
    fake = FakeAnthropic(limit="100")
    found = None if present is None else rec.presence({cap_drill.KEY_ENV: KEY})
    out = rec.access_check(admin(fake), rec.CountOnly(KEY, fake), KEY, NOW, found)
    assert out["result"] == "not-ready"
    assert out["checks"]["secrets_present"]["ok"] is False
    assert out["spend_limits_api"] == "accessible"  # still answered


def test_the_check_stage_never_holds_the_github_token(tmp_path: Path) -> None:
    fake = FakeAnthropic()
    code = rec.main(["check", str(tmp_path / "o.json")],
                    environ=env("check") | SECRETS, http=fake, now=lambda: NOW)  # fmt: skip
    assert code == 1
    assert fake.calls == []


def test_the_access_check_is_ready_with_a_one_dollar_limit_and_pays_nothing() -> None:
    fake = FakeAnthropic(limit="100")
    out = rec.access_check(admin(fake), rec.CountOnly(KEY, fake), KEY, NOW, PRESENT)
    assert out["result"] == "ready"
    assert out["spend_limits_api"] == "accessible"
    assert out["checks"]["spend_limit_read"]["accepted_monthly_limit_usd"] == "$1.0000"
    assert out["checks"]["headroom_within_1_15"] == {"ok": True, "needs_usd": "$1.1500"}
    assert fake.messages == 0
    model = [c for c in fake.calls if not c[1].startswith("/v1/organizations/")]
    assert model == [("POST", cap_drill.COUNT_TOKENS)]


@pytest.mark.parametrize(
    ("fake", "failed"),
    [
        (FakeAnthropic(limits_status=403), "spend_limit_read"),
        (FakeAnthropic(limits_status=404), "spend_limit_read"),
        (FakeAnthropic(limit_rows=[limit_row("100", is_enabled=False)]), "spend_limit_read"),
        (FakeAnthropic(limit_rows=[limit_row("10", "daily")]), "spend_limit_read"),
        (FakeAnthropic(reported_workspace="wrkspc_other"), "key_bound_by_header"),
        (FakeAnthropic(reported_workspace=None), "key_bound_by_header"),
        (FakeAnthropic(key_workspace="wrkspc_other"), "key_listed_in_workspace"),
        (FakeAnthropic(limit="101"), "limit_at_most_1_00"),
    ],
)
def test_the_access_check_reports_what_is_missing(fake: FakeAnthropic, failed: str) -> None:
    out = rec.access_check(admin(fake), rec.CountOnly(KEY, fake), KEY, NOW, PRESENT)
    assert out["result"] == "not-ready"
    assert out["checks"][failed]["ok"] is False
    assert fake.messages == 0
    if failed == "spend_limit_read":
        assert out["spend_limits_api"] == "not accessible or not verified"
    assert KEY not in json.dumps(out)
    assert ADMIN_KEY not in json.dumps(out)


def test_the_model_key_can_only_count_tokens() -> None:
    fake = FakeAnthropic()
    with pytest.raises(cap_drill.DrillError, match="never pays"):
        rec.CountOnly(KEY, fake).post(cap_drill.MESSAGES, {"model": "m", "messages": []})
    assert fake.calls == []


# -- the command line and the guard ----------------------------------------------------------


def env(mode: str, **extra: str) -> dict[str, str]:
    base = {"CAP_DRILL_RECONCILE_MODE": mode, "CAP_DRILL_EXPECTED_SHA": SHA,
            "GITHUB_RUN_ID": "77", "GITHUB_SHA": SHA}  # fmt: skip
    if mode == "reconcile":
        base["CAP_DRILL_DRILL_RUN_ID"] = RUN
    return base | extra


def test_the_reconcile_stage_refuses_a_model_key(tmp_path: Path) -> None:
    (tmp_path / "r.json").write_text(json.dumps(drill_record()))
    fake = FakeAnthropic(spent="104")
    code = rec.main(["reconcile", str(tmp_path / "r.json"), str(tmp_path / "o.json")],
                    environ=env("reconcile", CAP_DRILL_ADMIN_READ=ADMIN_KEY, CAP_DRILL_KEY=KEY,
                                CAP_DRILL_DRILL_SHA=SHA), http=fake, now=lambda: LATER)  # fmt: skip
    assert code == 1
    assert fake.calls == []


def test_the_reconcile_stage_writes_a_sanitized_output(tmp_path: Path) -> None:
    (tmp_path / "r.json").write_text(json.dumps(drill_record()))
    fake = FakeAnthropic(spent="104")
    code = rec.main(["reconcile", str(tmp_path / "r.json"), str(tmp_path / "o.json")],
                    environ=env("reconcile", CAP_DRILL_ADMIN_READ=ADMIN_KEY,
                                CAP_DRILL_DRILL_SHA=SHA), http=fake, now=lambda: LATER)  # fmt: skip
    assert code == 0
    text = (tmp_path / "o.json").read_text()
    assert json.loads(text)["result"] == "cap-enforced-through-ilmar"
    assert ADMIN_KEY not in text
    assert WS not in text


@pytest.mark.parametrize(
    ("given", "says"),
    [
        ({"CAP_DRILL_RECONCILE_MODE": "spend"}, "mode"),
        ({"CAP_DRILL_DRILL_RUN_ID": ""}, "drill_run_id"),
        ({"CAP_DRILL_DRILL_RUN_ID": "1; rm -rf /"}, "drill_run_id"),
    ],
)
def test_inputs(given: dict[str, str], says: str) -> None:
    with pytest.raises(cap_drill.DrillError, match=says):
        rec.read_inputs(env("reconcile") | given)
    with pytest.raises(cap_drill.DrillError, match="only for mode reconcile"):
        rec.read_inputs(env("check", CAP_DRILL_DRILL_RUN_ID=RUN))


def github_get(  # noqa: C901 - older than the size limit
    *,
    run: dict[str, Any] | None = None,
    reached: bool = True,
    environment: dict[str, Any] | None = None,
) -> Any:
    found_environment = environment or {
        # reviewers configured anyway are still accepted
        "protection_rules": [{"type": "required_reviewers", "prevent_self_review": True,
                              "reviewers": [{"type": "User"}]}],
        "can_admins_bypass": False,
        "deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True},
    }  # fmt: skip
    drill = {"path": cap_drill.WORKFLOW_FILE, "head_branch": "main", "event": "workflow_dispatch",
             "repository": {"full_name": "Obtuse8053/Ilmar"}, "status": "completed",
             "head_sha": SHA} | (run or {})  # fmt: skip

    def get(path: str, token: str) -> Any:
        if path.endswith("/environments/cap-drill"):
            return found_environment
        if path.endswith("/deployment-branch-policies"):
            return {"branch_policies": [{"name": "main", "type": "branch"}]}
        if path.endswith("/rules/branches/main"):
            return [{"type": "pull_request"}, {"type": "non_fast_forward"}, {"type": "deletion"}]
        if path.endswith("/git/ref/heads/main"):
            return {"object": {"sha": SHA}}
        if path.endswith(f"/actions/runs/{RUN}"):
            return drill
        if path.endswith("/jobs?per_page=100"):
            step = {"name": "Reach the cap (§4)", "conclusion": "success" if reached else "skipped"}
            return {"jobs": [{"steps": [step]}]}
        if path.endswith("/artifacts"):
            return {"artifacts": [{"name": "cap-drill-record", "expired": False}]}
        raise AssertionError(path)

    return get


def context(mode: str) -> dict[str, str]:
    return env(mode) | {
        "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/main", "GITHUB_REPOSITORY": "Obtuse8053/Ilmar",
        "GITHUB_WORKFLOW_SHA": SHA, "GH_TOKEN": "t",
        "GITHUB_WORKFLOW_REF": f"Obtuse8053/Ilmar/{rec.WORKFLOW_FILE}@refs/heads/main",
    }  # fmt: skip


def test_the_guard_accepts_the_single_maintainer_environment() -> None:
    no_reviewers = {"protection_rules": [], "can_admins_bypass": False,
                    "deployment_branch_policy": {"protected_branches": False,
                                                 "custom_branch_policies": True}}  # fmt: skip
    assert rec.guard(context("check"), github_get(environment=no_reviewers)) == ([], "")


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"can_admins_bypass": True}, "bypass"),
        ({"deployment_branch_policy": {"protected_branches": True,
                                       "custom_branch_policies": False}}, "selected branches"),
    ],
)  # fmt: skip
def test_the_guard_refuses_an_unprotected_environment(change: dict[str, Any], says: str) -> None:
    found = {"protection_rules": [], "can_admins_bypass": False,
             "deployment_branch_policy": {"protected_branches": False,
                                          "custom_branch_policies": True}} | change  # fmt: skip
    problems, _ = rec.guard(context("check"), github_get(environment=found))
    assert any(says in p for p in problems), problems


def test_the_guard_passes_for_a_finished_drill_that_spent() -> None:
    problems, sha = rec.guard(context("reconcile"), github_get())
    assert (problems, sha) == ([], SHA)
    assert rec.guard(context("check"), github_get()) == ([], "")


@pytest.mark.parametrize(
    ("run", "reached", "says"),
    [
        ({"path": ".github/workflows/live.yml"}, True, "not a run of"),
        ({"head_branch": "feature"}, True, "not dispatched on main"),
        ({"status": "in_progress"}, True, "has not finished"),
        ({}, False, "never reached the cap"),
    ],
)
def test_the_guard_refuses_any_other_run(run: dict[str, Any], reached: bool, says: str) -> None:
    problems, _ = rec.guard(context("reconcile"), github_get(run=run, reached=reached))
    assert any(says in p for p in problems), problems


def test_the_guard_refuses_the_drills_own_workflow_file() -> None:
    ctx = context("check") | {
        "GITHUB_WORKFLOW_REF": f"Obtuse8053/Ilmar/{cap_drill.WORKFLOW_FILE}@refs/heads/main"
    }
    problems, _ = rec.guard(ctx, github_get())
    assert any("cap-drill-reconcile.yml" in p for p in problems)


# -- the workflow ----------------------------------------------------------------------------


SECRET = re.compile(r"\$\{\{\s*secrets\.([A-Z_]+)")


def test_the_workflow_pays_nothing_and_never_touches_the_marker() -> None:
    assert re.findall(r"^  ([a-z_]+):", WORKFLOW.split("\non:\n", 1)[1].split("\npermissions:")[0],
                      flags=re.MULTILINE) == ["workflow_dispatch"]  # fmt: skip
    assert "\npermissions: {}\n" in WORKFLOW
    assert "continue-on-error" not in WORKFLOW
    assert WORKFLOW.count("environment: cap-drill") == 1
    assert set(SECRET.findall(WORKFLOW)) == set(cap_drill.SECRET_ENVS)
    blocks = re.split(r"\n      - (?=name: |uses: |if: )", WORKFLOW)
    with_token = [b for b in blocks if "secrets.CAP_DRILL_GITHUB_TOKEN" in b]
    assert len(with_token) == 1  # the presence-only step, in check mode
    assert "presence" in with_token[0]
    assert "if: inputs.mode == 'check'" in with_token[0]
    assert "cap_drill.py" not in WORKFLOW  # never a drill stage
    source = (ROOT / "scripts" / "cap_drill_reconcile.py").read_text()
    assert "MESSAGES" not in source.replace("cap_drill.MESSAGES", "")  # only CountOnly refuses
    assert "mark(" not in source


def test_the_model_key_reaches_only_the_access_check() -> None:
    blocks = re.split(r"\n      - (?=name: |uses: |if: )", WORKFLOW)
    with_key = [b for b in blocks if "secrets.CAP_DRILL_KEY" in b]
    assert len(with_key) == 2  # presence only, and the access check
    assert all("if: inputs.mode == 'check'" in b for b in with_key)
    assert any("Access check" in b for b in with_key)
    reconcile = [b for b in blocks if "Reconcile the drill's billing" in b]
    assert len(reconcile) == 1
    assert "CAP_DRILL_KEY" not in reconcile[0]


def test_no_input_is_expanded_in_a_shell() -> None:
    for line in WORKFLOW.splitlines():
        if line.strip().startswith(("run:", "python", "exec")):
            assert "${{" not in line, line


def test_the_drills_own_guard_ignores_reconciliation_runs() -> None:
    assert rec.WORKFLOW_FILE != cap_drill.WORKFLOW_FILE
    for title in ("Cap drill access check", "Cap drill reconciliation"):
        assert not title.startswith(cap_drill.MARKER)


def test_billing_states_match_the_drills_own_rule() -> None:
    # The reconciliation calls the drill's rule; it has no rule of its own.
    for after, estimated in (("0", "100"), ("50", "100"), ("99", "100"), ("116", "100")):
        assert cap_drill.spend_status(Decimal(0), Decimal(after), Decimal(estimated),
                                      Decimal(115))[0] in ("pending", "within-allowance",
                                                           "overshoot")  # fmt: skip
    assert "spend_status" in (ROOT / "scripts" / "cap_drill_reconcile.py").read_text()


# -- the four Admin API reads, each tried on its own -----------------------------------------


def refusal(status: int, kind: str, message: str = "nope") -> tuple[int, bytes]:
    return status, json.dumps({"error": {"type": kind, "message": message}}).encode()


def test_every_admin_read_is_tried_and_reported_when_all_work() -> None:
    fake = FakeAnthropic()
    reads = rec.admin_reads(admin(fake), NOW)
    names = ("workspaces", "spend_limits", "api_keys", "cost_report")
    assert reads == {name: {"status": 200, "error_type": None} for name in names}
    assert [m for m, _ in fake.calls] == ["GET"] * 4
    assert fake.messages == 0


def test_a_blocked_workspace_listing_does_not_hide_the_other_reads() -> None:
    fake = FakeAnthropic(refused={cap_drill.WORKSPACES: refusal(403, "permission_error")})
    out = rec.access_check(admin(fake), rec.CountOnly(KEY, fake), KEY, NOW, PRESENT)
    reads = out["checks"]["admin_reads"]["reads"]
    assert reads["workspaces"] == {"status": 403, "error_type": "permission_error",
                                   "message": "nope"}  # fmt: skip
    assert reads["spend_limits"] == {"status": 200, "error_type": None}
    assert reads["api_keys"] == {"status": 200, "error_type": None}
    assert reads["cost_report"] == {"status": 200, "error_type": None}
    assert out["checks"]["admin_reads"] == {"ok": False, "reads": reads,
                                            "why": "blocked: workspaces"}  # fmt: skip
    assert out["result"] == "not-ready"  # fail closed: one blocked read is enough


@pytest.mark.parametrize(
    ("refused", "blocked"),
    [
        ({cap_drill.SPEND_LIMITS: refusal(403, "permission_error")}, ["spend_limits"]),
        ({cap_drill.SPEND_LIMITS: refusal(404, "not_found_error")}, ["spend_limits"]),
        ({cap_drill.API_KEYS: refusal(403, "permission_error"),
          cap_drill.COST_REPORT: refusal(500, "api_error")}, ["api_keys", "cost_report"]),
        ({path: refusal(401, "authentication_error") for path in cap_drill.ADMIN_PATHS},
         ["api_keys", "cost_report", "spend_limits", "workspaces"]),
    ],
)  # fmt: skip
def test_each_blocked_read_is_named(
    refused: dict[str, tuple[int, bytes]], blocked: list[str]
) -> None:
    fake = FakeAnthropic(refused=refused)
    out = rec.access_check(admin(fake), rec.CountOnly(KEY, fake), KEY, NOW, PRESENT)
    assert out["checks"]["admin_reads"]["why"] == f"blocked: {', '.join(blocked)}"
    assert out["result"] == "not-ready"
    assert fake.messages == 0


@pytest.mark.parametrize(
    ("body", "kept"),
    [
        (refusal(403, "permission_error", f"key {ADMIN_KEY} lacks access to {WS}")[1],
         "permission_error"),
        (b"<html>proxy said no</html>", "unknown"),
        (json.dumps({"error": {"type": f"bad {ADMIN_KEY}"}}).encode(), "other"),
        (json.dumps({"error": {"type": "X" * 80}}).encode(), "other"),
    ],
)  # fmt: skip
def test_only_a_plain_error_type_is_kept_never_the_message_or_data(body: bytes, kept: str) -> None:
    fake = FakeAnthropic(refused={cap_drill.WORKSPACES: (403, body)})
    found = admin(fake).probe(cap_drill.WORKSPACES, [("limit", "1")])
    assert found == {"status": 403, "error_type": kept}
    text = json.dumps(found)
    assert ADMIN_KEY not in text
    assert WS not in text


def test_a_successful_read_keeps_none_of_its_data() -> None:
    fake = FakeAnthropic()
    found = admin(fake).probe(cap_drill.API_KEYS, [("limit", "1")])
    assert found == {"status": 200, "error_type": None}


def test_a_network_failure_is_reported_not_raised() -> None:
    def down(*args: Any) -> cap_drill.Response:
        raise cap_drill.DrillError("GET /v1/organizations/workspaces: TimeoutError")

    assert cap_drill.Admin(ADMIN_KEY, down).probe(cap_drill.WORKSPACES, []) == {
        "status": None, "error_type": "network-error"}  # fmt: skip


def test_the_probes_still_read_only_the_four_allowed_paths() -> None:
    fake = FakeAnthropic()
    with pytest.raises(cap_drill.DrillError, match="not a read"):
        admin(fake).probe("/v1/organizations/api_keys/apikey_1", [])
    with pytest.raises(cap_drill.DrillError, match="not a read"):
        admin(fake).probe("/v1/organizations/spend_limits/sl_1/delete", [])
    assert fake.calls == []


def test_the_spend_limits_probe_sends_the_read_beta_header() -> None:
    seen: list[Mapping[str, str]] = []
    fake = FakeAnthropic()

    def http(method: str, url: str, headers: Mapping[str, str], body: bytes | None,
             timeout: float) -> cap_drill.Response:  # fmt: skip
        seen.append(headers)
        return fake(method, url, headers, body, timeout)

    rec.admin_reads(cap_drill.Admin(ADMIN_KEY, http), NOW)
    betas = [h.get("anthropic-beta") for h in seen]
    assert betas == [None, cap_drill.SPEND_BETA, None, None]


def test_ready_needs_every_admin_read_and_every_other_check() -> None:
    fake = FakeAnthropic(refused={cap_drill.COST_REPORT: refusal(403, "permission_error")})
    out = rec.access_check(admin(fake), rec.CountOnly(KEY, fake), KEY, NOW, PRESENT)
    assert out["result"] == "not-ready"
    assert out["checks"]["cost_report_read"]["ok"] is False


# -- diagnosing a failed Spend Limits read ----------------------------------------------------


def test_a_kept_message_has_no_key_id_address_url_or_long_number() -> None:
    message = (f"Key {ADMIN_KEY} of org_01AbCdEfGhIj cannot list {WS} "
               "(request 3fa85f64-5717-4562-b3fc-2c963f66afa6, ops@example.com, "
               "https://console.example/x?y=1, account 123456789): early access only")  # fmt: skip
    kept = cap_drill.diagnosis(message, [ADMIN_KEY])
    for leak in (ADMIN_KEY, "org_01AbCdEfGhIj", WS, "3fa85f64", "ops@example.com",
                 "console.example", "123456789"):  # fmt: skip
        assert leak not in kept
    assert kept.endswith("early access only")
    assert len(cap_drill.diagnosis("x" * 500, [])) == cap_drill.DIAGNOSIS_CHARS


def spend_limits_400(message: str, code: str | None = None) -> Any:
    error: dict[str, Any] = {"type": "invalid_request_error", "message": message}
    if code:
        error["code"] = code
    body = json.dumps({"type": "error", "error": error}).encode()

    def when(path: str, query: Mapping[str, str], headers: Mapping[str, str]) -> Any:
        return (400, body) if path == cap_drill.SPEND_LIMITS else None

    return when


def test_a_failed_spend_limits_read_keeps_its_sanitized_message_and_code() -> None:
    fake = FakeAnthropic(refuse_when=spend_limits_400(
        f"Not available for {WS}", "organization_type_not_supported"))  # fmt: skip
    reads = rec.admin_reads(admin(fake), NOW)
    found = reads["spend_limits"]
    assert found["status"] == 400
    assert found["error_code"] == "organization_type_not_supported"
    assert found["message"] == "Not available for [redacted]"
    assert ADMIN_KEY not in json.dumps(reads)
    assert WS not in json.dumps(reads)


def test_a_code_that_is_not_a_plain_identifier_is_dropped() -> None:
    fake = FakeAnthropic(refuse_when=spend_limits_400("no", f"code {ADMIN_KEY}"))
    found = rec.admin_reads(admin(fake), NOW)["spend_limits"]
    assert "error_code" not in found


def test_access_shows_as_every_variant_failing_alike() -> None:
    fake = FakeAnthropic(refuse_when=spend_limits_400("Listing limits is in early access"))
    variants = rec.admin_reads(admin(fake), NOW)["spend_limits"]["variants"]
    assert set(variants) == {"bare", "bare_version_2026_10_21", "scope_type_brackets",
                             "limit_only"}  # fmt: skip
    assert {v["status"] for v in variants.values()} == {400}
    assert {v["message"] for v in variants.values()} == {"Listing limits is in early access"}


def test_formatting_shows_as_some_variants_succeeding() -> None:
    def when(path: str, query: Mapping[str, str], headers: Mapping[str, str]) -> Any:
        if path == cap_drill.SPEND_LIMITS and "scope_type" in query:
            return 400, b'{"error": {"type": "invalid_request_error", "message": "bad scope_type"}}'
        return None

    fake = FakeAnthropic(refuse_when=when)
    found = rec.admin_reads(admin(fake), NOW)["spend_limits"]
    assert found["status"] == 400
    assert found["variants"]["bare"] == {"status": 200, "error_type": None}
    assert found["variants"]["limit_only"] == {"status": 200, "error_type": None}
    assert found["variants"]["scope_type_brackets"]["status"] == 200  # "scope_type[]" differs


def test_the_variants_are_reads_with_the_beta_and_named_versions_only() -> None:
    seen: list[tuple[str, str, str | None, str]] = []
    fake = FakeAnthropic(refuse_when=spend_limits_400("no"))

    def http(method: str, url: str, headers: Mapping[str, str], body: bytes | None,
             timeout: float) -> cap_drill.Response:  # fmt: skip
        seen.append((method, url.split("?")[0], headers.get("anthropic-beta"),
                     headers["anthropic-version"]))  # fmt: skip
        return fake(method, url, headers, body, timeout)

    rec.admin_reads(cap_drill.Admin(ADMIN_KEY, http), NOW)
    spend = [s for s in seen if s[1].endswith(cap_drill.SPEND_LIMITS)]
    assert len(spend) == 5  # the drill's own form, then four variants, once each
    assert all(m == "GET" and beta == cap_drill.SPEND_BETA for m, _, beta, _ in spend)
    assert {v for *_, v in spend} == {"2023-06-01", "2026-10-21"}
    assert all(m == "GET" for m, *_ in seen)
    assert fake.messages == 0


def test_no_variant_is_tried_when_the_read_works() -> None:
    fake = FakeAnthropic()
    assert "variants" not in rec.admin_reads(admin(fake), NOW)["spend_limits"]
    assert len([c for c in fake.calls if c[1] == cap_drill.SPEND_LIMITS]) == 1


def test_an_unnamed_api_version_is_refused_before_sending() -> None:
    fake = FakeAnthropic()
    with pytest.raises(cap_drill.DrillError, match="not one this drill names"):
        admin(fake).probe(cap_drill.SPEND_LIMITS, [], version="2099-01-01")
    assert fake.calls == []


def test_diagnosis_never_makes_a_failed_read_ready() -> None:
    fake = FakeAnthropic(limits_status=400)
    out = rec.access_check(admin(fake), rec.CountOnly(KEY, fake), KEY, NOW, PRESENT)
    assert out["result"] == "not-ready"
    assert out["spend_limits_api"] == "not accessible or not verified"


# -- the access check where the Spend Limits API does not serve the organization --------------

ORG_TYPE = (400, json.dumps({"type": "error", "error": {
    "type": "invalid_request_error",
    "message": "this endpoint is not supported for this organization type"}}).encode())  # fmt: skip


def test_an_unsupported_organization_is_ready_with_attestation() -> None:
    fake = FakeAnthropic(refused={cap_drill.SPEND_LIMITS: ORG_TYPE}, other_spent="33")
    out = rec.access_check(admin(fake), rec.CountOnly(KEY, fake), KEY, NOW, PRESENT)
    assert out["result"] == "ready-with-attestation"
    assert out["spend_limits_api"] == "not supported for this organization type"
    assert out["checks"]["spend_limit_read"]["ok"] is None
    assert out["checks"]["admin_reads"]["ok"] is True
    assert out["checks"]["organization_cost_read"]["month_to_date_usd"] == "$0.3300"
    assert fake.messages == 0


@pytest.mark.parametrize(
    "refused",
    [
        {cap_drill.SPEND_LIMITS: ORG_TYPE, cap_drill.API_KEYS: (403, b'{"error": {}}')},
        {cap_drill.SPEND_LIMITS: (400, b'{"error": {"type": "invalid_request_error",'
                                       b' "message": "bad scope_type"}}')},
    ],
)  # fmt: skip
def test_anything_else_blocked_is_still_not_ready(refused: dict[str, tuple[int, bytes]]) -> None:
    fake = FakeAnthropic(refused=refused)
    out = rec.access_check(admin(fake), rec.CountOnly(KEY, fake), KEY, NOW, PRESENT)
    assert out["result"] == "not-ready"


def test_without_the_workspace_the_check_is_not_ready() -> None:
    fake = FakeAnthropic(refused={cap_drill.SPEND_LIMITS: ORG_TYPE,
                                  cap_drill.WORKSPACES: (403, b"{}")})  # fmt: skip
    out = rec.access_check(admin(fake), rec.CountOnly(KEY, fake), KEY, NOW, PRESENT)
    assert out["result"] == "not-ready"


# -- the test issue, checked ahead of the drill ------------------------------------------------


def test_presence_also_checks_the_test_issue_when_given(tmp_path: Path) -> None:
    from unit.test_cap_drill import READY_ISSUE, TOKEN, disposable_http

    out = tmp_path / "p.json"
    code = rec.main(["presence", str(out)], environ=env("check", CAP_DRILL_ISSUE="7") | SECRETS,
                    http=disposable_http(READY_ISSUE))  # fmt: skip
    assert code == 0
    found = json.loads(out.read_text())
    assert found["disposable_issue"] == {"ok": True, "issue": 7, "why": None}
    assert TOKEN not in out.read_text()
    code = rec.main(["presence", str(out)], environ=env("check", CAP_DRILL_ISSUE="7") | SECRETS,
                    http=disposable_http(READY_ISSUE | {"state": "closed"}))  # fmt: skip
    assert json.loads(out.read_text())["disposable_issue"]["ok"] is False


def test_a_failed_issue_check_makes_the_check_not_ready() -> None:
    fake = FakeAnthropic(refused={cap_drill.SPEND_LIMITS: ORG_TYPE}, other_spent="33")
    present = PRESENT | {"disposable_issue": {"ok": False, "issue": 7, "why": "not open"}}
    out = rec.access_check(admin(fake), rec.CountOnly(KEY, fake), KEY, NOW, present)
    assert out["result"] == "not-ready"


def test_the_issue_input_is_only_a_number_and_only_for_check() -> None:
    with pytest.raises(cap_drill.DrillError, match="issue"):
        rec.read_inputs(env("check", CAP_DRILL_ISSUE="7; rm"))
    with pytest.raises(cap_drill.DrillError, match="issue"):
        rec.read_inputs(env("reconcile", CAP_DRILL_ISSUE="7"))

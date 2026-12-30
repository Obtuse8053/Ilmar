# SPDX-License-Identifier: Apache-2.0
"""Read-only companion of the cap drill: an access check before it, billing reconciliation after.

    python3 scripts/cap_drill_reconcile.py guard           # guard job (GH_TOKEN, no secrets)
    python3 scripts/cap_drill_reconcile.py presence OUT    # all three secrets, presence only
    python3 scripts/cap_drill_reconcile.py check OUT PRESENCE  # CAP_DRILL_ADMIN_READ, CAP_DRILL_KEY
    python3 scripts/cap_drill_reconcile.py reconcile RECORD OUT   # CAP_DRILL_ADMIN_READ
    python3 scripts/cap_drill_reconcile.py post FILE       # post job (GH_TOKEN)

Workflow: .github/workflows/cap-drill-reconcile.yml. Design:
docs/operations/cap-drill-workflow.md, §6a.

What this file never does (tests/unit/test_cap_drill_reconcile.py checks it):

* **No paid request.** The model key may reach only the free token-count
  endpoint, and only in ``check``. ``reconcile`` has no model key at all.
* **No write to Anthropic.** Admin API calls are the drill's four GET reads.
* **No use of the one-time authorization.** Nothing here reads or writes the
  ``cap-drill: started`` marker; the drill's own guard ignores these runs.
* **No weaker evidence.** A reconciliation can only settle the *billing*
  part of a drill record. The drill's own evidence (the direct spend-limit
  refusal, every Ilmar check, no stop) is read from the drill's artifact and
  never re-decided here. The billing rule is the drill's own
  (``cap_drill.spend_status``): ``within-allowance`` only once the cost report
  accounts for every sent request; partial is ``pending``; above the
  allowance is a final ``overshoot``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import cap_drill
import live_ci
from live_run import RunError

WORKFLOW_FILE = ".github/workflows/cap-drill-reconcile.yml"
DRILL_WORKFLOW = cap_drill.WORKFLOW_FILE
MODES = ("check", "reconcile")
RUN_ID = re.compile(r"[1-9][0-9]{0,19}")
RESULTS = ("ready", "ready-with-attestation", "not-ready")
"""An access check's results; a reconciliation uses the drill's (cap_drill.RESULTS)."""


class CountOnly(cap_drill.Model):
    """The model key, for the free token-count endpoint only: never a message."""

    def post(self, path: str, payload: Mapping[str, Any]) -> cap_drill.Response:
        if path != cap_drill.COUNT_TOKENS:
            raise cap_drill.DrillError(f"refused: {path} is not free; this workflow never pays")
        return super().post(path, payload)


# -- inputs and the guard (no secrets) ----------------------------------------------------


def read_inputs(env: Mapping[str, str]) -> dict[str, str]:
    inputs = {
        "mode": env.get("CAP_DRILL_RECONCILE_MODE", ""),
        "expected_sha": env.get("CAP_DRILL_EXPECTED_SHA", ""),
        "drill_run_id": env.get("CAP_DRILL_DRILL_RUN_ID", ""),
        "issue": env.get("CAP_DRILL_ISSUE", ""),
    }
    problems = []
    if inputs["mode"] not in MODES:
        problems.append(f"mode must be one of {', '.join(MODES)}")
    if not cap_drill.SHA.fullmatch(inputs["expected_sha"]):
        problems.append("expected_sha must be a full commit SHA")
    if inputs["mode"] == "reconcile" and not RUN_ID.fullmatch(inputs["drill_run_id"]):
        problems.append("drill_run_id must be the cap drill's run ID")
    if inputs["mode"] == "check" and inputs["drill_run_id"]:
        problems.append("drill_run_id is only for mode reconcile")
    if inputs["issue"] and (inputs["mode"] != "check" or not RUN_ID.fullmatch(inputs["issue"])):
        problems.append("issue is a number, and only for mode check")
    if problems:
        raise cap_drill.DrillError("; ".join(problems))
    return inputs


def check_context(env: Mapping[str, str], inputs: Mapping[str, str]) -> list[str]:
    # cap_drill.check_context also requires the drill's workflow file; this is another.
    problems = [p for p in cap_drill.check_context(env, inputs) if DRILL_WORKFLOW not in p]
    if env.get("GITHUB_WORKFLOW_REF") != f"{cap_drill.UPSTREAM}/{WORKFLOW_FILE}@refs/heads/main":
        problems.append(f"this is not {WORKFLOW_FILE} on main")
    return problems


def _run_problems(run: Mapping[str, Any], run_id: str) -> list[str]:
    problems = []
    if run.get("path") != DRILL_WORKFLOW:
        problems.append(f"run {run_id} is not a run of {DRILL_WORKFLOW}")
    if run.get("head_branch") != "main" or run.get("event") != "workflow_dispatch":
        problems.append(f"run {run_id} was not dispatched on main")
    if (run.get("repository") or {}).get("full_name") != cap_drill.UPSTREAM:
        problems.append(f"run {run_id} is not in {cap_drill.UPSTREAM}")
    if run.get("status") != "completed":
        problems.append(f"run {run_id} has not finished")
    return problems


def check_drill_run(
    get: Callable[[str, str], Any], token: str, run_id: str
) -> tuple[list[str], str]:
    """The drill run to reconcile: a finished run of the drill on main that spent.

    Returns the problems and the run's commit, which its record must name."""
    run = get(f"/repos/{cap_drill.UPSTREAM}/actions/runs/{run_id}", token)
    if not isinstance(run, dict):
        return ["the drill run cannot be read"], ""
    problems = _run_problems(run, run_id)
    sha = str(run.get("head_sha", ""))
    jobs = get(f"/repos/{cap_drill.UPSTREAM}/actions/runs/{run_id}/jobs?per_page=100", token)
    steps = [s for j in (jobs or {}).get("jobs") or [] for s in j.get("steps") or []]
    paid = [s for s in steps if str(s.get("name", "")).startswith("Reach the cap")]
    if not paid or paid[0].get("conclusion") in (None, "skipped"):
        problems.append(f"run {run_id} never reached the cap: there is no spend to reconcile")
    artifacts = get(f"/repos/{cap_drill.UPSTREAM}/actions/runs/{run_id}/artifacts", token)
    names = [(a.get("name"), a.get("expired")) for a in (artifacts or {}).get("artifacts") or []]
    if ("cap-drill-record", False) not in names:
        problems.append(f"run {run_id} has no unexpired cap-drill-record artifact")
    if not cap_drill.SHA.fullmatch(sha):
        problems.append(f"run {run_id} has no commit")
    return problems, sha


def guard(env: Mapping[str, str], get: Callable[[str, str], Any]) -> tuple[list[str], str]:
    """Everything that must hold before the environment's secrets are asked for."""
    try:
        inputs = read_inputs(env)
    except cap_drill.DrillError as error:
        return [str(error)], ""
    token = env.get("GH_TOKEN", "")
    problems = check_context(env, inputs)
    if not token:
        return [*problems, "GH_TOKEN is needed"], ""
    sha = ""
    try:
        up = cap_drill.UPSTREAM
        environment = get(f"/repos/{up}/environments/{cap_drill.ENVIRONMENT}", token)
        policies = get(
            f"/repos/{up}/environments/{cap_drill.ENVIRONMENT}/deployment-branch-policies", token
        )
        rules = get(f"/repos/{up}/rules/branches/main", token)
        problems += cap_drill.check_environment(environment, policies)
        problems += live_ci.check_main_rules(rules if isinstance(rules, list) else [])
        problems += live_ci.check_main_head(
            {**env, "ILMAR_EXPECTED_SHA": inputs["expected_sha"], "GITHUB_REPOSITORY": up}, get
        )
        if inputs["mode"] == "reconcile":
            found, sha = check_drill_run(get, token, inputs["drill_run_id"])
            problems += found
    except (RunError, cap_drill.DrillError) as error:
        problems.append(f"cannot read GitHub: {error}")
    return problems, sha


# -- the access check (read-only; the model key reaches only the free count) ----------------


def admin_reads(admin: cap_drill.Admin, now: datetime) -> dict[str, Any]:
    """Each of the four Admin API reads, tried independently: status and error type.

    None depends on another (no workspace ID is needed), so one blocked read
    does not hide whether the others work. Each asks for one item at most;
    nothing a success returns is kept. A failure keeps its sanitized message
    (``cap_drill.diagnosis``), and a failed Spend Limits read is retried in the
    documented variants, once each, to tell formatting from access."""
    start = cap_drill.iso(cap_drill.month_start(now))
    reads = {
        "workspaces": (cap_drill.WORKSPACES, [("limit", "1")], None),
        "spend_limits": (cap_drill.SPEND_LIMITS, [("scope_type", "workspace"), ("limit", "1")],
                         cap_drill.SPEND_BETA),
        "api_keys": (cap_drill.API_KEYS, [("limit", "1")], None),
        "cost_report": (cap_drill.COST_REPORT, [("starting_at", start), ("limit", "1")], None),
    }  # fmt: skip
    found = {name: admin.probe(path, params, beta=beta, explain=True)
             for name, (path, params, beta) in reads.items()}  # fmt: skip
    if found["spend_limits"]["status"] != 200:
        found["spend_limits"]["variants"] = spend_limit_variants(admin)
    return found


def spend_limit_variants(admin: cap_drill.Admin) -> dict[str, Any]:
    """The documented List Spend Limits request, varied one part at a time (R34).

    Diagnosis only, and only once the drill's own form has failed. Every variant
    is a GET of the same read path with the read beta; none can change anything.
    Which variants succeed tells request formatting (some do) apart from access
    (none do, with the same error)."""
    beta = cap_drill.SPEND_BETA
    variants = {
        # no query at all: the reference's own example
        "bare": ([], cap_drill.ANTHROPIC_VERSION),
        # the API version the reference's example sends
        "bare_version_2026_10_21": ([], "2026-10-21"),
        # the array parameter in bracket form, as the cost report's group_by[]
        "scope_type_brackets": ([("scope_type[]", "workspace"), ("limit", "1")],
                                cap_drill.ANTHROPIC_VERSION),
        "limit_only": ([("limit", "1")], cap_drill.ANTHROPIC_VERSION),
    }  # fmt: skip
    return {name: admin.probe(cap_drill.SPEND_LIMITS, params, beta=beta, version=version,
                              explain=True)
            for name, (params, version) in variants.items()}  # fmt: skip


def presence(env: Mapping[str, str]) -> dict[str, Any]:
    """Whether each of the drill's three secrets is set: booleans, never values."""
    problems = cap_drill.secrets_present(env)
    return {"secrets_present": {"ok": not problems,
                                "why": "; ".join(problems) if problems else None}}  # fmt: skip


class _Checks(dict[str, Any]):
    """What each item found, by name."""

    def attempt(self, name: str, action: Callable[[], Any], key: str) -> Any:
        """The action's result, or ``None`` with the reason kept."""
        try:
            value = action()
        except cap_drill.DrillError as error:  # StopError included
            self[name] = {"ok": False, "why": cap_drill.redact(str(error), [key])}
            return None
        self[name] = {"ok": True}
        return value


def _check_key(
    checks: _Checks, admin: cap_drill.Admin, model: CountOnly, key: str, workspace: str
) -> None:
    for name, action in (
        ("key_bound_by_header", lambda: cap_drill.key_binding(model, cap_drill.DEFAULT_MODEL)),
        ("key_listed_in_workspace", lambda: cap_drill.key_workspace(admin, key)),
    ):
        found = checks.attempt(name, action, key)
        if found is not None and found != workspace:
            checks[name] = {"ok": False, "why": "another workspace"}


def _check_limit(checks: _Checks, admin: cap_drill.Admin, key: str, workspace: str) -> None:
    try:
        limit = cap_drill.workspace_limit(admin, workspace)
    except cap_drill.UnsupportedOrganizationError:
        # Not a failure the check can settle: the drill then needs the maintainer's
        # fresh attestation, which only the drill's own authorization carries.
        checks["spend_limit_read"] = {"ok": None, "why": "the Spend Limits API does not "
                                      "support this organization's type: the drill needs "
                                      "a fresh attestation"}  # fmt: skip
        return
    except cap_drill.DrillError as error:
        checks["spend_limit_read"] = {"ok": False, "why": cap_drill.redact(str(error), [key])}
        return
    room = limit + cap_drill.DEFAULT_MAX_REQUEST + cap_drill.DEFAULT_RESERVE
    checks["spend_limit_read"] = {"ok": True, "accepted_monthly_limit_usd": cap_drill.usd(limit)}
    checks["limit_at_most_1_00"] = {"ok": limit <= cap_drill.PROVIDER_LIMIT_MAX_CENTS}
    checks["headroom_within_1_15"] = {"ok": room <= cap_drill.ALLOWANCE_CENTS,
                                      "needs_usd": cap_drill.usd(room)}  # fmt: skip


def _check_costs(
    checks: _Checks, admin: cap_drill.Admin, key: str, workspace: str, now: datetime
) -> None:
    for name, action in (
        ("cost_report_read", lambda: cap_drill.month_to_date(admin, workspace, now)),
        ("organization_cost_read", lambda: cap_drill.organization_month_to_date(admin, now)),
    ):
        spent = checks.attempt(name, action, key)
        if spent is not None:
            checks[name]["month_to_date_usd"] = cap_drill.usd(spent)


def _excuse_spend_limits(reads: dict[str, Any]) -> None:
    """The Admin reads name spend_limits as blocked too. For this one documented
    reason, and only if its own probe failed the same way, the drill's
    attestation stands in for it."""
    probe = reads["reads"]["spend_limits"]
    same = probe.get("status") == 400 and (
        probe.get("error_code") == cap_drill.ORG_TYPE_CODE
        or str(probe.get("message", "")).strip().lower() == cap_drill.ORG_TYPE_MESSAGE
    )
    others = [n for n, f in reads["reads"].items()
              if f["status"] != 200 and (n != "spend_limits" or not same)]  # fmt: skip
    reads["ok"] = not others


def access_check(
    admin: cap_drill.Admin,
    model: CountOnly,
    key: str,
    now: datetime,
    present: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Can the drill's preflight pass? Each item says what it found, or why not.

    Nothing here spends, writes, or uses the authorization. The same functions
    as the drill's preflight decide each item, so a ``ready`` here means the
    preflight's reads would succeed today (the drill re-reads all of them)."""
    checks = _Checks(present or {"secrets_present": {"ok": False,
                     "why": "the presence check did not run"}})  # fmt: skip
    reads = admin_reads(admin, now)
    blocked = sorted(name for name, found in reads.items() if found["status"] != 200)
    why = f"blocked: {', '.join(blocked)}" if blocked else None
    checks["admin_reads"] = {"ok": not blocked, "reads": reads, "why": why}
    workspace = checks.attempt("workspace_found", lambda: cap_drill.find_workspace(admin), key)
    if workspace is not None:
        _check_key(checks, admin, model, key, workspace)
        _check_limit(checks, admin, key, workspace)
        _check_costs(checks, admin, key, workspace, now)
    access = checks.get("spend_limit_read") or {"ok": False}
    if access.get("ok") is None:
        _excuse_spend_limits(checks["admin_reads"])
    settled = [c.get("ok") for name, c in checks.items() if name != "spend_limit_read"]
    if all(settled) and access.get("ok") is True:
        result = "ready"
    elif all(settled) and access.get("ok") is None:
        result = "ready-with-attestation"
    else:
        result = "not-ready"
    api = {True: "accessible", None: "not supported for this organization type"}.get(
        access.get("ok"), "not accessible or not verified"
    )
    return {
        "check": "cap-drill-access",
        "read_at": cap_drill.iso(now),
        "workspace": cap_drill.WORKSPACE,
        "paid_requests": 0,
        "spend_limits_api": api,
        "checks": dict(checks),
        "result": result,
    }


# -- reconciliation (read-only; no model key) ------------------------------------------------


def cents(value: object, name: str) -> Decimal:
    try:
        found = Decimal(str(value))
    except InvalidOperation:
        raise cap_drill.DrillError(f"the drill record's {name} is not a number") from None
    if not found.is_finite() or found < 0:
        raise cap_drill.DrillError(f"the drill record's {name} is not an amount")
    return found


def read_record(text: str, run_id: str, run_sha: str) -> dict[str, Any]:
    """The drill's own artifact, checked to be that run's record of that commit."""
    if cap_drill.holds_secret(text, []):
        raise cap_drill.DrillError("the drill record holds something shaped like a credential")
    data = json.loads(text)
    if not isinstance(data, dict):
        raise cap_drill.DrillError("the drill record is not an object")
    if data.get("drill") != "provider-cap-through-ilmar" or data.get("result") not in (
        cap_drill.RESULTS
    ):
        raise cap_drill.DrillError("this is not a cap drill record")
    if str(data.get("run", "")) != f"https://github.com/{cap_drill.UPSTREAM}/actions/runs/{run_id}":
        raise cap_drill.DrillError(f"the record is not run {run_id}'s")
    if data.get("expected_sha") != run_sha:
        raise cap_drill.DrillError("the record does not name the run's commit")
    if not isinstance(data.get("reconciliation"), dict):
        raise cap_drill.DrillError("the record has no reconciliation data")
    return data


def evidence(record: Mapping[str, Any]) -> dict[str, bool]:
    """The drill's own evidence, as it recorded it. Never decided again here."""
    ilmar = record.get("ilmar") or {}
    return {
        "no_stop": not record.get("stop"),
        "cap_refused_directly": (record.get("provider_final") or {}).get("end")
        == "spend-limit-refused",
        "ilmar_checks_passed": isinstance(ilmar, dict) and ilmar.get("failed_checks") == [],
        "not_overshot_at_drill": ((record.get("provider_spend") or {}).get("actual") or {}).get(
            "spend"
        )
        != "overshoot",
    }


def reconcile(admin: cap_drill.Admin, record: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    data = record["reconciliation"]
    before = cents(data.get("month_to_date_before_cents"), "month-to-date cost")
    estimated = cents(data.get("estimated_cents"), "estimated cost")
    allowance = cents(data.get("allowance_cents"), "allowance")
    limit = cents(data.get("limit_cents"), "limit")
    if allowance > cap_drill.ALLOWANCE_CENTS or limit > cap_drill.PROVIDER_LIMIT_MAX_CENTS:
        raise cap_drill.DrillError("the record's allowance or limit is above the drill's bounds")
    try:
        read_at = datetime.strptime(str(data.get("read_at")), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=UTC
        )
    except ValueError:
        raise cap_drill.DrillError("the record has no preflight time") from None
    if now <= read_at:
        raise cap_drill.DrillError("the reconciliation cannot read before the drill")
    workspace = cap_drill.find_workspace(admin)
    if hashlib.sha256(workspace.encode()).hexdigest() != data.get("workspace_sha256"):
        raise cap_drill.StopError("cap-unverified", f"{cap_drill.WORKSPACE} is not the drill's "
                                  "workspace")  # fmt: skip
    start = cap_drill.month_start(read_at)
    following = (
        start.replace(year=start.year + 1, month=1)
        if start.month == 12
        else start.replace(month=start.month + 1)
    )
    until = min(now, following)
    after = cap_drill.month_to_date(admin, workspace, read_at, until=until)
    status, share = cap_drill.spend_status(before, after, estimated, allowance)
    proof = evidence(record)
    if not all(proof.values()):
        result = str(record["result"])  # billing cannot upgrade missing evidence
        if not proof["not_overshot_at_drill"]:
            result = "inconclusive"
    elif status == "within-allowance":
        result = "cap-enforced-through-ilmar"
    else:
        result = "inconclusive"
    settled = status != "pending"
    return {
        "reconciliation_of": record["run"],
        "drill_expected_sha": record["expected_sha"],
        "drill_result": record["result"],
        "read_at": cap_drill.iso(now),
        "cost_window": [cap_drill.iso(start), cap_drill.iso(until)],
        "month_to_date_before_usd": cap_drill.usd(before),
        "month_to_date_after_usd": cap_drill.usd(after),
        "estimated_usd": cap_drill.usd(estimated),
        "actual_usd": cap_drill.usd(after - before) if settled else "pending",
        "reconciled_share": None if share is None else str(share.quantize(Decimal("0.0001"))),
        "spend": status,
        "above_provider_limit": after > limit if settled else None,
        "allowance_usd": cap_drill.usd(allowance),
        "paid_requests": 0,
        "evidence": proof,
        "result": result,
    }


# -- the command line ------------------------------------------------------------------------


def write(path: Path, data: Mapping[str, Any], secrets: Sequence[str]) -> str:
    text = json.dumps(data, indent=2, sort_keys=True) + "\n"
    if cap_drill.holds_secret(text, secrets):
        raise cap_drill.DrillError("a credential reached the output; nothing was written")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return text


@dataclass(frozen=True)
class Job:
    """What one stage of the workflow works with."""

    paths: list[str]
    env: dict[str, str]
    secrets: list[str]
    http: cap_drill.Http
    get: Callable[[str, str], Any]
    now: Callable[[], datetime]
    inputs: Mapping[str, str]

    def write(self, path: str, out: dict[str, Any]) -> None:
        out |= {"run": cap_drill.run_url(self.env), "expected_sha": self.inputs["expected_sha"]}
        print(write(Path(path), out, self.secrets))


def _guard(job: Job) -> int:
    problems, sha = guard(job.env, job.get)
    if problems:
        return cap_drill.refuse(problems)
    live_ci.write_outputs(job.env, {"drill_sha": sha})
    print("Read-only; the environment and main are protected as required.")
    return 0


def _presence(job: Job) -> int:
    if job.inputs["mode"] != "check":
        raise cap_drill.DrillError("refused: not an access check")
    checked = presence(job.env)
    if job.inputs["issue"]:
        # The drill's own free check of the test issue and its token (§5's
        # reads), here before the drill is authorized at all.
        issue = int(job.inputs["issue"])
        try:
            token = cap_drill.secret(job.env, cap_drill.GITHUB_ENV)
            problems = cap_drill.check_disposable(job.http, token, issue)
        except cap_drill.DrillError as error:
            problems = [str(error)]
        checked["disposable_issue"] = {
            "ok": not problems,
            "issue": issue,
            "why": cap_drill.redact("; ".join(problems), job.secrets) if problems else None,
        }
    write(Path(job.paths[0]), checked, job.secrets)
    return 0


def _check(job: Job) -> int:
    if job.inputs["mode"] != "check" or cap_drill.GITHUB_ENV in job.env:
        raise cap_drill.DrillError("refused: not an access check")
    key = cap_drill.secret(job.env, cap_drill.KEY_ENV)
    admin = cap_drill.Admin(cap_drill.secret(job.env, cap_drill.ADMIN_ENV), job.http)
    found = json.loads(Path(job.paths[1]).read_text()) if len(job.paths) > 1 else None
    out = access_check(admin, CountOnly(key, job.http), key, job.now(), found)
    job.write(job.paths[0], out)
    return 0


def _reconcile(job: Job) -> int:
    if job.inputs["mode"] != "reconcile" or cap_drill.KEY_ENV in job.env:
        raise cap_drill.DrillError("refused: a reconciliation has no model key")
    text = Path(job.paths[0]).read_text()
    sha = job.env.get("CAP_DRILL_DRILL_SHA", "")
    drill = read_record(text, job.inputs["drill_run_id"], sha)
    admin = cap_drill.Admin(cap_drill.secret(job.env, cap_drill.ADMIN_ENV), job.http)
    job.write(job.paths[1], reconcile(admin, drill, job.now()))
    return 0


def _post(job: Job) -> int:
    text = Path(job.paths[0]).read_text()
    data = json.loads(text)
    title = {"check": "Cap drill access check", "reconcile": "Cap drill reconciliation"}[
        job.inputs["mode"]
    ]
    allowed = RESULTS if job.inputs["mode"] == "check" else cap_drill.RESULTS
    if (cap_drill.holds_secret(text, job.secrets) or len(text) > live_ci.MAX_RECORD_BYTES
            or data.get("expected_sha") != job.env.get("GITHUB_SHA")
            or data.get("result") not in allowed
            or str(data.get("result", "")).startswith(cap_drill.MARKER)):  # fmt: skip
        raise cap_drill.DrillError("the output is not a checked output of this commit")
    cap_drill.github(job.http, job.env["GH_TOKEN"], "POST",
                     f"/repos/{cap_drill.UPSTREAM}/issues/{cap_drill.ISSUE}/comments",
                     {"body": f"{title} ({data['result']}), read-only:\n\n"
                              f"```json\n{text}```\n"})  # fmt: skip
    return 0


STAGES: dict[str, Callable[[Job], int]] = {
    "guard": _guard,
    "presence": _presence,
    "check": _check,
    "reconcile": _reconcile,
    "post": _post,
}


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    http: cap_drill.Http = cap_drill.urllib_http,
    get: Callable[[str, str], Any] = live_ci.github_get,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("stage", choices=tuple(STAGES))
    parser.add_argument("paths", nargs="*")
    args = parser.parse_args(argv)
    env = dict(os.environ if environ is None else environ)
    secrets = [env.get(name, "") for name in cap_drill.SECRET_ENVS]
    try:
        inputs = {} if args.stage == "guard" else read_inputs(env)
        return STAGES[args.stage](Job(args.paths, env, secrets, http, get, now, inputs))
    except (cap_drill.DrillError, RunError, OSError, ValueError, IndexError) as error:
        print(f"error: {cap_drill.redact(str(error), secrets, 600)}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

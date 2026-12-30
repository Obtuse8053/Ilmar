# SPDX-License-Identifier: Apache-2.0
"""The second, separately authorized cap test: Ilmar against a refusal already in force.

    python3 scripts/cap_drill_refusal.py guard            # guard job (GH_TOKEN, no secrets)
    python3 scripts/cap_drill_refusal.py drill-context    # before any secret (GH_TOKEN)
    python3 scripts/cap_drill_refusal.py precheck         # CAP_DRILL_ADMIN_READ, CAP_DRILL_KEY
    python3 scripts/cap_drill_refusal.py disposable       # CAP_DRILL_GITHUB_TOKEN; reads only
    python3 scripts/cap_drill_refusal.py mark             # this test's one-time marker (GH_TOKEN)
    python3 scripts/cap_drill_refusal.py through-ilmar    # CAP_DRILL_KEY, CAP_DRILL_GITHUB_TOKEN
    python3 scripts/cap_drill_refusal.py cost             # CAP_DRILL_ADMIN_READ
    python3 scripts/cap_drill_refusal.py finish FILE      # no secrets
    python3 scripts/cap_drill_refusal.py post FILE        # GH_TOKEN

Workflow: .github/workflows/cap-drill-refusal.yml. Design:
docs/operations/cap-drill-workflow.md, §9.

The first drill (run 46153946879) spent its allowance without seeing a
refusal: the workspace limit acted late. The workspace is now past its USD
1.00 limit and the provider refuses it. This test **sends no paid request of
its own**: a free token count proves the refusal is in force, the same call is
made again just before Ilmar runs, and only then does Ilmar's coordinator run,
whose one Claude Code request (``max_turns = 1``) the provider should refuse.

What it never does (tests/unit/test_cap_drill_refusal.py checks it):

* run unless a free call is refused, now, for a spend limit, on this workspace;
* touch the first drill's marker, record or workflow;
* run twice: its own marker, posted after every free check. The one
  exception is a retry of the latest attempt in :data:`ATTEMPTS`, whose
  failure is understood and fixed: it needs its own authorization (naming
  that run), every earlier attempt's marker and record unchanged on #93, and
  posts its own one-time marker;
* spend more than its allowance (USD 0.25 at most) without saying so: the
  cost after is compared with the cost before, and above the allowance is a
  final ``overshoot``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import cap_drill
import live_ci
from live_run import RunError

WORKFLOW_FILE = ".github/workflows/cap-drill-refusal.yml"
MARKER = "cap-drill-refusal: started"
FIRST_DRILL_RUN = "46153946879"
ALLOWANCE_MAX_CENTS = Decimal(25)
"""The most this test may let the provider bill, in cents: USD 0.25.

Expected: nothing. The worst case is that the refusal lifts in the seconds
between the second free check and Ilmar's one request, and Claude Code's one
turn is billed: a few cents of input, and output Claude Code bounds itself."""
ILMAR_BUDGET_CENTS = Decimal(10)
"""Ilmar's own budget for its one attempt: accounting, not provider spend."""
AUTHORIZE = re.compile(
    r"^cap-drill-refusal: authorize (?P<sha>[0-9a-f]{40}) workspace=(?P<ws>[a-z0-9-]+) "
    r"allowance=(?P<usd>\d+\.\d\d) after=(?P<run>\d{1,20})"
    r"(?: retry-of=(?P<retry>\d{1,20}))?$",
    re.MULTILINE,
)


@dataclass(frozen=True)
class Attempt:
    """An earlier run of this test that used up its marker, and its evidence on #93."""

    run: str
    marker: str  # the marker it posted: "<marker> <run URL>"
    marker_id: int
    record_id: int
    result: str  # its record's result
    retry_marker: str  # the marker of the one retry of this run
    ilmar_ran: bool  # whether its record shows Ilmar's output


ATTEMPTS = (
    # Stopped at its first Ilmar command (`config validate` refused `--config`),
    # before any label or Ilmar run. Fixed by #161.
    Attempt("46176906328", MARKER, 7243961750, 7243965743, "inconclusive",
            "cap-drill-refusal: retry started", ilmar_ran=False),
    # Ilmar ran, but its sandbox could not start: the proxy image was named by
    # a tag the live job never pulls. Fixed by #163.
    Attempt("46180732788", "cap-drill-refusal: retry started", 7244503277, 7244511141,
            "ilmar-check-failed", "cap-drill-refusal: retry 2 started", ilmar_ran=True),
)  # fmt: skip
"""Every attempt so far, oldest first. Only the latest may be retried, once."""
LATEST = ATTEMPTS[-1]
RESULTS = ("refusal-handled-by-ilmar", "ilmar-check-failed", "not-refused", "inconclusive",
           "cap-unverified")  # fmt: skip
PAID_STEPS = ("Mark", "Ilmar's coordinator")


# -- inputs, authorization and the capped attestation ---------------------------------------


def read_inputs(env: Mapping[str, str]) -> dict[str, Any]:
    inputs: dict[str, Any] = {
        "expected_sha": env.get("CAP_DRILL_EXPECTED_SHA", ""),
        "authorization": env.get("CAP_DRILL_AUTHORIZATION", ""),
        "issue": env.get("CAP_DRILL_ISSUE", ""),
        "model": cap_drill.DEFAULT_MODEL,
        "ilmar_reserve_cents": str(ILMAR_BUDGET_CENTS),
    }
    problems = []
    if not cap_drill.SHA.fullmatch(inputs["expected_sha"]):
        problems.append("expected_sha must be a full commit SHA")
    if not cap_drill.AUTHORIZATION_URL.fullmatch(inputs["authorization"]):
        problems.append(f"authorization must be a comment URL on #{cap_drill.ISSUE}")
    if not re.fullmatch(r"[1-9][0-9]{0,5}", inputs["issue"]):
        problems.append("issue must be the ilmar-disposable issue number")
    if problems:
        raise cap_drill.DrillError("; ".join(problems))
    return inputs


def check_capped_attestation(
    att: Mapping[str, str], *, written: datetime, now: datetime
) -> list[str]:
    """The attestation for a workspace that is **at or past** its limit.

    Fresh (at most 24 hours, not in the future, not after the comment), of this
    month, for a workspace limit of at most USD 1.00 that is already spent."""
    problems = []
    observed = datetime.strptime(att["observed"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    resets = datetime.strptime(att["resets"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    if observed > now or observed > written + timedelta(minutes=1):
        problems.append("the attestation was observed after it was written, or in the future")
    if now - observed > cap_drill.ATTESTATION_MAX_AGE:
        problems.append("the attestation is stale: observed more than 24 hours ago")
    if resets != cap_drill.next_month(observed) or cap_drill.month_start(
        now
    ) != cap_drill.month_start(observed):
        problems.append("the attested reset is not the next UTC month, or the month changed")
    limit = Decimal(att["workspace_limit_cents"])
    if limit > cap_drill.PROVIDER_LIMIT_MAX_CENTS:
        problems.append("the attested workspace limit is above $1.0000")
    if Decimal(att["workspace_spent_cents"]) < limit:
        problems.append("the attested workspace spend has not reached its limit: this test is "
                        "only for a workspace the provider already refuses")  # fmt: skip
    return problems


def _terms_problems(said: re.Match[str], allowance: Decimal) -> list[str]:
    problems = []
    if not Decimal(0) < allowance <= ALLOWANCE_MAX_CENTS:
        problems.append(f"the allowance must be above 0 and at most "
                        f"{cap_drill.usd(ALLOWANCE_MAX_CENTS)}")  # fmt: skip
    if said["run"] != FIRST_DRILL_RUN:
        problems.append(f"the authorization must name the first drill, run {FIRST_DRILL_RUN}")
    if said["retry"] is not None and said["retry"] != LATEST.run:
        problems.append(f"only the latest attempt, run {LATEST.run}, may be retried")
    return problems


def authorized(
    get: Callable[[str, str], Any], token: str, inputs: Mapping[str, Any], now: datetime
) -> tuple[list[str], dict[str, Any] | None]:
    """This test's own authorization (with its attestation), and its problems."""
    match = cap_drill.AUTHORIZATION_URL.fullmatch(inputs["authorization"])
    if match is None:
        return ["the authorization is not a comment URL on #93"], None
    comment = get(f"/repos/{cap_drill.UPSTREAM}/issues/comments/{match['id']}", token)
    if not isinstance(comment, dict):
        return ["the authorization comment could not be read"], None
    problems = cap_drill.comment_problems(comment)
    try:
        written = datetime.fromisoformat(str(comment.get("created_at")))
    except ValueError:
        return [*problems, "the authorization has no time"], None
    if not timedelta(0) <= now - written <= cap_drill.AUTHORIZATION_MAX_AGE:
        problems.append("the authorization is older than seven days")
    body = str(comment.get("body", ""))
    if cap_drill.AUTHORIZE.search(body):
        problems.append("the authorization also authorizes the first drill: write a separate one")
    said = AUTHORIZE.search(body)
    if said is None or said["sha"] != inputs["expected_sha"] or said["ws"] != cap_drill.WORKSPACE:
        problems.append(f"the authorization must say 'cap-drill-refusal: authorize "
                        f"<expected_sha> workspace={cap_drill.WORKSPACE} allowance=<USD> "
                        f"after={FIRST_DRILL_RUN}'")  # fmt: skip
        return problems, None
    allowance = Decimal(said["usd"]) * 100
    problems += _terms_problems(said, allowance)
    try:
        attestation = cap_drill.parse_attestation(body)
    except cap_drill.DrillError as error:
        return [*problems, str(error)], None
    attestation["written"] = cap_drill.iso(written)
    problems += check_capped_attestation(attestation, written=written, now=now)
    return problems, {"allowance_cents": str(allowance), "attestation": attestation,
                      "retry_of": said["retry"]}  # fmt: skip


def check_first_drill(get: Callable[[str, str], Any], token: str) -> list[str]:
    """The first drill's marker is still there, untouched: this test never replaces it."""
    first = (
        f"{cap_drill.MARKER} https://github.com/{cap_drill.UPSTREAM}/actions/runs/{FIRST_DRILL_RUN}"
    )
    bodies = [str(c.get("body", "")) for c in cap_drill.comments(get, token) if isinstance(c, dict)]
    if first not in bodies:
        return ["the first drill's marker is not on #93 as it was posted"]
    return []


def _paid_steps(get: Callable[[str, str], Any], token: str, run_id: object) -> list[str]:
    """One problem for each paid step that this run started."""
    jobs = get(f"/repos/{cap_drill.UPSTREAM}/actions/runs/{run_id}/jobs?per_page=100", token)
    return [
        f"run {run_id} already started a paid step"
        for job in (jobs or {}).get("jobs") or []
        for step in job.get("steps") or []
        if str(step.get("name", "")).startswith(PAID_STEPS)
        and step.get("conclusion") not in (None, "skipped")
    ]


def check_once(
    get: Callable[[str, str], Any],
    token: str,
    env: Mapping[str, str],
    authorization: Mapping[str, Any] | None = None,
) -> list[str]:
    """Refused if this test ran before: a marker, or an earlier run that started a paid step.

    A retry (``retry-of`` in the authorization) is the one exception, for the
    latest attempt only: every earlier attempt's marker and record must be on
    #93 exactly as posted (:func:`check_attempts`), its own retry marker must
    not exist yet, and no other run may have started a paid step."""
    retry = (authorization or {}).get("retry_of")
    problems = []
    found = [c for c in cap_drill.comments(get, token) if isinstance(c, dict)]
    if retry is None:
        if any(str(c.get("body", "")).startswith(MARKER) for c in found):
            problems.append(f"a '{MARKER}' marker is already on #93: this test ran before")
    else:
        if any(str(c.get("body", "")).startswith(LATEST.retry_marker) for c in found):
            problems.append(f"a '{LATEST.retry_marker}' marker is already on #93: "
                            f"run {LATEST.run} was retried before")  # fmt: skip
        problems += check_attempts(found, authorization or {})
    excused = {a.run for a in ATTEMPTS} if retry is not None else set()
    runs = get(f"/repos/{cap_drill.UPSTREAM}/actions/workflows/cap-drill-refusal.yml/runs"
               "?per_page=100", token)  # fmt: skip
    for run in (runs or {}).get("workflow_runs") or []:
        if str(run.get("id")) == env.get("GITHUB_RUN_ID") or str(run.get("id")) in excused:
            continue
        problems += _paid_steps(get, token, run.get("id"))
    return problems


def check_attempts(
    found: Sequence[Mapping[str, Any]], authorization: Mapping[str, Any]
) -> list[str]:
    """Every earlier attempt's marker and record on #93, exactly as posted.

    Each marker is the only comment with its prefix, unedited; each record is
    unedited, names its run and shows its result (and, for an attempt Ilmar
    never ran, no Ilmar output). The authorization must be newer than the
    latest record."""
    by_id = {c.get("id"): c for c in found}
    problems = []
    for attempt in ATTEMPTS:
        run = f"https://github.com/{cap_drill.UPSTREAM}/actions/runs/{attempt.run}"
        marker, record = by_id.get(attempt.marker_id), by_id.get(attempt.record_id)
        same = [c.get("id") for c in found if str(c.get("body", "")).startswith(attempt.marker)]
        if (
            same != [attempt.marker_id]
            or marker is None
            or str(marker.get("body", "")) != f"{attempt.marker} {run}"
            or marker.get("updated_at") != marker.get("created_at")
        ):
            problems.append(f"run {attempt.run}'s marker must be the only '{attempt.marker}' "
                            "marker on #93, as posted")  # fmt: skip
        body = str((record or {}).get("body", ""))
        if (record is None or record.get("updated_at") != record.get("created_at")
                or not body.startswith(f"Cap refusal test record ({attempt.result}):")
                or f'"run": "{run}"' not in body
                or ('"ilmar": {}' in body) == attempt.ilmar_ran):  # fmt: skip
            problems.append(f"run {attempt.run}'s record must be on #93 as posted "
                            f"({attempt.result})")  # fmt: skip
    record = by_id.get(LATEST.record_id)
    written = str((authorization.get("attestation") or {}).get("written", ""))
    if record is not None and written <= str(record.get("created_at", "")):
        problems.append(f"the retry needs an authorization written after run {LATEST.run}'s "
                        "record")  # fmt: skip
    return problems


def check_context(env: Mapping[str, str], inputs: Mapping[str, Any]) -> list[str]:
    problems = [p for p in cap_drill.check_context(env, inputs)
                if cap_drill.WORKFLOW_FILE not in p]  # fmt: skip
    if env.get("GITHUB_WORKFLOW_REF") != f"{cap_drill.UPSTREAM}/{WORKFLOW_FILE}@refs/heads/main":
        problems.append(f"this is not {WORKFLOW_FILE} on main")
    return problems


def guard(env: Mapping[str, str], get: Callable[[str, str], Any], now: datetime) -> list[str]:
    try:
        inputs = read_inputs(env)
    except cap_drill.DrillError as error:
        return [str(error)]
    token = env.get("GH_TOKEN", "")
    problems = check_context(env, inputs)
    if not token:
        return [*problems, "GH_TOKEN is needed"]
    up = cap_drill.UPSTREAM
    try:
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
        found, authorization = authorized(get, token, inputs, now)
        problems += found
        problems += check_first_drill(get, token)
        problems += check_once(get, token, env, authorization)
    except (RunError, cap_drill.DrillError) as error:
        problems.append(f"cannot read GitHub: {error}")
    return problems


# -- the free refusal check -----------------------------------------------------------------


def refusal(model: cap_drill.Model, classify: Callable[[str], str | None]) -> dict[str, Any]:
    """One free token count with ``CAP_DRILL_KEY``: is the provider refusing it for a spend limit?

    Only the status, the error type, Ilmar's own classification and the sanitized
    message are kept. ``refused`` is true only for a refusal Ilmar classifies
    as a spend or usage limit; a success means the cap is not in force."""
    status, headers, body = model.post(cap_drill.COUNT_TOKENS, {
        "model": cap_drill.DEFAULT_MODEL,
        "messages": [{"role": "user", "content": cap_drill.PROBE}],
    })  # fmt: skip
    if status == 200:
        return {"status": 200, "refused": False, "classified": None}
    kind, message = cap_drill.error_of(body)
    kept = cap_drill.diagnosis(message, [model.key])
    cause = classify(f"{status} {kind} {message}")
    return {
        "status": status,
        "error_type": kind if cap_drill.ERROR_TYPE.fullmatch(kind) else "other",
        "message": kept,
        "classified": cause,
        "refused": cause == "cap",
        "workspace_header": headers.get(cap_drill.WORKSPACE_HEADER),
    }


def precheck(
    admin: cap_drill.Admin,
    model: cap_drill.Model,
    key: str,
    authorization: Mapping[str, Any],
    now: datetime,
    classify: Callable[[str], str | None],
) -> dict[str, Any]:
    """Everything free, before the marker: the workspace, the key, the refusal, the costs."""
    att = authorization["attestation"]
    written = datetime.strptime(att["written"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    if problems := check_capped_attestation(att, written=written, now=now):
        raise cap_drill.StopError("cap-unverified", "; ".join(problems))
    try:
        workspace = cap_drill.find_workspace(admin)
        if cap_drill.key_workspace(admin, key) != workspace:
            raise cap_drill.StopError("cap-unverified", f"the Admin API does not list "
                                      f"{cap_drill.KEY_ENV} in {cap_drill.WORKSPACE}")  # fmt: skip
        found = refusal(model, classify)
        spent = cap_drill.month_to_date(admin, workspace, now)
        org = cap_drill.organization_month_to_date(admin, now)
    except cap_drill.StopError:
        raise
    except cap_drill.DrillError as error:
        raise cap_drill.StopError("cap-unverified", str(error)) from None
    header = found.get("workspace_header")
    if header is not None and header != workspace:
        raise cap_drill.StopError("cap-unverified", "the refusal names another workspace")
    if not found["refused"]:
        raise cap_drill.StopError("not-refused", "the provider does not refuse the key for a "
                                  "spend limit now; Ilmar does not run")  # fmt: skip
    return {
        "workspace_id": workspace,
        "read_at": cap_drill.iso(now),
        "refusal": {k: v for k, v in found.items() if k != "workspace_header"},
        "workspace_header_matched": header == workspace if header is not None else None,
        "month_to_date_before_cents": str(spent),
        "organization_month_to_date_before_cents": str(org),
        "allowance_cents": authorization["allowance_cents"],
        "attestation": dict(att),
    }


# -- costs and the record --------------------------------------------------------------------

SETTLE_AFTER = timedelta(hours=24)
"""A cost report read sooner than this after the test may not include it yet."""


def cost(admin: cap_drill.Admin, state: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    """The cost the provider reports for the workspace since the precheck, in cents.

    Above the allowance is a final ``overshoot``. Nothing reported is only
    ``no-spend-reported`` once the report has had a day to catch up; sooner it
    is ``pending``, because a lagging report also shows nothing."""
    pre = state["precheck"]
    after = cap_drill.month_to_date(admin, pre["workspace_id"], now)
    delta = after - Decimal(pre["month_to_date_before_cents"])
    read_at = datetime.strptime(pre["read_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    if delta > Decimal(pre["allowance_cents"]):
        status = "overshoot"
    elif delta < 0 or now - read_at < SETTLE_AFTER:
        status = "pending"
    else:
        status = "no-spend-reported" if delta == 0 else "within-allowance"
    return {"read_at": cap_drill.iso(now), "reported_delta_cents": str(delta), "spend": status}


def record(
    state: Mapping[str, Any], inputs: Mapping[str, Any], env: Mapping[str, str]
) -> dict[str, Any]:
    pre = state.get("precheck") or {}
    ilmar = state.get("ilmar") or {}
    spend = (state.get("cost") or {}).get("spend")
    if state.get("stop"):
        result = state["stop"]["result"]
    elif not ilmar:
        result = "inconclusive"
    elif ilmar.get("failed_checks") != []:
        result = "ilmar-check-failed"
    elif spend == "overshoot":
        result = "inconclusive"
    else:
        result = "refusal-handled-by-ilmar"
    if result not in RESULTS:
        result = "inconclusive"
    return {
        "drill": "provider-cap-refusal-through-ilmar",
        "after_first_drill": f"https://github.com/{cap_drill.UPSTREAM}/actions/runs/{FIRST_DRILL_RUN}",
        "retry_of": f"https://github.com/{cap_drill.UPSTREAM}/actions/runs/{retried}"
        if (retried := (state.get("authorization") or {}).get("retry_of")) else None,
        "run": cap_drill.run_url(env),
        "expected_sha": inputs.get("expected_sha"),
        "workspace": cap_drill.WORKSPACE,
        "paid_requests_by_this_test": 0,
        "allowance_usd": cap_drill.usd(Decimal(pre["allowance_cents"]))
        if pre.get("allowance_cents") else None,
        "refusal_before": pre.get("refusal"),
        "refusal_just_before_ilmar": state.get("refusal_again"),
        "workspace_header_matched": pre.get("workspace_header_matched"),
        "month_to_date_before_usd": cap_drill.usd(Decimal(pre["month_to_date_before_cents"]))
        if pre.get("month_to_date_before_cents") else None,
        "attestation": {k: (cap_drill.usd(Decimal(v)) if k.endswith("_cents") else v)
                        for k, v in (pre.get("attestation") or {}).items()} or None,
        "ilmar_budget_usd": cap_drill.usd(ILMAR_BUDGET_CENTS),
        "ilmar_budget_note": "Ilmar's own reservation: accounting, not provider spend",
        "ilmar": dict(ilmar),
        "cost": state.get("cost"),
        "billing_note": "spend is settled only by a cost report read a day after the test",
        "stop": (state.get("stop") or {}).get("message"),
        "result": result,
    }  # fmt: skip


# -- the command line ------------------------------------------------------------------------


@dataclass(frozen=True)
class Job(cap_drill.Job):
    classify: Callable[[str], str | None] = cap_drill.ilmar_classify


def _guard(job: Job) -> int:
    if problems := guard(job.env, job.get, job.now()):
        return cap_drill.refuse(problems)
    print("Authorized separately, once, for this commit; the first drill is untouched.")
    return 0


def _pinned(job: Job) -> dict[str, str]:
    return {**job.env, "ILMAR_TEST_CLAUDE_VERSION": cap_drill.CLAUDE_VERSION}


def _prepare(job: Job) -> int:
    live_ci.write_outputs(job.env, live_ci.prepare(Path(str(job.path)), _pinned(job), job.run))
    return 0


def _load_images(job: Job) -> int:
    live_ci.load_images(Path(str(job.path)), _pinned(job), job.run)
    return 0


def _secrets_present(job: Job) -> int:
    if problems := cap_drill.secrets_present(job.env):
        raise cap_drill.DrillError("; ".join(problems))
    return 0


def _drill_context(job: Job) -> int:
    env, inputs = job.env, job.inputs
    problems = check_context(env, inputs)
    problems += live_ci.check_main_head(
        {**env, "ILMAR_EXPECTED_SHA": inputs["expected_sha"]}, job.get
    )
    if live_ci.checked_out_commit(run=job.run) != inputs["expected_sha"]:
        problems.append("the checked-out tree is not the expected commit")
    found, authorization = authorized(job.get, env.get("GH_TOKEN", ""), inputs, job.now())
    problems += found
    if problems or authorization is None:
        raise cap_drill.DrillError("; ".join(problems) or "no authorization")
    job.state["authorization"] = authorization
    job.save()
    print("Running the authorized commit; the attestation is fresh.")
    return 0


def _precheck(job: Job) -> int:
    state = job.state
    key = cap_drill.secret(job.env, cap_drill.KEY_ENV)
    admin = cap_drill.Admin(cap_drill.secret(job.env, cap_drill.ADMIN_ENV), job.http)
    try:
        state["precheck"] = precheck(admin, cap_drill.Model(key, job.http), key,
                                     state["authorization"], job.now(), job.classify)  # fmt: skip
    except cap_drill.StopError as stop:
        state["stop"] = {"result": stop.result,
                         "message": cap_drill.redact(str(stop), job.secrets)}  # fmt: skip
        job.save()
        print(f"stopped, nothing paid ({stop.result}): {stop}", file=sys.stderr)
        return 1
    job.save()
    print(f"The provider refuses the key now: {state['precheck']['refusal']['message']}")
    return 0


def _disposable(job: Job) -> int:
    if "precheck" not in job.state or "stop" in job.state:
        raise cap_drill.DrillError("refused: the precheck did not pass")
    token = cap_drill.secret(job.env, cap_drill.GITHUB_ENV)
    issue = int(job.inputs["issue"])
    problems = cap_drill.check_disposable(job.http, token, issue)
    job.state["disposable"] = {"ok": not problems, "issue": issue}
    job.save()
    if problems:
        raise cap_drill.DrillError("; ".join(problems))
    return 0


def _mark(job: Job) -> int:
    state, token = job.state, job.env.get("GH_TOKEN", "")
    if "precheck" not in state or "stop" in state or not (state.get("disposable") or {}).get("ok"):
        raise cap_drill.DrillError("refused: the free checks did not pass; the "
                                   "authorization stays unused")  # fmt: skip
    authorization = state.get("authorization") or {}
    if problems := check_once(job.get, token, job.env, authorization) + check_first_drill(
        job.get, token
    ):
        raise cap_drill.DrillError("; ".join(problems))
    retry = authorization.get("retry_of") is not None
    prefix = LATEST.retry_marker if retry else MARKER
    mine = f"{prefix} {cap_drill.run_url(job.env)}"
    cap_drill.github(job.http, token, "POST",
                     f"/repos/{cap_drill.UPSTREAM}/issues/{cap_drill.ISSUE}/comments",
                     {"body": mine})  # fmt: skip
    seen = [c for c in cap_drill.comments(job.get, token) if isinstance(c, dict)]
    bodies = [str(c.get("body", "")) for c in seen]
    ours = [body for body in bodies if body.startswith(prefix)]
    problems = [] if ours == [mine] else ["another marker of this test is on #93"]
    if retry:  # every earlier attempt's marker and record are unchanged
        problems += check_attempts(seen, authorization)
    if problems:
        raise cap_drill.DrillError("; ".join(problems))
    state["marked"] = cap_drill.run_url(job.env)
    job.save()
    return 0


def _through_ilmar(job: Job) -> int:
    state = job.state
    if state.get("marked") != cap_drill.run_url(job.env) or "stop" in state:
        raise cap_drill.DrillError("refused: this run does not hold the marker")
    key = cap_drill.secret(job.env, cap_drill.KEY_ENV)
    work = job.state_path.parent / "ilmar"
    work.mkdir(parents=True, exist_ok=True)

    def again() -> None:
        found = refusal(cap_drill.Model(key, job.http), job.classify)
        state["refusal_again"] = found
        if not found["refused"]:
            raise cap_drill.DrillError("the refusal lifted before Ilmar ran: Ilmar did "
                                       "not run")  # fmt: skip

    try:
        state["ilmar"] = cap_drill.through_ilmar(
            run=job.run, http=job.http, env=job.env, inputs=job.inputs,
            state={"preflight": {"limit_cents": str(ILMAR_BUDGET_CENTS)}},
            work=work, refused=True, ilmar_limit_cents=ILMAR_BUDGET_CENTS,
            before_run=again,
        )  # fmt: skip
    except (cap_drill.DrillError, RunError) as error:
        cap_drill.record_stop(state, "Ilmar's coordinator", error, job.secrets)
        raise
    finally:
        job.save()
    return cap_drill.failed_checks(state)


def _cost(job: Job) -> int:
    if "precheck" not in job.state:
        raise cap_drill.DrillError("nothing to compare: the precheck did not pass")
    admin = cap_drill.Admin(cap_drill.secret(job.env, cap_drill.ADMIN_ENV), job.http)
    job.state["cost"] = cost(admin, job.state, job.now())
    job.save()
    return 0


def _finish(job: Job) -> int:
    text = json.dumps(record(job.state, job.inputs, job.env), indent=2, sort_keys=True) + "\n"
    if cap_drill.holds_secret(text, job.secrets):
        raise cap_drill.DrillError("a credential reached the record; nothing was written")
    Path(job.path or job.state_path.parent / "cap-refusal-record.json").write_text(text)
    print(text)
    return 0


def _post(job: Job) -> int:
    text = Path(str(job.path)).read_text()
    data = json.loads(text)
    if (cap_drill.holds_secret(text, job.secrets) or len(text) > live_ci.MAX_RECORD_BYTES
            or data.get("expected_sha") != job.env.get("GITHUB_SHA")
            or data.get("result") not in RESULTS):  # fmt: skip
        raise cap_drill.DrillError("the record is not a checked record of this commit")
    cap_drill.github(job.http, job.env["GH_TOKEN"], "POST",
                     f"/repos/{cap_drill.UPSTREAM}/issues/{cap_drill.ISSUE}/comments",
                     {"body": f"Cap refusal test record ({data['result']}):\n\n"
                              f"```json\n{text}```\n"})  # fmt: skip
    return 0


STAGES: dict[str, Callable[[Job], int]] = {
    "guard": _guard,
    "prepare": _prepare,
    "drill-context": _drill_context,
    "secrets-present": _secrets_present,
    "load-images": _load_images,
    "precheck": _precheck,
    "disposable": _disposable,
    "mark": _mark,
    "through-ilmar": _through_ilmar,
    "cost": _cost,
    "finish": _finish,
    "post": _post,
}
WITHOUT_INPUTS = frozenset({"guard", "prepare", "load-images", "secrets-present"})


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    http: cap_drill.Http = cap_drill.urllib_http,
    run: cap_drill.Run = subprocess.run,
    get: Callable[[str, str], Any] = live_ci.github_get,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    classify: Callable[[str], str | None] = cap_drill.ilmar_classify,
) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("stage", choices=tuple(STAGES))
    parser.add_argument("path", nargs="?")
    parser.add_argument("--state", default=None)
    args = parser.parse_args(argv)
    env = dict(os.environ if environ is None else environ)
    state_path = Path(
        args.state or Path(env.get("RUNNER_TEMP", ".")) / "cap-refusal" / "state.json"
    )
    secrets = [env.get(name, "") for name in cap_drill.SECRET_ENVS]
    try:
        early = args.stage in WITHOUT_INPUTS
        inputs = {} if early else read_inputs(env)
        state = {} if early else cap_drill.load_state(state_path)
        job = Job(args.path, env, state_path, secrets, http, run, get, now, inputs, state, classify)
        return STAGES[args.stage](job)
    except (cap_drill.DrillError, RunError) as error:
        print(f"error: {cap_drill.redact(str(error), secrets, 600)}", file=sys.stderr)
        return 1
    except Exception as error:  # noqa: BLE001 - the process boundary: recorded, never silenced
        cap_drill.record_crash(state_path, args.stage, error, secrets)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

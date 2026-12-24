# Gate 1 evidence, part 2: the pinned-version evidence (#93)

Runbook step 4: the credential-free sealed-settings run (4.1), and the
pinned-version live run in which all live tests passed, with its recorded
stream fixture (4.2). That run's overall workflow conclusion is "failure",
because of its record-posting job alone (see below). Part 1 (`README.md` in
this folder) covers the supervised trial run. The last section records the cap
drill's billing read (runbook step 2), including a Console read at daily
resolution, which needs the maintainer's judgement.

All times are UTC. Two folders hold records copied unchanged from GitHub
Actions artifacts, each with a `SHA256SUMS` file:

| Folder | Artifact | Artifact digest (GitHub) | GitHub deletes it |
| --- | --- | --- | --- |
| `sealed-run-43648244399/` | `gateway-compat-records`, id 14134044493 | `sha256:4f3873de0ba31f242e19aaf5e03f5a7640c9b6b36dd771248a87d704429e16eb` | 2026-12-14 |
| `live-run-46280496480/` | `live-records`, id 15317997984 | `sha256:cb743381cfa46cb82c872a9bae09febcdfa51cc0f4bb64a53723e5d239c15877` | 2026-12-06 |

**Credentials.** Each live record was checked by the test harness against the
run's actual credential values before it was written: `write_report` in
`tests/live_harness.py` refuses a record containing either credential raw,
base64-encoded, base64-encoded as git Basic auth, or URL-encoded, or any of
three 20-character fragments of its secret part (the start, middle and end).
Other transformations are not detected.
The post job's own pattern scan did **not** cover every record: it stopped at
the unexpected file. Before commit, every file here was scanned again with
Ilmar's credential detector and an e-mail pattern, with no findings. A pattern
scan cannot prove that no credential is present.

## 4.1 Sealed settings (no credential)

*Gateway compatibility (manual, no secrets)*, run
[43648244399](https://github.com/Obtuse8053/Ilmar/actions/runs/43648244399),
2026-11-14, `main` at `71faf09`: **success**. It was reviewed and recorded as
verified on #93 on 2026-11-16
([comment](https://github.com/Obtuse8053/Ilmar/issues/93#issuecomment-6910463890)),
with the same artifact digest as above, so these are the reviewed records.
`sealed-run-43648244399/issue-90-pinned-sealed-run.json`: Claude Code 2.1.318,
`provenance: recorded`, outcome `provider_refused` ("Invalid API key"): the
pinned agent ran with its settings sealed, and an invalid key was refused by
the provider.

## 4.2 The pinned-version live run

Both runs: *Live tests (manual)* (`live.yml`), dispatched by `Obtuse8053`
on `main` with `claude_version = 2.1.318`. The protected `live` deployment of
each was approved by the separate reviewer account `peddling`.

### Run [46274410950](https://github.com/Obtuse8053/Ilmar/actions/runs/46274410950), `main` at `f07eb8c`: one test failed (test bug)

| Job | Result |
| --- | --- |
| Guard (no secrets) | success |
| Prepare the wheels and the agent image (no secrets) | success |
| Live tests | **failure**: #44, preflight and publish-and-merge passed; the crash drill failed |
| Post the records | skipped |

The crash drill expected attempt 2 to be published in the recovery pass, but
since #13 recovery schedules the retry after the backoff (default 300 s):
`RETRY_WAIT`, attempt 1, "interrupted while the agent ran". Ilmar behaved
correctly; the test was out of date. Fixed by #174 / #175.

### Run [46280496480](https://github.com/Obtuse8053/Ilmar/actions/runs/46280496480), `main` at `c5f2cae`: every test passed

| Job | Result | Time |
| --- | --- | --- |
| Guard (no secrets) | success | 15:48:51–15:48:58 |
| Prepare the wheels and the agent image (no secrets) | success | 15:49:02–15:49:56 |
| Live tests | **success** | 15:52:05–15:54:40 |
| Post the records on #44 and #11 | failure | 15:54:43–15:54:50 |

```
tests/integration/test_claude_code_live.py::test_claude_code_completes_a_tiny_task_using_only_allowed_hosts PASSED
tests/integration/test_live_end_to_end.py::test_preflight PASSED
tests/integration/test_live_end_to_end.py::test_a_task_is_published_verified_merged_and_completed PASSED
tests/integration/test_live_end_to_end.py::test_a_coordinator_killed_mid_agent_recovers_with_one_pull_request PASSED
All live tests passed.
```

`run-summary.json`: `outcome: passed`, commit `c5f2cae…`, workflow run
`46280496480`.

**The run's overall conclusion is "failure" only because of the post job:**
`error: unexpected file in the records: issue-13-stream-event-types.json`.
The posting script's allowlist did not know the fixture record (#177, fixed by
#178), so nothing was posted on #44 or #11. The `live` job itself succeeded.

### The recorded fixture

`live-run-46280496480/issue-13-stream-event-types.json` is the recorded stream
record: `provenance: recorded`, `claude_code_version: 2.1.318`, events
`system/init`, `assistant` ×3, `user`, `result/success`, none after the result.
It is committed unchanged as
`tests/fixtures/claude_code_streams/2.1.318-recorded.json` (#176, merged as
`d863b1d`; sha256
`9a9b8c9dfed271453a84db1c8686845599c2c1bdaf2f0f04fb16eefadd25372b`, the same as
here). `tests/unit/test_claude_code_stream.py` replays it through Ilmar's
stream validator.

### The GitHub token

The `live` environment's `ILMAR_LIVE_GITHUB_TOKEN` was replaced on 2026-11-29.
`live-run-46280496480/preflight.json` records what the harness **verified
automatically**: fine-grained, expiring 2026-12-06 14:59 UTC (within 7 days),
cannot see the outside repository, no Administration, Actions, Secrets or
Webhooks permission, can write contents, issues, labels, comments and pull
requests, and cannot write workflows. That it is limited to
**ilmar-disposable alone** is the operator's configuration, not something the
harness proves.

## Deviations, for the maintainer's acceptance

- **The live run's overall conclusion is "failure"** because of the post job
  alone (above). `ilmar gate record` checks only that `--live-test` is a GitHub
  Actions run URL (`RUN_URL` in `src/ilmar/domain/gates.py`); whether the run
  counts as passed is the maintainer's verification (ADR-0040). The
  alternative is a new paid run after #178.
- **The Anthropic key:** runbook 4.2 asks for the step 1 (`ilmar-test`) key.
  The `live` environment's `ANTHROPIC_API_KEY` was the key saved there on
  2026-11-07, kept by the maintainer's decision on 2026-11-29. **Its workspace
  and spending limit are not verified by any file here**; they are the
  maintainer's to state.
- **Order:** step 4.2 was done after the supervised trial run, not before it.

## Maintainer acceptance (to be completed by the maintainer)

Before `ilmar gate record`, the maintainer records here, or in a #93 comment
linked here:

- [ ] I accept live run 46280496480 as the passed pinned-version live run.
- [ ] The Anthropic key used: workspace `____`, monthly limit USD `____`.
- [ ] I accept the other deviations above and in part 1.

## The cap drill's billing (runbook step 2): Console read, needs the maintainer's judgement

The cap test that passed is the second, refusal-only drill
(`cap-drill-refusal.yml`, run 46191429190, 2026-11-28 21:24–21:27; result
`refusal-handled-by-ilmar`). Its allowance is USD 0.25, with USD 0.00
expected: it sends no paid request of its own. The provider's cost report
lags, so its record left the billing `pending` (`SETTLE_AFTER` = 24 hours in
`scripts/cap_drill_refusal.py`).

`cap-drill-reconcile.yml`'s `reconcile` mode accepts only runs of the first
drill's workflow (`cap-drill.yml`), so it cannot settle this record. The
documented "free read at least a day later" was done with the same
workflow's read-only `check` mode instead:
[run 46318059758](https://github.com/Obtuse8053/Ilmar/actions/runs/46318059758),
read at 2026-11-29 22:29:55, `paid_requests: 0`, posted on #93
([comment](https://github.com/Obtuse8053/Ilmar/issues/93#issuecomment-7263723098)).

| Figure | Value | Source |
| --- | --- | --- |
| Workspace `ilmar-cap-test`, month to date, read at the drill's precheck (2026-11-28 21:2x) | USD 0.0000 | the drill's record (`cap-refusal-record`, artifact 15282345399): `month_to_date_before_usd` |
| The same, as attested by the maintainer from the Console for that drill | USD 1.01 spent, limit USD 1.00 | the drill's record: `attestation.workspace_spent_cents` |
| Workspace `ilmar-cap-test`, month to date, 2026-11-29 22:29:55 | **USD 1.0079** | check run 46318059758 |
| Organization, month to date: 2026-11-28 12:16 → 2026-11-29 22:29:55 | USD 0.3258 → USD 1.3337 (+1.0079) | check runs 46143765389 and 46318059758 |
| The cap-test key, 2026-11-29 22:29 | still refused: "You have reached your specified workspace API usage limits" | check run 46318059758 |

**Two readings:**

1. **No spend by the refusal drill: the more credible reading, but an
   inference.** The USD 1.0079 would be the first drill's spend (run
   46153946879, which used up the workspace's USD 1.00 limit earlier on
   2026-11-28), now visible in the lagging report. It is consistent with the
   USD 1.01 the maintainer attested **before** the refusal drill, and the
   refusal drill's requests were refused by the provider. This is strong
   circumstantial evidence, not accounting evidence attributing the spend.
2. **A mechanical `overshoot`: a stale baseline, not proof of overspend.**
   Applied as written, the drill's rule compares the report now with its own
   precheck reading (USD 0.0000): 1.0079 > 0.25, which it would classify as
   `overshoot`. That baseline was read while the report still lagged behind
   the first drill's spend. The calculation does not show that the refusal
   drill exceeded its allowance.

These files cannot split the USD 1.0079 between the two drills: both ran on
2026-11-28, and the cost report's figures here are month-to-date totals.

### The Console read, 2026-12-24

On 2026-12-24 at about 06:30 UTC, Claude Code read the Console's Cost page
(Spending & usage → Cost, range "Last 30 days", grouped by workspace) in a
browser where the maintainer had signed in; the maintainer set the grouping.
The page said it was updated 2026-12-24 05:56 UTC. The page shows **daily**
totals in UTC, rounded to USD 0.01; it has no finer time resolution.

| Day (UTC) | `ilmar-cap-test` | `ilmar-live` | `Strato VPS - Ilmar` | Total |
| --- | --- | --- | --- | --- |
| 2026-11-28 | **USD 1.01** | USD 0 | USD 0 | USD 1.01 |
| 2026-11-29 | **USD 0** | USD 0.24 | USD 0.23 | USD 0.47 |
| Every other day from 2026-11-24 to 2026-12-24 | USD 0 | USD 0 | USD 0 | USD 0 |

By model, 2026-11-28 was entirely Haiku 4.5 and 2026-11-29 entirely Opus 5.5.

What this shows:

- All of `ilmar-cap-test`'s spend in the period is the USD 1.01 on
  2026-11-28. That equals the USD 1.01 the maintainer attested for the first
  drill **before** the refusal drill began, and the USD 1.0079 month-to-date
  figure from check run 46318059758.
- `ilmar-cap-test` has no spend on any later day. The USD 0.47 on 2026-11-29
  belongs to the other two workspaces.
- So the refusal drill spent nothing, **to within the Console's daily
  resolution and its USD 0.01 display rounding**. This settles reading 1
  above and rules out a real overshoot; reading 2 is only the stale-baseline
  arithmetic.

What it does not show: the Console cannot split 2026-11-28 into the hours
before and after 21:24 UTC. The conclusion rests on the day total matching
the pre-drill attestation, not on an hourly read.

**Billing, for the maintainer, one of:**

- [ ] **Checked at daily resolution:** I accept the Console read above (no `ilmar-cap-test` spend beyond the pre-drill USD 1.01; daily resolution, not hourly) as settling the refusal drill's billing.
- [ ] **Accepted as a deviation, not verified:** I do not accept the daily read as settling it; the gap is accepted as a deviation. This must not be described as verified billing compliance.

Tooling follow-up: `reconcile` mode cannot settle a refusal drill, and the
drills take their cost baseline from the lagging report at the precheck
(#182).

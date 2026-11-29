# Gate 1 evidence, part 2: the pinned-version evidence (#93)

Runbook step 4: the credential-free sealed-settings run (4.1), and the
pinned-version live run in which all live tests passed, with its recorded
stream fixture (4.2). That run's overall workflow conclusion is "failure",
because of its record-posting job alone (see below). Part 1 (`README.md` in this folder) covers the supervised trial run.
**Still pending:** the cap drill's billing reconciliation (runbook step 2; see
the last section).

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

## Still pending: the cap drill's billing (runbook step 2)

The cap drill passed on 2026-11-28 (run 46191429190; on #93 and in
`docs/STATUS.md`). Its billing reconciliation needs a read-only check after
2026-11-29 21:26 UTC (`cap-drill-reconcile.yml`, mode `reconcile`). Its result
is to be added here before the gate is recorded: the cost report's figure, and
whether spending stayed within that drill's allowance of USD 0.25 (USD 0.00
expected: the drill sends no paid request on purpose). The provider's cost
report lags, so a read sooner than 24 hours after the drill's precheck is
always `pending` (`SETTLE_AFTER` in `scripts/cap_drill_refusal.py`); the drill
ran on 2026-11-28 from 21:24 to 21:27.

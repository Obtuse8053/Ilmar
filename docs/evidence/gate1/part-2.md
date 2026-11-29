# Gate 1 evidence, part 2: the pinned-version evidence (#93)

Runbook step 4: the credential-free sealed-settings run (4.1), and the passed
live run on the pinned Claude Code version with its recorded stream fixture
(4.2). Part 1 (`README.md` in this folder) covers the supervised trial run.
**Still pending:** the cap drill's billing reconciliation (runbook step 2; see
the last section).

All times are UTC. The files in `live-run-46280496480/` are copied unchanged
from that run's `live-records` artifact (which GitHub deletes on 2026-12-06);
`SHA256SUMS` lists their digests. They hold no credentials: the workflow scans
every record for credential shapes, and they were scanned again before commit.

## 4.1 Sealed settings (no credential)

*Gateway compatibility (manual, no secrets)*, run
[43648244399](https://github.com/Obtuse8053/Ilmar/actions/runs/43648244399),
2026-11-14, `main` at `71faf09`: **success**. Its
`issue-90-pinned-sealed-run.json` was reviewed and recorded as verified on #93
on 2026-11-16.

## 4.2 The pinned-version live run

Both runs: *Live tests (manual)* (`live.yml`), dispatched by `Obtuse8053`
on `main` with `claude_version = 2.1.318`. The protected `live` deployment of
each was approved by the separate reviewer account `peddling`.

### Run 46274410950, `main` at `f07eb8c`: one test failed (test bug)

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
`tests/fixtures/claude_code_streams/2.1.318-recorded.json` (#176; sha256
`9a9b8c9dfed271453a84db1c8686845599c2c1bdaf2f0f04fb16eefadd25372b`, the same as
here). `tests/unit/test_claude_code_stream.py` replays it through Ilmar's
stream validator.

## Deviations, for the maintainer's acceptance

- **The live run's overall conclusion is "failure"** because of the post job
  alone (above). Using run 46280496480 as `--live-test` needs your explicit
  acceptance; the alternative is a new paid run after #178.
- **The Anthropic key:** runbook 4.2 asks for the step 1 (`ilmar-test`) key.
  The `live` environment's `ANTHROPIC_API_KEY` was the key saved there on
  2026-11-07, kept by the maintainer's decision on 2026-11-29. The GitHub
  token was replaced the same day (fine-grained, ilmar-disposable only,
  expiring within 7 days; the preflight test checked it).
- **Order:** step 4.2 was done after the supervised trial run, not before it.

## Still pending: the cap drill's billing (runbook step 2)

The cap drill passed on 2026-11-28 (run 46191429190; on #93 and in
`docs/STATUS.md`). Its billing reconciliation needs a read-only check after
2026-11-29 21:26 UTC (`cap-drill-reconcile.yml`, mode `reconcile`). Its result
is to be added here before the gate is recorded.

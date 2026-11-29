# Gate 1 evidence: the supervised trial run (#93)

Collected on 2026-11-29 for Gate 1 (#93), following
`docs/operations/gate1-runbook.md` steps 3.4 to 8. **This PR records evidence;
it is not the gate.** The gate is recorded only by `ilmar gate record`, after a
person has verified every #93 criterion by hand at this PR's merge commit
(ADR-0040).

No credential appears in any file here. They were scanned for the token and
key shapes Ilmar knows before commit. The command outputs are verbatim, except
that trailing spaces at line ends were removed.

## Setup

| | |
| --- | --- |
| Host | Ubuntu 26.04.1 LTS, user `ilmar` (uid 1000), rootless Podman 5.7.0 (`pasta`, `overlay`, `runc`) |
| Python | 3.14.4; Ilmar installed with `uv venv` + `uv pip install -e .` (instead of `python3 -m venv` + `pip`) |
| Ilmar | `main` at `bc96260` for trials #1–#5; `bbe5b1d` (after #172, ADR-0047) for trial #6 |
| Agent | Claude Code 2.1.318, image `localhost/ilmar-claude-code:2.1.318`, built by `scripts/live_setup.py` |
| Target | `Obtuse8053/ilmar-disposable`, immutable ID `1449724127`, seeded with `deploy/gate1/disposable/` at `cd6a721` |
| Anthropic | dedicated workspace `ilmar-test`, USD 10 monthly limit, one key (operator's attestation) |
| GitHub token | fine-grained, ilmar-disposable only: contents, issues and pull requests read/write; no workflow permission |
| Operator | `obtuse8053` (`--as`; actor labels must be lower-case) |
| Config | `deploy/gate1/ilmar.gate1.toml`, with the changes in `config-diff.txt` |

### Configuration changes (`config-diff.txt`)

- `repository_id = 1449724127` (runbook step 5).
- `daily_usd` 5 → 10 → 12 and `monthly_usd` 10 → 12, by the maintainer's
  decision during the run. With a USD 2 reservation per attempt, USD 5 a day
  allowed only two attempts, so the third task and the drills could not run
  the same day. `provider_cap_attested_usd` stayed 10: the workspace's real
  limit remained the hard cap.

## Files

| File | What it is |
| --- | --- |
| `gate-show.txt` | `ilmar gate show`: trials #1–#6, all revoked; no gate records |
| `budget.txt` | `ilmar budget` at collection |
| `events.txt` | `ilmar events --format text`: the full event log (301 events) |
| `events-verify.txt` | `ilmar events verify`: 0 integrity failures, result ok |
| `disposable-prs.tsv` | every PR on ilmar-disposable, with state and merge time |
| `disposable-issues.tsv` | every issue on ilmar-disposable, with labels |
| `gate1-repo-check.json` | the last fresh-mirror repository check (exit 0, `"passed": true`) |
| `config-diff.txt` | the configuration used, against the shipped file |
| `terminal-trial6.txt` | trial #6's terminal output, verbatim (drills 7b and 7c on `bbe5b1d`) |

## Trials

| Trial | Terms | How it ended |
| --- | --- | --- |
| #1 | 3 executions, USD 5, 8 h | Two executions (#18, #19); then `budget-daily`. Revoked 08:41 with no loop running |
| #2 | 1 execution, USD 6, 8 h | One execution (#20); loop **exit 3**, "the trial's 1 execution(s) are used up". Revoked 08:57 |
| #3 | 1 execution, USD 4, 8 h | Kill-switch drill (7a) on #24. Revoked 09:01 |
| #4 | 2 executions, USD 4, 8 h | #24's retry; then `budget-daily` at 10 of 10. Revoked 09:28 |
| #5 | 1 execution, USD 2, 8 h | Drill 7b passed; drill 7c **failed** (#168). Revoked 09:56 after the loop stopped |
| #6 | 1 execution, USD 2, 8 h | On `bbe5b1d`: drills 7b and 7c passed. Revoked by request at 13:09:26 |

Every trial: repository `1449724127`, agent 2.1.318, purpose #93, by
`obtuse8053`.

## Executions and change requests

| Issue | Execution | Trial | Result | PR |
| --- | --- | --- | --- | --- |
| #18 Add subtract(a, b) | `x2cf8c92b01e4` | #1 | succeeded | #21, open |
| #19 divide refuses zero | `x9b77d1969b59` | #1 | succeeded | #22, open |
| #20 Document calc.py | `x542a345c5c33` | #2 | succeeded | #23, open |
| #24 Add multiply(a, b) | `xb56928059581` | #3, #4 | killed (7a), then retried | #25, open |

**Nothing was merged by Ilmar.** The only merged PR on ilmar-disposable, #13
(2026-11-08), predates every trial: it comes from the earlier live tests, and
its title carries that run's tag (`11080907-f6429f`). The maintainer should
confirm how it was merged when reviewing this evidence.

Each execution ran in the pinned sandbox, was verified by the configured
tests, was published as a PR, and released its workspace and containers
(`events.txt`). No container was left behind.

## Drills (runbook step 8)

Terminal lines are quoted as they were captured from the operator's terminal
(`tmux capture-pane`).

### 7a. Kill switch ✅ (trial #3, `bc96260`)

`touch /var/tmp/ilmar-gate1-KILL` at 08:58:01, three seconds after the agent's
container started:

```
==== DRILL 7a LOOP ====
2026-11-29T08:57:43Z
xb56928059581: waiting retry not before 2026-11-29T09:00:05.077574+00:00; admission: suspended [kill-switch] new work is suspended (kill-switch)
loop stopped: a pass exited 78
exit 78
2026-11-29T08:58:05Z
```

`ilmar budget`: `suspended: kill-switch since 2026-11-29T08:58:04.407308+00:00
(the kill-switch file exists)`, exit 78. Event 215:
`running_agent → retry_wait reason=suspension-interrupted`.

The kill-switch code did not change in #172, so this drill was not repeated on
`bbe5b1d`.

### 7b. Configuration change ✅ (trial #6, `bbe5b1d`)

A comment line appended at 13:07:00 while the loop waited
(`terminal-trial6.txt`):

```
no eligible task
loop stopped: the configuration changed, vanished or cannot be read since the loop started (sha256:2503cc83…); restart the loop to apply a change
exit 3
```

It also passed on `bc96260` (trial #5, 09:35:05). The line was removed
afterwards; the configuration is mode 600.

### 7c. Revocation of a running loop ✅ (trial #6, `bbe5b1d`)

On `bc96260`, `ilmar gate end-trial` was refused while the loop held the
instance lock (#168). ADR-0047 (#171) and its implementation (#172) fixed that.
On `bbe5b1d`, from a second shell at 13:09:23:

```
requested (q-bb0b458eeae7606a66485b6570275071): revoke trial #6. A loop is running; it applies the request at its next check (after the current pass, or within seconds while it waits) and then stops with exit 3
```

The loop (`terminal-trial6.txt`):

```
operator request: end-trial by obtuse8053 (q-bb0b458eeae7606a66485b6570275071): applied (trial #6)
loop stopped: no trial authorization in force: trial 6 was revoked (ilmar gate trial)
exit 3
```

Event 301: `instance.trial_revoked`, actor `human/obtuse8053`, data
`{"record_seq": 6, "request": "q-bb0b458e…"}`.

### The trial's own end ✅

Trial #2 (`x542a345c5c33`, PR #23): `loop stopped: the trial's 1 execution(s)
are used up`, exit 3.

## Findings during the run

| Issue | What | Status |
| --- | --- | --- |
| #167 | The runbook's drills need more loop starts than the fixed 6 per hour | open; a wait was needed |
| #168 | `gate end-trial` and `suspend` could not reach a running loop | fixed by #171 and #172 |
| #169 | A retry after the kill switch counts against `max_executions` | open; worked around with trial #4 |
| #170 | `ilmar gate show` crashes before the store exists | open |

Operator-side issues, not Ilmar's: the first GitHub token had "public
repositories" access (the loop stopped, exit 3, nothing claimed); one tmux
binary on the host was broken (`/usr/bin/tmux` was used); and the
configuration file was first group-writable, which Ilmar refused.

## Not covered by this PR: verify by hand before `ilmar gate record`

- **Cap drill (runbook step 2):** passed 2026-11-28, run 46191429190, recorded
  on #93 and in `docs/STATUS.md`. Its billing is settled by a free read after
  2026-11-29 21:26 UTC.
- **Pinned-version live test and recorded fixture (runbook step 4.2): not
  done.** `tests/fixtures/claude_code_streams/` holds only
  `2.1.302-synthetic.json`, and the last successful `live.yml` run
  (42465684121, 2026-11-08) predates pinning 2.1.318. `ilmar gate record`
  needs both `--live-test` and `--fixture`.
- **Sealed settings (runbook step 4.1)**, `test_claude_code_pinned.py`, the
  real-Podman SIGKILL test (#90), #110 and the #111 conditions: the
  maintainer's review, as #93 lists.
- **The operator's own review of ilmar-disposable**, including issue and PR
  comments. The repository check cannot prove the absence of secrets.

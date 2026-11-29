# Gate 1 evidence, part 1: the supervised trial run (#93)

Collected on 2026-11-29 for Gate 1 (#93), following
`docs/operations/gate1-runbook.md` steps 3.4 to 8. **This is partial
evidence.** The records of runbook steps 2 and 4 are not here (see the last
section), and step 4.2 has not been done yet. A follow-up evidence PR must add
them before the gate can be recorded.

**This PR records evidence; it is not the gate.** The gate is recorded only by
`ilmar gate record`, after a person has verified every #93 criterion by hand at
the merge commit of the complete evidence (ADR-0040).

All times are UTC. No credentials were detected: every file was scanned before
commit with Ilmar's credential detector (`looks_like_a_credential`) and an
e-mail address pattern. A pattern scan cannot prove that no credential is
present. Command outputs are verbatim, except that trailing spaces at line
ends were removed and the notes in the terminal files say what else was left
out.

## Setup

| | |
| --- | --- |
| Host | Ubuntu 26.04.1 LTS, user `ilmar` (uid 1000), rootless Podman 5.7.0 (`pasta`, `overlay`, `runc`) |
| Python | 3.14.4; Ilmar installed with `uv venv` + `uv pip install -e .` (instead of `python3 -m venv` + `pip`) |
| Ilmar | `main` at `bc96260` for trials #1–#5; `bbe5b1d` (after #172, ADR-0047) for trial #6 |
| Agent | Claude Code 2.1.318, image `localhost/ilmar-claude-code:2.1.318`, built by `scripts/live_setup.py` |
| Target | `Obtuse8053/ilmar-disposable`, immutable ID `1449724127`, seeded with `deploy/gate1/disposable/` at `cd6a721` |
| Anthropic | dedicated workspace `ilmar-test` with a USD 10 monthly limit and one key, as the operator attested; not verifiable from these files |
| GitHub token | fine-grained, ilmar-disposable only: contents, issues and pull requests read/write; no workflow permission |
| Operator | `obtuse8053` (`--as`; actor labels must be lower-case) |
| Config | `deploy/gate1/ilmar.gate1.toml`, with the changes in `config-diff.txt` |

### Configuration timeline

`config-diff.txt` shows only the final state. The steps below, and their
approximate times, come from the operator's session log; the diff does not
establish them.

| When | Change | Why |
| --- | --- | --- |
| 08:06 | copied; `repository_id = 1449724127` | runbook step 5 |
| about 08:41, after trial #1 was revoked, before trial #2 | `daily_usd` 5 → 10 | with USD 2 reserved per attempt, USD 5 a day allowed two attempts only |
| about 09:32, before trial #5 | `daily_usd` 10 → 12, `monthly_usd` 10 → 12 | the month's USD 10 of reservations was used, so a waiting loop stopped at once (`budget-daily`) |

These are **Ilmar's accounting reservations** (USD 2 per attempt, charged when
an attempt starts), not provider spend. `provider_cap_attested_usd` stayed 10,
the operator-attested limit of the `ilmar-test` workspace. The provider's
actual charges for these runs are not part of this evidence.

## Files

| File | What it is |
| --- | --- |
| `gate-show.txt` | `ilmar gate show`: trials #1–#6, all revoked; no gate records |
| `budget.txt` | `ilmar budget` at collection |
| `events.txt` | `ilmar events --format text`: the full event log (301 events) |
| `events-key.json` | the 29 trial, suspension and resume events, and event 215, as stored JSON (actor and data included) |
| `events-verify.txt` | `ilmar events verify` with its command, time and **exit 0** |
| `terminal-trials1-5.txt` | the loop's terminal output for trials #1–#5, verbatim, with the one gap stated |
| `terminal-trial6.txt` | trial #6's terminal output (drills 8.3 and 8.2 on `bbe5b1d`) |
| `operator-actions-trial6.txt` | the second shell's commands that triggered those two drills |
| `podman-inventory.txt` | `podman ps -a` and `podman network ls` as `ilmar` after the run |
| `disposable-prs.tsv` | every PR on ilmar-disposable, with state and merge time |
| `disposable-issues.tsv` | every issue on ilmar-disposable, with labels |
| `gate1-repo-check.json`, `gate1-repo-check.log` | a fresh-mirror repository check after the run, with its commands, times and exit codes (0 and 0) |
| `config-diff.txt` | the configuration used, against the shipped file |

## Trials

| Trial | Terms | How it ended |
| --- | --- | --- |
| #1 | 3 executions, USD 5, 8 h | Two executions (#18, #19); then the `budget-daily` suspension (event 121; `ilmar budget` exit 78; the loop's own exit code was lost with the first shell). Revoked 08:41:09 with no loop running |
| #2 | 1 execution, USD 6, 8 h | One execution (#20); loop **exit 3**, "the trial's 1 execution(s) are used up". Revoked 08:57:24 |
| #3 | 1 execution, USD 4, 8 h | Kill-switch drill (8.1) on #24. Revoked 09:01:02 |
| #4 | 2 executions, USD 4, 8 h | #24's retry; then `budget-daily` (exit 78). Revoked 09:28:09 |
| #5 | 1 execution, USD 2, 8 h | 8.3 passed; 8.2 **failed** (#168). Revoked 09:56:01, after the loop had stopped |
| #6 | 1 execution, USD 2, 8 h | On `bbe5b1d`: 8.3 and 8.2 passed. Revoked by request at 13:09:26 |

Every trial: repository `1449724127`, agent 2.1.318, purpose #93, authorized
and revoked by `obtuse8053` (`events-key.json`).

## Executions and change requests

| Issue | Execution | Trial | Result | PR |
| --- | --- | --- | --- | --- |
| #18 Add subtract(a, b) | `x2cf8c92b01e4` | #1 | succeeded | #21, open |
| #19 divide refuses zero | `x9b77d1969b59` | #1 | succeeded | #22, open |
| #20 Document calc.py | `x542a345c5c33` | #2 | succeeded | #23, open |
| #24 Add multiply(a, b) | `xb56928059581` | #3, #4 | interrupted by the kill switch; the retry succeeded | #25, open |

**No PR opened during the Gate 1 trials was merged:** #21, #22, #23 and #25
are all open (`disposable-prs.tsv`). The only merged PR on ilmar-disposable,
#13, was merged on 2026-11-08, before any trial existed. It comes from the
earlier live tests (its title carries that run's tag, `11080907-f6429f`). Who
or what merged it is **not established by these files**; the maintainer should
confirm it.

All four executions ran in the pinned sandbox, and each ultimately passed
verification by the configured tests and produced its PR. #24's first attempt
was interrupted by the kill switch before verification and publication; its
retry did both. Every attempt released the workspaces and containers its
journal recorded (`events.txt`). After the run, `podman ps -a` showed no
container and only the default network (`podman-inventory.txt`).

### Repository checks before the trials

The runbook asks for a fresh-mirror repository check before every trial. They
were run, each exiting 0 with `"passed": true`, at:
- 08:01 (before seeding);
- 08:05 (after seeding);
- 08:16 (before trial #1);
- 12:47 (after updating to `bbe5b1d`, before trial #6);
- 14:15 (after the run: `gate1-repo-check.log`).

**None was run right before trials #2–#5.** Between 08:16 and 12:47, the
repository changed only through Ilmar's own PR branches and the issues #18–#20
and #24 (`disposable-prs.tsv`, `disposable-issues.tsv`). Only the last check's
records are kept here; the earlier ones are in the operator's session log.

## Drills (runbook step 8)

Numbered as in the runbook: 8.1 kill switch, 8.2 revocation, 8.3
configuration change.

### 8.1 Kill switch ✅ (trial #3, `bc96260`)

`touch /var/tmp/ilmar-gate1-KILL` at 08:58:01, during the agent run: it
started at 08:57:59.18 (event 208) and ended at 08:58:04.30 (event 209). The
watcher had triggered on the run's egress sidecar, seen at 08:57:58.

```
xb56928059581: waiting retry not before 2026-11-29T09:00:05.077574+00:00; admission: suspended [kill-switch] new work is suspended (kill-switch)
loop stopped: a pass exited 78
exit 78
```

`ilmar budget` then: `suspended: kill-switch … (the kill-switch file exists)`,
exit 78. Event 214: `instance.suspended`, reason `kill-switch`. Event 215:
`running_agent → retry_wait`, reason `suspension-interrupted`
(`terminal-trials1-5.txt`, `events-key.json`).

### 8.2 Revocation of a running loop ✅ (trial #6, `bbe5b1d`)

On `bc96260` (trial #5), `ilmar gate end-trial` and `ilmar suspend` were both
refused while the loop held the instance lock, and only the kill switch
stopped it (#168, `terminal-trials1-5.txt`). ADR-0047 (#171) and its
implementation (#172) fixed that. On `bbe5b1d`, from a second shell at
13:09:23 (`operator-actions-trial6.txt`):

```
requested (q-bb0b458eeae7606a66485b6570275071): revoke trial #6. A loop is running; …
end-trial exit 0
```

The loop (`terminal-trial6.txt`):

```
operator request: end-trial by obtuse8053 (q-bb0b458eeae7606a66485b6570275071): applied (trial #6)
loop stopped: no trial authorization in force: trial 6 was revoked (ilmar gate trial)
exit 3
```

Event 301 (`events-key.json`): `instance.trial_revoked`, actor
`{"kind": "human", "ref": "obtuse8053"}`, data
`{"record_seq": 6, "request": "q-bb0b458eeae7606a66485b6570275071"}`.

### 8.3 Configuration change ✅ (trial #5 on `bc96260`, trial #6 on `bbe5b1d`)

A comment line was appended while the loop waited, at 09:33:16 and at 13:07:00
(`terminal-trials1-5.txt`, `operator-actions-trial6.txt`). Both times:

```
loop stopped: the configuration changed, vanished or cannot be read since the loop started (sha256:…); restart the loop to apply a change
exit 3
```

The line was removed each time. The configuration file is mode 600.

### The trial's own end ✅ (trial #2, `bc96260`)

`loop stopped: the trial's 1 execution(s) are used up`, exit 3
(`terminal-trials1-5.txt`).

### Two Ilmar versions: a decision for the maintainer

The executions and drill 8.1 ran on `bc96260`; drill 8.2 ran on `bbe5b1d`;
8.3 ran on both. #172 did not change the kill switch or the execution path
(it changed `cli_gate.py`, `cli_suspend.py`, the loop's wait and checks, the
cancel inbox's shared routines and the event types). Whether evidence from both
commits is acceptable for Gate 1, or 8.1 and an execution should be repeated
on one commit, is **the maintainer's explicit decision**. A repeat needs one
trusted task and one USD 2 reservation.

### Runbook deviations, for the maintainer's acceptance

- The supervised run is split across six trials, with smaller execution caps
  than the runbook's single trial (3 executions, USD 5, 8 h).
- `daily_usd` and `monthly_usd` were raised (configuration timeline).
- Runbook step 4.2 (the pinned-version live test and recorded fixture) was not
  done before the supervised run, contrary to the runbook's order.
- No fresh repository check was run right before trials #2–#5.
- Evidence spans two Ilmar commits (`bc96260`, `bbe5b1d`).
- Ilmar was installed with `uv` instead of `python3 -m venv` and `pip`.

## Findings during the run

| Issue | What | Status |
| --- | --- | --- |
| #167 | The runbook's drills need more loop starts than the fixed 6 per hour | open; a wait was needed |
| #168 | `gate end-trial` and `suspend` could not reach a running loop | fixed by #171 and #172 |
| #169 | A retry after the kill switch counts against `max_executions` | open; worked around with trial #4 |
| #170 | `ilmar gate show` crashes before the store exists | open |

Operator-side issues, not Ilmar's:
- The first GitHub token had "public repositories" access: the loop stopped
  with exit 3 and claimed nothing.
- One tmux binary on the host was broken, so `/usr/bin/tmux` was used.
- The configuration file was first group-writable, which Ilmar refused.

## Not in this PR: needed before `ilmar gate record`

- **Runbook step 2, the cap drill:** passed 2026-11-28, run 46191429190,
  recorded on #93 and in `docs/STATUS.md`. Its billing reconciliation is
  **still pending**: it needs a read-only check after 2026-11-29 21:26.
- **Runbook step 4.1, sealed settings:** verified on #93 on 2026-11-16 (run
  43648244399).
- **Runbook step 4.2, the pinned-version live test and recorded fixture: not
  done.** `tests/fixtures/claude_code_streams/` holds only
  `2.1.302-synthetic.json`, and the last successful `live.yml` run
  (42465684121, 2026-11-08) predates pinning 2.1.318. `ilmar gate record`
  needs both `--live-test` and `--fixture`.
- `test_claude_code_pinned.py`, the real-Podman SIGKILL test (#90), #110 and
  the #111 conditions: the maintainer's review, as #93 lists.
- **The operator's own review of ilmar-disposable**, including issue and PR
  comments. The repository check cannot prove the absence of secrets.

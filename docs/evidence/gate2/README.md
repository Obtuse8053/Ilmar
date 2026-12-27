# Gate 2 evidence: the rehearsals (#96)

Collected on 2026-12-27. **This PR records evidence; it is not the gate.** The gate is recorded only by `ilmar gate record`, after a person has checked every criterion by hand at the merge commit of the evidence (ADR-0040). Read **Gaps and deviations** before deciding.

All times are UTC. The record files were scanned with Ilmar's credential detector (`looks_like_a_credential`) and an e-mail address pattern, with no findings. A pattern scan cannot prove that no credential is present. Command outputs are verbatim, except that trailing spaces at line ends were removed and Podman's event lines were left out of the journal.

## The maintainer's decision

On 2026-12-27, after being told of gaps 1 to 3 below (no live restart loop, commands typed by Claude, unrehearsed changes on `main`), the maintainer asked Claude in chat to approve Gate 2. Claude runs `ilmar gate record` in the maintainer's name after this is merged. So the record does not show that a person checked each criterion by hand (ADR-0040); it shows this instruction.

## Setup

| | |
| --- | --- |
| Host | Ubuntu 26.04.1 LTS, rootless Podman 5.7.0, Python 3.14.4 |
| Agent | Claude Code 2.1.318, `claude-opus-5-5`, through the model gateway only |
| Target | `Obtuse8053/ilmar-disposable`, ID 1449724127 |
| Supervisor | systemd user unit, `unit.txt` |
| Configuration | `config-rehearsal2.toml`, `config-rehearsal3-4.toml`, `prices.json`; one state store for all |

| Rehearsal | Authorization | Ilmar | In force |
| --- | --- | --- | --- |
| 1 | [comment](https://github.com/Obtuse8053/Ilmar/issues/96#issuecomment-8077847539) | 7975029 | 25 Dec 22:24. Three attempts failed before any model request (gateway files unreadable in the container); replaced |
| 2 | [comment](https://github.com/Obtuse8053/Ilmar/issues/96#issuecomment-8078137930) | 7975029 | 25 Dec 22:39 to 26 Dec 22:39 (expired) |
| 3 | [comment](https://github.com/Obtuse8053/Ilmar/issues/96#issuecomment-8116895458) | dec63b9 | 27 Dec 09:29 to 11:53 |
| 4 | [comment](https://github.com/Obtuse8053/Ilmar/issues/96#issuecomment-8119093076) | dec63b9 | 27 Dec 11:53 to 12:14 |

## What was observed, live

| What | When | Record |
| --- | --- | --- |
| Unattended work: issues 38 to 40 became pull requests 41 to 43 | 25 Dec 22:39 to 22:44 | `events.txt`, `disposable-prs.tsv` |
| Crash (SIGKILL, on purpose, with no attempt in flight), restarted by systemd 2 minutes later | 25 Dec 22:47:47, 22:49:47 | `journal.txt` |
| Kill switch: stopped with exit 78. **No suspension was recorded** (defect #209). Ran again after 7 minutes | 26 Dec 06:42:04, 06:49:43 | `journal.txt` |
| Ran until its authorization expired, then exit 3, not restarted | 26 Dec 22:41:09 | `journal.txt` |
| Outage, imitated by disconnecting the gateway's outside network for two attempts of issue 44: retry after backoff, then `provider-unavailable`; after resume, pull request 45 | 27 Dec 09:29 to 09:43 | `journal.txt`, `events-instance.jsonl` |
| Workspace limit lowered below the spend: issue 46 refused on its first request (429, usage limit), `provider-cap`, no retry; after restoring and resume, pull request 48 | 27 Dec 09:51, 11:07 | `journal.txt`, `events.txt` |
| Kill switch: `kill-switch` suspension recorded and Ilmar stopped; resume refused while the file existed. The stop message named the trial's spending cap, which was used up, so running again could not be shown | 27 Dec 11:09:45 | `journal.txt` |
| Kill switch, repeated with nothing to spend: stopped within 1 second with the kill switch as reason (exit 78); resume refused with the file present; after removal, resumed and ran three passes over 4 minutes until stopped | 27 Dec 11:54 to 12:14 | `journal.txt`, `events-instance.jsonl` |

Nothing was merged: every pull request Ilmar opened is still open.

## The acceptance criteria

Those of #96 and of `docs/gate2-plan.md`.

| # | Criterion | Evidence | Verdict proposed |
| --- | --- | --- | --- |
| 1 | Gate 1 recorded | #93; `gate-show.txt` | Met |
| 2 | Gateway route on real Podman; model key absent from the sandbox; every request admitted against a reservation; uncertain charge stops forwarding and suspends | CI's `Podman sandbox` jobs, where a skip fails ([run at dec63b9](https://github.com/Obtuse8053/Ilmar/actions/runs/51932272249)), include `test_the_real_key_is_in_neither_container_nor_the_sandbox`. Every live request went through the gateway (`events-spend.jsonl`). The uncertain-charge path is covered by tests only; it did not occur live | Met, with the last part by tests |
| 3 | Charges within `[budget]`; the workspace cap observed refusing | `budget.txt`, `events-spend.jsonl` (no overrun); the refusal above | Met; Console figures as stated by the maintainer (6 below) |
| 4 | Crash restarted under backoff; restart loop suspends; exits 3 and 78 never restarted; `RestartUSecNext` recorded | Crash and exits: `journal.txt`. Restart loop: tests only (`test_a_restart_loop_suspends_before_any_work`); live, the start pause held a resume back. `unit.txt` has `RestartUSecNext`, read after the runs, not at the crash | Partly: no live restart loop |
| 5 | Credentials from systemd encrypted credentials; never in a unit, argument, log or repository; fails closed when missing | `unit.txt` (`LoadCredentialEncrypted`); the scan above; `tests/unit/test_systemd_credentials.py` | Met |
| 6 | Fake-provider soak of at least 200 lifetimes over several seeds with pass time flat; live unattended run with a restart, a kill switch and an outage; nothing merged | `soak.txt`; the table above | Met after the fix in #229, see below |
| 7 | Every PR left for a person; every resume a person's command, with its event | `disposable-prs.tsv`, `events-instance.jsonl` | See deviation 1 |

## Gaps and deviations

1. **Claude typed some of the commands.** The maintainer ran `begin` for rehearsals 2 and 3 and the first `resume` of rehearsal 3, then told Claude in chat to run the rest: two `resume`s and, for rehearsal 4, `begin`, the kill switch, both `resume`s and `end-trial`. The events record `obtuse8053` as the actor. Authorization 3 says the maintainer resumes.
2. **The soak failed on `main` when this evidence was collected.** At 2d37614 all four variants decoded more events per check as history grew (317 against a limit of 60). The cause was #228; #229 fixes it. CI's short soak had not caught it.
3. **The rehearsed version is older than `main`.** After dec63b9 came the effort setting (#219), the agent instructions (#221), the input estimate from the last bill (#223, which changes gateway admission), the retry label (#225) and its fix (#229). No rehearsal exercised them.
4. **The outage was imitated,** at the gateway's network, not at the provider.
5. **The refused request is charged in Ilmar's accounting** (USD 1.247568, `events-spend.jsonl`), as a conservative settlement. Whether the provider billed anything is not in these files.
6. **Workspace limit figures are the maintainer's statement,** not a file: USD 2.01 spent this month before rehearsal 3, the monthly limit lowered to USD 1 for the check, then restored to USD 10.
7. **A planned wait was skipped** in the limit check, at the maintainer's request. The refusal still came on the first request.
8. **Rehearsal 3's spending cap was too small** for its kill switch check (Claude's planning error). Rehearsal 4 repeats it.

## Files

| File | What it is |
| --- | --- |
| `events.txt` | `ilmar events --format text`: the whole log |
| `events-instance.jsonl` | the trial, suspension and resume events as stored |
| `events-spend.jsonl` | each attempt's model spend |
| `events-verify.txt` | `ilmar events verify`, exit 0 |
| `journal.txt` | the unit's journal, without Podman's lines |
| `unit.txt` | the installed unit and its restart properties |
| `gate-show.txt`, `budget.txt` | `ilmar gate show`, `ilmar budget` |
| `disposable-issues.tsv`, `disposable-prs.tsv` | the test repository during the rehearsals |
| `config-*.toml`, `prices.json` | configuration and attested prices |
| `soak.txt` | the long soak: script and output |


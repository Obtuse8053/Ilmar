# Status

The resume point for any session (ADR-0009). This file holds only what GitHub
cannot: the planned order of work, the recommended next task, and a history of
changes. **Issue state** (open or closed, priority, labels, who is working on
what) **lives only on GitHub.** If this file and GitHub disagree about an issue,
GitHub is right; fix this file in your next PR. See `docs/workflow.md`,
"Sources of truth".

## Current milestone

**M4: self-hosting** (`autonomy-roadmap.md`). Gate 1 was recorded on 2026-12-25 (#93) and
Gate 2 on 2026-12-27 (#96). The maintainer accepted Gate 3 on 2026-12-31 (#98, #19;
evidence in `evidence/gate3/`). Some M3 issues are still open on GitHub, although their
code is on `main`; closing them is the maintainer's decision.

## Live state (query, don't copy)

- Work in progress:
  [open PRs](https://github.com/Obtuse8053/Ilmar/pulls) and
  [`status:in-progress` issues](https://github.com/Obtuse8053/Ilmar/issues?q=is%3Aopen+label%3Astatus%3Ain-progress)
- Waiting on the maintainer:
  [`needs:maintainer` issues](https://github.com/Obtuse8053/Ilmar/issues?q=is%3Aopen+label%3Aneeds%3Amaintainer)
- Milestone progress: the milestone page linked above

## Planned order (M4)

Gates 1 to 3 are behind us. What follows is ADR-0054:

1. Set it up: a new instance with its own token, for Ilmar's own repository
   (`operations/own-repository.md`).
2. Five tasks there, with the maintainer deciding on each pull request.
3. Then merging and installing by rule (ADR-0053).

Beside it: the functions above the size limits (#256).

## Recommended next task

Step 1. The first runs on Ilmar's own repository cost money and wait for the maintainer's word.

What stays in force:
- Ilmar runs unattended only where its gates are recorded: today, the disposable test
  repository. Its own repository is a target only under ADR-0054's conditions, and no
  gate is recorded for it yet.
- Merging without a person is off in Ilmar's own repository (`operations/merging.md`).
- The model gateway (#111) is required for unattended operation, untrusted repositories
  and self-hosting.
- `tests/integration/test_claude_code_pinned.py` passes on the pinned image.
- The candidate secret scan (#110) stays on.

## Change log

- 2027-01-02 (#388, ADR-0052 amendment): the retry label also works on a task whose automatic corrections failed; Ilmar corrects the same open change request again, up to `max_corrections` runs per label.
- 2027-01-02 (#384): a GitHub connection that is closed or cut off without an answer is `ProviderUnavailableError`, so the loop waits and asks again instead of ending with a traceback.
- 2027-01-02 (#373, #262, ADR-0056 §6): a failed `standards` check is judged on the base revision; if the base fails too, the change is published for review (`older-code:`) instead of rejected.
- 2027-01-02 (#98, ADR-0053): an import in an existing test that only gains names no longer makes a pull request
  wait for the maintainer; any other change to a line of an existing test still does.
- 2027-01-02 (#337, #262, ADR-0056 §4): a sandbox can be given a read-only standards folder (`ContainerSpec.standards_folder`, mounted at `/opt/ilmar-standards`); nothing uses it yet.
- 2027-01-02 (#363, #262, ADR-0056 §3): `ilmar project prepare` writes `recipe` and `toolchain` into the
  configuration instead of copied checks; the summary lists the recipe's checks and says that later versions are approved too.
- 2027-01-02 (#14, ADR-0048): §2, corrections after Ilmar's own checks fail, is on hold by the maintainer's decision: it would have
  helped in 1 of 50 runs. §3, the GitHub case, is in use.
- 2027-01-02 (#359): **Corrections are a setting (ADR-0048, GitHub part):** `[limits] max_corrections`
  (0 to 2, default 0) lets a change whose checks failed get another try; the GitHub token needs
  `Actions: read only` to read the logs. Guide: `docs/operations/supervisor.md`.
- 2026-12-31 (#262): only the maintainer changes the shared standards; Ilmar does not
  (ADR-0053, amended).
- 2026-12-31 (#262): the agent gets the same standards with every task, in every
  repository (`src/ilmar/standards/`). First step of ADR-0055.
- 2026-12-31 (#262): ADR-0055 is accepted: the standards Ilmar has for itself, in code and
  documentation, also apply to every repository it builds.
- 2027-01-01 (#262): ADR-0056 is accepted: one folder of rules for each language, used by Ilmar itself and,
  from the running release, by every repository it builds.
- 2027-01-01 (#335): the rules of each language are in a folder of their own
  (`src/ilmar/standards/python/`, `rust/`), with `rules.toml` saying what each rule becomes. First step of ADR-0056.
- 2027-01-02 (#262, ADR-0056): the checks of each language are in a file of their own,
  `src/ilmar/domain/recipes.py`. A change to it waits for the maintainer.
- 2026-12-31 (#98, ADR-0053): Ilmar may propose changes to its own protected files. The
  merge rule never merges them. CI and git configuration are still never pushed.
- 2026-12-30 (#98, ADR-0053): stricter ruff rules: small functions (complexity 8, 50
  statements), no unexplained catch-all handlers, no unused parameters, and more. The 130
  functions that were already larger are marked. The merge rule holds a change that
  silences a check.
- 2026-12-30 (#251): the agent is also told not to get the effect of a change to
  such a file another way, and to stop when a task needs one. This enforces
  nothing: review stays the protection against it. If it leaves no change, its
  summary is quoted on the task. HTML comments in notes on a task are defused.
- 2026-12-31 (#256): ten older functions in six files are within the size limits. Ilmar
  split them on its test copy; their behaviour is the same.
- 2026-12-30 (#98): changes that Ilmar made on its test copy: a broken database is
  reported, `ilmar events --last N`, clearer `blocked list`, `config validate` and
  `gate show`, exit 3 for a mistyped option, and the start limit in the Gate 1 runbook.
- 2026-12-31 (#98, ADR-0053): `adapters/github/source_control.py` is a listed path, so a
  change to the code that pushes Ilmar's branches waits for the maintainer.
- 2026-12-31 (#98, #19): the evidence for Gate 3 is in `docs/evidence/gate3/`. The
  maintainer accepted the gate the same day. ADR-0054 decides the next step.
- 2026-12-31 (#98, ADR-0054): `task_authors` limits tasks to issues written by the
  accounts on the list. Ilmar's own repository is a possible target, in `manual` and
  `autonomous` mode, only with this list, `self_repository = true` and the model gateway.
  Trials, `supervised` mode and forks of Ilmar stay refused.
- 2026-12-30 (#246): the agent is told which files stop a change (the protected
  paths and CI configuration in force), and to name one that needs a change in its
  summary instead. The checks are unchanged.
- 2026-12-29 (#244): a command that takes longer than 30 seconds no longer ends
  the run. Claude Code's `tool_progress` heartbeat is now accepted, and does not
  count as progress (amends ADR-0035).
- 2026-12-30: **Changes merge without waiting (#98, ADR-0053):** the merge rule runs
  each time CI finishes, and brings a change that is only behind `main` up to date.
- 2026-12-29 (#242): the model gateway reserves input at the 1-hour cache-write
  rate only for a request that asks for 1-hour caching. The pinned Claude Code
  does not, so each reservation is smaller (amends ADR-0051). Budgets and charges
  are unchanged.
- 2026-12-29 (#238): stopping `ilmar run --once` (SIGTERM, SIGINT, SIGHUP) now
  stops the running agent, settles its spend and records the attempt as
  interrupted. Before, the agent went on working and paying. The loop still
  finishes its pass first.
- 2026-12-29: **The merge rule can merge, and is off (#98, ADR-0053):** it merges
  only while the repository variable `ILMAR_MERGE` is `on`
  (`docs/operations/merging.md`). Ilmar may now propose changes to its own code,
  except the listed parts, and a copy of Ilmar may run unattended with
  `self_repository = true`. Ilmar's own repository is still refused.
- 2026-12-29: **An install script with rollback (#97, ADR-0053):**
  `deploy/ilmar_install.py` installs the new `main` on a running Ilmar and puts
  the previous version back if it does not start. Off until the maintainer
  enables its timer (`docs/operations/install.md`). ADR-0034 is not needed.
- 2026-12-29: **The merge rule reports what it would merge (#98, ADR-0053):**
  `.github/merge_rule.py`, run every hour by `merge-rule.yml` with read-only
  permissions. It merges nothing. Turning merging on is a separate change.
- 2026-12-29: **A rejected agent stream says why (#232):** not JSON, not an
  object, no type, or the unknown type's name (amends ADR-0035).
- 2026-12-29: **A run ended early keeps its spend record (#231):** a timeout,
  stop, stall or rejected stream removed the model gateway with the agent, so
  the spend could not be read and new work was suspended. The gateway now stays
  until the spend is settled (amends ADR-0039).
- 2026-12-27: **Gate 2 evidence collected (#96):** `docs/evidence/gate2/`, from
  four rehearsals and the long soak, with its gaps listed. The maintainer
  approved the gate the same day; `ilmar gate record` follows this entry's merge.
- 2026-12-27: **A pass no longer reads every failed task's history (#225):** the
  retry label made each pass do that, so its cost grew with history. The long
  soak (`ILMAR_SOAK_LONG=200`) showed it; the short one CI runs did not.
- 2026-12-27: **A retry label for failed tasks (#225, ADR-0052):** `ilmar:retry`
  on an open, ready issue whose last execution failed gives one new execution.
  Ilmar removes the label first (journaled as `take-retry-label`) and records the
  release with who added it. The note on a failed task names the label. Blocked,
  cancelled and published tasks are not touched. An older Ilmar cannot read a
  store in which a retry was recorded.
- 2026-12-27: **The input estimate starts from the last bill (#223, ADR-0051):** a
  request that continues an earlier one reserves what that one was billed plus
  what was added, never more than the byte estimate. The attempt's spend record
  says how many requests did so and the smallest margin. A request body that
  repeats a key is refused. Still one request at a time: ADR-0051 §4 was
  amended. Not yet tried against the paid API.
- 2026-12-27: **Accepted: a retry label for failed tasks (#225, ADR-0052):** accepted
  by the maintainer, not yet built.
- 2026-12-27: **Accepted: estimate a request's input from the last bill (#223,
  ADR-0051):** accepted by the maintainer, not yet built. The byte estimate stopped a real run
  well below its budget.
- 2026-12-26: **Clearer agent instructions (#221):** the agent is told that Ilmar
  commits and opens the pull request, to keep the change small, to test what can
  break, to claim only what it checked and to summarise briefly. The pull request
  shows the whole recorded summary (2,000 characters; a cut one ends in an
  ellipsis) instead of the first 1,000.
- 2026-12-26: **The agent's effort level (#219):** `effort` in the agent runner's
  options is passed to Claude Code. Without it, a model newer than the pinned
  version silently got that version's fallback level.
- 2026-12-26: **Autonomous mode (#96, ADR-0050 part 2):** `[autonomy] mode =
  "autonomous"` loads, and `ilmar run --loop` runs in it only with both gate
  records in force, the gateway on its own network, systemd credentials and
  supervision. No new task while three pull requests wait. No Gate 2 record
  exists, so nothing can run in it yet.
- 2026-12-26: **The autonomous gate record (#96, ADR-0050 part 1):** `ilmar gate
  record --mode autonomous` needs Gate 1 for the same repository and agent, and a
  rehearsal of that repository or five attended executions. It holds for 90 days;
  `ilmar gate review` shows what happened and extends it. The mode itself is
  still refused by the configuration: part 2.
- 2026-12-26: **Autonomous mode (#96, ADR-0050, accepted):** what a passed Gate 2
  would allow, for which repositories and for how long. Design only.
- 2026-12-26: **The gateway's own network (#111, point 5):** documented and tested on
  real Podman. With `gateway_egress_network` naming an `isolate=strict` network,
  other containers cannot connect to the gateway. It stays opt-in. CI's older
  netavark does not know `strict`, so that test runs on the maintainer's host only.
- 2026-12-26: **Outages read only recent history (#213):** the outage check from
  #193 read every stored state change, so an outage cost more the longer Ilmar had
  run. The soak now bounds every lifetime by a fixed number and has work until its
  end; before, 200 lifetimes were mostly idle after about 30.
- 2026-12-26: **Preparing for a new repository (#211, ADR-0049, proposed):**
  `ilmar project prepare|show|approve|discard` builds and tries what a repository
  needs and asks a person for one approval of an exact proposal. Rust is the first
  toolchain. No model, no credential; always manual mode.
  Guide: `docs/operations/project-setup.md`.
- 2026-12-26: **Kill switch between passes (#209):** the loop now records the
  `kill-switch` suspension there too, as ADR-0029 §4 requires. Before, an idle
  loop stopped (exit 78) without it, so removing the file was enough to start
  again. Found in the practice for the third Gate 2 rehearsal.
- 2026-12-25: **Provider outages (#193, ADR-0029 amendment):** an outage is
  retried instead of failing the task, and two agent runs in a row that meet one
  suspend Ilmar. The texts were recorded from the pinned Claude Code against a
  stand-in provider, not from a real outage.
- 2026-12-25: **ADR-0046 accepted and built**: `ilmar gate rehearsal`, a bounded,
  expiring authorization to run the trial loop under systemd and through the
  gateway, on the disposable repository only. Tested with fakes; no rehearsal has
  been run, and neither real systemd nor the paid API has been used with it.
- 2026-12-25: **Gate 1 recorded** (#93, closed): supervised mode, gate record
  #1, with the evidence and its deviations in the sign-off on #93.
  - Merged for Gate 2: the gateway configuration (#146, ADR-0044; manual mode
    only), restart backoff (#141, ADR-0043), credentials from systemd (#142)
    and the Gate 2 plan and self-improvement design (#143). ADR-0043 and
    ADR-0044 stay Proposed until the maintainer accepts them.
  - #142 is tested with files that stand in for systemd's credentials, not yet
    with a real systemd.
  - Found: a provider outage fails a task for good (#193).
  - The Podman tests run in parallel (#191).
- 2026-11-28: **Gate 1 cap-enforcement test passed** (#93, run 46191429190,
  `refusal-handled-by-ilmar`; record on #93, comment 7246026821).
  - The capped `ilmar-cap-test` workspace was past its USD 1.00 limit, and
    Anthropic refused its key with HTTP 400, `invalid_request_error`: "You
    have reached your specified workspace API usage limits".
  - Ilmar's real coordinator ran the pinned Claude Code (2.1.318) on
    ilmar-disposable 17. The refusal was classified `provider-refused`, the
    execution failed, and `provider-cap` was written in the same commit.
    `ilmar budget` and a second pass both exited 78, with no new attempt, no
    container and no PR.
  - The test sent no paid request, and the cost report shows no change; the
    billing is settled only by a free read after 2026-11-29 21:26 UTC.
  - Earlier attempts and their fixes: #160 (Ilmar's path), #161 (CLI
    arguments), #163 (image references, label listing, event codes), #162
    and #164 (one reviewed retry each). The first drill (run 46153946879)
    reached no refusal: the Console limit acted minutes late.
  - The free gateway-compat run 46187802705 confirmed the same
    classification with a stand-in API.
- 2026-11-14: **#124, #125 and #126 merged.** C1 re-run on Claude Code 2.1.318
  passed with strict admission (run 43567969214, recorded on #111).
  - **P5 part 2b submitted: gateway spend settlement** (#127, ADR-0039,
    proposed; revised after review). Each attempt's reservation is its gateway
    budget. Before any agent sandbox is removed, it is quiesced (agent stopped,
    gateway closed with a final record) and its spend settled once, as an
    `execution.model_spend` event plus any `extra` charge. Uncertain spend
    suspends all new work, and no resume lifts any suspension until an
    operator reviews the provider's figures (`--provider-spend-reviewed`).
    Gateway-backed and autonomous operation stay disabled.
  - ADR-0033 and ADR-0037 are cited on `main` but exist only in the open
    PR #115.
- 2026-11-13: **#92 part 2a submitted: `ilmar blocked list|release|abandon`**
  (ADR-0031 §3).
  - Each decision is one fenced commit: the maintainer's
    `execution.block_resolved` event and the journaled claim-release intent.
    The tracker call happens at the next run, through the journal.
  - A released task is picked again as a new execution. An abandoned task
    stays out of the backlog.
  - Crash safety is tested at each boundary between the store and the tracker.
  - Still to come: the per-pass blocked count and the pre-push workflow
    inspection.
- 2026-11-12: **#118 merged** (#92 part 1).
  - **C0 passed** on Claude Code 2.1.318 (run 43181484162). The recorded
    request shape is on #111: `claude-opus-5-5`, `max_tokens` 128000, about
    46 KB, streaming, custom tools only. That shape drives P5.
  - **P4 part 1 submitted:** the model gateway as a separate sidecar
    (ADR-0037 §1).
    - A `GATEWAY` network policy: the sandbox shares a private
      `--internal` network with its gateway sidecar alone.
    - The sidecar holds the real key in memory only. It receives the key
      through `podman exec` standard input into a FIFO in its tmpfs, so the
      key is never in a file, and a crash leaves no copy.
    - It accepts only a per-sandbox throwaway token, checked by digest, and
      only on the messages endpoints.
    - The runner gives the sandbox the token and the runtime-provided
      `http://` address.
    - A real-Podman test checks separate-sidecar connectivity, and that no
      direct route exists. C1, the same test with the pinned Claude Code,
      runs in the gateway-compat workflow.
    - **Not yet selectable from configuration:** it waits for P5, the
      worst-case cost reservation.
- 2026-11-13: **P5 part 2a submitted: spending controls in the gateway** (#111).
  - The sidecar admits every request against the attempt's budget before
    forwarding: strict request shapes, every `anthropic-beta` header read,
    `max_tokens` lowered, a reservation taken, the reported usage charged.
  - Untrusted usage, an error response or an unreachable provider charges
    the whole reservation and halts the attempt.
  - Beta candidates approved 2026-11-13 are listed, but none is allowed by
    default. `advanced-tool-use` and separately billed betas can never be
    allowed.
  - Real-API tests (`tests/integration/test_gateway_live_api.py`) need a key
    with a small spend cap and run by hand.
  - Next, part 2b: the coordinator passes each attempt's budget and records
    the charges in its ledger. Gateway-backed autonomy stays disabled until
    its acceptance gate passes.
- 2026-11-12: **Supervisor part 1 submitted** (ADR-0033, stacked on #113).
  - A durable start log (`<state_dir>/coordinator/starts.log`, fsynced
    before anything else) with limits on the minimum interval, starts per
    hour and starts per UTC day. A future-dated record counts as recent, and
    any fault fails closed.
  - A `restart-loop` suspension that `ilmar resume` lifts only without a
    breach.
  - A systemd user unit that never restarts exit 3 or 78.
  - Wiring into `ilmar run --loop` comes with #91.
- 2026-11-13: **#113 merged.** **#18 part 2a submitted: kill switch and
  interrupting running work** (ADR-0029 §3 and §4, amended).
  - `[budget] kill_switch_file`, outside every workspace and coordinator
    repository. It is checked before each claim, before each container start,
    between passes, and by the watcher while an agent runs.
  - A system suspension stops the running agent. The attempt goes to
    `RETRY_WAIT` (`suspension-interrupted`) and is retried with a fresh
    reservation only after `ilmar resume`. A human cancellation stays
    terminal.
- 2026-11-12: **#18 part 1 submitted: reservation ledger and suspension**
  (ADR-0029 §2, §3 and §8; schema 8).
  - **Reservations:** each attempt is charged `[budget]
    reserve_per_execution_usd` in the commit that starts it. The store admits
    the attempt within the daily and monthly allowances (UTC) atomically, or
    refuses it and its charge together. Charges are append-only and never
    refunded.
  - **Suspension:** a durable suspension (budget-daily, budget-monthly,
    provider-cap, operator and the rest) refuses every admission in the
    store. The pass exits 78, including the pass whose own reservation used
    up the allowance.
  - **What a suspension holds:** recovery runs before the suspension check,
    so the journal holds new work for executions it resumes too. Claiming,
    starting containers, agent runs, verification runs and publication wait
    where they are, writing nothing. Cleanup still runs: releasing claims,
    notes, stopping containers, freezing a finished agent's output, deleting
    workspaces and cancellation.
  - **Provider refusals:** a provider refusal fails its execution and
    suspends with `provider-cap` in the same commit.
  - **Commands:** `ilmar suspend|resume --as NAME` and `ilmar budget`.
    `resume` lifts a suspension only when its cause is gone.
  - **Next, in part 2:** the kill-switch file, cancelling a running agent on
    suspension, clock-anomaly suspension, agent-reported extra charges and
    the two-loop concurrency test. Refusing modes above manual without a
    budget is #91.
- 2026-11-12: **#110 merged** (#116) and closed after its acceptance audit.
  **#92 part 1 submitted: protected safety controls** (ADR-0031).
  - **The list** is code in the running release: CI configuration,
    `.gitattributes` and `.gitmodules` in every target. With
    `[verification] self_repository = true` it adds Ilmar's own controls:
    - the whole `src/ilmar/` directory, including new root-level modules
      (an interim policy for Modes 1–2; a self-improvement design is due
      before Mode 3);
    - agent instruction files and settings at any depth;
    - the live-run code.

    Operators may only add entries (`extra_safety_controls`, as amended in
    ADR-0031).
  - **The check** runs on the frozen candidate before any of its code runs,
    and again before publication. It covers changes, deletions, both sides
    of a rename, mode changes and links to protected targets.
  - **On a touch:** the verdict is `rejected-protected-path` and the
    execution fails (`protected-path`). Nothing is pushed, and the task keeps
    Ilmar's claim, blocked, across later passes.
  - **Part 2:** `ilmar blocked list|release|abandon`, the human-release
    record and the per-pass blocked count; then the pre-push workflow
    inspection (§4).
- 2026-11-12: **#110 submitted: candidate secret scan** (ADR-0038, Proposed;
  a mandatory Gate 1 prerequisite).
  - Every configured secret, the model credential included, is looked for
    by value: raw, base64 (standard and URL-safe, every alignment), hex,
    percent-encoding and JSON escaping. Arbitrary transformations are **not**
    detected.
  - The frozen candidate's changed paths are scanned before any check runs:
    names, symlink targets and file bytes. A finding gives the verdict
    `rejected-candidate-secret` and fails the execution without a retry
    (`candidate-secret`).
  - The change request's text is scanned before the first push. Tracker
    notes that contain a secret are replaced by a fixed text.
  - A file name holding a secret is still classified (CI, protected,
    check-influencing). It is recorded only as a placeholder naming the
    variable.
  - **No value appears in anything a `candidate-secret` outcome records.**
  - **The documented exception:** the agent's own summary stays unredacted in
    local records. It is in the agent-run operation and the evidence's agent
    report. For `agent-failed` and `provider-refused` it is also in the local
    failure reason and in `ilmar run` output. It is never published.
- 2026-11-11: **#90 part 2 merged** (#109; ADR-0036 Proposed). #90 stays open
  until its acceptance audit.
  - **Maintainer decisions on credential containment**, recorded in
    `autonomy-roadmap.md`, ADR-0036 and #93:
    - #110 (candidate secret scan) is a mandatory Gate 1 prerequisite;
    - #111 (credential-injecting proxy) is not required for Gate 1 on a
      controlled, credential-free test repository, but is mandatory before
      Mode 2, untrusted repositories or self-hosting;
    - the pinned-version compatibility test stays mandatory.
- 2026-11-11: **#90 part 1 merged** (#108). **Part 2 submitted: one credential
  path and provider failures** (ADR-0029 §5).
  - **Credential path:** before Claude Code starts, a fixed probe runs in the
    sandbox with Claude Code's own environment. It reports variable names,
    credential files and project settings that mention a credential setting.
    Any other route refuses the run (`policy-violation`, never retried):
    `ANTHROPIC_*` beyond the key, `ANTHROPIC_BASE_URL` without a gateway,
    OAuth, Bedrock, Vertex and cloud credentials, login files, managed
    settings, `apiKeyHelper`. A probe that cannot finish never lets Claude
    Code start.
  - **Provider failures:** a spend, usage, credit or billing limit, or an
    authentication failure, ends the execution without a retry
    (`provider-refused`). An ordinary rate limit or overload is transient
    (`provider-rate-limited`), and so is an outage (`provider-unavailable`); two
    outages in a row suspend (#193).
  - **Review fixes (ADR-0036, Proposed):**
    - The probe is strictly fail-closed: a missing tool, an unreadable file or
      any unfinished step means Claude Code does not start.
    - Claude Code's settings locations are sealed at the sandbox boundary
      (read-only tmpfs mounts the agent cannot write, remove or rename), so no
      `apiKeyHelper` can appear after the check.
    - `~/.claude/.credentials.json` is sealed too, so no OAuth login can be
      planted during a run.
    - The pinned-version check is `tests/integration/test_claude_code_pinned.py`
      (no credential needed); it is mandatory Gate 1 evidence.
    - **Not a complete single-credential guarantee.** `~/.claude.json` stays
      writable. Credentials already in the sandbox, including the configured
      key, remain usable. Only the credential-injecting proxy (#111) closes
      these routes. ADR-0036 recommends a candidate secret check (#110) as a
      Gate 1 prerequisite, and the proxy before any uncontrolled repository,
      Mode 2 or self-hosting. Both await maintainer decision.
  - **Not yet in place:** #18 turns `provider-refused` into a durable
    suspension of all new work. The exact texts at a workspace cap are
    unverified until the Gate 1 drill (#93). The supervised-mode concurrency
    rule moves to #91, with the mode setting.
- 2026-11-11: **#90 part 1 submitted: runtime-side sandbox lifetime.**
  - **What:** `ContainerSpec.lifetime_seconds`; Podman passes it as
    `--timeout`, which conmon enforces, to the sandbox and its egress sidecar.
  - **Agent sandbox:** lives at most `[limits] execution_wall_seconds` (at
    least `agent_timeout_seconds`; default plus 600) plus a 60-second grace.
    The lifetime is mandatory: omitting the wall time derives it from the
    agent timeout, and no agent sandbox can start without a finite lifetime.
  - **Verification sandboxes:** at most the sum of their job's command
    timeouts plus the grace.
  - **Proof:** the real-Podman coordinator-SIGKILL test
    (`tests/integration/test_sigkill_podman.py`) runs in CI's Podman job.
    The rest of #90 follows in a separate PR: the single credential path,
    provider-cap classification and the supervised concurrency check.
- 2026-11-11: **#13 audited and closed** after stall detection merged (#106). All four
  of its acceptance criteria are met. The audit found two ADR-0035 test gaps,
  added in #107: a telemetry-only stream stalls with the real validator, and a
  model key inside the stream reaches no store, log, event or report. The
  coordinator-SIGKILL test is tracked as blocking on #90 and #93, and the
  version and gate enforcement on #91.
- 2026-11-10: **#13 stall detection submitted** (ADR-0035). #13 stays open
  until it is audited.
  - **Stream:** Claude Code runs with `--output-format stream-json --verbose`.
    Every event is validated incrementally, with bounded memory and no stdout
    kept or persisted. The first violation ends the run, which fails without
    retry.
  - **Stall:** `[limits] stall_timeout_seconds` (default 900, at most
    `agent_timeout_seconds`) ends a run with no validated agent event for
    that long. It is retried after backoff with code `agent-stalled`.
  - **Port:** `ContainerRuntime.run` gains a stdout consumer and an idle
    timeout; Podman and the fakes pass the new contract tests.
  - **Gate:** no mode above manual until a pinned-version live run records the
    event types (the live test writes them, marked `recorded`). The checked-in
    `2.1.302-synthetic.json` is not evidence. A live run under
    `ILMAR_LIVE_REQUIRED=1` fails without an exact `ILMAR_TEST_CLAUDE_VERSION`.
    Enforcing `expected_version` belongs to #91.
  - **Not yet shown:** that a container stops by itself when the coordinator
    is SIGKILLed (ADR-0035 "Crashes"). The crash test in this PR is simulated.
    The real-Podman SIGKILL test needs the runtime-side `--timeout` from #90
    and is a blocking #90 and Gate 1 (#93) requirement. It has not been run.
- 2026-11-10: **#13 backoff merged** (#103). **ADR-0035 accepted** (#104):
  stall detection through stream events. Corrections at acceptance:
  - the post-result `rate_limit_event` is cited from upstream issue R28;
  - the stream-json runner may not run above manual until a pinned-version
    live test is recorded.

  Stall detection is next; #13 stays open until it is implemented and
  audited.

- 2026-11-10: **#13 retry backoff and durable scheduling submitted** (schema 7).
  - **Backoff:** capped exponential, configured with
    `[limits] retry_backoff_base_seconds` and `retry_backoff_max_seconds`.
  - **Durable:** `retry_not_before` is stored with the move into RETRY_WAIT;
    the state machine refuses an earlier attempt, and a restart never shortens
    the wait.
  - **Clock:** a wall clock behind the latest persisted time waits
    (ADR-0028 §3). This holds for every admission of new work: a new execution
    and the start of any attempt. The store also refuses such a commit
    (`ClockBehindError`).
  - **Not in this PR:** stall detection, which needs a decision on how
    progress is observed (ADR-0017).

- 2026-11-10: **ADR-0028 to ADR-0031 accepted** (#100); #87's
  implementation merged (#88). At acceptance, ADR-0031 gained one
  requirement: `ilmar blocked release` records a human release of the FAILED
  execution, so the task becomes eligible again (tested in #92).

- 2026-11-10: **Autonomy roadmap approved** (`autonomy-roadmap.md`).
  M3 ends at Gate 1 (supervised autonomy); M4 holds Modes 2 and 3.
  - **New issues:** #89 to #98.
  - **#18** re-scoped to the reservation ledger, suspension and kill switch;
    its gateway item moved to #94.
  - **#14 and #51** moved out of M3.
  - **#85** merged (ADR-0027 accepted).

- 2026-11-10: **#12 closed** after its acceptance audit against ADR-0026.
  **ADR-0027 implementation submitted** (#87):
  - **Port:** `stray_labels` and `clear_label`.
  - **Sweep:** the instance-scoped `clear-stray-label` (intent in one pass,
    effect in a later one, after a store revalidation).
  - **Store:** schema 6.
  - **Tests:** every test ADR-0027 requires, with two new crash-suite
    scenarios.

- 2026-11-10: **ADR-0027 accepted** (maintainer approval at `8ba90a9`, merged
  in #84 as `19f76b3`). Its implementation starts in a separate pull request.

- 2026-11-10: **ADR-0027 proposed** (documentation only): a sweep for
  Ilmar's claim label left with no claim behind it, and two clarifications to
  ADR-0026 (no tracker read while a cancellation is pending; deleted and
  transferred tasks). It follows the #12 implementation (#83) as a separate
  change and is not implemented before approval.
- 2026-11-10: **#12 implementation merged** in #83 (merge commit
  `3f7c682`, approved head `a5cf89c`, all five checks green). #12 stays
  open until its acceptance audit.
- 2026-11-09: **#12 implementation submitted** (ADR-0026), stacked on #82:
  - **Store and journal:** schema 5 makes an operation's execution optional
    for the one instance-scoped kind, `release-orphan-claim`; the journal
    performs it fenced by the instance lock (`perform_instance`).
  - **Port and GitHub adapter:** `standing`, `held_claims`, `release_claim`,
    `restore_label`; `claim` returns its claim id; only authentic own claims
    (marker and author) count; `bot_login` for tokens that cannot read
    `GET /user`; a transfer is never followed.
  - **Coordinator:** standing reads at the pass start and the safe points;
    tracker decisions through ADR-0025's machinery with their own reason
    codes; lost claims confirmed only across three ordered passes; label
    restore; orphan release before the follow-up and the pick; re-pick rules.
  - **Tests:** contract, adversarial adapter, coordinator, crash suite (six
    new scenarios with I13) and a real-Podman scenario.

- 2026-11-09: **ADR-0026 accepted** (tracker reconciliation, for #12),
  merged in #81 after three review rounds:
  - **Orphan release:** acts on exactly the observed claim object.
  - **Lost-claim confirmation:** durable, fenced, and decided in three
    ordered passes with no time-based rule (ADR-0022 §Time).
  - **Label repair:** a targeted restore that never claims and never decides.

  #12 implementation started.

- 2026-11-09: **#16 finished** (cancellation, ADR-0025 with the #76
  clarification).
  - **Implementation:** #74 (inbox, CLI, durable events), #75 (inbox read
    race), #77 (stop signal in `ContainerRuntime` and `AgentRunner`), #78
    (watcher, coordinator integration, crash recovery, I12, stranded
    requests, the full ending on every exception path). #79 completed the
    tests ADR-0025 requires.
  - **Final acceptance audit:** every criterion passes; the evidence matrix
    is
    [on #16](https://github.com/Obtuse8053/Ilmar/issues/16#issuecomment-6748276550).
    #16 was closed after #79 merged
    ([closing comment](https://github.com/Obtuse8053/Ilmar/issues/16#issuecomment-6749515510)).
  - **Verified on `82c7f67`** (the merge of #79, so the whole of #16 is on
    `main`):
    - CI green, including real Podman: 106 passed, 1 skipped by design;
    - 2385 tests pass on Python 3.11, 3.12 and 3.13.
  - **Use:** `ilmar cancel` (`docs/operations/cancel.md`). Unattended
    operation stays disabled.
  - **Next:** #12, starting with its ADR.

- 2026-11-09: **#17 finished** (structured event logging):
  - **Implementation:** PRs #64, #65, #66, #68 and #71, plus the ADR-0024
    clarification, #67.
  - **Final acceptance audit:** all 12 criteria pass; the evidence is
    [on #17](https://github.com/Obtuse8053/Ilmar/issues/17#issuecomment-6735109957).
    Verified on `09fe56d`: CI green, including real Podman; 2063 tests on
    Python 3.11, 3.12 and 3.13.
  - **Deferred:** the optional diagnostic stream, to #70.
  - **Next:** #16, starting with ADR-0025, now proposed.

- 2026-11-09: #17 completion PR, for the close-out audit's three gaps:
  - a merged or closed change request is recorded as the observation on the
    events of the claim release it decides, in the same commits;
  - `ilmar run --once` shows each stable reason code beside the readable
    detail, read back from the durable events;
  - the optional diagnostic stream is deferred to #70.

  #17 closes after the final acceptance audit.

- 2026-11-09: **#17 implementation merged; close-out found three gaps,** so
  #17 stays open.
  - **The four parts:**
    - #64: the domain, with the schema, reason codes, derivation and the I11
      fold;
    - #65: the SQLite event store, with events in the same fenced
      transaction as every write, the lock-held migration with its baseline,
      and the read-only open;
    - #66: the coordinator's event context (pass, durations, error classes,
      codes, reconciliation observations), with a fail-closed reason-code
      boundary (ADR-0024 clarification, #67);
    - #68: `ilmar events` and `ilmar events verify`
      (`docs/operations/events.md`).
  - **Evidence:**
    - on `053da9d`, CI is green, including real Podman;
    - pytest passes on Python 3.11, 3.12 and 3.13: 2048 tests;
    - I11 is checked after every coordinator pass in every test and at
      every crash point, including recovery of stores from the previous
      schema.
  - **Gaps, in the [audit](https://github.com/Obtuse8053/Ilmar/issues/17#issuecomment-6734099160):**
    - the change-request observation is not in the events;
    - the reason code is not in the `run` output;
    - the diagnostic stream needs a decision.

- 2026-11-08: **#15 finished** (restart recovery): audited against ADR-0012,
  ADR-0020, ADR-0022, the code and the tests. The evidence matrix is on #15.
  - Recovery, fencing and ownership were already complete from #11c. No
    production code changed.
  - PR #60 added tests:
    - a container swapped for a stranger's right after its labels were read
      is untouched;
    - a failed proxy or network removal stays quarantined and blocked across
      restarts, each with a fresh runtime, and is never retried
      (ADR-0020);
    - every non-terminal state has a crash point.
  - Maintainer decisions:
    - quarantine stays final for automation; human resolution is #59 (new,
      approved);
    - orphaned-claim release moved to #12, with an ADR for the
      `TaskProvider` extension;
    - the stable `resource-ownership-conflict` reason code moved to #17.
  - Next recommended: #17.

- 2026-11-08: **M2 complete.** The live workflow passed in full
  ([run 42465684121](https://github.com/Obtuse8053/Ilmar/actions/runs/42465684121)
  at `f9078dc`). ADR-0023 is accepted.
  - **#44 passed:** Claude Code 2.1.318 contacted only `api.anthropic.com`,
    and nothing was denied.
  - **#11d passed:**
    - the preflight passed all 12 checks;
    - one task ran end to end in one attempt;
    - in the crash drill, killed mid-agent, the run recovered with exactly
      one pull request.
  - **Records:** on #44 and #11. The research access log has the #44 result
    under R13.
  - **How the live tests run** (PRs #54 and #55): in GitHub Actions, through
    a manual workflow.
    - Supply chain: the wheels are hash-locked and the agent base image is
      pinned by digest.
    - Before any secret, it checks that exactly `expected_sha` is checked
      out and that `main` still points at it. Nothing is installed after
      the secrets.
    - Approval: the guard requires required reviewers with Prevent
      self-review on. The approver must be an account no automation can
      use.
  - **Fixes from the first two runs:**
    - PR #56: the seeded issue is proven labelled and listed, and the
      preflight proves Issues write.
    - PR #57: log followers close their pipes, and the workspace check
      follows ADR-0021.
  - Unattended operation stays disabled. Next recommended: #15 (audit),
    then #17.

- 2026-11-05: #11d harness, merged in PR #50 (after an adversarial review):
  live end-to-end tests and the #44 record (ADR-0023, then Proposed).
  - Run locally with two commands: `scripts/live_setup.py` once, then
    `scripts/live_run.py` (`docs/operations/live-testing.md`).
  - Found and fixed:
    - Podman records a `podman exec`'s environment in its state database on
      disk, so every agent run had written the model key there. Per-command
      values now go through stdin to an in-container loader.
    - A killed coordinator left the key in a temporary env file. Container
      environments now go through a memfd.
    - Both are verified on real Podman in CI.
  - Unattended operation is explicitly refused.

  #11 stays open until the live tests have passed.

- 2026-11-05: #11c finished: crash recovery (ADR-0022, accepted after an
  adversarial review on PR #49).
  - Every worker step is decided from the journal, the ledger and trusted
    external observations, so recovery and normal running are one path.
  - Recovery runs before new work. Each execution has its own boundary:
    one that cannot be proven safe, or hits an unexpected error, is blocked
    alone; others continue.
  - New port methods: `ContainerRuntime.remove_owned` and
    `SourceControlProvider.load_candidate`. Evidence format 2 records its
    verification run; format-1 digests are unchanged.
  - An interrupted agent run gets a new sandbox and a new attempt. The
    agent never runs after a freeze. A moved branch blocks and is never
    overwritten. A fenced-out process stops.
  - Crash injection at every store write and before every external effect,
    and repeated crashes, on six paths. Real-Podman recovery tests in CI.
  - The review added:
    - recorded security and policy failures are never retried after a
      crash;
    - interrupted provisioning stays transient through a second crash;
    - restart-safe, non-decreasing timestamps;
    - publishing requires evidence for the policy in force;
    - Podman networks are removed by inspected ID;
    - `reconcile` checks the lease;
    - candidate parents are read from the raw commit;
    - the architecture test derives the mutating port methods from the
      ports.

  #11 stays open for #11d. Next recommended: #11d.

- 2026-11-05: #11b finished: one coordinator execution end to end
  (ADR-0021, accepted after an adversarial review on PR #48).
  - `ilmar run --once --config PATH`.
  - The `Coordinator`, `ExecutionWorker` and `Effects` (the only core code
    that changes the outside world; architecture-tested).
  - Every step is journaled and fenced, and the published revision is
    exactly the verified frozen candidate.
  - Transient failures only are retried, with at most 3 attempts.
  - The claim is kept while the change request is open, and released after
    a merge or close (task completion) or on terminal failure.
  - Successful workspaces are deleted; failed ones are kept.
  - Exit codes 0, 1, 2, 3.
  - New read-only port method `change_request_state`; a `run-agent`
    operation kind; the Verifier writes evidence fenced.
  - Real-Podman end-to-end test in CI.
  - The review added:
    - security, policy and containment failures are never retried;
    - failed tasks are never re-run automatically;
    - late-stage failures re-verify or re-push the same frozen candidate
      instead of re-running the agent, and block after three tries;
    - branch-head checks around the change request;
    - interrupted releases are resumed;
    - only non-repeatable unfinished operations block new work.

  #11 stays open for #11c and #11d. Next recommended: #11c.

- 2026-11-05: #11a finished: fencing, the write-ahead operation journal and
  the resource ledger (ADR-0020, accepted after an adversarial review on PR
  #47). #11 is split into #11a–#11d.
  - An exclusive instance lock plus a store fencing epoch: a superseded
    coordinator can write nothing.
  - Every side effect gets a durable intent, an ownership re-check right
    before it, and a recorded outcome. A deterministic idempotency key per
    step; per-kind reconciliation rules.
  - A resource ledger from intent to release or quarantine.
  - A candidate can be recorded only with its freeze and changed-paths
    digest.
  - Store schema v3, with triggers.
  - `ExecutionStore` port: new methods and an optional `fence` keyword.
  - The review added:
    - per-execution leases, so executions can run in parallel under one
      coordinator;
    - stale-view checks right before every effect;
    - candidate integrity on every path (no direct, swapped, re-based or
      reconciled candidates);
    - results kept when a follow-up is refused;
    - `synchronous = FULL`.

  #11 stays open for #11b–#11d. Next recommended: #11b.

- 2026-11-05: #10 finished: adapter registry (ADR-0019, accepted after an
  adversarial review on PR #46).
  `(port, kind)` maps to lazily imported parsers. `plan()` validates every
  adapter's options and the rules between ports without secrets or side
  effects (`ilmar config validate`, plus `--check-environment`). `build()`
  creates `Components`, which owns cleanup, including after a partial
  failure. Secrets are redacted from every error. Nothing that weakens the
  sandbox is configurable, the agent sandbox's hosts come from the agent
  adapter, and `[verification]` is required. Configuration: `[ilmar]
  instance_id`; the agent image moved to `[adapters.agent_runner]`.
  The review added four rules. Every creation error is redacted. The model
  credential may not share a variable or a value with tracker or SCM
  credentials. Host executables come only from absolute `PATH` entries and
  never from `workspaces/`. The configuration file must not be writable by
  others. Ports are now checked by signature, not just member names. #11
  must take an explicit configuration path. Next recommended: #11.

- 2026-11-05: #9 finished: verification stage (ADR-0018, accepted after an
  adversarial review on PR #45). The policy lives in `[verification]` of
  `ilmar.toml`; its path classes can only be extended. Independent path
  checks run on the diff, then candidate-executed checks run per **job**:
  each job gets its own checkout and `NONE` sandbox, and a job's commands
  share them, as CI steps do. Checks are judged only by the
  harness-measured exit status. A candidate that kills its sandbox is
  rejected with evidence; sandboxed output is bounded. #11 and #12/#15 must
  pass `changed_paths` from `freeze_candidate` (or recompute them), never
  rebuild a candidate with an empty path list. The outcome table follows ADR-0010 §5.
  Evidence records are append-only and digest-checked in store schema v2 (the
  first migration), and executions carry their base and candidate revisions.
  Change requests can be labelled for review. Next recommended: #10.

- 2026-11-04: #8 finished: Claude Code `AgentRunner` (ADR-0017, accepted).
  It uses documented print mode with a JSON result. The model credential is
  passed only in the agent command's environment and redacted from
  summaries. `COMPLETED` needs a clean exit, a parsed result and
  `is_error == false`. There is an optional version pin and an operator-built
  image recipe. The contract runs on the in-memory runtime and on real Podman;
  an opt-in live test records the hosts contacted. It must pass before any
  unattended operation (#44, blocks #20). Next recommended: #9.

- 2026-11-04: #7 finished: GitHub `SourceControlProvider` on plumbing-only,
  hardened host git (ADR-0016, accepted). Workspaces are read as data into
  `fast-import` and written back from `ls-tree`/`cat-file`. The token is a
  scoped header passed through the environment only. Publishing uses a lease,
  is fast-forward only and confirms the remote head; CI-configuration changes
  are refused. Pull requests carry a marker. The full contract runs against
  real git. Next recommended: #8.

- 2026-11-04: #40 finished (closes #5 together with PR #39):
  `NetworkPolicy.ALLOWLIST` via a per-execution proxy sidecar on an owned
  `--internal` network (ADR-0015, accepted; amends where ADR-0011's proxy
  runs). The standard-library proxy allows `CONNECT <listed-host>:443` only.
  The full ADR-0011 §9 suite runs on real Podman in CI with nonce controls
  (63 of 63). ICMP sockets are now explicitly disabled as defence in depth.
  Next recommended: #7.

- 2026-11-04: #5 part 1 merged (PR #39); #5 stays open until #40 completes
  the remaining sandbox requirements. Rootless Podman `ContainerRuntime` with
  the ADR-0011 profile and network `NONE`. ADR-0014 (accepted) records the
  Podman mapping: a `keep-id` non-root user, the runtime enforcing the
  recorded workspace identity before and after start, and a timed-out command
  removing its container (a port contract change). The contract, profile and
  network `NONE` checks run against real Podman in a new CI job.
  `UNRESTRICTED` needs a deployment opt-in; an unconfirmed removal raises
  `ContainmentError` and quarantines the workspace (restart-safe quarantine is
  part of #12 and #15). The allow-list proxy and the full §9 suite were split
  into #40. Next recommended: #40.

- 2026-11-04: #6 finished: GitHub `TaskProvider` on a standard-library REST
  client (REST only; token kept to the API origin, including on redirects).
  ADR-0013 (accepted) fixes the M2 threat model: one instance per repository
  and one coordinator per instance. Labels are workflow state, assignees mean
  human responsibility, and claim comments (instance plus unique token) are an
  audit record, not a lock. `ilmar:claimed` is owned by Ilmar; human claim
  labels such as `status:in-progress` are respected and never touched. A second instance is detected and both back off.
  Recovery is reconciled through the durable store (#12, #15). `integration`
  test marker introduced. Next recommended: #5.

- 2026-11-04: #4 finished: deterministic, collision-resistant names
  (branch, container); host layout with separate mountable and
  coordinator-only roots; symlink-safe directory creation, verification and
  descriptor-bound deletion; an `authorize_mount` gate before every mount; containment cases in the ContainerRuntime and
  SourceControlProvider contracts. Next recommended: #6.

- 2026-11-04: #3 finished: contract suites for all five ports, with
  ADR-0010/0012 port changes (immutable candidate revisions, expected-head
  leases with fast-forward-only publishing, owner-checked containers,
  structured agent outcomes). Next
  recommended: #4.

- 2026-11-04: M2 design review (#33). Proposed ADR-0010 (verify and publish
  one immutable candidate revision; humans accept), ADR-0011 (sandbox isolation
  and egress allow-listing) and ADR-0012 (recovery-safe side effects).
  Registered sources R13–R19 and findings F-017–F-022. Added the review's
  acceptance criteria to #3, #4, #5, #7, #8, #9, #11, #15, #18, #20 and #28,
  pending maintainer approval. Review round 2: ADR-0010 trust boundary and
  acceptance table (CI-config changes not published in M2); ADR-0011 per-execution
  networks and required negative network tests; ADR-0012 ownership-verified
  cleanup, resource ledger and fencing (#3, #4, #5, #7, #9, #11, #15, #16).
  Final clarifications: three-level fencing (instance lock held for the
  coordinator's lifetime, execution lease, immutable resource identity) and
  three-way outcomes (pass/fail/inconclusive) for network tests. ADR-0010 to
  ADR-0012 approved by the maintainer and accepted with PR #34.
- 2026-11-04: Independent review of M1 and PR #32. Status data was
  de-duplicated: issue state lives only on GitHub, the plan only here, and
  roadmap/finding links are checked by tests. ADR-0001 to ADR-0008 marked
  Accepted. Added the `needs:maintainer` label. Second review round:
  `STATUS.md` is edited only when the plan changes; ADR status flips get their
  own CI run before a SHA-pinned merge; the limits of the offline doc tests are
  documented, and a live check is proposed (#35).
- 2026-11-01: M1 merged (#1). Backlog approved and opened as issues #2–#31
  with milestones and labels. Started #2.
- 2027-01-01: #318: when GitHub cannot answer (no answer, 5xx, 429, a rate-limit 403), `ProviderUnavailableError` is raised; the loop runs no pass, waits 60 s doubling to 15 min (never below `poll_interval`) and checks again, and a failed claim or label read reports WAITING. Other refusals are unchanged (ADR-0041 unchanged).
- 2027-01-01: #319: `GitHubClient` remembers GET answers that have an `ETag` (at most 100, least recently used out, in memory, one client) and sends `If-None-Match`; a `304` returns the remembered answer, so GitHub is still asked every time and the answer does not count against the rate limit (ADR-0026 §2 allows ETags; no ADR changed).
- 2027-01-02: #371: the Rust recipe gets the check `standards`, which runs clippy with Ilmar's own limits (`-D clippy::cognitive_complexity -D clippy::too_many_lines`) from the read-only `/opt/ilmar-standards/rust`; part of #262.

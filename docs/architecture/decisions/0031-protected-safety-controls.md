# ADR-0031: Candidates that touch safety controls are never pushed; candidate code never runs with secrets

- Status: Accepted
- Date: 2026-11-10
- Sources: none external · Findings: F-013
- Depends on: ADR-0010, ADR-0018
- Amended by the maintainer on 2026-11-12, in the review of #118 (see
  "Amendments" at the end). The decision text below keeps its original
  wording, except the configuration key, which the maintainer renamed.

## Context and problem

The autonomy roadmap lets Ilmar change code and open pull requests,
eventually on its own repository. The maintainer's rule: **Ilmar never
autonomously weakens its safety controls and never promotes an executable
version.** Humans merge every pull request (ADR-0010). That alone is not
enough, for two reasons:

1. **Pushing is already an effect.** Workflows triggered by a pull request
   from a branch of the same repository run with that repository's secrets.
   A candidate that edits `.github/` could exfiltrate them before any human
   looks.
2. **Review fatigue.** A subtle change to a budget check, a fencing rule or
   an architecture test is easy to miss among routine changes.

Ilmar already keeps the verification policy out of the repository being
changed: it lives in the operator's configuration (ADR-0010, ADR-0018), and
`config.py` documents that it is never read from the repository.

## Considered options

1. *Rely on human review.* Rejected, for the reasons above.
2. *Allow such candidates, but open them as drafts.* Rejected. Workflows
   still run on push.
3. *Push them to a fork.* Rejected for now. It needs a second account or a
   GitHub App, and its secret scope would have to be proven first.
4. *Freeze such candidates with their evidence and never push them.*
   **Chosen.** A maintainer can apply the change by hand.

## Decision

### 1. The protected list

The list is code in the running release, in a module that is itself on the
list.

- **For every target repository:**
  - `.github/`;
  - any CI configuration the provider runs automatically.
- **When the target is Ilmar's own repository** (the configured
  `self_repository`):
  - `.github/`, `AGENTS.md`, `CLAUDE.md`, `MANIFEST.md`, `LICENSE`, `NOTICE`
    and `THIRD_PARTY_NOTICES.md`;
  - `tests/architecture/`, `tests/contracts/` and every `conftest.py`;
  - `pyproject.toml` (dependencies, and tool configuration that affects
    verification), and `scripts/`;
  - the code of credentials, the sandbox and container policy (the
    `ContainerRuntime` adapters), the gateway, fencing, ownership,
    quarantine, the journal, budgets, limits, suspension, time, restarts,
    configuration validation, verification policy and gate records;
  - the protected-list module itself.
- **Operator additions.** The operator may add patterns
  (`[verification] extra_safety_controls`; named `protected_paths_extra` until
  the 2026-11-12 amendment). Nothing can remove a built-in entry.

The list names directories and modules. #92 maps it to exact paths and keeps
an architecture test that fails when a new module of one of those kinds
appears outside the list.

### 2. The check

The check runs on the frozen candidate in the coordinator's repository
(ADR-0010), not on anything the agent says:

- once after the freeze, before verification;
- again immediately before publication.

It covers:

- added, modified and deleted files;
- both sides of a rename;
- mode changes;
- symbolic links whose target is protected;
- `.gitattributes` and `.gitmodules`, wherever they are.

### 3. The outcome: a blocked task

If any protected path is touched:

- **Evidence:** the candidate and its evidence are kept, and an event names
  the paths.
- **No publication:** nothing is pushed and no change request is opened,
  now or by recovery after a crash.
- **Terminal:** the execution ends as FAILED with reason code
  `protected-path`.
- **Claimed and blocked:** the task keeps Ilmar's claim and is *blocked*.
  It is never retried, never picked again and never published
  automatically.

**Human resolution.** Only a maintainer resolves a blocked task. Two host
commands do it, in the same shape as #59's quarantine commands:

- `ilmar blocked release <task>` releases the claim, for example after
  applying the change by hand or rewording the issue, so the task may be
  picked again;
- `ilmar blocked abandon <task>` releases the claim and leaves the task
  out of Ilmar's backlog.

`ilmar blocked list` shows the blocked tasks with their paths and evidence.

**A release really makes the task eligible again** (maintainer requirement
at acceptance, 2026-11-10). Today the pick treats every task with a FAILED
execution as finished for good (`Coordinator._pick`). Releasing only the
tracker claim would therefore leave the task stuck. So `ilmar blocked
release` also records a durable *human release* of that FAILED execution,
in the same commit as its journaled claim release. The pick ignores released
FAILED executions. Every other reason a task counts as finished still holds:
an active execution, a published change request, an unreleased failure, or a
cancellation that cannot be re-picked. The next attempt is a new execution
with fresh reservations and limits. A regression test proves that a released
task is picked again and that an unreleased FAILED task is not.
Both resolving commands are journaled tracker effects with fencing, like
any other claim release (ADR-0026).

**No starvation.** A blocked task holds a claim but no execution slot.
Because its execution is terminal, it does not count against
`max_concurrent_executions`. The pick skips blocked tasks explicitly and
goes on to the next eligible task in the same pass, so any number of
blocked tasks never stops the rest of the backlog. Each pass emits an event
with the number of blocked tasks, so they stay visible.

### 4. Candidate code never runs where secrets are

Every candidate is untrusted code, not only those that touch protected
paths. Pushing a branch to the target repository runs its workflows. In a
pull request from a branch of the *same* repository, those workflows can
receive the repository's secrets and a writable token. Before Ilmar pushes
to a target repository, these must hold:

- **No secrets for candidate code.** No workflow that a pushed branch or
  its pull request triggers may receive secrets, other than a read-only
  `GITHUB_TOKEN`. That includes same-repository pull requests.
- **Read-only tokens.** Such workflows declare read-only `permissions`, and
  the repository's default token permission is read-only.
- **No privileged triggers on candidate code.** No `pull_request_target` or
  `workflow_run` workflow checks out or runs candidate code. No workflow
  with secrets runs on `push` to the branches Ilmar pushes.
- **No shared caches.** Workflows that run candidate code share no cache or
  artifact with a workflow that holds secrets, because a shared cache could
  carry poisoned content into the privileged workflow.
- **Manual privileged workflows run reviewed code only.** Workflows with
  secrets that are started by hand (`workflow_dispatch`) run only a reviewed
  commit on the default branch, as `live.yml` does today.

How each is checked:

- **Workflow files:** before every push, Ilmar inspects the target's
  workflow files at the base commit. If it finds a violation it can read
  from those files, it refuses to push.
- **Settings:** the repository and organisation settings Ilmar cannot read
  with its own token (secret scopes, the default token permission) are
  attested by the operator. Gate 1 verifies them for the test repository.
- **Ilmar's own repository:** its `ci.yml` already declares `contents: read`
  and uses no secrets, and `live.yml` is `workflow_dispatch` only. These
  rules are still checked again before the M4 gate that would allow Ilmar
  to target this repository.

### 5. Nothing a candidate writes configures the factory

The following are read only from the running release and the operator's
configuration, never from a candidate's tree:

- the verification policy;
- the protected list;
- budgets and limits;
- the gate records;
- supervisor files.

An architecture test asserts that their loaders take no path inside a
workspace or candidate.

### 6. Promotion

Promotion of an executable version is a human command in every mode
(ADR-0034, to come). No configuration value enables automatic promotion.

## Consequences

- Good:
  - a candidate cannot reach repository secrets through workflows, and cannot
    weaken a safety control unnoticed;
  - the guard does not depend on the agent's behaviour.
- Bad:
  - legitimate improvements to safety code are written by Ilmar but must be
    applied by a human;
  - the list must keep up with new modules, which the architecture test
    enforces.

## Tests required

- One candidate per protected entry: frozen, never pushed, reason
  `protected-path`.
- Renames into and out of protected paths, symbolic links to protected
  files, and mode changes.
- Candidates that edit the protected list or the verification policy.
- An operator extension takes effect; an attempt to remove a built-in entry
  through configuration is rejected.
- A crash between the check and publication: recovery never publishes a
  protected candidate.
- A blocked task is never retried or re-picked. A backlog with blocked
  tasks ahead of eligible ones still processes the eligible ones in the same
  pass, with `max_concurrent_executions` at 1.
- `ilmar blocked release` and `abandon` are fenced and crash-safe, and
  `list` reports every blocked task.
- The pre-push workflow inspection refuses each violation it can read from
  workflow files: `pull_request_target` or `workflow_run` running candidate
  code, secrets in workflows triggered by pushed branches, write
  permissions, and caches shared with privileged workflows.

## Revisit when

- Pull requests can be opened from a fork whose workflows provably get no
  secrets. Pushing could then be allowed, while merging stays human.
- F-013's condition is met (mature verification evidence). That could
  change the scope of human approval, never its existence.

## Amendments

### 2026-11-12: review of #118 (maintainer)

1. **The configuration key** is `[verification] extra_safety_controls`. It
   matches the existing `extra_*` keys and stays separate from
   `extra_protected_paths`, which only flags paths for review.
2. **All of Ilmar's code is protected.** The list covers all code that can
   alter agent execution, credentials, sandbox policy, coordination,
   verification or publication, not only modules whose names sound
   safety-related.
   - **The whole `src/ilmar/` directory is one protected entry.** That covers
     every file at any depth, including `__init__.py` and any new top-level
     module. The list itself guarantees this; it does not rely on a test.
   - **Agent instruction files and settings at any depth** (`**/AGENTS.md`,
     `**/CLAUDE.md`, `.claude/`, `.mcp.json`) are hard-blocked in Ilmar's own
     repository. In other targets they keep their existing review-only
     treatment.
   - **The live-run code and its recorded evidence**, which run with real
     credentials, are protected: `tests/live_harness.py`, `tests/integration/`
     and the recorded stream fixtures.
3. **The architecture test** requires that:
   - `src/ilmar/` is on the list;
   - every existing file in it is protected, and so is a new file anywhere
     in it, including new root-level modules and non-Python files;
   - a named list of paths, including every omission found in the review,
     stays protected whatever shape the list takes.

   There are no exemptions.
4. **This is an interim policy for Modes 1 and 2.**
   - **What it means now:** with `self_repository = true`, Ilmar cannot push
     any change to its own code. Such changes stay frozen candidates for a
     maintainer (§3).
   - **Before Mode 3:** a reviewed design (an ADR) must decide how Ilmar can
     propose improvements to itself while safety-critical changes stay under
     human control.
   - **Until then:** narrowing the entry needs an ADR change and a matching
     change to the architecture test.

### 2026-11-13: how the human resolution is recorded (#92 part 2)

This records the implementation of §3; the decision is unchanged.

- **The record.** `ilmar blocked release|abandon` writes one fenced commit
  with two parts:
  - an `execution.block_resolved` event by the maintainer (`--as`), with
    `decision` `release` or `abandon` and reason `maintainer-released` or
    `maintainer-abandoned`;
  - the journaled intent of the claim release, keyed
    `release-task:<execution>:<attempt>:blocked-<decision>`.
  The command takes the instance lock, so it cannot run beside a coordinator,
  and a stale fence cannot write the commit.
- **The claim is pinned** (maintainer review of #125, 2026-11-14). The
  intent names the claim this execution took: its token and the tracker's id
  of the object holding it. `claim-task` now records that object id.
  - The worker calls `release_claim` with exactly that claim, which
    revalidates the token right before it deletes anything.
  - A replacement claim, ours or anyone's, is never deleted: `absent` or
    `changed` means the pinned claim is gone.
  - Without a recorded object id (a claim taken before this change), the
    command refuses and the claim has to be released by hand.
- **The tracker call.** It is a separate external effect, never in the
  command. The execution's worker performs it in the next pass through the
  journal: `release-task` is repeatable and the release is idempotent, so a
  crash, a failure or an ambiguous outcome is repeated until it succeeds.
- **Eligibility.**
  - Until that release succeeds, the execution needs attention, so its task is
    never picked while the claim may still be held.
  - After it succeeds, the pick ignores a *released* FAILED execution, and the
    task is picked again as a new execution.
  - An *abandoned* execution still finishes its task, so the task stays out of
    the backlog.
- **Still to come in #92:**
  - the per-pass event with the number of blocked tasks;
  - the pre-push workflow inspection (§4).

### 2026-12-29: narrowed by ADR-0053

The entry for the whole of `src/ilmar/` is replaced by the code that ADR-0053 §2 lists.
The architecture test now requires that list, that it equals the merge rule's, and that
every entry exists.

### 2026-12-31: Ilmar's own list is proposed, not blocked (ADR-0053)

In Ilmar's own repository, a change to a path that only Ilmar's own list has is pushed as a
pull request and waits for the maintainer. The merge rule never merges it. This decision
still blocks what it lists for every target repository, and the operator's
`extra_safety_controls`: such a change is never pushed.

The condition for this, in "Revisit when", was that workflows of a pull request provably
get no secrets. §4 already requires that before any push, and workflow files stay blocked.

# ADR-0047: Revoking a trial or suspending while a loop runs, through a request the owner applies

- Status: Accepted (2026-11-29, maintainer approval on PR #171)
- Date: 2026-11-29
- Sources: none external · Findings: none (a design decision, not a research finding)
- Implements: #168 (design only; the implementation follows approval).
- Amends (by addition; no accepted text is edited):
  - **ADR-0012 level 1:** a second narrow request path beside ADR-0025's, for
    two instance-level requests. Every other mutating command still needs the
    instance lock.
  - **ADR-0041 §2:** `ilmar gate end-trial` reaches a running loop.
  - **ADR-0029 §3:** `ilmar suspend` reaches a running loop.
  - **ADR-0024 §4 and §5:** one event type, `instance.request_declined`, and
    its reason codes `stale`, `already-suspended` and `duplicate`.
- Builds on ADR-0012, ADR-0020, ADR-0024, ADR-0025, ADR-0029, ADR-0030,
  ADR-0041.

## Context and problem

During the Gate 1 trial (#93) on 2026-11-29, a supervised loop was running
under trial #5 and waiting between passes ("no eligible task"). Then:

- `ilmar gate end-trial --as obtuse8053` was refused with exit 3: "another
  coordinator holds this state directory's instance lock".
- `ilmar suspend` was refused in the same way.
- Only the kill switch stopped the loop (exit 78). Once it had stopped, both
  commands worked.

That is the design today, not a fault:

- `end-trial` and `suspend` write the store under the instance lock and a new
  fence (ADR-0041 §2, ADR-0029 §3, `cli_suspend.py`).
- `ilmar run --loop` holds that lock for its whole life, including the waits
  between passes (ADR-0012 level 1).

So neither command can ever reach a running loop. Yet:

- the Gate 1 runbook (§8.2) expects revocation to stop a running loop with
  exit 3 at its next check;
- `end-trial` itself prints "the trial loop stops at the next check";
- ADR-0041's command tests list "revocation … stop it";
- the runbook's "If anything unexpected: stop and suspend" cannot be followed
  during a run.

A person who wants a running trial to end today has one tool: the kill switch.
It is global, it is not attributed to anyone, and it records `kill-switch`
rather than the decision the person actually made.

## Considered options

1. **The command writes the store without the lock.** Rejected for the reason
   ADR-0025 gave for cancellation: store writes are fenced by the owner's
   epoch, which a command line does not hold. A second writer breaks level 1
   for the store itself.
2. **The command takes ownership over the fence.** It cannot get the lock
   while the loop holds it. Taking the store's epoch anyway would fence out a
   coordinator that may be in the middle of a journaled side effect, leaving
   work abandoned or quarantined. That is a crash used as a control. Rejected.
3. **The loop releases the lock while it waits between passes.** Rejected:
   another coordinator could start in the gap (level 1 is a whole-life lock),
   and it does not help during a pass, which can last as long as the agent
   timeout.
4. **Keep the kill switch as the only live stop and change the runbook.**
   Rejected by the maintainer on 2026-11-29 (#168): the kill switch is a
   blunt, unattributed stop, and `end-trial`'s own message would stay untrue.
5. **The command publishes a request; the running loop applies it under its
   own fence (ADR-0025's pattern).** **Chosen.**

## Decision

### 1. The commands

`ilmar gate end-trial --as NAME` and `ilmar suspend --as NAME --note TEXT`:

1. **Try the instance lock without blocking.** If it is free, act exactly as
   today: take ownership, write one fenced commit, exit 0. Nothing changes
   for a stopped instance.
2. **If the lock is held** (`InstanceLockedError`), do not wait and do not
   write the store. Instead:
   1. Open the store read-only (ADR-0024 §8) and check that the request can
      still mean something:
      - `end-trial`: a trial is unrevoked. Otherwise exit 3, as today. The
        request names that trial's `seq`.
      - `suspend`: no suspension is in force. Otherwise report it and exit 0,
        writing nothing.
   2. Publish one request file by section 2.
   3. Report what was requested and when it takes effect, and exit 0:
      "requested (q-…): the running loop applies it at its next check".
3. **If a request of that kind already stands,** report that request (id and
   actor) and exit 0 without writing. The first request wins, as in
   ADR-0025 §1a.

`--as` follows the same rule as an event's `actor.ref` (ADR-0024 §7,
`^[a-z][a-z0-9-]{0,31}$`). The note follows today's rule for `suspend`: cut
to 200 characters, printable text only (`cli_suspend.py`).

**Not through this path:** `ilmar resume`, `ilmar gate trial`,
`ilmar gate record` and `ilmar gate revoke` still need the lock. A suspended
loop has already stopped (exit 78), so `resume` never needs to reach a
running one. Granting or widening authority from outside the owner is
deliberately not offered.

### 2. The request files

The protocol is ADR-0025 §1a and §1b, unchanged, in a second inbox:

- **The inbox:** `<coordinator_root>/requests/operator/`, mode 0700, owned by
  the account that runs Ilmar, reached with `O_DIRECTORY | O_NOFOLLOW` at
  every level, never mountable into a sandbox
  (`WorkspaceLayout.check_mountable`). Any unsafe level makes the command
  exit 3 and the loop ignore the whole inbox, reporting why.
- **The final names** are fixed: `end-trial.json` and `suspend.json`. At most
  one request of each kind stands at a time.
- **Publishing:** a temporary file created with `O_CREAT | O_EXCL`, written,
  `fsync`ed, then hard-linked to the final name with `linkat`, which fails if
  that name exists. The temporary name is then removed and the directory
  `fsync`ed.
- **The content,** canonical JSON of at most 1 KiB:
  - a schema tag: `ilmar.end-trial-request/1` or `ilmar.suspend-request/1`;
  - the request id (`q-` and 32 random hex digits);
  - the actor label;
  - `end-trial`: the trial `seq` it revokes;
  - `suspend`: the note;
  - when it was written, for people only (ADR-0022, "Time").
- **Validation:** one read-only routine, as ADR-0025 §1b: a safe open, the
  `fstat` checks (regular file, owner, mode, size, link count), one bounded
  read, strict content. Anything that fails is "no request" with a reason,
  never an error that stops a pass.

The implementation generalises `core/cancel_inbox.py` so that both inboxes
share one audited routine. It does not copy it.

### 3. Applying a request: by the owner, between passes

- **Where:** only the loop applies operator requests, in two places:
  - in its check before every pass;
  - while it waits between passes. The wait becomes slices of at most five
    seconds on the monotonic clock. After each slice the loop reads the
    inbox (and the kill switch, which it already reads before each pass).
- **Not during a pass.** A pass that is running finishes, bounded by the agent
  and execution limits (ADR-0029), as ADR-0041 §4 already says for expiry.
  The store still refuses every new admission after the request is applied,
  through the existing checks (`check_trial`, suspension). The kill switch
  remains the way to stop a running agent at once.
- **How:** one fenced commit by the owner, under its current fence:
  - `end-trial`: if the trial in force is the one the request names,
    `instance.trial_revoked` with reason `trial-revoked`;
  - `suspend`: if nothing is suspended, `instance.suspended` with reason
    `operator-suspended` and the note as its detail.

  In both cases the actor is **human**, with the request's label as `ref`, and
  `data.request` is the request id, as a person's `execution.cancel_requested`
  already carries it (ADR-0025 §1). The person who decided is recorded, not
  the coordinator that carried it out. The store's rule that only a person
  changes a trial holds unchanged: the commit's actor is that person, and the
  only difference from today is who holds the fence.
- **Declined requests:** a request that no longer applies is never acted on:
  - `stale`: the named trial is not the one in force (it expired, was
    revoked, or another trial replaced it);
  - `already-suspended`;
  - `duplicate`: its request id is already recorded.

  The loop records `instance.request_declined`, with the decision and the
  request id, actor human, and then removes the file.
- **After a commit:** the loop removes the file, then runs its normal check.
  The existing rules then stop it: no trial in force gives exit 3;
  `operator-suspended` gives exit 78.
- **The stop is reported** with the request: "loop stopped: trial #5 revoked
  by obtuse8053 (q-…)".

### 4. Fencing

- Every durable step is a fenced commit by the owner, exactly as today.
- The command writes only its request file. Nothing in the store, the ledger
  or the outside world changes until the owner applies the request.
- A fenced-out coordinator (`FencingError`) applies nothing. Its pending
  files stay for the next owner.
- A file is deleted only after its event is committed. The request id is
  recorded, so applying the same file twice records it once (`duplicate`).
- A coordinator started later, with no loop running, applies a pending
  request in its first check, before any pass. A request therefore never
  outlives the loop it was meant for unnoticed.

### 5. Crash recovery

| Crash | Recovery |
| --- | --- |
| Command, while publishing | ADR-0025 §1a: an inert temporary file, or a complete request. |
| Loop, before the request is applied | The file is still there. The next check of this loop, or of the next coordinator, applies it. |
| Loop, after the commit, before the file is deleted | The request id is recorded. The file is declined as `duplicate` and deleted; nothing is recorded twice. |
| Loop, during a pass, with a request waiting | The pass's own recovery applies (ADR-0022). The request is applied at the next check. |

### 6. What does not change

- `--loop --trial` checks before every pass (ADR-0041 §4) and enforcement at
  every admission (ADR-0041 §5).
- The kill switch, its file and its suspension (ADR-0029).
- ADR-0025's cancellation inbox and its rules.
- Unattended operation stays disabled. Nothing schedules these commands.

### 7. Documentation

- `docs/operations/gate1-runbook.md` §8.2: revocation is applied after the
  current pass, or within about five seconds while the loop waits.
- The runbook's "If anything unexpected": `ilmar suspend` works during a run
  and takes effect after the current pass. Use the kill switch to stop a
  running agent at once.
- `end-trial` and `suspend` print which of the two paths they took.

## Tests the implementation must add

- **Command, lock free:** unchanged behaviour (existing tests still pass).
- **Command, lock held:** publishes exactly one valid request and exits 0;
  never opens the store for writing; a second submitter reports the
  standing request; `end-trial` with no unrevoked trial exits 3; `suspend`
  while suspended exits 0 without a file; an invalid `--as` or a
  non-printable note is refused.
- **Concurrency:** many concurrent submitters, one winner, every process
  reports the same request id and actor.
- **Inbox safety:** symlinked, foreign-owned, group-readable, hard-linked,
  oversized, malformed and mismatched entries are never applied, and are
  reported (the ADR-0025 suite, run against the new inbox).
- **Loop:** a request applied in the check before a pass and during a wait;
  the loop then exits 3 (revoked) or 78 (suspended) and reports the request;
  a request waiting during a pass is applied after it; `stale`,
  `already-suspended` and `duplicate` are declined and recorded.
- **Events:** the revocation and the suspension carry the human actor and the
  request id; `instance.request_declined` is registered and validated.
- **Fencing:** a fenced-out coordinator applies nothing and leaves the file.
- **Crash points:** each row of section 5.
- **Architecture:** only `cli_gate.py` and the request applier build a trial
  change; the inbox is never mountable.
- **Command test (integration):** a real trial loop waiting between passes
  is stopped by `end-trial` with exit 3, and by `suspend` with exit 78.

## Consequences

- Good: the Gate 1 runbook's revocation drill works as written, and
  `end-trial`'s message becomes true.
- Good: a person can stop a running loop with an attributed, specific
  decision instead of the global kill switch.
- Good: no new writer of the store; fencing and the instance lock keep their
  meaning.
- Bad: a second inbox to keep safe. Sharing ADR-0025's audited routine keeps
  the new surface small.
- Bad: a request waits for the current pass, up to the agent timeout. The kill
  switch stays the immediate stop.

## Revisit when

- Remote or multi-user operation is designed: requests would then need their
  own authentication, as ADR-0025 also notes.
- A request needs to take effect inside a pass; that would need ADR-0025's
  safe points and lease rules.

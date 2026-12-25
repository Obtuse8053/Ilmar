# ADR-0048: Correction attempts: let the agent fix a change whose checks failed

- Status: Proposed
- Date: 2026-12-25
- Sources: [R1], [R2], [R3] · Findings: F-006, F-009
- Issues: #14 (attempt handoff and legible verification output)
- Would amend: ADR-0021 (failure table: `REJECTED_CHECKS_FAILED` is never
  retried), ADR-0022 (no attempt runs the agent after any attempt froze a
  candidate: I3), ADR-0018 (of a check's output, only a digest and the last
  error line are kept)

## Context and problem

When Ilmar's own checks fail on a candidate, the execution ends as
`verification-failed`. The agent never learns which check failed, and nothing
tries again. A person has to read the evidence and start over, and even the
evidence holds only a digest of the output and its last error line.

A failing test is the most common and most useful feedback there is. Without
it, Ilmar finishes only the tasks its agent gets right the first time.
Self-improvement depends on this more than on any other single step.

#14 asks to give a retry the failing output. That cannot be built as written:
no retry follows a failed check. The rule is deliberate: ADR-0021 calls a
failed check deterministic, and ADR-0022's invariant I3 forbids running the
agent after any attempt froze a candidate. Changing it needs this decision.

## Considered options

1. **Keep the rule.** Simple and safe. A person repeats every near miss.
2. **Tell the agent to run the tests itself.** It may already do so, inside its
   sandbox. That helps, but its environment is not the verification sandbox,
   and what it reports is not evidence. Useful beside this decision, not
   instead of it.
3. **Continue in the same workspace and sandbox.** Cheapest for the agent, but
   it breaks the rule that a sandbox is never reused, and the freeze guarantee.
   Rejected.
4. **A new attempt that starts from the rejected candidate (proposed).** The
   sandbox, workspace, reservation and candidate are all new. Only two things
   carry over: the rejected change, and a bounded extract of the output.

## Decision

Proposed, not in force until the maintainer accepts it.

### 1. When

- Only after `REJECTED_CHECKS_FAILED`. A candidate rejected for a secret, a
  protected path or CI configuration still stops for a person.
- `[agent] max_corrections`: default **0** (today's behaviour), at most 2.
- A correction is an ordinary attempt. It counts towards the limit of 3
  attempts, takes its own budget reservation and waits for the ordinary
  backoff. It is not a new execution.
- Never while a cancellation, suspension or kill switch is in force.

### 2. What the agent starts from

- A fresh checkout of the **same base revision**, to which Ilmar applies the
  rejected candidate's changes from its own repository, uncommitted. Nothing is
  read from the old workspace.
- The new candidate is again one commit on that base. So the protected-path,
  secret and check-influencing rules see **everything** that differs from the
  base, including what the first attempt did.

### 3. What the agent is told

- Which required checks failed, their exit codes, and the last 16 KiB of each
  one's output, at most 48 KiB together.
- The output is the candidate's own and is not trusted. It is redacted like
  every log, marked as data in the instructions, and used for nothing else: no
  decision in Ilmar reads it.
- The task itself is repeated unchanged, with a sentence that the checks must
  be satisfied by fixing the change, not by weakening them.

### 4. What does not change

- **Verification starts from zero** for every candidate. No result carries
  over, and nothing is published unless its own full verification passes.
- The frozen candidate of the failed attempt and its evidence are kept.
- A candidate that changes tests is still marked for human review.
- People merge.

### 5. ADR-0022's I3, restated

The agent never runs **in an attempt** after that attempt froze a candidate.
Before a correction starts, the previous attempt's sandboxes must be confirmed
gone, its spend settled and its verdict on record.

## Consequences

- Good: Ilmar can finish tasks that need a second try.
- Good: off by default, so nothing changes until a person sets it.
- Bad: up to three agent runs for one task, so up to three reservations.
- Bad: an agent shown a failing test may be drawn to weaken the test. §2 and
  the review rule catch the change, but only a person can judge it. The
  review label should say how many corrections there were.
- Bad: recovery has new crash points, between the failed verdict and the new
  attempt. Each needs a test.

## Tests required

- Default 0: a failed check ends the execution, as today.
- With 1: a candidate that fails and is then corrected is published, and its
  evidence names the attempt. A second failure ends as `verification-failed`.
- A secret, protected path or CI change never gets a correction, including one
  introduced by the first attempt and kept by the second.
- The output is bounded, redacted, and never decides anything.
- A crash at every new boundary; cancellation, suspension and the kill switch
  between the attempts.
- The budget refuses a correction it cannot reserve.

## For the maintainer to decide

1. Accept the principle: an attempt after a failed check?
2. The limits: default 0, at most 2, 16 KiB per check?
3. Before or after Gate 2? Recommended: build it now, off, and switch it on in
   supervised mode first. It needs no paid run to test.

## Revisit when

- Supervised runs show how often a correction succeeds, and what it costs.
- A correction weakens a check and the review rule does not flag it.
- Self-hosting (Gate 3) is planned: a correction on Ilmar's own code may need
  stricter limits.

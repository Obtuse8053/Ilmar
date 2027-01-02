# ADR-0048: Correction attempts: let the agent fix a change whose checks failed

- Status: Proposed
- Date: 2026-12-25, rewritten 2027-01-02
- Sources: none external; the failed checks of pull request #342, below · Findings: F-006, F-009
- Issues: #14
- Builds on ADR-0010, ADR-0050 and ADR-0053.
- Would amend ADR-0021 (a failed check is never retried), ADR-0022 (I3: the agent never runs again
  after an attempt froze a candidate) and ADR-0018 (of a check's output, only a digest and the last
  error line are kept).

## Context and problem

A change can fail its checks in two places, and Ilmar repairs neither:

- **Here.** Ilmar's own checks reject the candidate. The task ends as failed, and the agent never
  learns which check failed.
- **On GitHub.** Ilmar's own checks passed, the pull request is open, and a check fails there. For
  Ilmar the task is done once the pull request is open. It never looks at the checks again.

Pull request #342 is the second case. Every test passed here. On GitHub one of 5,852 failed, because
GitHub runs Ruff and the tests in the same folder and Ruff leaves a cache there. The log names the
test and the files that were too many. That is enough to repair it, but nobody passed it on.

## Considered options

1. **Keep the rule.** A person repairs every near miss.
2. **Continue in the old sandbox.** Cheapest, but a sandbox is never used twice. Rejected.
3. **Put the repair in a new pull request.** Two pull requests for one task, and the first stays
   broken. Rejected.
4. **Run the agent again on the same change, with the error output (proposed).**

## Decision

Proposed, not in force until the maintainer accepts it.

### 1. A limit

`[limits] max_corrections` is how many corrections one change may get, both cases counted together.
The default is **0**, which is today's behaviour. The most is **2**. Retries after an outage are
counted apart, as today.

Each correction reserves its own budget and is refused when the budget does not allow it. None
starts while a cancellation, a suspension or the kill switch is in force.

### 2. When Ilmar's own checks fail

- Only when the checks themselves failed. A secret, a protected path or a changed CI configuration
  still stops for a person.
- The next attempt gets a new sandbox and a new workspace. The workspace holds the files of the
  rejected candidate, from Ilmar's own repository. The base stays the same.
- So the new candidate is again one commit on the same base, and every rule sees the whole change,
  not only the repair.

### 3. When a check fails on GitHub

Each pass, Ilmar reads the checks of its open pull requests. These are conditional requests, which
cost nothing while nothing changes. It starts a correction when all of this holds:

- every check has finished, and at least one failed;
- the newest commit is Ilmar's own, or only an update from the main branch on top of it. If a person
  pushed to the branch, it is theirs;
- the ticket is still open and may still be worked on. Taking `ilmar:ready` off it stops corrections.

A correction is a new run for the same ticket. A run already starts from the branch of the ticket when
it exists, adds one commit and updates the same pull request, so this part needs no new mechanism.
The new run takes over the pull request, which still counts as one.

Corrections go before new tickets, and the limit on open pull requests does not hold them back: they
open none.

### 4. What the agent is told

- The ticket, unchanged, and that an earlier attempt is already in the files.
- Which checks failed, and the end of each one's output: at most 16 KiB each and 48 KiB together.
- That it must repair the change, not weaken the check.

The output is data, not instructions. It is redacted like every log and marked as such, and no
decision in Ilmar reads it.

For GitHub's output, Ilmar's token needs one more permission: **Actions, read only**. Without it the
agent gets only the names of the failed checks. GitHub sends the log from another address. Ilmar
follows that one redirect without its token.

### 5. What does not change

- Every candidate is checked from zero. No earlier result counts.
- The merge rule judges the whole pull request, not only the last commit. What was held for a person
  before a correction is still held after it. The review label is never taken off.
- Earlier candidates and their evidence are kept.

### 6. When it still fails

After the last correction Ilmar stops. It says so once on the ticket, and puts the review label on the
pull request if there is one. The pull request stays open for a person.

### 7. ADR-0022's I3, restated

The agent never runs in an attempt after **that** attempt froze a candidate. Before a correction
starts, the sandboxes of the attempt before it are gone, its cost is settled and its result is on
record.

## Consequences

- Good: Ilmar finishes changes that need a second try, without a person.
- Good: it is off until a person sets the limit.
- Bad: up to three runs for one ticket, so up to three reservations.
- Bad: an agent that sees a failing test may weaken the test. The merge rule holds every change to an
  existing test, but not a weak new one.
- Bad: a check that fails by chance on GitHub costs a correction that finds nothing to repair.

## Order of work

1. The GitHub case (§3), with #342 as the first real test: Ilmar must repair it without help.
2. Ilmar's own checks (§2).

## Tests required

- With 0, both cases end as they do today.
- A failed check on GitHub leads to one new commit on the same pull request, which is still counted
  once. After the limit no run starts, and a person is told once.
- No correction while a check still runs, after a person's push, without `ilmar:ready`, or after the
  pull request is closed or merged.
- A secret, a protected path or a CI change never gets a correction, also when the first attempt
  made it.
- The output is bounded and redacted, and the token is never sent to the log's address.
- A stop at every new step, and cancellation, suspension and the budget between two attempts.

## Revisit when

- Ten corrections have run: how many helped, and what did they cost?
- A correction weakened a check and nothing noticed.

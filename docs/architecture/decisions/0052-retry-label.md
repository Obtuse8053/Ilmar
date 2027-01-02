# ADR-0052: A label on the issue asks Ilmar to try a failed task again

- Status: Accepted (2026-12-27, maintainer approval on PR #226)
- Date: 2026-12-27
- Sources: none external · Findings: none (a design decision)
- Issues: #225
- Amends (by addition): ADR-0021 ("a failed task is never started again") and
  ADR-0031 §3, which made release possible for blocked tasks only.

## Context and problem

A task with a failed execution is finished for Ilmar. That is deliberate: a
failure that is not worth an automatic retry should not cost money again on its
own. But a person may well decide to try again, for example after the cause was
fixed. Today there is no way to say so: `ilmar blocked release` covers blocked
tasks only, so the person has to copy the issue.

## Considered options

1. **Copy the issue.** No code. Loses the discussion and has to be done by hand
   every time.
2. **A host command, like `blocked release`.** Small, but needs a terminal on the
   machine that runs Ilmar.
3. **A label on the issue (proposed).** Done where the task lives. Ilmar already
   starts paid work because of a label there.

## Decision

### 1. The label

The tracker adapter gets `retry_label`, by default `ilmar:retry`. It must differ
from the adapter's other labels.

### 2. When it counts

Only for a task that is otherwise eligible (open, ready, neither excluded nor
claimed) and that nothing but failed, unblocked executions holds back. Then Ilmar:

1. removes the label and confirms that it is gone;
2. records, in one fenced commit, a person's release of those executions, with an
   event that names the label and, where the tracker reports it, who added it;
3. lets the ordinary pick treat the task as any other.

If the label cannot be removed, nothing is recorded. A crash between the two
steps loses the request, and the person adds the label again. Either way one
label gives at most one new execution.

### 3. No retry that nobody asked for

Claiming a task removes the label too. A label found after a failure was
therefore added after that execution began.

### 4. What it does not cover

Blocked tasks keep their claim and need `ilmar blocked release` or `abandon`.
Cancelled and published tasks, and failures whose cleanup is unfinished, are not
touched by the label.

### 5. What does not change

The retry is a new execution with its own reservation and attempt limit. Budgets,
suspension, the kill switch, trial and mode limits apply. Ilmar's note on a failed
task says how to ask for a retry.

## Consequences

- Good: a retry takes one click, with no terminal and no copy.
- Bad: whoever may label issues can cause a further paid run. That takes triage
  access or higher, the same that lets someone mark a task ready.
- Bad: a label left on an issue while its execution is running is removed, not
  queued.

## Revisit when

Retries are asked for often enough that their cause should be handled by Ilmar
itself, or a tracker without labels is added.

## Amendments

### 2027-01-02: the label also counts after failed corrections (ADR-0048)

A task whose change request still fails its checks may get a few corrections (ADR-0048). When the
last of them ends in a failure, Ilmar gives the task back. The label did nothing then, because the
task is published (§4). The only way on was a copy of the issue and a second change request, which
is what this label is there to avoid.

1. **The label counts there too,** when the change request is still open and corrections are on
   (`max_corrections` above 0). Ilmar takes the label and records the release as in §2.
2. **Ilmar then corrects the same change request again,** if its checks still fail. Runs up to the
   released one no longer count, so one label allows up to `max_corrections` further runs, each with
   its own reservation. This is the one exception to "one label gives at most one new execution".
3. **Everything else in §4 stays.** A published task without a failed correction, one whose change
   request is closed, and a cancelled task are not touched. A run that was refused because of a
   secret, CI configuration or a protected path still ends the corrections.

- Good: a person who has corrected the issue's text can let Ilmar go on with one click.
- Bad: a label can cost up to `max_corrections` runs instead of one.
- Bad: as before, the label waits while new work may not start, for example while the limit on
  open change requests is reached.

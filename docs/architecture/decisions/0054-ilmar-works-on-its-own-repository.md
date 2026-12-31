# ADR-0054: Ilmar works on its own repository

- Status: Accepted (2026-12-31, maintainer approval on PR #261)
- Date: 2026-12-31
- Sources: none external · Findings: none (a design decision, not a research finding)
- Issues: #98 (Gate 3), #19, #111 (gateway)
- Builds on ADR-0030, ADR-0050 and ADR-0053.
- Amends: ADR-0030 §5 and ADR-0050 §2, which refuse Ilmar's own
  repository, and ADR-0013 (one more condition for a task).

## Context and problem

Gate 3 is accepted: on a disposable copy, Ilmar improved its own code, and the changes
were merged and installed by rule. Its loop still refuses the real repository, so a
person carries every good change over by hand. ADR-0030 §5 asks for two things before
that ends: the gate, and the maintainer's separate approval. This decision is the second.

The real repository differs from the copy in one way that matters: **it is public.**
Anyone can open an issue there. The `ilmar:ready` label needs the maintainer, but the
author of an issue can change its text after it was labelled.

## Considered options

1. **Stay on the copy.** Safe, but the copy and the real code drift apart, and a person
   keeps moving changes.
2. **Merge without a person from the first day.** Fastest, but the first mistakes in the
   new setup would land in `main`.
3. **Five tasks with the maintainer, then by rule.** **Chosen.** ADR-0050 §2 already asks
   for five attended executions in every new repository.

## Decision

### 1. Five tasks with the maintainer

- Ilmar runs in `manual` mode, one pass at a time (`ilmar run --once`), started by the
  maintainer or on the maintainer's word.
- It opens pull requests in the real repository. **The maintainer merges or closes each
  one.** `ILMAR_MERGE` stays off.

### 2. Then by rule

If the maintainer merged all five without correcting them, the maintainer may:

1. record the gates for the real repository, citing Gate 3's evidence;
2. start Ilmar in `autonomous` mode;
3. turn on `ILMAR_MERGE` and the install timer.

From then on ADR-0053 applies as it did on the copy. Routine changes merge and install by
themselves; listed paths, changed tests and red CI wait for the maintainer.

If one of the five needed a correction, its cause is fixed first, and another task takes
its place.

### 3. Whose tasks Ilmar takes

Ilmar takes a task from its own repository only if the issue was **written by an account
on a list in the configuration**, as well as labelled. It checks this when it lists tasks,
when it claims one, and before it publishes. Someone else's idea is still welcome: the
maintainer writes it as a new issue.

### 4. What is refused

- Its own repository without `self_repository = true`, in every mode. Today `manual` mode
  accepts that, and Ilmar's own protected paths would then be missing.
- Its own repository without the list of section 3, in every mode.
- Its own repository without the model gateway, in every mode. #111 asks for the gateway
  before self-hosting, and `manual` mode can run without it.
- `supervised` mode, trials and rehearsals on its own repository, and every fork of it,
  as today.

### 5. The setup

- **Its own instance:** a new store, so no record or count of the copy carries over. The
  checks and images are those of Gate 3; they stand in for ADR-0049's setup.
- **One at a time:** the copy's instance is stopped first. Both would spend from the same
  workspace limit.
- **Its own GitHub token,** for this repository only: contents, issues and pull requests.
  No access to workflows, variables or administration. The maintainer creates it.

### 6. Going back

Turning `ILMAR_MERGE` off stops merging. The kill switch, `ilmar suspend` or revoking the
gate stops Ilmar. None of them needs an approval.

## Consequences

- Good: after five pull requests, a person decides only about what the rule holds back.
- Good: little to build: one check on the author, three refusals made narrower, and three
  new conditions for `manual` mode.
- Bad: a mistake that no test covers can land in the real `main` and be installed. The
  installer undoes a version that does not start, not one that works wrongly.
- Bad: five attended tasks show little about harder work, as Gate 3's own evidence says.
- Bad: anyone can post a comment that looks like another instance's claim, and so make
  Ilmar skip a task. It loses time, not safety.
- Bad: Ilmar's pull requests carry the maintainer's account, as on the copy.

## Tests required

- An issue by another author is not listed, claimed or published, labelled or not.
- Ilmar's own repository is refused in each case of section 4, by its ID and by its name.
- The `autonomous` record for it needs five finished attended executions; a fork gets none.

## Revisit when

- a merged change had to be undone: turn merging off, then decide what was missing;
- others contribute regularly: a separate account for Ilmar;
- it runs well: let Ilmar propose its own tasks.

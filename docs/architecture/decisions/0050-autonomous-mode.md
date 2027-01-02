# ADR-0050: Autonomous mode: supervised restarts without a person present, behind Gate 2

- Status: Accepted (2026-12-26, maintainer approval on PR #216)
- Date: 2026-12-26
- Sources: none external · Findings: none (a design decision, not a research finding)
- Issues: #96 (Gate 2), #95 (restarts), #111 (gateway)
- Builds on ADR-0029, ADR-0030, ADR-0031, ADR-0033, ADR-0037, ADR-0039,
  ADR-0040, ADR-0043, ADR-0044, ADR-0046, ADR-0047 and ADR-0049.
- Amends (by addition):
  - **ADR-0030:** `autonomous` becomes a mode. Its condition "ADR-0032" is met by
    ADR-0037's sidecar, which replaced the shared gateway; ADR-0032 stays reserved.
  - **ADR-0043 §3 and ADR-0044 §3:** what a rehearsal lifts for a limited time,
    this mode allows permanently, once its gate is recorded.
  - **ADR-0040 §2, ADR-0029 §8 and ADR-0024 §4** (technical, added with the
    code): schema 11 admits the mode in `gate_record` and adds `gate_review`;
    the event `instance.gate_reviewed` with reason `gate-reviewed`.

## Context and problem

After Gate 1, Ilmar can run in a loop, but a crash leaves it down until a person
starts it. The Gate 2 rehearsals (ADR-0046) show restarts, a provider outage, the
workspace limit and the kill switch without a person acting. Nothing yet says
what a passed Gate 2 allows. Without that, every rehearsal ends and Ilmar stops.

"Unattended" must mean that nobody has to be present for Ilmar to be **safe**. It
does not mean that nobody decides.

## Considered options

1. **Lift the rehearsal's limits.** A rehearsal without an end is a permanent
   authorization that never went through a gate. Rejected.
2. **Allow restarts in `supervised` mode.** The same word would then mean two
   levels of trust, and existing Gate 1 records would silently gain one. Rejected.
3. **A mode of its own, with its own record for each repository.** **Chosen.**

## Decision

### 1. When the loop runs

`ilmar run --loop` runs in `autonomous` mode only if all of these hold. Each is
checked at the start and before every pass; if one fails, Ilmar exits 3 and is not
restarted.

- an active Gate 1 **and** an active Gate 2 record in this instance's store, both
  for the configured repository's immutable ID and the pinned agent version;
- the gate review is not overdue (section 3);
- the model is reached through the gateway only. The environment route is refused;
- `gateway_egress_network` names a network other than Podman's default one;
- `[budget]` with a daily limit, a monthly limit, and the attested workspace cap;
- credentials come from systemd's encrypted credentials;
- `[supervisor] enabled = true` without `rehearsal`;
- at least one protected safety control and one required check.

`ilmar run --once` stays unchanged, and so does every limit of the start log.

### 2. Which repositories

- **One record for one repository.** Each instance has its own store, so a record
  can never cover a second repository.
- **The dedicated test repository first,** on the evidence of the rehearsals.
- **Another repository** needs a setup approved under ADR-0049 and at least
  **five** finished executions there in manual or supervised mode, whose pull
  requests a person has merged or closed. Ilmar counts these from its own store.
  The person cites the same Gate 2 evidence and records the gate for that
  repository.
- **Never Ilmar's own repository or a fork of it.** That is Gate 3 (#98).

### 3. The record expires unless a person looks

A Gate 2 record is valid for **90 days**. `ilmar gate review --as NAME` extends it
by 90 days from that day. It shows what happened since the last review:
executions, spending, suspensions and rejected candidates. Ilmar announces an
approaching end in its log from 14 days before.

### 4. When nobody is there

- **Every suspension stays until a person resumes it.** Ilmar never resumes
  itself, also not after an outage has passed or a new day has begun.
- **It waits when reviews pile up.** While **three** of its pull requests are open
  in the repository, Ilmar takes no new task. This is a wait, not a suspension,
  and it ends as soon as one is merged or closed.
- **It says when it stops.** A suspension is written to the log and shown by
  `systemctl --user status`. A notification to the person is a separate decision.

### 5. What it never does

It merges nothing, changes no protected safety control or CI configuration,
raises no limit, extends no record and starts no other instance.

### 6. Going back

As ADR-0030 §4: a lower mode, `ilmar gate revoke`, `ilmar suspend` and the kill
switch work at once and need no gate. Revoking the Gate 1 record ends Gate 2's
effect as well.

## Consequences

- Good: after one approval for each repository, a person reviews pull requests,
  resumes suspensions and confirms the gate four times a year. Nothing else.
- Good: no existing record or configuration gains any right.
- Bad: an outage in the night stops the work until a person resumes it.
- Bad: five attended executions for each new repository cost time and money.
- Bad: the workspace cap is shared by all instances. Ilmar's own monthly limits
  are counted for each instance, so their sum can be higher than the cap.

## Tests required

- Each missing condition of section 1 gives exit 3 with its reason, at the start
  and before a later pass; systemd does not restart it.
- A record for another repository, agent version or mode is not accepted; a trial
  or a rehearsal never counts as a record.
- Fewer than five finished executions, or an open pull request among them, refuses
  the record for another repository.
- An overdue review stops the loop at the next check; a review needs a person.
- The third open pull request makes Ilmar wait; closing one lets it continue.
- The fake-provider soak runs in this mode, 200 lifetimes over five seeds.

## Revisit when

- a suspension for an outage turns out to be the main reason why Ilmar stands
  still: then a bounded automatic retry deserves its own decision;
- several instances share one workspace cap in earnest;
- Gate 3 (#98) is prepared.

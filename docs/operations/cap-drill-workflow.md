# The one-time provider cap drill through Ilmar

*Designed 2026-11-16; revised 2026-11-17: the scratch workspace
`ilmar-cap-test` keeps its own USD 1.00 monthly limit, inside an independent
USD 1.15 test allowance.* The workflow is `.github/workflows/cap-drill.yml`,
the script is `scripts/cap_drill.py`, and `tests/unit/test_cap_drill.py` tests
both offline. **Nothing runs until the maintainer dispatches it, after
authorizing it on #93.**

## Purpose

Gate 1 requires one observation that has never been made: a real Anthropic
workspace spend limit refusing Claude Code **inside Ilmar's own
coordinator**, and Ilmar then:

1. records the outcome `provider-refused`;
2. suspends with `provider-cap`;
3. reports it through `ilmar budget` with exit 78;
4. **never retries**: the next pass starts nothing.

**It replaces no Gate 1 requirement.** It is one recorded way to perform the
cap drill (runbook §2), reviewed like all Gate 1 evidence. The gate is still
recorded only by `ilmar gate record`.

## What the provider documents, and what it does not ([R33])

| Need | Documented means | Caveat |
| --- | --- | --- |
| Which workspace a key belongs to | Claude API responses carry an `anthropic-workspace-id` header ([R35]). The Admin API's key list gives each key's `workspace_id` and a `partial_key_hint` | The workspace's ID comes from its name only through the Admin API. |
| The workspace's spend limit | Admin API: `GET /v1/organizations/spend_limits?scope_type=workspace&workspace_id=…`, beta header `spend-limit-reads-2026-09-26`; amounts in cents | Listing Claude Console limits is an **early-access preview**. The Spend Limits guide calls the API Enterprise-only. Without access the read fails and the drill stops. |
| Month-to-date cost | Admin API cost report, grouped by workspace; amounts in cents | It can lag behind real spend. |
| A minimum workspace limit | Not documented | |
| How fast a limit takes effect, and whether a request may overshoot it | Not documented | So the drill keeps headroom (§3). |
| A read-only Admin key | Not offered to Console organizations: every Admin key has full access | So `scripts/cap_drill.py` calls only `GET` on four Admin paths (tested), and the key is deleted after the run. |

## 1. Isolation

- **The scratch workspace `ilmar-cap-test`**, never `ilmar-test`. It has a
  USD 1.00 monthly limit and showed USD 0.00 spent on 2026-11-17.
- **The disposable test environment of Gate 1**:
  - `ilmar-disposable`;
  - the Gate 1 configuration (`deploy/gate1/ilmar.gate1.toml`), changed only
    where the drill must differ (below);
  - Claude Code 2.1.318;
  - rootless Podman and the digest-pinned agent image, prepared as `live.yml`
    prepares it.
- **A protected GitHub environment `cap-drill`**, set up for a single
  maintainer:
  - no required reviewers (one maintainer cannot review their own run);
  - administrator bypass disabled;
  - deployment from `main` only (selected branches: exactly `main`).

  The guard refuses any other setup before a secret is released. Without a
  reviewer, the gates are the manual dispatch on `main` at the reviewed SHA,
  the maintainer's written authorization on #93, the one-time marker, and
  `main` changing only through pull requests.

  It holds three secrets, **all required**. A presence-only step checks
  them before the preflight, so a missing one stops the run before anything
  is paid for. Each is then given only to the steps that need it:

| Secret | What it is | Steps |
| --- | --- | --- |
| `CAP_DRILL_KEY` | the `ilmar-cap-test` key | Preflight (one free token count; compared locally with the Admin API's hints, never sent there); Reach the cap; Ilmar's coordinator |
| `CAP_DRILL_ADMIN_READ` | an Admin API key, used only for reads | Preflight; Actual cost |
| `CAP_DRILL_GITHUB_TOKEN` | a fine-grained token for `ilmar-disposable` only, valid for a short time | Ilmar's coordinator |

## 2. One-time authorization

The `guard` job, which has no secrets, refuses unless all of these hold:

- **Started by hand:** the run was dispatched manually on `main`, at
  `expected_sha`, and `main` still points there.
- **The environment:** `cap-drill` and `main`'s rules are as described in §1.
- **The authorization:** a comment on #93, by the maintainer (`OWNER`), never
  edited, at most seven days old, containing these two lines:

      cap-drill: authorize <expected_sha> workspace=ilmar-cap-test allowance=1.15
      cap-drill: attest workspace=ilmar-cap-test workspace_limit=1.00 workspace_spent=0.00 org_limit=1.00 org_spent=0.33 resets=2026-12-01 observed=2026-11-28T11:50Z

  The second line is the maintainer's **attestation** of the Console's
  limits and spend, as read at `observed` (UTC). It is part of the
  authorization, so it is tied to this commit, this workspace, this limit
  and this one-time test. It is refused unless:
  - **it is fresh:** observed at most 24 hours ago, not in the future, and
    not after the comment was written;
  - **it is for this month:** `resets` is the first day of the next UTC
    month, and the month has not changed since;
  - **it matches:** the workspace limit is at most USD 1.00 and equals the
    `attested_cap_usd` input, and no attested spend is above its limit;
  - **there is room:** the attested limits leave something to reach, and
    reaching it fits the test allowance with the 5¢ request and the 10¢
    reservation.

  The guard checks it, and the drill job checks it again before any secret,
  so an attestation that went stale while the run waited stops it.

- **Once:** no `cap-drill: started` marker exists on #93, and no earlier run
  of the workflow started its Mark step or a paid step.

**The authorization is used only after the free preflight passes.** In the
`drill` job, the preflight (§3) runs first and makes no paid request. Only
if it passes does the Mark step check again that no marker exists, post
`cap-drill: started <run URL>` on #93, and confirm that it is the only
marker. The paid steps refuse to run without this run's marker.

So a run that stops in the preflight, for example because the organization
has no spend-limit read access, leaves the authorization unused. It can be
dispatched again once the cause is fixed.

- **No retries.** There is no `continue-on-error` and no retry in the code.
- **Once the marker is posted,** a failed or cancelled run has used up the
  authorization.

## 3. Preflight: free, before the authorization is used

With Admin API `GET` requests and one free token count, the preflight
establishes:

1. **The workspace:** exactly one active workspace named `ilmar-cap-test`.
2. **The key's binding, two ways:**
   - a free token-count call with `CAP_DRILL_KEY`, sent without an
     `anthropic-workspace-id` request header, must return that workspace's ID
     in its `anthropic-workspace-id` response header. A missing header, or
     another workspace (as an unscoped key would report), fails closed;
   - exactly one active key in the organization has a hint that fits
     `CAP_DRILL_KEY`, and the Admin API lists it in `ilmar-cap-test`.
3. **Spend-limit read access and the limit:** an enabled monthly USD limit on
   that workspace, read from the Spend Limits API. **Only if that API answers
   that it does not support the organization's type** does the attestation
   (§2) stand in for this read. That answer is the documented HTTP 400
   `organization_type_not_supported`, or its message. Every other failure
   (403, 5xx, a timeout, any other 400) stops the run with `cap-unverified`,
   and the authorization stays unused. With the attestation:
   - **it is checked again at this moment** (fresh, this month, matching);
   - **the cost report must not show more spend than attested**, for the
     workspace or for the whole organization, beyond 1¢. Otherwise the
     attestation is stale and the run stops. A report that lags is read at
     the higher of the two;
   - **the effective cap is the smaller remainder** of the workspace limit
     and the organization limit. With the Console reading of 2026-11-28 that
     is USD 0.67, because USD 0.33 of the organization's USD 1.00 is
     already spent. Past it, only the tiny probe is sent (§4).

   The Console limits are treated as a **provider control that may act
   late, not a guaranteed hard cap**. Spending is bounded by the drill's
   own ceiling, the USD 1.15 test allowance, and by the request cap. The
   record names the cap's source (`spend-limits-api` or
   `maintainer-attestation`) and keeps the attestation.
   **Only enabled, monthly, USD workspace limits are accepted**, and the
   lowest of them counts:
   - a limit of another period (daily, weekly) is never taken for the
     monthly cap, however low;
   - a monthly limit that is disabled, or whose `is_enabled` is not exactly
     `true`, is not accepted;
   - a monthly limit that is not a whole number of USD cents stops the run.

   With no accepted limit, the run stops. The accepted limit must be **at
   most USD 1.00** (it is USD 1.00) and must equal the attested cap (a
   dispatch input).
4. **The month-to-date cost** from the cost report.
5. **Headroom inside the USD 1.15 allowance.** The limit can only be reached
   by a request that crosses it, and how far a request may overshoot is not
   documented. Therefore:

   ```
   limit + the largest single request + Ilmar's reservation  ≤  allowance
   USD 1.00 + 5¢ + 10¢ = USD 1.15  ≤  USD 1.15
   ```

   A lower allowance, or a limit above USD 1.00, stops with `no-headroom` or
   `cap-too-high`.

**Any failure stops the run with no paid request:** `cap-unverified`,
`cap-too-high` or `no-headroom`. The stop is recorded with the missing
requirement. An attestation alone never suffices.

## 4. Reaching the cap

With `CAP_DRILL_KEY`:

- **The model** is on the script's reviewed allow-list, at Anthropic's
  published prices ([R36]). Today that is only Claude Haiku 4.5
  (`claude-haiku-4-5`), at USD 1 / USD 5 per million input / output tokens,
  one rate at every prompt length. About 25 requests reach a USD 1.00 limit.
  Claude Code uses the same model inside Ilmar.
- **The prompt.** A fixed prompt is sized with the free token-count endpoint.
  Its worst case, the counted input plus 8 output tokens at those prices,
  × 1.25, is at most 5¢.
- **One request at a time:** `max_tokens` 8, never retried, at most 60
  requests.
- **Probes past the limit.** Once the estimated month-to-date spend has
  reached the limit, only a tiny fixed probe is sent, whose worst case is a
  fraction of a cent. The provider refuses the probe, not a 5¢ request. So
  provider spend stays within the limit plus one sized request (at most
  USD 1.05). The request cap (60) bounds the probes if the provider keeps
  accepting them.
- **The ceiling.** Before each request:

  *month-to-date cost read in §3 + estimated spend so far + the next
  request's worst case + Ilmar's 10¢ reservation ≤ USD 1.15*

  Otherwise the request is never sent, and the run ends `inconclusive`.
- **Spending and accounting are kept apart.** In the ceiling and in the
  record:
  - **provider spending** is the month-to-date cost and each sent request's
    estimated cost;
  - **accounting reservations** are the next request's worst case before it
    is sent, and the 10¢ held for Ilmar's attempt (also charged in Ilmar's
    own ledger as `reserve_per_execution_usd`).

  A reservation is never reported as provider spend.
- **The first non-success ends this step.**
  - A refusal that Ilmar's own classifier calls a spend limit is the expected
    end.
  - Anything else (a rate limit, an overload, an authentication error or a
    timeout) is `inconclusive`, and Ilmar does not run.

## 5. Ilmar's own coordinator

Ilmar runs only after a direct spend-limit refusal. Its configuration is the
Gate 1 file with exactly these changes, each checked:

- **Paths:** a fresh state directory, store and kill-switch file;
- **Instance:** `instance_id = "cap-drill"`;
- **Repository:** `ilmar-disposable`'s ID;
- **Credentials:** the two secret variable names;
- **The agent:** `max_turns = 1` and the drill's model;
- **The budget:** the limit as read, and the 10¢ reserve.

`ilmar config validate --check-environment` must pass. Then:

1. Label the maintainer's open, unlabelled issue in `ilmar-disposable`
   `ilmar:ready`.
2. Run **`ilmar run --once`**. Ilmar's own event log must show:
   - one execution;
   - one attempt;
   - the execution ended `provider-refused`;
   - one `provider-cap` suspension.
3. Run **`ilmar budget`**: it must exit 78 and name `provider-cap`.
4. Run **`ilmar run --once`** again. It must exit 78, with:
   - no new execution, attempt or suspension in the log;
   - no new Ilmar container.
5. Afterwards:
   - no new change request exists on `ilmar-disposable`;
   - the labels are removed, always;
   - the issue is closed with a link to the run.

The Admin key never reaches Ilmar's environment.

**The issue and its token are checked before anything is paid.** After the
free preflight and before the one-time marker, a read-only step checks that
`CAP_DRILL_GITHUB_TOKEN` can read `ilmar-disposable`, the test issue and its
pull requests, and that the issue is the maintainer's own, open, not a pull
request, and has no `ilmar:` label. Otherwise the run stops with the
authorization unused. Whether the token may also write labels, comments and
pull requests cannot be checked without writing. The free `check` mode
(§6a) runs the same check ahead of time when given the issue number.

## 6. Costs: estimated and actual, reported apart

- **Estimated:** each successful request's `usage` at the allow-listed prices.
- **Actual:** the cost report's month-to-date cost after the run, minus the
  preflight's reading. If the report has not caught up, the actual cost reads
  `pending` with the time of the read. The figure can be completed later by
  reading the cost report again, with no paid request.

The two are never merged into one figure.

**Spend verification.** The provider may enforce limits with delayed usage
accounting, and no client-side estimate can guarantee the final bill. The
record states:

- `within-allowance`: the cost report is **reconciled against every sent
  request**, and the month-to-date provider spend stays within USD 1.15.
  Reconciled means its rise since the preflight is at least 99 % of the
  estimated cost of all successful requests (1 % for rounding). Spend above
  the USD 1.00 limit by at most one request is expected, and is shown as
  `above_provider_limit`;
- `overshoot`: the cost report already shows more than USD 1.15. This is
  final, because a fuller report can only show more;
- `pending`: anything short of reconciled, so a partly updated report is
  never read as the total. That covers no rise, a fall, or a rise below 99 %
  of the estimate. The record then gives the reported rise and its
  reconciled share, and the actual cost reads `pending`.

Only `within-allowance` can make the result `cap-enforced-through-ilmar`.
Otherwise the result is `inconclusive`, never a successful verification at
or below USD 1.15. A `pending` record is settled by the read-only
reconciliation (§6a).

## 6a. The read-only companion: access check and billing reconciliation

`.github/workflows/cap-drill-reconcile.yml` (`scripts/cap_drill_reconcile.py`)
is dispatched by hand on `main` and approved through the same protected
`cap-drill` environment. It shares the drill's concurrency group, so it never
runs alongside the drill. **Neither of its two modes makes a paid request,
writes to Anthropic, or reads or writes the `cap-drill: started` marker, so
neither uses the one-time authorization.**

- **`check`, before the drill.** It answers whether the drill's preflight
  would pass today, and above all whether the organization can use the Spend
  Limits API. It checks:
  - all three secrets are present (a separate step; presence only);
  - **each of the four Admin API reads on its own**: workspaces, Spend Limits,
    API key metadata and the cost report. Each read asks for at most one
    item, and needs no workspace ID, so one blocked read does not hide the
    others. Only each read's HTTP status and the provider's error `type`
    (a plain identifier, such as `permission_error`) are kept; messages,
    IDs and data never are, except a failed read's message, kept through a
    sanitizer: no credential, tagged ID, UUID, address, URL or long number,
    and at most 200 characters. A failed Spend Limits read is then retried,
    once each, in four documented variants ([R34]): no query, the newer API
    version that the reference's example names, `scope_type[]`, and `limit`
    only. All are reads. If some variants succeed, the cause is request
    formatting; if all fail alike, it is access. Diagnosis never makes a
    result `ready`. Any blocked read makes the result `not-ready`;
  - the workspace exists;
  - the key's binding, by one free token count and by the Admin API's key
    list;
  - the Spend Limits read;
  - the accepted limit, and that it is at most USD 1.00;
  - the headroom within USD 1.15;
  - the cost report.

  It uses `CAP_DRILL_ADMIN_READ`, and `CAP_DRILL_KEY` reaches only the free
  token-count endpoint: a code-level client refuses `/v1/messages`. Each item
  is reported with what it found or why not. The result is `ready` or
  `not-ready`, posted on #93.
- **`reconcile`, after a drill whose billing was `pending`.** It runs only
  for a finished run of `cap-drill.yml` dispatched on `main` whose "Reach the
  cap" step ran. It downloads that run's own `cap-drill-record` artifact and
  checks that the record names that run and that run's commit. Then, with
  `CAP_DRILL_ADMIN_READ` only (no model key):
  - it re-reads the cost report for the drill's UTC month;
  - it checks the workspace by a SHA-256 of its ID kept in the record;
  - it applies the drill's own rule (`spend_status`): `within-allowance`
    only once the report accounts for every sent request, `pending` when it
    is partial, and `overshoot` above USD 1.15, which is final.

  **It cannot upgrade missing evidence.** The record must already show no
  stop, a direct spend-limit refusal, and every Ilmar check passed. Only then
  can settled billing make the result `cap-enforced-through-ilmar`.
  Otherwise the drill's own result stands. It can be dispatched again while
  billing is `pending`.

## 7. Sanitized record

`cap-drill-record.json` is uploaded as an artifact and posted on #93. It
holds:

- the run, `expected_sha` and the workspace name;
- the allowance, the limit as read (which equals the attested cap), the
  month-to-date cost before the run and the time of the read;
- the model, its allow-listed prices and the number of requests;
- **provider spending:** estimated and actual, kept apart;
- **accounting reservations:** the drill's reserve for Ilmar, and Ilmar's
  ledger reservations, labelled as not provider spend;
- the provider's final status, error `type` and redacted message (at most
  300 characters);
- the outputs and checks of §5;
- the stop reason, if any;
- the result:
  - `cap-enforced-through-ilmar`;
  - `ilmar-check-failed` (the cap refused, but Ilmar did not behave as
    required);
  - `inconclusive` (including any run whose spend is `pending` or
    `overshoot`);
  - `cap-too-high`;
  - `no-headroom`;
  - `cap-unverified`.

It never holds a key, a key's hint, a header, a request body or an
organization or workspace ID.

**Redaction.** Each step redacts the secrets it holds, and anything shaped
like a credential, from everything it keeps. A step only ever sees responses
to requests made with its own secrets. The record is checked again before it
is written and before it is posted.

## 8. Afterwards

- Delete `CAP_DRILL_ADMIN_READ` and `CAP_DRILL_GITHUB_TOKEN`. Delete
  `CAP_DRILL_KEY` too, or archive the key.
- Review the record.
- If the result is `cap-enforced-through-ilmar`, the maintainer may tick
  Gate 1's cap-drill item on #93. Nothing else in Gate 1 changes.

## 9. The second test: Ilmar against a refusal already in force

*Prepared 2026-11-28 after the first drill (run 46153946879).* That drill
sent 60 requests and stopped at its own request cap without a refusal: the
Console limit acted only minutes later. The workspace is now past its USD
1.00 limit, and a free token count with its key fails with HTTP 400. The
second test uses exactly that state. It is in
`.github/workflows/cap-drill-refusal.yml` and `scripts/cap_drill_refusal.py`,
with offline tests in `tests/unit/test_cap_drill_refusal.py`.

- **No paid request of its own.** A free token count with `CAP_DRILL_KEY`
  must be refused, and Ilmar's own classifier must call the refusal a spend
  or usage limit. If the call succeeds, or fails for any other reason, the
  test stops (`not-refused`) before the marker, and nothing is spent. The
  sanitized message is recorded, which answers what the provider says.
- **Checked again just before Ilmar.** The same free call runs again
  immediately before the issue is labelled and Ilmar starts. If the refusal
  has lifted, Ilmar does not run.
- **Ilmar's coordinator, as in §5:**
  - the Gate 1 configuration, with `max_turns = 1` and Claude Haiku 4.5;
  - Ilmar's own budget at USD 0.10, which is accounting, not provider spend;
  - `ilmar run --once` must record `provider-refused` and suspend with
    `provider-cap`;
  - `ilmar budget` must exit 78;
  - a second `ilmar run --once` must exit 78 and start nothing;
  - no change request may be opened.
- **A separate authorization.** It is a new #93 comment, by `OWNER`,
  unedited and at most seven days old, that does not also authorize the
  first drill:

      cap-drill-refusal: authorize <expected_sha> workspace=ilmar-cap-test allowance=<USD, at most 0.25> after=46153946879
      cap-drill: attest workspace=ilmar-cap-test workspace_limit=1.00 workspace_spent=<read> org_limit=<read> org_spent=<read> resets=2026-12-01 observed=<UTC>

  The attestation must be fresh (24 hours, this month) and must show the
  workspace **at or past** its limit (at most USD 1.00).
- **The first drill is untouched.** Its marker must still be on #93 exactly as
  posted, and nothing reads or writes its record or its workflow. This test
  has its own marker, `cap-drill-refusal: started <run>`. It is posted only
  after every free check, and refuses a second run of this test.
- **The allowance: at most USD 0.25, expected USD 0.00.** The worst case is
  the refusal lifting in the seconds between the second free check and
  Claude Code's one request. That one turn would then be billed: a few cents
  of input, and output that Claude Code itself bounds. This allowance is
  **not a technical cap**: in Gate 1 mode Ilmar does not meter the agent's
  provider spend. It is checked against the cost report afterwards, and
  above it is a final `overshoot`.
- **Billing** is settled only by a cost report read at least a day after the
  test, because a lagging report also shows nothing. Sooner, it is
  `pending`.
- **The result** is `refusal-handled-by-ilmar`, `ilmar-check-failed`,
  `not-refused`, `inconclusive` (including an overshoot) or
  `cap-unverified`. It is recorded and posted on #93.

**Fixed after run 46166484774.** That run stopped in its free precheck with
`ModuleNotFoundError: No module named 'ilmar'`. Nothing was paid and the
marker was never posted.
- **The cause:** the steps' `PYTHONPATH` named only the locked third-party
  wheels. Ilmar itself is the checked-out `src/` and is never installed, as
  in `live.yml`.
- **The path:** every step that needs Ilmar now has `PYTHONPATH` set to
  `<checkout>/src:<wheels>`. Those steps are the first drill's §4 and §5,
  and the second test's precheck and coordinator.
  `tests/unit/test_cap_drill_imports.py` imports Ilmar through that exact
  path, without an installed copy.
- **Crashes:** an unexpected error now stops the run as `inconclusive`, with
  its type and redacted text in the record, instead of an empty stop reason.

**Fixed after run 46176906328.** Every free check passed and the marker was
posted (comment 7243961750). The coordinator step then stopped at its first
Ilmar command, `ilmar config validate`, with `unrecognized arguments:
--config`. Ilmar made no request, and the test sent no paid request.
- **The cause:** the drill added `--config FILE` to every Ilmar command, but
  `config validate` takes the file as its argument. The unit tests faked the
  subprocess and accepted any arguments.
- **The commands:** `ILMAR_COMMANDS` in `scripts/cap_drill.py` lists the four
  commands both drills run, and `ilmar_argv` puts the file where each one
  reads it. `tests/unit/test_cap_drill_cli.py` parses each one with Ilmar's
  own parser, checks the exact sequence the coordinator step sends, and runs
  `config validate`, `budget` and `events` offline with the real CLI against
  both drills' configurations. The fakes in the drills' own tests now also
  parse every command.
- **The stop:** a refusal or failure in the coordinator step is now the run's
  stop (`inconclusive`, with its redacted text), so the record no longer shows
  `"stop": null`.
- **The marker stays.** This test's one-time rule now refuses another run.
  One retry is allowed under §9a.

## 9a. One retry of the second test, after run 46176906328

Run 46176906328 used up the second test's one-time marker without Ilmar
running. Its coordinator step stopped at `ilmar config validate`, before any
issue was labelled, so Ilmar sent no request. The test itself never sends a
paid one. This allows **one retry of that run, and of no other**. It uses the
same workflow (`cap-drill-refusal.yml`), with the same checks, allowance and
steps. The code is `RETRY_OF`, `RETRY_EVIDENCE`, `RETRY_MARKER` and
`check_retry` in `scripts/cap_drill_refusal.py`, with offline tests in
`tests/unit/test_cap_drill_retry.py`.

- **Its own authorization.** It is a new #93 comment that names the retried
  run, with a fresh attestation as in §9:

      cap-drill-refusal: authorize <expected_sha> workspace=ilmar-cap-test allowance=<USD, at most 0.25> after=46153946879 retry-of=46176906328
      cap-drill: attest workspace=ilmar-cap-test workspace_limit=1.00 workspace_spent=<read> org_limit=<read> org_spent=<read> resets=2026-12-01 observed=<UTC>

  Any other `retry-of` is refused. It must be written after the retried run's
  record. An authorization without `retry-of` is refused, because that run's
  marker exists.
- **The evidence must be intact.** These must be on #93 exactly as posted,
  unedited:
  - the retried run's marker (comment 7243961750), which must be the only
    `cap-drill-refusal: started` marker;
  - its record (comment 7243965743): `inconclusive`, naming that run, with
    `"ilmar": {}`.

  No other run of the workflow may have started a paid step. The first
  drill's marker is checked as before.
- **Once.** The retry posts its own marker, `cap-drill-refusal: retry
  started <run>`, after every free check. Any existing retry marker refuses
  it, and nothing removes or edits the earlier markers.
- **The record** names the retried run in `retry_of`.

**Diagnosed after run 46180732788 (the retry).** Every free check passed,
Anthropic refused the key twice, and Ilmar ran, but its checks failed
(`ilmar-check-failed`, record comment 7244511141):
- **The first pass found no eligible task.** The label had just been added,
  and GitHub's label listing lagged. The drill now waits, after labelling and
  before Ilmar runs, until the issue is listed as Ilmar lists eligible work
  (`wait_until_listed`). If it never is, Ilmar does not run.
- **The one attempt failed retryably, not `provider-refused`.** The drill
  configuration took the Gate 1 file's tag-only reference for the egress-proxy
  and verification image (`python:3.12-alpine`). The live job pulls that image
  only by its pinned digest, Podman keeps no tag for an image pulled by digest,
  and Ilmar runs every image with `--pull=never`. So the sandbox's egress proxy
  could not start, which Ilmar retries. The drill now names every image
  exactly as the live job loads it, and checks with `podman image exists` that
  each one is there before any label is added.
  `tests/integration/test_podman_runtime.py` checks Podman's behaviour on
  isolated storage.
- **Not the classifier.** The pinned Claude Code's API refusals already end
  as `provider-refused` through the same sealed, allow-listed sandbox
  (gateway-compat run 43648244399). The gateway-compat workflow now also
  serves the exact workspace-limit refusal to the real Claude Code and checks
  that the runner calls it a provider refusal for a spend or usage limit.
- **Ilmar's USD 0.10 budget hides nothing.** A provider refusal writes the
  `provider-cap` suspension in the same commit as the failure, before the
  budget check after the pass. `budget-daily` follows only when nothing is
  suspended, as here after a retryable failure.
- **The record** now keeps Ilmar's events reduced to codes: type, reason,
  attempt and state names, never a message, identifier or path.
- The drill also closed ilmar-disposable#16: another attempt needs a new
  issue, its own authorization rule and authorization.

## 9b. Retries of the latest attempt

§9a's one retry (run 46180732788) has run, so its marker is used. Every
attempt that used up a marker is now listed in `ATTEMPTS` in
`scripts/cap_drill_refusal.py`, with its marker, its record and the marker of
its one retry:

| Run | Marker | Record | Result | Its retry's marker |
| --- | --- | --- | --- | --- |
| 46176906328 | 7243961750 (`cap-drill-refusal: started`) | 7243965743 | `inconclusive`, no Ilmar output | `cap-drill-refusal: retry started` |
| 46180732788 | 7244503277 (`cap-drill-refusal: retry started`) | 7244511141 | `ilmar-check-failed` | `cap-drill-refusal: retry 2 started` |

- **Only the latest attempt may be retried, once.** The authorization names
  it, `retry-of=46180732788`, and must be written after that run's record. A
  retry of an older attempt, or an authorization without `retry-of`, is
  refused.
- **Every attempt's evidence must be intact.** Each marker must be the only
  comment with its prefix, unedited. Each record must be unedited, name its
  run and show its result. No other run of the workflow may have started a
  paid step.
- **Adding an attempt is a reviewed change.** A further retry needs a pull
  request that adds the new attempt to `ATTEMPTS`, after its failure is
  understood.
- The new attempt runs on a new disposable issue (ilmar-disposable 17): the
  previous run closed its issue.

## 9c. Result: refusal handled by Ilmar (run 46191429190)

On 2026-11-28 the retry of run 46180732788 passed every check
(`refusal-handled-by-ilmar`, record comment 7246026821):
- Anthropic refused the key before the test and again just before Ilmar.
- The drill waited two listings for the label, then Ilmar claimed
  ilmar-disposable 17, started the sandbox and ran the pinned Claude Code.
- Claude Code reported `API Error: 400 You have reached your specified
  workspace API usage limits`. The runner classified it as a provider refusal
  for a spend or usage limit. The execution ended `provider-refused`, and
  `provider-cap` was written in the same commit.
- `ilmar budget` exited 78 (suspended: provider-cap). A second pass exited 78
  and started nothing. No PR was opened and no container was left.
- No paid request was sent, and the cost report showed no change. Billing is
  settled only by a free read at least a day later.

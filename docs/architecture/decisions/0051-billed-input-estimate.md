# ADR-0051: Estimate a request's input from the last billed request

- Status: Accepted (2026-12-27, maintainer approval on PR #224)
- Date: 2026-12-27
- Sources: [Anthropic, rate limits](https://platform.claude.com/docs/en/api/rate-limits)
  for what a usage report's input fields add up to, and
  [token counting](https://platform.claude.com/docs/en/build-with-claude/token-counting)
  for the option not taken (both read 2026-12-27) · Findings: none (a design
  decision, from one observed failure)
- Issues: #223
- Amends (by addition): the input term of a reservation in the sidecar gateway's
  spending rule (ADR-0037 §2, ADR-0039), and how many requests it lets run at once.

## Context and problem

Before the gateway forwards a request, it reserves the most that request could
cost. Output is bounded by `max_tokens`. Input is estimated as **one token per
byte** of the request body, plus small allowances, at the dearest input-side rate.

That is far above what is billed. A token is usually several bytes, and in an
agent's conversation most input is read from the cache, which costs a fraction of
the dearest rate (0.20 against 8 USD per million tokens at the attested prices of
the model used).

Observed on 2026-12-27, on a small private project: three requests were billed
0.84 USD of a 2 USD attempt, and the next was refused because its reservation did
not fit into the remaining 1.16 USD. The work was unfinished, and the money spent.
The pinned Claude Code's first request there is already 50,166 bytes.

The gateway already reads, in every response, how many input tokens the request
before was billed. An agent's next request is mostly that request again, with the
reply and some tool results added.

## Considered options

1. **Raise the budget per attempt.** No code. The whole reservation counts
   against the daily and monthly limits, and large requests stay refused.
2. **Divide the bytes by a fixed factor.** Simple, but no factor fits every
   content, and a wrong one does not show.
3. **Ask the provider to count each request.** Close, but it sends every request
   twice, and the provider calls the count an estimate.
4. **Start from the last bill (proposed).** No further request. Only what is new
   is estimated by bytes.

## Decision

### 1. What is remembered

For each request of the attempt whose usage report was complete, valid and within
its reservation, the gateway keeps in memory: a digest of everything that shapes
the input (model, system, tools, `tool_choice`, `thinking`, `output_config`,
`context_management`, kept beta values), a digest of each message, and the billed
input (input, cache writes and cache reads) and output tokens. `cache_control`
markers are left out of the digests, and text content counts the same whether
written as a string or as one text block.

### 2. When a request continues an earlier one

A request continues an earlier one when everything that shapes the input is equal
and the earlier messages are its first messages, unchanged. The longest such
earlier request is used:

    input estimate = min(byte estimate,
                         billed input + billed output
                         + bytes of the messages added since, and their allowances)

The added messages include the model's reply, which billed output covers too. It
is counted twice on purpose: the sandbox sends that message, and the gateway does
not trust it. Billed output also covers thinking that a request carries only in
an opaque form.

### 3. Otherwise, the byte estimate

As today: for the first request, after the history was shortened or changed,
after any setting changed, and whenever `context_management` may remove content
(anything but clearing no thinking: `clear_thinking` with `keep: "all"`, which is
what the pinned Claude Code sends).

### 4. Two requests at once, not four

The default number of requests in flight goes from 4 to 2. Each one in flight can
overrun if its estimate is wrong.

### 5. What does not change

The price is the dearest input-side rate: no cache hit is assumed. The reported
usage is charged in full; an overrun or an untrusted report halts the attempt;
the provider's spend cap stays the hard backstop; so do the budgets and every
other refusal. The 200,000 refusal for a model without long-context prices stays,
applied to this estimate.

### 6. What is recorded

The attempt's spend event gains the number of requests estimated from a bill, and
the smallest margin (estimate minus billed input) among them, so that the rule
can be judged on real runs.

## What it rests on

Two assumptions that the provider does not guarantee: the repeated part is billed
no more than before, and new content never costs more tokens than it has bytes.

Measured offline with the pinned Claude Code against a stand-in provider, in short
runs of up to six requests: earlier messages, system prompt and tools stayed
unchanged, and the other settings too. Long runs have not been tried.

## Consequences

- Good: a reservation is close to what is billed, except for what is new, so one
  attempt's budget carries a much longer conversation.
- Good: no further request to the provider, and no new way to fail.
- Bad: **this loosens a spending safety rule.** If an assumption is wrong, a
  request costs more than was reserved. It is charged in full and the attempt
  halts, as for any overrun; the gateway cannot bound the overrun itself.
- Bad: more state and code in the gateway.
- Bad: an agent that runs more than two requests at once is made to wait. While
  building, this is tried offline with the pinned Claude Code.

## Revisit when

A charge is above its reservation; a recorded margin comes close to zero; or runs
often fall back to the byte estimate.

## Amendments

### 2026-12-27: found while building (#223)

1. **§4 changes nothing.** It rested on a wrong reading. A configured gateway
   already runs one request at a time, and that is not configurable (ADR-0044 §3);
   only the sidecar's own default is four. Going to two would have loosened the
   rule, so the count stays at one.
2. **Two more cases use the byte estimate:** a request with an image, and one
   whose new system message changes tools or a per-turn setting. Both can add
   tokens that their bytes do not show.
3. **A request body that repeats a key is refused.** The gateway and the
   provider could read different values, and a carried-over bill would then
   cover content the gateway never compared.

### 2026-12-29: the input rate follows the caching asked for (#242)

This changes §5's "the price is the dearest input-side rate", and the same rule in
ADR-0037 §2.

1. **The rate.** A request that asks for 1-hour caching anywhere is reserved at the
   dearest input-side rate, as before. Any other request is reserved at the dearest
   of the other input-side rates: input, 5-minute cache write and cache read.
2. **What counts as asking.** Any `cache_control` in the request other than
   `{"type": "ephemeral"}`, with or without `"ttl": "5m"`. One the gateway does not
   recognise counts as asking for 1 hour, so a mistake makes a request dearer, never
   cheaper.
3. **Why it is still the most that input can cost.** The provider writes for
   5 minutes unless a request says otherwise
   ([prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching),
   read 2026-12-29). This is a third assumption, next to the two above. If it is
   wrong, the 1-hour writes are charged in full, and the attempt halts if they
   exceed the reservation, as for any overrun.
4. **What it changes in practice.** The pinned Claude Code 2.1.318 asks for 5-minute
   caching only: seen in nine requests of an offline run, and checked from now on by
   the compatibility test. A first request estimated at 81,423 tokens holds 1.05 USD
   instead of 1.29.

Unchanged: the token estimate, the output bound, the budgets, the charge, and the
halts. A usage report that does not say which kind of write it was is still charged
at the 1-hour rate. Such a request can now exceed its reservation and halt the
attempt. Reports recorded from real sessions say which (#198).

Approved by the maintainer on 2026-12-29 (#243).

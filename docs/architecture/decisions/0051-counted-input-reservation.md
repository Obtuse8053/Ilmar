# ADR-0051: Reserve a model request by its counted input tokens

- Status: Proposed
- Date: 2026-12-27
- Sources: [Anthropic, token counting](https://platform.claude.com/docs/en/build-with-claude/token-counting)
  (read 2026-12-27) · Findings: none (a design decision, from one observed failure)
- Issues: #223
- Amends (by addition): the input term of a reservation in the sidecar gateway's
  spending rule (ADR-0037 §2, ADR-0039).

## Context and problem

Before the gateway forwards a request, it reserves the most that request could
cost. Output is bounded by `max_tokens`. Input is estimated as **one token per
byte** of the request body, plus small allowances, at the dearest input-side rate.

That is far above what is billed, for two reasons. A token is usually several
bytes. And in an agent's conversation most input is read from the cache, which
costs a fraction of the dearest rate (0.20 against 8 USD per million tokens at
the attested prices of the model used).

Observed on 2026-12-27, on a small private project: three requests were billed
0.84 USD of a 2 USD attempt, and the next was refused because its reservation did
not fit into the remaining 1.16 USD. By the rule above, its body was larger than
about 142,000 bytes. The work was unfinished, and the money spent.

Claude Code's first request in that project is already 50,166 bytes (measured
offline: tool definitions 29,512, messages 14,198, system 5,815), and is reserved
as 50,166 tokens.

The same estimate sets a second limit: a model without long-context prices has
requests estimated above 200,000 tokens refused, so above about 200,000 bytes.

So a task beyond a small one can fail and still cost money. Work on Ilmar's own
code, with its larger files, is especially exposed.

## Considered options

1. **Raise the budget per attempt.** No code. The whole reservation counts
   against the daily and monthly limits, and the 200,000-byte limit stays.
2. **Divide the bytes by a fixed factor.** Simple, but no factor fits every
   content, and a wrong one does not show.
3. **Use the last response's usage plus the new bytes.** No extra request, but
   the gateway must match each request to a conversation that may have been
   compacted or may run beside others.
4. **Ask the provider to count the request (proposed).** Counting is free, has
   its own rate limit, and is done for the model that will be billed.

## Decision

Proposed, not in force until the maintainer accepts it.

### 1. Counting

After a Messages request has passed every existing check, and before it is
reserved, the gateway sends its countable fields (`model`, `system`, `messages`,
`tools`, `tool_choice`, `thinking`, `output_config`, `context_management`,
`cache_control`) and the kept beta values to `/v1/messages/count_tokens` at the
same provider, with its own key. The sandbox has no part in it.

### 2. The estimate

    input estimate = min(byte estimate, ceil(counted * 1.10) + 2,000)

The margin is there because the provider calls its count an estimate. The result
is never above today's. The price stays the dearest input-side rate: no cache hit
is assumed.

The 200,000 refusal for a model without long-context prices applies to this
estimate. The gateway's limit on a body's size stays.

### 3. When counting fails

A timeout (10 seconds), an error, a refused field or an unusable answer: the byte
estimate is used, as today, a log line says so, and the attempt is not halted. A
request is never forwarded without a reservation.

### 4. What does not change

The provider's reported usage is charged in full; an overrun or an untrusted
report halts the attempt; the provider's spend cap stays the hard backstop; and
so do the budgets and every other refusal.

### 5. What is logged

For each request, the count, the byte estimate and the estimate used, and after
it the billed input tokens, on new log lines that the spend parser ignores. The
`ADMIT` and `CHARGE` lines keep their form. The margin can then be judged on real
runs.

## Consequences

- Good: a reservation is close to the request's real size, so one attempt's
  budget carries a much longer conversation.
- Good: a request may grow to about 200,000 tokens instead of 200,000 bytes.
- Bad: **this loosens a spending safety rule.** A count that is too low by more
  than the margin makes that request cost more than was reserved. It is charged
  in full and the attempt halts, as for any overrun; the gateway cannot bound the
  overrun itself.
- Bad: one more request to the provider for every model request, and its delay.

## Before it is built

One free check with the maintainer's key: the counting endpoint must accept real
requests of the pinned Claude Code with the beta values the gateway keeps. If it
refuses them, every request would fall back to bytes and this would change
nothing.

## Revisit when

A charge is above its reservation; billed input often comes close to the margin;
counting stops being free; or a request field that costs tokens cannot be counted.

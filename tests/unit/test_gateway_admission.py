# SPDX-License-Identifier: Apache-2.0
"""Spending control for the model gateway (ADR-0037 §2, #111 P5).

What the tests pin, after the #121 review:

* output is the hard part: ``max_tokens`` is lowered before forwarding, and a
  request is forwarded only if its reservation fits the attempt's budget;
* input is an estimate, not a bound: a report above the reservation is charged
  in full, recorded as an overrun, and halts the attempt;
* a missing, partial or invalid usage report keeps the whole reservation, even
  when ``message_stop`` arrived, and halts the attempt: nothing more is
  forwarded for it (#121 review, 2026-11-13);
* images, unreviewed beta features and separately billed ones are refused.
"""

from __future__ import annotations

import json
import random
import threading
from typing import Any

import pytest

from ilmar.adapters.podman import gateway_admission as ga
from ilmar.adapters.podman.gateway_admission import (
    AdmissionPolicy,
    Budget,
    ModelPrice,
    RequestRefused,
    Settled,
    UsageMeter,
)

MODEL = "claude-opus-5-5"
# Illustrative rates only (micro-dollars per million tokens), not attested prices.
PRICE = ModelPrice(
    input=5_000_000, output=25_000_000, cache_write_5m=6_250_000, cache_write_1h=10_000_000,
    cache_read=500_000,
)  # fmt: skip
LONG = ModelPrice(
    input=5_000_000, output=25_000_000, cache_write_5m=6_250_000, cache_write_1h=10_000_000,
    cache_read=500_000, long_context_threshold=200_000, long_context_input=10_000_000,
    long_context_output=37_500_000,
)  # fmt: skip
POLICY = AdmissionPolicy(prices={MODEL: PRICE})
DOLLAR = 1_000_000
IMAGE = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA"}}


def body(**fields: Any) -> bytes:
    request: dict[str, Any] = {
        "model": MODEL,
        "max_tokens": 128_000,  # what Claude Code 2.1.318 asks for (C0, #111)
        "stream": True,
        "messages": [{"role": "user", "content": "Reply with OK."}],
        "tools": [{"name": "Bash", "input_schema": {"type": "object"}}],
    }
    request.update(fields)
    return json.dumps(request).encode()


def estimate(data: bytes, *, units: int = 1, images: int = 0, tools: bool = True,
             policy: AdmissionPolicy = POLICY) -> int:  # fmt: skip
    return (len(data) + units * policy.message_overhead_tokens
            + images * (policy.image_tokens or 0)
            + (policy.tool_overhead_tokens if tools else 0))  # fmt: skip


def reservation(
    data: bytes, max_tokens: int, rate: int = PRICE.cache_write_5m, **kwargs: Any
) -> int:
    return ga._cost(estimate(data, **kwargs), rate) + ga._cost(max_tokens, PRICE.output)


# -- what is constrained --------------------------------------------------------------


def test_claude_codes_default_max_tokens_is_lowered_to_the_operator_limit() -> None:
    _, admitted = Budget(limit=50 * DOLLAR, policy=POLICY).admit(body())
    assert admitted.capped_from == 128_000
    assert admitted.max_tokens == 32_000
    assert json.loads(admitted.body)["max_tokens"] == 32_000
    assert admitted.input_estimate == estimate(body())
    assert admitted.reservation == reservation(body(), 32_000)


def test_a_request_within_the_limits_is_forwarded_byte_for_byte() -> None:
    data = body(max_tokens=4_000)
    _, admitted = Budget(limit=50 * DOLLAR, policy=POLICY).admit(data)
    assert admitted.body == data
    assert admitted.capped_from is None


def test_a_tight_budget_lowers_max_tokens_to_what_fits() -> None:
    data = body(max_tokens=32_000)
    limit = reservation(data, 5_000)
    _, admitted = Budget(limit=limit, policy=POLICY).admit(data)
    assert (admitted.max_tokens, admitted.capped_from) == (5_000, 32_000)
    assert admitted.reservation <= limit


def test_below_the_floor_the_request_is_refused_and_nothing_is_reserved() -> None:
    data = body(max_tokens=32_000)
    budget = Budget(limit=reservation(data, POLICY.min_output_tokens) - 1, policy=POLICY)
    with pytest.raises(RequestRefused) as refused:
        budget.admit(data)
    assert (refused.value.kind, refused.value.status) == ("budget_exceeded", 429)
    assert budget.spent() == 0


def test_in_flight_reservations_count_against_the_budget() -> None:
    data = body(max_tokens=4_000)
    one = reservation(data, 4_000)
    budget = Budget(limit=2 * one, policy=POLICY)
    first, _ = budget.admit(data)
    budget.admit(data)
    with pytest.raises(RequestRefused):
        budget.admit(data)
    budget.settle(first, Settled(0, one, "reported"))
    budget.admit(data)


# -- the input rate: 1-hour cache writes only when asked for (#242) ----------------------

PLAIN = {"type": "ephemeral"}
HOUR = {"type": "ephemeral", "ttl": "1h"}


def marked(place: str, marker: object) -> bytes:
    """A request with ``marker`` as the ``cache_control`` of one place that can carry it."""
    text = {"type": "text", "text": "a", "cache_control": marker}
    if place == "tool":
        return body(tools=[{"name": "Bash", "input_schema": {}, "cache_control": marker}])
    if place == "system":
        return body(system=[text])
    if place == "message":
        return body(messages=[{"role": "user", "content": [text]}])
    if place == "after plain ones":
        plain = {**text, "cache_control": PLAIN}
        return body(system=[plain], messages=[{"role": "user", "content": [plain, text]}])
    result = {"type": "tool_result", "tool_use_id": "t", "content": "a"}
    if place == "tool result":
        block = {**result, "cache_control": marker}
    else:  # inside one
        block = {**result, "content": [text]}
    return body(messages=[{"role": "user", "content": [block]}])


PLACES = ("tool", "system", "message", "after plain ones", "tool result", "in a tool result")


def input_rate(data: bytes) -> int:
    """The input rate a request was reserved at, in micro-dollars per million tokens."""
    _, admitted = Budget(limit=50 * DOLLAR, policy=POLICY).admit(data)
    cost = admitted.reservation - ga._cost(admitted.max_tokens, PRICE.output)
    rates = [r for r in (PRICE.cache_write_5m, PRICE.cache_write_1h)
             if ga._cost(admitted.input_estimate, r) == cost]  # fmt: skip
    assert len(rates) == 1, "reserved at neither cache-write rate"
    return rates[0]


@pytest.mark.parametrize("place", PLACES)
def test_a_request_for_one_hour_caching_is_reserved_at_that_rate(place: str) -> None:
    assert input_rate(marked(place, HOUR)) == PRICE.cache_write_1h


@pytest.mark.parametrize("marker", [PLAIN, {"type": "ephemeral", "ttl": "5m"}])
@pytest.mark.parametrize("place", PLACES)
def test_five_minute_caching_is_reserved_at_the_next_dearest_rate(
    place: str, marker: object
) -> None:
    assert input_rate(marked(place, marker)) == PRICE.cache_write_5m


def test_a_request_without_caching_is_reserved_at_the_five_minute_rate() -> None:
    assert input_rate(body()) == PRICE.cache_write_5m


@pytest.mark.parametrize(
    "marker",
    [None, "1h", [], {}, {"type": "ephemeral", "ttl": None}, {"type": "ephemeral", "ttl": "2h"},
     {"type": "ephemeral", "ttl": ["5m"]}, {"type": "ephemeral", "scope": "x"}, [PLAIN]],
)  # fmt: skip
def test_a_marker_not_recognised_counts_as_one_hour(marker: object) -> None:
    assert input_rate(marked("message", marker)) == PRICE.cache_write_1h


def test_an_escaped_lifetime_is_read_as_the_provider_reads_it() -> None:
    data = marked("message", HOUR).replace(b'"1h"', b'"\\u0031\\u0068"')
    assert b'"1h"' not in data
    assert input_rate(data) == PRICE.cache_write_1h


def test_one_hour_writes_nobody_asked_for_are_charged_in_full_and_halt() -> None:
    data = marked("message", PLAIN)
    budget = Budget(limit=50 * DOLLAR, policy=POLICY)
    ticket, admitted = budget.admit(data)
    meter = UsageMeter(streamed=True, cache_write_1h=admitted.input_estimate,
                       output_tokens=admitted.max_tokens, started=True, delta=True,
                       stopped=True)  # fmt: skip
    settled = budget.settle(ticket, ga.charge(meter, PRICE, admitted.reservation))
    assert settled.charged == reservation(data, 32_000, PRICE.cache_write_1h, units=2)
    assert settled.overrun > 0
    assert budget.halted


def test_the_other_input_rates_still_bound_the_reservation() -> None:
    """Whatever the attested prices are, the dearest rate that can be billed counts."""
    odd = ModelPrice(input=7, output=9, cache_write_5m=3, cache_write_1h=8, cache_read=2)
    assert odd.dearest_input_rate(1, hour=False) == 7
    assert odd.dearest_input_rate(1, hour=True) == 8
    assert LONG.dearest_input_rate(200_001, hour=False) == 2 * PRICE.cache_write_5m
    assert LONG.dearest_input_rate(200_001, hour=True) == 2 * PRICE.cache_write_1h


def test_framing_is_estimated_per_message_and_block() -> None:
    blocks = [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]
    data = body(max_tokens=2_000, system="be brief",
                messages=[{"role": "user", "content": blocks}])  # fmt: skip
    _, admitted = Budget(limit=50 * DOLLAR, policy=POLICY).admit(data)
    assert admitted.input_estimate == estimate(data, units=4)  # system, message, two blocks


# -- what is refused ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "kind"),
    [
        (b"not json", "invalid_request_error"),
        (b"[1]", "invalid_request_error"),
        (body(model="claude-other"), "permission_error"),
        (body(max_tokens=True), "invalid_request_error"),
        (body(max_tokens=0), "invalid_request_error"),
        (body(mcp_servers=[]), "invalid_request_error"),
        (body(container="c"), "invalid_request_error"),
        (body(context_management={}), "invalid_request_error"),  # unpriced field
        (body(service_tier="auto"), "invalid_request_error"),
        (body(tools=[{"type": "web_search_20250305", "name": "web_search"}]),
         "invalid_request_error"),
        (body(messages=[{"role": "user", "content": [
            {"type": "document", "source": {"type": "base64", "data": "x"}}]}]),
         "invalid_request_error"),
        (body(messages=[{"role": "user", "content": [
            {"type": "image", "source": {"type": "url", "url": "https://x"}}]}]),
         "invalid_request_error"),
        (body(messages=[{"role": "user", "content": [{"type": "tool_result",
            "tool_use_id": "t", "content": [{"type": "document"}]}]}]),
         "invalid_request_error"),
        (body(thinking={"type": "enabled", "budget_tokens": 40_000}), "invalid_request_error"),
        (body(thinking={"type": "unknown"}), "invalid_request_error"),
    ],
)  # fmt: skip
def test_unpriced_or_unknown_requests_are_refused(data: bytes, kind: str) -> None:
    budget = Budget(limit=50 * DOLLAR, policy=POLICY)
    with pytest.raises(RequestRefused) as refused:
        budget.admit(data)
    assert refused.value.kind == kind
    assert budget.spent() == 0


def test_images_are_refused_unless_a_per_image_bound_is_attested() -> None:
    data = body(max_tokens=1_024, messages=[{"role": "user", "content": [IMAGE, IMAGE]}])
    with pytest.raises(RequestRefused, match="images"):
        Budget(limit=50 * DOLLAR, policy=POLICY).admit(data)
    tool_image = body(max_tokens=1_024, messages=[{"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t", "content": [IMAGE]}]}])  # fmt: skip
    with pytest.raises(RequestRefused, match="images"):
        Budget(limit=50 * DOLLAR, policy=POLICY).admit(tool_image)
    allowed = AdmissionPolicy(prices={MODEL: PRICE}, image_tokens=5_000)
    _, admitted = Budget(limit=50 * DOLLAR, policy=allowed).admit(data)
    assert admitted.input_estimate == estimate(data, units=3, images=2, policy=allowed)


def test_only_reviewed_beta_features_are_forwarded() -> None:
    reviewed = AdmissionPolicy(prices={MODEL: PRICE}, allowed_betas=frozenset({"x-2025"}))
    Budget(limit=50 * DOLLAR, policy=reviewed).admit(body(), betas=["x-2025"])
    Budget(limit=50 * DOLLAR, policy=reviewed).admit(body(), betas=["x-2025, "])
    for betas in (["y-2025"], ["x-2025,y-2025"], ["context-1m-2025-08-07"]):
        with pytest.raises(RequestRefused, match="beta feature not allowed"):
            Budget(limit=50 * DOLLAR, policy=reviewed).admit(body(), betas=betas)
    with pytest.raises(RequestRefused, match="beta"):
        Budget(limit=50 * DOLLAR, policy=POLICY).admit(body(), betas=["anything"])


@pytest.mark.parametrize(
    "beta",
    ["context-1m-2025-08-07", "code-execution-2025-08-25", "web-fetch-2025-09-10",
     "mcp-client-2025-04-04", "files-api-2025-04-14", "computer-use-2025-01-24",
     "web-search-x", "skills-2025-10-02"],
)  # fmt: skip
def test_separately_billed_beta_features_cannot_even_be_allowed(beta: str) -> None:
    with pytest.raises(ValueError, match="billed separately"):
        AdmissionPolicy(prices={MODEL: PRICE}, allowed_betas=frozenset({beta}))


def test_an_input_above_the_standard_window_needs_long_context_prices() -> None:
    huge = body(messages=[{"role": "user", "content": "x" * 210_000}])
    with pytest.raises(RequestRefused) as refused:
        Budget(limit=50 * DOLLAR, policy=POLICY).admit(huge)
    assert refused.value.kind == "request_too_large"
    long = AdmissionPolicy(prices={MODEL: LONG})
    _, admitted = Budget(limit=50 * DOLLAR, policy=long).admit(huge)
    scaled = PRICE.cache_write_5m * 10_000_000 // PRICE.input  # the dearest input, scaled
    assert admitted.reservation == ga._cost(estimate(huge, policy=long), scaled) + ga._cost(
        32_000, 37_500_000
    )


def test_a_rewrite_that_would_grow_the_body_is_refused_and_releases_its_reservation() -> None:
    compact = json.dumps(json.loads(body()), separators=(",", ":"))
    tiny = '"temperature":1e-9,"top_p":1e-9,"top_k":1e-9,'  # each re-encodes one byte longer
    grown = compact.replace('"stream":true', tiny + '"stream":true').encode()
    budget = Budget(limit=50 * DOLLAR, policy=POLICY)
    with pytest.raises(RequestRefused, match="re-encoded"):
        budget.admit(grown)
    assert budget.spent() == 0


# -- settlement -----------------------------------------------------------------------


def sse(*events: dict[str, Any]) -> bytes:
    return b"".join(
        b"event: " + str(e.get("type")).encode() + b"\ndata: " + json.dumps(e).encode() + b"\n\n"
        for e in events
    )


def start(**usage: Any) -> dict[str, Any]:
    base = {"input_tokens": 1_000, "cache_read_input_tokens": 20_000,
            "cache_creation_input_tokens": 300,
            "cache_creation": {"ephemeral_5m_input_tokens": 300, "ephemeral_1h_input_tokens": 0},
            "output_tokens": 1}  # fmt: skip
    return {"type": "message_start", "message": {"usage": base | usage}}


def delta(**usage: Any) -> dict[str, Any]:
    return {"type": "message_delta", "usage": {"output_tokens": 700} | usage}


STOP = {"type": "message_stop"}


def metered(data: bytes, *, streamed: bool = True, split: int = 7) -> UsageMeter:
    meter = UsageMeter(streamed=streamed)
    for i in range(0, len(data), split):
        meter.feed(data[i : i + split])
    meter.finish()
    return meter


def test_a_complete_stream_is_charged_its_reported_usage() -> None:
    settled = ga.charge(metered(sse(start(), delta(), STOP)), PRICE, reservation=10 * DOLLAR)
    expected = (ga._cost(1_000, PRICE.input) + ga._cost(20_000, PRICE.cache_read)
                + ga._cost(300, PRICE.cache_write_5m) + ga._cost(700, PRICE.output))  # fmt: skip
    assert settled == Settled(expected, 10 * DOLLAR, "reported", 21_300, 700)


@pytest.mark.parametrize("geo", ["global", None])
@pytest.mark.parametrize("streamed", [True, False])
def test_real_usage_fields_do_not_change_the_charge(geo: str | None, streamed: bool) -> None:
    """What the real API adds (#198): where it ran, and how much was thinking.
    Thinking is already in ``output_tokens``, so it is never charged again."""
    details = {"thinking_tokens": 700}  # all of the output

    def report(**extra: Any) -> bytes:
        if streamed:
            geo_only = {k: v for k, v in extra.items() if k == "inference_geo"}
            return sse(start(**geo_only), delta(**extra), STOP)
        usage = start(**extra)["message"]["usage"] | {"output_tokens": 700}
        return json.dumps({"type": "message", "stop_reason": "end_turn", "usage": usage,
                           "content": [{"type": "text", "text": "ok"}]}).encode()  # fmt: skip

    plain = ga.charge(metered(report(), streamed=streamed), PRICE, 10 * DOLLAR)
    real = ga.charge(
        metered(report(inference_geo=geo, output_tokens_details=details), streamed=streamed),
        PRICE, 10 * DOLLAR,
    )  # fmt: skip
    assert real == plain
    assert real.reason == "reported"


def full(**usage: Any) -> dict[str, Any]:
    """A final report in the shape real Claude Code sessions record (#198)."""
    totals = {"input_tokens": 1_000, "cache_read_input_tokens": 20_000,
              "cache_creation_input_tokens": 300, "output_tokens": 700,
              "cache_creation": {"ephemeral_5m_input_tokens": 300,
                                 "ephemeral_1h_input_tokens": 0}}  # fmt: skip
    return {
        **totals,
        "server_tool_use": {"web_search_requests": 0, "web_fetch_requests": 0},
        "service_tier": "standard", "inference_geo": "global", "speed": "standard",
        "fallback_credit": None, "output_tokens_details": {"thinking_tokens": 163},
        "iterations": [{"type": "message", **totals}],
    } | usage  # fmt: skip


def settle_full(streamed: bool, **usage: Any) -> Settled:
    report = full(**usage)
    if streamed:
        data = sse(start(), {"type": "message_delta", "usage": report}, STOP)
    else:
        data = json.dumps({"type": "message", "stop_reason": "end_turn", "usage": report,
                           "content": [{"type": "text", "text": "ok"}]}).encode()  # fmt: skip
    return ga.charge(metered(data, streamed=streamed), PRICE, 10 * DOLLAR)


@pytest.mark.parametrize("streamed", [True, False])
def test_a_full_real_report_is_charged_once(streamed: bool) -> None:
    plain = ga.charge(metered(sse(start(), delta(), STOP)), PRICE, 10 * DOLLAR)
    assert settle_full(streamed) == plain
    nulls = dict.fromkeys(("service_tier", "inference_geo", "speed", "iterations",
                           "output_tokens_details"))  # fmt: skip
    assert settle_full(streamed, **nulls) == plain


MESSAGE_ENTRY = {"type": "message", "input_tokens": 1_000, "output_tokens": 700}


@pytest.mark.parametrize("streamed", [True, False])
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("speed", "fast"),
        ("service_tier", "priority"),
        ("inference_geo", "us"),
        ("fallback_credit", {"input_tokens": 1}),
        ("iterations", []),
        ("iterations", "message"),
        ("iterations", ["message"]),
        ("iterations", [MESSAGE_ENTRY, MESSAGE_ENTRY]),
        ("iterations", [MESSAGE_ENTRY | {"type": "compaction"}]),
        ("iterations", [MESSAGE_ENTRY | {"output_tokens": 701}]),
        ("iterations", [MESSAGE_ENTRY | {"input_tokens": 999}]),
    ],
)
def test_usage_the_prices_do_not_cover_keeps_the_reservation(
    streamed: bool, key: str, value: Any
) -> None:
    settled = settle_full(streamed, **{key: value})
    assert settled.charged == 10 * DOLLAR
    assert settled.reason.startswith(key)


def test_every_unknown_usage_field_is_named() -> None:
    settled = ga.charge(metered(sse(start(zeta=1, alpha=1), delta(), STOP)), PRICE, 123)
    assert settled == Settled(123, 123, "usage field not understood: alpha, zeta")


def strip(event: dict[str, Any], key: str) -> dict[str, Any]:
    copy: dict[str, Any] = json.loads(json.dumps(event))
    copy["message"]["usage"].pop(key)
    return copy


UNTRUSTED = [
        sse(start(), delta()),  # cut off before message_stop
        sse(start(), delta())[:-30],  # cut off mid-event
        b"",
        sse(STOP),  # stop, but no usage at all
        sse({"type": "message_start", "message": {}}, delta(), STOP),
        sse(strip(start(), "input_tokens"), delta(), STOP),
        sse(strip(start(), "output_tokens"), delta(), STOP),
        sse(start(), STOP),  # no message_delta: the final output count never came
        sse(start(), {"type": "message_delta"}, STOP),
        sse(start(), delta(output_tokens="700"), STOP),
        sse(start(), delta(output_tokens=-1), STOP),
        sse(start(), delta(output_tokens=True), STOP),
        sse(start(input_tokens=None), delta(), STOP),
        sse(start(input_tokens=1.5), delta(), STOP),
        sse(start(web_fetch_requests=1), delta(), STOP),  # a usage key not understood
        sse(start(server_tool_use={"web_search_requests": 1}), delta(), STOP),
        sse(start(service_tier="priority"), delta(), STOP),
        sse(start(inference_geo="us"), delta(), STOP),  # costs more than the attested price
        sse(start(), delta(inference_geo="us"), STOP),
        sse(start(inference_geo="elsewhere"), delta(), STOP),
        sse(start(inference_geo=["global"]), delta(), STOP),
        sse(start(), delta(output_tokens_details={"thinking_tokens": 701}), STOP),
        sse(start(), delta(output_tokens_details={"thinking_tokens": -1}), STOP),
        sse(start(), delta(output_tokens_details={"thinking_tokens": "1"}), STOP),
        sse(start(), delta(output_tokens_details={"other_tokens": 1}), STOP),
        sse(start(), delta(output_tokens_details=5), STOP),
        sse(start(cache_creation_input_tokens=999), delta(), STOP),  # does not add up
        sse(start(cache_creation={"ephemeral_5m_input_tokens": 300, "other": 1}), delta(),
            STOP),
        sse(start(), {"type": "error", "error": {"type": "overloaded_error"}}, delta(), STOP),
        sse(start(), delta(), STOP) + b"data: {not json\n\n",
    ]  # fmt: skip
"""Usage reports that are missing, incomplete or not trusted."""


@pytest.mark.parametrize("data", UNTRUSTED)
def test_a_missing_partial_or_invalid_report_keeps_the_whole_reservation(data: bytes) -> None:
    settled = ga.charge(metered(data), PRICE, reservation=123_456)
    assert settled.charged == 123_456
    assert settled.reason != "reported"


@pytest.mark.parametrize(
    ("streamed", "chunk"),
    [
        (False, b"x" * 1_000),  # a plain body that never ends
        (True, b"x" * 1_000),  # one line that never ends
        (True, b"data: " + b"x" * 994 + b"\n"),  # one event that never ends
        (True, b"data:\n" * 200),  # the same, in empty lines
    ],
)
def test_the_meter_never_holds_more_than_its_limit(streamed: bool, chunk: bytes) -> None:
    meter = ga.UsageMeter(streamed=streamed, max_bytes=10_000)
    for _ in range(100):
        meter.feed(chunk)
        assert len(meter._buffer) + len(meter._plain) + sum(map(len, meter._data)) <= 10_000
        assert len(meter._data) <= 10_000
    meter.feed(sse(start(), delta(), STOP))  # a good report afterwards changes nothing
    meter.finish()
    assert ga.charge(meter, PRICE, reservation=123) == Settled(123, 123, "response too large")


def test_a_long_stream_of_ordinary_events_is_not_too_large() -> None:
    """The limit is on one event, not on the whole stream."""
    text = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "x" * 100}}
    meter = ga.UsageMeter(streamed=True, max_bytes=2_000)
    for event in (start(), *[text] * 200, delta(), STOP):
        meter.feed(sse(event))
    meter.finish()
    assert ga.charge(meter, PRICE, reservation=10 * DOLLAR).reason == "reported"


def test_a_report_above_the_reservation_is_charged_in_full_and_halts_the_attempt() -> None:
    data = body(max_tokens=2_000)
    budget = Budget(limit=50 * DOLLAR, policy=POLICY)
    ticket, admitted = budget.admit(data)
    huge_input = start(input_tokens=admitted.input_estimate * 3)  # the estimate was wrong
    meter = metered(sse(huge_input, delta(output_tokens=2_000), STOP))
    settled = budget.settle(ticket, ga.charge(meter, PRICE, admitted.reservation))
    assert settled.charged > admitted.reservation  # never capped
    assert settled.overrun == settled.charged - admitted.reservation
    assert budget.halted
    assert budget.overruns == settled.overrun
    assert budget.spent() == settled.charged
    with pytest.raises(RequestRefused, match="stopped") as refused:
        budget.admit(data)
    assert refused.value.kind == "budget_exceeded"


@pytest.mark.parametrize("data", UNTRUSTED)
def test_an_untrusted_report_halts_the_attempt(data: bytes) -> None:
    request = body(max_tokens=2_000)
    budget = Budget(limit=50 * DOLLAR, policy=POLICY)
    ticket, admitted = budget.admit(request)
    settled = budget.settle(ticket, ga.charge(metered(data), PRICE, admitted.reservation))
    assert settled.charged == admitted.reservation
    assert not settled.trusted
    assert budget.halted
    assert budget.halt_reason is not None
    assert "not trusted" in budget.halt_reason
    assert budget.spent() == admitted.reservation
    with pytest.raises(RequestRefused, match="stopped") as refused:
        budget.admit(request)
    assert refused.value.kind == "budget_exceeded"
    assert budget.in_flight == {}  # the refusal reserved nothing


class Gateway:
    """The gateway's request loop as P5 part 2 wires it: admit, forward, meter,
    settle. ``forwarded`` counts what reached the provider."""

    def __init__(self, budget: Budget, responses: list[bytes]) -> None:
        self.budget = budget
        self.responses = responses
        self.forwarded: list[bytes] = []

    def handle(self, request: bytes) -> int:
        try:
            ticket, admitted = self.budget.admit(request)
        except RequestRefused as refused:
            return refused.status
        self.forwarded.append(admitted.body)
        reply = self.responses[len(self.forwarded) - 1]
        self.budget.settle(ticket, ga.charge(metered(reply), PRICE, admitted.reservation))
        return 200


GOOD = sse(start(), delta(), STOP)


@pytest.mark.parametrize("bad", [UNTRUSTED[0], UNTRUSTED[3], UNTRUSTED[9], UNTRUSTED[-1]])
def test_after_an_untrusted_report_nothing_more_is_forwarded(bad: bytes) -> None:
    gateway = Gateway(Budget(limit=500 * DOLLAR, policy=POLICY), [GOOD, bad, GOOD, GOOD])
    request = body(max_tokens=2_000)
    statuses = [gateway.handle(request) for _ in range(6)]
    assert statuses == [200, 200, 429, 429, 429, 429]
    assert len(gateway.forwarded) == 2  # the good one, then the untrusted one: no more


def test_after_an_overrun_nothing_more_is_forwarded() -> None:
    request = body(max_tokens=2_000)
    _, admitted = Budget(limit=500 * DOLLAR, policy=POLICY).admit(request)
    over = sse(start(input_tokens=admitted.input_estimate * 3), delta(output_tokens=2_000), STOP)
    gateway = Gateway(Budget(limit=500 * DOLLAR, policy=POLICY), [GOOD, over, GOOD])
    statuses = [gateway.handle(request) for _ in range(4)]
    assert statuses == [200, 200, 429, 429]
    assert len(gateway.forwarded) == 2
    assert gateway.budget.halt_reason == "a request cost more than its reservation"


def test_requests_in_flight_settle_but_nothing_new_is_admitted_after_a_halt() -> None:
    request = body(max_tokens=2_000)
    budget = Budget(limit=500 * DOLLAR, policy=POLICY)
    first, a = budget.admit(request)
    second, b = budget.admit(request)  # both in flight
    budget.settle(first, ga.charge(metered(UNTRUSTED[0]), PRICE, a.reservation))
    with pytest.raises(RequestRefused, match="not trusted"):
        budget.admit(request)
    budget.settle(second, ga.charge(metered(GOOD), PRICE, b.reservation))  # still settles
    assert budget.halted  # a good report later never lifts the halt
    assert "not trusted" in (budget.halt_reason or "")
    with pytest.raises(RequestRefused):
        budget.admit(request)
    assert budget.in_flight == {}


def test_a_complete_valid_report_lets_the_attempt_go_on() -> None:
    gateway = Gateway(Budget(limit=500 * DOLLAR, policy=POLICY), [GOOD] * 5)
    assert [gateway.handle(body(max_tokens=2_000)) for _ in range(5)] == [200] * 5
    assert not gateway.budget.halted


def test_writes_without_a_breakdown_are_charged_at_the_one_hour_rate() -> None:
    first = {"type": "message_start", "message": {"usage": {"input_tokens": 0,
             "cache_creation_input_tokens": 1_000, "output_tokens": 0}}}  # fmt: skip
    settled = ga.charge(metered(sse(first, delta(output_tokens=0), STOP)), PRICE, 10 * DOLLAR)
    assert settled.charged == ga._cost(1_000, PRICE.cache_write_1h)


def test_a_plain_response_is_settled_from_its_body() -> None:
    message = {"type": "message", "stop_reason": "end_turn",
               "content": [{"type": "text", "text": "hi"}],
               "usage": {"input_tokens": 10, "output_tokens": 5}}  # fmt: skip
    settled = ga.charge(metered(json.dumps(message).encode(), streamed=False), PRICE, DOLLAR)
    assert settled.charged == ga._cost(10, PRICE.input) + ga._cost(5, PRICE.output)
    for broken in (b"{oops", json.dumps(message | {"usage": {"input_tokens": 10}}).encode(),
                   json.dumps(message | {"stop_reason": None}).encode()):  # fmt: skip
        assert ga.charge(metered(broken, streamed=False), PRICE, 99).charged == 99


# -- the guarantee --------------------------------------------------------------------


def test_any_usage_within_the_estimate_and_max_tokens_fits_its_reservation() -> None:
    """When the input estimate holds, the reservation covers any billing split:
    output is bounded by the granted max_tokens, input by the estimate."""
    rng = random.Random(1137)  # noqa: S311 - a fixed, reproducible sample
    for price in (PRICE, LONG):
        policy = AdmissionPolicy(prices={MODEL: price})
        for _ in range(300):
            size = rng.choice([10, 1_000, 50_000, 190_000, 260_000])
            hour = rng.random() < 0.5  # only then can the provider bill 1-hour writes
            marker = {"type": "ephemeral", "ttl": "1h" if hour else "5m"}
            text = {"type": "text", "text": "y" * size, "cache_control": marker}
            data = body(max_tokens=rng.randint(1_024, 200_000),
                        messages=[{"role": "user", "content": [text]}])  # fmt: skip
            try:
                _, admitted = Budget(limit=500 * DOLLAR, policy=policy).admit(data)
            except RequestRefused:
                assert price is PRICE  # only the long input without long-context prices
                continue
            bound = admitted.input_estimate
            cuts = sorted(rng.randint(0, bound) for _ in range(3))
            parts = [cuts[0], cuts[1] - cuts[0], cuts[2] - cuts[1], bound - cuts[2]]
            if not hour:
                parts[1], parts[2] = parts[1] + parts[2], 0
            meter = UsageMeter(streamed=True, input_tokens=parts[0], cache_write_5m=parts[1],
                               cache_write_1h=parts[2], cache_read=parts[3],
                               output_tokens=admitted.max_tokens, started=True, delta=True,
                               stopped=True)  # fmt: skip
            assert ga.charge(meter, price, admitted.reservation).overrun == 0


def test_spend_stays_within_the_budget_plus_the_overruns_in_flight() -> None:
    """Adversarial settlements, including overruns, from 8 threads: every
    admission fits the budget when made; after the first overrun, none is."""
    data = body(max_tokens=8_000)
    limit = 7 * reservation(data, 8_000) + 12_345
    budget = Budget(limit=limit, policy=POLICY)
    peaks: list[int] = []
    lock = threading.Lock()

    def worker(seed: int) -> None:
        rng = random.Random(seed)  # noqa: S311 - test data
        for _ in range(200):
            try:
                ticket, admitted = budget.admit(data)
            except RequestRefused:
                continue
            with lock:
                peaks.append(budget.settled - budget.overruns + sum(budget.in_flight.values()))
            cost = rng.choice([0, admitted.reservation, 3 * admitted.reservation])
            budget.settle(ticket, Settled(cost, admitted.reservation, "reported"))

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert max(peaks) <= limit
    assert budget.halted
    assert budget.spent() <= limit + budget.overruns


def test_the_approved_defaults() -> None:
    """Maintainer decision on #121 (2026-11-13): configurable estimates of 32
    framing and 1000 tool-overhead tokens; images off; no beta allowed."""
    assert (POLICY.message_overhead_tokens, POLICY.tool_overhead_tokens) == (32, 1_000)
    assert POLICY.image_tokens is None
    assert POLICY.allowed_betas == frozenset()
    default = ga.policy_from_json(json.dumps({"prices": {MODEL: {"input": 1, "output": 2,
        "cache_write_5m": 3, "cache_write_1h": 4, "cache_read": 1}}}))  # fmt: skip
    assert (default.message_overhead_tokens, default.tool_overhead_tokens) == (32, 1_000)
    assert (default.image_tokens, default.allowed_betas) == (None, frozenset())


def test_the_policy_comes_from_json() -> None:
    rates = {"input": 1, "output": 2, "cache_write_5m": 3, "cache_write_1h": 4, "cache_read": 1}
    text = json.dumps({"prices": {MODEL: rates}, "max_output_tokens": 8_000,
                       "allowed_betas": ["x-2025"], "image_tokens": 4_000,
                       "message_overhead_tokens": 48, "tool_overhead_tokens": 1_500})  # fmt: skip
    policy = ga.policy_from_json(text)
    assert (policy.message_overhead_tokens, policy.tool_overhead_tokens) == (48, 1_500)
    assert max(policy.prices[MODEL].input_rates(1)) == 4
    assert (policy.max_output_tokens, policy.image_tokens) == (8_000, 4_000)
    assert policy.allowed_betas == frozenset({"x-2025"})
    with pytest.raises(ValueError, match="positive"):
        ModelPrice(input=0, output=1, cache_write_5m=1, cache_write_1h=1, cache_read=1)
    with pytest.raises(ValueError, match="threshold"):
        ModelPrice(input=1, output=1, cache_write_5m=1, cache_write_1h=1, cache_read=1,
                   long_context_threshold=5)  # fmt: skip


def test_halt_stops_the_attempt_without_a_charge() -> None:
    budget = Budget(limit=50 * DOLLAR, policy=POLICY)
    budget.halt("provider status 500")
    assert (budget.halted, budget.halt_reason, budget.spent()) == (True, "provider status 500", 0)
    with pytest.raises(RequestRefused, match="provider status 500"):
        budget.admit(body(max_tokens=2_000))
    budget.halt("later")  # the first reason stays
    assert budget.halt_reason == "provider status 500"

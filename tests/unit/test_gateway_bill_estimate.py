# SPDX-License-Identifier: Apache-2.0
"""The input estimate that starts from the last billed request (ADR-0051)."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from ilmar.adapters.podman import gateway_admission as ga
from ilmar.adapters.podman import model_gateway

MODEL = "claude-test"
PRICE = ga.ModelPrice(
    input=4_000_000, output=20_000_000, cache_write_5m=5_000_000, cache_write_1h=8_000_000,
    cache_read=200_000,
)  # fmt: skip
POLICY = ga.AdmissionPolicy(prices={MODEL: PRICE})
TOOL = {"name": "Bash", "input_schema": {"type": "object"}}
MARK = {"cache_control": {"type": "ephemeral"}}
TASK = "Fix the bug. " + "x" * 40_000
FIRST: dict[str, Any] = {
    "model": MODEL,
    "max_tokens": 2_000,
    "system": [{"type": "text", "text": "You write code.", **MARK}],
    "tools": [TOOL],
    "messages": [{"role": "user", "content": [{"type": "text", "text": TASK, **MARK}]}],
}
REPLY = [
    {"role": "assistant", "content": [{"type": "text", "text": "Looking."}]},
    {"role": "user", "content": [{"type": "text", "text": "output", **MARK}]},
]


def encoded(request: dict[str, Any]) -> bytes:
    return json.dumps(request).encode()


def later(**changes: Any) -> dict[str, Any]:
    """The next request: the first one again, its marker moved, with more added."""
    request = copy.deepcopy(FIRST)
    request["messages"] = [{"role": "user", "content": TASK}, *copy.deepcopy(REPLY)]
    request.update(changes)
    return request


def billed(budget: ga.Budget, tokens: int = 9_000, output: int = 500, **settled: Any) -> None:
    ticket, admitted = budget.admit(encoded(FIRST))
    assert not admitted.from_bill
    budget.settle(
        ticket,
        ga.Settled(1, admitted.reservation, settled.get("reason", ga.REPORTED), tokens, output),
    )


def budget() -> ga.Budget:
    return ga.Budget(limit=10_000_000, policy=POLICY)


def test_a_continuation_starts_from_the_bill_and_adds_only_what_is_new() -> None:
    spent = budget()
    billed(spent)
    _, admitted = spent.admit(encoded(later()))
    new = sum(len(json.dumps(m, separators=(",", ":"))) for m in REPLY) + 4 * 32
    assert admitted.from_bill
    assert admitted.input_estimate == 9_500 + new
    assert admitted.input_estimate < len(encoded(later())) // 3


@pytest.mark.parametrize(
    "change",
    [
        {"system": "Another system prompt."},
        {"tools": [TOOL, {"name": "Read", "input_schema": {"type": "object"}}]},
        {"output_config": {"effort": "max"}},
        {"messages": [{"role": "user", "content": TASK + "."}, *REPLY]},
        {"messages": [{"role": "user", "content": "A summary."}]},
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": TASK, "cache_control": {"hidden": "y" * 999}}
                    ],
                },
                *REPLY,
            ]
        },
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": TASK,
                            "cache_control": {"type": "ephemeral", "ttl": []},
                        }
                    ],
                },
                *REPLY,
            ]
        },
    ],
)
def test_anything_changed_earlier_falls_back_to_the_bytes(change: dict[str, Any]) -> None:
    spent = budget()
    billed(spent)
    _, admitted = spent.admit(encoded(later(**change)))
    assert not admitted.from_bill
    assert admitted.input_estimate > len(encoded(later(**change)))


def test_an_estimate_is_never_above_the_bytes() -> None:
    spent = budget()
    billed(spent, tokens=10_000_000)
    _, admitted = spent.admit(encoded(later()))
    assert not admitted.from_bill
    assert admitted.input_estimate < 50_000


def test_an_untrusted_report_carries_nothing_over() -> None:
    spent = budget()
    ticket, admitted = spent.admit(encoded(FIRST))
    spent.settle(ticket, ga.Settled(1, admitted.reservation, "incomplete"))
    assert spent.halted
    assert not spent._bills


@pytest.mark.parametrize("keep", ["all", {"type": "thinking_turns", "value": 1}])
def test_a_bill_is_used_only_when_nothing_earlier_is_removed(keep: object) -> None:
    edits = {"edits": [{"type": "clear_thinking_20251015", "keep": keep}]}
    managed = {**later(), "context_management": edits}
    betas = (ga.CONTEXT_MANAGEMENT,)
    assert (ga.shape_of(managed, betas) is None) is (keep != "all")


def test_a_repeated_key_is_refused() -> None:
    twice = encoded(FIRST).replace(b'{"model"', b'{"messages": [], "model"', 1)
    with pytest.raises(ga.RequestRefused, match="repeats a key"):
        budget().admit(twice)


def test_the_record_keeps_how_close_the_estimates_were() -> None:
    lines = [
        model_gateway.READY,
        "USAGE ticket=0 input=900 estimate=5000 from=bytes",
        "USAGE ticket=1 input=1000 estimate=1400 from=bill",
        "USAGE ticket=2 input=1200 estimate=1100 from=bill",
        "CLOSED admitted=0 settled=0 charged=0 open=0",
    ]
    spend = model_gateway.parse_spend(lines)
    assert (spend["from_bill"], spend["smallest_margin"]) == (2, -100)

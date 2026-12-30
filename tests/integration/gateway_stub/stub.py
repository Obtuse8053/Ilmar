# SPDX-License-Identifier: Apache-2.0
"""A stand-in model API for the gateway compatibility test (ADR-0037).

Runs inside the sandbox, next to the real Claude Code, on ``127.0.0.1``. It
answers every request with a short valid reply and records each request's
shape (never its prompt text) as one JSON line, so the test can check what
pinned Claude Code sends through a plain-HTTP ``ANTHROPIC_BASE_URL``.

Usage: ``python3 stub.py <port> <log file> <expected token> [<bind address>]``.
The bind address defaults to ``127.0.0.1``; the separate-sidecar test runs it
on the host's own address, as the provider the gateway forwards to.

If a file named ``refuse-cap`` is next to the log file, every model request
is refused as the real API refused the capped workspace in the Gate 1 test
(#93): HTTP 400, ``invalid_request_error``, the workspace usage-limit message.

If a file named ``outage`` is there, every model request meets the outage it
names (#193): an HTTP status, ``html-<status>`` (a proxy's page, not the API's
JSON), ``halted`` (the gateway's own refusal of a stopped attempt), ``reset``
(the connection closes without an answer) or ``hang`` (no answer at all).

If a file named ``slow-tool`` is there, the first answer is a call of the Bash
tool with the command in that file, so a test can make a tool take a while.
Standard library only.
"""

from __future__ import annotations

import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

PORT, LOG, TOKEN = int(sys.argv[1]), sys.argv[2], sys.argv[3]
BIND = sys.argv[4] if len(sys.argv) > 4 else "127.0.0.1"
REFUSE_CAP = os.path.join(os.path.dirname(os.path.abspath(LOG)), "refuse-cap")
OUTAGE = os.path.join(os.path.dirname(os.path.abspath(LOG)), "outage")
SLOW_TOOL = os.path.join(os.path.dirname(os.path.abspath(LOG)), "slow-tool")
OUTAGE_ERRORS = {
    500: ("api_error", "Internal server error"),
    529: ("overloaded_error", "Overloaded"),
}
CAP_REFUSAL = json.dumps(
    {
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "message": "You have reached your specified workspace API usage limits. "
            "You will regain access on 2026-12-01 at 00:00 UTC.",
        },
    }
).encode()
SERVER_TOOL_PREFIXES = ("web_search", "web_fetch", "code_execution", "bash_2", "text_editor_2")


def _cache_markers(value: Any) -> list[str]:
    """Every ``cache_control`` in the request, as JSON: what caching it asks for."""
    found: list[str] = []
    todo = [value]
    while todo:
        item = todo.pop()
        if isinstance(item, dict):
            if "cache_control" in item:
                found.append(json.dumps(item["cache_control"], sort_keys=True))
            todo.extend(item.values())
        elif isinstance(item, list):
            todo.extend(item)
    return sorted(found)


def _shape(path: str, headers: Any, body: bytes) -> dict[str, Any]:
    """What the request is, without its content."""
    try:
        data = json.loads(body) if body else {}
    except ValueError:
        data = {"unparsable": True}
    if not isinstance(data, dict):
        data = {}
    tools = data.get("tools") or []
    blocks: set[str] = set()
    for message in data.get("messages") or []:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            blocks.update(b.get("type", "?") for b in content if isinstance(b, dict))
    thinking = data.get("thinking")
    return {
        "path": path,
        "auth_ok": headers.get("x-api-key") == TOKEN
        or headers.get("authorization") == f"Bearer {TOKEN}",
        "auth_present": bool(headers.get("x-api-key") or headers.get("authorization")),
        "beta": headers.get("anthropic-beta"),
        "version": headers.get("anthropic-version"),
        "bytes": len(body),
        "model": data.get("model"),
        "max_tokens": data.get("max_tokens"),
        "stream": bool(data.get("stream")),
        "thinking_budget": thinking.get("budget_tokens") if isinstance(thinking, dict) else None,
        "tool_types": sorted({t.get("type", "custom") for t in tools if isinstance(t, dict)}),
        "server_tools": sorted(
            {
                str(t.get("type"))
                for t in tools
                if isinstance(t, dict) and str(t.get("type", "")).startswith(SERVER_TOOL_PREFIXES)
            }
        ),
        "content_blocks": sorted(blocks),
        "messages": len(data.get("messages") or []),
        "cache_markers": _cache_markers(data),
    }


REAL_USAGE = {"service_tier": "standard", "inference_geo": "global", "speed": "standard"}
"""What the real API reports besides the counts (#198)."""


def _sse(model: str, command: str | None = None) -> bytes:
    """A streamed "OK", or a call of the Bash tool with ``command``."""
    usage = {**REAL_USAGE, "input_tokens": 10, "output_tokens": 1}
    block: dict[str, Any] = {"type": "text", "text": ""}
    delta = {"type": "text_delta", "text": "OK"}
    if command is not None:
        block = {"type": "tool_use", "id": "toolu_stub", "name": "Bash", "input": {}}
        delta = {
            "type": "input_json_delta",
            "partial_json": json.dumps({"command": command, "description": "Wait"}),
        }
    events = [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_stub",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": usage,
                },
            },
        ),
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": block,
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": delta,
            },
        ),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {
                    "stop_reason": "end_turn" if command is None else "tool_use",
                    "stop_sequence": None,
                },
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 1,
                    "output_tokens_details": {"thinking_tokens": 0},
                    "iterations": [{"type": "message", "input_tokens": 10, "output_tokens": 1}],
                },
            },
        ),
        ("message_stop", {"type": "message_stop"}),
    ]
    return b"".join(
        f"event: {name}\ndata: {json.dumps(data)}\n\n".encode() for name, data in events
    )


def _message(model: str) -> bytes:
    return json.dumps(
        {
            "id": "msg_stub",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": "OK"}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {
                **REAL_USAGE,
                "input_tokens": 10,
                "output_tokens": 1,
                "output_tokens_details": {"thinking_tokens": 0},
            },
        }
    ).encode()


class Handler(BaseHTTPRequestHandler):
    def _record(self, body: bytes) -> dict[str, Any]:
        shape = _shape(self.path, self.headers, body)
        shape["method"] = self.command
        with open(LOG, "a", encoding="utf-8") as log:
            log.write(json.dumps(shape) + "\n")
        return shape

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("content-type", content_type)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _outage(self, kind: str) -> None:
        if kind == "hang":
            time.sleep(600)
        if kind in ("hang", "reset"):
            self.close_connection = True
            return
        if kind.startswith("html-"):
            status = int(kind[5:])
            self._send(status, b"<html><body>upstream error</body></html>", "text/html")
            return
        if kind == "halted":  # as model_gateway.py refuses it
            status, name, message = 429, "budget_exceeded", "the attempt is halted"
        else:
            status = int(kind)
            name, message = OUTAGE_ERRORS.get(status, ("api_error", "Service unavailable"))
        error = {"type": "error", "error": {"type": name, "message": message}}
        self._send(status, json.dumps(error).encode(), "application/json")

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        shape = self._record(body)
        if not shape["auth_ok"]:
            self._send(
                401,
                b'{"type":"error","error":{"type":"authentication_error",'
                b'"message":"stub: unexpected credential"}}',
                "application/json",
            )
            return
        model = str(shape["model"] or "stub")
        path = self.path.split("?")[0]
        if os.path.exists(OUTAGE) and path.startswith("/v1/messages"):
            with open(OUTAGE, encoding="utf-8") as kind:
                self._outage(kind.read().strip())
        elif os.path.exists(REFUSE_CAP) and path.startswith("/v1/messages"):
            self._send(400, CAP_REFUSAL, "application/json")
        elif path.endswith("/count_tokens"):
            self._send(200, b'{"input_tokens": 10}', "application/json")
        elif path.endswith("/v1/messages"):
            if shape["stream"]:
                command = None
                if os.path.exists(SLOW_TOOL) and "tool_result" not in shape["content_blocks"]:
                    with open(SLOW_TOOL, encoding="utf-8") as slow:
                        command = slow.read().strip()
                self._send(200, _sse(model, command), "text/event-stream")
            else:
                self._send(200, _message(model), "application/json")
        else:
            self._send(
                404,
                b'{"type":"error","error":{"type":"not_found_error","message":"stub"}}',
                "application/json",
            )

    def do_GET(self) -> None:
        self._record(b"")
        self._send(
            404,
            b'{"type":"error","error":{"type":"not_found_error","message":"stub"}}',
            "application/json",
        )

    def log_message(self, *args: object) -> None:
        pass


if __name__ == "__main__":
    ThreadingHTTPServer((BIND, PORT), Handler).serve_forever()

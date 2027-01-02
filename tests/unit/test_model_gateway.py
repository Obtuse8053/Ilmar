# SPDX-License-Identifier: Apache-2.0
"""The model gateway sidecar, in process (ADR-0037 §1, #111 P4).

A stand-in provider runs on loopback over plain HTTP; the gateway forwards to
it. The real-Podman topology (a separate sidecar on the sandbox's private
network) is tested in ``tests/integration/test_podman_gateway.py``.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import http.client
import io
import ipaddress
import json
import os
import re
import socket
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from ilmar.adapters.podman import model_gateway as mg

MODEL = "claude-opus-5-5"
POLICY = json.dumps({
    "prices": {MODEL: {"input": 5_000_000, "output": 25_000_000, "cache_write_5m": 6_250_000,
                       "cache_write_1h": 10_000_000, "cache_read": 500_000}},
    "allowed_betas": ["claude-code-20250219"],
})  # fmt: skip
BUDGET = 10_000_000  # ten dollars
USER = {"role": "user", "content": "Reply with OK."}
BODY = json.dumps(
    {"model": MODEL, "max_tokens": 2_000, "stream": True, "messages": [USER]}
).encode()


def sse(*events: dict[str, object]) -> bytes:
    return b"".join(
        b"event: " + str(e.get("type")).encode() + b"\ndata: " + json.dumps(e).encode() + b"\n\n"
        for e in events
    )


GOOD = sse(
    {"type": "message_start", "message": {"usage": {"input_tokens": 12, "output_tokens": 1}}},
    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
    {"type": "message_delta", "usage": {"output_tokens": 3}},
    {"type": "message_stop"},
)
TOKEN = "ilmar-throwaway-token-0123456789abcdef"
KEY = "sk-ant-real-key-never-in-the-sandbox-42"
LOOPBACK = (ipaddress.ip_network("127.0.0.0/8"),)


LOCK = threading.Lock()


@dataclass
class Provider:
    """Records what reached it; answers with a short SSE stream."""

    seen: list[dict[str, object]] = field(default_factory=list)
    hold: threading.Event | None = None
    payload: bytes = GOOD
    status: int = 200
    entered: threading.Event = field(default_factory=threading.Event)
    answers: list[tuple[int, bytes]] = field(default_factory=list)
    """Per request, in order of arrival: ``(status, payload)``; then the defaults."""

    def handler(self) -> type[BaseHTTPRequestHandler]:
        provider = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: object) -> None:
                pass

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["content-length"]))
                with LOCK:
                    provider.seen.append({
                        "path": self.path, "headers": dict(self.headers.items()), "body": body,
                        "betas": self.headers.get_all("anthropic-beta") or [],
                    })  # fmt: skip
                    status, payload = (
                        provider.answers.pop(0) if provider.answers
                        else (provider.status, provider.payload)
                    )  # fmt: skip
                provider.entered.set()
                if provider.hold is not None:
                    provider.hold.wait(5)
                self.send_response(status)
                self.send_header("content-type", "text/event-stream")
                self.send_header("request-id", "req_1")
                self.send_header("anthropic-ratelimit-requests-remaining", "9")
                self.send_header("anthropic-organization-id", "org-1")
                self.send_header("set-cookie", "tracking=1")
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        return Handler


@dataclass
class Running:
    gateway: mg.Gateway
    provider: Provider
    log: io.StringIO

    def post(
        self,
        path: str = "/v1/messages?beta=true",
        *,
        body: bytes = BODY,
        headers: dict[str, str] | None = None,
        method: str = "POST",
        betas: tuple[str, ...] = (),
    ) -> tuple[int, dict[str, str], bytes]:
        host, port = self.gateway.address
        connection = http.client.HTTPConnection(host, port, timeout=10)
        sent = {"x-api-key": TOKEN, "content-type": "application/json"}
        sent.update(headers or {})
        connection.putrequest(method, path, skip_accept_encoding=True)
        for name, value in sent.items():
            connection.putheader(name, value)
        for beta in betas:  # each its own header line, as a client may send
            connection.putheader("anthropic-beta", beta)
        connection.putheader("content-length", str(len(body)))
        connection.endheaders(body)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, {k.lower(): v for k, v in response.getheaders()}, data


def start(
    provider: Provider, *, policy: str = POLICY, budget: int = BUDGET, **limits: int
) -> Iterator[Running]:
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), provider.handler())
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    config = mg.GatewayConfig(
        token_sha256=hashlib.sha256(TOKEN.encode()).hexdigest(),
        key=KEY,
        upstream=mg.Upstream("http", "127.0.0.1", upstream.server_address[1]),
        clients=LOOPBACK,
        policy=policy,
        budget=budget,
        **limits,
    )
    log = io.StringIO()
    gateway = mg.Gateway(("127.0.0.1", 0), config, log=log)
    threading.Thread(target=gateway.serve_forever, daemon=True).start()
    try:
        yield Running(gateway, provider, log)
    finally:
        gateway.shutdown()
        upstream.shutdown()
        upstream.server_close()


@pytest.fixture
def running() -> Iterator[Running]:
    yield from start(Provider())


def test_a_request_is_forwarded_with_the_real_key_and_never_the_token(running: Running) -> None:
    status, headers, data = running.post(
        headers={
            "anthropic-version": "2023-06-01",
            "anthropic-beta": "claude-code-20250219",
            "x-stainless-lang": "js",
            "cookie": "c=1",
            "proxy-authorization": "Basic Zm9v",
            "x-forwarded-for": "10.0.0.1",
        }
    )
    assert status == 200
    assert data == GOOD
    (seen,) = running.provider.seen
    sent = {k.lower(): v for k, v in seen["headers"].items()}  # type: ignore[attr-defined]
    assert sent["x-api-key"] == KEY
    assert seen["path"] == "/v1/messages?beta=true"
    assert seen["body"] == BODY
    assert seen["betas"] == ["claude-code-20250219"]
    for dropped in ("authorization", "cookie", "proxy-authorization", "x-forwarded-for"):
        assert dropped not in sent
    assert sent["anthropic-version"] == "2023-06-01"
    assert sent["x-stainless-lang"] == "js"
    assert TOKEN not in json.dumps(sent)
    assert headers["request-id"] == "req_1"
    assert headers["anthropic-ratelimit-requests-remaining"] == "9"
    assert "set-cookie" not in headers
    assert "anthropic-organization-id" not in headers


@pytest.mark.parametrize("trickle", [False, True], ids=["silent", "trickling"])
def test_a_body_that_does_not_arrive_in_time_is_refused(
    running: Running, monkeypatch: pytest.MonkeyPatch, trickle: bool
) -> None:
    """A client that stops sending, or sends a byte now and then, cannot hold a
    handler: nothing is reserved, sent or halted, and the next request is served."""
    monkeypatch.setattr(mg._Handler, "timeout", 0.5)
    with socket.create_connection(running.gateway.address, timeout=10) as client:
        client.sendall(
            f"POST /v1/messages HTTP/1.1\r\nhost: g\r\nx-api-key: {TOKEN}\r\n"
            f"content-length: {len(BODY)}\r\n\r\n".encode()
        )
        stop = threading.Event()

        def send_slowly() -> None:
            with contextlib.suppress(OSError):
                while not stop.wait(0.1):
                    client.sendall(b" ")

        sender = threading.Thread(target=send_slowly, daemon=True)
        if trickle:
            sender.start()
        started = time.monotonic()
        answer = client.recv(65536)
        waited = time.monotonic() - started
        stop.set()
        if trickle:
            sender.join(5)
    assert answer.startswith(b"HTTP/1.1 408 ")
    assert waited < 5  # a trickled body would otherwise take len(BODY) * 0.1 s
    assert running.provider.seen == []
    assert not running.gateway.budget.halted
    monkeypatch.undo()
    assert running.post()[0] == 200


def test_a_slow_answer_is_not_cut_off_by_the_client_timeout(
    running: Running, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The limit is on sending the request, not on waiting for the model."""
    monkeypatch.setattr(mg._Handler, "timeout", 0.3)
    running.provider.hold = threading.Event()
    threading.Timer(1.0, running.provider.hold.set).start()
    status, _, data = running.post()
    assert (status, data) == (200, GOOD)
    assert not running.gateway.budget.halted


def test_an_oversized_response_halts_cleanly_and_is_still_passed_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = b"data: " + b"x" * 200_000 + b"\n\n" + GOOD
    provider = Provider(payload=payload)
    for running in start(provider):
        meter = running.gateway.admission.UsageMeter
        monkeypatch.setattr(
            running.gateway.admission, "UsageMeter", functools.partial(meter, max_bytes=100_000)
        )
        status, _, data = running.post()
        assert (status, data) == (200, payload)
        assert "reason=response_too_large" in running.log.getvalue()
        assert running.gateway.budget.halted
        assert running.post()[0] == 429
        assert len(provider.seen) == 1


def test_a_bearer_token_is_accepted_too(running: Running) -> None:
    status, _, _ = running.post(headers={"x-api-key": "", "authorization": f"Bearer {TOKEN}"})
    assert status == 401  # an empty x-api-key next to it is a wrong credential
    host, port = running.gateway.address
    connection = http.client.HTTPConnection(host, port, timeout=10)
    connection.request("POST", "/v1/messages", body=BODY,
                       headers={"authorization": f"Bearer {TOKEN}"})  # fmt: skip
    assert connection.getresponse().status == 200


@pytest.mark.parametrize(
    "headers",
    [
        {"x-api-key": "wrong"},
        {"x-api-key": KEY},  # not even the real key
        {"x-api-key": TOKEN, "authorization": "Bearer wrong"},
        {"x-api-key": TOKEN, "authorization": f"Basic {TOKEN}"},
    ],
)
def test_any_other_credential_is_refused_locally(running: Running, headers: dict[str, str]) -> None:
    status, _, data = running.post(headers=headers)
    assert status == 401
    assert json.loads(data)["error"]["type"] == "authentication_error"
    assert running.provider.seen == []


def test_no_credential_is_refused(running: Running) -> None:
    host, port = running.gateway.address
    connection = http.client.HTTPConnection(host, port, timeout=10)
    connection.request("POST", "/v1/messages", body=b"{}")
    assert connection.getresponse().status == 401
    assert running.provider.seen == []


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        ("POST", "/v1/complete", 404),
        ("POST", "/v1/messages/batches", 404),
        ("POST", "/v1/files", 404),
        ("POST", "/v1/messages?beta=true&x=1", 404),
        ("POST", "/v1/messages/../files", 404),
        ("GET", "/v1/models", 405),
        ("PUT", "/v1/messages", 405),
    ],
)
def test_only_the_messages_endpoints_are_served(
    running: Running, method: str, path: str, status: int
) -> None:
    assert running.post(path, method=method)[0] == status
    assert running.provider.seen == []


def test_count_tokens_is_served(running: Running) -> None:
    assert running.post("/v1/messages/count_tokens?beta=true")[0] == 200


def test_an_oversized_body_is_refused() -> None:
    for running in start(Provider(), max_request_bytes=len(BODY)):
        status, _, data = running.post(body=BODY + b" ")
        assert status == 413
        assert json.loads(data)["error"]["type"] == "request_too_large"
        assert running.post(body=BODY)[0] == 200
        assert len(running.provider.seen) == 1


def test_a_chunked_body_is_refused(running: Running) -> None:
    """Refused on the header alone, before any body is read. The headers are sent
    without a body: a client still writing chunks after the refusal would race
    the gateway's close (a broken pipe), which says nothing about the gateway."""
    host, port = running.gateway.address
    connection = http.client.HTTPConnection(host, port, timeout=10)
    try:
        connection.putrequest("POST", "/v1/messages", skip_accept_encoding=True)
        connection.putheader("x-api-key", TOKEN)
        connection.putheader("transfer-encoding", "chunked")
        connection.endheaders()
        response = connection.getresponse()
        assert response.status == 400
        assert b"chunked bodies are refused" in response.read()
    finally:
        connection.close()
    assert running.provider.seen == []


def test_a_client_outside_the_sandbox_network_is_refused() -> None:
    provider = Provider()
    for running in start(provider):
        object.__setattr__(
            running.gateway.config, "clients", (ipaddress.ip_network("10.99.0.0/16"),)
        )
        assert running.post()[0] == 403
        assert provider.seen == []


def test_requests_in_flight_are_limited() -> None:
    provider = Provider(hold=threading.Event())
    for running in start(provider, max_in_flight=1):
        first: list[int] = []

        def post_first(running: Running = running, first: list[int] = first) -> None:
            first.append(running.post()[0])

        thread = threading.Thread(target=post_first)
        thread.start()
        assert provider.entered.wait(5)
        status, _, data = running.post()
        assert status == 429
        assert json.loads(data)["error"]["type"] == "rate_limit_error"
        provider.hold.set()  # type: ignore[union-attr]
        thread.join(5)
        assert first == [200]
        assert len(provider.seen) == 1


def test_an_unreachable_provider_is_a_local_502() -> None:
    config = mg.GatewayConfig(
        token_sha256=hashlib.sha256(TOKEN.encode()).hexdigest(),
        key=KEY,
        upstream=mg.Upstream("http", "127.0.0.1", 9),  # discard: nothing listens
        clients=LOOPBACK,
        policy=POLICY,
        budget=BUDGET,
    )
    log = io.StringIO()
    gateway = mg.Gateway(("127.0.0.1", 0), config, log=log)
    threading.Thread(target=gateway.serve_forever, daemon=True).start()
    try:
        client = Running(gateway, Provider(), log)
        status, _, data = client.post()
        assert status == 502
        assert json.loads(data)["error"]["type"] == "api_error"
        # Nothing was sent: no charge and nothing to review, but the attempt halts.
        (line,) = charges(log)
        assert "charged=0 " in line
        assert "reason=provider_not_connected" in line
        assert gateway.budget.halted
        status, _, data = client.post()
        assert (status, json.loads(data)["error"]["type"]) == (429, "budget_exceeded")
        gateway.close(1.0)
        spend = mg.parse_spend(log.getvalue().splitlines())
        assert (spend["closed"], spend["charged"], spend["uncertain"]) == (True, 0, None)
    finally:
        gateway.shutdown()


def test_the_log_holds_no_credential_header_or_body(running: Running) -> None:
    running.post(body=BODY.replace(b"Reply with OK.", b"secret-prompt hello"))
    running.post(headers={"x-api-key": "wrong"})
    text = running.log.getvalue()
    assert "ilmar-gateway READY" in text
    assert "REQUEST POST /v1/messages 200" in text
    assert "refused=authentication_error" in text
    for leaked in (KEY, TOKEN, "secret-prompt", "wrong"):
        assert leaked not in text
    assert KEY not in repr(running.gateway.config)


# -- configuration --------------------------------------------------------------------


def test_the_upstream_must_be_https_unless_plain_http_is_allowed_for_tests() -> None:
    assert mg.Upstream.parse("https://api.anthropic.com", allow_plain_http=False) == (
        mg.Upstream("https", "api.anthropic.com", 443)
    )
    with pytest.raises(ValueError, match="https"):
        mg.Upstream.parse("http://api.anthropic.com", allow_plain_http=False)
    for bad in ("https://h/v1", "https://u:p@h", "ftp://h", "https://h?x=1"):
        with pytest.raises(ValueError, match="upstream"):
            mg.Upstream.parse(bad, allow_plain_http=True)


def hand_over(fifo: Path, data: bytes) -> threading.Thread:
    """The coordinator's side: once the gateway announces the FIFO, write into it."""

    def write() -> None:
        while not fifo.exists():
            time.sleep(0.01)
        descriptor = os.open(fifo, os.O_WRONLY)
        os.write(descriptor, data)
        os.close(descriptor)

    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    return writer


def test_the_key_comes_through_a_fifo_that_is_removed_after(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fifo = tmp_path / "key"
    writer = hand_over(fifo, (KEY + "\n").encode())
    assert mg.read_key(str(fifo)) == KEY
    writer.join(5)
    assert not fifo.exists()  # gone once read: nothing is left to find
    assert capsys.readouterr().out == mg.AWAITING_KEY + "\n"


@pytest.mark.parametrize("content", [b"", b"\n", b"two\nlines\n", b"nul\0", b"x" * 5000])
def test_a_bad_key_is_refused_and_the_fifo_still_removed(tmp_path: Path, content: bytes) -> None:
    fifo = tmp_path / "key"
    hand_over(fifo, content)
    with pytest.raises(ValueError, match="key"):
        mg.read_key(str(fifo))
    assert not fifo.exists()


def test_the_gateway_is_given_a_digest_never_the_token() -> None:
    with pytest.raises(ValueError, match="token_sha256"):
        mg.GatewayConfig(token_sha256=TOKEN, key=KEY, upstream=mg.Upstream("https", "h", 443),
                         clients=LOOPBACK, policy=POLICY, budget=BUDGET)  # fmt: skip


def test_only_the_adapter_builders_can_route_an_agent_through_the_gateway() -> None:
    """ADR-0044: the gateway is reachable only through the explicit runner and
    runtime options; the configuration loader and the CLI never choose it."""
    src = Path(__file__).resolve().parents[2] / "src" / "ilmar"
    for module in ("config.py", "cli.py"):
        assert "GATEWAY" not in (src / module).read_text(), module
        assert "GatewaySettings" not in (src / module).read_text(), module


# -- spending controls (P5 part 2) ----------------------------------------------------


def request_body(**fields: object) -> bytes:
    base: dict[str, object] = json.loads(BODY)
    base.update(fields)
    return json.dumps(base).encode()


def charges(log: io.StringIO) -> list[str]:
    return [line for line in log.getvalue().splitlines() if line.startswith("CHARGE ")]


def test_max_tokens_is_lowered_to_the_policy_before_forwarding(running: Running) -> None:
    status, _, _ = running.post(body=request_body(max_tokens=128_000))
    assert status == 200
    (seen,) = running.provider.seen
    assert json.loads(seen["body"])["max_tokens"] == 32_000  # type: ignore[arg-type]
    assert "max_tokens_from=128000" in running.log.getvalue()


def test_max_tokens_is_lowered_to_what_the_budget_affords() -> None:
    provider = Provider()
    for running in start(provider, budget=200_000):  # twenty cents
        assert running.post(body=request_body(max_tokens=32_000))[0] == 200
        sent = json.loads(provider.seen[0]["body"])["max_tokens"]  # type: ignore[arg-type]
        assert 1_024 <= sent < 8_000  # 25 dollars per million output tokens
        (line,) = charges(running.log)
        assert "reason=reported" in line
        assert "halted=false" in line


def test_a_request_the_budget_cannot_cover_is_never_forwarded() -> None:
    provider = Provider()
    for running in start(provider, budget=20_000):  # two cents: below 1024 tokens
        status, _, data = running.post()
        assert (status, json.loads(data)["error"]["type"]) == (429, "budget_exceeded")
        assert provider.seen == []


def test_a_good_report_is_charged_from_usage_and_the_attempt_goes_on(running: Running) -> None:
    for _ in range(3):
        assert running.post()[0] == 200
    lines = charges(running.log)
    assert len(lines) == 3
    assert all("reason=reported" in line and "halted=false" in line for line in lines)
    assert "charged=135 " in lines[0]  # 12 input and 3 output tokens, rounded up


@pytest.mark.parametrize(
    ("payload", "status"),
    [
        (sse({"type": "message_start", "message": {"usage": {"input_tokens": 1}}},
             {"type": "message_stop"}), 200),
        (GOOD.replace(b'"type": "text"', b'"type": "server_tool_use"'), 200),
        (GOOD.replace(b'"output_tokens": 3}', b'"output_tokens": 3, "new_thing": 1}'), 200),
        (b'{"type": "error", "error": {"type": "overloaded_error"}}', 529),
        (b'{"type": "error", "error": {"type": "invalid_request_error"}}', 400),
    ],
)  # fmt: skip
def test_untrusted_usage_or_an_error_halts_and_nothing_more_is_forwarded(
    payload: bytes, status: int
) -> None:
    provider = Provider(payload=payload, status=status)
    for running in start(provider):
        assert running.post()[0] == status
        (line,) = charges(running.log)
        assert "halted=true" in line
        assert "reason=reported" not in line
        for _ in range(3):
            code, _, data = running.post()
            assert (code, json.loads(data)["error"]["type"]) == (429, "budget_exceeded")
        assert len(provider.seen) == 1


def test_every_beta_header_is_read_and_one_refused_value_refuses_the_request(
    running: Running,
) -> None:
    status, _, data = running.post(betas=("claude-code-20250219", "web-search-2025-03-05"))
    assert status == 400
    assert "web-search" in json.loads(data)["error"]["message"]
    assert running.provider.seen == []


def test_kept_betas_are_rebuilt_into_one_header_and_unused_denied_ones_dropped(
    running: Running,
) -> None:
    betas = ("claude-code-20250219", "advanced-tool-use-2025-11-20", "claude-code-20250219")
    assert running.post(betas=betas)[0] == 200
    (seen,) = running.provider.seen
    assert seen["betas"] == ["claude-code-20250219"]
    assert "dropped_betas=advanced-tool-use-2025-11-20" in running.log.getvalue()


def test_a_server_tool_is_refused_before_anything_is_sent(running: Running) -> None:
    body = request_body(tools=[{"type": "web_search_20250305", "name": "web_search"}])
    assert running.post(body=body)[0] == 400
    assert running.provider.seen == []
    assert charges(running.log) == []


def test_counting_tokens_is_checked_but_never_charged(running: Running) -> None:
    body = json.dumps({"model": MODEL, "messages": [{"role": "user", "content": "x"}]})
    assert running.post("/v1/messages/count_tokens", body=body.encode())[0] == 200
    assert charges(running.log) == []
    assert running.gateway.budget.spent() == 0
    bad = json.dumps({"model": MODEL, "messages": [], "tools": [{"type": "web_search_x"}]})
    assert running.post("/v1/messages/count_tokens", body=bad.encode())[0] == 400


def test_the_gateway_refuses_to_start_without_a_valid_policy() -> None:
    with pytest.raises((ValueError, KeyError)):
        mg.Gateway(("127.0.0.1", 0), mg.GatewayConfig(
            token_sha256=hashlib.sha256(TOKEN.encode()).hexdigest(), key=KEY,
            upstream=mg.Upstream("https", "h", 443), clients=LOOPBACK,
            policy=json.dumps({"prices": {}}), budget=BUDGET))  # fmt: skip
    with pytest.raises(ValueError, match="positive"):
        mg.GatewayConfig(token_sha256=hashlib.sha256(TOKEN.encode()).hexdigest(), key=KEY,
                         upstream=mg.Upstream("https", "h", 443), clients=LOOPBACK,
                         policy=POLICY, budget=0)  # fmt: skip


def test_the_charge_log_holds_no_body_or_provider_text() -> None:
    payload = GOOD.replace(b'"output_tokens": 3}', b'"output_tokens": 3, "x y\\u00e9<z>": 1}')
    for running in start(Provider(payload=payload)):
        running.post(body=request_body(messages=[{"role": "user", "content": "secret-prompt"}]))
        (line,) = charges(running.log)
        assert "secret-prompt" not in running.log.getvalue()
        reason = line.split("reason=")[1].split(" ")[0]
        assert re.fullmatch(r"[A-Za-z0-9.:_-]+", reason)


PLAIN_GOOD = json.dumps({"type": "message", "stop_reason": "end_turn",
                         "content": [{"type": "text", "text": "OK"}],
                         "usage": {"input_tokens": 12, "output_tokens": 3}}).encode()  # fmt: skip


@pytest.mark.parametrize(
    ("payload", "status", "known"),
    [
        (GOOD, 500, False),  # a well-formed report under an error status
        (GOOD, 529, False),
        (GOOD, 201, False),  # any status but 200
        (b"", 302, False),
        (PLAIN_GOOD, 400, False),
        (b" " * (mg.MAX_ERROR_BYTES + 1), 500, False),
        (b"<html>bad gateway</html>", 502, True),
        (b"", 503, True),
        (b"not json at all", 429, True),
        (b'{"type": "error", "error": {"message": "bad request"}}', 400, True),
    ],
)
def test_every_non_200_response_halts_whatever_its_body(
    payload: bytes, status: int, known: bool
) -> None:
    """All are charged in full. Only a plain, complete error needs no spend review."""
    provider = Provider(payload=payload, status=status)
    for running in start(provider):
        assert running.post()[0] == status
        (line,) = charges(running.log)
        reservation = line.split("reservation=")[1].split(" ")[0]
        assert f"charged={reservation} " in line  # the whole reservation is kept
        assert f"reason=provider_{'error' if known else 'status'}_{status} " in line
        assert "halted=true" in line
        running.gateway.close(1.0)
        assert (record(running)["uncertain"] is None) is known


LIMIT = b'{"type": "error", "error": {"message": "workspace API usage limits"}}'


@pytest.mark.parametrize(("path", "body"), [("/v1/messages", BODY),
                                            ("/v1/messages/count_tokens", None)])  # fmt: skip
@pytest.mark.parametrize(("status", "limit"), [(400, True), (429, True), (500, False)])
def test_a_limit_is_named_in_the_record_and_in_every_later_refusal(
    path: str, body: bytes | None, status: int, limit: bool
) -> None:
    """The agent may ask again after the refusal: what it is told then must not
    look like an outage (#205)."""
    for running in start(Provider(payload=LIMIT, status=status)):
        assert running.post(path, body=body or COUNT)[0] == status
        message = json.loads(running.post()[2])["error"]["message"]
        assert ("usage limit" in message) is limit
        running.gateway.close(1.0)
        assert ("_usage_limit" in running.log.getvalue()) is limit
        assert record(running)["uncertain"] is None


def test_nothing_more_is_forwarded_after_a_provider_error() -> None:
    provider = Provider(payload=b'{"type": "error"}', status=529)
    for running in start(provider):
        assert running.post()[0] == 529
        for _ in range(2):
            code, _, data = running.post()
            assert (code, json.loads(data)["error"]["type"]) == (429, "budget_exceeded")
        assert len(provider.seen) == 1  # nothing more reached the provider


@pytest.mark.parametrize(
    "answer",
    [
        b"",  # closed without an answer
        b"HTTP/1.1 529 Overloaded\r\ncontent-length: 50\r\n\r\n{",  # cut off
        b"HTTP/1.1 529 Overloaded\r\ntransfer-encoding: chunked\r\n\r\n5\r\n{",
        b"HTTP/1.1 529 Overloaded\r\n\r\n{}",  # no length: its end cannot be known
    ],
)
def test_a_connection_lost_after_the_request_was_sent_is_uncertain(answer: bytes) -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:

        def serve() -> None:
            connection, _ = server.accept()
            with connection:
                seen = b""
                while b"\r\n\r\n" not in seen or not seen.endswith(BODY[-20:]):
                    seen += connection.recv(65536)
                connection.sendall(answer)

        threading.Thread(target=serve, daemon=True).start()
        config = mg.GatewayConfig(
            token_sha256=hashlib.sha256(TOKEN.encode()).hexdigest(), key=KEY,
            upstream=mg.Upstream("http", "127.0.0.1", server.getsockname()[1]),
            clients=LOOPBACK, policy=POLICY, budget=BUDGET,
        )  # fmt: skip
        log = io.StringIO()
        gateway = mg.Gateway(("127.0.0.1", 0), config, log=log)
        threading.Thread(target=gateway.serve_forever, daemon=True).start()
        try:
            with contextlib.suppress(http.client.HTTPException, OSError):
                Running(gateway, Provider(), log).post()
            gateway.close(5.0)
        finally:
            gateway.shutdown()
    spend = mg.parse_spend(log.getvalue().splitlines())
    assert spend["uncertain"] is not None
    assert spend["charged"] > 0
    assert gateway.budget.halted


@pytest.mark.parametrize(
    "payload",
    [
        GOOD.replace(b"event: message_stop", b"event: message_stop\n\nevent: billing")[:-2],
        GOOD + b'event: message_billing_notice\ndata: {"type": "message_billing_notice"}\n\n',
        GOOD[:-1],  # the final blank line is missing
        GOOD + b"data: {trunc",
    ],
)
def test_a_malformed_or_truncated_stream_halts(payload: bytes) -> None:
    provider = Provider(payload=payload)
    for running in start(provider):
        assert running.post()[0] == 200
        (line,) = charges(running.log)
        reservation = line.split("reservation=")[1].split(" ")[0]
        assert f"charged={reservation} " in line
        assert "halted=true" in line
        assert running.post()[0] == 429
        assert len(provider.seen) == 1


# -- counting requests: never charged, but a provider failure halts (#124 review) ------

COUNT = json.dumps({"model": MODEL, "messages": [USER]}).encode()


def halts(log: io.StringIO) -> list[str]:
    return [line for line in log.getvalue().splitlines() if line.startswith("HALT ")]


@pytest.mark.parametrize("status", [400, 429, 500, 503, 529, 201])
def test_a_failed_counting_request_halts_without_a_charge(status: int) -> None:
    provider = Provider(payload=b'{"type": "error"}', status=status)
    for running in start(provider):
        assert running.post("/v1/messages/count_tokens", body=COUNT)[0] == status
        assert charges(running.log) == []
        assert running.gateway.budget.spent() == 0  # nothing charged
        (line,) = halts(running.log)
        assert f"reason=provider_status_{status}" in line
        assert running.gateway.budget.halted
        for path, body in (("/v1/messages", BODY), ("/v1/messages/count_tokens", COUNT)):
            code, _, data = running.post(path, body=body)
            assert (code, json.loads(data)["error"]["type"]) == (429, "budget_exceeded")
        assert len(provider.seen) == 1  # nothing more reached the provider


def test_an_unreachable_provider_on_counting_halts_without_a_charge() -> None:
    config = mg.GatewayConfig(
        token_sha256=hashlib.sha256(TOKEN.encode()).hexdigest(), key=KEY,
        upstream=mg.Upstream("http", "127.0.0.1", 9), clients=LOOPBACK,
        policy=POLICY, budget=BUDGET,
    )  # fmt: skip
    log = io.StringIO()
    gateway = mg.Gateway(("127.0.0.1", 0), config, log=log)
    threading.Thread(target=gateway.serve_forever, daemon=True).start()
    try:
        client = Running(gateway, Provider(), log)
        assert client.post("/v1/messages/count_tokens", body=COUNT)[0] == 502
        assert charges(log) == []
        assert gateway.budget.spent() == 0
        assert "reason=provider_not_connected" in halts(log)[0]
        code, _, data = client.post()
        assert (code, json.loads(data)["error"]["type"]) == (429, "budget_exceeded")
    finally:
        gateway.shutdown()


def test_a_good_counting_request_neither_charges_nor_halts(running: Running) -> None:
    running.provider.payload = b'{"input_tokens": 12}'
    assert running.post("/v1/messages/count_tokens", body=COUNT)[0] == 200
    assert (charges(running.log), halts(running.log)) == ([], [])
    assert not running.gateway.budget.halted
    running.provider.payload = GOOD
    assert running.post()[0] == 200


# -- closing and the final record (ADR-0039) -----------------------------------------


def record(running: Running) -> dict[str, object]:
    return mg.parse_spend(running.log.getvalue().splitlines())


def test_closing_writes_a_final_record_that_matches_the_lines_before_it(
    running: Running,
) -> None:
    for _ in range(2):
        assert running.post()[0] == 200
    assert record(running)["closed"] is False  # no final record yet: maybe incomplete
    running.gateway.close(1.0)
    running.gateway.close(1.0)  # idempotent: one final record
    found = record(running)
    assert found["closed"] is True
    assert (found["requests"], found["charged"], found["uncertain"]) == (2, 270, None)
    (closed,) = [line for line in running.log.getvalue().splitlines() if line.startswith("CLOSED")]
    assert closed == "CLOSED admitted=2 settled=2 charged=270 open=0"


def test_a_closed_gateway_admits_nothing_more(running: Running) -> None:
    running.gateway.close(1.0)
    status, _, data = running.post()
    assert (status, json.loads(data)["error"]["type"]) == (503, "overloaded_error")
    assert running.provider.seen == []
    assert "ADMIT" not in running.log.getvalue()


def test_closing_waits_for_a_request_in_flight_to_settle() -> None:
    provider = Provider(hold=threading.Event())
    for running in start(provider):
        sent = threading.Thread(target=running.post)
        sent.start()
        assert provider.entered.wait(5)
        closer = threading.Thread(target=running.gateway.close, args=(5.0,))
        closer.start()
        time.sleep(0.2)
        assert "CLOSED" not in running.log.getvalue()  # still draining
        provider.hold.set()  # type: ignore[union-attr]
        closer.join(5)
        sent.join(5)
        found = record(running)
        assert (found["closed"], found["requests"], found["uncertain"]) == (True, 1, None)


def test_a_request_outlasting_the_drain_is_uncertain() -> None:
    provider = Provider(hold=threading.Event())
    for running in start(provider):
        sent = threading.Thread(target=running.post)
        sent.start()
        assert provider.entered.wait(5)
        running.gateway.close(0.1)
        found = record(running)
        assert found["closed"] is True
        assert found["uncertain"] == "1 request(s) still in flight when the gateway closed"
        provider.hold.set()  # type: ignore[union-attr]
        sent.join(5)
        assert record(running)["requests"] == 1  # its late charge still counts


R = "ilmar-gateway READY"
A = "ADMIT ticket=1 reservation=500"
C = ("CHARGE ticket=1 charged=100 reservation=500 overrun=0 reason=reported "
     "spent=100 halted=false")  # fmt: skip
PROVIDER_ERROR = ("CHARGE ticket=1 charged=500 reservation=500 overrun=0 reason=provider_error_529 "
         "spent=500 halted=true")  # fmt: skip
NOT_CONNECTED = ("CHARGE ticket=1 charged=0 reservation=500 overrun=0 "
                 "reason=provider_not_connected spent=0 halted=true")  # fmt: skip


@pytest.mark.parametrize("reason", ["provider_error_200", "provider_error_400_usage",
                                    "provider_error_5290",
                                    "provider_status_529", "provider_unreachable",
                                    "gateway_error", "provider_error_529x"])  # fmt: skip
def test_any_other_failure_is_uncertain(reason: str) -> None:
    line = PROVIDER_ERROR.replace("provider_error_529", reason)
    assert mg.parse_spend([R, A, line])["uncertain"] is not None
    assert mg.parse_spend([R, A, PROVIDER_ERROR])["uncertain"] is None


@pytest.mark.parametrize(
    "lines",
    [
        [A, C],  # no READY: an ADMIT before the gateway started
        [R, A, R, C],  # restarted: its earlier state is lost
        [R, C],  # a charge without its admission
        [R, A, A],  # admitted twice
        [R, A, "CLOSED admitted=1 settled=0 charged=0 open=1", "CLOSED admitted=1 settled=0 "
         "charged=0 open=1"],  # two final records
        [R, A, C, "CLOSED admitted=2 settled=1 charged=100 open=0"],  # a line is missing
        [R, A, C, "CLOSED admitted=1 settled=1 charged=90 open=0"],  # totals differ
        [R, "CLOSED admitted=0 settled=0 charged=0 open=0", A],  # admitted after closing
        [R, "ADMIT ticket=x reservation=1"],  # not understood
        [R, "CLOSED admitted=0"],
        ["ilmar-gateway READY again"],
        [R, A, C.replace("reservation=500", "reservation=400")],  # not its admission's
        [R, A, C.replace("overrun=0", "overrun=5")],  # an overrun that is not there
        [R, "ADMIT ticket=1 reservation=50", C.replace("reservation=500", "reservation=50")
         .replace("overrun=0", "overrun=0")],  # charged 100 over 50: overrun must be 50
        # A provider error is the whole reservation, no connection is nothing, both halt.
        [R, A, PROVIDER_ERROR.replace("charged=500", "charged=100")],
        [R, A, PROVIDER_ERROR.replace("halted=true", "halted=false")],
        [R, A, PROVIDER_ERROR.replace("error_529", "not_connected")],
        [R, A, NOT_CONNECTED.replace("halted=true", "halted=false")],
    ],
)  # fmt: skip
def test_an_inconsistent_record_is_not_trusted(lines: list[str]) -> None:
    with pytest.raises(ValueError, match="gateway"):
        mg.parse_spend(lines)


def test_a_charge_beyond_its_reservation_carries_exactly_the_overrun() -> None:
    over = ("CHARGE ticket=1 charged=130 reservation=100 overrun=30 reason=reported "
            "spent=130 halted=false")  # fmt: skip
    found = mg.parse_spend([R, "ADMIT ticket=1 reservation=100", over])
    assert (found["charged"], found["overrun"], found["uncertain"]) == (130, 30, None)


def test_an_empty_or_cut_off_record_is_never_complete() -> None:
    assert mg.parse_spend([])["closed"] is False
    assert mg.parse_spend([R, A, C])["closed"] is False
    complete = mg.parse_spend([R, A, C, "CLOSED admitted=1 settled=1 charged=100 open=0"])
    assert (complete["closed"], complete["charged"], complete["uncertain"]) == (True, 100, None)


# -- an error in the gateway itself fails closed --------------------------------------


@pytest.mark.parametrize("path", ["/v1/messages", "/v1/messages/count_tokens"])
def test_an_error_inside_the_gateway_charges_the_reservation_and_halts(
    path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the request may have reached the provider, a fault in the gateway's
    own code leaves the cost unknown: it is settled like an untrusted report, the
    attempt halts, and nothing more is forwarded."""
    admission = mg.load_admission()

    def broken(self: object, chunk: bytes) -> None:
        raise RuntimeError("a bug in the meter")

    monkeypatch.setattr(admission.UsageMeter, "feed", broken)
    monkeypatch.setattr(mg, "load_admission", lambda path=None: admission)
    monkeypatch.setattr(mg._Handler, "handle_one_request", _quiet(mg._Handler.handle_one_request))
    provider = Provider()
    for running in start(provider):
        body = BODY if path == "/v1/messages" else COUNT
        with contextlib.suppress(http.client.HTTPException, OSError):
            running.post(path, body=body)  # the response is cut off
        assert len(provider.seen) == 1
        if path == "/v1/messages":
            (line,) = charges(running.log)
            assert "reason=gateway_error" in line
            assert "halted=true" in line
            reservation = re.search(r"reservation=(\d+)", line)
            assert reservation is not None
            assert f"charged={reservation[1]} " in line
        else:
            assert charges(running.log) == []
            assert halts(running.log) == [
                "HALT counting reason=gateway_error charged=0 halted=true"
            ]
        code, _, data = running.post()
        assert (code, json.loads(data)["error"]["type"]) == (429, "budget_exceeded")
        assert len(provider.seen) == 1
        spend = mg.parse_spend(running.log.getvalue().splitlines())
        assert spend["unsettled"] == 0


def _quiet(handle: Callable[[mg._Handler], None]) -> Callable[[mg._Handler], None]:
    """The server prints the error's traceback; keep test output clean."""

    def wrapped(self: mg._Handler) -> None:
        try:
            handle(self)
        except (RuntimeError, OSError):
            self.close_connection = True

    return wrapped


# -- faults during settlement itself and while writing the record (#138 review) -------


def _gateway_with(admission: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mg, "load_admission", lambda path=None: admission)
    monkeypatch.setattr(mg._Handler, "handle_one_request", _quiet(mg._Handler.handle_one_request))


def _attempt(running: Running) -> None:
    with contextlib.suppress(http.client.HTTPException, OSError):
        running.post(body=BODY)


def _nothing_more_is_forwarded(running: Running) -> None:
    code, _, data = running.post()
    assert (code, json.loads(data)["error"]["type"]) == (429, "budget_exceeded")
    code, _, data = running.post("/v1/messages/count_tokens", body=COUNT)
    assert code == 429
    assert len(running.provider.seen) == 1


def _closed_record(running: Running) -> dict[str, Any]:
    running.gateway.close(1.0)
    return mg.parse_spend(running.log.getvalue().splitlines())


def test_a_fault_computing_the_charge_charges_the_reservation_and_halts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admission = mg.load_admission()

    def broken(*_args: object) -> object:
        raise RuntimeError("a bug in charge()")

    monkeypatch.setattr(admission, "charge", broken)
    _gateway_with(admission, monkeypatch)
    for running in start(Provider()):
        _attempt(running)
        (line,) = charges(running.log)
        assert "reason=gateway_error" in line
        assert "halted=true" in line
        _nothing_more_is_forwarded(running)
        spend = _closed_record(running)
        assert spend["uncertain"] is not None  # not a trusted report
        assert spend["unsettled"] == 0


@pytest.mark.parametrize("halt_breaks_too", [False, True])
def test_a_fault_inside_budget_settlement_stops_forwarding_and_leaves_spend_uncertain(
    monkeypatch: pytest.MonkeyPatch, halt_breaks_too: bool
) -> None:
    """The budget itself cannot settle (and, worse, cannot halt): the gateway's own
    flag still stops every later request, and the record shows a request admitted
    but never settled."""
    admission = mg.load_admission()

    def broken(*_args: object) -> None:
        raise RuntimeError("a bug in Budget.settle")

    monkeypatch.setattr(admission.Budget, "settle", broken)
    if halt_breaks_too:
        monkeypatch.setattr(admission.Budget, "halt", broken)
    _gateway_with(admission, monkeypatch)
    for running in start(Provider()):
        _attempt(running)
        assert charges(running.log) == []
        assert running.gateway.failed == "gateway error"
        _nothing_more_is_forwarded(running)
        spend = _closed_record(running)
        assert spend["unsettled"] > 0
        assert "admitted but never settled" in spend["uncertain"]


def test_a_charge_line_that_cannot_be_written_stops_forwarding_and_leaves_spend_uncertain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The budget took the charge but the log did not: the request must not be
    charged twice, nothing more is forwarded, and the record (whose totals stay
    consistent) shows the request admitted but never settled."""
    _gateway_with(mg.load_admission(), monkeypatch)
    for running in start(Provider()):
        write = running.gateway.log
        failures: list[str] = []

        def flaky(line: str, write: Callable[[str], None] = write,
                  failures: list[str] = failures) -> None:  # fmt: skip
            if line.startswith("CHARGE") and not failures:
                failures.append(line)
                raise OSError("disk full")
            write(line)

        monkeypatch.setattr(running.gateway, "log", flaky)
        _attempt(running)
        assert len(failures) == 1  # tried once; never retried or re-charged
        assert charges(running.log) == []
        assert running.gateway.failed == "gateway error"
        assert running.gateway.budget.halted
        _nothing_more_is_forwarded(running)
        spend = _closed_record(running)  # CLOSED totals agree with the lines
        assert spend["unsettled"] > 0
        assert "admitted but never settled" in spend["uncertain"]


# -- adversarial: concurrency, the spending bound and crash recovery (#138) -----------

OVERRUN = sse(  # two million input tokens: ten dollars, far above any reservation
    {"type": "message_start",
     "message": {"usage": {"input_tokens": 2_000_000, "output_tokens": 1}}},
    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
    {"type": "message_delta", "usage": {"output_tokens": 3}},
    {"type": "message_stop"},
)  # fmt: skip
ERROR = b'{"type": "error", "error": {"type": "overloaded_error"}}'


def _concurrently(running: Running, count: int) -> list[threading.Thread]:
    def post(running: Running = running) -> None:
        with contextlib.suppress(http.client.HTTPException, OSError):
            running.post()

    threads = [threading.Thread(target=post) for _ in range(count)]
    for thread in threads:
        thread.start()
    return threads


def _wait_for(predicate: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 5
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


@pytest.mark.parametrize("in_flight", [1, 3])
def test_concurrent_overruns_are_bounded_by_the_requests_in_flight(in_flight: int) -> None:
    """ADR-0037 §4: spend is at most the budget plus the overruns of the requests in
    flight when the attempt halted; nothing is admitted after."""
    provider = Provider(hold=threading.Event(), payload=OVERRUN)
    for running in start(provider, max_in_flight=in_flight):
        threads = _concurrently(running, in_flight)
        _wait_for(lambda: len(provider.seen) == in_flight)
        provider.hold.set()  # type: ignore[union-attr]
        for thread in threads:
            thread.join(5)
        lines = charges(running.log)
        assert len(lines) == in_flight
        assert all("halted=true" in line for line in lines)
        budget = running.gateway.budget
        assert budget.halted
        assert budget.spent() <= BUDGET + budget.overruns
        code, _, data = running.post()
        assert (code, json.loads(data)["error"]["type"]) == (429, "budget_exceeded")
        assert len(provider.seen) == in_flight  # nothing after the halt
        spend = _closed_record(running)
        assert spend["unsettled"] == 0


def test_an_untrusted_report_stops_admission_while_another_request_finishes() -> None:
    provider = Provider(hold=threading.Event(), answers=[(200, GOOD), (529, ERROR)])
    for running in start(provider, max_in_flight=2):
        threads = _concurrently(running, 2)
        _wait_for(lambda: len(provider.seen) == 2)
        provider.hold.set()  # type: ignore[union-attr]
        for thread in threads:
            thread.join(5)
        lines = charges(running.log)
        assert len(lines) == 2  # the one in flight is still charged, from its report
        assert any("reason=reported" in line for line in lines)
        assert running.gateway.budget.halted
        code, _, _ = running.post()
        assert code == 429
        assert len(provider.seen) == 2
        spend = _closed_record(running)
        assert spend["unsettled"] == 0


def test_trusted_reports_never_take_spend_past_the_budget() -> None:
    """Request after request, each well within its reservation, until the budget
    can no longer cover the next one: then it is refused locally, unforwarded."""
    provider = Provider()
    limit = 40_000  # four cents: about a hundred small requests, then too little
    for running in start(provider, budget=limit):
        for _ in range(500):
            code, _, data = running.post()
            if code != 200:
                break
        assert code == 429, (code, data[:200])
        assert json.loads(data)["error"]["type"] == "budget_exceeded"
        assert running.gateway.budget.spent() <= limit
        assert len(charges(running.log)) == len(provider.seen)
        assert not running.gateway.budget.halted  # refused, not halted: nothing unknown


def test_a_gateway_killed_mid_request_leaves_a_record_that_makes_spend_uncertain() -> None:
    """Crash recovery (ADR-0039): what a SIGKILL leaves behind (an ADMIT, no CHARGE,
    no CLOSED) is never a complete record; the reservation counts as unsettled."""
    provider = Provider(hold=threading.Event())
    for running in start(provider):
        threads = _concurrently(running, 1)
        assert provider.entered.wait(5)

        def admitted(log: io.StringIO = running.log) -> bool:
            return "ADMIT" in log.getvalue()

        _wait_for(admitted)
        killed = running.log.getvalue().splitlines()  # the log as a kill would leave it
        provider.hold.set()  # type: ignore[union-attr]
        for thread in threads:
            thread.join(5)
    spend = mg.parse_spend(killed)
    assert spend["uncertain"] is not None
    assert spend["unsettled"] > 0


# -- the failure flag and admission are atomic (#138 review, 2026-11-16) --------------


class Pause:
    """Holds the first call of a wrapped method just after it returns."""

    def __init__(self) -> None:
        self.reached, self.go, self.used = threading.Event(), threading.Event(), False

    def wrap(self, original: Callable[..., Any]) -> Callable[..., Any]:
        def held(*args: Any) -> Any:
            result = original(*args)
            if not self.used:
                self.used = True
                self.reached.set()
                assert self.go.wait(5)
            return result

        return held


def _in_thread(call: Callable[[], tuple[int, Any, bytes]]) -> tuple[threading.Thread, list[int]]:
    codes: list[int] = []

    def run() -> None:
        with contextlib.suppress(http.client.HTTPException, OSError):
            codes.append(call()[0])

    thread = threading.Thread(target=run)
    thread.start()
    return thread, codes


def _halt_breaks(admission: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: object) -> None:
        raise RuntimeError("a bug in Budget.halt")

    monkeypatch.setattr(admission.Budget, "halt", broken)


@pytest.mark.parametrize("halt_breaks", [False, True])
@pytest.mark.parametrize("path", ["/v1/messages", "/v1/messages/count_tokens"])
def test_a_request_past_the_early_check_is_refused_once_the_gateway_fails(
    path: str, halt_breaks: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Request A passes the unlocked failure check and the budget; the gateway then
    fails (and the budget may not even halt). A must not be forwarded."""
    admission = mg.load_admission()
    pause = Pause()
    method = "admit" if path == "/v1/messages" else "check"
    monkeypatch.setattr(admission.Budget, method, pause.wrap(getattr(admission.Budget, method)))
    if halt_breaks:
        _halt_breaks(admission, monkeypatch)
    _gateway_with(admission, monkeypatch)
    provider = Provider()
    for running in start(provider):
        body = BODY if path == "/v1/messages" else COUNT
        thread, codes = _in_thread(functools.partial(running.post, path, body=body))
        assert pause.reached.wait(5)  # A is between the budget and the last word
        if halt_breaks:
            with pytest.raises(RuntimeError):
                running.gateway.fail("gateway error")
        else:
            running.gateway.fail("gateway error")
        pause.go.set()
        thread.join(5)
        assert codes == [429]
        assert provider.seen == []  # never forwarded
        assert "ADMIT" not in running.log.getvalue()
        assert not running.gateway.budget.in_flight  # its reservation released
        spend = _closed_record(running)
        assert spend["unsettled"] == 0


@pytest.mark.parametrize("halt_breaks", [False, True])
def test_a_concurrent_fault_stops_a_request_waiting_to_be_admitted(
    halt_breaks: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same race from a real second request: B's own meter faults while A is
    held after the budget. B is charged its reservation; A is never sent."""
    admission = mg.load_admission()
    pause = Pause()
    monkeypatch.setattr(admission.Budget, "admit", pause.wrap(admission.Budget.admit))

    def broken(*_args: object) -> None:
        raise RuntimeError("a bug in the meter")

    monkeypatch.setattr(admission.UsageMeter, "feed", broken)
    if halt_breaks:
        _halt_breaks(admission, monkeypatch)
    _gateway_with(admission, monkeypatch)
    provider = Provider()
    for running in start(provider, max_in_flight=2):
        first, codes = _in_thread(running.post)
        assert pause.reached.wait(5)  # A is held
        _attempt(running)  # B: forwarded, then its meter faults
        assert running.gateway.failed == "gateway error"
        pause.go.set()
        first.join(5)
        assert codes == [429]
        assert len(provider.seen) == 1  # B only
        assert len(charges(running.log)) == (0 if halt_breaks else 1)
        spend = _closed_record(running)
        assert spend["uncertain"] is not None or charges(running.log)


# -- an ADMIT line that cannot be written (#138 review, 2026-11-17) -------------------


@pytest.mark.parametrize("halt_breaks", [False, True])
def test_an_admit_line_that_cannot_be_written_fails_closed(
    halt_breaks: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fault happens before forwarding, outside the forwarding handler: the
    request is never sent, nothing more is admitted (even if Budget.halt fails),
    and the record cannot pass as complete."""
    admission = mg.load_admission()
    if halt_breaks:
        _halt_breaks(admission, monkeypatch)
    _gateway_with(admission, monkeypatch)
    provider = Provider()
    for running in start(provider):
        write = running.gateway.log
        failures: list[str] = []

        def flaky(line: str, write: Callable[[str], None] = write,
                  failures: list[str] = failures) -> None:  # fmt: skip
            if line.startswith("ADMIT") and not failures:
                failures.append(line)
                raise OSError("disk full")
            write(line)

        monkeypatch.setattr(running.gateway, "log", flaky)
        _attempt(running)
        assert failures  # the ADMIT write was attempted and failed
        assert provider.seen == []  # never forwarded
        assert running.gateway.failed == "gateway error"
        assert running.gateway.budget.halted is not halt_breaks
        for path, body in (("/v1/messages", BODY), ("/v1/messages/count_tokens", COUNT)):
            code, _, data = running.post(path, body=body)
            assert (code, json.loads(data)["error"]["type"]) == (429, "budget_exceeded")
        assert provider.seen == []
        running.gateway.close(1.0)
        with pytest.raises(ValueError, match="missing lines"):  # never a complete record
            mg.parse_spend(running.log.getvalue().splitlines())

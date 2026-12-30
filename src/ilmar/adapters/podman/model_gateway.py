# SPDX-License-Identifier: Apache-2.0
"""Ilmar's model gateway: the sandbox's only route to the model (ADR-0037 §1).

This file runs on its own inside the gateway sidecar container
(``python3 -I model_gateway.py …``), so it uses only the standard library and
never imports ``ilmar``. The Podman adapter mounts it read-only.

What it does, for each request from the sandbox:

* serves only clients on the sandbox's private network;
* accepts only ``POST /v1/messages`` and ``POST /v1/messages/count_tokens``
  (optionally ``?beta=true``), with a ``Content-Length`` of at most
  ``--max-request-bytes`` and no other transfer encoding, sent within
  ``CLIENT_TIMEOUT`` seconds;
* accepts only the per-attempt throwaway token (``x-api-key`` or
  ``Authorization: Bearer``), compared by SHA-256 digest in constant time. The
  gateway is given the digest, never the token;
* forwards an allow-listed set of headers, drops every credential the sandbox
  sent, and adds the real key, which it holds only in memory. It receives the
  key through a FIFO in its own tmpfs (``--key-fifo``): the coordinator writes
  it there with ``podman exec`` on standard input, so the key never exists in
  a file, on the host or in the container, at any moment;
* allows at most ``--max-in-flight`` requests at once;
* admits each request against the attempt's budget (``gateway_admission``,
  loaded from beside this file): strict request shapes, every
  ``anthropic-beta`` header checked, ``max_tokens`` lowered to what the budget
  and the policy allow, and a reservation taken before anything is sent;
* streams the response back unchanged, with an allow-listed set of headers,
  meters the usage it reports, settles the reservation, then closes the
  connection. A report that is missing, incomplete or not understood, an
  error response, or a connection lost after the request was sent charges the
  whole reservation and halts the attempt: nothing more is forwarded. A
  provider that could not be connected to was sent nothing: that halts the
  attempt too, without a charge.

Everything refused is answered here in the provider's error shape, and
nothing reaches the provider. The log has one line per request (method, path,
status, sizes) and, for a metered request, one ``CHARGE`` line (micro-dollars,
reason, halt); never a header value, a body or a credential.

Its log is the attempt's spending record (ADR-0039): one ``READY`` line when
it starts serving, an ``ADMIT`` line before a metered request may reach the
provider and a ``CHARGE`` line when it is settled. On ``SIGUSR1`` it closes:
it admits nothing more, waits up to ``--drain-seconds`` for requests in
flight, then writes one ``CLOSED`` line with its own totals, so the
coordinator can tell a complete record from an empty or cut-off one.
"""

from __future__ import annotations

import argparse
import email.message
import hashlib
import hmac
import http.client
import importlib.util
import ipaddress
import json
import os
import re
import signal
import socket
import ssl
import sys
import threading
import time
import urllib.parse
from collections.abc import Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import ModuleType
from typing import IO, TYPE_CHECKING, Any

if TYPE_CHECKING:  # for the type checker only: at run time it is loaded from a file
    from ilmar.adapters.podman import gateway_admission as ga

PATHS = frozenset({"/v1/messages", "/v1/messages/count_tokens"})
QUERIES = frozenset({"", "beta=true"})
REQUEST_HEADERS = frozenset({"content-type", "accept", "anthropic-version", "user-agent"})
"""Forwarded as sent, along with ``x-stainless-*`` (SDK metadata). Nothing else.
``anthropic-beta`` is rebuilt from the values admission kept."""
MESSAGES = "/v1/messages"
_ADMIT = re.compile(r"ADMIT ticket=(\d{1,12}) reservation=(\d{1,16})")
_CHARGE = re.compile(
    r"CHARGE ticket=(\d{1,12}) charged=(\d{1,16}) reservation=(\d{1,16}) "
    r"overrun=(\d{1,16}) reason=([A-Za-z0-9.:_-]{1,80}) spent=\d{1,16} halted=(true|false)"
)
_PROVIDER_ERROR = re.compile(r"provider_error_[45]\d\d(?:_usage_limit)?")
_NOT_CONNECTED = "provider_not_connected"
_LIMIT = re.compile(
    rb"spend(?:ing)?[ _-]?limit|usage[ _-]?limit|workspace[^.\n]{0,40}limit|credit[ _-]?balance"
    rb"|billing|insufficient[ _-]?(?:credit|funds|quota)|quota[ _-]?exceeded|out of credits",
    re.IGNORECASE,
)
"""A 4xx answer that says this is a spend, usage or billing refusal: the same words
as ``claude_code.provider_errors``. The agent may ask again and then sees only this
gateway's own refusal, so that refusal must still say so (#205)."""
READY = "ilmar-gateway READY"
_USAGE = re.compile(r"USAGE ticket=\d{1,12} input=(\d{1,16}) estimate=(\d{1,16}) from=(bill|bytes)")
"""How close an estimate was to the bill (ADR-0051). Not part of the spend record."""
_CLOSED = re.compile(
    r"CLOSED admitted=(\d{1,12}) settled=(\d{1,12}) charged=(\d{1,16}) open=(\d{1,12})"
)


class _SpendRecord:
    """What ``parse_spend`` has read so far. Each line is checked against it."""

    def __init__(self) -> None:
        self.admitted: dict[int, int] = {}
        self.admits = self.settled = self.charged = self.overrun = 0
        self.ready = self.closed = False
        self.left_open = 0
        self.uncertain: str | None = None
        self.margins: list[int] = []  # estimate minus billed input, where a bill was used

    def start(self, line: str) -> None:
        if line != READY or self.ready:
            raise ValueError("the gateway started more than once: its record is incomplete")
        self.ready = True

    def admit(self, line: str) -> None:
        match = _ADMIT.fullmatch(line)
        if match is None or int(match[1]) in self.admitted or not self.ready or self.closed:
            raise ValueError("a gateway ADMIT line is not understood")
        self.admitted[int(match[1])] = int(match[2])
        self.admits += 1

    def charge(self, line: str) -> None:
        match = _CHARGE.fullmatch(line)
        if match is None:
            raise ValueError("a gateway CHARGE line is not understood")
        reserved = self.admitted.pop(int(match[1]), None)
        if reserved is None:
            raise ValueError("a gateway CHARGE line has no admission")
        charged, line_reserved, overrun = int(match[2]), int(match[3]), int(match[4])
        if line_reserved != reserved:
            raise ValueError("a gateway CHARGE line names another reservation")
        if overrun != max(0, charged - reserved):
            raise ValueError("a gateway CHARGE line's overrun does not add up")
        self.settled += 1
        self.charged += charged
        self.overrun += overrun
        reason = match[5]
        if reason == _NOT_CONNECTED or _PROVIDER_ERROR.fullmatch(reason):
            expected = 0 if reason == _NOT_CONNECTED else reserved
            if charged != expected or match[6] != "true":
                raise ValueError("a gateway CHARGE line does not fit its reason")
        elif reason != "reported":
            self.doubt(f"a report the gateway did not trust ({reason})")

    def close(self, line: str) -> None:
        match = _CLOSED.fullmatch(line)
        if match is None or self.closed or not self.ready:
            raise ValueError("a gateway CLOSED line is not understood")
        totals = (self.admits, self.settled, self.charged)
        if (int(match[1]), int(match[2]), int(match[3])) != totals:
            raise ValueError("the gateway's record is missing lines")
        self.closed, self.left_open = True, int(match[4])

    def doubt(self, why: str) -> None:
        """Only the first reason is kept."""
        if self.uncertain is None:
            self.uncertain = why

    def summary(self) -> dict[str, Any]:
        if self.left_open:
            self.doubt(f"{self.left_open} request(s) still in flight when the gateway closed")
        if self.admitted:
            self.doubt(f"{len(self.admitted)} request(s) admitted but never settled")
        return {
            "requests": self.settled + len(self.admitted), "charged": self.charged,
            "unsettled": sum(self.admitted.values()), "overrun": self.overrun,
            "uncertain": self.uncertain, "closed": self.closed,
            "from_bill": len(self.margins),
            "smallest_margin": min(self.margins, default=None),
        }  # fmt: skip


def parse_spend(lines: list[str]) -> dict[str, Any]:
    """What this gateway's own log says an attempt's model requests cost.

    Read by the runtime from the sidecar's log (ADR-0039). ``READY``,
    ``ADMIT``, ``CHARGE`` and ``CLOSED`` lines count; every other line is
    ignored. The record is *not trusted* (``ValueError``) when:

    * a line starts like one of those but does not parse;
    * ``READY`` appears more than once (the gateway restarted and lost its
      state) or an ``ADMIT`` comes before it;
    * a ticket is admitted twice, or charged without its admission;
    * a ``CHARGE`` names another reservation than its ``ADMIT``, or its
      overrun is not ``max(0, charged - reservation)``;
    * a ``CHARGE`` for a provider error is not the whole reservation, one for a
      provider never connected to is not zero, or either did not halt;
    * a ``CLOSED`` line's totals differ from the lines before it (lines are
      missing), it appears twice, or an ``ADMIT`` follows it.

    ``closed`` says whether the final record is there. Without it the record
    may be incomplete, and the caller must not take it as the whole cost.
    ``uncertain`` is the first reason the true cost is unknown even so: a
    settlement that was not a trusted report, or a request admitted but never
    settled. Two failures are *not* uncertain (ADR-0039 §5): the provider was
    never connected to, so nothing was sent; or it answered with a complete
    error, charged at the whole reservation. A ``CHARGE`` after
    ``CLOSED`` (a request that outlasted the drain) still counts."""
    record = _SpendRecord()
    for line in lines:
        if line.startswith("ilmar-gateway READY"):
            record.start(line)
        elif line.startswith("ADMIT"):
            record.admit(line)
        elif line.startswith("CHARGE"):
            record.charge(line)
        elif line.startswith("CLOSED"):
            record.close(line)
        elif (usage := _USAGE.fullmatch(line)) is not None and usage[3] == "bill":
            record.margins.append(int(usage[2]) - int(usage[1]))
    return record.summary()


ADMISSION_MODULE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gateway_admission.py")


def load_admission(path: str = ADMISSION_MODULE) -> ModuleType:
    """The admission module, loaded from its file: this script never imports
    ``ilmar``, so the sidecar needs only the two files."""
    spec = importlib.util.spec_from_file_location("ilmar_gateway_admission", path)
    if spec is None or spec.loader is None:
        raise ValueError(f"cannot load the admission module from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module by name
    spec.loader.exec_module(module)
    return module


RESPONSE_HEADERS = frozenset(
    {"content-type", "request-id", "retry-after", "x-should-retry", "cache-control"}
)
"""Returned as received, along with ``anthropic-ratelimit-*``. Nothing else: other
``anthropic-*`` headers name the operator's organization or are not known here."""
RATE_LIMIT_HEADERS = "anthropic-ratelimit-"
CREDENTIAL_HEADERS = ("x-api-key", "authorization")
UPSTREAM_TIMEOUT = 600.0
CONNECT_TIMEOUT = 30.0
"""For connecting to the provider (each address, and the TLS handshake)."""
MAX_ERROR_BYTES = 65536
"""A longer error response is not taken for a plain provider error."""
CLIENT_TIMEOUT = 60.0
"""How long the sandbox may take to send a request: this long for each read of
the request line and headers, and this long for the whole body."""
CHUNK = 65536
_TOKEN_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_PRINTABLE = re.compile(r"[^\x21-\x7e]")
_REASON = re.compile(r"[^A-Za-z0-9.:-]")


@dataclass(frozen=True, slots=True)
class Upstream:
    scheme: str
    host: str
    port: int

    @classmethod
    def parse(cls, value: str, *, allow_plain_http: bool) -> Upstream:
        parts = urllib.parse.urlsplit(value)
        if parts.scheme not in ("https", "http") or not parts.hostname:
            raise ValueError("the upstream must be an http(s) URL with a host")
        if parts.scheme == "http" and not allow_plain_http:
            raise ValueError("the upstream must use https")
        if parts.path not in ("", "/") or parts.query or parts.fragment or parts.username:
            raise ValueError("the upstream is a scheme, host and port only")
        port = parts.port or (443 if parts.scheme == "https" else 80)
        return cls(parts.scheme, parts.hostname, port)


@dataclass(frozen=True, slots=True)
class GatewayConfig:
    token_sha256: str
    key: str
    upstream: Upstream
    clients: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]
    policy: str
    """The admission policy, as JSON (prices and limits; no secret)."""
    budget: int
    """The attempt's model budget ``B``, in micro-dollars."""
    max_request_bytes: int = 4 * 1024 * 1024
    max_in_flight: int = 4

    def __post_init__(self) -> None:
        if not _TOKEN_DIGEST.match(self.token_sha256):
            raise ValueError("token_sha256 must be 64 lower-case hex digits")
        if not self.key or any(c in self.key for c in "\r\n\0"):
            raise ValueError("the key must be one non-empty line")
        if not self.clients:
            raise ValueError("at least one client network is needed")
        if self.max_request_bytes < 1 or self.max_in_flight < 1 or self.budget < 1:
            raise ValueError("limits must be positive")

    def __repr__(self) -> str:  # never the key
        return f"GatewayConfig(upstream={self.upstream!r}, clients={self.clients!r})"


class Gateway:
    """The server. ``serve_forever`` until ``shutdown``."""

    def __init__(
        self,
        listen: tuple[str, int],
        config: GatewayConfig,
        *,
        log: IO[str] | None = None,
        admission: ModuleType | None = None,
    ) -> None:
        self.config = config
        self.admission: Any = admission if admission is not None else load_admission()
        self.budget: ga.Budget = self.admission.Budget(
            limit=config.budget, policy=self.admission.policy_from_json(config.policy)
        )
        self._log = log if log is not None else sys.stdout
        self._log_lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(config.max_in_flight)
        # ADR-0039: admission and closing exclude each other, so no request is
        # admitted once closing has begun, and the totals match the log.
        self._state = threading.Condition()
        self._closing = False
        self._open: set[int] = set()
        self._admits = self._settled = self._charged = 0
        self._failed: str | None = None
        gateway = self

        class Handler(_Handler):
            owner = gateway

        self._server = ThreadingHTTPServer(listen, Handler)
        self._server.daemon_threads = True

    @property
    def address(self) -> tuple[str, int]:
        host, port = self._server.server_address[:2]
        return str(host), int(port)

    def serve_forever(self) -> None:
        self.log(READY)
        self._server.serve_forever(poll_interval=0.2)

    def shutdown(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def log(self, line: str) -> None:
        with self._log_lock:
            self._log.write(line + "\n")
            self._log.flush()

    def client_allowed(self, address: str) -> bool:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        return any(ip in network for network in self.config.clients)

    def authenticated(self, headers: email.message.Message) -> bool:
        offered: list[str] = []
        if (key := headers.get("x-api-key")) is not None:
            offered.append(key)
        if (authorization := headers.get("authorization")) is not None:
            scheme, _, token = authorization.partition(" ")
            offered.append(token if scheme.lower() == "bearer" else "")
        if not offered or len(headers.get_all("x-api-key") or []) > 1:
            return False
        expected = self.config.token_sha256.encode()
        return all(
            hmac.compare_digest(hashlib.sha256(o.encode()).hexdigest().encode(), expected)
            for o in offered
        )

    def try_acquire(self) -> bool:
        return self._slots.acquire(blocking=False)

    @property
    def closing(self) -> bool:
        with self._state:
            return self._closing

    def admit(self, ticket: int | None, reservation: int) -> str | None:
        """The last word before forwarding, atomic with ``fail()`` and closing:
        ``"failed"`` or ``"closing"`` refuses; otherwise a metered request is put
        on record and ``None`` lets it go. A request this admits before a fault
        is one in flight at the halt (ADR-0037 §4); none is admitted after. The
        earlier, unlocked checks only save work."""
        with self._state:
            if self._failed is not None:
                return "failed"
            if self._closing:
                return "closing"
            if ticket is not None:
                self._open.add(ticket)
                self._admits += 1
                try:
                    self.log(f"ADMIT ticket={ticket} reservation={reservation}")
                except BaseException:
                    # The record cannot be trusted any more. Refuse everything
                    # from now on, before anything else can fail: the flag is set
                    # here, under the lock, whatever Budget.halt does later. The
                    # ticket stays open, so the record reads as uncertain.
                    self._failed = "gateway error"
                    raise
            return None

    def record_charge(self, charged: int, line: str) -> None:
        """Put a settlement on record. The totals move only once the line is
        written, so ``CLOSED`` never claims a ``CHARGE`` the log does not hold:
        a line that could not be written leaves the request admitted but never
        settled, which makes the spend uncertain (ADR-0039)."""
        with self._state:
            self.log(line)
            self._settled += 1
            self._charged += charged

    @property
    def failed(self) -> str | None:
        """Why this gateway stopped forwarding after a fault of its own, if it did."""
        return self._failed

    def fail(self, reason: str) -> None:
        """Forward nothing more. Set before anything that could itself fail, and
        independent of the budget, so a fault inside settlement still stops the
        attempt; then the budget is halted too, if it still can be."""
        with self._state:  # excludes admit(): no request is admitted after this
            if self._failed is None:
                self._failed = reason
        self.budget.halt(reason)

    def finished(self, ticket: int) -> None:
        """The request's handling has ended, charged or not."""
        with self._state:
            self._open.discard(ticket)
            self._state.notify_all()

    def close(self, drain: float, *, clock: Any = time.monotonic) -> None:
        """Admit nothing more; wait up to ``drain`` seconds for requests in flight;
        then write the ``CLOSED`` line, once. A second call does nothing."""
        with self._state:
            if self._closing:
                return
            self._closing = True
            deadline = clock() + drain
            while self._open and (left := deadline - clock()) > 0:
                self._state.wait(min(left, 0.2))
            self.log(
                f"CLOSED admitted={self._admits} settled={self._settled} "
                f"charged={self._charged} open={len(self._open)}"
            )

    def release(self) -> None:
        self._slots.release()


class _RefusalError(Exception):
    """Not forwarded: what the client is told instead."""

    def __init__(self, status: int, kind: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.kind = kind


def _connection(upstream: Upstream) -> http.client.HTTPConnection:
    if upstream.scheme == "https":
        return http.client.HTTPSConnection(
            upstream.host, upstream.port, timeout=CONNECT_TIMEOUT,
            context=ssl.create_default_context(),
        )  # fmt: skip
    return http.client.HTTPConnection(upstream.host, upstream.port, timeout=CONNECT_TIMEOUT)


def _failure(status: int, error: bytes, *, complete: bool, metered: bool) -> str | None:
    """Why the provider's answer is a failure of its own, if it is."""
    limit = 400 <= status <= 499 and _LIMIT.search(error)
    what = f"{status} usage limit" if limit else f"{status}"
    if not metered and status != 200:
        return f"provider status {what}"
    if (
        400 <= status <= 599
        and complete
        and len(error) <= MAX_ERROR_BYTES
        and b'"usage"' not in error
    ):
        # The provider said, in full, that it gives no result, and reports no
        # usage: the whole reservation, and no doubt left (ADR-0039 §5).
        return f"provider error {what}"
    return None


class _Handler(BaseHTTPRequestHandler):
    owner: Gateway
    _settled: bool = False
    """Whether this request's settlement is on record (or, counting, halted on)."""
    _charged_in_budget: bool = False
    """Whether the budget holds this request's charge, on record or not."""
    protocol_version = "HTTP/1.1"
    timeout = CLIENT_TIMEOUT  # the socket's, from the first byte (socketserver)
    server_version = "ilmar-gateway"
    sys_version = ""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - the base class's name
        """Replaced by one line per request in ``_finish``."""

    def do_GET(self) -> None:
        self._refuse(405, "invalid_request_error", "method not allowed")

    do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = do_GET  # noqa: N815

    def do_POST(self) -> None:
        gateway = self.owner
        try:
            path, query = self._checked_target()
            body = self._checked_body()
            ticket, admitted = self._admitted(path, body)
        except _RefusalError as refused:
            return self._refuse(refused.status, refused.kind, str(refused))
        self._settled = self._charged_in_budget = False
        try:  # from here on it may reach the provider: on record
            self._forward(path, query, admitted, ticket)
        except BaseException:
            # A fault in the gateway itself (forwarding, metering, settling or
            # writing the record), after the request may have reached the
            # provider: its cost is unknown. First, forward nothing more,
            # whatever fails next. Then, unless the budget already holds this
            # request's charge, charge the whole reservation. A charge the log
            # could not take stays off the record: the request reads as admitted
            # but never settled, so the spend is uncertain and needs a person's
            # review (ADR-0039). The error then propagates; it is not silenced.
            gateway.fail("gateway error")
            if not self._charged_in_budget:
                self._settle(ticket, admitted, None, "gateway error")
            raise
        finally:
            gateway.release()
            if ticket is not None:
                gateway.finished(ticket)

    def _checked_target(self) -> tuple[str, str]:
        """The path and query of a request that may be served at all."""
        if not self.owner.client_allowed(self.client_address[0]):
            raise _RefusalError(403, "permission_error", "client not allowed")
        path, _, query = self.path.partition("?")
        if path not in PATHS or query not in QUERIES:
            raise _RefusalError(404, "not_found_error", "not served by this gateway")
        if not self.owner.authenticated(self.headers):
            raise _RefusalError(401, "authentication_error", "invalid x-api-key")
        return path, query

    def _checked_body(self) -> bytes:
        if self.headers.get("transfer-encoding") is not None:
            raise _RefusalError(400, "invalid_request_error", "chunked bodies are refused")
        try:
            length = int(self.headers.get("content-length", ""))
        except ValueError:
            raise _RefusalError(411, "invalid_request_error", "content-length required") from None
        if length < 0 or len(self.headers.get_all("content-length") or []) != 1:
            raise _RefusalError(400, "invalid_request_error", "bad content-length")
        if length > self.owner.config.max_request_bytes:
            raise _RefusalError(413, "request_too_large", "request body too large")
        try:
            body = self._body(length)
        except TimeoutError:
            raise _RefusalError(408, "timeout_error", "the request body took too long") from None
        if len(body) != length:
            raise _RefusalError(400, "invalid_request_error", "incomplete body")
        return body

    def _admitted(self, path: str, body: bytes) -> tuple[int | None, ga.Admitted]:
        """Reserve the request's cost and a slot, and put it on record. When it is
        refused, neither is kept."""
        gateway = self.owner
        if gateway.closing:
            raise _RefusalError(503, "overloaded_error", "the gateway is closed")
        if gateway.failed is not None:  # checked apart from the budget: see fail()
            raise _RefusalError(429, "budget_exceeded", "the attempt is halted")
        betas = self.headers.get_all("anthropic-beta") or []
        ticket: int | None = None
        try:
            if path == MESSAGES:
                ticket, admitted = gateway.budget.admit(body, betas)
            else:  # counting tokens: checked the same way, not billed, nothing reserved
                admitted = gateway.budget.check(body, betas)
        except gateway.admission.RequestRefused as refused:
            raise _RefusalError(refused.status, refused.kind, str(refused)) from None
        if not gateway.try_acquire():
            if ticket is not None:
                gateway.budget.release(ticket)
            raise _RefusalError(429, "rate_limit_error", "too many requests in flight")
        self._put_on_record(ticket, admitted.reservation)
        return ticket, admitted

    def _put_on_record(self, ticket: int | None, reservation: int) -> None:
        gateway = self.owner
        try:
            stopped = gateway.admit(ticket, reservation)
        except BaseException:
            # The ADMIT line could not be written. Never sent, but not provably
            # on record either: fail closed (admit() has already set the flag),
            # free the slot, and let the error propagate.
            try:
                gateway.fail("gateway error")
            finally:
                gateway.release()
            raise
        if stopped is None:
            return
        # Failed or closed meanwhile: never sent, never on record.
        if ticket is not None:
            gateway.budget.release(ticket)
        gateway.release()
        if stopped == "failed":
            raise _RefusalError(429, "budget_exceeded", "the attempt is halted")
        raise _RefusalError(503, "overloaded_error", "the gateway is closed")

    def _body(self, length: int) -> bytes:
        """The request body, within ``CLIENT_TIMEOUT`` in all: a client that sends
        a byte now and then is cut off too. ``TimeoutError`` when it is not all
        there in time; short when the client hung up. The timeout is lifted
        afterwards: how slowly a client reads its answer is not limited."""
        deadline = time.monotonic() + self.timeout
        body = bytearray()
        while len(body) < length:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            self.connection.settimeout(left)
            chunk = self.rfile.read1(min(CHUNK, length - len(body)))
            if not chunk:
                break
            body += chunk
        self.connection.settimeout(None)
        return bytes(body)

    # -- forwarding -------------------------------------------------------------------

    def _forward(self, path: str, query: str, admitted: ga.Admitted, ticket: int | None) -> None:
        body = admitted.body
        headers = self._upstream_headers(admitted)
        target = path + ("?" + query if query else "")
        meter = self.owner.admission.UsageMeter(streamed=admitted.streamed)
        connection = _connection(self.owner.config.upstream)
        try:
            try:
                connection.connect()
            except OSError:
                # No connection, or no TLS session: no byte of the request was
                # sent, so it cost nothing. The attempt still halts.
                self._settle(ticket, admitted, None, "provider not connected", charged=0)
                return self._refuse(502, "api_error", "the provider could not be reached")
            connection.sock.settimeout(UPSTREAM_TIMEOUT)
            try:
                connection.request("POST", target, body=body, headers=headers)
                response = connection.getresponse()
            except (OSError, http.client.HTTPException):
                # It may have reached the provider: billing unknown, so the whole
                # reservation is charged and the attempt halts.
                self._settle(ticket, admitted, meter, "provider unreachable")
                return self._refuse(502, "api_error", "the provider could not be reached")
            if response.status != 200:
                # Any other status, whatever its body says, is not a billing report
                # the gateway trusts: the whole reservation, and the attempt halts.
                meter.reject(f"provider status {response.status}")
            self._send_head(response)
            sent, complete, error = self._stream(response, meter)
            meter.finish()
            failure = _failure(
                response.status, error, complete=complete, metered=ticket is not None
            )
            self._settle(ticket, admitted, meter, failure)
            self._finish(response.status, len(body), sent, dropped=admitted.dropped,
                         capped=admitted.capped_from)  # fmt: skip
        finally:
            connection.close()
            self.close_connection = True

    def _upstream_headers(self, admitted: ga.Admitted) -> dict[str, str]:
        upstream = self.owner.config.upstream
        headers = {
            name: value
            for name, value in self.headers.items()
            if name.lower() in REQUEST_HEADERS or name.lower().startswith("x-stainless-")
        }
        if admitted.betas:
            headers["anthropic-beta"] = ",".join(admitted.betas)
        headers["x-api-key"] = self.owner.config.key
        headers["content-length"] = str(len(admitted.body))
        headers["host"] = (
            upstream.host if upstream.port in (80, 443) else (f"{upstream.host}:{upstream.port}")
        )
        return headers

    def _send_head(self, response: http.client.HTTPResponse) -> None:
        self.send_response(response.status)
        for name, value in response.getheaders():
            lower = name.lower()
            if lower in RESPONSE_HEADERS or lower.startswith(RATE_LIMIT_HEADERS):
                self.send_header(name, value)
        self.send_header("connection", "close")
        self.end_headers()

    def _stream(
        self, response: http.client.HTTPResponse, meter: ga.UsageMeter
    ) -> tuple[int, bool, bytes]:
        """Pass the body on and meter it: the bytes sent, whether it was complete,
        and the start of an error's body."""
        sent = 0
        complete = False
        error = bytearray()
        try:
            while chunk := response.read1(CHUNK):
                meter.feed(chunk)
                if response.status != 200 and len(error) <= MAX_ERROR_BYTES:
                    error += chunk
                self.wfile.write(chunk)
                self.wfile.flush()
                sent += len(chunk)
            # A body shorter than its content-length ends without an exception.
            complete = response.chunked or response.length == 0
        except (OSError, http.client.HTTPException):
            self.close_connection = True  # the client sees a cut-off stream
            meter.reject("stream cut off")
        return sent, complete, bytes(error)

    def _settle(
        self,
        ticket: int | None,
        admitted: ga.Admitted,
        meter: ga.UsageMeter | None,
        failure: str | None,
        *,
        charged: int | None = None,
    ) -> None:
        """Charge a metered request and log it, once. A counting request is not
        billed; its provider failing, or being unreachable, still halts the
        attempt. Without a ``meter`` there is no report: the whole reservation,
        or ``charged`` when the caller knows better."""
        gateway = self.owner
        if ticket is None:
            if failure is not None:
                gateway.budget.halt(failure)
                reason = _REASON.sub("_", failure)[:80]
                gateway.log(f"HALT counting reason={reason} charged=0 halted=true")
            self._settled = True
            return
        admission = gateway.admission
        reservation = admitted.reservation
        if failure is not None or meter is None:
            cost = reservation if charged is None else charged
            settled = admission.Settled(cost, reservation, failure or "no report")
        else:
            price = gateway.budget.policy.prices[admitted.model]
            settled = admission.charge(meter, price, reservation)
        gateway.budget.settle(ticket, settled)
        self._charged_in_budget = True
        reason = _REASON.sub("_", settled.reason)[:80]
        if settled.trusted:  # before the CHARGE, so that it is not after CLOSED
            gateway.log(
                f"USAGE ticket={ticket} input={settled.input_tokens} "
                f"estimate={admitted.input_estimate} "
                f"from={'bill' if admitted.from_bill else 'bytes'}"
            )
        gateway.record_charge(
            settled.charged,
            f"CHARGE ticket={ticket} charged={settled.charged} reservation={reservation} "
            f"overrun={settled.overrun} reason={reason} "
            f"spent={gateway.budget.spent()} halted={str(gateway.budget.halted).lower()}",
        )  # fmt: skip
        self._settled = True

    def _refuse(self, status: int, kind: str, message: str) -> None:
        payload = json.dumps(
            {"type": "error", "error": {"type": kind, "message": message}}
        ).encode()
        # Why, in this gateway's own words (field and feature names, no values),
        # so a compatibility gap can be found from the log alone. Logged before
        # the answer is sent, so the record never lags what the client saw.
        self._finish(status, 0, len(payload), refused=kind, why=_REASON.sub("_", message)[:100])
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.send_header("connection", "close")
        self.end_headers()
        self.wfile.write(payload)
        self.close_connection = True

    def _finish(
        self,
        status: int,
        received: int,
        sent: int,
        refused: str = "",
        *,
        dropped: tuple[str, ...] = (),
        capped: int | None = None,
        why: str = "",
    ) -> None:
        path = _PRINTABLE.sub("?", self.path.partition("?")[0])[:100]
        line = f"REQUEST {self.command} {path} {status} in={received} out={sent}"
        if refused:
            line += f" refused={refused}" + (f" why={why}" if why else "")
        if capped is not None:
            line += f" max_tokens_from={capped}"
        if dropped:  # names only, already validated as [a-z0-9.-]
            line += " dropped_betas=" + ",".join(dropped)
        self.owner.log(line)


DRAIN_SECONDS = 20.0
"""How long a closing gateway waits for requests in flight (ADR-0039)."""
AWAITING_KEY = "ilmar-gateway AWAITING-KEY"
_MAX_KEY_BYTES = 4096


def read_key(path: str) -> str:
    """Read the key handed over through the FIFO at ``path``, then remove it.

    The FIFO is created here (mode 0600) and the gateway announces
    ``AWAITING_KEY``; opening it blocks until the coordinator's writer opens the
    other end. A pipe holds data only in the kernel's buffer: nothing is ever
    written to a file system."""
    os.mkfifo(path, 0o600)
    try:
        print(AWAITING_KEY, flush=True)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            chunks: list[bytes] = []
            size = 0
            while chunk := os.read(fd, 1024):
                size += len(chunk)
                if size > _MAX_KEY_BYTES:
                    raise ValueError("the key is too long")
                chunks.append(chunk)
        finally:
            os.close(fd)
    finally:
        os.unlink(path)
    key = b"".join(chunks).decode("utf-8").strip()
    if not key or any(c in key for c in "\r\n\0"):
        raise ValueError("the key must be one non-empty line")
    return key


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--listen", default="0.0.0.0:8080")
    parser.add_argument("--token-sha256", required=True)
    parser.add_argument("--key-fifo", required=True)
    parser.add_argument("--upstream", default="https://api.anthropic.com")
    parser.add_argument("--allow-plain-http-upstream", action="store_true")
    parser.add_argument("--clients", required=True, help="comma-separated client networks")
    parser.add_argument("--max-request-bytes", type=int, default=4 * 1024 * 1024)
    parser.add_argument("--max-in-flight", type=int, default=4)
    parser.add_argument("--policy", required=True, help="the admission policy, as JSON")
    parser.add_argument("--budget", type=int, required=True, help="B, in micro-dollars")
    parser.add_argument("--admission-module", default=ADMISSION_MODULE)
    parser.add_argument("--drain-seconds", type=float, default=DRAIN_SECONDS)
    args = parser.parse_args(argv)
    # ADR-0039: SIGUSR1 closes the gateway. Handled from the start, so an early
    # signal never ends the process (its default action) and is never lost.
    closer: list[Gateway] = []
    asked = threading.Event()

    def on_close(_signum: int, _frame: object) -> None:
        asked.set()
        for gateway in closer:
            threading.Thread(target=gateway.close, args=(args.drain_seconds,), daemon=True).start()

    signal.signal(signal.SIGUSR1, on_close)
    admission = load_admission(args.admission_module)
    admission.policy_from_json(args.policy)  # refuse a bad policy before taking the key
    config = GatewayConfig(
        token_sha256=args.token_sha256,
        key=read_key(args.key_fifo),
        upstream=Upstream.parse(args.upstream, allow_plain_http=args.allow_plain_http_upstream),
        clients=tuple(ipaddress.ip_network(n, strict=False) for n in args.clients.split(",")),
        policy=args.policy,
        budget=args.budget,
        max_request_bytes=args.max_request_bytes,
        max_in_flight=args.max_in_flight,
    )
    host, _, port = args.listen.rpartition(":")
    socket.setdefaulttimeout(None)
    gateway = Gateway((host, int(port)), config, admission=admission)
    closer.append(gateway)
    if asked.is_set():
        threading.Thread(target=gateway.close, args=(args.drain_seconds,), daemon=True).start()
    gateway.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

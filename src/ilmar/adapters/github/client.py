# SPDX-License-Identifier: Apache-2.0
"""A minimal GitHub REST client on the standard library (ADR-0003).

REST only: GraphQL is not used, because it is unavailable in some
environments Ilmar runs in. The transport is injectable, so tests run offline
against a fake API. The token is sent only to the configured API host and
never appears in error messages.
"""

from __future__ import annotations

import http.client
import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from ilmar.domain.errors import PolicyViolationError, ProviderError, ProviderUnavailableError

API_VERSION = "2022-11-28"
DEFAULT_API_URL = "https://api.github.com"
_NEXT_LINK = re.compile(r'<([^>]+)>\s*;\s*rel="next"')


@dataclass(frozen=True, slots=True)
class HttpRequest:
    method: str
    url: str
    headers: Mapping[str, str]
    body: bytes | None = None
    follow_redirects: bool = True
    """``False``: a redirect comes back as the 3xx response, never followed
    (ADR-0026 §1: a transferred issue is never read in another repository)."""


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes = b""


Transport = Callable[[HttpRequest], HttpResponse]


class CrossOriginRedirectError(ProviderError, PolicyViolationError):
    """A redirect pointed to a different origin; it was refused, credentials and all.

    Also a ``PolicyViolationError``, so the coordinator never treats it as a
    transient failure to retry (review of 46c1662).
    """


def _origin(url: str) -> tuple[str, str, int | None]:
    parts = urllib.parse.urlsplit(url)
    return parts.scheme.lower(), (parts.hostname or "").lower(), parts.port


class _SameOriginRedirects(urllib.request.HTTPRedirectHandler):
    """Follow redirects only within the same origin (scheme, host and port).

    ``urllib`` copies request headers, including ``Authorization``, onto a
    redirected request. A redirect to any other origin is refused, so the token
    can never be forwarded.
    """

    max_redirections = 3

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        if _origin(newurl) != _origin(req.full_url):
            raise CrossOriginRedirectError("GitHub redirected to another origin; refusing")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: the 3xx is returned to the caller as it is."""

    def redirect_request(self, *_args: Any, **_kwargs: Any) -> urllib.request.Request | None:
        return None


def urllib_transport(request: HttpRequest, *, timeout: float = 30.0) -> HttpResponse:
    """Real transport. Honours ``HTTPS_PROXY``. Follows same-origin redirects only,
    and none at all when the request says so."""
    handler = _SameOriginRedirects() if request.follow_redirects else _NoRedirects()
    opener = urllib.request.build_opener(handler)
    raw = urllib.request.Request(  # noqa: S310 - the scheme is checked by GitHubClient
        request.url, data=request.body, headers=dict(request.headers), method=request.method
    )
    try:
        with opener.open(raw, timeout=timeout) as response:
            return HttpResponse(response.status, dict(response.headers), response.read())
    except urllib.error.HTTPError as error:
        return HttpResponse(error.code, dict(error.headers or {}), error.read() or b"")
    except (OSError, http.client.HTTPException) as error:
        raise ProviderUnavailableError(
            f"GitHub request failed: {error.__class__.__name__}"
        ) from None


class GitHubNotFoundError(ProviderError):
    """The resource does not exist (HTTP 404, or 410 for a deleted one)."""


class GitHubForbiddenError(ProviderError):
    """HTTP 403 that is not a rate limit: the token may not read this resource."""


class GitHubMovedError(ProviderError):
    """The resource answered with a redirect that was not followed (HTTP 3xx)."""


MEMORY_LIMIT = 100
"""Most GET answers remembered by one client (ADR-0026 §2: conditional requests)."""

_MemoryKey = tuple[str, bool]
"""URL and ``follow_redirects``: the same URL is remembered separately for each."""


@dataclass(frozen=True, slots=True)
class _Remembered:
    etag: str
    response: HttpResponse


class _AnswerMemory:
    """GET answers that GitHub gave with an ``ETag``, least recently used first out.

    Only the cache is kept here. Every use still waits for GitHub's ``304``, so
    the lock is never held while a request runs.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._answers: OrderedDict[_MemoryKey, _Remembered] = OrderedDict()

    def get(self, key: _MemoryKey) -> _Remembered | None:
        with self._lock:
            remembered = self._answers.get(key)
            if remembered is not None:
                self._answers.move_to_end(key)
            return remembered

    def record(self, key: _MemoryKey, response: HttpResponse) -> None:
        """Remember a 200 with an ``ETag``; forget the key on any other answer that
        replaces or ends it. Other errors leave the memory as it is."""
        etag = _header(response.headers, "etag") if response.status == 200 else None
        with self._lock:
            if etag is not None:
                self._answers[key] = _Remembered(etag, response)
                self._answers.move_to_end(key)
                if len(self._answers) > MEMORY_LIMIT:
                    self._answers.popitem(last=False)
            elif _replaces_or_ends(response.status):
                self._answers.pop(key, None)


class GitHubClient:
    def __init__(
        self,
        token: str,
        *,
        transport: Transport = urllib_transport,
        api_url: str = DEFAULT_API_URL,
    ) -> None:
        parsed = urllib.parse.urlsplit(api_url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("the GitHub API URL must be https")
        if not token:
            raise ValueError("a GitHub token is required")
        self._token = token
        self._transport = transport
        self._base = api_url.rstrip("/")
        self._host = parsed.hostname
        self._memory = _AnswerMemory()

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, str] | None = None,
        body: Any = None,
        follow_redirects: bool = True,
    ) -> Any:
        url = self._base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        response = self._send(method, url, body, follow_redirects=follow_redirects)
        return json.loads(response.body) if response.body else None

    def paginate(
        self,
        path: str,
        *,
        query: Mapping[str, str] | None = None,
        follow_redirects: bool = True,
    ) -> Iterator[Any]:
        """Yield items from every page, following ``Link: rel="next"`` on the same host."""
        url: str | None = self._base + path + ("?" + urllib.parse.urlencode(query) if query else "")
        while url is not None:
            response = self._send("GET", url, None, follow_redirects=follow_redirects)
            page = json.loads(response.body) if response.body else []
            if not isinstance(page, list):
                raise ProviderError(f"GitHub returned a non-list page for {path}")
            yield from page
            url = _next_link(response.headers)
            if url is not None and urllib.parse.urlsplit(url).hostname != self._host:
                raise ProviderError("GitHub pagination pointed to another host; refusing")

    def download(self, path: str, *, limit: int) -> bytes:
        """The last ``limit`` bytes of what ``path`` leads to (a job's log).

        GitHub answers with a redirect to a signed address on another host. That address
        is read once, without the token or any other API header, and its errors never
        show the address (ADR-0026 §1: the token stays with the API host).
        """
        if limit < 1:
            raise ValueError("the number of bytes to download must be at least 1")
        first = self._transport(
            HttpRequest("GET", self._base + path, self._api_headers(), None, False)
        )
        if first.status == 200:
            return first.body[-limit:]
        if not 300 <= first.status < 400:
            _raise_for_status("GET", self._base + path, first)
            raise ProviderError(f"GitHub GET {path}: unexpected answer {first.status}")
        target = _header(first.headers, "location")
        if target is None or not _is_plain_https(target):
            raise ProviderError(f"GitHub GET {path}: redirect without a usable address; refusing")
        # The signed address is the only thing that is fetched here, with no token.
        second = self._transport(HttpRequest("GET", target, {"User-Agent": "ilmar"}, None, False))
        if second.status != 200:
            _raise_for_status("GET", "the log's address", second)
            raise ProviderError("the log's address: unexpected answer")
        return second.body[-limit:]

    def _api_headers(self) -> dict[str, str]:
        return {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self._token}",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "ilmar",
        }

    def _send(
        self, method: str, url: str, body: Any, *, follow_redirects: bool = True
    ) -> HttpResponse:
        key: _MemoryKey = (url, follow_redirects)
        remembered = self._memory.get(key) if method == "GET" else None
        headers = self._api_headers()
        if remembered is not None:
            headers["If-None-Match"] = remembered.etag
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        response = self._transport(HttpRequest(method, url, headers, data, follow_redirects))
        if remembered is not None and response.status == 304:
            # Unchanged: the remembered answer, as a fresh copy, so callers never share it.
            kept = remembered.response
            return HttpResponse(200, dict(kept.headers), kept.body)
        if method == "GET":
            self._memory.record(key, response)
        _raise_for_status(method, url, response)
        return response


def _raise_for_status(method: str, url: str, response: HttpResponse) -> None:
    if response.status in (404, 410):
        raise GitHubNotFoundError(f"GitHub {method} {_path_of(url)}: not found")
    if 300 <= response.status < 400:
        raise GitHubMovedError(f"GitHub {method} {_path_of(url)}: moved (not followed)")
    if response.status == 403 and not _rate_limited(response):
        raise GitHubForbiddenError(
            f"GitHub {method} {_path_of(url)}: HTTP 403 {_message(response)}"
        )
    if not 200 <= response.status < 300:
        error_type = ProviderUnavailableError if _unavailable(response) else ProviderError
        raise error_type(
            f"GitHub {method} {_path_of(url)}: HTTP {response.status} {_message(response)}"
        )


def _replaces_or_ends(status: int) -> bool:
    """An answer that makes what was remembered wrong: a 200 without an ``ETag``
    replaces it, and a 404, 410 or unfollowed redirect ends it."""
    return status == 200 or status in (404, 410) or 300 <= status < 400


def _is_plain_https(url: str) -> bool:
    """An absolute https URL with a host and no user name or password."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme == "https" and bool(parsed.hostname) and "@" not in parsed.netloc


def _header(headers: Mapping[str, str], name: str) -> str | None:
    """A header's value; names are compared without regard to case."""
    return next((v for k, v in headers.items() if k.lower() == name), None)


def _next_link(headers: Mapping[str, str]) -> str | None:
    link = next((v for k, v in headers.items() if k.lower() == "link"), None)
    match = _NEXT_LINK.search(link) if link else None
    return match.group(1) if match else None


def _rate_limited(response: HttpResponse) -> bool:
    """A 403 that GitHub uses for a primary or secondary rate limit: transient."""
    headers = {k.lower(): v for k, v in response.headers.items()}
    return headers.get("x-ratelimit-remaining") == "0" or "retry-after" in headers


def _unavailable(response: HttpResponse) -> bool:
    """HTTP 5xx, 429, or a 403 that is a rate limit: GitHub cannot answer now, and the
    same read may work later."""
    if response.status >= 500 or response.status == 429:
        return True
    return response.status == 403 and _rate_limited(response)


def _path_of(url: str) -> str:
    return urllib.parse.urlsplit(url).path


def _message(response: HttpResponse) -> str:
    try:
        data = json.loads(response.body)
    except (ValueError, UnicodeDecodeError):
        return ""
    message = data.get("message") if isinstance(data, dict) else None
    return str(message)[:200] if message else ""

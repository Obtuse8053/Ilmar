# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import json
from typing import Any

import pytest

from ilmar.adapters.github.client import (
    DEFAULT_API_URL,
    MEMORY_LIMIT,
    GitHubClient,
    GitHubMovedError,
    GitHubNotFoundError,
    HttpRequest,
    HttpResponse,
)
from ilmar.domain.errors import ProviderError, ProviderUnavailableError

from fake_github import TOKEN

ITEM = "/repos/owner/repo/issues/1"
ITEM_URL = DEFAULT_API_URL + ITEM
LIST = "/repos/owner/repo/issues"
LIST_URL = DEFAULT_API_URL + LIST
LIST_PAGE_2 = LIST_URL + "?page=2"


def item_path(number: int) -> str:
    return f"/repos/owner/repo/issues/{number}"


class ScriptedGitHub:
    """Answers like GitHub: 200 with the page and its ETag, or 304 when
    ``If-None-Match`` carries the current ETag. ``fail_with`` replaces every answer."""

    def __init__(self) -> None:
        self.pages: dict[str, tuple[str | None, Any]] = {}
        self.links: dict[str, str] = {}
        self.requests: list[HttpRequest] = []
        self.fail_with: HttpResponse | Exception | None = None

    def __call__(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        if isinstance(self.fail_with, Exception):
            raise self.fail_with
        if self.fail_with is not None:
            return self.fail_with
        etag, value = self.pages[request.url]
        if etag is not None and request.headers.get("If-None-Match") == etag:
            return HttpResponse(304, {"ETag": etag})
        headers: dict[str, str] = {}
        if etag is not None:
            headers["ETag"] = etag
        if request.url in self.links:
            headers["Link"] = f'<{self.links[request.url]}>; rel="next"'
        return HttpResponse(200, headers, json.dumps(value).encode())


def test_second_get_sends_the_etag_and_a_304_gives_the_same_answer() -> None:
    api = ScriptedGitHub()
    api.pages[ITEM_URL] = ('"v1"', {"number": 1})
    gh = GitHubClient(TOKEN, transport=api)
    first = gh.request("GET", ITEM)
    second = gh.request("GET", ITEM)
    assert first == second == {"number": 1}
    assert api.requests[1].headers["If-None-Match"] == '"v1"'


def test_paginate_pages_come_back_from_memory_on_304() -> None:
    api = ScriptedGitHub()
    api.pages[LIST_URL] = ('"p1"', [1, 2])
    api.links[LIST_URL] = LIST_PAGE_2
    api.pages[LIST_PAGE_2] = ('"p2"', [3])
    gh = GitHubClient(TOKEN, transport=api)
    first = list(gh.paginate(LIST))
    second = list(gh.paginate(LIST))
    assert first == second == [1, 2, 3]
    assert [r.headers.get("If-None-Match") for r in api.requests[2:]] == ['"p1"', '"p2"']


def test_a_changed_answer_is_returned_and_replaces_the_old_one() -> None:
    api = ScriptedGitHub()
    api.pages[ITEM_URL] = ('"v1"', {"n": 1})
    gh = GitHubClient(TOKEN, transport=api)
    gh.request("GET", ITEM)
    api.pages[ITEM_URL] = ('"v2"', {"n": 2})
    assert gh.request("GET", ITEM) == {"n": 2}
    assert gh.request("GET", ITEM) == {"n": 2}
    assert api.requests[-1].headers["If-None-Match"] == '"v2"'


def test_changing_a_returned_answer_does_not_change_the_next_one() -> None:
    api = ScriptedGitHub()
    api.pages[ITEM_URL] = ('"v1"', {"n": 1})
    gh = GitHubClient(TOKEN, transport=api)
    first = gh.request("GET", ITEM)
    first["n"] = 99
    second = gh.request("GET", ITEM)  # answered from memory after a 304
    second["n"] = 98
    assert gh.request("GET", ITEM) == {"n": 1}


@pytest.mark.parametrize(
    "failure",
    [HttpResponse(500, {}, b""), ProviderUnavailableError("GitHub request failed")],
)
def test_an_error_after_a_remembered_answer_raises_and_gives_no_old_answer(
    failure: HttpResponse | Exception,
) -> None:
    api = ScriptedGitHub()
    api.pages[ITEM_URL] = ('"v1"', {"n": 1})
    gh = GitHubClient(TOKEN, transport=api)
    gh.request("GET", ITEM)
    api.fail_with = failure
    with pytest.raises(ProviderError):
        gh.request("GET", ITEM)


def test_a_not_found_forgets_the_remembered_answer() -> None:
    api = ScriptedGitHub()
    api.pages[ITEM_URL] = ('"v1"', {"n": 1})
    gh = GitHubClient(TOKEN, transport=api)
    gh.request("GET", ITEM)
    api.fail_with = HttpResponse(404, {}, b"")
    with pytest.raises(GitHubNotFoundError):
        gh.request("GET", ITEM)
    api.fail_with = None
    gh.request("GET", ITEM)
    assert "If-None-Match" not in api.requests[-1].headers


def test_a_304_that_was_not_asked_for_raises() -> None:
    gh = GitHubClient(TOKEN, transport=lambda request: HttpResponse(304, {}, b""))
    with pytest.raises(GitHubMovedError):
        gh.request("GET", ITEM)


def test_a_post_sends_no_if_none_match() -> None:
    api = ScriptedGitHub()
    api.pages[ITEM_URL] = ('"v1"', {"n": 1})
    gh = GitHubClient(TOKEN, transport=api)
    gh.request("GET", ITEM)
    gh.request("POST", ITEM, body={"title": "x"})
    assert "If-None-Match" not in api.requests[-1].headers


def test_the_answer_not_used_for_the_longest_time_goes_first() -> None:
    api = ScriptedGitHub()
    for number in range(MEMORY_LIMIT + 1):
        api.pages[DEFAULT_API_URL + item_path(number)] = (f'"{number}"', {"n": number})
    gh = GitHubClient(TOKEN, transport=api)
    for number in range(MEMORY_LIMIT):
        gh.request("GET", item_path(number))
    gh.request("GET", item_path(0))  # used again: answer 1 is now the oldest
    gh.request("GET", item_path(MEMORY_LIMIT))  # the 101st URL evicts answer 1
    assert gh.request("GET", item_path(0)) == {"n": 0}
    assert "If-None-Match" in api.requests[-1].headers
    gh.request("GET", item_path(1))
    assert "If-None-Match" not in api.requests[-1].headers


def test_answers_without_an_etag_are_not_remembered() -> None:
    api = ScriptedGitHub()
    api.pages[ITEM_URL] = (None, {"n": 1})
    gh = GitHubClient(TOKEN, transport=api)
    gh.request("GET", ITEM)
    gh.request("GET", ITEM)
    assert "If-None-Match" not in api.requests[1].headers

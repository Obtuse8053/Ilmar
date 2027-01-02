# SPDX-License-Identifier: Apache-2.0
"""Classify Claude Code's provider failures (ADR-0029 §5, #90).

Only the final outcome is classified: Claude Code may retry inside its own
run. The exact texts Claude Code shows at a workspace spend limit are not yet
observed; the Gate 1 drill (#93) must establish them. Until then the patterns
fail closed:

* anything that mentions a spend, usage, credit, billing or quota limit is
  ``CAP``, even next to a 429;
* any authentication, authorization or login failure is ``AUTH``;
* an ordinary rate limit or overload is ``RATE_LIMIT``, and a provider that is
  down or cannot be reached is ``UNAVAILABLE``: both are transient (#193);
* the model gateway's own refusals (ADR-0037) all reach Claude Code as a 429
  ``budget_exceeded``. Only the ones about cost are ``BUDGET``. The others mean
  that a fault at the provider or the gateway halted the attempt, so they are
  ``UNAVAILABLE``.

The outage texts are what Claude Code 2.1.318 shows, recorded against a stand-in
provider (``tests/fixtures/provider_errors``). They count only as Claude Code's own
report, at the start of the text or after ``API Error:``: a task's output that
mentions a 503 is no outage.

``CAP``, ``AUTH`` and ``BUDGET`` are never retried. The first two also suspend all
new work (#18).
"""

from __future__ import annotations

import enum
import re


class ProviderFailure(enum.Enum):
    CAP = "spend or usage limit"
    AUTH = "authentication or authorization"
    BUDGET = "attempt budget used up"
    RATE_LIMIT = "rate limit"
    UNAVAILABLE = "unavailable"


_CAP = re.compile(
    r"spend(?:ing)?[ _-]?limit|usage[ _-]?limit|workspace[^.\n]{0,40}limit|credit[ _-]?balance"
    r"|billing|insufficient[ _-]?(?:credit|funds|quota)|quota[ _-]?exceeded|out of credits",
    re.IGNORECASE,
)
_AUTH = re.compile(
    r"authenticat|invalid[ _-]?(?:x-)?api[ _-]?key|unauthori[sz]ed|forbidden"
    r"|permission[ _-]?(?:error|denied)|\b40[13]\b|oauth|not logged in|/login",
    re.IGNORECASE,
)
_RATE = re.compile(r"rate[ _-]?limit|\b429\b|too many requests|overloaded|\b529\b", re.IGNORECASE)
_REJECTED = r"API Error:[^\n]{0,80}\(429\)[^\n]{0,10}"
_BUDGET = re.compile(
    _REJECTED + r"(?:this attempt's model budget cannot cover"
    r"|this attempt is stopped: a request cost more than its reservation)"
)
_HALTED = re.compile(_REJECTED + r"(?:the attempt is halted|this attempt is stopped)")
_UNAVAILABLE = re.compile(
    r"API Error:\s*(?:50[0234]\b|connection\b|request timed out|[^\n]{0,200}"
    r"\b(?:ECONNREFUSED|ECONNRESET|ETIMEDOUT|EHOSTUNREACH|ENETUNREACH|ENOTFOUND|EAI_AGAIN)\b)"
    r"|\A\s*request timed out",
    re.IGNORECASE,
)


def classify(text: str) -> ProviderFailure | None:
    """The provider failure ``text`` reports, or ``None`` if it reports none."""
    if _CAP.search(text):
        return ProviderFailure.CAP
    if _AUTH.search(text):
        return ProviderFailure.AUTH
    if _BUDGET.search(text):
        return ProviderFailure.BUDGET
    if _HALTED.search(text):
        return ProviderFailure.UNAVAILABLE
    if _RATE.search(text):
        return ProviderFailure.RATE_LIMIT
    if _UNAVAILABLE.search(text):
        return ProviderFailure.UNAVAILABLE
    return None

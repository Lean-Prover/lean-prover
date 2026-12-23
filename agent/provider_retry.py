from __future__ import annotations

import random
import re

RETRY_BASE_DELAY_SECONDS = 0.25

# HTTP statuses / error markers that warrant a bounded retry (transient
# transport or provider-side failures), as opposed to a deterministic error
# that retrying would not fix (auth, 4xx validation, malformed request).
# 520-524 are Cloudflare's "origin is unreachable", 529 is "overloaded".
_TRANSIENT_STATUS_RE = re.compile(r"(?<!\d)(?:408|429|500|50[2-4]|52[0-4]|529)(?!\d)")
_TRANSIENT_MARKERS = (
    "rate limit",
    "rate_limit",
    "connection",
    "timed out",
    "timeout",
    "temporarily unavailable",
    "server error",
    "overloaded",
    "try again",
)


# A key that is missing or wrong, a model that does not exist, no credit.
_FINAL_RE = re.compile(
    r"(?<!\d)(?:401|403|404)(?!\d)|no api key|invalid[_ ]api[_ ]key|insufficient_quota|credit balance is too low", re.IGNORECASE)


def is_final_error(message: str) -> bool:
    """Whether every further request would fail in the same way."""
    return _FINAL_RE.search(message) is not None


def is_transient_error(message: str) -> bool:
    """Whether an error string describes a retryable transient failure.

    Matches 429/5xx status codes and common transport markers (connection,
    timeout, overload). Used to decide backoff+retry vs. an immediate
    deterministic failure.
    """
    if is_final_error(message):
        return False
    msg = message.lower()
    if _TRANSIENT_STATUS_RE.search(msg):
        return True
    return any(marker in msg for marker in _TRANSIENT_MARKERS)


def retry_delay_seconds(attempt: int, *, max_delay_seconds: float) -> float:
    if max_delay_seconds <= 0:
        return 0.0
    base_delay = min(RETRY_BASE_DELAY_SECONDS, max_delay_seconds)
    delay = float(min(max_delay_seconds, base_delay * (2**attempt)))
    # Full jitter avoids thundering-herd alignment on shared endpoints while
    # keeping the worst case bounded by the exponential delay.
    return random.uniform(0.0, delay)

"""agent.provider_retry — transient-error classification + backoff tests."""

from __future__ import annotations

from agent.provider_retry import is_final_error, is_transient_error, retry_delay_seconds


def test_transient_statuses() -> None:
    assert is_transient_error("429 rate limit exceeded")
    assert is_transient_error("500 Internal Server Error")
    assert is_transient_error("502 Bad Gateway")
    assert is_transient_error("503 Service Unavailable")
    assert is_transient_error("504 Gateway Timeout")


def test_transient_markers() -> None:
    assert is_transient_error("Connection reset by peer")
    assert is_transient_error("Read timed out")
    assert is_transient_error("server is temporarily unavailable")


def test_deterministic_errors_are_not_transient() -> None:
    assert not is_transient_error("401 Unauthorized")
    assert not is_transient_error("400 Bad Request: malformed JSON")
    assert not is_transient_error("404 Not Found")
    assert not is_transient_error("invalid api key")


def test_errors_that_every_request_would_meet() -> None:
    for message in ("401 Unauthorized", "Error code: 404 - the model does not exist", "HTTP 403: not allowed",
                    "Error code: 429 - You exceeded your current quota: insufficient_quota", "no API key for gpt-4o"):
        assert is_final_error(message) and not is_transient_error(message), message
    for message in ("429 rate limit exceeded", "context length 14010 tokens exceeded", "Read timed out"):
        assert not is_final_error(message), message


def test_backoff_is_bounded_and_jittered(monkeypatch) -> None:
    from agent import provider_retry

    # Deterministic upper-bound growth check (avoids flaky random comparison).
    monkeypatch.setattr(provider_retry.random, "uniform", lambda _lo, hi: hi)
    upper_delays = [retry_delay_seconds(i, max_delay_seconds=60.0) for i in range(6)]
    assert all(0.0 <= d <= 60.0 for d in upper_delays)
    assert upper_delays[5] > upper_delays[0]

    # Real jitter check: samples stay in [0, cap] and vary.
    monkeypatch.undo()
    samples = {retry_delay_seconds(3, max_delay_seconds=60.0) for _ in range(5)}
    assert all(0.0 <= d <= 60.0 for d in samples)
    assert len(samples) > 1


def test_backoff_zero_cap() -> None:
    assert retry_delay_seconds(3, max_delay_seconds=0.0) == 0.0

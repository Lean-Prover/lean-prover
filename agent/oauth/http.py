"""Shared OAuth HTTP plumbing (form posts to token/device endpoints)."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
from urllib.request import Request, urlopen

_MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class OAuthHTTPError(Exception):
    """A token/device endpoint returned a non-200 response."""

    def __init__(self, message: str, *, status: int | None = None, body: dict | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.body = body


def _validate_https_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("https", "http"):
        raise OAuthHTTPError(f"unsupported URL scheme: {parsed.scheme!r}")


def post_form(url: str, fields: dict[str, str], headers: dict[str, str] | None = None,
              timeout: float = 30.0, *, allow_error_json: bool = False) -> dict:
    """POST urlencoded fields; return the parsed JSON body.

    Raises OAuthHTTPError on transport failure or non-JSON replies so
    callers can distinguish 'keep waiting' from 'endpoint is broken'.
    When ``allow_error_json`` is True (RFC 8628 device polling), HTTP 400
    JSON bodies (e.g. ``authorization_pending`` / ``slow_down`` / ``access_denied``)
    are returned directly so callers can handle standard OAuth error codes.
    """
    _validate_https_url(url)
    data = urllib.parse.urlencode(fields).encode()
    req = Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    req.add_header("Accept", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read(_MAX_RESPONSE_BYTES).decode(errors="replace"))
    except urllib.error.HTTPError as e:
        parsed_body: dict | None = None
        try:
            raw = e.read(_MAX_RESPONSE_BYTES).decode(errors="replace")
            decoded = json.loads(raw) if raw else None
            if isinstance(decoded, dict):
                parsed_body = decoded
        except (OSError, json.JSONDecodeError, ValueError):
            parsed_body = None
        if allow_error_json and e.code == 400 and parsed_body is not None:
            return parsed_body
        raise OAuthHTTPError(str(e), status=e.code, body=parsed_body) from e
    except Exception as e:
        raise OAuthHTTPError(str(e)) from e


def get_json(url: str, headers: dict[str, str], timeout: float = 30.0) -> dict:
    """GET url with headers; return parsed JSON. Raises like :func:`post_form`."""
    _validate_https_url(url)
    req = Request(url, method="GET")
    for k, v in headers.items():
        req.add_header(k, v)
    req.add_header("Accept", "application/json")
    try:
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read(_MAX_RESPONSE_BYTES).decode(errors="replace"))
    except urllib.error.HTTPError as e:
        raise OAuthHTTPError(str(e), status=e.code) from e
    except Exception as e:
        raise OAuthHTTPError(str(e)) from e

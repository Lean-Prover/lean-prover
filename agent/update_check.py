"""Update checker — Tau update_check.py port (Tau 37a9e43 src/tau_coding/update_check.py), lean-adapted.

Polls PyPI for the newest released ``lean-prover`` version and caches the
result under ``releases.json`` in the config dir so repeated startups don't
hammer the index. Throttled to one check per day.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .paths import ProverPaths
from .version import current_version

CHECK_INTERVAL_SECONDS = 86_400
DEFAULT_PACKAGE_NAME = "lean-prover"
_PKG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


@dataclass(frozen=True, slots=True)
class UpdateInfo:
    """Outcome of one update check (tau parity)."""

    current_version: str
    latest_version: str | None = None
    is_update_available: bool = False
    error: str | None = None


def _parse_version(text: str) -> tuple[int, ...]:
    parts: list[int] = []
    for chunk in text.strip().lstrip("v").split("."):
        m = re.match(r"(\d+)", chunk)
        if m:
            parts.append(int(m.group(1)))
    return tuple(parts) or (0,)


def _is_newer(latest: str, current: str) -> bool:
    try:
        from packaging.version import Version

        return Version(latest) > Version(current)
    except Exception:  # noqa: BLE001 — fallback when packaging unavailable or non-PEP440
        a = list(_parse_version(latest))
        b = list(_parse_version(current))
        n = max(len(a), len(b))
        a.extend([0] * (n - len(a)))
        b.extend([0] * (n - len(b)))
        return tuple(a) > tuple(b)


def should_check(package: str = DEFAULT_PACKAGE_NAME) -> bool:
    """True when the cached check is stale, missing, or for another package."""
    cache = _cache_path()
    if not cache.exists():
        return True
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return True
        if data.get("package") and data.get("package") != package:
            return True
        checked_at = float(data.get("checked_at") or 0)
    except (json.JSONDecodeError, OSError, TypeError, ValueError):
        return True
    return time.time() - checked_at >= CHECK_INTERVAL_SECONDS


def _cache_path() -> Path:
    return ProverPaths().config_dir / "releases.json"


def _fetch_latest(package: str, timeout: float = 10.0) -> str | None:
    from .provider_config import offline
    if offline() or not _PKG_RE.match(package):
        return None
    safe_pkg = urllib.parse.quote(package, safe="")
    url = f"https://pypi.org/pypi/{safe_pkg}/json"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read(1_000_000).decode(errors="replace"))
    except (json.JSONDecodeError, OSError, ValueError):
        return None
    info = data.get("info") if isinstance(data, dict) else None
    if isinstance(info, dict):
        version = info.get("version")
        if isinstance(version, str) and version.strip():
            return version.strip()
    return None


def check_for_updates(package: str = DEFAULT_PACKAGE_NAME, *, force: bool = False) -> UpdateInfo:
    """Check PyPI for a newer release; returns cached data when throttled."""
    current = current_version()
    cache = _cache_path()
    latest: str | None = None
    error: str | None = None

    if force or should_check(package):
        latest = _fetch_latest(package)
        if latest is None:
            error = "could not fetch release information"
        else:
            try:
                cache.parent.mkdir(parents=True, exist_ok=True)
                payload = json.dumps(
                    {"checked_at": time.time(), "latest_version": latest, "package": package},
                    ensure_ascii=False,
                ) + "\n"
                fd, tmp = tempfile.mkstemp(dir=str(cache.parent), prefix=".releases-", suffix=".tmp")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(payload)
                    os.replace(tmp, cache)
                except BaseException:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
            except OSError:
                pass
    else:
        try:
            data = json.loads(cache.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                latest = data.get("latest_version")
        except (json.JSONDecodeError, OSError):
            pass

    is_update_available = bool(latest) and _is_newer(str(latest), current)
    return UpdateInfo(
        current_version=current,
        latest_version=latest,
        is_update_available=is_update_available,
        error=error,
    )

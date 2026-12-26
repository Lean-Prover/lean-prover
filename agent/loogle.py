from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request


def search_loogle(query: str, limit: int = 5, timeout: int = 10) -> list[dict]:
    return lookup(query, limit, timeout)["hits"]


def lookup(query: str, limit: int = 5, timeout: int = 10) -> dict:
    """Expose which index supplied a hit and why a remote query was skipped."""
    from .provider_config import offline

    query = query.strip()
    if not query or len(query) > 4096 or not 1 <= limit <= 20:
        return {"hits": [], "source": "none", "status": "invalid_query"}

    def local(reason):
        return {"hits": _fallback_keyword(query, limit), "source": "local_keyword", "status": reason}

    if offline():
        return local("offline")
    url = os.getenv("LOOGLE_API_URL", "https://loogle.lean-lang.org/json")
    try:
        parts = urllib.parse.urlsplit(url)
        if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
                or parts.fragment or parts.query):
            return local("invalid_endpoint")
        params = urllib.parse.urlencode({"q": query})
        with urllib.request.urlopen(f"{url}?{params}", timeout=timeout) as resp:
            content = resp.read(2_000_001)
            if len(content) > 2_000_000:
                return local("oversized_response")
            data = json.loads(content)
    except (TimeoutError, ValueError, OSError, RecursionError):
        return local("unavailable")
    raw = data.get("hits") if isinstance(data, dict) else data
    if not isinstance(raw, list):
        return local("invalid_response")
    hits = []
    for h in raw:
        if isinstance(h, str):
            h = {"name": h}
        if not isinstance(h, dict) or not isinstance(h.get("name"), str) or not h["name"].strip():
            continue
        typ, doc = h.get("type", h.get("decl")), h.get("doc")
        hits.append({"name": h["name"][:512], "type": typ[:8192] if isinstance(typ, str) else "",
                     "doc": doc[:300] if isinstance(doc, str) else ""})
        if len(hits) >= limit:
            break
    if not hits:
        return local("invalid_response" if raw else "no_matches")
    return {"hits": hits, "source": "loogle", "status": "ok"}


def _fallback_keyword(query: str, limit: int) -> list[dict]:
    try:
        from .retrieval import enabled, search_lemmas

        if not enabled():
            return []
        lemmas = search_lemmas(query, k=limit, keyword_only=True)
        out: list[dict] = []
        for item in lemmas:
            if isinstance(item, dict):
                out.append({"name": item.get("name", ""), "type": item.get("signature", ""), "doc": ""})
            elif isinstance(item, (tuple, list)) and len(item) >= 2:
                out.append({"name": item[0], "type": item[1], "doc": ""})
        return out
    except Exception:  # noqa: BLE001
        return []

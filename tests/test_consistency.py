"""Cross-module consistency: shared HEADER + loogle offline fallback."""

from __future__ import annotations


def test_all_writers_share_canonical_header() -> None:
    from agent import formalize, lean_baseline, prover_loop, search

    assert search.HEADER == prover_loop.HEADER
    # A statement is judged under the same imports, on the same lines, as it is proved.
    assert formalize.strict is prover_loop.strict
    judged, proved = (text.splitlines() for text in (prover_loop.strict("theorem t : True"), prover_loop.HEADER + "theorem t : True"))
    assert [i for i, (a, b) in enumerate(zip(judged, proved, strict=True)) if a != b] == [3]
    assert judged[3].startswith("set_option ") and not proved[3]
    # Proofs need Mathlib only; our own tactics are imported where they are used.
    assert "import Mathlib" in prover_loop.HEADER and "ProverSupport" not in prover_loop.HEADER
    assert lean_baseline.HEADER == prover_loop.SUPPORT_HEADER
    assert "import Mathlib\nimport ProverSupport\n" in prover_loop.SUPPORT_HEADER


def test_loogle_empty_query_short_circuits() -> None:
    from agent import loogle

    assert loogle.search_loogle("") == []
    assert loogle.search_loogle("   ") == []


def test_loogle_network_failure_falls_back_or_empty(monkeypatch) -> None:
    import urllib.error

    from agent import loogle

    def boom(*_a, **_k):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(loogle.urllib.request, "urlopen", boom)
    # Retrieval disabled in test env (no PROVER_RETRIEVE) -> [] ; if an
    # index exists it returns keyword hits. Either way it must not raise.
    out = loogle.search_loogle("Nat.Prime", limit=3)
    assert isinstance(out, list)
    assert len(out) <= 3

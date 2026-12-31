"""Fixtures every test runs with."""

import socket

import pytest


@pytest.fixture
def anyio_backend():
    """Textual's app.run_test() needs asyncio."""
    return "asyncio"


@pytest.fixture(autouse=True)
def _stay_on_this_machine(monkeypatch):
    """A test that reaches for the network fails instead."""
    look_up = socket.getaddrinfo

    def local_only(host, *args, **kwargs):
        if host not in (None, "", "localhost", "127.0.0.1", "::1", "0.0.0.0"):
            raise socket.gaierror(f"tests may not use the network: {host}")
        return look_up(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", local_only)


@pytest.fixture(autouse=True)
def _reset_allow_select():
    """ALLOW_SELECT is set on the class; reset around each test."""
    from agent.tui import ProverApp

    ProverApp.ALLOW_SELECT = True
    yield
    ProverApp.ALLOW_SELECT = True
    # The TUI's _apply_thinking_level sets a process-level override in
    # agent.thinking; never let it leak between tests.
    from agent import thinking

    thinking.clear_thinking_level()


@pytest.fixture(autouse=True)
def _no_corpus_growth(monkeypatch):
    """Keep test-driven proofs from writing into the real repo corpus."""
    monkeypatch.setenv("PROVER_CORPUS_GROW", "0")


@pytest.fixture(autouse=True)
def _hermetic_lean_dir(tmp_path, monkeypatch):
    """Keep test-driven proofs from touching the real lean/ workspace.

    prover_loop.LEAN_DIR is read once at import; tests that patch the module
    attribute directly still win, but everything else (prove() without a
    patched fixture) now writes into tmp instead of lean/src|tmp.
    """
    monkeypatch.setenv("PROVER_LEAN_DIR", str(tmp_path / "lean"))


@pytest.fixture
def scripted_report():
    """Synthetic process data for transport consistency tests only."""
    from agent import check
    from agent.proofkit import digest

    def make(source, spec, name="t"):
        tools = {"pin": check.PIN, "lean_sha256": digest("scripted Lean"),
                 "leanchecker_sha256": digest("scripted checker"),
                 "inspector_source_sha256": digest("scripted helper")}
        return check.Report(file="scripted.lean", theorems=[{"name": name, "line": 1, "axioms": []}],
                            targets=[name], target_matched=True, audit_ok=True, replayed=True,
                            toolchain=tools, olean_sha256=digest("scripted module"),
                            source_sha256=source, spec_sha256=spec)
    return make


@pytest.fixture
def scripted_audit(monkeypatch, scripted_report):
    """Script the audit only in control-flow tests with a scripted Lean runner."""
    from agent import validate
    from agent.proofkit import digest

    def examine(text, _root, statement, _timeout):
        source, spec = validate.checked_inputs(text, statement)
        return scripted_report(digest(source), digest(spec))

    monkeypatch.delenv("PROVER_SKIP_AXIOM_AUDIT", raising=False)
    monkeypatch.setattr(validate, "_examine", examine)

    def evidence(statement, text):
        report = examine(text, None, statement, 0)
        return {**report.as_dict(), "input_sha256": digest(text), "statement_sha256": digest(statement)}

    return evidence


@pytest.fixture
def scripted_benchmark(scripted_audit):
    """Synthetic rows for score accounting. No process or live Lean verdict."""
    from agent import lean, prover_loop
    from agent.problems import statement_hash
    from agent.proofkit import digest

    def row(task, proved=True, **updates):
        statement = task["statement"]
        result = {**task, "proved": proved, "verified": proved,
                  "outcome": "verified" if proved else "unresolved",
                  "statement_hash": statement_hash(statement), "statement_sha256": digest(statement.strip()),
                  "steps": int(proved), "seconds": 0.1, "tokens": 0, "cost_usd": 0.0,
                  "prompt_tokens": 0, "completion_tokens": 0, "model_calls": 0, "trace": [],
                  "pricing_status": "not_used"}
        if proved:
            proof = prover_loop.HEADER + lean.split_signature(statement) + " trivial"
            result.update(verification="lean", proof=proof, check=scripted_audit(statement, proof))
        result.update(updates)
        return result

    return row

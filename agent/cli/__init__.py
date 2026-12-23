"""Prover CLI command registry (extracted from the former ``agent/main.py``).

Each command family lives in its own module:

- ``prove.py``      — ``prover prove`` / ``prover ask``
- ``files.py``      — ``prover fill`` / ``check`` / ``disprove`` / ``shorten``
- ``bench.py``      — ``prover bench`` (scoring core: ``_prove_one``/``_run_problems``)
- ``leaderboard.py``— ``prover leaderboard`` + provenance/comparability helpers
- ``sessions.py``   — ``prover sessions`` / ``prover usage``
- ``misc.py``       — thin delegators (mcp/formalize/synth/finetune/tui/…)
- ``parser.py``     — the argparse dispatcher (``cli`` / ``_build_parser``)
- ``common.py``     — shared helpers
- the small coding facade lives in ``agent/cli_coding.py``
  (``prover-coding`` / ``chat`` / ``rpc`` / ``export`` / ``login`` / ``update``)

``agent.main`` re-exports everything here, so the installed entry point
(``prover = agent.main:cli``) and the test suite's ``agent.main`` monkeypatch
contract are unchanged by the split.
"""

from __future__ import annotations

from .bench import _prove_one, _run_problems, cmd_bench
from .common import _preload_extensions, _warn_model_mismatch
from .files import cmd_check, cmd_disprove, cmd_fill, cmd_shorten, cmd_status, cmd_steps
from .leaderboard import (
    BOARD_FILE,
    DEFAULT_SET,
    LEADERBOARD_SOLVER,
    SCHEMA_VERSION,
    _check_frozen_set,
    _current_config,
    _current_statement_hashes,
    _entry_is_comparable,
    _entry_reasons,
    _leaderboard_run,
    _leaderboard_show,
    _report_drift,
    _upsert_board,
    cmd_leaderboard,
    load_board,
    provenance,
)
from .local import cmd_local
from .misc import (
    cmd_acp,
    cmd_chat,
    cmd_datagen,
    cmd_export,
    cmd_finetune,
    cmd_formalize,
    cmd_lean_baseline,
    cmd_lean_synth,
    cmd_login,
    cmd_mcp,
    cmd_rldata,
    cmd_rpc,
    cmd_search,
    cmd_synth,
    cmd_tui,
    cmd_update,
    cmd_version,
)
from .parser import _build_parser, cli
from .prove import cmd_ask, cmd_prove
from .sessions import cmd_sessions, cmd_usage

__all__ = [
    "BOARD_FILE",
    "DEFAULT_SET",
    "LEADERBOARD_SOLVER",
    "SCHEMA_VERSION",
    "_build_parser",
    "_check_frozen_set",
    "_current_config",
    "_current_statement_hashes",
    "_entry_is_comparable",
    "_entry_reasons",
    "_leaderboard_run",
    "_leaderboard_show",
    "_preload_extensions",
    "_prove_one",
    "_report_drift",
    "_run_problems",
    "_upsert_board",
    "_warn_model_mismatch",
    "cli",
    "cmd_acp",
    "cmd_ask",
    "cmd_bench",
    "cmd_chat",
    "cmd_check",
    "cmd_datagen",
    "cmd_disprove",
    "cmd_export",
    "cmd_fill",
    "cmd_finetune",
    "cmd_formalize",
    "cmd_leaderboard",
    "cmd_lean_baseline",
    "cmd_lean_synth",
    "cmd_local",
    "cmd_login",
    "cmd_mcp",
    "cmd_prove",
    "cmd_rldata",
    "cmd_rpc",
    "cmd_search",
    "cmd_sessions",
    "cmd_shorten",
    "cmd_status",
    "cmd_steps",
    "cmd_synth",
    "cmd_tui",
    "cmd_update",
    "cmd_usage",
    "cmd_version",
    "load_board",
    "provenance",
]

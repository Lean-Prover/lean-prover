"""Transport-independent adapters for the native Lean-Prover CLI.

Imports only the standard library. Desktop bundles this directory and Cloud
mounts the same version in its worker image. This module never evaluates Lean.
"""

from .engine import Engine, EngineError
from .report import PROOF_STATES, digest, historical
from .session import Inspection

__all__ = ["PROOF_STATES", "Engine", "EngineError", "Inspection", "digest", "historical"]

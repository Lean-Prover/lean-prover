"""lean-prover — agent that writes and iterates Lean 4 proofs."""

from .version import current_version

# Single source of truth: version.py reads pyproject.toml (metadata fallback).
__version__ = current_version()

# Package-root re-exports for Tau import parity (DoD §12 checklist):
# ``from agent import JSONValue, ProviderConfig`` works as in ``tau_coding``.
from .provider_config import ProviderConfig
from .types import JSONValue

__all__ = ["JSONValue", "ProviderConfig", "__version__"]

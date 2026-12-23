"""Model profiles — persisted model/endpoint config, managed from the TUI.

A ``ModelProfile`` binds a model name (the id sent to the endpoint) to an
optional endpoint (``base_url`` + ``api_key``) plus optional overrides for the
context window and per-1M-token costs. Profiles live in
``~/.prover/models.json`` (or ``$PROVER_CONFIG_DIR/models.json``).

Resolution order (lowest to highest precedence):
  1. the store's ``active`` profile name, when ``PROVER_MODEL`` is unset;
  2. ``PROVER_MODEL`` env var (headless/CI escape hatch, always wins);
  3. for endpoint/key/context/cost lookups, a matching profile's overrides
     win over ``OPENAI_BASE_URL`` / ``OPENAI_API_KEY`` / ``PROVER_CONTEXT_WINDOW``
     / the hardcoded tables in ``llm.py``.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, replace
from pathlib import Path

from .paths import ProverPaths
from .provider_config import (
    NO_KEY,
    ProviderConfig,
    load_provider_settings,
    provider_config_for_url,
    provider_config_from_name,
)
from .settings import keep_damaged_copy

DEFAULT_MODEL = "gpt-4o"


@dataclass(frozen=True, slots=True)
class ModelProfile:
    """One named model profile (immutable value).

    Empty ``base_url`` / ``api_key`` mean "use the env endpoint/key".
    ``None`` overrides mean "no override" (env/hardcoded table wins).
    """

    name: str
    label: str = ""
    base_url: str = ""
    api_key: str = ""
    context_window: int | None = None
    cost_in: float | None = None
    cost_out: float | None = None

    @property
    def display(self) -> str:
        return self.label or self.name

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "label": self.label,
            "base_url": self.base_url,
            "api_key": self.api_key,
            "context_window": self.context_window,
            "cost_in": self.cost_in,
            "cost_out": self.cost_out,
        }

    @classmethod
    def from_dict(cls, data: dict) -> ModelProfile:
        name = str(data.get("name") or "").strip()
        if not name:
            raise ValueError("model profile requires a name")

        def _int(value, default=None) -> int | None:
            if value in (None, ""):
                return default
            return int(value)

        def _float(value, default=None) -> float | None:
            if value in (None, ""):
                return default
            return float(value)

        return cls(
            name=name,
            label=str(data.get("label") or "").strip(),
            base_url=str(data.get("base_url") or "").strip(),
            api_key=str(data.get("api_key") or ""),
            context_window=_int(data.get("context_window")),
            cost_in=_float(data.get("cost_in")),
            cost_out=_float(data.get("cost_out")),
        )


def models_store_path() -> Path:
    """Where model profiles persist (``~/.prover/models.json``)."""
    return ProverPaths().config_dir / "models.json"


def _read_store() -> tuple[dict, bool]:
    """(parsed store, damaged). A missing file is empty, not damaged."""
    path = models_store_path()
    if not path.exists():
        return {}, False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, RecursionError, OSError):
        return {}, True
    return (data, False) if isinstance(data, dict) else ({}, True)


def _parse_profiles() -> tuple[list[ModelProfile], bool]:
    """(readable profiles, whether part of the file had to be skipped)."""
    data, damaged = _read_store()
    entries = data.get("profiles", [])
    if not isinstance(entries, list):
        return [], True
    profiles: list[ModelProfile] = []
    for entry in entries:
        try:
            profiles.append(ModelProfile.from_dict(entry))
        except (ValueError, TypeError, AttributeError, OverflowError):
            damaged = True
    return profiles, damaged


def load_profiles() -> list[ModelProfile]:
    """All configured profiles, in stored order (empty when unset/corrupt)."""
    return _parse_profiles()[0]


def save_store(active: str = "", profiles: list[ModelProfile] | None = None) -> bool:
    """Persist the active profile name and the profile list.

    Returns whether it was written. A store that could not be fully read is
    copied aside first: this rewrite would otherwise drop the unread part.
    """
    path = models_store_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if _parse_profiles()[1]:
            keep_damaged_copy(path)
    except OSError:
        return False
    body = {
        "active": active or "",
        "profiles": [p.to_dict() for p in (load_profiles() if profiles is None else profiles)],
    }
    # The store may carry api_key values, so write it like every other
    # credential path: 0600 + atomic replace (never world-readable).
    import tempfile

    try:
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".models-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(body, indent=2) + "\n")
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError:
        return False
    return True


def _stored_active() -> str:
    return str(_read_store()[0].get("active") or "")


def resolved_model_name() -> str:
    """The active model name: env ``PROVER_MODEL`` > store ``active`` > default."""
    env = os.environ.get("PROVER_MODEL")
    if env:
        return env
    active = _stored_active()
    if active:
        return active
    return DEFAULT_MODEL


# Model families that belong to one provider. Open-weight families (qwen,
# deepseek, mistral, ...) are served by many, so they go to the env endpoint.
_MODEL_PROVIDER_HINTS = (
    ("gpt", "openai"),
    ("claude", "anthropic"),
    ("glm", "particle"),
)


def profile_for(name: str) -> ModelProfile | None:
    """The stored profile called ``name``, with its key resolved, or None.

    Without a stored one, a matching ``ProviderConfig`` (providers.json /
    builtins) is folded into a profile so ``llm.model()``/``active_profile()``
    read ProviderSettings (Phase 13 exit criterion: providers.json supersedes
    legacy models.json).
    """
    provider = provider_for_model(name)
    if provider is None:
        return None
    profile = _stored_profile(name) or ModelProfile(
        name=provider.name, context_window=provider.max_context_window)
    # NO_KEY rather than "": nothing downstream may then substitute a key
    # that belongs to another host.
    return replace(profile, base_url=provider.base_url,
                   api_key=provider.effective_api_key or NO_KEY)


def provider_for_model(name: str) -> ProviderConfig | None:
    """Endpoint, key and API dialect for a model; None means the env endpoint.

    A stored profile wins, then a provider of that name, then the provider the
    model family belongs to (gpt→openai, claude→anthropic, glm→particle).
    """
    stored = _stored_profile(name)
    if stored is not None:
        # "/model x@provider" stores the provider's address without its key, so
        # look that provider up again. At any other address a missing key means
        # OPENAI_API_KEY (documented in the README).
        home = provider_config_for_url(stored.base_url) if stored.base_url else _family_provider(name)
        base = home or ProviderConfig(name=name, env_key="OPENAI_API_KEY")
        return replace(base, name=name, base_url=stored.base_url or base.base_url,
                       api_key=stored.api_key or base.api_key,
                       max_context_window=stored.context_window)
    return provider_config_from_name(name) or _family_provider(name)


def _family_provider(name: str) -> ProviderConfig | None:
    """The provider the model family belongs to, unless that is the env endpoint."""
    hint = next((provider for prefix, provider in _MODEL_PROVIDER_HINTS
                 if name.lower().startswith(prefix)), None)
    if hint is None:
        return None
    for cfg in load_provider_settings():
        if hint in (cfg.name, cfg.kind):
            return cfg
    if hint == "openai":
        return None
    # A built-in provider never outranks an endpoint the user set by env.
    builtin = provider_config_from_name(hint)
    env_url = os.environ.get("OPENAI_BASE_URL")
    if builtin is None or (env_url and env_url.rstrip("/") != builtin.base_url.rstrip("/")):
        return None
    return builtin


def _stored_profile(name: str) -> ModelProfile | None:
    return next((p for p in load_profiles() if p.name == name), None)


def active_profile() -> ModelProfile | None:
    """Profile matching the resolved active model name (env override wins)."""
    return profile_for(resolved_model_name())

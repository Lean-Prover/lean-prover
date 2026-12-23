"""Durable provider configuration — Tau provider_config.py port (Tau 37a9e43 src/tau_coding/provider_config.py), lean-adapted.

A ``ProviderConfig`` describes how to reach one inference provider (endpoint,
auth, compat flags).  Configs persist to ``providers.json`` under
``ProverPaths.config_dir`` with atomic write + ``.bak`` backup.  Legacy
``~/.prover/models.json`` (agent/models.py) remains readable for backward
compat: its profiles are folded in as an ``openai-compatible`` provider.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from .paths import ProverPaths

ProviderKind = Literal["openai_compatible", "anthropic", "openai_codex"]

DEFAULT_PROVIDERS_PATH = "providers.json"
_LEGACY_MODELS_FILE = "models.json"
OPENAI_URL = "https://api.openai.com/v1"
# Sent as the key when none is configured; the SDKs refuse an empty one.
NO_KEY = "unused"


def host_is_under(url: str, *domains: str) -> bool:
    """Whether ``url`` is https on one of ``domains`` or a subdomain of it."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        return False
    return parts.scheme == "https" and any(
        host == domain or host.endswith("." + domain) for domain in domains)


def same_origin(a: str, b: str) -> bool:
    try:
        one, two = urlsplit(a), urlsplit(b)
        return bool(one.hostname) and (
            (one.scheme, one.hostname, one.port) == (two.scheme, two.hostname, two.port))
    except ValueError:
        return False


def vendor_env_key(vendor: str, base_url: str | None) -> str | None:
    """``OPENAI_API_KEY`` or ``ANTHROPIC_API_KEY``, if ``base_url`` may have it.

    The key belongs to the vendor's own hosts (the default without a URL) and
    to the endpoint ``<VENDOR>_BASE_URL`` names. No other host may receive it.
    """
    env_url = os.environ.get(f"{vendor.upper()}_BASE_URL", "")
    if base_url and not host_is_under(base_url, f"{vendor}.com") and not same_origin(base_url, env_url):
        return None
    return os.environ.get(f"{vendor.upper()}_API_KEY") or None


@dataclass(frozen=True, slots=True)
class OpenAICompatibleConfig:
    """Compat flags for OpenAI-style chat endpoints (tau OpenAICompatibleConfig)."""

    reasoning_effort: bool = False
    thinking_format: str | None = None  # "openai" | "qwen" | "deepseek" | None
    response_provider_header: bool = False
    zai_tool_stream: bool = False
    content_response_format: bool = False
    provider_key: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OpenAICompatibleConfig:
        d = data or {}
        return cls(
            reasoning_effort=bool(d.get("reasoning_effort", False)),
            thinking_format=d.get("thinking_format"),
            response_provider_header=bool(d.get("response_provider_header", False)),
            zai_tool_stream=bool(d.get("zai_tool_stream", False)),
            content_response_format=bool(d.get("content_response_format", False)),
            provider_key=d.get("provider_key"),
        )


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    """One named provider endpoint (tau ProviderConfig)."""

    name: str
    kind: ProviderKind = "openai_compatible"
    base_url: str = ""
    api_key: str | None = None
    env_key: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    compat: OpenAICompatibleConfig = field(default_factory=OpenAICompatibleConfig)
    max_context_window: int | None = None

    @property
    def effective_api_key(self) -> str | None:
        """Explicit key > the provider's own env variable > the vendor's key,
        the last one only for hosts it belongs to (see ``vendor_env_key``)."""
        if self.api_key:
            return self.api_key
        if self.env_key and os.environ.get(self.env_key):
            return os.environ[self.env_key]
        return vendor_env_key("anthropic" if self.kind == "anthropic" else "openai", self.base_url)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "base_url": self.base_url,
            "api_key": self.api_key,
            "env_key": self.env_key,
            "headers": self.headers,
            "compat": self.compat.to_dict(),
            "max_context_window": self.max_context_window,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProviderConfig:
        d = data or {}
        compat = d.get("compat") or {}
        window = d.get("max_context_window")
        return cls(
            name=str(d.get("name") or ""),
            kind=str(d.get("kind") or "openai_compatible"),  # type: ignore[assignment]
            base_url=str(d.get("base_url") or ""),
            api_key=d.get("api_key"),
            env_key=str(d.get("env_key") or ""),
            headers=dict(d.get("headers") or {}),
            compat=OpenAICompatibleConfig.from_dict(compat if isinstance(compat, dict) else {}),
            max_context_window=window if isinstance(window, int) else None,
        )


def provider_settings_path() -> Path:
    """Where provider configs persist (``~/.prover/providers.json``)."""
    override = os.environ.get("PROVER_PROVIDERS_PATH")
    if override:
        return Path(override)
    return ProverPaths().config_dir / DEFAULT_PROVIDERS_PATH


def provider_settings_from_json(data: dict[str, Any]) -> list[ProviderConfig]:
    """Parse a provider-settings file body (tolerates legacy ``models.json``)."""
    if isinstance(data, dict) and isinstance(data.get("providers"), list):
        providers = []
        for entry in data["providers"]:
            if isinstance(entry, dict):
                try:
                    providers.append(ProviderConfig.from_dict(entry))
                except (TypeError, ValueError):
                    continue
        return providers
    # Legacy models.json shape: {"active": ..., "profiles": [...]}
    profiles = data.get("profiles") if isinstance(data, dict) else []
    providers: list[ProviderConfig] = []
    if isinstance(profiles, list):
        for profile in profiles:
            if not isinstance(profile, dict) or not profile.get("name"):
                continue
            window = profile.get("context_window")
            providers.append(
                ProviderConfig(
                    name=str(profile["name"]),
                    kind="openai_compatible",
                    base_url=str(profile.get("base_url") or ""),
                    api_key=profile.get("api_key") or None,
                    # Documented: a profile without a key uses OPENAI_API_KEY.
                    env_key="OPENAI_API_KEY",
                    max_context_window=window if isinstance(window, int) else None,
                )
            )
    return providers


def _read_json(path: Path) -> Any:
    """Parsed file, or None when it is missing or unreadable."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, RecursionError, OSError):
        return None


def _saved_providers() -> list[ProviderConfig] | None:
    """providers.json, or None when there is no readable one."""
    data = _read_json(provider_settings_path())
    return provider_settings_from_json(data) if isinstance(data, dict) else None


def load_provider_settings() -> list[ProviderConfig]:
    """Load persisted provider configs (falls back to legacy models.json)."""
    saved = _saved_providers()
    if saved is not None:
        return saved
    if os.environ.get("PROVER_PROVIDERS_PATH"):
        return []
    legacy = _read_json(ProverPaths().config_dir / _LEGACY_MODELS_FILE)
    return provider_settings_from_json(legacy) if isinstance(legacy, dict) else []


def save_provider_settings(providers: list[ProviderConfig]) -> Path | None:
    """Persist provider configs atomically with a ``.bak`` backup (tau parity)."""
    path = provider_settings_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    body = json.dumps({"providers": [p.to_dict() for p in providers]}, indent=2)
    try:
        if path.exists():
            bak = path.with_suffix(".json.bak")
            existing_bytes = path.read_bytes()
            bak_fd, bak_tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".providers-bak-", suffix=".tmp")
            try:
                os.chmod(bak_tmp, 0o600)
                with os.fdopen(bak_fd, "wb") as bf:
                    bf.write(existing_bytes)
                    bf.flush()
                    os.fsync(bf.fileno())
                os.replace(bak_tmp, bak)
            except BaseException:
                if os.path.exists(bak_tmp):
                    try:
                        os.unlink(bak_tmp)
                    except OSError:
                        pass
                raise
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".providers-", suffix=".tmp")
        try:
            os.chmod(tmp, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                file.write(body)
                file.flush()
                os.fsync(file.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
    except OSError:
        return None
    return path


def _default_provider_configs() -> list[ProviderConfig]:
    """Built-in provider defaults (lean-adapted: qwen-local first)."""
    return [
        ProviderConfig(
            name="qwen-local",
            kind="openai_compatible",
            base_url=os.environ.get("OPENAI_BASE_URL", ""),
            env_key="OPENAI_API_KEY",
            compat=OpenAICompatibleConfig(
                thinking_format="qwen", reasoning_effort=True
            ),
        ),
        ProviderConfig(
            name="openai",
            kind="openai_compatible",
            base_url=OPENAI_URL,
            env_key="OPENAI_API_KEY",
            compat=OpenAICompatibleConfig(
                reasoning_effort=True,
                thinking_format="openai",
                response_provider_header=True,
            ),
        ),
        ProviderConfig(
            name="anthropic",
            kind="anthropic",
            base_url=os.environ.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com",
            env_key="ANTHROPIC_API_KEY",
        ),
        ProviderConfig(
            name="openrouter",
            kind="openai_compatible",
            base_url="https://openrouter.ai/api/v1",
            env_key="OPENROUTER_API_KEY",
            compat=OpenAICompatibleConfig(
                reasoning_effort=True
            ),
        ),
        ProviderConfig(
            name="particle",
            kind="openai_compatible",
            base_url="https://api.particle.ai/v1",
            env_key="PARTICLE_API_KEY",
            compat=OpenAICompatibleConfig(
                reasoning_effort=True
            ),
        ),
    ]


def effective_provider_configs() -> list[ProviderConfig]:
    """Persisted configs, then the built-in ones they do not replace."""
    persisted = load_provider_settings()
    names = {p.name for p in persisted}
    return [*persisted, *(p for p in _default_provider_configs() if p.name not in names)]


def provider_config_from_name(name: str) -> ProviderConfig | None:
    """Look up a provider by name across persisted + built-in configs."""
    for provider in effective_provider_configs():
        if provider.name == name:
            return provider
    return None


def provider_config_for_url(base_url: str) -> ProviderConfig | None:
    """The providers.json or built-in provider at exactly this address."""
    wanted = base_url.rstrip("/")
    for provider in [*(_saved_providers() or []), *_default_provider_configs()]:
        if wanted and provider.base_url.rstrip("/") == wanted:
            return provider
    return None

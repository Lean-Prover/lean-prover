from ..provider_config import NO_KEY, OPENAI_URL, ProviderConfig
from .anthropic import AnthropicProvider
from .openai_compatible import OpenAICompatibleProvider
from .responses import ResponsesProvider

__all__ = ["AnthropicProvider", "OpenAICompatibleProvider", "make_provider"]


def make_provider(config: ProviderConfig | None) -> AnthropicProvider | OpenAICompatibleProvider:
    """The adapter for a provider: ``kind`` selects the API it speaks."""
    if config is None:
        return OpenAICompatibleProvider()
    base_url = config.base_url or None
    if config.kind == "anthropic":
        return AnthropicProvider(base_url=base_url, api_key=config.effective_api_key,
                                 headers=config.headers, provider_name=config.name)
    if config.kind == "openai_codex" and not base_url:
        base_url = OPENAI_URL
    if config.kind not in ("openai_compatible", "openai_codex", "openai_responses"):
        raise ValueError(f"Unsupported API kind {config.kind!r}")
    adapter = ResponsesProvider if config.kind == "openai_responses" else OpenAICompatibleProvider
    return adapter(base_url=base_url, api_key=config.effective_api_key or NO_KEY,
                   compat=config.compat, headers=config.headers, provider_name=config.name,
                   allow_oauth=not config.local)

from ..provider_config import OPENAI_URL, ProviderConfig
from .anthropic import AnthropicProvider
from .openai_compatible import OpenAICompatibleProvider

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
    return OpenAICompatibleProvider(base_url=base_url, api_key=config.effective_api_key,
                                    compat=config.compat, headers=config.headers, provider_name=config.name)

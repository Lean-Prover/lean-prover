"""One question to a model: any OpenAI-compatible endpoint, or Claude's own API."""

from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass

from openai import OpenAI, Timeout

from . import models, settings
from .provider_config import (
    NO_KEY,
    OPENAI_URL,
    ProviderConfig,
    host_is_under,
    vendor_env_key,
)

# Clients are cached per (base_url, api_key): model profiles may point at
# different endpoints, so a single global singleton is no longer enough.
_clients: dict[tuple[str | None, str], OpenAI] = {}
_clients_lock = threading.Lock()
_MAX_CLIENTS = 8

# Hard wall-clock cap per LLM call. httpx read-timeouts reset on every byte
# received, so slow-streaming reasoning endpoints can hang forever without
# this. The call runs in a daemon thread so a hung request can never block
# process exit (ThreadPoolExecutor's atexit join would otherwise do that).
try:
    HARD_TIMEOUT = float(os.environ.get("PROVER_LLM_TIMEOUT", "600"))
except ValueError:
    HARD_TIMEOUT = 600.0


def _base_url(profile: models.ModelProfile | None) -> str | None:
    """The profile's endpoint, else the env one; None means OpenAI itself."""
    return (profile.base_url if profile else "") or os.environ.get("OPENAI_BASE_URL") or None


def _key_for(name: str, profile: models.ModelProfile | None, base_url: str | None) -> str:
    """From the profile or the environment. Without one, a stored sign-in for this
    model family (claude* → anthropic, gpt*/codex* → openai-codex, *copilot* →
    exchanged copilot key) if the endpoint is its own."""
    key = profile.api_key if profile else vendor_env_key("openai", base_url)
    if key and key != NO_KEY:
        return key
    from .oauth.access import api_key_for_model

    return api_key_for_model(name, base_url or OPENAI_URL) or NO_KEY


def client(model_name: str | None = None) -> OpenAI:
    """Client for the resolved model profile, or the env endpoint when the
    model has no profile (or the profile specifies no base_url)."""
    name = model_name or models.resolved_model_name()
    profile = models.profile_for(name)
    base_url = _base_url(profile)
    api_key = _key_for(name, profile, base_url)
    key = (base_url, api_key)
    with _clients_lock:
        cached = _clients.get(key)
        if cached is not None:
            return cached
        # Bound the cache so rotating OAuth tokens do not pile up connection
        # pools. The oldest client is dropped, not closed: another thread may
        # be mid-request on it, and the SDK closes it once nobody holds it.
        while len(_clients) >= _MAX_CLIENTS:
            _clients.pop(next(iter(_clients)))
        # No total-deadline: slow serverless endpoints stream at ~1 tok/s and
        # would trip a scalar total timeout. Per-phase timeouts keep failures
        # fast (connect/write/pool); read must be huge because the server can
        # sit silent for minutes on prefill before the first byte. The wall-
        # clock cap is enforced by HARD_TIMEOUT via the worker thread join.
        created = OpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=Timeout(connect=15.0, read=900.0, write=15.0, pool=15.0),
            max_retries=0,
        )
        _clients[key] = created
        return created


def model() -> str:
    return models.resolved_model_name()


def missing_key(model_name: str | None = None) -> str:
    """What to do when OpenAI or Anthropic would be asked without a key; "" when all is set up."""
    name = model_name or model()
    config = _anthropic(name)
    if config is not None:
        from .providers import make_provider

        provider = make_provider(config)
        if not host_is_under(provider.base_url, "anthropic.com") or provider.has_key(name):
            return ""
        return f"no API key for {name}: set ANTHROPIC_API_KEY, or choose another model with PROVER_MODEL"
    profile = models.profile_for(name)
    base_url = _base_url(profile)
    if (base_url and not host_is_under(base_url, "openai.com")) or _key_for(name, profile, base_url) != NO_KEY:
        return ""
    return (f"no API key for {name}: set OPENAI_API_KEY, or OPENAI_BASE_URL and PROVER_MODEL "
            "to use another endpoint")


def _anthropic(name: str) -> ProviderConfig | None:
    """The provider of a model that is asked through Anthropic's API, else None."""
    config = models.provider_for_model(name)
    return config if config is not None and config.kind == "anthropic" else None


EMBED_BATCH = 500        # texts in one request: endpoints refuse long lists (OpenAI: over 2048)


def embed(texts: list[str], model_name: str | None = None) -> list[list[float]] | None:
    """Embed `texts` via an OpenAI-compatible ``/embeddings`` endpoint.

    Returns one vector per input (ordered by index), or None when the
    endpoint does not serve embeddings (many chat-only endpoints 404/HTML
    on ``/embeddings``). Callers MUST treat None as "neural retrieval
    unavailable — fall back to keyword". The embedding model defaults to
    ``PROVER_EMBED_MODEL`` (an embeddings model, e.g. ``text-embedding-3``)
    and falls back to the active chat model.
    """
    emb_model = model_name or os.environ.get("PROVER_EMBED_MODEL") or model()
    if _anthropic(emb_model):
        return None
    vectors: list[list[float]] = []
    for i in range(0, len(texts), EMBED_BATCH):
        batch = texts[i:i + EMBED_BATCH]
        try:
            resp = client(emb_model).embeddings.create(model=emb_model, input=batch)
        except Exception:  # noqa: BLE001 — best-effort; None means "no embeddings here"
            return None
        data = sorted(getattr(resp, "data", None) or [], key=lambda d: getattr(d, "index", 0))
        if len(data) != len(batch):
            return None
        vectors += [d.embedding for d in data]
    return vectors or None


def available_models(timeout: float = 15.0) -> list[str]:
    """Model names the configured endpoint actually serves (subject to its
    own request/timeout behavior). Empty when no endpoint is configured, the
    endpoint is unreachable, or the models route itself times out."""
    profile = models.active_profile()
    has_endpoint = bool((profile and profile.base_url) or os.environ.get("OPENAI_BASE_URL"))
    if not has_endpoint:
        return []
    try:
        raw = client().models.list(timeout=timeout)
    except Exception:  # noqa: BLE001 — best-effort
        return []
    return [m.id for m in getattr(raw, "data", [])]


def validate_model(model_name: str | None = None) -> str | None:
    """Return a hint string when the configured model is not served by the
    endpoint, or None when it is (or when no custom endpoint is configured).

    Turns a 180s hang into an immediate, actionable message (the endpoint's
    /models route is fast even when completions are stalled).
    """
    name = model_name or model()
    base = _base_url(models.profile_for(name))
    if not base or _anthropic(name):
        return None
    served = available_models()
    if not served:
        return f"endpoint {base} does not list any models (completions may still be stalling)"
    if name in served:
        return None
    return (f"model '{name}' is not served by {base}; available models: "
            + (", ".join(sorted(served)) or "none"))


# Rough context-window estimates per model family. Used by context_window.py to
# compute the automatic compaction budget (tau parity). Env override
# PROVER_CONTEXT_WINDOW short-circuits this lookup. Extended via tau_ai/model_limits.py.
_DEFAULT_CONTEXT_WINDOW_TOKENS = {
    "gpt-4.1": 1_000_000,
    "gpt-4o": 128_000,
    "gpt-4-turbo": 128_000,
    "gpt-4": 8_192,
    "gpt-3.5-turbo": 16_384,
    "qwen": 262_144,
    "claude": 200_000,
    "claude-fable-5": 1_000_000,
    "claude-mythos-5": 1_000_000,
    "claude-opus-5": 1_000_000,
    "claude-opus-4-8": 1_000_000,
    "claude-opus-4-7": 1_000_000,
    "claude-opus-4-6": 1_000_000,
    "claude-sonnet-5": 1_000_000,
    "claude-sonnet-4-6": 1_000_000,
    "claude-haiku-5": 1_000_000,
    "anthropic": 200_000,
    "gemini": 1_000_000,
    "gemma": 128_000,
    "mistral": 128_000,
    "deepseek": 128_000,
    "glm": 128_000,
}
DEFAULT_CONTEXT_WINDOW_TOKENS = 128_000
DEFAULT_COMPACTION_RESERVE_TOKENS = 16_384


def context_window_tokens(model_name: str | None = None) -> int:
    """Return the best-known context window for the active/default model."""
    override = os.environ.get("PROVER_CONTEXT_WINDOW")
    if override and override.isdigit() and int(override) > 0:
        return int(override)
    name = model_name or model()
    profile = models.profile_for(name)
    if profile is not None and profile.context_window:
        return profile.context_window
    configured = settings.get("context_window")
    if configured > 0:
        return configured
    name = name.lower()
    for prefix, window in sorted(
        _DEFAULT_CONTEXT_WINDOW_TOKENS.items(), key=lambda kv: len(kv[0]), reverse=True
    ):
        if name == prefix or name.startswith(prefix):
            return window
    return DEFAULT_CONTEXT_WINDOW_TOKENS


@dataclass
class LLMResponse:
    content: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float | None = None      # None: price it by its token counts


def _call(system: str, messages: list[dict], temperature: float, model_name: str | None = None) -> LLMResponse:
    from .thinking import reasoning_effort_for_level, thinking_level_from_env

    name = model_name or model()
    config = _anthropic(name)
    if config is not None:
        return _ask_claude(config, name, system, messages)
    kwargs: dict = {
        "model": name,
        "messages": [{"role": "system", "content": system}, *messages],
        "temperature": temperature,
        # Cap output: proofs are ~200-800 tokens; a generous ceiling keeps the
        # worst case (no EOS emitted) from burning hours on slow endpoints.
        "max_tokens": settings.max_output_tokens(),
    }
    level = thinking_level_from_env()
    base_url = _base_url(models.profile_for(name))
    if level == "off" and base_url and not host_is_under(base_url, "openai.com"):
        # Thinking off (the prover default, agent/thinking.py): vLLM/HF
        # endpoints serving Qwen3+ put output in a `reasoning` field and
        # burn minutes when thinking is on without the chat-template
        # switch. Proofs are repaired by the compile loop, so fast
        # non-thinking mode wins. OpenAI itself rejects the extra field.
        kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
    elif level != "off":
        # Explicit thinking level (PROVER_THINKING): surface it as an
        # OpenAI-compatible reasoning effort (tau thinking.py → provider).
        kwargs["reasoning_effort"] = reasoning_effort_for_level(level)
    resp = client(model_name).chat.completions.create(**kwargs)
    usage = resp.usage
    choices = getattr(resp, "choices", None) or []
    if not choices:
        raise RuntimeError("LLM returned empty choices")
    msg_obj = choices[0].message
    content = msg_obj.content or ""
    if not content:
        content = getattr(msg_obj, "reasoning", None) or getattr(msg_obj, "reasoning_content", None) or ""
    return LLMResponse(
        content=content,
        prompt_tokens=usage.prompt_tokens if usage else 0,
        completion_tokens=usage.completion_tokens if usage else 0,
        total_tokens=usage.total_tokens if usage else 0,
    )


def _ask_claude(config: ProviderConfig, name: str, system: str, messages: list[dict]) -> LLMResponse:
    """Claude through its own API, which takes no temperature."""
    from .providers import make_provider

    provider = make_provider(config)
    provider.max_retries = 0          # chat() retries, with longer pauses
    reply = provider.complete(name, system, messages)
    used = reply.usage
    prompt = used.input + used.cache_read + used.cache_write
    return LLMResponse(reply.text, prompt, used.output, prompt + used.output,
                       estimate_cost(prompt, used.output, name, cached=used.cache_read, stored=used.cache_write))


class _CallResult:
    def __init__(self) -> None:
        self.response: LLMResponse | None = None
        self.error: str | None = None


def chat(
    system: str,
    messages: list[dict],
    temperature: float = 0.2,
    retries: int = 4,
    model_name: str | None = None,
) -> LLMResponse:
    """One LLM turn with a hard wall-clock cap and transient backoff (tau_ai/retry.py)."""
    from .provider_retry import is_transient_error, retry_delay_seconds

    if problem := missing_key(model_name):
        return LLMResponse(content=f"[LLM error: {problem}]")

    def run(result: _CallResult) -> None:
        try:
            result.response = _call(system, messages, temperature, model_name)
        except BaseException as e:  # noqa: BLE001 — report any failure as an error response
            result.error = str(e)

    for attempt in range(retries + 1):
        result = _CallResult()
        worker = threading.Thread(target=run, args=(result,), daemon=True)
        worker.start()
        worker.join(timeout=HARD_TIMEOUT)
        if worker.is_alive():
            return LLMResponse(content=f"[LLM error: hard timeout after {HARD_TIMEOUT:.0f}s]")
        if result.error is not None:
            msg = result.error or "unknown error"
            if is_transient_error(msg) and attempt < retries:
                # Retry transient failures (429/5xx/connection/timeout) with
                # exponential backoff + jitter; deterministic errors fail fast.
                delay = retry_delay_seconds(attempt, max_delay_seconds=60.0)
                time.sleep(delay)
                continue
            return LLMResponse(content=f"[LLM error: {msg}]")
        if result.response is None:
            return LLMResponse(content="[LLM error: empty response]")
        return result.response
    return LLMResponse(content="[LLM error: retries exhausted]")


_FENCE_RE = re.compile(r"```([^\n`]*)\n(.*?)(```|\Z)", re.DOTALL)


def extract_lean_code(text: str) -> str:
    """Pull the first Lean code block out of a model reply, or return it as-is.

    Any fence labelled as Lean counts (```lean, ```lean4, ```Lean); an
    unlabelled one is used only when no labelled one exists. A labelled block
    that was never closed (the reply hit its output cap) runs to the end.
    Indentation is kept, first line included: Lean proofs depend on it.
    """
    # Reasoning models may draft code before the answer; skip that part.
    text = text.rsplit("</think>", 1)[-1]
    unlabelled = None
    for m in _FENCE_RE.finditer(text):
        label = m.group(1).split()
        code = m.group(2).strip("\n").rstrip()
        if label and label[0].lower() in ("lean", "lean4"):
            return code
        if not label and m.group(3) and unlabelled is None:
            unlabelled = code
    return text.strip() if unlabelled is None else unlabelled


# Rough cost estimates per 1M tokens (USD): input, output and, where it is not a
# tenth of the input price, cached input. Update as pricing changes. Free tiers = $0.
_COST_PER_1M = {
    "claude-fable-5-2": (8.00, 40.00, 0.20),
    "claude-fable-5-1": (10.00, 50.00, 0.25),
    "claude-fable-5": (10.00, 50.00),
    "claude-opus-5-6": (4.00, 20.00, 0.20),
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-opus-5": (5.00, 25.00),
    "claude-opus-4": (5.00, 25.00),
    "claude-sonnet-5-6": (2.00, 10.00, 0.10),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-sonnet-4": (3.00, 15.00),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-haiku-4-5": (1.00, 5.00),
    "gpt-4o": (5.00, 15.00),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4-turbo": (10.00, 30.00),
    "gpt-3.5-turbo": (0.50, 1.50),
    "qwen/qwen3-8b": (0.0, 0.0),
    "qwen/qwen3-8b-max-free": (0.0, 0.0),
    "qwen/qwen3-235b": (0.0, 0.0),
    "qwen/qwen3-max-free": (0.0, 0.0),
    "Qwen/Qwen3-8B": (0.0, 0.0),
    "Qwen/Qwen3-27B": (0.0, 0.0),
    "Qwen/Qwen3-235B": (0.0, 0.0),
    "Qwen/Qwen3.8-27B": (0.0, 0.0),  # the free-endpoint name; same family as Qwen3-27B
}

def _prices(name: str) -> tuple[float, float, float]:
    """USD per 1M tokens of input, output and cached input. Unknown models count as free."""
    # Profile cost overrides win when both halves are present.
    profile = models.profile_for(name)
    if profile is not None and profile.cost_in is not None and profile.cost_out is not None:
        found: tuple = (profile.cost_in, profile.cost_out)
    else:
        # The longest matching name: "gpt-4o-mini" is not a "gpt-4o".
        best = max((key for key in _COST_PER_1M if name.startswith(key)), key=len, default="")
        found = _COST_PER_1M.get(best, (0.0, 0.0))
    return (*found, found[0] / 10)[:3]


def estimate_cost(prompt_tokens: int, completion_tokens: int, model_name: str | None = None,
                  *, cached: int = 0, stored: int = 0) -> float:
    """Estimate cost in USD for the given token counts.

    Of the prompt tokens, `cached` were read from a prompt cache and `stored`
    were written to it, which costs a quarter more than plain input.
    """
    price_in, price_out, price_cached = _prices(model_name or model())
    return ((prompt_tokens - cached + stored / 4) * price_in + cached * price_cached
            + completion_tokens * price_out) / 1_000_000

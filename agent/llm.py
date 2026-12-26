"""One question to a model: any OpenAI-compatible endpoint, or Claude's own API."""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar, copy_context
from dataclasses import dataclass

from openai import OpenAI

from . import models, settings
from .provider_config import (
    NO_KEY,
    OPENAI_URL,
    OpenAICompatibleConfig,
    ProviderConfig,
    check_endpoint,
    endpoint_origin,
    host_is_under,
    redact_error,
    vendor_env_key,
)

# Clients are cached per (base_url, api_key): model profiles may point at
# different endpoints, so a single global singleton is no longer enough.
_clients: dict[tuple, OpenAI] = {}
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


def _base_url(config: ProviderConfig | None) -> str | None:
    return (config.base_url if config else "") or os.environ.get("OPENAI_BASE_URL") or None


def _key_for(name: str, config: ProviderConfig | None, base_url: str | None) -> str:
    """Only a matching provider key or host-scoped OAuth token may be sent."""
    check_endpoint(base_url or OPENAI_URL)
    key = config.effective_api_key if config else vendor_env_key("openai", base_url)
    if key:
        return key
    if config and (config.local or any(k.lower() == "authorization" for k in config.headers)):
        return NO_KEY
    from .oauth.access import api_key_for_model

    return api_key_for_model(name, base_url or OPENAI_URL) or NO_KEY


def client(model_name: str | None = None) -> OpenAI:
    """Return an OpenAI client scoped to this endpoint and credentials."""
    from .providers.openai_compatible import create_client

    name = model_name or models.resolved_model_name()
    config = models.provider_for_model(name)
    if config and config.kind == "anthropic":
        raise ValueError("Anthropic Messages requires the Anthropic provider")
    base_url = _base_url(config)
    api_key = _key_for(name, config, base_url)
    headers = config.headers if config else {}
    keyless = bool(config and config.local and api_key == NO_KEY)
    key = (base_url, api_key, keyless, tuple(sorted(headers.items())))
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
        created = create_client(base_url, api_key, headers, retries=0, keyless=keyless)
        _clients[key] = created
        return created


def model() -> str:
    return models.resolved_model_name()


def provider_for_run(model_name: str) -> ProviderConfig:
    """The selected route, including the legacy environment-only endpoint."""
    return models.provider_for_model(model_name) or ProviderConfig(
        name="openai", base_url=_base_url(None) or OPENAI_URL)


def missing_key(model_name: str | None = None) -> str:
    """What to do when OpenAI or Anthropic would be asked without a key; "" when all is set up."""
    name = model_name or model()
    config = models.provider_for_model(name)
    if config and config.kind == "anthropic":
        from .providers import make_provider

        provider = make_provider(config)
        try:
            check_endpoint(provider.base_url)
        except ValueError as exc:
            return str(exc)
        if not host_is_under(provider.base_url, "anthropic.com") or provider.has_key(name):
            return ""
        return f"no API key for {name}: set ANTHROPIC_API_KEY, or choose another model with PROVER_MODEL"
    base_url = _base_url(config)
    try:
        check_endpoint(base_url or OPENAI_URL)
    except ValueError as exc:
        return str(exc)
    if (base_url and not host_is_under(base_url, "openai.com")) or _key_for(name, config, base_url) != NO_KEY:
        return ""
    if config and any(key.lower() == "authorization" for key in config.headers):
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
    if _budget_scope.get() is not None:
        return None  # Budgeted projects use keyword retrieval, with no unmetered embedding calls.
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


def available_models(timeout: float = 15.0, model_name: str | None = None) -> list[str]:
    """Best-effort discovery on the selected provider and protocol."""
    from .providers import make_provider

    config = models.provider_for_model(model_name or model())
    try:
        if config and config.kind == "anthropic":
            return make_provider(config).list_models(timeout)
        if missing_key(model_name):
            return []
        sdk = client(model_name) if model_name else client()
        raw = sdk.models.list(timeout=timeout)
        return [m.id for m in raw.data if isinstance(getattr(m, "id", None), str)]
    except Exception:  # noqa: BLE001 — discovery is optional even on working endpoints
        return []


def validate_model(model_name: str | None = None) -> str | None:
    """Return a hint string when the configured model is not served by the
    endpoint, or None when it is (or when no custom endpoint is configured).

    Turns a 180s hang into an immediate, actionable message (the endpoint's
    /models route is fast even when completions are stalled).
    """
    name = model_name or model()
    base = _base_url(models.provider_for_model(name))
    if not base or _anthropic(name):
        return None
    served = available_models(model_name=model_name)
    if not served or name in served:
        return None
    return (f"model '{name}' is not listed by {endpoint_origin(base)}; available models: "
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
    usage_known: bool = True
    termination: str = ""


_budget_scope: ContextVar[tuple | None] = ContextVar("project_model_budget", default=None)


def prompt_reserve(system: str, messages: list[dict]) -> int:
    """Local admission estimate in UTF-8 bytes, independent of the provider tokenizer."""
    envelope = {"system": system, "messages": messages}
    return len(json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode())


class ModelBudget:
    """Per-project generation limits. Only model turns serialize when usage controls admission."""

    def __init__(self, max_model_calls: int | None, token_budget: int | None, cost_budget_usd: float | None,
                 *, reserve_input=False):
        self.limits = {"max_model_calls": max_model_calls, "token_budget": token_budget,
                       "cost_budget_usd": cost_budget_usd}
        if any(x is not None and (x < 0 or isinstance(x, float) and not math.isfinite(x)) for x in self.limits.values()):
            raise ValueError("model budgets must be finite and nonnegative")
        if reserve_input and token_budget is None and cost_budget_usd is None:
            raise ValueError("reserve_input requires a token or cost budget")
        self.reserve_input = reserve_input
        self._reservations = {}
        self._lock = threading.Lock()
        self._serial = threading.Lock() if token_budget is not None or cost_budget_usd is not None else nullcontext()
        self._calls = self._tokens = self._pending = 0
        self._cost = 0.0
        self._usage_complete = self._price_known = True
        self._rows: dict[str, list[dict]] = {}
        self._denied: dict[str, str] = {}

    @contextmanager
    def task(self, key, cancelled):
        token = _budget_scope.set((self, key, cancelled))
        try:
            yield
        finally:
            _budget_scope.reset(token)

    def _limit(self) -> str:
        if (cap := self.limits["max_model_calls"]) is not None and self._calls >= cap:
            return "model_call_budget"
        if (cap := self.limits["token_budget"]) is not None:
            if not self._usage_complete:
                return "unknown_usage"
            if self._tokens >= cap:
                return "token_budget"
        if (cap := self.limits["cost_budget_usd"]) is not None:
            if not self._price_known:
                return "unknown_price" if self._usage_complete else "unknown_usage"
            if self._cost >= cap or math.isclose(self._cost, cap, rel_tol=1e-12):
                return "cost_budget"
        return ""

    def _allowance(self, name, reserved):
        """Compute the request ceiling while the usage lock is held."""
        reason = self._limit()
        if reason:
            return reason, None
        tokens = self.limits["token_budget"]
        ceiling = None if tokens is None else tokens - self._tokens - reserved
        if ceiling is not None and ceiling < 1:
            return "token_budget", 0
        cost = self.limits["cost_budget_usd"]
        if cost is not None:
            prices = _prices(name)
            if prices is None:
                return "unknown_price", None
            if self.reserve_input:
                # Include the cache-write premium when estimating the prompt.
                incoming, outgoing, cached = prices
                balance = (cost - self._cost) * 1_000_000 - reserved * max(incoming * 1.25, cached)
                if balance < outgoing:
                    return "cost_budget", 0
                if outgoing and math.isfinite(balance / outgoing):
                    affordable = math.floor(balance / outgoing)
                    ceiling = affordable if ceiling is None else min(ceiling, affordable)
        return "", ceiling

    def generate(self, key, cancelled, name, invoke, *, reserved=0) -> LLMResponse:
        with self._serial:
            if cancelled():
                return LLMResponse("[LLM error: cancelled]", termination="cancelled")
            with self._lock:
                reason, ceiling = self._allowance(name, reserved)
                if self.reserve_input:
                    self._reservations[key] = {"prompt_bytes": reserved, "output_ceiling": ceiling,
                                               "denied": reason or None}
                rows = self._rows.setdefault(key, [])
                if reason:
                    self._denied.setdefault(key, reason)
                    return LLMResponse(f"[LLM error: {reason}]", termination=reason)
                # Reserve before dispatch. Keep a timed-out or failed attempt in the ledger.
                row = {"model_calls": 1, "tokens": 0, "cost_usd": None,
                       "pricing_status": "unknown_usage", "token_usage_complete": False}
                rows.append(row)
                self._calls += 1
                self._pending += 1
            charge = {}
            try:
                with settings.output_limit(ceiling):
                    reply = invoke()
                counted = reply.prompt_tokens + reply.completion_tokens
                charge = {**response_cost(reply, name), "tokens": max(reply.total_tokens, counted),
                          "token_usage_complete": getattr(reply, "usage_known", True) and counted > 0}
                return reply
            finally:
                with self._lock:
                    row.update(charge)
                    self._pending -= 1
                    self._tokens += row["tokens"]
                    self._cost += row["cost_usd"] or 0
                    self._price_known &= row["cost_usd"] is not None
                    self._usage_complete &= row["token_usage_complete"]

    def snapshot(self) -> tuple[dict, dict]:
        """Include admitted calls even if the tool failed or never returned a result."""
        with self._lock:
            usage = {}
            for key, rows in self._rows.items():
                summary = cost_summary(rows)
                usage[key] = {"tokens": sum(r["tokens"] for r in rows),
                              "token_usage_complete": all(r["token_usage_complete"] for r in rows),
                              "cost_usd": summary.pop("total_cost_usd"), **summary}
                if key in self._reservations:
                    usage[key]["last_reservation"] = self._reservations[key]
                if key in self._denied:
                    usage[key]["termination"] = self._denied[key]
            return ({**self.limits, "reserve_input": self.reserve_input, "in_flight": self._pending, "exhausted": self._limit() or None,
                     "token_usage_complete": self._usage_complete and not self._pending,
                     "termination": next(iter(self._denied.values()), None)}, usage)


def _openai_reply(content: str, usage, *, responses: bool = False) -> LLMResponse:
    """Incomplete usage cannot be billed from the total alone."""
    prompt = getattr(usage, "input_tokens" if responses else "prompt_tokens", None)
    completion = getattr(usage, "output_tokens" if responses else "completion_tokens", None)
    total = getattr(usage, "total_tokens", None)

    def valid(count):
        return type(count) is int and count >= 0

    known = valid(prompt) and valid(completion)
    prompt = prompt if valid(prompt) else 0
    completion = completion if valid(completion) else 0
    return LLMResponse(content, prompt, completion, total if valid(total) and total else prompt + completion,
                       usage_known=known and prompt + completion > 0)


def _call(system: str, messages: list[dict], temperature: float, model_name: str | None = None) -> LLMResponse:
    from .providers.openai_compatible import chat_kwargs

    name = model_name or model()
    config = models.provider_for_model(name)
    if config and config.kind == "anthropic":
        return _ask_claude(config, name, system, messages)
    if config and config.kind == "openai_responses":
        from .providers.responses import response_kwargs

        response = client(name).responses.create(**response_kwargs(name, system, messages, []))
        if response.status != "completed" or not response.output_text.strip():
            raise RuntimeError(f"Responses API returned no complete answer ({response.status})")
        return _openai_reply(response.output_text, getattr(response, "usage", None), responses=True)
    base_url = _base_url(config)
    compat = config.compat if config else OpenAICompatibleConfig(reasoning_effort=True)
    # Preserve the explicit legacy template switch on the environment endpoint.
    if (config is None and os.getenv("PROVER_DISABLE_THINKING") == "1"
            and base_url and not host_is_under(base_url, "openai.com")):
        compat = OpenAICompatibleConfig(thinking_format="qwen")
    kwargs = chat_kwargs(name, [{"role": "system", "content": system}, *messages], [],
                         stream=False, compat=compat, provider_name=config.name if config else "openai",
                         base_url=base_url, temperature=temperature)
    resp = client(model_name).chat.completions.create(**kwargs)
    usage = getattr(resp, "usage", None)
    choices = getattr(resp, "choices", None) or []
    if not choices:
        raise RuntimeError("LLM returned empty choices")
    msg_obj = choices[0].message
    content = msg_obj.content or ""
    if not content:
        content = getattr(msg_obj, "reasoning", None) or getattr(msg_obj, "reasoning_content", None) or ""
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("the model sent an empty reply")
    return _openai_reply(content, usage)


def _ask_claude(config: ProviderConfig, name: str, system: str, messages: list[dict]) -> LLMResponse:
    """Claude through its own API, which takes no temperature."""
    from .providers import make_provider

    provider = make_provider(config)
    provider.max_retries = 0          # chat() retries, with longer pauses
    reply = provider.complete(name, system, messages)
    used = reply.usage
    prompt = used.input + used.cache_read + used.cache_write
    known = getattr(provider, "usage_known", True) and prompt + used.output > 0
    cost = estimate_cost(prompt, used.output, name, cached=used.cache_read, stored=used.cache_write) if known else None
    return LLMResponse(reply.text, prompt, used.output, prompt + used.output, cost, usage_known=known)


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
    timeout: float | None = None,
) -> LLMResponse:
    """One LLM turn with a hard wall-clock cap and transient backoff (tau_ai/retry.py)."""
    name = model_name or model()
    if scope := _budget_scope.get():
        budget, key, cancelled = scope
        # One admitted attempt maps to at most one provider generation, even for transient failures.
        reserved = prompt_reserve(system, messages) if budget.reserve_input else 0
        return budget.generate(key, cancelled, name, lambda: _chat(system, messages, temperature, 0, name, timeout),
                               reserved=reserved)
    return _chat(system, messages, temperature, retries, name, timeout)


def _chat(system, messages, temperature, retries, model_name, timeout) -> LLMResponse:
    from .provider_retry import is_transient_error, retry_delay_seconds

    if problem := missing_key(model_name):
        return LLMResponse(content=f"[LLM error: {problem}]")
    config = models.provider_for_model(model_name)

    def run(result: _CallResult) -> None:
        try:
            result.response = _call(system, messages, temperature, model_name)
        except BaseException as e:  # noqa: BLE001 — report any failure as an error response
            result.error = redact_error(str(e), _base_url(config),
                                        config.effective_api_key if config else os.getenv("OPENAI_API_KEY"),
                                        config.headers if config else {})

    for attempt in range(retries + 1):
        result = _CallResult()
        worker = threading.Thread(target=copy_context().run, args=(run, result), daemon=True)
        worker.start()
        limit = HARD_TIMEOUT if timeout is None else min(timeout, HARD_TIMEOUT)
        worker.join(timeout=limit)
        if worker.is_alive():
            return LLMResponse(content=f"[LLM error: hard timeout after {limit:.0f}s]")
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

def _prices(name: str) -> tuple[float, float, float] | None:
    """USD per 1M tokens, or None if no estimate is available."""
    # Profile cost overrides win when both halves are present.
    profile = models.profile_for(name)
    if profile is not None and profile.cost_in is not None and profile.cost_out is not None:
        found: tuple = (profile.cost_in, profile.cost_out)
    else:
        # Accept dated snapshots while keeping arbitrary gateway aliases unpriced.
        base = re.sub(r"-\d{4}-?\d{2}-?\d{2}$", "", name) if name.startswith(("gpt-", "claude-")) else name
        if base not in _COST_PER_1M:
            return None
        found = _COST_PER_1M[base]
    if not all(math.isfinite(p) and p >= 0 for p in found):
        return None
    return (*found, found[0] / 10)[:3]


def estimate_cost(prompt_tokens: int, completion_tokens: int, model_name: str | None = None,
                  *, cached: int = 0, stored: int = 0) -> float | None:
    """Estimate cost in USD for the given token counts.

    Of the prompt tokens, `cached` were read from a prompt cache and `stored`
    were written to it, which costs a quarter more than plain input.
    """
    prices = _prices(model_name or model())
    if prices is None:
        return None
    price_in, price_out, price_cached = prices
    return ((prompt_tokens - cached + stored / 4) * price_in + cached * price_cached
            + completion_tokens * price_out) / 1_000_000


def response_cost(reply, model_name: str, estimator=None) -> dict:
    """Count one logical model turn, including failures whose usage is unknown."""
    if getattr(reply, "termination", ""):
        return {"cost_usd": 0.0, "pricing_status": "not_used", "model_calls": 0}
    prompt, completion = reply.prompt_tokens, reply.completion_tokens
    cost = getattr(reply, "cost_usd", None)
    if cost is None and (not getattr(reply, "usage_known", True) or not prompt + completion):
        status = "unknown_usage"
    else:
        if cost is None:
            cost = (estimator or estimate_cost)(prompt, completion, model_name=model_name)
        status = "estimated" if cost is not None else "unknown_price"
    return {"cost_usd": cost, "pricing_status": status, "model_calls": 1}


def cost_summary(rows: list[dict]) -> dict:
    """Sum estimates only when every contributing request is priced."""
    statuses = set()
    calls = 0
    cost: float | None = 0.0
    for row in rows:
        amount = row.get("cost_usd")
        count = row.get("model_calls", int(bool(row.get("tokens") or amount)
                                           or ("cost_usd" in row and amount is None)))
        status = row.get("pricing_status")
        if not status:
            if not count:
                continue
            # Older reports wrote zero even for unpriced model calls.
            status = "unknown_usage" if amount is None else "estimated" if amount else "unknown_price"
        if status == "not_used":
            continue
        calls += count
        statuses.add(status)
        if status == "estimated" and amount is not None and cost is not None:
            cost += amount
        else:
            cost = None
    return {"total_cost_usd": cost, "model_calls": calls,
            "pricing_status": next(iter(statuses), "not_used") if len(statuses) <= 1 else "partial"}


def cost_text(amount: float | None) -> str:
    if amount is None:
        return "unknown"
    return f"${amount:.9f}" if 0 < amount < 1e-6 else f"${amount:.6f}"

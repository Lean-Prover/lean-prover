# Model providers and proof diagnostics

Choose the server and its model ID separately. A gateway can serve an arbitrary alias through Anthropic Messages, OpenAI Chat Completions or OpenAI Responses.

```bash
prover providers --json
prover doctor --provider ollama --model qwen3:8b --offline --json
```

Both commands inspect local configuration. The model ID in this example must match one your server serves. Run `prover providers --offline --models ollama` to ask the loopback server for IDs. Prover leaves starting the server and loading weights to its operator.

## Choose a provider in the terminal

Run `prover tui` and press **m** in the problem list, or enter `/models`. The header shows the active model, provider, API kind and destination origin. A gateway's private path and query string stay out of the header.

1. Press **p**. Choose a named provider. Configure its endpoint and credentials in the environment or `providers.json` before launching. Changing the provider clears the old model ID and discovery results.
2. Type an ID or choose **List IDs** to query the selected endpoint. Select a result with the arrow keys and Enter. Manual entry works with gateways that omit discovery.
3. **Test** asks before sending sample requests, which may incur charges. It reports discovery, generation, streaming and tool support separately. It never runs the requested tool or sends a theorem. Esc leaves setup and stops subsequent probes. An in-flight request can finish.
4. **Use model** saves the ID and provider reference. It works without running a test. Switching a saved ID to another provider requires confirmation. A profile with its own endpoint or key must be edited explicitly. Launch overrides can prevent activation.

Press **l** in the profiles screen for Lean-only proof runs in this session. Select a profile to resume assisted proofs. Launch with `prover tui --no-model` to disable even explicit model probes for the process. Add `--offline` to block other remote requests. With `--offline` alone, loopback model servers remain available.

## Routes

| Provider | Protocol | Base URL setting | API key setting |
| --- | --- | --- | --- |
| `openai` | Chat Completions | `OPENAI_BASE_URL` | `OPENAI_API_KEY` |
| `responses` | Responses | `OPENAI_BASE_URL` | `OPENAI_API_KEY` |
| `anthropic` | Messages | `ANTHROPIC_BASE_URL` | `ANTHROPIC_API_KEY` |
| `ollama` | Chat Completions | `OLLAMA_BASE_URL` (port 11434) | `OLLAMA_API_KEY` |
| `lmstudio` | Chat Completions | `LMSTUDIO_BASE_URL` (port 1234) | `LMSTUDIO_API_KEY` |
| `llama.cpp` | Chat Completions | `LLAMA_BASE_URL` (port 8080) | `LLAMA_API_KEY` |
| `vllm` | Chat Completions | `VLLM_BASE_URL` (port 8000) | `VLLM_API_KEY` |

Local presets use loopback and the server's OpenAI-compatible API. Their keys are optional. The saved llama.cpp configuration can override its environment settings. Use `prover local status` to check it. Anthropic accepts a gateway root, a prefixed `/v1` base or the full `/v1/messages` URL. For OpenAI-compatible gateways, supply the API base including any path prefix and version, or the full completion URL.

The command's `--provider` wins over `PROVER_PROVIDER`, the user setting `provider`, saved model profiles and automatic routing. A project cannot select a provider in its settings. Set `PROVER_MODEL` or pass `--model`. Benchmark difficulty overrides can select different models. Review any `PROVER_MODEL_<TIER>` variables before running a benchmark.

Only pair a cloud key with a gateway authorized to receive that key. For separate credentials, create a named entry in `$PROVER_CONFIG_DIR/providers.json` (default `~/.prover/providers.json`). The example takes its key from `LAB_API_KEY`.

```json
{
  "providers": [
    {
      "name": "lab",
      "kind": "anthropic",
      "base_url": "https://gateway.example.org/team/v1",
      "env_key": "LAB_API_KEY",
      "headers": {"X-Project": "proofs"}
    }
  ]
}
```

Valid API kinds for these routes are `anthropic`, `openai_compatible` and `openai_responses`. Keep credentials out of provider names and model IDs. Reports include those labels plus the endpoint scheme, host and port. The route metadata excludes URL paths, query parameters, keys and headers. Review full reports before sharing because they may also include project paths, source code and diagnostics.

## Test a server you operate

Only run live diagnostics against a server you intend to use. `--live` attempts discovery, text generation, streaming and a tool call. These requests can incur charges. The probe never executes a requested tool. Tool support and model listing are optional for ordinary proof repair. A streaming probe can report buffered JSON from an Anthropic-compatible gateway.

```bash
prover doctor --provider anthropic --model "$PROVER_MODEL" --live --repair --json
prover doctor --provider openai --model "$PROVER_MODEL" --live --repair --json
prover doctor --provider responses --model "$PROVER_MODEL" --live --repair --json
prover doctor --provider ollama --model qwen3:8b --offline --live --repair --json
```

`--repair` requires `--live` and a ready Lean workspace. Lean first rejects `exact True.intro` for the goal `(2 : Nat) + 1 = 3`. One additional model call receives this fixed mismatch. Only a recognized tactic from a small allowlist reaches Lean. Check `live.repair.seed_rejected` and `live.repair.verified`. The command fails for missing prerequisites, failed completion or a requested repair that did not verify. An unsupported tool call alone leaves the exit status unchanged.

The repair fields measure only that extra turn. Success establishes one checked repair on this server. It says little about model quality on difficult theorems.

`--offline` allows loopback model endpoints. `PROVER_NO_MODEL=1` blocks even local model calls. `prover ask --no-model --offline 'theorem identity (n : Nat) : n = n'` uses Lean automation alone.

## Read proof costs

Proof results, session records, project tasks and benchmark rows include the requested model, provider route, number of logical model turns and pricing status. Network retries are part of one turn. A model race reports the selected attempt and includes individual attempts when several return.

| `pricing_status` | Meaning |
| --- | --- |
| `not_used` | No model turn was needed. The estimated cost is zero. |
| `estimated` | Token prices and usage were available, including explicit free rates. |
| `unknown_price` | No applicable rate was available. |
| `unknown_usage` | A request failed or the server omitted required token counts. |
| `partial` | Estimates are incomplete across calls or attempts. |

`cost_usd` and aggregate `total_cost_usd` are null for incomplete estimates. Recorded tokens can also be incomplete. Use `model_calls` to identify a model-assisted proof. A legacy report may lack this field. The bundled price table is approximate. Override both `cost_in` and `cost_out` in a model profile with USD per million tokens to reflect a gateway's actual rates. For billing, consult the provider's records.

## Reproduce protocol checks without billing

From a checkout with development dependencies, run the in-memory HTTP tests. To also run the actual Lean compiler for all four repair fixtures, point the test at a trusted project with its dependencies already built.

```bash
python -m pytest -q tests/test_provider_routes.py tests/test_metering.py
PROVER_TEST_REPAIR_LEAN_DIR="$PWD/lean" python -m pytest -q tests/test_provider_routes.py -k repair
```

The second command passed with Lean 4.33.0 for simulated Chat Completions, Anthropic Messages, Responses and Ollama replies. No external account, running inference server or model weights were used.

## Compare configurations and set acceptance criteria

```bash
prover doctor --route openai my-model --route anthropic my-model --json
prover doctor --route ollama qwen3:8b --route lmstudio my-model --offline --live --repair --require streaming --json
```

Use one `--route PROVIDER MODEL` per pair, up to 32 unique pairs. The first command inspects configuration without sending a request. Replace the example models before running live tests. Each live route receives its own probes. A compatible gateway can use the same model alias as another protocol. Check `routes[].ok`, `failed` and the separate discovery, completion, streaming, tool and repair results. Repeat `--require` for discovery, streaming or tools. The process fails if any selected route fails a required check. A successful discovery means some model IDs were returned. Inspect `live.listed` for the specific ID. The repair check only needs the Lean standard library.

For project and theorem token budgets, each generation now requests at most the remaining allowance as its output limit. Anthropic manual thinking is disabled when its budget would exceed that cap. The prompt and other billed usage are only known after the call. The overall token and spend thresholds remain cooperative.

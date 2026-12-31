# lean-prover-cli

Use Lean 4 from a terminal, a coding agent, or an editor. Try tactics with the agent's own model, run Lean automation alone, or let the prover call a configured model. Review proposed changes against the saved specification before applying them.

Lean-Prover is independent of Lean FRO and Mathlib. Local CLI, Desktop, SDKs and automation require no Cloud account. Blood is a preview. Keep the [Python CLI](#setup) available while verifying native parity. Use separate paths if both commands are installed.

The [native Blood port](blood/README.md) includes the CLI, agent protocols, benchmark utilities and a Blood SDK. Run `make -C blood install` once with `~/.local/bin` on your PATH. Type `prover` to open the workspace. To try it without installing, run `make -C blood` and then `blood/target/prover`. In the [terminal interface](blood/README.md#interactive-sessions-and-clients), press Ctrl-P for commands, type `/connect` to choose a provider and press Tab to switch between Prove, Chat and Check. Press Ctrl-B for the problem browser.

Pass a folder to open a different project or a Lean file for a read-only preview.

```sh
prover
prover ./my-project
prover Proof.lean --against Spec.lean
```

In the [file preview](blood/README.md#review-a-lean-file), Tab switches between source and reference, D shows the diff and Enter checks the files locally. Only check projects you trust. Use `prover check Proof.lean --against Spec.lean --json` in scripts.

## Quick start with the native build

For a native preview with an existing toolchain, check readiness locally. These commands do not install a compiler, discover models or send a project to a service.

```sh
prover capabilities --json
prover setup --offline
```

If Lean is missing, review the supported archive, digest and destination before authorizing `prover setup --install-lean`. The private installer targets Linux with curl, GNU tar, coreutils and zstd or Apple silicon macOS 15+. It pins Lean 4.33.0. Installer targets do not establish graphical or distribution support. Add `--local` only when you consent to local model discovery and a possible fixed exercise.

After setup, try `prover ask 'theorem demo (n : Nat) : n + 0 = n' --stdlib --offline --no-model`. Check the exact theorem, source, certificate and replay before relying on a positive result. Review formalization assumptions yourself. A message about a missing compiler or checker leaves the exercise unverified.

See the [native setup instructions](blood/README.md#first-proof-without-mathlib) for offline archives, provider tests and proof records. The following project example uses a separate shell installation of Lean and Lake.

## First proof without a model

With the CLI and Lean installed, try a fresh project. The initial Lake build warns about two unfinished proofs.

```bash
prover init --demo
cd prover-demo
lake build
prover connect mcp --check-file Ready.lean --offline
prover project Demo --fill --no-model --offline
prover review --project prover-project.json --dependents
```

The last command checks the changes and the built modules that import them, then previews the diff. In `prover`, use `/project` for the live queue and approval dialog. The [walkthrough](docs/PROJECTS.md) covers applying, verifying, cancelling and resuming.

For a single goal, [continue a partial proof](docs/SEARCH.md#continue-a-partial-proof) with `try_proofs`. The agent can supply an opening tactic and use Lean's remaining goals to finish it. Run `prover compare-search FILE.lean --explore --attempts 8` to compare five local strategies.

To [rename a theorem across modules](docs/REFACTOR.md#rename-a-theorem-across-built-modules), build the project and run `prover rename FILE FULL_NAME NEW_NAME`. Agents can preview the same changes with the `rename_project` action of `refactor`.

Preview [Lean formatting](docs/REFACTOR.md#format-a-lean-file) with `prover format FILE`. Use `--check` in CI or save `--json` output for `prover review`.

## Connect a coding agent

Run these commands inside a trusted Lake project after installing the CLI.

```bash
prover connect mcp --test --offline
prover connect codex            # TOML
prover connect claude           # JSON
prover connect cursor
prover connect vscode
prover connect opencode
prover connect mcp              # generic stdio configuration
prover connect instructions     # for agents with shell access
```

The local build advertises 22 MCP tools. `--test` checks the local handshake. The remaining commands print configuration for an editor or agent. Merge the relevant entry into your client. Generated MCP entries use the current workspace and disable the prover's own model by default. For a client with its own function loop, export `openai-tools`, `responses-tools` or `anthropic-tools` with `prover connect`. [Agent integration guide](docs/AGENT-INTEGRATION.md) covers permissions, verification, Code Mode, ACP, CI, Python, TypeScript and resumable projects.

[Compare MCP and Node clients](clients/README.md) · [Configure a model](docs/PROVIDERS.md) · [Review a formalization](docs/ALIGNMENT.md) · [Inspect live goals](docs/LSP.md) · [Compose tools](docs/CODEMODE.md) · [Compare tactics](docs/SEARCH.md)

For two-way communication with a local coding agent, [enable a private agent inbox](docs/AGENT-INTEGRATION.md#local-agent-conversation). The agent can answer questions and attach a proposal. You control when Lean checks the file.

## What is covered

The [66-item comparison](docs/COVERAGE.csv) records local checks, simulated integrations, partial implementations and remaining evaluations. [Project checkpoints](docs/AGENT-INTEGRATION.md#project-checkpoints), [refactoring](docs/REFACTOR.md), the [loopback API](docs/SERVICE.md) and [local experiments](docs/PILOTS.md) document their limits.

## Setup

Install Python 3.11+ and the Lean toolchain using [elan](https://github.com/leanprover/elan). From the checkout, run

```bash
python -m pip install -e '.[tui]'
prover init
```

`prover init` prints the Lake commands to fetch Mathlib's cache and build the pinned workspace. For a wheel installation it prepares a writable copy in your configuration directory. Use `PROVER_LEAN_DIR` to select a prepared Mathlib project. File operations such as `check_file` use the file's own Lake project. Lean and Lake can run code from the project. Only open trusted projects and candidates, or use a suitable isolated environment. `PROVER_SANDBOX=strict` requires working Linux Bubblewrap isolation for Lean subprocesses.

```bash
prover doctor --json
prover providers
prover
prover ask --no-model --offline 'theorem add_zero_test (n : Nat) : n + 0 = n'
```

### Build both repositories locally

Use trusted sibling checkouts named `lean-prover-cli` and `lean-prover-org-web`, or set `PROVER_WEB_DIR` to the web checkout. Install Python 3.11+, uv, Node 20+, npm and Elan. From the prover checkout, run the first command once, then use the second for subsequent builds.

```bash
./scripts/build-local.sh --setup
./scripts/build-local.sh --offline
```

Setup creates a missing `.venv`, installs the prover with development and TUI dependencies, runs `npm ci` for missing dependency directories and fetches the pinned Mathlib cache. Existing npm directories are preserved. After changing an npm lockfile, run `npm ci` in that package directory. For an already prepared machine, `./scripts/build-local.sh` uses the active dependencies without setup.

The build checks all three Lean targets, creates a fresh wheel, installs it into a temporary environment using the prepared Python dependencies, and checks it against the packaged Node client. Both clients must replay the same Lean theorem. It runs lint, editor, client and web tests, validates the agent tool schemas and parses the example commands from the compiled website. It never publishes.

Find [installation instructions](docs/LOCAL-BUILD.md), checksums and the compiled packages in `dist/lean-prover-local.zip`. The individual packages are also in `dist/`. The web checkout and `clients/typescript` each retain their own `dist/` directory. Pass `--out-dir PATH` for a different package output location. Run `.venv/bin/pytest tests/` for the full Python suite. The [project guide](docs/PROJECTS.md#reproduce-the-offline-batteries-sample) includes an offline proof benchmark.

### Optional model

In `prover`, press **m** then **p** for [provider setup](docs/PROVIDERS.md#choose-a-provider-in-the-terminal). Select a provider, type a model ID or choose **List IDs**, then **Use model**. The optional **Test** sends sample requests after confirmation. For Lean automation alone, run `PROVER_OFFLINE=1 PROVER_NO_MODEL=1 prover`.

Select the endpoint separately from the model name. Set the matching key in the environment for authenticated endpoints. Use model IDs served by that endpoint.

| Provider flag | Endpoint | Key |
|---|---|---|
| `--provider anthropic` | Anthropic Messages or `ANTHROPIC_BASE_URL` | `ANTHROPIC_API_KEY` |
| `--provider openai` | Chat Completions or compatible `OPENAI_BASE_URL` | `OPENAI_API_KEY` |
| `--provider responses` | Responses using `OPENAI_BASE_URL` | `OPENAI_API_KEY` |
| `--provider ollama` | `OLLAMA_BASE_URL`, default loopback port 11434 | `OLLAMA_API_KEY` |
| `--provider lmstudio` | `LMSTUDIO_BASE_URL`, default loopback port 1234 | `LMSTUDIO_API_KEY` |
| `--provider llama.cpp` | `LLAMA_BASE_URL` or `prover local configure` | `LLAMA_API_KEY` |
| `--provider vllm` | `VLLM_BASE_URL`, default loopback port 8000 | `VLLM_API_KEY` |

```bash
prover providers --offline --models ollama
prover doctor --offline --provider ollama --model "$LOCAL_MODEL" --live
prover ask --provider anthropic --model "$CLAUDE_MODEL" 'theorem test : True'
prover code --provider openai --model "$MODEL_ID" --json 'Inspect Main.lean and explain any remaining goals'
```

Model listing and `doctor --live` contact the chosen endpoint. Live probes and model runs may incur charges. Start your own local server first. `--offline` restricts model traffic to loopback and disables online search and update checks. `--no-model` disables model requests. Neither flag controls arbitrary code in an untrusted project.

### Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `PROVER_PROVIDER` | selected profile or inference | Named endpoint. Command-line selection wins. |
| `PROVER_MODEL` | `gpt-4o` | Model name for `/status` + cost lookup. Wins over the stored active profile. |
| `PROVER_MODEL_<TIER>` | `PROVER_MODEL` | Per-difficulty model override (`<TIER>` = `TRIVIAL`/`EASY`/`MEDIUM`/`HARD`). |
| `PROVER_TEMP_<TIER>` | caller default | Per-difficulty sampling temperature (float). |
| `PROVER_STEPS_<TIER>` | caller default | Per-difficulty max repair steps (int). |
| model profiles (`~/.prover/models.json`) | — | Named profiles (model + endpoint + key + context window + cost) managed from the TUI with `/models`. The stored active profile is used when `PROVER_MODEL` is unset. |

## Usage

```bash
# Prove a theorem in a scratch file
prover prove "theorem add_left (n : ℕ) : 0 + n = n" --max-steps 20
# Best-of-N search + beam/tree search over the repair loop
prover prove "..." --n-attempts 3      # best-of-N (temperature ramp per attempt)
prover search --problems benchmark/problems.json --beam 3 --limit 5   # beam search
prover prove "..." --full-file         # model writes the whole Lean file (helpers/imports);
                                       # the theorem statement is still enforced
prover prove "..." --adaptive          # extend the step budget when making progress

# Autoformalize a natural-language statement to a compilable Lean theorem
prover formalize "For all integers a and b, a + b = b + a."

# Generate a synthetic proof corpus (statement, proof, ok) as JSONL
prover synth-data --count 20 --out synth.jsonl   # train file: synth_train.jsonl (proven only)

# Work on the validation split. Keep the held-out test set for a frozen evaluation.
python benchmark/import_standard.py minif2f --src <miniF2F-lean4 checkout> --split valid --verify
prover bench --problems benchmark/minif2f_valid.json --no-model --offline

# Two internal physics exercises, 16 statements each
prover bench --problems benchmark/physics.json --no-model --offline
prover bench --problems benchmark/physics_hard.json --no-model --offline

# Interactive TUI: browse problems, watch live repairs, slash commands
prover                # no args = TUI (the default entry point)
prover --browse -p 4  # native Blood problem browser with four workers

# Slash commands inside the TUI prompt bar (Tab-less: ctrl+space completes):
#   /help /prove /run /stop /workers <n> /resume <id> /branch <id> [turn]
#   /export <path> /theme [name] /status /model /models /system /hotkeys /clear /quit
#   /usage [session-id|all] /reload

# Keyboard shortcuts (problem list focused):
#   j/k       navigate up/down
#   space     queue selected problem for proof
#   0/G       jump to top/bottom
#   /         focus search bar
#   m/Ctrl+O  open model profiles manager

# Run the development set of 108 theorems with the prepared local toolchain
prover bench --no-model --offline --report report.json --results results.json
prover bench --parallel 4            # isolation makes parallelism safe
prover bench --no-goal-feedback      # errors only, no LSP goal state
prover bench --no-record             # skip JSONL session logs
prover bench --n-attempts 2          # best-of-N per problem
prover bench --full-file             # model writes whole files per problem
prover bench --adaptive              # extend step budget on progress

# Inspect recorded proof sessions (event stream per run)
prover sessions                      # list recent sessions
prover sessions 20260817-015954-proof       # replay one
prover sessions 20260817-015954-proof --raw # with raw JSON records

# Token/cost dashboard (per session or across all)
prover usage                         # all sessions
prover usage 20260817-015954-proof   # one session

# Machine-readable proof output
prover prove "..." --output json         # one JSON event per line
prover prove "..." --output transcript   # colored step transcript

# Record local history with the same problem file and settings when viewing it
prover leaderboard --run --problems benchmark/trivial.json --no-model --offline --name local
prover leaderboard --show --problems benchmark/trivial.json --no-model --offline
# The free site publishes a separate historical archive. Nothing is uploaded.

# Use lean-prover from any MCP client (Claude, opencode, Cursor, …)
prover mcp --no-model    # JSON-RPC over stdio, see prover capabilities --json
# …or from ACP editors (Zed, Devin Desktop, CodeCompanion, …)
prover acp    # Agent Client Protocol stdio server (session-based prove)

# No-LLM baseline: how many problems Lean itself solves (one `lake env lean` per problem)
prover lean-baseline --tactic prover_finish --out benchmark/lean_baseline.json
prover lean-baseline --tactic prover_search --out benchmark/lean_baseline_search.json

# Lean-proved corpus (JSONL) from a baseline report
prover synth-lean --report benchmark/lean_baseline.json --out corpus/lean_proved.jsonl

# SFT/RL training JSONL from Lean-verified corpus + all committed baseline reports
prover datagen --out benchmark/train_sft.jsonl
# Writes {"system", "instruction": <theorem>, "output": "```lean\n  <tactic>\n```"} entries.
# Run this as the loop proof more problems — the corpus auto-grows during proving.

# GRPO-ready verifier-reward rollouts (prompt + per-attempt completions + binary Lean reward)
prover rl-data --problems benchmark/problems.json --n-attempts 3 --out benchmark/train_grpo.jsonl
# Writes TRL-style groups: {"id", "prompt", "completions": [...], "rewards": [0/1...]}.
# Reward = the Lean verifier gate (same `lake env lean` the loop uses). Actual
# GRPO fine-tune needs a trainable/GPU policy model — see agent/finetune.py.

# Tests
pytest tests/        # Loop, compaction, session, TUI, commands and baselines
```

## How it works

```
        ┌────────────┐
        │ statement  │
        └─────┬──────┘
              ▼
   ┌─────────────────────┐
   │ hammer pre-pass     │  prover_finish: ring / omega / linarith / simp /
   │ (before any LLM)    │  aesop / … in ONE `lake env lean`, no model tokens
   └─────────┬───────────┘
             ▼ (no hammer worked)
   ┌─────────────────────┐
   │ LLM drafts/patches  │◄──────────────┐
   │ the proof body      │               │
   └─────────┬───────────┘               │
             ▼                           │
        ┌─────────────┐   diagnostics    │
        │ lake env    │   + goal state   │
        │ lean --check│──────────────────┘
        └─────┬───────┘   (LSP RPC, source context)
              ▼  type-checks
           [PROVED ∎]
```

The hammer pre-pass is now Lean-native: `prover_finish` runs the whole chain
(`grind` + `simp`/`ring`/`omega`/… in one Lean compile, tactics parsed at
run time via `runParserCategory`), replacing the old 10×`lake env lean`
spawns. `grind` (Lean 4.33+) is tried first as the strongest hammer. There is
also a bounded native search tactic, `prover_search` (case split / induction /
subst / use / simp_all with backtracking, depth- and budget-capped), and an
honest no-LLM baseline command to measure what Lean alone solves.

The model only ever supplies the proof body — the theorem statement is
assembled by us, so "prove a different theorem" is structurally
impossible. History is compacted (old attempts folded into a failed-attempts
summary) rather than truncated, so weak models stop re-trying dead ends.

Optional search/assistance layers (all env-gated, all default off, all
best-effort — a failure never breaks the loop):
- **Best-of-N** (`--n-attempts`): independent repair trajectories with a
  temperature ramp; hammers run once (they are deterministic); returns the
  first proof, else the attempt that got furthest.
- **Beam/tree search** (`prover search --beam N`): keeps a frontier of the N
  most promising proof states, expanding each with the LLM+Lean repair step
  and pruning dead ends by a progress heuristic (fewer diagnostics / open
  goals) — concentrates budget on promising paths instead of equal budget
  per trajectory.
- **Lemma retrieval** (`PROVER_RETRIEVE=1`): keyword index over ~150k Mathlib
  lemma signatures; the top-5 for the target statement are fed to the model
  as hints (no embeddings, no network). Neural variant (`PROVER_EMBED=1`,
  `PROVER_EMBED_MODEL=<embedding-model>`): embedding cosine-similarity over a
  cached index, falling back to keyword when the endpoint serves no
  `/embeddings`.
- **Lemma planning** (`PROVER_LEMMA_PLAN=1`): the model proposes ≤3 helper
  lemmas, each is statement-checked and proven by a bounded sub-loop, and
  only *proven* helpers are prepended above the main theorem (never `sorry`).
- **Per-difficulty routing** (`PROVER_MODEL_<TIER>` etc.): pick a cheaper
  model for trivial/easy and a stronger one for hard.
- **Full-file mode** (`--full-file`): the model writes a complete Lean file —
  helper lemmas, definitions, opens — instead of a single tactic body. The
  canonical theorem statement is still enforced by splicing our signature
  over whatever the model wrote for the theorem's declaration, so it can
  restructure the code but never change the statement.
- **Adaptive budget** (`--adaptive`): when a repair step reduces the number
  of compiler diagnostics or open goals, the loop extends its step budget
  (1.5×, bounded) instead of giving up at the hard cap.

## Layout

```
lean/               Lean 4 package (lake), Mathlib pinned to v4.33.0
  src/Prover.lean   target file the agent edits
  src/Physics/      dimensional-analysis layer (Dimension + Quantity, type-enforced units)
  tmp/              per-problem files (benchmark isolation)
agent/              the agent (Python)
  prover_loop.py    proof engine: hammer pre-pass + LLM repair + resume/branch
  loop.py           generic provider loop + thin prove re-export facade
  events.py         event protocol — one stream to trace/session/TUI
  session/          JSONL sessions package (~/.prover/sessions/)
  session_manager.py index.jsonl upsert/list + history rebuild
  session_stats.py  per-session token + cost aggregation
  compaction.py     failed-attempts summary (tau's memory model)
  lean.py           lake invocation + diagnostic parsing
  llm.py            Model routing and cost tracking
  lsp.py            Lean language server client (goal-state feedback, run_tactic RPC)
  retrieval.py      local Mathlib lemma-signature keyword index + search
  loogle.py         online Loogle lemma search w/ local fallback (MCP path)
  router.py         per-difficulty model/temperature/step routing (env table)
  formalize.py      autoformalization (NL → compilable Lean theorem)
  plan.py           lemma-bank planning (prove helpers before the main theorem)
  synth.py          synthetic proof corpus generation (JSONL + train split)
  mcp.py            MCP server (expose prove_theorem to any agent)
  acp.py            ACP server (session-based prove for editors)
  search.py         beam/tree search over the repair loop (progress-pruned frontier)
  commands.py       slash-command registry (tau pattern, 36 built-ins)
  cli/              argparse command registry (prove/bench/leaderboard/sessions/...)
  cli_coding.py     coding facade (prover-coding/chat/rpc/export/login/update)
  coding_session.py generic Tau-style session substrate over AgentHarness
  coding_tools.py   file tools (read/edit/write/bash) for the coding path
  harness.py        stateful reusable agent harness (queue/steer)
  rpc.py            native JSONL RPC stdio loop
  providers/        Streaming, tool call and model discovery adapters
  oauth/            device-code/PKCE auth flows for providers
  extensions/       isolated extension loader + runtime (UiBridge contract)
  rendering/        --output text/json/transcript renderers (tau rendering port)
  messages.py       provider-neutral message models (pydantic)
  ports.py          LLMClient/LeanRunner/LSPClient/Retriever protocols + adapters
  provider_retry.py transient-error classifier + exp-backoff/full-jitter
  validate.py       axiom/sorry/#eval scan + statement check + #print axioms audit
  paths.py          canonical user/project dir config (env overrides)
  context_window.py token-based context estimation + auto-compaction threshold
  session_usage.py  /usage token + cost dashboard
  thinking.py       reasoning levels → provider kwargs (tau thinking port)
  diagnostics.py    structured JSONL failure log (~/.prover/logs/, tau port)
  rendering.py      --output text/json/transcript renderers (tau rendering port)
  autocomplete.py   slash-command completions (tau pattern)
  themes.py         TUI themes as JSON data (tau pattern)
  terminal_title.py OSC terminal title + braille spinner (tau pattern)
  tui/              Textual TUI package (app.py, screens.py, handlers.py, *.tcss)
  main.py           CLI (prove / bench / tui / mcp / sessions / usage / leaderboard)
  lean_baseline.py  no-LLM baseline runner (prover lean-baseline)
  synth_lean.py     Lean-proved corpus JSONL writer (prover synth-lean)
benchmark/          fixed theorem set + runner + import_standard.py + merge_reports.py
tests/              pytest suite
leaderboard.json    optional local history created by prover leaderboard --run
```

## Roadmap

- [x] 108-problem graded benchmark (benchmark/problems.json)
- [x] Better error-context extraction (surrounding source, not just line:col)
- [x] Per-problem Lean file isolation (parallel runs)
- [x] Proof trace logging + cost tracking
- [x] Goal-state feedback via Lean LSP (`getInteractiveGoals`)
- [x] MCP server wrapper (`prover mcp`)
- [x] Local leaderboard with task and search settings
- [x] TUI: custom prove, session replay, parallel workers, Errors panel
- [x] Clipboard (tau port: pyperclip + OSC-52 fallback, selection-aware)
- [x] Slash commands + completions (tau pattern, 36 built-ins) + ctrl+k palette
- [x] Session resume + branching (`/branch <session> [turn]`, model branch summaries)
- [x] File drops into the prompt bar (paths quoted/URI-decoded, tau port)
- [x] Session export (`/export`, JSONL + self-contained HTML transcript)
- [x] Project trust gating (`.prover` protected resources, modal + env policy)
- [x] Prompt templates (`/prompts` picker, slash expansion, project override)
- [x] History compaction (failed-attempts summary) + token-based auto-compaction
- [x] Themes + terminal-title chrome + OSC 9/99 completion notification (tau pattern)
- [x] Queued prompts while running (ctrl+e to edit), /new /compact /name (tau pattern)
- [x] Session token + cost dashboard (`/usage`, per-session and across all)
- [x] `/reload` resource change summary (problems/themes/prompts before→after)
- [x] Thinking levels, structured failure log, `--output` renderers, `prover usage` CLI (tau port)
- [x] Separate historical results and datasets on the [free benchmark page](https://lean-prover.org/benchmarks/)
- [x] Best-of-N search (`--n-attempts`, temperature ramp, first-proof-wins)
- [x] Local Mathlib lemma retrieval (`PROVER_RETRIEVE=1`, ~150k-signature keyword index)
- [x] Per-difficulty model/temperature/step routing (`PROVER_MODEL_<TIER>` table)
- [x] Autoformalization (`prover formalize`, NL → compilable Lean, retry on diagnostics)
- [x] Lemma-bank planning (`PROVER_LEMMA_PLAN=1`, proven-helpers-first)
- [x] Synthetic data + expert-iteration corpus (`prover synth-data`)
- [x] MiniF2F benchmark import + type-check (`benchmark/import_standard.py`)
- [x] LSP `runTactic` primitive (RPC present on Lean ≥ v4.22; available on our pinned v4.33.0)
- [x] Full-file dynamic mode (`--full-file`: model writes whole files; statement enforced) + adaptive step budget (`--adaptive`)

## Interpreting results

The [benchmark guide](docs/GUIDE.md#6-benchmarks) describes local reports.
Use `--offline --no-model` to run with local Lean alone. When the checker cannot
run, an incomplete report preserves the reason. Do not turn it into a solver
score. A saved summary cannot establish a new proof. Replay the exact source
against its independent specification under the pinned environment.

On MiniF2F test, the project reported 83/244 on September 4 and later
126/244 without a model. The earlier account describes four workers and
4,916 tokens. Individual proof files and replay receipts are unavailable
here. The December 23 automation recording of 108/108 uses a development set.
None of those figures measures the current build. The earlier September report
of OpenCode Zen access and a zero-cost demonstration does not establish current
endpoint availability or pricing.

Live toolchain acceptance, Lean's `runTactic` RPC and real provider workflows
need fresh tests. Training data export and training a policy are separate
operations. No policy training or publication is implied by these examples.

## Model profiles (`/models` in the TUI)

The TUI manages named model profiles via `/models` (Enter = select active,
`a` add, `e` edit, `d` delete), persisted to `~/.prover/models.json`. Each
profile binds a model name to an optional endpoint and overrides:

```json
{
  "active": "Qwen/Qwen3.8-27B",
  "profiles": [
    {
      "name": "Qwen/Qwen3.8-27B",
      "label": "Qwen 27B",
      "base_url": "http://localhost:8000/v1",
      "api_key": "",
      "context_window": 262144,
      "cost_in": null,
      "cost_out": null
    }
  ]
}
```

- Empty `base_url`/`api_key` fall back to `OPENAI_BASE_URL`/`OPENAI_API_KEY`;
  empty cost fields fall back to the pricing table in `agent/llm.py`.
- `context_window`/`cost_in`/`cost_out` override the auto-compaction budget
  and cost dashboard for that model.
- Resolution: `PROVER_MODEL` env > stored `active` > `gpt-4o`. Env always
  wins, so headless/CI runs are unaffected by TUI-configured profiles.

## TUI keyboard shortcuts

| Key | Action |
|---|---|
| `j` / `k` | Navigate problem list down/up |
| `space` | Queue selected problem for proof |
| `0` / `G` | Jump to top/bottom of list |
| `/` | Focus search bar |
| `Escape` | Blur search, return to prompt |
| `m` / `Ctrl+O` | Open model profiles manager |
| `p` | Prove selected |
| `c` | Prove custom theorem |
| `r` | Run remaining problems |
| `s` | Stop current run |
| `v` | Browse sessions |
| `l` | Leaderboard |
| `w` | Set workers |
| `q` | Quit |

## Resizable panes

Drag the bar between the problem list and the side panels with the mouse to
resize the problem pane (left drag); double-click the bar to reset it to the
default width. The width persists in `~/.prover/tui.json` across runs.

## Live cost meter

The status bar shows real-time token usage and estimated cost during proofs:
`proved X · failed Y · cost≈$0.0123`. Reset with `/new`.

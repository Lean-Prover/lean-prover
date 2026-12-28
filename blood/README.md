# Lean Prover in Blood

Build a native Linux `prover` command for Lean 4. Blood handles the CLI, proof search and verification, model requests, project queue, edit review, benchmarks and agent protocols. Lean elaborates proofs using the existing [ProverTool.lean](../agent/leantools/ProverTool.lean). The core executable runs without Python. Opting in to existing Python extensions or running the generated training launcher requires Python.

The port lives alongside the [Python package](../README.md). Run `prover --help` for the command list and `prover COMMAND --help` for options. The last section describes differences between the two builds.

## Build and run

Use [Blood](https://github.com/anomalyco/blood) **0.0.25**, Clang 16 or later and GNU Make. The package pins the Blood version. These commands start at the root of the `lean-prover` repository.

```sh
make -C blood
export PATH="$PWD/blood/target:$PATH"
prover version
prover connect mcp --test --offline
prover capabilities --json
```

Use `blood/target/prover` explicitly to avoid changing which `prover` command your shell finds. To compile directly, change to `blood/` and run `mkdir -p target && blood build --release -o target/prover`. Set `BLOOD_CC` to the Clang executable if needed.

`make -C blood dist` writes two archives to `blood/target/`. The source archive contains the Blood package, resources, tests and a build guide. The platform archive contains the native executable, Lean helper, pinned project sources, frozen benchmark, evaluation sets, templates, training launcher and optional Python extension host. It excludes built Lake artifacts, local settings, sessions and generated datasets. Set `BLOOD_SDK` to the installed toolchain directory if your compiler launcher lives separately from its license files.

Unpack a trusted platform archive in a writable directory and run `bin/prover` inside it. To install directly from this checkout under a separate prefix, run

```sh
make -C blood install PREFIX="$HOME/.local/lean-prover-blood"
"$HOME/.local/lean-prover-blood/bin/prover" version
```

The default prefix is `$HOME/.local`. `DESTDIR` supports staged installs. The installer stores each release under `lib/lean-prover-blood/` and atomically switches its own `bin/prover` link. It preserves earlier releases and refuses to overwrite an unrelated command.

For distribution across Linux systems, build against the oldest glibc you intend to support. Use `BLOOD_CPU=generic make -B -C blood dist` to avoid relying on the builder's CPU features. Test the extracted executable on the destination system with `bin/prover connect mcp --offline --test`.

The binary discovers resources by walking up from its own path. When running a standalone copy or using `blood run`, set `PROVER_ROOT` to the absolute path of this repository or extracted bundle. The proof commands need Lean and Lake. HTTP model requests and online Loogle lookup use `curl`. Use curl 7.76 or newer for `--fail-with-body`.

## First proof in a small project

Install [elan](https://github.com/leanprover/elan) with the Lean version in [lean-toolchain](../lean/lean-toolchain). The demo uses only the standard library. The first three commands work before installing Lean.

```sh
prover init --demo
cd prover-demo
prover project Demo --plan
lake build
prover connect mcp --offline --check-file Ready.lean
prover project Demo --fill --workers 2 --offline --no-model
prover review --project prover-project.json --dependents
```

Expect warnings about the two unfinished proofs during the initial build. `--plan` prints dependencies without creating a checkpoint. `--fill` records proposed changes in `prover-project.json` and leaves the Lean files untouched. Review compares the original and proposed declarations in separate builds. With `--dependents` it also checks transitive importers from the most recent Lake build.

Read the diff first. To accept it in this demo, run

```sh
prover review --project prover-project.json --dependents --apply
lake build
prover check Demo/First.lean --against Spec/First.lean
prover check Demo/Second.lean --against Spec/Second.lean
prover steps Demo/First.lean
prover status --map progress.html
```

`status` counts theorems from compiled local modules. It lists stale or unbuilt files and ranks gaps by how many theorems depend on them. The optional HTML file lets you inspect dependencies in either direction and filter by declaration, file or status. Rerun `lake build` after source edits.

## Proofs and edits

For standalone theorems, prepare the pinned Mathlib workspace. From the repository root or the extracted bundle, run

```sh
prover init
(cd lean && lake exe cache get && lake build Prover ProverSupport)
prover doctor --json
prover ask --offline --no-model 'theorem add_zero_demo (n : Nat) : n + 0 = n'
prover bench --set core --limit 3 --no-model --report sample.json
```

`prover init --dir PATH` copies the pinned sources to a new directory. Build that copy and set `PROVER_LEAN_DIR` to its absolute path to use it. Saved files in other Lake projects use their own build environment.

| Command | Behavior |
| --- | --- |
| `prove STATEMENT` and `ask STATEMENT` | Run Lean tactics, try configured model repairs for unresolved goals, then verify. `ask` emits one JSON object to stdout. `prove --output json` emits a sequence of JSON events. |
| `check FILE...` | Check unfinished proofs, unexplained axioms and optional `--against SPEC` equivalence, including local definitions in statements. `replayed` is null when `leanchecker` is absent or `--no-replay` is set. |
| `disprove TARGET` | Search for a counterexample. A positive `--max-steps` also tries a proof of the negation when Lean can state it. |
| `fill TARGET` and `shorten TARGET` | **Write changes by default**. Use `--dry-run` to preview or `--output FILE` to write elsewhere. |
| `format FILE`, `rename FILE OLD NEW` | Preview checked formatting or a project rename using Lean's version 5 reference index. Apply a rename using the returned `--apply REVISION`. |
| `review PATCH` | Recheck a proposal against the current source. Write only with `--apply`. An input of `-` reads stdin. |
| `formalize PASSAGE` | Draft one theorem for review. `--review FILE` accepts an existing draft. `--save-project FILE --confirm HASH` requires the review digest. A compiled statement still needs human review and proof. |
| `steps TARGET` and `compare-search FILE` | Inspect goals and premises, compare tactic orderings or explore bounded search. |

A file target can be `File.lean`, `File.lean:LINE` or `File.lean:theorem`. For example, from the new demo before applying edits, run

```sh
prover fill Demo/First.lean --no-model --dry-run --json > first.json
prover review first.json
```

For verification commands, exit status 0 indicates success, 1 an unmet proof or check, and 2 a usage or execution error. A successful tool request can still report a failed proof. Inspect `result.ok` or `result.proved` inside the tool response.

### Proof search and verification

The CLI compiles the Lean helper under `.lake/prover` in the current project. It checks the cached object before reuse and rebuilds it when the helper, compiler or toolchain pin changes. Within a proof or fill, one Lean process can handle repeated scans and name queries. A change in imports starts a fresh helper. The CLI compiles and audits finished candidates separately and runs `leanchecker` when available and requested. Set `PROVER_LEAN_CACHE=0` to run the helper source directly or `PROVER_LEAN_SERVER=0` to start a new process for each request. `PROVER_LEMMA_CACHE=0` disables the separate cache of imported names.

The `find_lemmas` tool ranks imported declarations in Blood. It puts exact names first and uses BM25 to find related names and statements. For goal queries, it also considers hypotheses and citations from similar proofs. Results include the module and source lines when Lean supplies them. During proof search, the CLI considers earlier theorems in the same file and passes related proof examples to Lean separately.

Lean tests the tactics suggested by the search code, including local hypotheses, library lemmas, induction, cases, arithmetic identities, witnesses, finite sums and recurrences. A proposed tactic or a partial sketch can still fail. The model loop keeps compiler feedback across turns, drops duplicate suggestions and can use a fresh strategy on later attempts. `PROVER_AUTOMATION=0` selects the `prover_finish` prepass. `PROVER_SEARCH=1` selects `prover_search` with optional `PROVER_SEARCH_DEPTH` values separated by commas and a `PROVER_SEARCH_BUDGET`. Use `--no-hammers` to skip the prepass.

These optional settings affect standalone proofs with a configured model.

| Setting | Effect |
| --- | --- |
| `PROVER_LEMMA_PLAN=1` | Request up to three helper lemmas, verify each accepted helper and check the final proof against the original theorem. Planning shares the proof budget. |
| `PROVER_RETRIEVE=1` | Retrieve matching Mathlib declarations from the local index and relevant examples from the proof corpus. |
| `PROVER_EMBED=1` | Try embedding-based ranking on compatible HTTP endpoints. This can send signatures and queries to the provider and incur additional charges. Set `PROVER_EMBED_MODEL` and `PROVER_EMBED_LIMIT` to choose a model and at most 5,000 entries. Constrained jobs use keyword retrieval. Evaluation holdouts skip retrieval. |

The local Mathlib index and embedding cache live in the Lean workspace's `tmp` directory. Blood and Python share version 2 of `tmp/lemma_index.json`. It stores an ASCII lookup key and preserves Unicode in the signature. When local sources are available, Blood can rebuild earlier Blood indexes and repair malformed JSON.

**By default eligible verified proofs are appended to `corpus/lean_proved.jsonl` beside the Lean workspace.** This file can contain your theorem statement and proof. Set `PROVER_CORPUS_GROW=0` to keep recording sessions without growing the corpus. `--no-record` and `PROVER_NO_SESSIONS=1` also disable automatic corpus additions. Resumed proofs and evaluation holdouts are excluded.

## Project queue

`prover project DIR|MANIFEST` accepts a Lean source tree, a JSON array of tasks, or an object containing `tasks`. Each task has a unique `id`, either a `path` relative to the workspace or a Lean `statement`, and optional `depends_on`. For the demo a manifest can contain

```json
[
  {"id":"first","path":"Demo/First.lean"},
  {"id":"second","path":"Demo/Second.lean","depends_on":["first"]}
]
```

- Use `--out FILE.json` for a separate checkpoint. `--resume` rechecks saved proof text and invalidates changed inputs and upstream revisions. Blood and Python use the same task revision format. A paused queue preserves eligible proof text under `unverified_cache` until it can be checked again. Evaluation tasks always run again.
- `--workers N` runs up to 16 independent tasks concurrently. `--fill --check-merged` stages verified upstream modules for importers and checks the combined result. This requires a current Lake build and kernel replay support.
- `--skip ID` cancels a task. `--control FILE` reads a JSON object such as `{"pause":false,"cancel":["second"]}` between batches. `--events FILE.jsonl` records task transitions. A pause saves progress for `--resume`.
- `--seconds` limits the queue between batches and model calls. `--timeout` bounds individual toolchain processes. Calls already in progress can finish after the queue limit.
- `--decompose` splits eligible conjunctions, then verifies a combined parent proof. `--export-traces FILE.jsonl` exports eligible verified training examples. Keep evaluation tasks marked `"split":"evaluation"`.

Single-file writes use atomic replacement. Multi-file application checks the original revisions and attempts rollback if a later write fails. Keep important projects under version control.

## Models and settings

Lean automation works without a provider. Use `--no-model` or `PROVER_NO_MODEL=1` to disable requests. `--offline` or `PROVER_OFFLINE=1` limits model endpoints to loopback and selects local lemma lookup. Elan and Lake can independently download toolchains or dependencies.

Select a route with `--model ID --provider NAME` or `PROVER_MODEL` and `PROVER_PROVIDER`. Otherwise the CLI reads the active profile in `models.json` and the user-level `provider` setting. A matching saved provider or model family can select a route. The fallback is `openai` when a model is selected. With no model or active profile, proofs use Lean automation. A request can send the full Lean source, diagnostics and `--context FILE` contents to the selected endpoint. Use `--use-model` explicitly when drafting project files or generating a model-enabled client configuration.

| Provider | Environment prefix | Default origin |
| --- | --- | --- |
| `openai`, `responses` | `OPENAI` | `https://api.openai.com` |
| `anthropic` | `ANTHROPIC` | `https://api.anthropic.com` |
| `ollama` | `OLLAMA` | `http://127.0.0.1:11434` |
| `lmstudio` | `LMSTUDIO` | `http://127.0.0.1:1234` |
| `llama.cpp` | `LLAMA` | `http://127.0.0.1:8080` |
| `vllm` | `VLLM` | `http://127.0.0.1:8000` |
| `qwen-local` | `OPENAI` when a base URL is set | `http://127.0.0.1:8000` |
| `openrouter` | `OPENROUTER` | `https://openrouter.ai` |
| `particle` | `PARTICLE` | `https://api.particle.ai` |

Append `_BASE_URL` or `_API_KEY` to a prefix, for example `OPENAI_BASE_URL`. A bare origin gets `/v1`. A configured path can name the API base or a Chat Completions or Responses URL. Remote requests require HTTPS and a key. `prover local configure --url URL --key -` reads a llama.cpp key from stdin and saves it scoped to the configured endpoint. Use `local use --model ID` to select a local profile, `local doctor` to discover models, and `local reset` to remove the endpoint and its stored credential.

Saved providers in `~/.prover/providers.json` or `PROVER_PROVIDERS_PATH` override matching presets. For example, save this file and select `--provider lab --model example`. For a local server that needs no authentication, omit `env_key`.

```json
{"providers":[{"name":"lab","kind":"openai_compatible","base_url":"http://127.0.0.1:8080/v1","env_key":"LAB_API_KEY"}]}
```

The HTTP formats are `openai_compatible`, `openai_responses` and `anthropic`. Provider entries can include `headers`, `env_key` and `api_key`. Use a trusted user configuration directory and prefer environment variables over secrets stored in files. The CLI accepts a key on stdin with `prover login openai --key -` and saves it for that exact endpoint in `provider-keys.json` with mode 0600. Configuration and environment keys take precedence over this saved key. Neither the CLI flags nor the provider listing contain the key.

### Client sign-in and updates

- `login openai-codex` uses the installed [Codex CLI](https://developers.openai.com/codex/auth/). Select `--provider openai-codex`.
- `login anthropic` uses [Claude Console login](https://code.claude.com/docs/en/cli-reference) with the [third-party integration rules](https://code.claude.com/docs/en/legal-and-compliance). Select `--provider claude-cli` for this route. The `anthropic` HTTP route uses a separate API key.
- `login github-copilot` uses the installed [GitHub Copilot CLI](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-command-reference). Select `--provider github-copilot`.

Pass `--model ID` with the provider. Each installed client manages its own credentials. The Blood client adapter runs prompts from a scratch directory with tool use restricted. It refuses requests that require an enforceable output cap. Offline mode blocks client sign-in and inference.

For a **native update**, pass an unpacked platform archive to `prover update --offline --from DIR --check`. The CLI verifies the files listed in `BLOOD-RELEASE` and prints the SHA-256 of the manifest. To install a trusted release, use `prover update --offline --from DIR --install --prefix PATH --sha256 DIGEST`. The digest must come from a trusted source. It identifies the manifest inside the archive. `--version PIN` can also require a specific version.

Without `--from`, `prover update` checks the **Python package** release on PyPI using a one-day cache. `--check` refreshes the cache. It never runs a Python package manager: `--install` requires `--from DIR`.

`providers` lists routes locally. `providers --models NAME` queries one provider. `doctor --route PROVIDER MODEL` accepts repeated routes. **Only add `--live` if you accept potential model charges.** Live checks exercise discovery, completion, streaming and an inert tool call. `--repair` additionally checks a fixed proof before and after repair.

- `prove` and `ask` support `--max-steps`, `--n-attempts`, `--adaptive`, `--full-file`, hints and repeated context paths. `--models A,B` runs up to 16 models on the selected provider after a shared automation pass. The first verified proof wins. Workers finish in-flight requests and aggregate usage.
- Numeric defaults such as `max_steps`, `max_tokens`, `context_window` and benchmark `workers` come from command flags, then `PROVER_...` variables, workspace `.prover/settings.json`, user `~/.prover/settings.json`, repository-safe `.prover.json` and built-in defaults. `PROVER_CONFIG_DIR` overrides the user settings directory. Committed `.prover.json` can only set `max_steps`, `context_window`, `workers` and `quiet`. A project cannot choose a provider or a permission mode.
- Queue limits include `--max-model-calls`, `--token-budget` and `--cost-budget-usd`. Metered model jobs run serially. Estimates use `cost_in` and `cost_out` in USD per million tokens from a matching profile in `models.json` or the repository price table. Cache reads and cache creation are counted when usage is available. A cost cap blocks calls with unknown rates. `--reserve-input` reserves an estimate for prompt bytes. These estimates guide scheduling. Provider billing can differ.
- HTTP completions can retry transient connection failures, throttling and selected server errors up to four times within the original deadline. Authorization errors, exhausted credit and truncated replies end that request. Explicit model, token, cost or time budgets disable automatic retries for proof jobs. `PROVER_LLM_TIMEOUT` and `PROVER_LSP_TIMEOUT` limit model and language-server requests respectively.
- Use `PROVER_CREDENTIALS_PATH`, `PROVER_PROJECT_CONFIG` and `PROVER_PROMPTS_DIR` to select a credentials file, project defaults file and user prompt directory.

## Interactive sessions and clients

Run `prover` or `prover tui` in a terminal. Use `j` and `k` to move, `/` to filter, Enter to inspect, `p` or Space to queue a proof, and `c` to write a custom theorem. Press `r` to run the visible pending problems or `s` to stop. Current checks and requests may finish. Drag the divider to resize the problem list. Press `y` to send the selected statement to the terminal clipboard using OSC 52. Use `?` for keys and `q` to quit.

Press `:` to enter a command such as `/help` or `/run 4`. Tab completes commands and the arrow keys recall history. Scripts, pipes, limited terminals and `prover tui --line` use the line interface. In line mode, Enter runs the selected problem and `/stop` interrupts a batch between groups.

- `m` or Ctrl-O opens the model picker. Use `a` to add, `e` to edit, `d` to delete and Enter to select. `/model ID@PROVIDER` switches the current route. `/models add ID@PROVIDER` saves a profile and `/models use ID` selects one. `/models edit ID {"label":"Research","context_window":8192}` updates settings. `/model off` disables model use. `--no-model` at launch prevents enabling models from this terminal.
- `/theme` lists available palettes. Choose `prover-dark`, `prover-light`, `high-contrast`, `plain` or a custom JSON theme under `~/.prover/themes` or `PROVER_THEMES_DIR`. Custom palettes use the Python theme fields with `#RRGGBB` colors. `NO_COLOR=1` disables color. `PROVER_TERMINAL_TITLE=0` disables title updates and `PROVER_NOTIFICATION` accepts `auto`, `bell` or `off`.
- `/resume ID` replays a transcript without invoking a model. `/branch ID [STEP]` and `/fork [STEP]` recheck the selected tactic in the current project. With a step number and a model, an unresolved branch can send the earlier session, including later attempts, for a summary before continuing. Set `PROVER_BRANCH_SUMMARY=0` to send only the selected history and avoid that additional call. `/name TITLE` saves a title in the shared session index.
- `/permissions list`, `/permissions remember allow|deny TOOL [PATTERN]`, `/permissions revoke ID` and `/permissions mode ask|auto|yolo` manage the user permission store. `PROVER_PERMISSION_MODE` overrides the saved mode.
- `/prompts` lists Markdown templates. `/prompts NAME` sets the proof hint. `/skills` and `/contexts` list discovered files.
- `tui --extensions PATH` loads a trusted Python file or directory. Repeat the flag to load more. **Extensions run arbitrary Python code with your account’s filesystem permissions.** Use `/extensions`, `/tool NAME JSON` or `/reload`. The included sample registers `/hello`.

```sh
prover tui --offline --no-model --extensions data/examples/extensions/hello_tool.py
```

Use `chat` for interactive model sessions or `code TASK --json` for one bounded task. In interactive chat, `/diff` displays a Lean proposal and `/apply HASH` confirms it after another check. Noninteractive clients can pass a proposal to `review`.

HTTP chat uses structured tool calls with Chat Completions, Responses or Anthropic Messages. The CLI validates a batch of up to 16 calls before dispatch and keeps tool call IDs paired with their results. `--text-tools` selects JSON-in-text mode, which is also used for installed model clients. Chat can include the trusted project's `AGENTS.md` and `.prover.md` when readable. It omits private reasoning blocks from saved messages sent to providers. `--images` opts into sending PNG, JPEG, GIF and WebP images up to 2 MiB each from file reads and history to compatible HTTP models.

Chat also supports the Python CLI’s four coding tools. These can read project text, change files and run commands. Tool results go back to your selected model.

- `read` accepts a line offset and returns up to 2,000 lines or 50 KiB of text. The file tools reject symlinks, paths outside the project and private configuration paths.
- `edit` requires each replacement to match exactly once. A batch of edits succeeds or fails together. `write` can create a new file. Both accept a `base_sha256` from `read` to detect changes. **These tools write directly without checking Lean proofs.** Use `check` to verify a finished file.
- By default, edits and shell commands require one-time approval in a terminal. Review the complete request before entering the displayed confirmation. An unattended request needs a matching allow rule or, for file changes, `auto` or `yolo` permission mode.
- The `bash` tool uses `/bin/sh` in the project directory. It can run commands with your account’s permissions. A stored shell grant with a pattern applies only to that exact command. A blank pattern grants every command. The default timeout is 120 seconds. Offline mode limits provider requests and leaves the network access of approved subprocesses unchanged.

`sessions` lists saved proofs. `sessions ID`, `usage all` and `export ID --format html -o proof.html` read them. Usage and benchmark totals include an estimated cost when every model call has a recorded price. Proof transcripts live under `~/.prover/sessions` unless `PROVER_SESSIONS_DIR` is set. `--no-record` and `PROVER_NO_SESSIONS=1` disable recording. Python and Blood share chat transcripts under `~/.prover/chats`. Use `--continue` to resume the latest chat in this project or `--session-id NAME` for a specific one. Close the previous session before opening it in another terminal. Session files and checkpoints can contain source code.

When a proof step ends with a model error, the CLI appends a diagnostic to `~/.prover/logs/agent-calls.jsonl`. Set `PROVER_LOGS_DIR` to change the directory. The default follows `PROVER_CONFIG_DIR`. Each entry includes the model, project path, problem and run IDs, step number, timestamp and a short error summary with the HTTP status when available. It omits the prompt, theorem, request headers and provider response body. As in Python, these diagnostics are separate from session recording and can be written with `--no-record`. A logging failure leaves the original proof error intact.

Run a single tool, list the supported schemas, or test an editor connection with

```sh
prover call problems '{"difficulty":"easy"}' --offline
prover capabilities --json
prover connect mcp --test --offline
prover connect acp --test --offline
prover connect vscode --workspace .
```

`connect` prints configuration to stdout. It can also export OpenAI, Responses and Anthropic tool definitions. MCP and native RPC use newline-delimited JSON over stdio. ACP offers editor proof sessions. Use `--workspace DIR` to select the root for file arguments.

MCP accepts frames up to 4 MiB and batches of 1 to 128 messages. Up to four workers handle independent tool calls, with space for 16 queued frames. Match replies by request ID because they can arrive out of order. A full queue returns error `-32000`. With one scheduler thread the server processes requests serially.

Set `params._meta.progressToken` on `tools/call` to receive `notifications/progress`, including updates from nested workflow steps. Send `notifications/cancelled` with `params.requestId` to cancel a pending standalone call. The server distinguishes numeric and string IDs. Cancellation suppresses the pending reply and stops work at the next cancellation check. An external process already running may finish.

- Model access in `call`, `rpc`, `mcp` and `codemode` needs an explicit route flag or `--use-model`. For `prove_theorem`, use `"use_model":true` in a request or enable the default with `--use-model`. A request can opt out with `"use_model":false`. For `fill_gaps` an explicit `"use_model":true` is always required. The `formalize` tool inherently requires a model. `--no-model` disables model use. `loogle_search` sends the query online unless offline mode is set. Its offline fallback reads an existing `tmp/lemma_index.json` in the selected Lean workspace.
- `capabilities --json` displays the public schema. Live MCP and RPC listings narrow the schema to the configured model and session access. Direct `call`, `rpc` and `mcp` requests for `fill_gaps` preview changes by default. `"write":true` also requires tool permission, project trust and a matching revision. Supply `base_sha256` from a preview to pin the exact input. Nested workflows and Code Mode cannot write.
- `inspect_position` starts `lake env lean --server` for one document, checks diagnostics, and requests goals, hover, definition, references, completion, actions, symbols, a term goal or a rename preview. Input positions are one-based. Specify `"encoding":"utf16"` to count UTF-16 units. Results use zero-based LSP positions.
- The `refactor` tool supports simple, named declarations. It can normalize, merge, extract, factor a typed `have`, turn a proof into an exercise, repair a single failing tactic, or preview a rename. An exercise intentionally leaves a gap. Refactoring can reject ambiguous syntax. Inspect proposals before applying them.
- `codemode` interprets a bounded expression language with assignments, tool calls, indexing, conditionals and list comprehensions. It has no shell or general-purpose Python runtime. The `workflow` tool supports up to 16 steps and references such as `{"$ref":"0.problems.0.statement"}`. The broker rejects nested workflows and builds.
- `inbox` and `reply` work with the local, file-based question queue. They do not send messages to external services.

### Trust and HTTP

**Use trusted Lean sources and projects.** Lean and Lake execute code. By default the CLI runs them directly. Set `PROVER_SANDBOX=strict` on a Linux host with working Bubblewrap and user namespaces to isolate them without network access. This mode mounts the project read-only except for `.lake`, exposes the selected toolchain and helper, and gives subprocesses a private `/tmp`. Keep the configured executable search path trusted. Agent permissions come from `permissions.json` in the user configuration directory. Builds and challenge comparisons require authorization.

`serve` binds to `127.0.0.1` on port 8765 by default. It requires strict isolation, a dedicated Lake project and a secret `PROVER_SERVICE_TOKEN` of 32 to 256 printable non-space ASCII characters. Supply a randomly generated token through your environment. Inspect the settings before listening with `prover serve --workspace DIR --check`. Use `--allow-tool` repeatedly to restrict the default list of `check_file`, `proof_steps`, `diagnostics` and `find_lemmas`. HTTP requests need Bearer authentication.

The service exposes `/mcp`, `/v1/tools` and `/v1/jobs`. Jobs are in memory. Cancelling a running job discards its result. A toolchain subprocess already running can continue until completion or timeout. The service requires at least two scheduler workers.

## Evaluation and training data

- `bench` runs JSON problems with `--parallel N`, `--start N`, `--report FILE` and compact `--results FILE`. Per-tier overrides include `PROVER_MODEL_HARD`, `PROVER_TEMP_HARD` and `PROVER_STEPS_HARD`. Replace `HARD` with the uppercase difficulty. The core benchmark checks its pinned TOML revisions. `bench --validate` audits successful proofs again against their original statements. The baseline always audits proofs. `leaderboard` keeps different problem hashes, toolchains and solver versions separate.
- `lean-baseline` measures Lean automation, `prover_finish` or `prover_search`. `search` explores model completions, `synth-data` solves seed statements, and `rl-data` produces Lean-scored rollouts.
- `synth-lean` imports a trusted baseline report or runs the 42 bundled templates with `--templates`. `datagen` filters evaluation statements from the corpus and baseline reports. `finetune --prepare` produces chat data and a launcher. `finetune --fidelity` asks Lean to replay the supplied tactics. Launching the optional LoRA training script separately requires its Python and GPU dependencies.
- `tactic-ranker` trains and queries a small local arithmetic model. `verify-function` translates a limited integer-expression subset into Lean and checks an equality contract. It never executes the Python source. Its result concerns the translation, with no claim about arbitrary Python programs.

### Benchmark utilities

`prover bench --help` lists the seven utilities ported from `benchmark/*.py`. Commands that produce datasets default to a `benchmark/` directory under the current directory. The examples choose explicit output paths.

```sh
prover bench gen-problems work/problems.json
prover bench export-toml work/problems.json work/problems --set sample
prover bench --problems work/problems.json --set sample --limit 2 --offline --no-model
prover bench make-report work/problems.json work/report.json
prover bench merge-reports work/retry.json work/report.json
```

- `gen-problems` rebuilds the initial 100 entries from the frozen manifests. It preserves extra problem IDs in the destination. On the repository's `benchmark/problems.json` this retains all 108 entries. `export-toml` writes one file per problem. For a legacy entry missing its revision, the exporter recovers a revised pin only if the bundled statement and difficulty match.
- `make-report` recovers the latest saved sessions for the selected problems. It requires recording during the run and leaves an existing report intact if it finds no completed results. `merge-reports` needs a separate retry report. It replaces previously failed rows with successful retries and updates totals in the main report. These commands summarize recorded results. Use `bench --validate` to check proofs with Lean.

For local upstream checkouts, use

```sh
prover bench import-standard minif2f --src ./miniF2F-lean4 --split valid --dest work/valid.json
prover bench import-standard putnam --src ./PutnamBench --dest work/putnam.json
prover bench import-standard formalqual --src ./FormalQualBench --dest work/qual.json
```

`--limit N` selects the first N sorted files. Add `--verify --lean-dir DIR` to type-check each statement against Mathlib and compare its meaning under the original and imported namespaces. Verification may execute Lean code from the checkout. Use trusted sources. It tries explicit names for ambiguous references and records `compiles` and `error` on every row, including failures. `--parallel` accepts one to three workers.

`prover bench holdout PROJECT [--pin FILE] [--seconds N]` checks a built, pinned Git checkout. The default pin is the bundled Batteries example. It verifies the revision, toolchain and file digest, reconstructs the selected gaps without copying the proofs, checks the import list and requires complete kernel replay. It runs with no model, retrieval or corpus updates. Exit codes are 0 for verified, 1 for unresolved and 2 for setup or isolation failure.

`prover bench mine-corpus --modules Mathlib.Data.Nat.Basic --lean-dir DIR --binary FILE --out DIRECTORY` uses a matching local `lean_extract` and Elan toolchain. Set `PROVER_LEAN_EXTRACT` to select a default executable. Choose a clean output directory. `--append-corpus` imports eligible rows from every JSONL file there into `corpus/lean_proved.jsonl` beside the Lean project and skips duplicate IDs.

## Blood SDK

Import the `prover` package to run tools inside a Blood program. The SDK uses the same dispatcher, permission rules, workspace checks and JSON responses as `prover call`. A successful call means the tool ran. For proof success check `result.proved`.

```blood
namespace consumer

pub fn main() -> u8 needs { prover.Runtime } {
    let client = prover.Client { offline: true }
    let answer = client.call("problems")
    std.sys.Stdio.write_out("${answer.encode()}\n") ?? ()
    0
}
```

For a local dependency, place a copy of `blood/` beside your `consumer/` package. Move `toolchain: "0.0.25"` from the copy's `package.blood` to the parent `workspace.blood` with `members: ["consumer", "blood"]`. Add the following dependency to `consumer/package.blood`.

```blood
deps: [Dep {
    name: "prover"
    source: .Path { path: "../blood" }
    caps: [.Clock, .Env, .Fs, .Net, .Process, .Scheduler, .Stdio, .Tty]
}]
```

Set `PROVER_ROOT` to the absolute path of the repository or extracted archive so the program can find its data. The source archive includes `blood/tests/sdk_consumer.blood.in` and `blood/tests/sdk_test.py` for a complete program and a reproducible workspace build.

- `Client.capabilities()` lists all 22 tools. `Client.definitions(dialect)` exports `openai`, `responses` or `anthropic` function definitions. Neither reads credentials.
- `client.call(name, arguments)` accepts a JSON object. `client.prove(statement, settings)`, `client.check(path, against)` and `client.fill(path, settings)` provide shortcuts. The second argument is optional. For a long-running proof, pass a fresh `prover.CallProgress.new()` as the fourth argument after the request ID. Use `usage()` and `cancel()` from another worker. Cancellation is cooperative and the current Lean or model operation may finish first.
- `Client` defaults to the current workspace with models, recording and direct edits disabled. Set `workspace` to restrict paths to another directory. Set `model` and optionally `provider` to select a route, `record: true` to save proof sessions and `writes: true` to permit direct fill requests. A write also needs `"write": true`, project trust and permission. Include the preview's `base_sha256` to reject a changed file.
- `prover.Snapshot.open(path)` reads a workspace Lean file. Use `branch(source)` to try a revision in memory. `diagnostics()`, `review()` and `inspect(line, column)` accept that revision. Positions start at one. `with_edit(response)` previews a single-file rename or code action and rejects stale revisions, overlapping ranges and split UTF-16 surrogate pairs. It never runs action commands.
- Use `let session = view.session()?` and `defer session.close()` for repeated `session.inspect(view, line, column)` queries across branches. The handle reuses a private Lean language server and advances the document version when the text changes. Changes to the local build or toolchain restart the server. Call `session.invalidate()` after rebuilding external dependencies.

## Scope and tests

The compatibility test compares the 48 top-level command names, 273 long options, four short aliases, 39 terminal command names, 22 tool schemas and 10 HTTP presets with this checkout’s Python implementation. It checks option parsing and rejection of missing or unexpected values. It also compares the four problem tiers, 42 deterministic training examples, 100 generated problems, TOML export, report recovery, retry merging and 1,206 import cases reconstructed from the five bundled dataset files. For 31 name and goal queries, it checks exact matches, result order and source locations against the Python SQLite index.

The port covers the CLI, agent protocols and public tool and snapshot SDK. Existing Python callers of `agent.*` still need the Python library. Shell grants with a pattern require the exact command. Model clients own their sign-ins. The native terminal layout, some proof heuristics and result details differ from Python. The Blood CLI keeps the axiom audit enabled, including when `PROVER_SKIP_AXIOM_AUDIT` is set. A match in the compatibility tests establishes the interfaces and cases listed above. Proof results also depend on the selected Lean toolchain, project and model.

Run these targets from the repository root.

| Command | Coverage |
| --- | --- |
| `make -C blood check` | Type checking, lint and release unit tests, including simulated HTTP transport |
| `make -C blood test` | Also builds the executable, runs Python standard-library process fixtures and performs a native MCP handshake |
| `make -C blood sdk-test` | Builds a separate Blood package and tests the public SDK, tool results, writes, cancellation, snapshot edits and language server reuse. |
| `make -C blood client-test` | Runs the existing TypeScript stdio client against the native binary. Build `clients/typescript` first with Node 20 or newer and `npm ci && npm run build`. |
| `make -C blood compat-test` | Compares commands, flags, tool schemas, providers, benchmarks and exports with the installed Python CLI and repository scripts. Set `PROVER_PYTHON_CLI` to the original executable and `PROVER_REFERENCE_PYTHON` to an interpreter with the reference package's dependencies if needed. |
| `make -C blood mathlib-test` | Compares complete index rows, cache reuse in both directions and keyword rankings for all 108 benchmark statements. Requires the Python checkout and a local `lean/.lake/packages/mathlib/Mathlib` source tree. Set `PROVER_LEAN_DIR` to use a different Lake project. The test creates temporary caches and uses controlled Lean and model replies. |
| `make -C blood verify-19` | Runs 19 complete offline verification passes on one release, including the SDK consumer. Requires the original CLI and built TypeScript client. Saves the results and release hashes in `target/verification.json` and `target/verification.md`. |
| `make -C blood lean-test` | Runs the demo against the pinned Lean, Lake and `leanchecker`. Tests consecutive helper replies, one-shot and persistent fills, review and verification. |
| `make -C blood live-test` | Runs real curl requests against a temporary HTTP server on loopback for all three chat formats. No external endpoint or credentials are needed. |
| `make -C blood dist` | Builds a relocatable Linux bundle and standalone source archive and tests the bundled CLI without a provider. |
| `make -C blood install PREFIX=DIR` | Builds, verifies and installs a versioned native release. |

The offline runs exercise the actual native executable, pseudo-terminal input, file revisions, permissions and agent clients. Controlled Lean and provider responses test the process arguments, protocols and error handling. Run `lean-test` and `live-test` separately on a host with the toolchain and loopback sockets to check those integrations.

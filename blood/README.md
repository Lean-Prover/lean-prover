# Lean Prover in Blood

Build a native `prover` command for Lean 4. Blood handles the CLI, proof search and verification, model requests, project queue, edit review, benchmarks and agent protocols. Lean elaborates proofs using [ProverTool.lean](../agent/leantools/ProverTool.lean). The core executable runs without Python. Opting in to existing Python extensions or running the generated training launcher requires Python.

This is an unsigned developer preview. Local use needs no Cloud account. The port lives alongside the [Python package](../README.md). Run `prover --help` for the command list and `prover COMMAND --help` for options. The last section describes differences between the two builds.

## Build and run

Use [Blood](https://github.com/anomalyco/blood) **0.0.25**, Clang 16 or later and GNU Make. The package pins the Blood version. These commands start at the root of the `lean-prover-cli` repository.

```sh
make -C blood
export PATH="$PWD/blood/target:$PATH"
prover version
prover connect mcp --test --offline
prover capabilities --json
```

To try the native app without installing, run `blood/target/prover`. For a permanent install with `~/.local/bin` on your PATH, run `make -C blood install` and then type `prover`. For the current shell only, run `export PATH="$PWD/blood/target:$PATH"` from the repository root. To compile directly, change to `blood/` and run `mkdir -p target && blood build --release -o target/prover`. Set `BLOOD_CC` to the Clang executable if needed.

`make -C blood dist` writes two archives to `blood/target/`. The source archive contains the Blood package, resources, tests and a build guide. The platform archive contains the native executable, Lean helper, pinned project sources, frozen benchmark, evaluation sets, templates, training launcher and optional Python extension host. It excludes built Lake artifacts, local settings, sessions and generated datasets. Set `BLOOD_SDK` to the installed toolchain directory if your compiler launcher lives separately from its license files.

Unpack a trusted platform archive in a writable directory and run `bin/prover` inside it. To install directly from this checkout under a separate prefix, run

```sh
make -C blood install PREFIX="$HOME/.local/lean-prover-blood"
"$HOME/.local/lean-prover-blood/bin/prover" version
```

The default prefix is `$HOME/.local`. `DESTDIR` supports staged installs. The installer stores each release under `lib/lean-prover-blood/` and atomically switches its own `bin/prover` link. It preserves earlier releases and refuses to overwrite an unrelated command.

For distribution across Linux systems, build against the oldest glibc you intend to support. Use `BLOOD_CPU=generic make -B -C blood dist` to avoid relying on the builder's CPU features. Test the extracted executable on the destination system with `bin/prover connect mcp --offline --test`.

The binary discovers resources by walking up from its own path. When running a standalone copy or using `blood run`, set `PROVER_ROOT` to the absolute path of this repository or extracted bundle. The proof commands need Lean and Lake. HTTP model requests and online Loogle lookup use `curl`. Use curl 7.76 or newer for `--fail-with-body`.

## First proof without Mathlib

On Linux x86-64 or ARM64, install curl, GNU tar, coreutils and zstd. The Apple silicon build targets macOS 15 or newer and uses the system curl, shasum and tar. With the native CLI on PATH, run the following commands.

```sh
prover setup --install-lean --local
prover
```

Press **F3**, then **Enter** to try the example. A new terminal session with Prover's private Lean installation and no selected project or Mathlib build uses the standard library. You can choose it explicitly with `prover --stdlib`. Standalone scripts can run this example without a model or account.

```sh
prover ask 'theorem add_zero_demo (n : Nat) : n + 0 = n' --stdlib --offline --no-model --no-record
```

* `prover setup` runs six local checker tests. It makes no downloads or model requests.
* `--install-lean` downloads the matching [official Lean 4.33.0 archive](https://github.com/leanprover/lean4/releases/expanded_assets/v4.33.0). It checks the pinned SHA-256 before extraction, requires separate nonempty `lean`, `lake` and `leanchecker` executables plus `lib/lean/Init.olean` and `lib/lean/Std.olean`, and installs under `${PROVER_CONFIG_DIR:-$HOME/.prover}/toolchains`. Only matching pins use this copy. It leaves shell settings and Elan defaults unchanged. To install from a file, use `prover setup --offline --install-lean --archive /path/to/lean-4.33.0-linux.tar.zst` on Linux x86-64. The other archive names are `lean-4.33.0-linux_aarch64.tar.zst` and `lean-4.33.0-darwin_aarch64.zip`.
* A private installation must match the platform, pin and archive marker. The marker records which archive was selected. It cannot authenticate later edits. A changed runtime during a check invalidates the result. If Lake selects another compiler, check your environment and retry.
* `--local` checks for models on loopback after Lean passes. It sends no keys or custom headers. If exactly one model is listed, it tests a fixed example. Zero or several choices leave the model test **skipped**. The local checker can still pass and exit 0. Look at `proof.verified` in `--json` to require a model proof. Local servers may have their own upstream connections.
* To require a particular model to pass, use `--offline --live` for loopback. A hosted test requires `--live` and may incur charges. `PROVER_NO_MODEL=1` disables model use. Use `prover providers detect` to see available local model IDs.

```sh
prover setup --offline --live --provider ollama --model "$MODEL" --save-certificate proof.json
prover setup --live --provider openai --model "$MODEL" --max-steps 2 --json
prover setup --live --provider anthropic --model "$MODEL" --max-steps 2 --json
```

Use a configured provider name, `responses` for OpenAI Responses, or a server with an OpenAI-compatible base URL. Configure keys through the provider settings or provider environment variables. The test uses a fixed theorem about `2 + 1 = 3` in a private Lake project. Lean must reject `exact True.intro` before the first completion. The model sees the exercise and diagnostic. It can return only `rfl`, `simp`, `decide` or `omega`. The default is three replies, at most ten, with at most 512 output tokens requested per reply. Passing requires the original statement, axiom audit, kernel replay and matching proof record. No workspace files or chat history are sent.

Use `--stdlib` with `prove`, `ask`, `check`, the terminal, or `call prove_theorem` and `call validate_proof`. It builds a private project using the selected pin. A file check reads the file exactly as supplied. For a project with local imports or Mathlib, omit the flag and prepare the corresponding Lake build. Only check code and imports you trust.

## Test the local checker

For the model diagnostic `doctor --live --repair` see [provider checks](../docs/PROVIDERS.md#test-a-server-you-operate). It can incur charges. Its result applies only to the fixed `probe_repair` theorem.

Run this before a model-backed proof to test the installed Lean toolchain and the current replay profile. It makes zero model calls.

```sh
blood/target/prover doctor --verify --offline
blood/target/prover doctor --verify --offline --json --timeout 60
```

The probe reads the selected project's `lean-toolchain` pin, runs the checks in a private temporary Lake project and removes it on return. It uses only the standard library. An [Elan proxy](https://lean-lang.org/doc/reference/latest/Build-Tools-and-Distribution/Managing-Toolchains-with-Elan/) is invoked with `elan run` and no install flag. Install the pin separately. A passing probe leaves the project's build and Mathlib imports to be tested by your own proof. `--timeout` applies to each toolchain process. Run provider checks separately with `doctor` or `doctor --live`.

| Case | Required result |
| --- | --- |
| Valid proof of `True` | Verified against the reference with kernel replay and bound evidence. |
| Valid proof of a different statement | Rejected for changing the statement. |
| `sorry` | Rejected for a gap. |
| Fresh axiom | Rejected for the axiom. |
| `exact Nat.zero` at goal `True` | Rejected for an elaboration error. |
| Valid proof with replay disabled | Unverified, even when elaboration and the declaration audit succeed. |

The JSON includes `status`, `ok`, `toolchain`, `profile`, `version`, `model_calls`, the completed `cases` and a diagnostic `reason`. Only `passed` exits with status 0. A blocked or failed test exits 1 and stops at the first problem. For isolated replay, use a trusted prebuilt project and `check FILE --against SPEC --isolated`.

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

To cap an individual proof search across model steps, retries and attempts, supply `--max-model-calls`. With a token or cost budget, Prover measures reported usage between calls and limits requested output to the estimated balance. `--reserve-input` reserves one token per prompt byte plus framing overhead before requesting output. Billing depends on the provider. A missing price blocks a cost-limited request, and missing usage stops further token- or cost-limited calls. Metered `--models A,B` runs each model in turn against one remaining budget. Without a budget, the models still run concurrently.

```sh
prover ask 'theorem demo (n : Nat) : n + 0 = n' --stdlib --offline --no-hammers \
  --provider ollama --model "$MODEL" --max-model-calls 3 --token-budget 8000 --reserve-input
```

Inspect `verified`, `model_calls`, `tokens`, `cost_usd` and `budget_stop` in the result. To recheck a certificate, run `prover check Proof.lean --stdlib --against Spec.lean --expect-certificate proof.json` using separately reviewed files that match the recorded bytes.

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
| `check FILE...` | Audit the compiled module. Use `--against SPEC` for a proof verdict tied to a reviewed reference. |
| `disprove TARGET` | Search for a counterexample. A positive `--max-steps` also tries a proof of the negation when Lean can state it. |
| `fill TARGET` and `shorten TARGET` | **Write verified changes by default**. Use `--dry-run` for a preview or `--output FILE` to write elsewhere. A partial preview with remaining gaps cannot be applied as a verified file. |
| `format FILE`, `rename FILE OLD NEW` | Preview checked formatting or a project rename using Lean's version 5 reference index. Apply a rename using the returned `--apply REVISION`. |
| `review PATCH` | Recheck a proposal against the current source. Write only with `--apply`. An input of `-` reads stdin. |
| `formalize PASSAGE` | Draft one theorem for review. `--review FILE` accepts an existing draft. `--save-project FILE --confirm HASH` requires the review digest. A compiled statement still needs human review and proof. |
| `steps TARGET` and `compare-search FILE` | Inspect goals and premises, compare tactic orderings or explore bounded search. |

A file target can be `File.lean`, `File.lean:LINE` or `File.lean:theorem`. For example, from the new demo before applying edits, run

```sh
prover fill Demo/First.lean --no-model --dry-run --json > first.json
prover review first.json
```

For verification commands, exit status 0 indicates success, 1 an unmet proof or check, and 2 a usage or execution error. A successful tool request or diagnostic check can still leave a proof unverified. Use `verified` for acceptance.

### What counts as a proof

Start with a reviewed reference file. Keep its imports, declarations and definitions intact. The reference may contain a proof placeholder. Check the proposed file separately in the same trusted project.

```sh
prover check Candidate.lean --against Reference.lean --json
prover check Candidate.lean --against Reference.lean --save-certificate proof.json
prover check Candidate.lean --against Reference.lean --expect-certificate proof.json
prover check Candidate.lean --against Reference.lean --proof-report > report.json
```

The last command emits the shared `lean-prover-report/v1` format for a single candidate and a separate trusted specification. This format requires replay. Keep using `--json` for the original native response. Check the exit status first, since a setup or usage error can interrupt the command before it produces JSON. The [schema](../agent/proofkit/verification-report.schema.json) describes the envelope. A saved report is historical evidence. Recheck the file against your own specification whenever it, its dependencies or the environment change.

| Verdict | Meaning |
| --- | --- |
| `verified` | The elaborated declarations match the reference, the axiom audit passed and every required checker accepted the exact candidate. |
| `rejected` | Lean reported a compilation error, a declaration changed, a gap or disallowed axiom remained, or a checker rejected the solution. |
| `unverified` | Evidence is incomplete. Examples include a missing reference, a partial preview, a timeout and an unavailable or disabled checker. |

The default policy permits `propext`, `Classical.choice`, `Quot.sound` and axioms explicitly declared in the reviewed specification. `sorryAx` is always disallowed for a verified result. The report lists both the allowed and observed axioms. A theorem proved under an approved assumption still depends on that assumption.

- `check` with no reference is a diagnostic. A clean audit and replay can exit 0 with `ok=true` and `verified=false`. A bare `check --no-replay` can also exit 0 for a clean diagnostic. A reference check with replay disabled fails.
- Set `PROVER_SPEC_SHA256` to the SHA-256 of a separately reviewed reference and pass `--against`. A pin without a reference is an error on `check`. The project scheduler handles its own fixed snapshots under `scope=file_snapshot`. They do not authorize theorem records.
- The native `certificate.targets` array lists all written reference declarations. `theorem_targets` contains only the named reference theorems. The full `theorems` audit can also include lemmas introduced in a solution. With definitions or imports alone a successful comparison returns `scope=declarations`, `ok=true` and `verified=false`. Use `--json` for this evidence. Both `--proof-report` and `--save-certificate` require a reference theorem.
- `ask` and `prove` use the original theorem as the reference and accept `--save-certificate FILE`. Inspect `check.verdict`, `check.reason`, `check.checkers` and `check.certificate`. The `check` command returns these fields directly. In MCP use `check_file` with `against`, or `validate_proof` with both `statement` and `lean_code`.
- A saved `lean-prover-proof/v1` record contains the full source and reference, package revisions and the `lean-prover/v1` certificate. It is created only after verification, in a new file with mode 0600. Keep it private. The record is unsigned unless you supply `--sign-key`. The current certificate identity includes scope and theorem names. Preserve earlier records with their original tooling. Recheck both original inputs and issue a separate new record when upgrading. `--expect-certificate` compiles the supplied local files afresh and compares evidence. The command never executes source embedded in the record. Reproduce the original project, toolchain, helper and policy. Paths, durations and the per-run `.olean` digest are excluded from the stable identity.

### Authenticate a proof record

```sh
prover check --generate-signing-key reviewer.key
prover check Candidate.lean --against Reference.lean --save-certificate signed.json --sign-key reviewer.key
prover check --signature-only --expect-certificate signed.json --verify-key reviewer.key.pub --json
prover check Candidate.lean --against Reference.lean --expect-certificate signed.json --verify-key reviewer.key.pub
```

Share the public key over a trusted channel. Keep `reviewer.key` private and outside the checked project. Blood uses its standard Ed25519 implementation to authenticate the entire canonical record. A signature-only check can report `authenticated=true` with `verified=false`. It establishes who signed the record for a trusted key. Run the last command to check the files with Lean. The CLI refuses to load a signed record for replay without the trusted public key.

### Checker selection

A proposed counterexample is separate from a proof of the requested theorem. For the supported monomorphic case the engine checks the original statement, compares its negation with a separate reference, audits the negative proof and requires replay. Inspect `false` in a private result or `refutation` in compact exports. A refutation has `outcome=refuted` and `proved=false`. Failure to prove a statement never establishes its negation.

Every profile requires `leanchecker` beside the Lean executable chosen by Lake. The [replay check](../docs/ECOSYSTEM.md#trusted-statement-and-result) requires a clean exit and a single report for `ProverTarget`. If lookup fails or the report is missing, inspect `checkers` and rerun with the pinned tools. `PROVER_COMPARATOR` selects any additional checks. An unavailable required checker leaves the result unverified.

| Setting | Required checks |
| --- | --- |
| `off` (default) | Elaborated declaration comparison, axiom audit and Lean kernel replay |
| `required` | Also export the reviewed and candidate modules separately and check both with Lake Comparator |
| `lean4lean` | Also require a successful independent `lean4lean --import` result through Comparator |

The repository keeps Lean and Mathlib at 4.33.0. [Lean 4.33.1](https://lean-lang.org/doc/reference/latest/releases/v4.33.1/) contains kernel fixes. Test upgrades with matching dependencies. [Lean 4.35](https://lean-lang.org/doc/reference/latest/releases/v4.35.0/) added [Lake Comparator](https://github.com/leanprover/lean4/blob/v4.35.0/src/lake/Lake/CLI/Check.lean). Use a compatible, built workspace with `lake` and `leanexport` beside Lean. The independent profile also expects `lean4lean` there. These profiles do not select a Rust kernel.

The integrated comparison reads exports from modules that the prover has already compiled. Compilation and project setup execute code. Use trusted projects and sources. For untrusted submissions, follow Lean's [isolated proof validation guidance](https://lean-lang.org/doc/reference/latest/ValidatingProofs/) before elaboration.

### Isolated checks on Linux

```sh
prover check Candidate.lean --against Reference.lean --isolated --json
```

This path requires [Bubblewrap](https://manpages.debian.org/trixie/bubblewrap/bwrap.1.en.html), available user and network namespaces, and a dedicated prebuilt Lake project with Comparator. The stricter `lean4lean` profile is retained if selected. The toolchain, project setup, build products and dependencies remain trusted. Keep secrets outside mounted directories. Compiler invocations have private staging and temporary directories. Replay sees read-only inputs. The command requires a reference and replay, and fails closed if the isolation requirements are unavailable. Test it in the actual target environment before accepting third-party submissions.

### Proof search and verification

The CLI compiles the Lean helper under `.lake/prover` in the current project. It checks the cached object before reuse and rebuilds it when the helper, compiler or toolchain pin changes. Within a proof or fill, one Lean process can handle repeated scans and name queries. A change in imports starts a fresh helper. The CLI compiles and audits finished candidates separately and requires `leanchecker` for a verified verdict. Set `PROVER_LEAN_CACHE=0` to run the helper source directly or `PROVER_LEAN_SERVER=0` to start a new process for each request. `PROVER_LEMMA_CACHE=0` disables the separate cache of imported names.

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

Select a route with `--model ID --provider NAME` or `PROVER_MODEL` and `PROVER_PROVIDER`. Otherwise a saved task rule takes precedence over the active profile and the user-level `provider` fallback. A matching saved provider or model family can select a route. The fallback is `openai` when a model is selected. With no model or active profile, proofs use Lean automation. A request can send the full Lean source, diagnostics and `--context FILE` contents to the selected endpoint. Use `--use-model` explicitly when drafting project files or generating a model-enabled client configuration.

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

### Choose models by task

```sh
prover providers status --json
prover providers detect --offline
prover providers setup --offline
prover providers test desk --model local-model --offline
prover providers route desk --task proof --model local-model
prover providers route anthropic --task chat --model MODEL_ID
prover providers routes
prover providers unroute chat
```

`status` reads local settings. `detect` requests model lists from up to 16 distinct loopback endpoints without credentials or prompts. `setup` lets you choose a server, discover or enter a model and confirm whether to test and save it. `test` checks the model list. Add `--live --model ID` for a single short, potentially billable completion. Explicit model or provider settings override task rules. Valid tasks are `proof`, `chat`, `fill`, `formalize`, `bench` and `project`. Rules in `routes.json` bind the provider and endpoint. A changed URL requires a fresh selection. Project model use still requires `--use-model`. `--no-model` and `--offline` continue to apply.

### Connect a local or hosted provider

For a running local server, start with the built-in name or save a custom endpoint. Replace `local-model` with an ID served on that machine. The discovery command is optional.

```sh
prover providers --models ollama --offline
prover providers add desk --url http://127.0.0.1:9000/v1 --offline
prover providers --models desk --offline
prover providers use desk --model local-model --offline
prover ask 'theorem demo : True' --offline --no-record
```

Use any loopback server implementing a supported API. [Ollama](https://docs.ollama.com/api/openai-compatibility) and [LM Studio](https://lmstudio.ai/docs/developer/openai-compat) document their supported operations. A server with a different native protocol needs a compatible endpoint. Remote endpoints require HTTPS and a key. `--offline` permits only `localhost`, `127.0.0.1` and `[::1]`.

| `--kind` | API | Key header |
| --- | --- | --- |
| `openai` (default) | [Chat Completions](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create) | `Authorization: Bearer` |
| `responses` | OpenAI Responses | `Authorization: Bearer` |
| `anthropic` | [Anthropic Messages](https://platform.claude.com/docs/en/api/messages/create) | `x-api-key` |

Append `_BASE_URL` or `_API_KEY` to a preset prefix, for example `OPENAI_BASE_URL`. A bare origin gets `/v1`. A full URL ending in `/chat/completions`, `/responses` or `/messages` selects that format automatically. A configured route is saved in user settings. `--model` on `providers add` also saves and selects the model. For a one-off choice use `--model ID --provider NAME` on a proof or chat command.

```sh
prover providers add lab --url https://gateway.example/v1 --kind openai --env-key LAB_API_KEY
prover providers add messages --url https://gateway.example/v1/messages --env-key MESSAGES_API_KEY
prover providers key anthropic
prover providers use anthropic --model MODEL_ID
```

Use `providers key NAME` for a hidden prompt, or pipe a key into `providers add NAME --url URL --key -` or `login NAME --key -`. `--env-key` takes an environment variable name. Loopback servers may omit authentication. Keys saved for a route are scoped to its endpoint and API format. Configure a distinct name for a different endpoint. Public provider listings omit key values and URL paths.

The file backend is the default. For a Linux desktop with an unlocked Secret Service, use `prover providers key NAME --key-store keyring` or set `PROVER_KEY_STORE=keyring`. The keyring backend uses [secret-tool](https://manpages.debian.org/trixie/libsecret-tools/secret-tool.1.en.html) and writes only a scoped reference to the configuration file. Missing keyring support produces an error. `prover providers forget NAME` removes the saved credential. Environment variables remain unchanged.

For the llama.cpp preset, `local configure --url URL --key -` reads a key from stdin. Use `local use --model ID` to save a profile, `local doctor` to discover models and `local reset` to remove the endpoint and stored credential.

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

## Review a Lean file

Open a folder with `prover ./my-project` or `prover --cwd ./my-project`. Prover uses that directory for file selection, chat sessions and relative paths. The calling shell stays in its original directory. A command name takes priority over a directory of the same name, so use `prover ./check` to open a folder named `check`.

To try the file viewer without a model or a working Lean installation, start in a directory without a `prover-demo` folder and run

```sh
prover init --demo
prover prover-demo/Demo/First.lean --against prover-demo/Spec/First.lean
```

The example starts with a placeholder. Opening the preview does not run Lean, send code to a model or change either file. In the workspace, Ctrl-X then O or `/open` opens the file picker. Use `/open PATH` for a specific file, including paths with spaces. The picker lists up to 500 sources from up to 2,048 directories and skips generated directories. The viewer accepts UTF-8 Lean files up to 256 KiB each.

| Key | File preview |
| --- | --- |
| A | Choose a reference in this workspace. |
| Tab | Switch between the source and reference. |
| D | Compare changes. V switches between split and unified views in a wide terminal. |
| R | Reload both files after editing them elsewhere. |
| Enter | Check the whole file locally or show Lean setup instructions. |
| V | Revisit the evidence for this check. |
| Esc | Return to the previous view, keeping the original draft. |

The two command-line paths resolve from the directory where you ran `prover`. The file's enclosing Lake project becomes the workspace, or its parent directory if it has no project. Keep the reference in that workspace. Only run checks in trusted projects because Lake and Lean can execute code. The checker refuses changes to either file since preview. Reload to inspect new contents. A file audit without a reference or an approved specification digest cannot certify statement equivalence.

To save a verified result, close the preview and run `/certificate proof.json`. In scripts, use `prover check FILE --against SPEC --json`. See [Lean installation](https://lean-lang.org/install/) and [toolchain management](https://lean-lang.org/doc/reference/latest/Build-Tools-and-Distribution/Managing-Toolchains-with-Elan/) for the local setup.

## Interactive sessions and clients

Type `prover` in an interactive terminal. The workspace opens immediately. Run `prover --help` for workspace options and commands. The Blood implementation draws on [OpenCode's home screen](https://github.com/anomalyco/opencode/blob/7fafc0befcd85966bf280547ee321973e98f679a/packages/tui/src/routes/home.tsx), [command palette](https://github.com/anomalyco/opencode/blob/7fafc0befcd85966bf280547ee321973e98f679a/packages/tui/src/component/command-palette.tsx) and [keybindings](https://opencode.ai/docs/keybinds/). It uses the native prover and its proof queue. No OpenCode installation is required.

```sh
prover
prover --offline
prover --offline --no-model --no-record
prover --browse
prover --mode check --prompt 'theorem demo : True := by trivial'
prover --continue
```

**First run.** Press F3 to load an editable example, F4 to choose a provider or F1 to search the shortcuts. Ctrl-X shows a menu of shortcuts for five seconds. You can click the mode tabs, commands and provider actions. The prompt, dialogs and composer adapt to the terminal size. A wider window also makes room for the conversation sidebar.

If you see a line prompt, run `prover --screen` in a terminal that supports cursor movement. This also works when `TERM=dumb` is set. Pipes require the line interface. Use `NO_COLOR=1` for monochrome or `/theme` to preview colors.

The prompt has three modes. Press Tab or Shift-Tab to cycle and Enter to submit. `--prompt` only fills the draft. Avoid putting private input in process arguments. `--continue` or `-c` opens the most recently updated proof or terminal chat, and `--session-id ID` or `-s ID` selects one. Use `--model ID` or `-m ID` to select a model. Opening a saved result does not recheck it. Use `/fork` or Check for a fresh run.

| Mode | Input | Result |
| --- | --- | --- |
| Prove | `∀ n : Nat, n + 0 = n` or a theorem declaration | Search for a proof of the goal. Only a successful evidence check increases the verified count. |
| Chat | A question for the selected model | Text-only conversation. Replies remain unverified. No automatic file access, tool execution or proof acceptance. |
| Check | `theorem demo : True := by trivial` | Check a single pasted declaration against its statement with Lean, with model calls disabled. |

F4 or `/connect` opens providers. Press `d` for anonymous local detection or `a` to add a server. Enter a name and URL, choose the API format with the arrows, then review and save. Ctrl-B moves back one step in the form. Use `s` for hidden key entry or `S` for the desktop keyring. The key dialog shows the provider, origin and storage location. Enter saves, Ctrl-U clears the field and Esc cancels. Keep secrets out of chat and slash commands.

Press Enter on a provider to request models, `/` to filter, or `i` to enter a model ID manually. Use `t` on a provider to test discovery. On a model, `t` offers a single short completion only after confirmation. Enter selects the model. `--offline` restricts the picker to loopback. `--no-model` disables model use for this run.

| Keys or command | Action |
| --- | --- |
| F1, F3, F4 | Search shortcuts, prepare an example for the active mode, or open providers. |
| Ctrl-P, `/` | Search the command palette or complete a slash command. Use arrows, Tab or Enter. |
| Ctrl-X then O, `/open` | [Preview a whole file](#review-a-lean-file) privately. Your current draft stays in the editor. |
| Ctrl-X then M, `/models` | Search saved profiles, pick a model or turn the model off. `/profiles` opens profile management. |
| Ctrl-X then L, Ctrl-X then N | Choose a saved proof or chat, or start a new session. Ctrl-X then 1 through 9 selects a pinned or recent entry. |
| Ctrl-F inside Models or Sessions | Pin the highlighted entry at the top or unpin it. Ctrl-A in Models opens providers. |
| F2, Shift-F2 | Cycle forward or backward through saved models for this run. |
| Ctrl-X then F, Ctrl-X then G | Search the conversation or jump to a message. |
| Ctrl-X then S, `/status` | Inspect your local checker and session. Press `v` to run the six controls, or use `/verify`. |
| Ctrl-X then W, `/trace` | Follow a live proof, select an earlier step or try a tactic in a Check draft. |
| Ctrl-X then V, `/evidence` | Read the checker report. Use `/certificate FILE` to save an unsigned record of the latest verified run. |
| Ctrl-X then K, `/fork-chat` | Start a fork from the visible conversation or edit an earlier user message. |
| Ctrl-X then U, Ctrl-X then R | Stage a chat undo or redo. Also available as `/undo` and `/redo`. |
| `/parent`, `/child` | Switch to the parent chat or return to the most recent child in memory. |
| Ctrl-X then X, `/transcript` | Save or copy the visible conversation in Markdown or JSON. |
| Ctrl-X then Z, `/queue` | Review pending work and take a queued item back for editing. |
| Ctrl-X then B, Ctrl-B | Toggle the conversation sidebar on wide terminals, or switch to the problem browser. |
| Ctrl-X then Y, `/explain` | Ask the terminal to copy the last answer using OSC 52, or prepare a question containing it for review. |
| Ctrl-X then I, `/try GOAL` | Prepare a Check draft from your own goal and the tactic in the last chat answer. |
| Ctrl-X then D, `/diff` | Inspect a draft proof, the last proof change or a fill preview. Press `v` to toggle split and unified views at 86 columns or wider. Esc closes the viewer. |
| Ctrl-X then E, `/editor` | Edit the draft in `VISUAL` or `EDITOR`. Review it in the prompt before submitting. |
| Shift-arrows, mouse drag | Select draft text. Ctrl-C copies a selection using OSC 52. Esc clears the selection. |
| Ctrl-Z, Ctrl-Y | Undo and redo draft edits. This history excludes submitted messages, slash commands and hidden credentials. |
| Ctrl-J, Ctrl-W, Ctrl-U | Insert a newline, delete the previous word or clear the draft. Bracketed paste never submits. |
| Up, Down, Ctrl-R | Move between lines, recall earlier input or search prompt history. |
| Ctrl-L | Redraw the full screen. Otherwise typing only repaints changed lines. |
| `@`, `/files` | Insert a problem by name, even in the middle of a question like `Explain @identity`, or insert a readable Lean file. Review the text before pressing Enter. |
| Ctrl-P then Stash, `/stashes` | Keep a draft in memory or restore one during this run. |
| `/details` | Toggle individual event posts for upcoming proofs. Queued goals retain their chosen model. |
| `/theme`, `/thinking` | Preview a palette before saving, or choose a thinking level. Escape cancels the preview. |
| PgUp, PgDn, mouse wheel | Scroll the thread. End on an empty prompt jumps to the latest message. |
| Esc twice, `/stop` | Stop after the current check or request and discard pending work. |
| Ctrl-D, `/quit` | Exit and restore the terminal. Ctrl-C without a selection clears a nonempty draft first. |

In Prove and Check, type `\forall`, `\nat` or `\to` and press Tab to insert `∀`, `ℕ` or `→`. Pasting leaves abbreviations as typed. Ctrl-arrows move by word.

If Lake is missing, Enter in Prove or Check opens Status and keeps your draft. Esc returns to the editor. With models enabled, press `c` in Status to move the draft into Chat. Review it and choose a model before sending. This does not run a check.

Chat sends only the conversation's text and explicit draft content. A new endpoint requires a new chat. `--no-record` disables new chat and proof transcripts. Otherwise terminal chats live under `~/.prover/chats` and proof events under `~/.prover/sessions` by default. Keep these files private. `/clear` clears the visible thread. Use `/new` to reset model context.

To check a suggestion from Chat, ask the model for a Lean tactic block. Enter `/try ∀ n : Nat, n + 0 = n`, or type the goal and press Ctrl-X then I. Only the tactic is taken from the reply. A restated theorem in the reply cannot replace the target you supplied. Inspect the new draft with Ctrl-X then D and press Enter in Check mode for a fresh local check.

Set `VISUAL` or `EDITOR` to a trusted program that waits for editing to finish, for example `nvim` or `code --wait`. Arguments are separated by whitespace and passed directly without a shell. The editor receives a private temporary draft, which the prover removes on return. The editor may keep its own backups.

For live HTTP chat text use `prover --stream` or `/stream on`. Partial replies stay out of history until the endpoint finishes. The decoder handles [OpenAI streaming](https://developers.openai.com/api/docs/guides/streaming-responses), [Anthropic Messages streaming](https://platform.claude.com/docs/en/build-with-claude/streaming) and standard JSON responses. Use `/stream off` if your server rejects streaming. The prover does not automatically resend the request. The chat mode also supports configured provider clients with buffered output.

### Status, trace and evidence

The inspector follows the [OpenCode status dialog](https://github.com/anomalyco/opencode/blob/7fafc0befcd85966bf280547ee321973e98f679a/packages/tui/src/component/dialog-status.tsx) pattern. Use Tab, Shift-Tab, the number keys or a mouse click to change tabs. Esc closes the panel and preserves your draft.

- **Status** reads local settings and paths. Opening it starts no subprocess or provider request. Press `v` to [test the local checker](#test-the-local-checker) on the background worker and `x` to stop after the current case. The results never count as solved goals. `/doctor --verify` works in the composer and line interface. `/status DIR` still prints project status.
- **Trace** follows the selected proof. Use `[` and `]` to switch runs, arrows or `j` and `k` to pick a step, PgUp and PgDn for long output, and End to follow again. The TUI keeps up to 16 runs and the latest 96 steps per run. A slow terminal may skip intermediate updates. The final list is rebuilt from completed events and the checker report. The feed omits request prompts, credentials and hidden model reasoning.
- Press `t` on a complete candidate to try its tactic in Check. The original goal comes from your submission. Truncated steps and reopened transcripts cannot supply this draft. The prover stashes existing draft text. Review the proposed change with Ctrl-X then D before pressing Enter.
- **Evidence** shows the decision, statement match, axiom audit, checker results, diagnostics and available SHA-256 hashes. A saved session stays marked as unrechecked. A model reply, a trace step or a self-test result cannot certify a proof. `/certificate proof.json` requires the latest run to be selected and freshly verified against its own reference. The output is created privately without replacing an existing file. For signing and independent rechecking, see [proof records](#authenticate-a-proof-record).

### Chat branches and conversation exports

The [OpenCode fork picker](https://github.com/anomalyco/opencode/blob/7fafc0befcd85966bf280547ee321973e98f679a/packages/tui/src/routes/session/dialog-fork.tsx) inspired the search and draft flow. In Chat, use `/fork` to select a turn or `/fork full` to keep all visible turns. In Prove and Check, `/fork` still branches a proof. `/fork-chat 2` keeps the first pair and restores the second question as an editable draft. `/undo` hides the latest chat turn. `/redo` restores one turn at a time until the original chat is visible.

Only a successful new reply commits the branch. The child gets the selected text pairs and a new recording when enabled. A changed endpoint requires `/new`. The parent log stays intact. Proof history, verification counts and previous costs stay on the terminal. In `--no-record` mode, the current chat and its most recently visited relative can be switched in memory. `/name TITLE` labels the current chat in Chat mode. Saved labels live in local TUI preferences.

The [export options](https://github.com/anomalyco/opencode/blob/7fafc0befcd85966bf280547ee321973e98f679a/packages/tui/src/ui/dialog-export-options.tsx) work on messages retained in the visible conversation, including proof and chat posts. `/transcript notes.md` and `/transcript notes.json` create a new private file. They omit hidden turns, unsent drafts, raw checker records and provider configuration. Anything you deliberately paste into messages can appear in an export. Copying uses the terminal's OSC 52 clipboard support. The snapshot is for reading. Use `/export FILE` for a recorded proof session and `/certificate FILE` for a proof record.

### Problem browser and line mode

`Ctrl-B` toggles the catalog and restores the prompt draft. `prover --browse` and `--problems FILE` open the catalog directly. Use `j` and `k` to move, `/` to filter, Enter to inspect, Tab to open the selected goal for editing, `p` or Space to queue a proof, and `c` to write a custom theorem. Press `r` to run visible pending problems or `s` to stop. Drag the divider to resize the list. Press `y` to send the selected statement to the terminal clipboard using OSC 52. Use `?` for keys. If you opened the catalog from the composer, `q` or Esc returns to it after clearing any filter. When launched directly in the catalog, `q` quits.

Press `:` in the browser to enter a command such as `/help` or `/run 4`. Scripts, pipes, limited terminals and `prover --line` use the line interface. In line mode, Enter runs the selected problem and `/stop` interrupts a batch between groups.

- In the browser press `m` then `p` for API endpoints, `a` for an endpoint command, `s` for hidden key entry or `i` to enter a model ID.
- The line interface and the full-screen prompt accept `/providers add desk --url http://127.0.0.1:9000/v1`, `/providers key desk`, `/providers --models desk` and `/providers use desk --model local-model`. Keep key values out of commands. `/logout desk` removes a saved key.
- In the browser, `m` or Ctrl-O opens the model picker. Use `a` to add, `e` to edit, `d` to delete and Enter to select. `/model ID@PROVIDER` switches the current route. `/models add ID@PROVIDER` saves a profile and `/models use ID` selects one. `/models edit ID {"label":"Research","context_window":8192}` updates settings. `/model off` disables model use. `--no-model` at launch prevents enabling models from this terminal.
- `/theme` shows available palettes. Choose `graphite`, `prover-dark`, `prover-light`, `high-contrast`, `plain` or a custom JSON theme under `~/.prover/themes` or `PROVER_THEMES_DIR`. Custom palettes use the Python theme fields with `#RRGGBB` colors. `NO_COLOR=1` disables color. `PROVER_TERMINAL_TITLE=0` disables title updates and `PROVER_NOTIFICATION` accepts `auto`, `bell` or `off`.
- `/resume ID` replays a transcript without invoking a model. `/branch ID [STEP]` and `/fork [STEP]` recheck the selected tactic in the current project. With a step number and a model, an unresolved branch can send the earlier session, including later attempts, for a summary before continuing. Set `PROVER_BRANCH_SUMMARY=0` to send only the selected history and avoid that additional call. `/name TITLE` saves a title in the shared session index.
- `/permissions list`, `/permissions remember allow|deny TOOL [PATTERN]`, `/permissions revoke ID` and `/permissions mode ask|auto|yolo` manage the user permission store. `PROVER_PERMISSION_MODE` overrides the saved mode.
- `/prompts` lists Markdown templates. `/prompts NAME` sets the proof hint. `/skills` and `/contexts` list discovered files.
- `prover --extensions PATH` loads a trusted Python file or directory. Repeat the flag to load more. **Extensions run arbitrary Python code with your account’s filesystem permissions.** Use `/extensions`, `/tool NAME JSON` or `/reload`. The included sample registers `/hello`.

```sh
prover --offline --no-model --extensions data/examples/extensions/hello_tool.py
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

`connect` prints configuration to stdout. It can also export OpenAI, Responses and Anthropic tool definitions. MCP and native RPC use newline-delimited JSON over stdio. ACP offers editor proof sessions. Use `--workspace DIR` to select the root for file arguments. For a file check use `prover connect mcp --check-file Candidate.lean --against Reference.lean --offline`. Without `--against`, this smoke test uses a snapshot of the selected file and reports `scope=file_snapshot`.

MCP accepts frames up to 4 MiB and batches of 1 to 128 messages. Up to four workers handle independent tool calls, with space for 16 queued frames. Match replies by request ID because they can arrive out of order. A full queue returns error `-32000`. With one scheduler thread the server processes requests serially.

Set `params._meta.progressToken` on `tools/call` to receive `notifications/progress`, including updates from nested workflow steps. Send `notifications/cancelled` with `params.requestId` to cancel a pending standalone call. The server distinguishes numeric and string IDs. Cancellation suppresses the pending reply and stops work at the next cancellation check. An external process already running may finish.

- Launching `mcp`, `rpc` or `acp` without an explicit route or `--use-model` starts offline with no model, even in a configured interactive shell. `--no-model` and `PROVER_NO_MODEL=1` conflict with a model grant. Obtain the owner's approval for both the provider and the data first.
- For `prove_theorem`, `benchmark_score` and `fill_gaps` over MCP or RPC, a server grant only makes inference available. Set `"use_model":true` to request it for one call. Omission keeps those tools model-free. A one-shot `call prove_theorem --use-model` can opt in directly. `formalize` requires a model. ACP proof prompts use the session grant. Review the selected workspace before starting any of these servers.
- Set `PROVER_NO_SESSIONS=1` to turn off recording. Live MCP and RPC descriptions then omit the session effect. Check `tools/list` for runtime permissions. `loogle_search` can send queries online in network-enabled mode. Its offline fallback reads an existing `tmp/lemma_index.json` in the selected Lean workspace.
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

### Supplied-answer PutnamBench

`--set putnam` checks the bundled file digest and all 672 target signatures, including 346 targets with answer abbreviations. This evaluates proving a supplied answer. Inventory checks the translation without attempting a proof.

```sh
prover bench --set putnam --limit 0 --offline --no-model --json
prover bench --set putnam --parallel 1 --timeout 120 --max-steps 8 --n-attempts 1 \
  --validate --offline --no-record --no-model --report automation.json --results automation-public.json
```

For a local model comparison keep the same project, checker profile, tasks, timeouts, step and attempt limits. Use the same `--offline` setting for both runs. For a paid endpoint, review inference charges and explicitly opt into remote requests before running the full suite.

```sh
prover bench --set putnam --parallel 1 --timeout 120 --max-steps 8 --n-attempts 1 \
  --validate --offline --no-record --provider desk --model local-model \
  --report agent.json --results agent-public.json
```

- `score` counts only results bound to the approved theorem and current checker profile. `--validate` repeats the check for successes. Resume with `--start N` and the same full report. Both proofs and refutations need matching evidence and fresh replay to resume. A refutation has its own count and never increases the number solved.
- `replayed` counts final results with a successful kernel replay. `replay_coverage` divides this count by attempted problems. `unjudged` includes remaining tasks and counts failed execution or missing evidence once per task. `retries` counts additional solver passes. `unresolved` includes completed searches without a proof or refutation.
- Compare `wall_seconds`, `solver_seconds`, `model_calls`, `total_tokens`, `total_cost_usd` and `pricing_status`. Unknown prices remain null. PutnamBench preflight can return `status=blocked`, `score=null` and exit 2. Other datasets can return per-task errors and unjudged results. An incomplete zero score cannot measure solver performance. Only compare full runs with `complete=true`.
- Full reports can contain source, local paths and traces. Compact results include the statements, proofs and certificates. Inspect both before sharing.

```sh
prover bench compare automation.json agent.json --json
prover bench compare automation.json agent.json --validate --output comparison.json
```

Use the full reports in that order. The comparison checks the frozen targets, matching limits and per-task totals. Incomplete runs cannot be exported. The first command labels the evidence `recorded_only`. The second requires a fresh replay of each claimed success before creating the aggregate report. Review the model and provider names before sharing it. Neither command publishes anything.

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
- `make-report` recovers the latest saved sessions for the selected problems. It requires recording during the run and leaves an existing report intact if it finds no completed results. `merge-reports` needs a separate retry report. It replaces previously failed rows with successful retries and updates totals in the main report. These commands summarize recorded results. Native summaries with known targets require matching evidence and remain `recorded_only`. They do not execute proofs from logs. Use `bench --validate` to check proofs with Lean.

For local upstream checkouts, use

```sh
prover bench import-standard minif2f --src ./miniF2F-lean4 --split valid --dest work/valid.json
prover bench import-standard putnam --src ./PutnamBench --dest work/putnam.json
prover bench import-standard formalqual --src ./FormalQualBench --dest work/qual.json
```

`--limit N` selects the first N sorted files. Add `--verify --lean-dir DIR` to type-check each statement against Mathlib and compare its meaning under the original and imported namespaces. Verification may execute Lean code from the checkout. Use trusted sources. It tries explicit names for ambiguous references and records `compiles` and `error` on every row, including failures. `--parallel` accepts one to three workers.

For a trusted development set, choose **new** output paths to keep earlier reports intact.

```sh
prover lean-baseline --problems benchmark/problems.json --limit 2 --validate \
  --out work/baseline.json --results work/compact.json
prover lean-baseline --report-only work/baseline.json
```

The baseline runs without a model. `--report-only` reads saved claims without replay. `--resume` accepts the full local checkpoint with the same dataset bytes, executable, tactic, toolchain configuration and budgets. Old files without these identities remain readable. Choose a new path for new work. Use only trusted inputs and reports for execution and replay. Keep historical, development and held-out evidence separate. Compare uniform configurations with the same engine. A controlled model-on versus model-off experiment must name the one intended difference and disclose actual consumption. Never rank results obtained under different conditions together.

`prover bench holdout PROJECT [--pin FILE] [--seconds N]` checks a built, pinned Git checkout. The default pin is the bundled Batteries example. It verifies the revision, toolchain and file digest, reconstructs the selected gaps without copying the proofs, checks the import list and requires complete kernel replay. It runs with no model, retrieval or corpus updates. Exit codes are 0 for verified, 1 for unresolved and 2 for setup or isolation failure.

`prover bench mine-corpus --modules Mathlib.Data.Nat.Basic --lean-dir DIR --binary FILE --out DIRECTORY` uses a matching local `lean_extract` and Elan toolchain. Set `PROVER_LEAN_EXTRACT` to select a default executable. Choose a clean output directory. `--append-corpus` imports eligible rows from every JSONL file there into `corpus/lean_proved.jsonl` beside the Lean project and skips duplicate IDs.

## Blood SDK

Import the `prover` package to run tools inside a Blood program. The SDK uses the same dispatcher, permission rules, workspace checks and JSON responses as `prover call`. A successful call means the tool ran. For proof acceptance check `result.verified` and the associated checker report.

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
- `client.call(name, arguments)` accepts a JSON object. `client.prove(statement, settings)`, `client.check(path, against)`, `client.validate(statement, source)` and `client.fill(path, settings)` provide shortcuts. Pass both arguments to `validate`. The second argument is optional for the other shortcuts. For a long-running proof, pass a fresh `prover.CallProgress.new()` as the fourth argument after the request ID. Use `usage()` and `cancel()` from another worker. Cancellation is cooperative and the current Lean or model operation may finish first.
- `Client` defaults to the current workspace with models, recording and direct edits disabled. Set `workspace` to restrict paths to another directory. Set `model` and optionally `provider` to select a route, `record: true` to save proof sessions and `writes: true` to permit direct fill requests. A write also needs `"write": true`, project trust and permission. Include the preview's `base_sha256` to reject a changed file.
- `prover.Snapshot.open(path)` reads a workspace Lean file. Use `branch(source)` to try a revision in memory. `diagnostics()`, `review()` and `inspect(line, column)` accept that revision. Positions start at one. `with_edit(response)` previews a single-file rename or code action and rejects stale revisions, overlapping ranges and split UTF-16 surrogate pairs. It never runs action commands.
- Use `let session = view.session()?` and `defer session.close()` for repeated `session.inspect(view, line, column)` queries across branches. The handle reuses a private Lean language server and advances the document version when the text changes. Changes to the local build or toolchain restart the server. Call `session.invalidate()` after rebuilding external dependencies.

## Scope and tests

The compatibility test compares the 48 shared top-level command names, 273 long options, four short aliases, 39 terminal command names, 22 tool schemas and 10 HTTP presets with this checkout’s Python implementation. It separately checks the Blood-only `setup` command and its options. It checks option parsing and rejection of missing or unexpected values. It also compares the four problem tiers, 42 deterministic training examples, 100 generated problems, TOML export, report recovery, retry merging and 1,206 import cases reconstructed from the five bundled dataset files. For 31 name and goal queries, it checks exact matches, result order and source locations against the Python SQLite index.

The port covers the CLI, agent protocols and public tool and snapshot SDK. Existing Python callers of `agent.*` still need the Python library. Shell grants with a pattern require the exact command. Model clients own their sign-ins. The native terminal layout, some proof heuristics and result details differ from Python. The Blood CLI keeps the axiom audit enabled, including when `PROVER_SKIP_AXIOM_AUDIT` is set. A match in the compatibility tests establishes the interfaces and cases listed above. Proof results also depend on the selected Lean toolchain, project and model.

Run these targets from the repository root.

| Command | Coverage |
| --- | --- |
| `make -C blood check` | Type checking, lint and release unit tests, including simulated HTTP transport |
| `make -C blood verifier-test` | Runs a Blood process fixture covering missing or failed checkers, timeouts, altered objects, unsigned and signed certificates and strict comparator profiles. It simulates the toolchain protocol. |
| `make -C blood provider-test` | Exercises discovery, configuration, keyring access, model selection and all three HTTP formats with controlled processes. |
| `make -C blood tui-test` | Drives the composer, external editor, palette, browser, provider picker, hidden key entry and streamed chat in a pseudo-terminal using `script` from util-linux. |
| `make -C blood verifier-lean-test` | Uses the installed Lean toolchain and a temporary core-only project. Checks a real proof, its saved record, disabled replay, a changed target, a gap, a new axiom and a type error. Set `PROVER_LEAN_DIR` to select a different `lean-toolchain` file. |
| `make -C blood test` | Also builds the executable, runs Python standard-library process fixtures and performs a native MCP handshake |
| `make -C blood sdk-test` | Builds a separate Blood package and tests the public SDK, tool results, writes, cancellation, snapshot edits and language server reuse. |
| `make -C blood client-test` | Builds the TypeScript stdio client offline and runs it against the native binary. Requires Node 20 or newer and the locked dependencies in `clients/typescript`. |
| `make -C blood compat-test` | Compares commands, flags, tool schemas, providers, benchmarks and exports with the installed Python CLI and repository scripts. Set `PROVER_PYTHON_CLI` to the original executable and `PROVER_REFERENCE_PYTHON` to an interpreter with the reference package's dependencies if needed. |
| `make -C blood mathlib-test` | Compares complete index rows, cache reuse in both directions and keyword rankings for all 108 benchmark statements. Requires the Python checkout and a local `lean/.lake/packages/mathlib/Mathlib` source tree. Set `PROVER_LEAN_DIR` to use a different Lake project. The test creates temporary caches and uses controlled Lean and model replies. |
| `make -C blood verify-19` | Runs 19 complete offline verification passes on one release, including the SDK consumer. Requires the original CLI and installed TypeScript dependencies. The target builds the client and records its hash. Set `JOBS=N` to run up to 8 passes at once. A Blood driver serializes compiler invocations for the workspace while the process tests run in parallel. Saves the results and release hashes in `target/verification.json` and `target/verification.md`. |
| `make -C blood lean-test` | Runs the demo against the pinned Lean, Lake and `leanchecker`. Tests consecutive helper replies, one-shot and persistent fills, review and verification. |
| `make -C blood live-test` | Runs real curl requests against a temporary HTTP server on loopback for all three chat formats. No external endpoint or credentials are needed. |
| `make -C blood integration-test` | Requires Lean, Lake, leanchecker, curl and local sockets. Runs all six controls, rejects a scripted placeholder, checks a corrected reply in each HTTP format and rechecks saved certificates. No hosted calls. |
| `make -C blood dist` | Builds a relocatable Linux bundle and standalone source archive and tests the bundled CLI without a provider. |
| `make -C blood install PREFIX=DIR` | Builds, verifies and installs a versioned native release. |

The offline runs exercise the actual native executable, pseudo-terminal input, file revisions, permissions and agent clients. Controlled Lean and provider responses test the process arguments, protocols and error handling. Run `lean-test` and `live-test` separately on a host with the toolchain and loopback sockets to check those integrations.

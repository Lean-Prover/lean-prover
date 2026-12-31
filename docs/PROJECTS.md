# Human review of a proof project

For a proof-only change with two local Git commit IDs, see [self-hosted CI](SELF-HOSTED-CI.md). This workflow keeps the original checkout intact and requires separate approval for execution.

## Try the complete workflow

Install the CLI, its TUI extra and the matching Lean toolchain. The demo uses Lean's standard library. It creates a new folder without contacting a model. Lake may install the pinned Lean version if elan cannot find it locally.

```bash
prover init --demo
cd prover-demo
lake build
prover connect mcp --check-file Ready.lean --offline
prover project Demo --plan
prover project Demo --fill --workers 2 --offline --no-model \
  --control control.json --events events.jsonl
```

The initial build warns about two missing proofs. The project runner writes a private checkpoint called `prover-project.json`. A folder scan infers dependencies from ordinary unambiguous local imports and ignores hidden folders. The example's second file imports the first. Independent files can run in parallel. Use an explicit [manifest](AGENT-INTEGRATION.md#project-checkpoints) for custom source layouts or logical dependencies that differ from Lean imports.

Open `prover` in a second terminal at the project root. Enter `/project` or `/project path/to/checkpoint.json`. The queue refreshes automatically and prioritizes unfinished work with dependents. Enter opens a saved task, including goals, a candidate diff, evidence and the previous attempt when available. Treat saved records as unverified until rechecked. Press **r** to rebuild the selected batch or **d** to include its built dependents. The status line shows the current module. Close the verified diff and confirm or decline the proposed changes. Only confirmation writes the files.

For a shell-based review, run the following preview.

```bash
prover review --project prover-project.json --dependents
```

To accept the changes from the shell, run the following commands after reviewing the preview. If already approved in the TUI, skip the first line.

```bash
prover review --project prover-project.json --dependents --apply
lake build
prover connect mcp --check-file Demo/First.lean --against Spec/First.lean --offline
prover connect mcp --check-file Demo/Second.lean --against Spec/Second.lean --offline
```

For each named proof above, require `scope=against`, `verified`, `check.replayed` and the expected `check.theorem_targets`. A successful project task or an MCP snapshot alone covers only its selected file. In a dependent review, an import-only module can replay successfully with `check.scope=declarations` and `check.verified=false`. Count it as a checked module and leave it out of theorem totals. Command exit codes for `connect --check-file` are 0 for a passed check, 1 for a completed negative check and 2 for a client or tool error. Use the generated agent instructions in `AGENTS.md` to repeat the workflow from a coding client. Installing or enabling the server in each client remains under your control.

## Review boundaries

Use a trusted Lake project, toolchain and candidate. Lean can execute project code. Run `lake build` before starting. The batch must consist of file tasks in one project, each with a unique Lake module under the default build layout. Use the original sources as specifications. Standalone statements, external `against` files and mixed projects require separate review.

The reviewer disregards supplied verdicts and diffs. It obtains module dependencies from Lake, checks original declarations against proposed replacements and builds staged modules in dependency order under `.lake/prover`. Later modules import those new artifacts. By default only the selected files are rebuilt. With `--dependents` the reviewer also discovers and rechecks built importers, including indirect ones. No reviewed file is written when verification fails. The reviewer checks source hashes, local import sources, Lake configuration and the checkpoint again before applying. Explicit write denials are respected.

A write uses atomic replacement for each file, with a best-effort rollback on failure. This is not a crash-safe filesystem transaction. Keep a clean version-control baseline and avoid simultaneous edits. Run the full project build after applying, especially if other modules import the changed files.

## Checking dependents and repairs

The demo's `Demo.lean` imports `Demo.Second`, which imports `Demo.First`. With `--dependents`, checking a patch for `Demo/First.lean` also checks both importers. This catches a new declaration in the first module that conflicts with a name in the second. A successful JSON report lists all checked `files`, their replay results, and `dependent: true` for discovered files. Only modified proposal files are eligible for writing.

Discovery uses the project's existing `.olean` files and Lake's corresponding `.setup.json` metadata under the standard `.lake/build` layout. The graph covers the last local build. It excludes unbuilt files and consumers in other projects. Missing metadata, unbuilt selected files, ambiguous module names, or a newer configuration or unedited module can require a clean rebuild. Review also rechecks the build state before writing. Source files with separate specifications such as the demo's `Spec` folder can remain outside the build.

For a previously built file where a single tactic now fails, request a [repair](REFACTOR.md). For example, if the second line of the demo's first file now says `exact missing`, use the following commands.

```bash
prover call refactor '{"path":"Demo/First.lean","action":"repair","declaration":"leftSide","proof":"simp"}' --no-model --offline > repair.json
prover review repair.json --dependents --json
```

The reviewer recomputes a temporary specification from the saved theorem, replacing its broken proof body in scratch space. The candidate must preserve the theorem statement, pass the proof audit and compile with the affected importers. After inspecting the report, explicitly run `prover review repair.json --dependents --apply` to repeat verification and write. Rebuild with Lake before the next project review.

### What survives a resume

Retain the full private checkpoint and the original trusted inputs. The saved verdict has no authority. Each cached success needs a new check of the exact candidate against the current reference. Python keeps the checked evidence alongside the resumed proof. A tool response containing only `ok=true` leaves the task unresolved unless fresh search succeeds. A changed parent or dependency invalidates the downstream revision. A combined proof must pass as a whole, even when every component succeeded.

For a multi-file review, compare every base digest again before applying. A single-file atomic replacement cannot guarantee an all-files transaction after a crash. If a write is interrupted, preserve the working tree, compare the saved bases and current files, resolve each difference, rebuild the affected modules and run the checks again. Never restore a green status from the prior checkpoint alone.

## Pause, cancel and resume

With `--control control.json`, a missing control file means continue. Replace it atomically to pause scheduling or cancel particular task IDs.

```bash
printf '%s\n' '{"pause":true}' > control.tmp && mv control.tmp control.json
# To cancel one task instead, use its ID from --plan.
printf '%s\n' '{"cancel":["Second.lean"]}' > control.tmp && mv control.tmp control.json
```

A pause drains running tasks, saves the checkpoint and exits with status 1. Cancellation is cooperative. A running Lean subprocess can finish before the stop is observed. A cancelled task blocks its dependents. Clear the control file before resuming. The event log records local progress and appends on resume.

```bash
printf '%s\n' '{}' > control.tmp && mv control.tmp control.json
prover project Demo --fill --workers 2 --offline --no-model \
  --control control.json --events events.jsonl --resume
```

Reuse the same input and flags. Changed tasks and downstream dependencies become stale. Saved candidate text and standalone proofs have to pass Lean again. A second interruption preserves pending reusable text under `unverified_cache`. Each run reports its own usage. Unknown pricing remains null. Keep checkpoints, transcripts and events private.

File filling uses local automation by default. To authorize a separate model for unresolved gaps, select `--fill --use-model --provider NAME --model ID` and grant the corresponding permission. This can send file excerpts to the selected provider. The file mode limits model rounds per gap to the smaller of `--max-steps` and 100. Standalone statement tasks use the prover's configured model unless `--no-model` is set. See [provider selection](PROVIDERS.md).

## Shared model budgets

The project runner can limit model requests across all workers. The optional limits below apply to a single invocation, including standalone statements, helper lemma planning and file gaps. File gaps use a model only when explicitly enabled with `--fill --use-model`.

```bash
prover project tasks.json --plan --max-model-calls 6 --token-budget 20000
prover project tasks.json --workers 4 --max-model-calls 6 --token-budget 20000 \
  --cost-budget-usd 0.50 --reserve-input --events attempts.jsonl
```

The first command only displays the plan. The second can contact your selected provider and incur charges.

| Flag | Enforcement |
| --- | --- |
| `--max-model-calls N` | A hard limit of N generation attempts. Workers reserve a slot before dispatch. A timeout or failed attempt still consumes its slot. |
| `--token-budget N` | A limit on reported input and output tokens. Each request caps output to the remaining allowance. Input can push the total over the limit. Missing usage blocks subsequent calls. |
| `--cost-budget-usd AMOUNT` | A soft limit on estimated spend. An unpriced model is blocked before dispatch. Missing usage or an unavailable estimate stops subsequent requests. |
| `--reserve-input` | Requires a token or cost budget. Reserve one estimated input token per UTF-8 byte of the compact system and message JSON. Reduce the output ceiling before dispatch. If no output fits, skip the request. |

With reservations enabled, each metered task reports its `last_reservation` with `prompt_bytes`, `output_ceiling` and a possible `denied` reason. The cost estimate reserves the higher of the cached input rate and the ordinary input rate with a 25% cache-write premium. Model-specific wrappers and tokenizers can vary. Only reported usage counts toward the next turn. A manifest's `hint` reaches both statement proofs and file gap prompts.

All numeric limits accept zero. Lean can continue checking a final answer, revalidating cached work or solving tasks through automation. Under a token or cost limit, only one generation runs at a time, while Lean checks can still run in parallel. The last response can exceed the threshold. Actual invoices may differ because provider prices, caches and reported usage vary. Use a provider-side spending cap for a financial guarantee. With any model budget active, Prover disables automatic generation retries and falls back to keyword retrieval instead of requesting embeddings.

The checkpoint records `model_calls`, `total_tokens`, `total_cost_usd` and `pricing_status`. If `budget.token_usage_complete` is false, the token count includes only available data. Missing costs remain null. `budget.in_flight` counts outstanding attempts in a snapshot. `budget.exhausted` can be set even when the last allowed call proves the final theorem. When a task actually needs another call and is denied, inspect its `termination` and the run's first budget stop. Possible reasons are `model_call_budget`, `token_budget`, `cost_budget`, `unknown_price` and `unknown_usage`. A time limit reports `time_budget`.

A resume starts a fresh allowance. Review prior usage before choosing limits for the next invocation. See [model pricing and provider diagnostics](PROVIDERS.md).

## Split conjunctions and verify the combined proof

For a statement manifest, add `--decompose`. For example, put this in `tasks.json`.

```json
{"tasks":[{"id":"chain","split":"evaluation","statement":"theorem paired (n : Nat) : n + 0 = n ∧ 0 + n = n ∧ n = n"}]}
```

```bash
prover project tasks.json --decompose --plan
prover project tasks.json --decompose --workers 2 --no-model --offline --out paired.json
```

The planner creates `chain/part-1`, `chain/part-2` and `chain/part-3` under the same worker and model allowances. Each part inherits the original prerequisites. The parent assembles the tactic bodies and calls `validate_proof` on the original theorem. Failure to extract or check the combined proof blocks downstream tasks. This covers simple one-line theorem and lemma statements with explicit parenthesized binders and two to eight top-level conjuncts. More complex statements stay intact. Use the same flags on resume.

Evaluation tasks skip proof retrieval, corpus growth and saved proof reuse, even on resume. Their outcomes and configured limits appear under `evaluation`. The split applies to the built-in proof corpus and task runner. Imports, user hints, external tools and model pretraining still require independent checks for benchmark leakage.

## Check a proposed project before approval

```bash
prover project Demo --fill --workers 2 --check-merged --no-model --offline --out batch.json
prover review --project batch.json --dependents
```

Use one built Lake project with file tasks. The first command proposes changes, stages them together and rechecks compiled importers. It writes a checkpoint without applying source changes. Check `merged.ok` and the per-module replay reports in `merged.files`. A failed combined check returns a nonzero exit code and sets `complete` to false even when each task passed individually. Any later approval rechecks the batch.


For multiple files, workers use the last successful Lake build to augment the manifest dependencies. Run `lake build` first. Each verified producer exports its compiled module to a temporary directory. Downstream workers import the new proof, even if the compiled module on disk still uses `sorry`. Independent files can run concurrently. Prover removes the temporary directory after the workers finish and performs a separate combined check.

The checkpoint records each exported source's `module_source_sha256`. Consumers map module names to those hashes in `staged_imports`. A stale build, a conflict with the manifest order, missing replay, or a change during the run prevents a successful combined check. `--plan` shows the static dependencies without opening Lake. Execution resolves the effective dependencies before checking for reusable work.

## Reproduce the offline Batteries sample

From the prover repository, with the package installed and its pinned dependencies built, run the following command.

```bash
LEAN_NUM_THREADS=3 python benchmark/holdout.py lean/.lake/packages/batteries --seconds 600
```

The runner checks the pinned revision, toolchain and source digest. It copies the header and two theorem statements from `Batteries.Data.List.Count` to a fresh temporary module, replaces both proofs with gaps and excludes the rest of the file. It rejects any import of the original module. Evaluation disables model requests, proof retrieval, corpus writes and checkpoint reuse. Normal imported library lemmas and Lean automation remain available. The local checkout and its build artifacts must be trusted.

Exit 0 means both gaps were filled and replayed. Exit 1 means a valid attempt remained unresolved. Exit 2 signals a setup or isolation failure. The JSON includes the pin, environment, tactics, proof terms, budget and axioms. This small sample measures offline automation on two related list identities. It cannot establish performance across projects or models.

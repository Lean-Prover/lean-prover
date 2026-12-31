# One proof engine across Desktop, the websites and agents

Lean-Prover is independent of Lean FRO and the Mathlib community. **AI proposes. Lean verifies.** Local verification, automation, parallel work, Desktop, the terminal, self-hosted CI and local APIs are free. A user can choose a local model or supply credentials for an external provider. External providers may bill the user separately. The paid product is optional managed infrastructure. No proof requires a Cloud subscription.

```mermaid
flowchart TB
  A[Local coding agents] -->|MCP or ACP| P[Blood preview]
  A -->|MCP or ACP| Y[Python compatibility CLI]
  Y -->|agent/check.py| L
  B[Python SDK] --> Y
  T[Terminal UI and CLI] --> P
  D[Native Desktop] -->|Private process| K[Python proofkit]
  K -->|check and JSON lines| P
  C[Blood SDK and TypeScript client] -->|Local interfaces| P
  P --> L[Lean 4, Lake, leanchecker]
  L --> M[Mathlib when a project imports it]
  P -->|Explicit configuration| AI[Local or external model]
  D -.->|Approved files only| H[Cloud API and database]
  H --> J[Separate Cloud worker]
  J -->|Reviewed fixtures only| K
  H -.->|Proposal for review| D
  D -->|Fresh local verification| K
  O[Free .org learning site] -->|Downloads and docs| D
  V[Commercial .com preview] --> H
```

## Public interfaces

The native command is `prover`. Opening it interactively without arguments starts the terminal interface. Existing subcommands and `tui` remain valid. Use `prover version`, `prover capabilities --json` and `prover check --help` to see what the current binary supports. The [client overview](../clients/README.md) distinguishes native JSON lines, MCP, ACP and the existing Python SDK.

```sh
prover connect codex --offline
prover connect claude --offline
prover connect cursor --offline
prover connect vscode --offline
prover connect opencode --offline
prover connect mcp --offline --test
prover connect acp --offline --test
prover rpc --offline --no-model
```

Review the generated configuration before installing it in a client. The last command waits for newline-delimited requests on standard input. Send `{"type":"capabilities","id":1}` or `{"type":"tools/list","id":2}`. Close stdin to exit. See [agent integration](AGENT-INTEGRATION.md) and [language server](LSP.md). The free local service and the developer workspace launcher must never be exposed as a shared Cloud worker.

The two implementations coexist. Python runs its own Lean checks for compatibility. Desktop and the development worker use proofkit to start Blood. The cross-runtime tests compare behavior on reviewed inputs. Agreement on scripted responses covers protocol behavior only. Both implementations still need the live Lean acceptance suite on the same pin.

The static registry is version 1 with 22 operations. The process can advertise a smaller permission set. Check `use_model`, `write` and the operation's effects in the running server before each session. The [service](SERVICE.md) deliberately exposes only four local inspection operations. A configured editor entry, a successful local handshake and a proof checked in a specific client are three different observations.

## Trusted statement and result

Keep the theorem statement and allowed imports under user control. A proof hole may appear in the specification. The accepted candidate must close every required obligation without changing the task. Use a separate original file when requesting a check.

```sh
prover check Candidate.lean --against Original.lean --stdlib --proof-report
```

Use `--stdlib` only for a standard library example. Run inside the correct trusted Lake root with built dependencies for project code. Do not let a downloaded file select its own toolchain, verification policy, specification or trusted root. Use [project review](PROJECTS.md) to check related modules where applicable.

The native checker elaborates the reference and candidate and records declaration comparison, open work, assumptions and kernel replay. `agent/proofkit/engine.py` runs it in a trusted project on temporary sibling files. It compares disk content and project identity across the check and removes the branches. The main file never receives a temporary tactic. The interface rejects changed files, paths that escape the root and stale work. Opening an unfamiliar project read-only is safer than executing its Lake files. Project trust is distinct from [tool permissions](AGENT-INTEGRATION.md).

Both local CLIs require `leanchecker --verbose ProverTarget` to report just the target module and finish successfully with no diagnostics. The [Lean 4.33.0 command](https://github.com/leanprover/lean4/blob/v4.33.0/src/LeanChecker.lean#L70-L115) also accepts module prefixes. Silence, a second module or a lookup error leaves replay unavailable. An explicit replay failure for the selected module rejects the check. Neither result proves the opposite statement.

Ordinary replay checks the new declarations against trusted imports. The upstream [replay implementation](https://github.com/leanprover/lean4/blob/v4.33.0/src/Lean/Replay.lean#L174-L188) skips unsafe and partial constants. Keep the declaration and axiom audits separate. The workspace acceptance exercise also runs `--fresh` against the same compiled object to include imports. Both modes use the same Lean kernel.

The current v1 extension binds `scope` and `theorem_targets` to the native certificate digest. A successful theorem reply must list exactly the reference names present among the audited candidate theorems. Only the trusted CLI can establish the original declarations and compare their meanings. The full audit may include additional helper lemmas.

| Checked unit | Positive evidence | Limit |
|---|---|---|
| Tactic or individual goal | Tactic accepted or selected goal closed | Other goals may remain |
| File with no reference | `scope=file` and replay completed | No statement agreement |
| Import or definition comparison | `scope=declarations` and successful replay and audit | No named theorem |
| Pinned project task | `scope=file_snapshot` on the file check | Covers that snapshot only |
| Reference theorems | `scope=theorem`, verified verdict, exact reference and source, allowed axioms and replay | Covers the named formal targets in the recorded environment |
| Built importers | Reviewed list with each module’s identity and check | Unbuilt or unrelated files remain outside the result |

Neither the receipt digest nor a successful compilation establishes that the formal statement captures a natural-language problem. Review intent and assumptions before pinning. Saved evidence is historical on reload.

| Format | Interpretation |
|---|---|
| `lean-prover/v1` | Native certificate with target names, source and specification hashes, declaration and environment digests, assumptions and checker identities. |
| [`lean-prover-report/v1`](../shared/verification-report.schema.json) | Shared transport. The CLI can emit it with `--proof-report`. The Python adapter wraps a fresh local verification. The TypeScript client exposes a historical view for imported data. |
| `lean-prover-recording/v1` | Reviewed source, separate specification, trace and report for a public demonstration, or an explicit unavailable status. |
| `lean-prover-cloud-review/v1` | Remote review envelope with source, proof diff, attempts, revision identity, trace and optional evidence. Requires a new local check. |

The adapter's standard axiom policy permits `propext`, `Quot.sound` and `Classical.choice`. It rejects `sorryAx`. The normal Desktop and fixture policies do not add user axioms. The verifier requires a nonpartial result, matching digests, declarations and theorem assumptions, successful checkers and a recorded leanchecker pass. Additional checking profiles carry further obligations. A JSON schema validates structure only. Only freshly generated and validated evidence can establish verification. Mark a stored or downloaded report stale when considering it for a new buffer.

`draft`, `suggested` and `checking` describe ongoing work. A proof can be `verified` only with evidence. A `refuted` result requires an independently checked refutation. An `unresolved` proof can still be true. `failed`, `cancelled`, `timed_out` and `stale` require a new successful run before reporting verification.

### Interpreting the evidence

| Observation | What it establishes |
|---|---|
| Tactic closes a goal | That particular goal closed at that position in this revision. |
| Successful file check without a reference | A diagnostic for the file. No independent target was supplied. |
| Verified theorem | A named target from the reviewed reference matched and the authorized audit and replay succeeded for the exact candidate. |
| Refuted theorem | The separately constructed negation was checked against the original proposition and replayed. The positive solve count stays unchanged. |
| Built dependency or successful project batch | Only the modules and tasks actually inspected are covered. A full project claim also requires the declared dependency set, merged build and all required checks. |
| Saved or Cloud receipt | A review record. Recheck locally with the original reference before applying, then verify the resulting revision. |

Unfinished proofs, an unavailable checker and a changed target have different remedies. Read `state`, `outcome`, `scope`, findings, checker statuses and exact hashes. A legacy record without scope or outcome remains readable for inspection. Re-run its proof locally to obtain a current receipt. One source digest identifies bytes. An axiom audit records dependencies. Neither establishes the intended natural-language meaning.

## Traces, settings and cost

Use [the language server guide](LSP.md) for live goals and edits. `proof_steps` captures tactic transitions. `agent/proofkit/trace.py` tracks the goal frontier, source ranges, parent-child relationships and open branches. Ambiguous transitions remain identified. An empty bullet may need an isolated `skip` in the inspection copy. Neither the saved file nor final verification uses that substitute. A suggested tactic is a proposal until tested. Applying an edit invalidates the old result.

The existing agent settings resolve environment overrides, workspace settings, user settings and defaults in that order. Repository defaults are restricted to safe keys. Keep secrets in the supported keyring or a private process environment. See [provider configuration](PROVIDERS.md), [proof search](SEARCH.md) and [local build](LOCAL-BUILD.md). Local-only work should use `--offline --no-model` on commands that support both flags. An offline prover cannot control what an external coding agent sends to its own service. Desktop stores UI preferences and local history separately from API keys.

## Design and release maintenance

This repository owns `shared/tokens.json`, `shared/tree.svg`, `shared/components.css`, the report schema and learning example. The GTK source styles and browser styles share the dark navy canvas, gold active selection, lavender keywords, green completion and restrained diagnostics. The themes use installed system fonts with mathematical fallback. Version metadata comes from `pyproject.toml` and `lean/lean-toolchain`. Browser symbol input is generated from the maintained Blood input table.

From the CLI repository use `python3 scripts/sync-design.py --check` to find stale copies. After a reviewed change use `python3 scripts/sync-design.py` and examine the affected files in all sibling repositories. Package copies allow each frontend to build independently.

To refresh the public example, install the pinned trusted toolchain first. From the repository root run the following commands. They change local copies only.

```sh
python3 scripts/record-example.py --prover "$PWD/blood/target/prover"
python3 scripts/sync-design.py
python3 scripts/sync-design.py --check
```

Review the source, statement, final trace and checker report before releasing a recording. The [recording check](../scripts/public_recording.py) compares the source, separate specification, pinned Lean release, declaration, axiom policy, kernel evidence and every transition in the lesson. The design synchronizer computes the hashes of all three inputs for both web builds. They detect stale copies. They do not authenticate a publisher or run Lean again.

The parent workspace's `make verify-local` command uses a fresh local profile and separate files for the public example and the commented Desktop demo. It produces private evidence without updating this repository. The full `make test-lean` target also requires the archived even-sum check and a development Cloud round trip. Always obtain a fresh result with the trusted toolchain before approving a recording.

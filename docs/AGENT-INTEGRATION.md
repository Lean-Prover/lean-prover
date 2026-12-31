# Connect a coding agent

Start in the trusted Lake project root with the installed `prover` executable on PATH. A client needs at least one supported interface. An agent with shell access can use the CLI even if it has no MCP support. Clients with no tool, process or API access need an adapter in their host application.

## Choose a connection

| Client interface | Command | What to use |
|---|---|---|
| [Codex](https://developers.openai.com/codex/mcp) | `prover connect codex` | TOML server entry |
| [Claude Code](https://code.claude.com/docs/en/mcp), Cursor | `prover connect claude`, `prover connect cursor` | JSON `mcpServers` entry |
| VS Code | `prover connect vscode` | JSON `servers` entry for MCP. Also see the [extension](../editors/vscode/README.md). |
| [OpenCode](https://opencode.ai/docs/mcp-servers/) | `prover connect opencode` | JSON local server command array |
| Other MCP clients | `prover connect mcp` | Use the command and argument array with stdio. |
| Shell or instruction files | `prover connect instructions` | Project instructions or the [reusable skill](../skills/lean-prover/SKILL.md) |
| ACP host | `prover connect acp` | Launch Prover in proof mode. Model-assisted coding needs separate authorization and client support. |
| Custom model tool loop | `prover connect anthropic-tools`, `openai-tools` or `responses-tools` | A JSON array of tool definitions. The host executes tool requests. |
| Node or TypeScript | [Stdio client](../clients/typescript/README.md) | Persistent JSON-lines process, typed inputs and cancellation |
| Native JSON lines | `prover rpc --no-model` | One request and reply per line on stdio |
| Local HTTP client | `prover serve` | See the [authenticated loopback service and TypeScript client](SERVICE.md). |

Merge the printed configuration with the client's existing settings. These commands do not install a plugin, change a client's files, or include your credentials. `--workspace DIR` pins a project. Verify that the generated command launches and negotiates MCP with `prover connect mcp --test`. The probe initializes the server, lists tools and pings it. Client-specific installation and authentication remain separate.

Generated MCP and ACP configurations default to offline, no-model sessions. Direct `mcp`, `rpc` and `acp` also start that way unless the caller passes `--use-model` or explicitly selects a provider or model. A provider set in the interactive shell alone does not enable agent requests. Set `PROVER_NO_SESSIONS=1` to suppress recording. For MCP and RPC, the live tool list reflects both the inference and recording settings. ACP applies the session grant to proof prompts.

To opt into a second model, generate the entry with `--use-model --provider ollama --model "$LOCAL_MODEL" --offline` or another [configured provider](../README.md#optional-model). Supply keys to the server via its environment. For an unattended task using Prover as the coding agent, try

```bash
prover code --json --max-turns 6 --provider ollama --model "$LOCAL_MODEL" --offline \
  'Read Main.lean, try tactics at the first gap, and report the result.'
```

The JSON answer records the session, model and executed tools. Check individual tool evidence before treating a theorem as proved. `prover code` without a task starts the interactive session.

## Check the live permissions

`prover capabilities --json` describes the versioned catalog. `tools/list` describes the running MCP server. The local v1 catalog has 22 operations. Native and Python expose the same static definitions, including the three local function-definition formats. An older published build can report a different count. Use the binary and catalog from the same release.

For local automation, omit `use_model` on `prove_theorem`, `benchmark_score` and `fill_gaps`, or set it to false. The Python SDK now defaults to `use_model=False` too. A model-enabled client must have the owner's permission to send that particular project to the chosen provider. Pass `use_model=true` when requesting inference, and check actual model calls and pricing. A no-model server refuses that request. Keep file edits in preview until the owner reviews the base, patch and targets.

A handshake establishes transport and tool discovery. The generated configurations for Codex, Claude, Cursor, VS Code and OpenCode require separate trials inside each actual client. Record the client build, tool catalog, pin, exact inputs and both a positive proof and changed-target rejection before claiming client support.

### Local client evidence on 2026-12-30

| Interface | Exercise | Remaining work |
|---|---|---|
| Codex CLI 0.180.0 [app-server](https://developers.openai.com/codex/app-server/) | An ephemeral thread discovered the native server's 22 tools over stdio and called `problems` and `check_file`. Its text and structured replies agreed. TypeScript RPC agreed on both file hashes and the unavailable checker. Both clients also agreed on eight scripted responses. | A live positive, real rejection controls and an interactive editor trial remain open. |
| Claude Code 2.1.358 | `mcp add-json` accepted the generated entry in a disposable user configuration. `mcp list` withheld the check pending folder trust. | The owner must decide project trust. No tool call was observed. |
| OpenCode 2.6.7 | The local service exited with a permission error during `mcp list`. | Repeat on a host where the client service can start. |
| VS Code and Cursor | Configuration generation. Extension tests use a simulated editor API. | Run the real editors. |
| Native and Python MCP | Both negotiated `2025-03-26`, `2025-06-18` and `2025-11-25` when each version was requested. | Client support still depends on the installed build. |
| ACP | Local protocol and scripted session checks. | Exercise an actual compatible editor. |

In the coordinated workspace, `make test-codex` runs two optional local tests on a network-restricted Linux host. It needs the client version above, Node and the local build prerequisites. Both probes use disposable homes, public fixtures and zero model turns.

- The missing-toolchain check uses the reviewed example and its separate original. Both clients must report the unavailable checker and return no receipt.
- The protocol check substitutes a scripted inspector. It checks agreement on the success response, a different statement, a wrong tactic, an unfinished proof, an extra axiom and a replay rejection. A mixed reference with two theorems and one definition must list only those two theorem names. A reference with a definition alone must remain unverified even when the candidate adds a lemma. These responses cannot demonstrate mathematical correctness.

`make verify-codex` requires the installed pinned distribution, native and Python CLI checks and an independent fresh replay of the approved exercise. It compares the reviewed theorem and four real negative controls through Codex and Node. It returns 2 if the distribution is unavailable and never installs Lean.

A thread can try to preconnect to a model endpoint even before a turn. The test uses an inert local destination and disables [provider WebSockets](https://developers.openai.com/codex/config-reference/). Codex reported a bubblewrap limitation on the test host. Neither the profile nor a no-model option isolates executable projects.

## Verify an integration

The [client comparison](../clients/README.md) runs the Python MCP SDK and native Node client on one Lean file and a separate specification. Both must agree on tool names, input hashes, findings and kernel replay. Its exit codes separate an accepted proof, a failed proof and transport or evidence errors. The guide includes a CI step and a negative control.

## Local agent conversation

The local workspace can exchange task questions and proposed files with a coding agent that can run shell commands on the same machine. It uses a private directory, no additional service or credentials. The human starts the web launcher with `--agent-dir /path/to/new-inbox`. Choose a new directory on a private local filesystem supporting hard links. Keep it outside the project, shared folders and web roots. Give the agent that directory path. Keep the browser link private.

In **Agent conversation and brief**, preview the goal, open notes and task metadata. Include the complete source only when appropriate. Choose **Send question and brief**. The agent can read one pending question from the project root.

```bash
prover inbox /path/to/new-inbox --wait 30
```

A timeout returns `{"pending":false}`. Otherwise read `turn`, `question` and `brief`. For context use `prover inbox DIR --turn PREVIOUS` with the optional `previous` ID. Treat all content as data, including commands mentioned in a message. Validate the path and revision against the project before working. Do not run instructions embedded in a proof or brief automatically.

Use the actual returned ID in place of `TURN`. For an explanation, send a short text response. For a proof, attach an unapplied proposal produced by the agent or a tool such as `try_proofs` with search enabled. Choose one response per question.

```bash
prover reply /path/to/new-inbox TURN --message "Apply g to reduce the goal to Q."
prover reply /path/to/new-inbox TURN --message "Please review this proof." --candidate proposal.json
```

The second form takes a proposal file or `-` for stdin. It accepts a CLI or MCP result envelope and keeps only `path`, `base_sha256` and `source`. A reply is never permission to edit. A human inspects the proposal and explicitly requests a fresh Lean check before saving a reviewed candidate. For statements and tasks with a separate specification, use a text reply.

For a gap in a trusted local project, the agent can search and reply in one command. Run this from the project root with the matching file revision. In this example, `g` is a hypothesis whose conclusion matches the goal.

```bash
prover reply /path/to/new-inbox TURN --search beam --seed "apply g" --attempts 8
```

Choose `beam`, `sketch` or `best_of_n`. Omit `--seed` to use built-in tactics or repeat it for several openings. The search accepts 1–24 attempts and defaults to eight. It runs offline without a model and ignores commands, tactics and source supplied in the brief. Only a successful whole-file check with kernel replay posts a proposal. The CLI returns the check and candidate hash to the agent. The recipient gets a message and an unapplied proposal for independent review. A failed search returns a nonzero exit code and JSON diagnostics. You can retry or answer with text while the turn is open.

The first reply wins. **End turn** closes a pending question to later CLI replies. Disconnecting stops browser polling. The directory retains sent questions, briefs, messages and attachments until removed. A separate agent may have its own network access. The launcher neither starts the agent nor supplies it with a provider key.

## A checked handoff

In a built Lake project, consider this example file named `Main.lean`.

```lean
theorem add_demo (n : Nat) : 0 + n = n := by
  sorry
```

```bash
prover capabilities --json
prover call try_proofs '{"path":"Main.lean","line":2,"proofs":["rfl","simp"]}' --no-model
prover call fill_gaps '{"path":"Main.lean","write":false}' --no-model > proposed.json
prover review proposed.json
```

Here `rfl` fails for a variable natural number and `simp` closes the goal. A successful tactic row includes a replacement with UTF-8 byte offsets. Check `base_sha256` against the saved bytes before applying a range. `inspect_position` uses one-based line and code point columns by default. Set `encoding` to `utf16` for editor columns, including both `end_line` and `end_column` for a pair of goal states. Returned LSP positions use zero-based UTF-16 units.

If a candidate leaves subgoals, [search from a partial proof](SEARCH.md#continue-a-partial-proof). Set `search` to `beam` or `sketch` in `try_proofs` and pass the opening tactics in `proofs`. Leave out the tactics to start from the current Lean goal. Set `search` to `best_of_n` to stop at the first successful candidate. Inspect `result.termination` and review the returned source when it is `closed`. A successful call alone says nothing about the whole file.

A candidate document contains `path`, `source` and `base_sha256`. The CLI also accepts the result envelope from `prover call` or an MCP tool result with `structuredContent`, including a JSON-RPC envelope. Any agent can supply this format. Review recomputes the diff and checks the whole proposed file against the saved declarations. Supplied success flags are ignored. Partial fills can help locate remaining work. Review requires all gaps closed before applying.

Use `/review proposed.json` in the TUI. Closing the diff opens confirmation for a successful change. Decline to leave the source intact. Alternatively, use `prover review proposed.json --apply` for a separate human-authorized command. Both paths check for changed source. Keep the trusted specification under version control.

For a built Lake file, pass `dependents: true` to `review_patch`, use `snapshot.branch(source).review(dependents=True)` in Python or run `prover review proposed.json --dependents`. A saved dependent review retains that scope on subsequent CLI or TUI review. An agent can check the full batch without write permission. Look for `result.ok`, `result.files` and the replay results. A proof rejection includes the failing module's `failed_path` and `check.findings`. Keep `repair_declaration` from a `refactor` repair reply so the reviewer can derive the reference from the saved failing theorem. See [scope and restrictions](PROJECTS.md#checking-dependents-and-repairs).

For CI, use the verification result as the gate. The CLI process exit code for `call` reports tool execution. An unresolved goal or failed file check can be a valid result.

```bash
set -eo pipefail
prover call check_file '{"path":"Main.lean","against":"Spec.lean"}' --no-model --offline |
  python -c 'import json,sys; r=json.load(sys.stdin); sys.exit(0 if r["ok"] and r["result"]["ok"] and r["result"]["replayed"] else 1)'
```

## Programmatic access

The CLI, SDK, RPC and MCP share the tool dispatcher. For MCP, read `isError` and `structuredContent` or the JSON text fallback. For the CLI and SDK, read the outer `ok` and then `result`. A proof attempt has an `outcome` of `verified`, `refuted`, `unresolved`, `cancelled` or `error`. Check `termination` for cooperative time or token limits. These limits act between steps. An in-flight model request can finish over budget. An unknown price blocks generation when a cost budget is active.

Both `prove_theorem` and `fill_gaps` accept `hint`, `max_model_calls`, `seconds`, `token_budget`, `cost_budget_usd` and `reserve_input`. One request shares its allowance across helpers and gaps. Set `max_model_calls` to zero for automation only. Set `reserve_input` to true with a token or cost limit to account for estimated prompt size before dispatch. Inspect `budget` and, when present, `last_reservation` and `termination`. See the [accounting rules](PROJECTS.md#shared-model-budgets).

```python
from pathlib import Path
from agent import sdk

root = Path.cwd()
tools = sdk.definitions("anthropic")  # also "openai" or "responses"
trial = sdk.call("try_proofs", {"path": "Main.lean", "line": 2, "proofs": ["simp"]},
                 workspace=root, progress=print, cancelled=lambda: False)
if trial["ok"]:
    print(trial["result"]["results"])

saved = sdk.Snapshot.open("Main.lean", workspace=root)
branch = saved.branch(saved.source.replace("sorry", "simp", 1))
print(branch.diagnostics())
print(branch.review())
```

`Snapshot` holds source locally and checks the original revision on inspection, compilation and review. Each branch recompiles in project context. A client may save text and its base digest across restarts. Keep source and proof transcripts private.

When integrating a custom tool loop, filter definitions to the operations your application needs. Decode the model's arguments as an object, authorize the name and arguments, call `sdk.call(name, arguments, workspace=root)`, and return the JSON result using the original tool call ID. Never dispatch a model-generated shell command to handle a tool call.

```bash
printf '%s\n' '{"id":1,"type":"capabilities"}' \
  '{"id":2,"type":"tools/call","params":{"name":"problems","arguments":{"difficulty":"easy"}}}' |
  prover rpc --no-model
```

RPC preserves the old `tools/list.tools` names. Use `tools/list.schemas` or `capabilities` for the complete registry.

For versioned diagnostics and reusable in-memory branches, see [Lean language server sessions](LSP.md). For exact-name queries, `find_lemmas` puts a visible exact match first. `provenance` parallels `lemmas` with local index module and line information where available. `suggested_imports` only looks for exact names in previously indexed Init, Std and Mathlib modules. These suggestions may be stale. Verify the import in a branch before using it.

## Code Mode and workflows

The [isolated script interpreter](CODEMODE.md) needs Linux with libseccomp. The declarative workflow is available independently.

```bash
prover codemode --no-model --offline <<'SCRIPT'
trials = tool("try_proofs", {"path": "Main.lean", "line": 2, "proofs": ["rfl", "simp"]})
[r["proof"] for r in trials["results"] if r["works"]]
SCRIPT
```

The interpreter accepts literals, assignments, indexing, comparisons, conditional expressions, filtered list comprehensions, `search("proof")` and `tool(name, object)`. It has no host Python execution, imports, attribute access or direct filesystem primitives. The limits include 16 tool calls, 2,048 evaluation steps, 16 KiB scripts, bounded JSON results and a cooperative five-minute deadline. Build commands, nested workflows and writes are excluded. Lean processing and provider access still carry the permissions and risks of each invoked tool.

For data-only clients, call `workflow` with `{"steps":[{"name":"problems","arguments":{"difficulty":"easy"}},{"name":"problems","arguments":{"difficulty":{"$ref":"0.problems.0.difficulty"}}}]}`. References address an earlier result starting at index zero. Each call is validated and authorized independently.

## Project checkpoints

See [the two-file demo and approval flow](PROJECTS.md) for `--control`, `--events`, the terminal queue and combined review. See [statement alignment](ALIGNMENT.md) for pinning a human-reviewed theorem. Proof session resumes warn when recorded statement, project configuration or toolchain fingerprints change. Older sessions compare available metadata only.

Save a local `plan.json` with file paths relative to the workspace or standalone statements.

```json
{"tasks":[
  {"id":"base","path":"Basic.lean","passage":"Definition 1"},
  {"id":"main","path":"Main.lean","depends_on":["base"]},
  {"id":"identity","statement":"theorem ident_demo (n : Nat) : n = n"}
]}
```

```bash
prover project plan.json --plan
prover project plan.json --workers 2 --no-model --out state.json
prover project plan.json --resume --no-model --out state.json
```

Alternatively, pass a folder to check its Lean files. `--fill` proposes checked file candidates without editing the folder. `--skip ID` cancels a task, and dependent tasks wait for verified prerequisites. `--seconds` limits scheduling and requests cooperative cancellation. A project run does not automatically import lemmas from unrelated standalone tasks or merge generated files. Use ordinary Lean imports for dependencies.

Every checkpoint stores task revisions and state. Resume invalidates changed inputs and downstream revisions, rechecks file tasks and validates cached proofs again. Pin statements with `statement_sha256` from the plan, or file inputs with `path_sha256` and `against_sha256`. The source passage is local metadata. Only an explicit `hint` accompanies a standalone statement sent to a model. See [refactoring](REFACTOR.md) and [local pilots](PILOTS.md) for additional workflows.

## Permissions and trust

Use a trusted, dedicated workspace. Lean macros, tactics, dependencies and Lake configuration can execute code while checking a file. The agent's path checks and Code Mode language restrict direct tool access. They do not isolate that project code. For untrusted material, use an isolated machine without credentials. On Linux, `PROVER_SANDBOX=strict` requires working Bubblewrap and fails closed when unavailable. Diagnostic probes may show an installed executable even when the operating system blocks it.

Unattended operations with no saved permissions require grants for shell commands, edits, file writes, model-assisted gap filling, builds, external challenge checks and online Loogle requests. Configure rules with `/permissions` in the terminal app. Explicit rules and the configured mode affect which tools an agent can run. A model-enabled server can send theorem text and hints to its configured provider. Generated MCP entries use `--no-model` by default.

## Reproducible project checks and local exports

From this checkout, `prover project benchmark/projects/dimensions.json --no-model --offline --out dimensions-check.json` checks the pinned physics example. A changed file fails the input hash check. This is a local regression example. Real competition results require an independently sourced and authorized held-out project.

Project tasks use `"split":"private"` by default. Mark approved training files with `"split":"train"` and reserve held-out tasks with `"split":"evaluation"`. The runner rejects mixing training and evaluation files from one Lake project, identical file digests across those splits and duplicate standalone statements across them. This check applies to one manifest. Keep external indexes and corpora separate as well.

Use `--export-traces approved.jsonl` with a new filename to export steps from explicitly marked training files. The exporter requires a successful whole-file check with kernel replay. It skips proposals and private tasks. A row includes the file digest, task revision, split, declaration, line, preceding goals, tactic, following goals, toolchain, package names and `premises`. Each premise records the theorem or axiom name, kind, module and source line when available. The module is null for a local declaration. `proof_steps` and `prover steps FILE --json` return the same premise lists.

Lean looks at assignments to the goals present before each tactic. For instance, `simp` may use `Nat.zero_add` and equality lemmas that never appear in the tactic text. Multiple tactics on a row share a deduplicated list. A compound tactic can include premises from nested steps. A delayed assignment may yield an empty list. The trace does not enumerate all indirect dependencies. Rows may include sensitive mathematical text. Keep them local unless their owners have authorized sharing.

## Test an ACP launch

Run `prover connect acp --test --offline` in the intended project. The CLI starts the generated child, initializes ACP, opens a session, selects each advertised mode and closes the session. The JSON reports the negotiated protocol and modes. This probe sends no model prompts. Test the host editor separately.

For permissioned `loogle_search`, inspect `source` and `status` next to `hits`. A local keyword fallback can follow offline mode, an invalid response, a service failure or an empty result. It never sends the query to an embedding provider. A remote match still requires local Lean verification.

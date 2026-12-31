# Architecture

The engine proposes tactics and Lean checks the result. The [agent integration guide](AGENT-INTEGRATION.md) describes the client contract.

See [the ecosystem guide](ECOSYSTEM.md) for the Blood CLI, native Desktop, shared verification report, design sources and Cloud worker boundary. The following sections describe the existing Python agent and service.

`agent/mcp.py` combines the standalone tools with `mcp_files.py` and `operations.py`. The Python SDK, one-shot CLI, Code Mode and native RPC tool calls use the same dispatcher. It validates arguments, resolves paths under the workspace and checks permissions. `agent/service.py` exposes a restricted subset for a prebuilt project. `agent/review.py` derives fresh evidence before a human can apply a proposal. `agent/research.py` schedules dependencies, persists checkpoints and revalidates saved proofs.

```
  CLI          terminal app     MCP          ACP          RPC
  agent/cli/   agent/tui/       agent/mcp*   agent/acp    agent/rpc
      │             │              │            │            │
      └─────────────┴──────┬───────┴────────────┴────────────┘
                           │
        ┌──────────────────┴───────────────────┐
        ▼                                      ▼
  prove a statement                      work on your files
  prover_loop.py                         fill.py  check.py
  race.py  search.py                     disprove.py  shorten.py
        │                                steps.py  status.py  status_map.py
        │                                      │
        └──────────────────┬───────────────────┘
                           ▼
  automation: scripts and lemmas for a goal          models
  strategies.py  outlines.py  names.py  …            llm.py  providers/
                           │
                           ▼
  Lean: leantool.py + leantools/ProverTool.lean  (stays open)
        lean.py  lsp.py                          (one-off runs, goal view)
                           │
                           ▼
  audit: validate.py, check.py    axioms, gaps, meaning, kernel replay
```

## Verification boundary in the compatibility CLI

A trusted operator supplies the reference independently. `agent/validate.py` retains both the submitted bytes and the exact source Lean checks, including the standard header or a named replacement for an anonymous example. `agent/check.py` compares elaborated declarations with the reference, checks assumptions and requires successful replay of a fresh object. Acceptance uses the project pin `leanprover/lean4:v4.33.0` plus compiler, inspector, replay tool and compiled artifact identities. A missing or different pin leaves a theorem unavailable for acceptance. A plain diagnostic may still be useful.

`agent/disprove.py` treats a goal witness as a hint until the original whole proposition and the independently elaborated negation agree. `agent/research.py` checks fresh evidence on a cache hit and after assembling helper tactics into a parent proof. The native counterparts are `blood/audit.blood`, `blood/evidence.blood`, `blood/refutation.blood` and `blood/benchmark.blood`. The [proofkit contract](ECOSYSTEM.md#trusted-statement-and-result) is shared with Desktop and the preview worker. A JSON shape check never executes Lean.

## What happens to a theorem

`prove()` in `agent/prover_loop.py`:

1. **Look.** `automation.Automation.look` runs the three stages below on the
   bare statement. Solved: go to 5. A counterexample: stop, the statement is
   false. An error in the statement itself: stop, that is not the model's to
   repair. Here unknown names are errors (`prover_loop.strict`), which Lean by
   itself would turn into variables.
2. **Ask.** The model gets the statement, the open goals, lemmas that seem to
   fit, and what automation has done so far. It answers with a proof or with a
   sketch that has `sorry` in it.
3. **Run.** The answer goes into a file of its own under `lean/src/` and Lean
   checks it. If only `sorry` steps are open, automation works on each of them,
   and what it closes stays in the sketch.
4. **Tell.** Lean's messages, the goals left open, names that do not exist with
   the closest ones that do, and steps that are false go back to the model.
   After attempts without progress it is asked for a new plan. Go to 2 until
   the budget is used up.
5. **Audit.** `validate.audit_file` compiles the finished file on its own. Only
   what passes counts.

`fill()` does the same for gaps in a file of any project, with that project's
Lean version, options and imports, and writes nothing that fails the check.

## Automation

`fill.Session.automate` works on all gaps of a file at once, in three stages:

| Stage | What is tried | Where |
|---|---|---|
| 1 | single tactics; a search for counterexamples | `ProverTool.lean`, `HAMMERS` in `fill.py` |
| 2 | the project's own definitions unfolded; short scripts made for the goal; `exact?`; a search in small steps, with lemmas and with what was done in other proofs | `strategies.py`, `names.py`, `citing.py`, `ProverTool.lean` |
| 3 | a goal about numbers is taken apart, and each part starts again at 1 | `outlines.py` |

For numbers it is calculating that helps, so scripts get most of the time. For
everything else (a goal with types in it) the search gets it.

A script comes from a *family*: a function from a goal to a few candidates.
The families that calculate use exact arithmetic (`fractions`, never floats):

| Module | Families |
|---|---|
| `calculated.py` | squares for inequalities, equations as `linear_combination`, roots, optima, exponents, sets given by a rule, witnesses found by division |
| `cases.py` | equations that leave finitely many cases (factoring, bounds, remainders), facts that follow from equations |
| `sequences.py` | the pattern of a recurrence, and its induction |
| `sums.py` | closed forms of sums and products, sums that are plain numbers |
| `facts.py` | bounds for √, π and e, rounding, congruences, gcd, primes |
| `strategies.py` | induction, remainders, function equations, small searches |
| `polynomials.py`, `rules.py` | the arithmetic behind all of them |

Nothing here has to be right: Lean rejects a wrong candidate, and only time is
lost. That time is limited per attempt (20 seconds, more for a search through
the library or a long script) and per goal. On a busy machine the limits grow
(`lean.busy`): up to three times while somebody waits, and as far as the load
asks for in benchmarks, whose score must not depend on it.

**Lemma search** (`names.py`) knows every declaration the file can see, and the
constants its statement mentions. One index serves a whole project (SQLite, in
`.lake/prover/`, about 50 MB for all of Mathlib). The first search builds it in
about a minute; after that, a file adds only modules that nobody imported
before, and a module of the project is listed again when it was compiled again.
A goal is looked up by its rarest constants.

**The search in small steps** (`Goal.search` in `ProverTool.lean`) keeps a queue of
steps, the cheapest first, and runs a step only when its turn comes: apply a
lemma or a hypothesis, rewrite with it, do what the form of the goal asks for
(introduce, split, extensionality, induction), or try a tactic that finishes
goals, such as `simp`, `grind` and `exact?`. A step costs more the further down
its lemma is in the ranking, the more goals it leaves, and the more work its kind
has taken on this goal without finishing anything. States that were seen before
are dropped, and so is all other work on a part that is proved. What is found is
run once more in one go before it counts.

**Other proofs are examples.** Lean keeps every tactic of a file together with the
goal it was used on. In a new goal those come first that were used on the most
similar goals (by the constants both have, the rare ones count most), with
variables replaced by ones of the same type. Whole proofs are tried as well, those
above in the file and those of the most similar theorems in other files, whose
source is read for it. Where the names of two theorems differ in a word, that word
is changed in the proof too: what proved `foo_left` is tried on `foo_right`.
[Tactician](https://arxiv.org/abs/2003.09140) does this for Coq.

## Lean

`leantools/ProverTool.lean` is our program inside Lean. It answers requests in
JSON: `scan` a file (goals at every gap, attempts, counterexamples), list
`names` and `signatures`, `inspect` a compiled file for the audit, `shorten`
proofs, show their `steps`, read the `status` of a project out of its compiled
files. It is compiled once per Lean version and runs in the project that owns the
file, so notation, options and lemmas are right.

`leantool.py` keeps up to three such processes open, because loading Mathlib
takes longer than most proofs. One process holds one set of imports. When
memory is short, fewer are started, and idle ones end before Lean checks a
finished file; one that has grown beyond 7 GB is not used again. If a tactic brings Lean down, the attempts that were running are
left out and the scan starts again.

## Models

`llm.chat` is the only way from the engine to a model. It speaks the
OpenAI-compatible protocol; models named `claude-…` go to Anthropic's API
through `providers/anthropic.py`. `router.py` picks model, temperature and
steps by difficulty, `provider_retry.py` waits and tries again, and
`thinking.py` translates the thinking level for each family.

`prover chat` is a conversation instead of a search: `coding_session.py` and
`loop.py` run it, `coding_tools.py` has the tools for files and commands, and
`tools.py` adds those of the MCP server for Lean. `chats.py` writes every message
down as it comes. `folding.py` turns the older part into a summary before a request
gets too long. It does so seldom and takes away a lot at a time, because between two
folds every request must only add to the one before: providers cache what they have
read, and Claude's thinking is valid only behind the messages it was written for.

The engine also takes stand-ins for the model, Lean, the language server and
retrieval (`ports.py`), which is how most tests run without either.

## Rules that hold everywhere

- **A proof counts only after the audit and replay.** Check the finished
  file against the separate approved specification. Require agreement of the
  elaborated declarations and relevant definitions, a named theorem, reviewed
  axioms and fresh kernel replay. A gap in part of a definition does not give
  permission to replace its value. See [what a placeholder authorizes](ALIGNMENT.md#review-definitions-that-the-theorem-uses).
  A candidate containing `sorry`, new assumptions or a dependency on a
  compiler-trust axiom cannot establish the theorem. The user still reviews
  intent. Run only trusted local projects since Lean and Lake can execute code
  before these checks complete.
- **"Not proved" and "could not try" are different.** A model that does not
  answer, a missing key, or a statement that does not compile is never recorded
  as a failed proof.
- **Files are replaced in one step** (write beside, then rename), and only when
  the result passed.
- **A key goes only to the endpoint of its own profile.**
- **Every run leaves a record**: `events.py` is the one stream that the session
  log, the terminal app and `--output json` all read.

## Adding things

- **A family of scripts**: write `def _mine(goal: Goal) -> list[str]`, add it to
  the `families` of its module, and test it twice: the text it makes
  (`tests/test_strategies.py` and its neighbours, no Lean needed) and one goal
  that Lean accepts. Return `[]` quickly when the goal does not fit.
- **A command**: `cmd_…` in `agent/cli/`, exported in `agent/cli/__init__.py` and
  `agent/main.py`, registered in `agent/cli/parser.py`.
- **A slash command**: `agent/commands.py`.
- **A key**: `BINDINGS` in `agent/tui/app.py`, and the list that `?` shows in
  `agent/commands.py`.
- **An MCP tool**: `agent/mcp.py`, or `agent/mcp_files.py` for tools that work on
  files; `prover chat` has those as well.
- **A problem set**: one JSON list of `{id, difficulty, statement}` in
  `benchmark/`. `prover bench --validate` says which statements do not compile.
- **A Lean version**: change `lean/lean-toolchain` and Mathlib's `rev` in
  `lean/lakefile.toml`. `ProverTool.lean` is known to compile on 4.33 and 4.34.

## Sessions, settings, trust

`session/` stores one JSONL file per run in `~/.prover/sessions/`, append-only,
with an index in `session_manager.py`; `compaction.py` folds old attempts into a
summary. `settings.py` reads the environment first, then the project's
`.prover/settings.json`, then the user's. `permissions.py` decides which tools
may change files or run commands, and `project_trust.py` whether a project may
bring its own prompts, skills and extensions at all.

## Where this came from

The terminal app, sessions, commands, themes and providers began as ports from
[Tau](https://github.com/huggingface/tau); settings and permissions follow fx.
The earlier plan in this file (one engine instead of two loops, a package for
the terminal app, a registry of commands, ports, retry, ACP) has been carried
out. To read it: `git show f154e11:docs/ARCHITECTURE.md`.

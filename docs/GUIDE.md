# Guide

The README says what Prover is and how to start. This page goes through it
slowly: setup, a first proof, your own project, the terminal app, benchmarks,
settings, and what to do when something fails.

1. [Setup](#1-setup)
2. [A first proof](#2-a-first-proof)
3. [Your own Lean project](#3-your-own-lean-project)
4. [Working with a model](#4-working-with-a-model)
5. [The terminal app](#5-the-terminal-app)
6. [Benchmarks](#6-benchmarks)
7. [Training data](#7-training-data)
8. [Settings and files](#8-settings-and-files)
9. [When something fails](#9-when-something-fails)

---

## 1. Setup

### Lean and Mathlib

```bash
curl https://elan.lean-lang.org/elan-init.sh -sSf | sh
source ~/.bashrc                # or open a new shell

cd lean
lake update                     # fetches Mathlib v4.33.0
lake exe cache get              # downloads it compiled: about 10 minutes, once
lake build
cd ..
```

Without `lake exe cache get`, Lean compiles all of Mathlib itself, which takes
an hour or more. If you already have a Lean project with Mathlib, you can use
that one instead: `export PROVER_LEAN_DIR=/path/to/project`.

### Prover

For the native terminal, follow the [Blood build instructions](../blood/README.md#build-and-run).
From the repository root, run

```bash
make -C blood
blood/target/prover --offline --no-model --no-record
```

This opens the prompt without contacting a provider. You can explore the
interface before installing Lean. To connect a model, launch again without
`--no-model`. Keep `--offline` to restrict model traffic to loopback.

For the Python installation, run

```bash
pip install -e ".[tui]"
prover version
```

### A model

See the [provider table](../README.md#optional-model) for endpoint and key variables. Use `prover providers --json` to inspect configured providers. `prover doctor` runs local checks. Add `--live` only when you want to send a test request. The terminal app's `/models` command selects a profile. Explicit `--provider` and `--model` options select an endpoint and model for one run.

For custom gateways, define named entries in `~/.prover/providers.json` and provide keys through the environment. Example with separate gateway credentials

```json
{"providers":[
  {"name":"lab-messages","kind":"anthropic","base_url":"https://messages.example.org/team","env_key":"LAB_MESSAGES_KEY"},
  {"name":"lab-chat","kind":"openai_compatible","base_url":"https://chat.example.org/team/v1","env_key":"LAB_CHAT_KEY"}
]}
```

```bash
prover ask --provider lab-messages --model "$MODEL_ID" 'theorem example_true : True'
prover ask --provider lab-chat --model "$MODEL_ID" 'theorem example_true : True'
```

If another coding agent is already doing the reasoning, see [Connect a coding agent](AGENT-INTEGRATION.md) to use Lean with no additional model.

### Local models

Prover talks to a llama.cpp server that you start yourself:

```bash
llama-server --models-max 1 --parallel 1 --flash-attn auto

prover local configure --url http://127.0.0.1:8080
prover local                    # is it there, which models does it have?
prover local doctor             # one real request
prover local use --model <id>   # prove with it from now on
prover local reset              # forget these settings; the server is not touched
```

`--url` wins over the saved address, which wins over `LLAMA_BASE_URL`. A key is
read from the saved settings, then from `LLAMA_API_KEY`.

---

## 2. A first proof

```bash
prover prove "theorem t (a b : ℤ) (h : a + b = 0) : a ^ 2 = b ^ 2" --link
```

This one needs no model. After the log (`` [hammer 1/1] `grind` ✓ ``, `PROVED ∎`)
comes the finished file, and with `--link` a link that opens it in Lean's web
editor:

```lean
import Mathlib

open BigOperators Nat Finset

theorem t (a b : ℤ) (h : a + b = 0) : a ^ 2 = b ^ 2 := by
  grind
```

A false statement ends the run at once, whatever the model would have said:

```
$ prover prove "theorem small (n : ℕ) : n * n < 20"
  FALSE: counterexample n = 5
Lean accepts this refutation:

example : ¬ (∀ (n : ℕ), n * n < 20) :=
  fun h => absurd (@h 5) (by decide)
```

If neither happens, the model gets the statement, the open goals and what
automation has tried, and the log shows each of its attempts with Lean's
answer. `--max-steps` (20) says how many it has.

A proof is accepted when Lean has compiled the finished file, the statement in
it means the same as yours, and it rests on nothing but Lean's three standard
axioms. `sorry`, new axioms, `native_decide` and code that runs during
compilation are rejected.

Statements may be written the way you like: with or without `:= by sorry`, as
`theorem`, `lemma` or `example`. A name that neither Lean nor Mathlib knows is an
error. Lean alone would take it for a variable, and prove something else than you
meant.

---

## 3. Your own Lean project

`status`, `fill`, `check`, `disprove`, `shorten` and `steps` work on any Lean 4
project. They use its Lean version, its imports, its notation and its lemmas.
The project has to be built once (`lake build`), because a file can only be read
after the files it imports.

### See what is left

```bash
prover status                       # in the folder of the project, or with its path
```

```
irrational: 1 of 6 theorems are finished.

Left to prove, the most needed first:
  Demo/Parity.lean:4    even_or_odd       holds up even_of_even_sq, even_sq_iff
  Demo/Squares.lean:10  sq_ne_two_mul_sq  holds up sqrt_two_irrational
```

A proof that uses an unfinished lemma is not finished. So the gaps come first
that most theorems wait for: `prover fill Demo/Parity.lean:even_or_odd` is the
next step. Axioms of the project, proofs that trust compiled code
(`native_decide`) and files edited since the last build are listed too. It reads
compiled files and loads no imports, so it takes seconds also with Mathlib. The
exit code is 0 when nothing is left.

`prover status --map map.html` also draws a map. Every theorem stands to the right
of what it uses, and one sees what is proved, what is missing and what waits for
it. Choose a theorem to follow it in both directions; its link opens the place in
VS Code. The page is one file that needs no network, so it can be sent to others or
put on the site of a project. Of a large project it shows what is unfinished.

### Fill gaps

```bash
prover fill src/Demo/Main.lean --no-model     # leave out --no-model once a model is set up
```

First comes the change as a diff, then one line per gap:

```
  line 5   square      filled  nlinarith [sq_nonneg (x - 3)]
  line 8   small       false   counterexample: n = 5
  line 11  odd_square  filled  simp only [odd'] at * ...
  line 15  two_facts   filled  grind
  line 16  two_facts   filled  grind

4 of 5 filled. Wrote src/Demo/Main.lean.
Checked: same statements, standard axioms only.
```

The exit code is 0 when every gap was filled and 1 when one is left, as here:
`small` is false, so nobody can fill it. `--dry-run` shows the same and writes
nothing; `-o Other.lean` writes a copy.

A target is a file, `File.lean:theorem_name`, or `File.lean:42`. Nothing is
written unless the new file passes the check below against the old one. Gaps
that stay open are left as they are, and the rest is still filled.

What you have proved helps with what is left. Tactics that closed a similar goal
elsewhere in the file come first, and whole proofs are tried with other names: the
one of `add_left` for `add_right`, or that of a similar theorem in your imports. In
a family of lemmas it pays to prove one by hand and leave the others to Prover.

A comment next to a gap is read by the model as an instruction:

```lean
theorem main (n : ℕ) : f n ≤ n ^ 2 := by
  -- induction on n; `f_succ` gives the step
  sorry
```

`--hint "…"` and `--context paper.md` do the same for the whole run.

### In VS Code

`editors/vscode` is an extension that does this at the cursor. Open the command
palette, choose **Developer: Install Extension from Location...** and take that
folder. Every `sorry` then has a lightbulb: *Fill this gap with Prover* and *Look
for a counterexample with Prover*. The proof appears as one change that you can
undo, and a false statement is underlined with its counterexample. The palette has
the rest under "Prover": fill the whole file, check it, shorten a proof, show the
map of the project.

If `prover` is not on the PATH of VS Code, set `prover.command` to its full path.

### Check a finished file

```bash
prover check src/Main.lean
prover check src/Demo/Done.lean --against src/Demo/Spec.lean
```

The first command gives a file diagnostic. The second compares your candidate
to a separately approved specification. Here is an illustrative Python CLI
report for three named targets.

```text
verified: src/Demo/Done.lean (3 theorems)
  square
  odd_square
  two_facts
  axioms: Classical.choice, Quot.sound, propext
  statements: same as src/Demo/Spec.lean
  kernel: target module replayed against trusted imports
  with: leanprover/lean4:v4.33.0, mathlib db584cd6d46c
```

A trusted reference fixes the formal declarations and the definitions they
use. Review the original intent and assumptions before approving it. Both
clients require [module replay](ECOSYSTEM.md#trusted-statement-and-result).
A missing or ambiguous checker report leaves the result unverified.

Exit 0 means the requested check succeeded. A file diagnostic or a comparison
of definitions alone can succeed without proving a theorem. Exit 1 indicates
an unsuccessful check. Exit 2 indicates a usage or execution error. Inspect
`--json` for the verdict, exact source and specification hashes, theorem names,
axioms and replay status. In CI, require the approved targets as well as a
verified result. The command below produces file diagnostics only.

```yaml
- run: prover check src/*.lean --github
```

### Look for counterexamples

```bash
prover disprove "theorem bound (n : Nat) : n * n < 20" --json
prover disprove src/Main.lean
```

For the first statement, `n = 5` gives `25 < 20`, which is false. A witness
suggests a refutation. The CLI can report a refuted theorem only when it checks
the full negation against the original statement and replays the proof.
A counterexample for one goal in a file may leave the whole theorem open.

The search tries small numbers, truth values, short lists and finite types.
It stops at `--cases` (default 2,000). An unsuccessful search establishes
neither truth nor falsity. Only opt in to model assistance after reviewing
the provider and input. The command exits 0 when a refutation has been checked.

### Shorten proofs

```bash
prover shorten src/Main.lean:my_lemma --seconds 120 --dry-run
```

Leaves out steps that are not needed and replaces blocks by single tactics.
The result is checked like any other.

### Watch a proof

```bash
prover steps src/Main.lean:two_facts      # also a whole file, or File.lean:42
```

```
theorem two_facts (a b : ℤ) (h : a + b = 0) : a ^ 2 = b ^ 2 ∧ a ^ 3 = -b ^ 3 := by
      | a b : ℤ
      | h : a + b = 0
      | ⊢ a ^ 2 = b ^ 2 ∧ a ^ 3 = -b ^ 3
  constructor
      | case left
      | ⊢ a ^ 2 = b ^ 2
      | then: ⊢ a ^ 3 = -b ^ 3
  · grind
      | case right
      | ⊢ a ^ 3 = -b ^ 3
  · grind
      | no goals
```

After every line: what is new, and what is left to prove. Errors stand below the
line that causes them, so it also shows where an unfinished proof goes wrong.
The exit code is 0 when all proofs shown are finished.

---

## 4. Working with a model

The model comes second. By the time it is asked, automation has tried the goal,
looked for a counterexample, searched for lemmas that say something similar and
taken the goal apart. It is told all of that.

It may answer with a sketch:

```lean
theorem t (n : ℕ) : 30 ∣ n ^ 5 - n := by
  have two : 2 ∣ n ^ 5 - n := by sorry
  have three : 3 ∣ n ^ 5 - n := by sorry
  have five : 5 ∣ n ^ 5 - n := by sorry
  omega
```

Each `sorry` goes back to automation. Finished steps stay finished, false steps
are named with the values that break them, and only the rest is asked again.

What helps when a proof does not come:

- `--hint`: one sentence about the idea of the proof is worth many steps.
- `--context notes.md`: a proof on paper, or a file with definitions.
- `--max-steps 40`, or `--adaptive`, which adds steps while there is progress.
- `--n-attempts 3`: independent tries at rising temperature.
- `--models a,b`: several models at once. The first proof ends the run.
- `--full-file`: the model may write helper lemmas above the theorem.

`prover formalize "The sum of two odd numbers is even"` turns words into a Lean
statement, and says so when Lean finds the statement false or its assumptions
impossible: a sign that something was lost in translation.

### Talk about a project

```bash
cd MyProject
prover chat
prover chat --continue        # go on with the last one in this folder
```

A conversation with the model in the terminal. It can read and change files, run
commands, and use what this page describes: see what is left, fill gaps, try
several proofs at once, look for counterexamples, search lemmas, check a file.
`Ctrl-C` stops an answer, `Ctrl-D` ends the chat.

Before it runs a command or changes a file, it shows you all of it and asks:

```
[tool] edit Work.lean
  Work.lean
  - sorry
  + unfold Demo.twice; omega
Allow edit? [y]es, [a]ll in this chat, [N]o:
```

Rules spare you the question: `/permissions remember allow bash lake build` in
the terminal app, or `PROVER_PERMISSION_MODE=auto` for everything that no rule
forbids.

Chats are kept in `~/.prover/chats/`, one file each; delete a file to forget the
chat. When one gets too long for the model, its older part is folded into a
summary: what was said stays, and of every tool call one line.

---

## 5. The terminal app

### Blood terminal

From the repository root, run `blood/target/prover` in a
terminal. Press F1 to find shortcuts, F3 to load an editable example and
F4 to connect a model. Use Ctrl-P to search commands. Ctrl-X shows the
session and proof shortcuts. Ctrl-B opens the problem browser, where Tab
brings a selected statement into the editor.

In the editor, Tab switches modes. In Prove and Check, it also expands
Lean symbols such as `\forall`. Shift-arrows select text, Ctrl-C copies
a selection and Ctrl-Z or Ctrl-Y undoes or redoes a draft edit. Ctrl-J
adds a new line. Enter submits the draft.

To check a suggested tactic against a goal you choose, follow these steps.

1. In Prove, enter `∀ n : Nat, n + 0 = n` or use `@` to choose a goal.
2. To ask a model for help, use [`/connect`](PROVIDERS.md#blood-terminal),
   switch to Chat and request a Lean tactic block. Chat replies are unverified.
3. Enter `/try ∀ n : Nat, n + 0 = n`. The prover takes a tactic from the
   answer and keeps the statement you supplied.
4. Press Ctrl-X then D to compare the proof draft with your goal. Press Esc
   to return and Enter to check locally. Check mode makes no model calls.
5. Press Ctrl-X then W to inspect the proof steps. Select a tactic and press
   `t` to review it against the same goal. Ctrl-X then V opens the evidence.
   Only a fresh verified result can be saved with `/certificate proof.json`.

Use Ctrl-X then S to open Status. Press `v` to run six local checker tests
with no model. From a shell use `blood/target/prover doctor --verify --offline`.
A missing toolchain blocks verification and the command exits unsuccessfully.
If Enter opens setup because Lake is missing, Esc restores your draft. When
models are enabled, `c` in Status opens it in Chat for review without sending.

To try a different chat answer, press Ctrl-X then K and choose a question.
Edit it before sending. `/undo` and `/redo` change the visible turns without
deleting the parent chat. Use `/parent` and `/child` after a fork, or
`/transcript notes.md` to save visible messages in a new private file.

The [terminal reference](../blood/README.md#interactive-sessions-and-clients)
covers sessions, the editor, streaming, shortcuts and line mode.

### Python terminal

Run `prover` to open the application. Use `/workers 4` to run four proofs in parallel. The list of
problems is on the left. On the right are the log, open goals, errors and the
proof.

| In the list | |
|---|---|
| `j` `k`, `0` `G` | move, first, last |
| `enter`, `y` | show the statement and last proof, copy the statement |
| `p`, `space` | prove it; during a run, `space` puts it in the queue |
| `r` | run everything not proved yet (asks first) |
| `c` | write a theorem of your own |
| `s` | stop after the current step |
| `v`, `l`, `m`, `w` | sessions, leaderboard, models, workers |
| `/`, `ctrl+k`, `?` | search, commands, all keys |

Text typed at the bottom is a statement to prove; if a run is going on, it
waits its turn, and `ctrl+e` takes the last one back. Text starting with `/`
is a command. `tab` completes, `up` and `down` recall what you typed before.

```
/prove [statement]   /steps   /run   /stop   /workers N   /new   /status
/resume   /branch SESSION [turn]   /tree   /fork   /name TITLE   /export FILE
/model   /models   /thinking [level]   /local   /login   /logout
/usage [session|all|models]   /stats   /leaderboard
/prompts   /skills   /contexts   /tools   /permissions   /system
/theme [name]   /settings   /hotkeys   /reload   /update   /clear   /quit
```

`/steps` goes through the last proof and shows, in the Goals tab, what was left
to prove after every line.
`/branch` goes back to an earlier turn of a session and tries again from there,
with a summary of what the first attempt learned. Selecting text copies it.
When a run ends, the terminal is asked to notify you (`PROVER_NOTIFICATION`:
`auto`, `bell` or `off`).

A markdown file `~/.prover/prompts/induction.md` becomes the command
`/induction`; `{{ args }}` in it is replaced by what follows. Themes are JSON
files in `~/.prover/themes/`.

---

## 6. Benchmarks

```bash
prover lean-baseline --parallel 2
prover bench --offline --no-model --report run.json --results results.json
prover leaderboard --run --no-model --offline --name local
prover leaderboard --show --no-model --offline
```

Use a trusted checkout with a prepared Lean and Mathlib installation. The
commands above need no model or Cloud account. `--no-model` prevents
inference. `--offline` restricts network features. Neither flag isolates
arbitrary project code. Choose a separate path for each input and output.

A model-free run can still take several tactic steps. Read `model_calls` and
token usage separately. An unpriced call has unknown cost. The entry name is
a local label. A label alone cannot establish how a proof was obtained.

- [x] Core loop + error parsing with source context
- [x] 108-problem graded benchmark
- [x] Mathlib wiring
- [x] Hammer pre-pass (`ring`/`omega`/`linarith`/… before spending LLM tokens)
- [x] Proof-trace logging + token/cost tracking per problem
- [x] Per-problem file isolation → parallel benchmark runs (`--parallel N`)
- [x] Goal-state feedback (not just errors) via Lean LSP (`getInteractiveGoals`)
- [x] MCP server with tools listed by `prover capabilities --json`
- [x] Local history through separate `prover leaderboard --run` and `--show` commands
- [x] TUI: custom prove, session replay, parallel workers, Errors panel
- [x] Clipboard (tau port: pyperclip + OSC-52 fallback, selection-aware)
- [x] Slash commands (`/help` `/prove` `/branch <id> [turn]` …, tau pattern)
- [x] Session resume + branching (index.jsonl, prove --resume from, branch_at)
- [x] History compaction (failed-attempts summary, tau memory model)
- [x] Separate [historical benchmark page](https://lean-prover.org/benchmarks/) with local report comparison

| Problems | File | |
|---|---|---|
| Curated | `benchmark/problems.json` | 108: 20 trivial, 30 easy, 30 medium, 28 hard |
| Physics | `benchmark/physics.json`, `…_hard.json` | 16 + 16 |
| MiniF2F | `benchmark/minif2f_test.json`, `…_valid.json` | 244 + 244 |
| PutnamBench | `benchmark/putnam.json` | 672 |
| FormalQual | `benchmark/formalqual.json`, `…_test.json` | 23 + 23 |

The import records describe compilation of 244 statements per MiniF2F split,
672 PutnamBench statements and 22 of 23 in the first FormalQual set. A
compilation count alone says nothing about the number of proofs or alignment
with the original language. Inspect assumptions and intended answers before
trusting a specification. Keep the MiniF2F test set out of development.

`--report` records details for local review. Check it for private data before
sharing. `--results FILE` writes a compact report. Neither command changes the
public archive. The website compares imported text and reported results in
your browser. Verification requires a separate local replay.

When resuming with `--start N`, retain the original report and problem file.
A saved proof needs another check against the same inputs. A verified
refutation counts separately from a proof. Errors, cancellations and missing
tools can leave a report incomplete. Both CLIs then omit the score from
their printed summary. Inspect the command exit and the report together.
The Python compatibility CLI still exits successfully when some tasks were
judged and others failed. A nonzero exit can also leave useful diagnostics.

For new reports, require `complete` to be true and `unjudged` to be zero
before quoting any aggregate. `score` is the count of checked proofs among
the attempted tasks. `refuted` counts checked negations, `unresolved` counts
open tasks and `unjudged` includes both failed checks and tasks missing from
the set. `remaining` counts those missing tasks. The four outcome counts
should add up to `problems`. An imported number is a claim until replayed.

Keep incomplete runs out of the leaderboard. Changes to the search
configuration, including the depth sequence or search budget, start a
separate comparison. Earlier entries stay in local history. The Python
CLI saves interrupted work beside the full report as `NAME.partial.json`.
Choose separate paths for the input set, the report and the compact export.

For any comparison, also check the dataset revision and split, Lean, Mathlib,
axioms, number of attempts, model access, worker count, time and memory
limits, and hardware. The local summary cannot attest to every condition.
See the [measurement contract](LANDSCAPE.md#measurement-contract-and-priority-gaps).

Import a benchmark yourself:

```bash
python benchmark/import_standard.py minif2f --src ~/miniF2F-lean4 --split test --verify
python benchmark/import_standard.py putnam --src ~/PutnamBench --verify --parallel 2
```

The importer fills in the official answers of PutnamBench. Where our header would
give a name another meaning (`range`, in a problem that opens `Set`), it writes
out the full one, and Lean compares the result with the original.

Do not tune on the test sets. `minif2f_valid.json` is there for that.

---

## 7. Training data

| Command | Writes |
|---|---|
| `prover synth-lean` | statements from templates that Lean itself proved |
| `prover synth-data` | variations a model invented, with proofs |
| `prover datagen` | pairs of goal and tactic from finished reports |
| `prover rl-data` | several attempts per problem, with Lean's verdict as the reward |
| `prover finetune` | chat-format data and a script to train a LoRA adapter |

`datagen` leaves out statements that occur in the test sets.

---

## 8. Settings and files

`~/.prover/settings.json`, or `.prover/settings.json` in a project (the project
wins, the environment wins over both: `PROVER_MAX_STEPS=30`):

| Key | Default | |
|---|---|---|
| `max_steps` | 20 | replies of the model per theorem |
| `max_tokens` | 4096 | longest reply |
| `workers` | 1 | proofs at once |
| `thinking` | off | `minimal`, `low`, `medium`, `high`, `xhigh` |
| `context_window` | 0 | 0: known from the model's name |
| `permission_mode` | ask | `auto`, `yolo`; only in your own file |
| `quiet` | false | |

| In `~/.prover/` | |
|---|---|
| `models.json` | endpoints, keys, prices |
| `sessions/` | one file per run (`prover sessions`) |
| `prompts/`, `themes/`, `skills/`, `extensions/` | your additions |
| `permissions.json` | which tools may change files or run commands |
| `cache/` | the compiled Lean helper; can be deleted |

A project can bring its own `prompts/`, `skills/` and so on in `.prover/`. You
are asked once whether you trust it. The index for lemma search is in the
project's `.lake/prover/`: about 50 MB with Mathlib, and it can be deleted too.

`PROVER_SANDBOX=auto` runs Lean inside `bwrap` or `landrun` if one of them is
installed. Compiling a Lean file can run code, so use this when you check files
from people you do not know.

Prices are needed for the cost column; unknown models show tokens only.

---

## 9. When something fails

| What you see | What to do |
|---|---|
| `lake: command not found` | `source ~/.bashrc`, or open a new shell |
| the first proof takes minutes | Lean is loading Mathlib and Prover is indexing its lemmas, once |
| Lean compiles Mathlib for an hour | stop it, run `lake exe cache get` |
| `… is imported but not built` | `lake build` in that project |
| `no API key for …` | set `OPENAI_API_KEY` or `ANTHROPIC_API_KEY`, or choose your own endpoint |
| `LLM error: …` | check `OPENAI_BASE_URL`, the key, and the model's name; `PROVER_LLM_TIMEOUT` for slow ones |
| the model writes prose | it is too weak for Lean, or `max_tokens` cuts it off |
| Lean is killed, or the machine swaps | fewer workers: each needs about 4 GB with Mathlib |
| a proof passes in the editor and not in `check` | it probably uses `native_decide` or an axiom: the report says which |
| something is stuck in `~/.prover/cache` | delete the folder |

`prover sessions <id>` shows a run step by step, with everything Lean said.

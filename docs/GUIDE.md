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

```bash
pip install -e ".[tui]"         # without [tui]: no terminal app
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
prover check Solution.lean --against Challenge.lean
```

```
verified: src/Demo/Done.lean (3 theorems)
  square
  odd_square
  two_facts
  axioms: Classical.choice, Quot.sound, propext
  statements: same as src/Demo/Spec.lean
  kernel: every declaration checked again
  with: leanprover/lean4:v4.33.0, mathlib db584cd6d46c
```

With `--against`, every statement of the second file must be proved in the
first with the same meaning. What counts is what Lean understood, so a changed
definition, instance or notation is found even when the text looks the same.
Exit code 0 means proved, 1 means not proved, 2 means that it could not be
checked. In a GitHub workflow:

```yaml
- run: prover check src/*.lean --github
```

`--json` adds a receipt: the hash of the file, the Lean version, and the exact
revision of every package.

### Look for counterexamples

```bash
prover disprove "n * n < 20"
prover disprove src/Main.lean             # every gap of a file; also File.lean:theorem
```

```
false. Counterexample: n = 5

Lean accepts this refutation:

example : ¬ (∀ {n : ℕ}, n * n < 20) :=
  fun h => absurd (@h 5) (by decide)
```

It tries small numbers, truth values, short lists and finite types, and gives
up after `--cases` (2000). "No counterexample found" says nothing about whether
a statement is true. With `--max-steps 10`, a model then tries to prove the
opposite. The exit code is 0 when something was refuted.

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

`prover` opens it; `prover tui -p 4` proves four problems at once. The list of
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
prover lean-baseline --parallel 2                 # automation only: free
prover bench --max-steps 20 --report report.json
prover leaderboard --run --name my-model          # run and record
prover leaderboard --show
```

- [x] Core loop + error parsing with source context
- [x] 108-problem graded benchmark
- [x] Mathlib wiring
- [x] Hammer pre-pass (`ring`/`omega`/`linarith`/… before spending LLM tokens)
- [x] Proof-trace logging + token/cost tracking per problem
- [x] Per-problem file isolation → parallel benchmark runs (`--parallel N`)
- [x] Goal-state feedback (not just errors) via Lean LSP (`getInteractiveGoals`)
- [x] MCP server with tools listed by `prover capabilities --json`
- [x] Local leaderboard (`prover leaderboard --run --show`)
- [x] TUI: custom prove, session replay, parallel workers, Errors panel
- [x] Clipboard (tau port: pyperclip + OSC-52 fallback, selection-aware)
- [x] Slash commands (`/help` `/prove` `/branch <id> [turn]` …, tau pattern)
- [x] Session resume + branching (index.jsonl, prove --resume from, branch_at)
- [x] History compaction (failed-attempts summary, tau memory model)
- [x] Live leaderboard (https://lean-prover.org/#board, served from lean-prover-web / leaderboard.json)

| Problems | File | |
|---|---|---|
| Curated | `benchmark/problems.json` | 108: 20 trivial, 30 easy, 30 medium, 28 hard |
| Physics | `benchmark/physics.json`, `…_hard.json` | 16 + 16 |
| MiniF2F | `benchmark/minif2f_test.json`, `…_valid.json` | 244 + 244 |
| PutnamBench | `benchmark/putnam.json` | 672 |
| FormalQual | `benchmark/formalqual.json`, `…_test.json` | 23 + 23 |

Lean has compared every imported statement with its original: they compile and
mean the same, except one FormalQual theorem, which uses a name that this Mathlib
does not have. Statements that do not compile, or that nobody can prove because
they leave their own answer open, stay in a file but do not count.
`prover bench --validate` lists them.

`--report` has everything: attempts, times, tokens. `--results FILE` writes a
short version for the website, one entry per problem (`id`, `difficulty`,
`statement`, `proved`, `steps`, `seconds`, `tokens`). A run can go on where it
stopped with `--start N`. `prover search --beam 3` works through a problem file
in another way: it keeps the three most promising attempts at every step.

If the model does not answer, a problem counts as not tried. When none could be
tried, the run ends with exit code 2 and nothing is recorded.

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

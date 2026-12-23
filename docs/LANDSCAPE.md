# What others build with Lean, and what Prover learned from it

Surveyed on 2026-12-23: 29 open projects around proving with Lean 4, and the
closed systems that publish results. The ideas are theirs. The code here is
our own: nothing was copied, because each licence would come along with it
(the column says which one), and two of the projects are under the GPL or AGPL.

## Provers and agents

| Project | Licence | What it does best | In Prover |
|---|---|---|---|
| [ax-prover](https://github.com/Axiomatic-AI/ax-prover-base) | AGPL-3.0 | A small loop with a notebook of what was tried | Old attempts are folded into a summary the model sees |
| [Goedel-Prover-V2](https://github.com/Goedel-LM/Goedel-Prover-V2) | Apache-2.0 | Repairs a proof with Lean's messages | Every failure returns messages, open goals and names that exist |
| [DeepSeek-Prover-V2](https://github.com/deepseek-ai/DeepSeek-Prover-V2) | MIT (code) | Splits a theorem into subgoals and proves each one | A sketch may contain `sorry`; every step is proved by itself |
| [Archon](https://github.com/frenzymath/Archon) | Apache-2.0 | Several agents and providers on one project | `--models a,b`: the first proof wins |
| [numina-lean-agent](https://github.com/project-numina/numina-lean-agent) | MIT | Works from a paper | `--context paper.md` |
| [ulamai](https://github.com/ulamai/ulamai) | none stated | Instructions and context files for one proof | `--hint`, `--context` |
| [lean4-skills](https://github.com/cameronfreer/lean4-skills) | MIT | A new plan when the agent is stuck; golfing | The same after attempts without progress; `prover shorten` |
| [Formal-Verification-RSI](https://github.com/sahibzada-allahyar/Formal-Verification-RSI) | MIT | A checker that an agent cannot cheat | Statements are compared after Lean has read them, not as text |

## Tools for people and agents who write Lean

| Project | Licence | What it does best | In Prover |
|---|---|---|---|
| [lean-lsp-mcp](https://github.com/oOo0oOo/lean-lsp-mcp) | MIT | Tries several tactics at a place in one call | MCP tool `try_proofs` |
| [lean-beam](https://github.com/ejgallego/lean-beam) | Apache-2.0 | Runs tactics in a file without changing it | How `fill` tries everything |
| [llmlean](https://github.com/cmu-l3/llmlean) | MIT | Prompts that know the project | The model sees the definitions a goal uses, from every file of the project |
| [LeanCopilot](https://github.com/lean-dojo/LeanCopilot) | MIT | Lemmas chosen for a goal | Lemma search by what a goal says |
| [llmstep](https://github.com/wellecks/llmstep) | MIT | Suggests the next step in the editor | Nothing beyond the above |
| [lean-smt](https://github.com/ufmg-smite/lean-smt) | Apache-2.0 | Hands goals to SMT solvers | Not taken: it needs a solver and a dependency in your project |
| [leanblueprint](https://github.com/PatrickMassot/leanblueprint) | Apache-2.0 | A graph of a large project: what is proved, what is ready to be proved | `prover status`: the gaps that most theorems wait for; `--map` draws the graph from the compiled project, without a blueprint to write |
| [paperproof](https://github.com/Paper-Proof/paperproof) | MIT | Shows how goals change through a proof | `prover steps`, as text |
| [lean4web](https://github.com/leanprover-community/lean4web) | Apache-2.0 | Lean in the browser | `prover prove --link` opens a proof there |

## Checking and serving

| Project | Licence | What it does best | In Prover |
|---|---|---|---|
| [comparator](https://github.com/leanprover/comparator) | Apache-2.0 | The judge of record, in a sandbox | `prover check --against` for daily use; for hostile files use `lake comparator` |
| [qed](https://github.com/stubbi/qed) | Apache-2.0 | A registry that records axioms and revisions | `check` reports file hashes, Lean version and package revisions |
| [anneal](https://github.com/google/anneal) | Apache-2.0 | A receipt of what is proven and what is assumed | The same report lists the axioms of every theorem |
| [turbo-lean](https://github.com/lfglabs-dev/turbo-lean) | MIT | Workers that keep Mathlib loaded | Lean stays open between checks |
| [kimina-lean-server](https://github.com/project-numina/kimina-lean-server) | MIT | The same for many clients at once | One pool for all workers of a run |
| [loogle](https://github.com/nomeata/loogle) | Apache-2.0 | Finds lemmas by pattern | `loogle_search`; our own index covers your project too |

## Problems and data

| Project | Licence | What it does best | In Prover |
|---|---|---|---|
| [LeanDojo-v2](https://github.com/lean-dojo/LeanDojo-v2) | MIT | Extracts lemmas and proof states through Lean | The lemma index is read from Lean, not from source text |
| [SorryDB](https://github.com/SorryDB/SorryDB) | Apache-2.0 | Real gaps from public projects | The reason `fill` exists; not imported yet |
| [compfiles](https://github.com/dwrensha/compfiles) | Apache-2.0 | Olympiad problems whose answer must be determined | The Putnam importer fills in the official answers |
| [formal-conjectures](https://github.com/google-deepmind/formal-conjectures) | Apache-2.0 | Open problems, stated carefully | Problem sets carry a revision |
| [formal-math](https://github.com/anthropics/formal-math) | Apache-2.0 | Large results as Challenge and Solution | `prover check Solution.lean --against Challenge.lean` |
| [lean4game](https://github.com/leanprover-community/lean4game) | GPL-3.0 | Teaches Lean as a game | Nothing: another purpose |

Outside Lean: [Tactician](https://arxiv.org/abs/2003.09140) learns from the proof
steps before a goal in Coq, by looking for the nearest ones, and proves 39.3% of
the standard library's lemmas with them. `fill` does the same with the other proofs
of a file, and with those of similar theorems in its imports.

Closed or partly closed: [Aristotle](https://www.harmonic.fun/aristotle/)
(Harmonic), [AXLE](https://axle.axiommath.ai/v1/docs/) (Axiom),
[Leanstral](https://mistral.ai/news/leanstral) (Mistral). Counterexamples,
which Aristotle returns for false statements, are what `prover disprove` does
without a model.

## Results others report

They are not comparable with each other or with ours: budgets, models and Lean
versions differ.

- Goedel-Prover-V2-32B: 90.4% of MiniF2F with self-correction, 88.0% without.
- DeepSeek-Prover-V2-671B: 88.9% of MiniF2F.
- ax-prover with Claude Opus 4.5: 54.7% of PutnamBench at the first attempt.
- SorryDB, 1,000 real gaps ([paper](https://arxiv.org/abs/2603.02668)): tactics
  alone 8.4%, one attempt of a strong model 7.8%, the same model with Lean's
  answers 27.1%, everything together 35.7%.

The last line shaped this project most: tactics and models solve different
gaps, and Lean's answers matter more than the number of attempts.

## Left out on purpose

- Axioms that are allowed by default, and proofs judged by a model.
- Agents without limits on your machine.
- A local Loogle by default: its index takes 13 GB.
- A judge of record of our own. Lean 4.35 ships `lake comparator`.

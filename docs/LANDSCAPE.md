# What others build with Lean, and what Prover learned from it

The original survey of 29 open projects on 2026-12-23 remains below. This update
uses the authors’ repositories, model cards, service guides and papers on
2026-12-30. Entries describe published capabilities. We have not run these
competitors, acquired usage rights, tested accounts or reproduced their scores.
A repository licence covers only the material it names. Review weights,
datasets, bundled code and service terms separately before reuse.

## 2026-12-30 • What changes the product decisions

### Direct workflows and research models

| System and primary evidence | Access, unit of work and budget | What to measure in Lean-Prover |
|---|---|---|
| [AX Prover](https://github.com/Axiomatic-AI/ax-prover-base) | AGPL-3.0 orchestrator. Its reported Claude Opus 4.5 attempt can use 50 iterations and a notebook. | Count every call, retry, tool execution and token inside a single pass. Check that the final diff preserves the target. |
| [Archon](https://github.com/frenzymath/Archon) | Apache-2.0 project agent and blueprint DAG. Its tested agent and model combinations are limited. | Recheck downstream modules after edits. Track stale approvals and cost across branches. |
| [Numina Lean Agent](https://github.com/project-numina/numina-lean-agent) | MIT agent built around Claude Code. File and batch workflows need a Lean project. Access to a model is a separate dependency. | Review natural-language intent, formal assumptions and project changes separately. Keep incremental review local. |
| [LeanCopilot](https://github.com/lean-dojo/LeanCopilot) | MIT Lean extension for model-assisted tactic and premise suggestions and search. | Compare goal-to-suggestion latency, offline availability and final replay rate, including suggestions that close only one goal. |
| [ReProver](https://github.com/lean-dojo/ReProver) | MIT retrieval-augmented research prover using LeanDojo data. Checkpoints and indexes have their own dependencies. | Restrict retrieval to accessible, earlier declarations. Report retrieval recall separately from end-to-end acceptance. |
| [DeepSeek-Prover-V2](https://github.com/deepseek-ai/DeepSeek-Prover-V2) | 7B and 671B variants. Decomposition and synthesized subproofs are central to training. Check the separate model licence. The [paper](https://arxiv.org/abs/2504.21801) uses a 658-problem Putnam denominator. | Evaluate decomposition on the development set. Reassemble the exact original file and count any missing subgoal as open. Our 672 imported statements cannot serve as that denominator. |
| [Goedel-Prover-V2](https://github.com/Goedel-LM/Goedel-Prover-V2) | [32B card](https://huggingface.co/Goedel-LM/Goedel-Prover-V2-32B) lists Apache-2.0. The authors distinguish standard and self-correcting modes at pass@32 on MiniF2F. | Report top-level attempts, diagnostic turns, aggregate usage and compiler time independently. |
| [Leanstral 1.5](https://mistral.ai/news/leanstral-1-5/) | Apache-2.0 weights. The announcement discusses pass@8 with 25k to 4M tokens per attempt. Its [model card](https://docs.mistral.ai/models/leanstral-1-5) marks `labs-leanstral-1-5` deprecated from 2026-09-29. The [Labs table](https://docs.mistral.ai/inference/labs) retires `labs-leanstral-2603` on 2026-06-30. | Do not default to either ID. The release’s free API offer and benchmark costs cannot determine a current price or availability. No live model list, account, alias, rate limit or successful inference was tested. |
| [Aristotle](https://docs.harmonic.fun/overview) | Authenticated hosted code and hardware verification with CLI, API and MCP. Its guide excludes Lean-only projects. A model of code enters the proof. A counterexample and a proof of negation are separate forms of evidence. | Separate the reviewed specification, assumptions, implementation and formal model. Require upload consent and an independent local check for a Lean proposal. |
| [AlphaProof Code](https://deepmind.google/blog/introducing-alphaproof-code/) | Research report on agent-assisted specification and implementation proofs. No generally usable matching Lean solver endpoint, redistribution grant or reproducible local cost established here. | Measure specification review and residual assumptions. Keep human interpretation outside the kernel verdict. |

### Tooling, foundations and evaluation

The links in the original tables below identify the projects reviewed again.
The following differences affect what the team should test.

| Role | Update and primary sources | Consequence |
|---|---|---|
| Foundation | [Lean](https://lean-lang.org/), the [4.33 manual](https://lean-lang.org/doc/reference/4.33.0/) and [Mathlib community](https://leanprover-community.github.io/) provide language, checker, package and library infrastructure. | Pin each revision. Record the selected compiler and checker binaries. Keep upstream attribution and the independence notice. |
| Independent comparison | The [comparator project](https://github.com/leanprover/comparator) documents migration to Lake starting at 4.35.0. [lean-eval](https://github.com/leanprover/lean-eval) is Apache-2.0 and separates trusted statements and submissions. | 4.33.0 remains our pin. Require an independently reviewed compatible setup and a separate trusted challenge build before advertising comparator support. Neither a scripted subprocess nor a version string qualifies. |
| Automation | [Aesop](https://github.com/leanprover-community/aesop) offers extensible rules and search with eager safe steps. [lean-smt](https://github.com/ufmg-smite/lean-smt) adds an external solver boundary. Both repositories list Apache-2.0. | Benchmark deterministic tactics under a fixed heartbeat and wall budget before inference. Account for external solver requirements and all axioms. |
| Search and training | [Loogle](https://loogle.lean-lang.org/) supports expression patterns. [LeanExplore](https://github.com/lean-explore/lean-explore) offers declaration search, with Apache-2.0 code. [LeanDojo-v2](https://github.com/lean-dojo/LeanDojo-v2) supports tracing, retrieval and training. | Compare local symbol, type and example retrieval on a fixed index. Log rank and index revision. Require consent before sending any private query to hosted search. |
| Service and protocol | [AXLE](https://axle.axiommath.ai/v1/docs/) exposes validation and transformation via web, Python and MCP. [Lean LSP MCP](https://github.com/oOo0oOo/lean-lsp-mcp) uses LSP. [Kimina](https://github.com/project-numina/kimina-lean-server) runs parallel REPL checks. | Test cancellation, diagnostic fidelity, revision reuse, bounded memory and cold starts. Hosted utility access and a persistent REPL alone do not establish independent replay or tenant isolation. |
| Editor and agent context | [lean-beam](https://github.com/leanprover/lean-beam) has moved upstream. [Lean4 Skills](https://github.com/cameronfreer/lean4-skills), llmlean and llmstep offer workflow or editor guidance. [leagent](https://github.com/leanprover/leagent) documents extraction of declarations and dependency closure. | Validate the actual client, working directory, permissions and receipt. Count a config or handshake separately from a proof. Compare CLI, GTK, MCP and ACP using identical seeded cases. |
| Education and collaboration | [leanblueprint](https://github.com/PatrickMassot/leanblueprint), [Paperproof](https://github.com/Paper-Proof/paperproof), [lean4web](https://github.com/leanprover-community/lean4web) and [Lean4game](https://github.com/leanprover-community/lean4game) address dependencies, proof trees, editing and teaching respectively. | Test keyboard navigation, goal changes, recovery and time to first checked proof. Separate an illustrated step from a live proof. |
| Adjacent proof assistants | [Rocq](https://rocq-prover.org/about), [Isabelle](https://isabelle.in.tum.de/) and [Agda](https://agda.readthedocs.io/) have distinct elaboration, proof and library environments. | Use them for interaction and pedagogy studies. No cross-system score transfer or shared trust claim. |
| Dataset versions | [MiniF2F](https://github.com/openai/miniF2F) has language-specific licences, including Apache for its Lean folder. [PutnamBench](https://github.com/trishullab/PutnamBench) evolves across years and provers. [ProofNet](https://github.com/zhangir-azerbayev/ProofNet) pairs informal and formal problems and lists MIT. [FLTEval](https://github.com/mistralai/FLTEval) provides an Apache-2.0 container-based evaluation harness. | Hash the exact local port, split, statement and harness. Check each imported problem’s attribution and allowed use. Measure human-reviewed intent on paired tasks. No assumption that a runnable container is a hosting boundary. |
| Open problems and authored corpora | [SorryDB](https://github.com/SorryDB/SorryDB) draws gaps from public repositories. [Formal Conjectures](https://github.com/google-deepmind/formal-conjectures), compfiles and formal-math include mathematical statements or challenges. | Pin the source and project state. Keep open problems, training examples, solved exercises and challenge answers separate. Do not import a solution into retrieval for its own evaluation. |

The review also retained UlamAI for proof context, qed for registry provenance,
anneal for explicit assumptions, turbo-lean for incremental compilation and
Formal-Verification-RSI for challenge isolation. The [anneal repository](https://github.com/google/anneal)
lists multiple licences. A single project-wide label would be insufficient for
reuse. UlamAI redistribution terms remain unconfirmed. Check the licence of
each component at the selected revision.

### Measurement contract and priority gaps

1. Freeze a development set, validation set and independently controlled holdout.
   Record the version and hash of every problem, exclusions, import failures and
   split before running. Tuning uses development and validation only.
2. Pin Lean, Mathlib, all Lake inputs, solver sources including local edits,
   checker versions, original statements, allowlisted axioms and replay profile.
   Require matched CPU/GPU, memory, thread count, time, heartbeat, token,
   attempt, retrieval and model limits for a comparison. Mark unknowns unranked.
3. Report attempted, independently proved, verified refutations, unresolved,
   unjudged, errors, cancellations, timeouts and missing rows separately.
   Use the frozen total as denominator. Report a single attempt separately from
   pass@k. Deduplicate across retries. Preserve each attempt’s cost, including
   failed calls, and disclose an unknown price whenever usage or rates are missing.
4. Retain exact proof text, statement, receipts, timestamps and hashes or label
   the unavailable items. Report latency distributions, peak memory, useful
   repairs and stale results as well as solve counts. Record a separate human
   decision for semantic alignment and release approval.
5. First close the real 4.33.0 replay and rejection gates. Then measure
   model-free development coverage and the retrieval and repair gaps. Only
   compare optional inference after consent, price, rate, cancellation and
   repeatability tests. Keep the holdout sealed until review.

The [published scores](https://lean-prover.org/benchmarks/) are historical.
MiniF2F test was reported as 126/244 (52%), previously 83/244 (34%).
The 108/108 curated suite informed development. The website’s 2026-12-23
development archive has 108 source files, no per-item receipts and no recorded
commit. Its SHA-256 is `2a426da9921750cd47312430031ce7fd6e9279704b05a06fbf70bd15da81e6fb`.
The local CLI `benchmark-results.json` records `6916d38` and has SHA-256
`9d3db8fa284ad49e9e18c58abcb35dca1065f8e8223a4036de70b01f0148b90c`.
The reports differ in 18 proof texts and 107 timings. Neither establishes a
current native score. The public held-out totals have no matching per-item
proofs in the website archive.

## Survey retained from 2026-12-23

### Provers and agents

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

### Tools for people and agents who write Lean

| Project | Licence | What it does best | In Prover |
|---|---|---|---|
| [lean-lsp-mcp](https://github.com/oOo0oOo/lean-lsp-mcp) | MIT | Tries several tactics at a place in one call | MCP tool `try_proofs` |
| [lean-beam](https://github.com/leanprover/lean-beam) | Apache-2.0 | Runs tactics in a file without changing it | How `fill` tries everything |
| [llmlean](https://github.com/cmu-l3/llmlean) | MIT | Prompts that know the project | The model sees the definitions a goal uses, from every file of the project |
| [LeanCopilot](https://github.com/lean-dojo/LeanCopilot) | MIT | Lemmas chosen for a goal | Lemma search by what a goal says |
| [llmstep](https://github.com/wellecks/llmstep) | MIT | Suggests the next step in the editor | Nothing beyond the above |
| [lean-smt](https://github.com/ufmg-smite/lean-smt) | Apache-2.0 | Hands goals to SMT solvers | Not taken: it needs a solver and a dependency in your project |
| [leanblueprint](https://github.com/PatrickMassot/leanblueprint) | Apache-2.0 | A graph of a large project: what is proved, what is ready to be proved | `prover status`: the gaps that most theorems wait for; `--map` draws the graph from the compiled project, without a blueprint to write |
| [paperproof](https://github.com/Paper-Proof/paperproof) | MIT | Shows how goals change through a proof | `prover steps`, as text |
| [lean4web](https://github.com/leanprover-community/lean4web) | Apache-2.0 | Lean in the browser | `prover prove --link` opens a proof there |

### Checking and serving

| Project | Licence | What it does best | In Prover |
|---|---|---|---|
| [comparator](https://github.com/leanprover/comparator) | Apache-2.0 | The judge of record, in a sandbox | `prover check --against` for daily use; for hostile files use `lake comparator` |
| [qed](https://github.com/stubbi/qed) | Apache-2.0 | A registry that records axioms and revisions | `check` reports file hashes, Lean version and package revisions |
| [anneal](https://github.com/google/anneal) | component-specific | A receipt of what is proven and what is assumed | The same report lists the axioms of every theorem |
| [turbo-lean](https://github.com/lfglabs-dev/turbo-lean) | MIT | Workers that keep Mathlib loaded | Lean stays open between checks |
| [kimina-lean-server](https://github.com/project-numina/kimina-lean-server) | MIT | The same for many clients at once | One pool for all workers of a run |
| [loogle](https://github.com/nomeata/loogle) | Apache-2.0 | Finds lemmas by pattern | `loogle_search`; our own index covers your project too |

### Problems and data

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

The current service and model access notes above supersede the December 23 descriptions.

### Results others report

These historical results use different budgets, models, datasets and Lean versions. They are unranked.

- [Goedel-Prover-V2-32B](https://github.com/Goedel-LM/Goedel-Prover-V2) reported 90.4% of MiniF2F with self-correction and 88.0% in standard mode at pass@32.
- [DeepSeek-Prover-V2](https://arxiv.org/abs/2504.21801) reported 88.9% of MiniF2F test.
- [AX Prover](https://github.com/Axiomatic-AI/ax-prover-base) reported 54.7% of PutnamBench with Claude Opus 4.5 at pass@1 with up to 50 iterations.
- SorryDB, 1,000 real gaps ([paper](https://arxiv.org/abs/2603.02668)): tactics
  alone 8.4%, one attempt of a strong model 7.8%, the same model with Lean's
  answers 27.1%, everything together 35.7%.

The last line shaped this project most: tactics and models solve different
gaps, and Lean's answers matter more than the number of attempts.

## Left out on purpose

- Extra unreviewed axioms and proofs judged by a model.
- Agents without limits on your machine.
- A local Loogle by default: its index takes 13 GB.
- A custom proof kernel. Comparator support on the 4.33.0 pin remains unqualified.

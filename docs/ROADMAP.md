# Roadmap

`lean-prover-cli` provides the free command line and interactive terminal.
`lean-prover-studio` provides the free desktop app for Linux and macOS.
`lean-prover-org-web` reads `leaderboard.json` and `benchmark-results.json`
when it is built. `lean-prover-studio-web` builds the Studio site.

## Done

**December 2026: Lean first, model second**

- Automation that calculates before it guesses: squares, quotients, recurrences,
  sums, congruences, logarithms, sets given by rules. Goals are taken apart when
  no single script closes them.
- Lemma search by what a statement says, over every lemma the file can see, ranked
  by what the proofs of similar theorems cite: the first 32 hold 62 of 100 lemmas
  that a human proof used, up from 34.
- A search in small steps for goals where there is nothing to calculate. It learns:
  what proved the other theorems of a file, or similar ones elsewhere, is tried on
  the new goal.
- `prover status`, `fill`, `check`, `disprove`, `shorten` and `steps` for any Lean
  project.
- Sketches: a model may leave steps open, and automation finishes them.
- Lean stays open between checks; three workers share one pool.
- The audit compares meanings, not texts. Benchmarks no longer count statements
  that nobody can prove, and training data no longer contains test problems.
- All 672 PutnamBench statements, with the official answers, compared with their
  originals by Lean; hints, context files, several models at once.
- `prover chat` works in any Lean project, with the Lean tools of the MCP server,
  asks before it runs a command or changes a file, and can go on later.
- An extension for VS Code: a lightbulb on every `sorry`. `/steps` in the terminal
  app shows what was left to prove after every line of the last proof.
- `prover status --map` draws a project: what is proved, what is missing, and what
  waits for it.
- A survey of 29 related projects: [LANDSCAPE.md](LANDSCAPE.md).

**Until September 2026**

- One engine behind all surfaces, the `tui/` and `cli/` packages, ports for tests,
  retry, ACP, per-problem results for the site, a page with documentation.

## Next

In the order in which they should pay off:

1. **Gaps in real projects.** Measured on theorems of Mathlib whose proof was taken
   out; next on [SorryDB](https://github.com/SorryDB/SorryDB), whose gaps nobody has
   closed yet. What stays open mostly needs a term that no lemma and no hypothesis
   gives: that is where a model should come in, with one step at a time.
2. **Geometry, and inequalities of degree four and more**, where guessing squares
   ends: sums of squares from a small semidefinite solver.
3. **The goals along a proof on the site**, as `prover steps` and `/steps` show them.
4. **`lake comparator`** as a second judge once the pinned Lean is 4.35 or newer.
5. **Model runs on the new engine.** The leaderboard entries are from August, from
   before all of this.

## Not planned

- A judge of record of our own, a local Loogle, axioms allowed by default,
  proofs judged by a model: see the end of [LANDSCAPE.md](LANDSCAPE.md).
- A new Lean toolchain or a fork of Mathlib.
- JavaScript frameworks on the site.

## The play after it works

1. Run the trivial tier → post the score publicly (X/HN/Lean Zulip)
2. Iterate the loop, climb the tiers in public
3. At ~60–70/100 you have a credible result → talk to FutureHouse,
   Harmonic, Sakana, frontier-lab math teams
4. Branch: job offer, seed round, or productize (proof-checking API)

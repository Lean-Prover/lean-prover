# Comparing tactic orderings

In a checkout with the pinned Mathlib project prepared, run

```bash
prover compare-search benchmark/projects/geometry-inequalities.lean --attempts 4 --seconds 10 > comparison.json
```

The file contains two identities about vectors and distances in real inner product spaces, a quartic inequality and a sextic inequality. All four are local regression problems. The baseline tries `ring`, `linarith`, `nlinarith` and `positivity`. The guided ordering starts with tactics selected from the goal. It can expand real squared norms and distances as inner products. For some higher-degree polynomials it reconstructs the square of a polynomial and supplies that nonnegativity witness to Lean. The same generators are used by ordinary gap filling. The additional `benchmark/projects/shifted-square.lean` regression covers a centered distance identity and a quartic whose square expansion leaves a positive constant remainder.

Both orderings see the same goals, try one candidate at a time, and stop at a successful tactic. The attempt count and load-adjusted per-tactic limit are shared. Elapsed search time excludes initial project startup and the subsequent whole-file checks. The generated JSON includes the toolchain, dependency revisions, candidate lists, attempt durations and replay source.

Both CLIs report `attempts_used` for each ordering. In ordinary serial search this counts entries in the per-gap timing maps, including unsuccessful attempts. The inspector returns just the winner in its solution list. In `--explore` mode the count comes from the search trace. The cap is per gap. A timing is evidence of a completed tactic call, never proof of its success.

`closed` counts tactics that solved individual gaps. `verified` counts only that ordering’s closures whose declaration name matches a theorem in the original reference and whose complete source passed statement comparison, the axiom audit and kernel replay. A proof-valued definition or a gap with an unknown owner earns no theorem credit. Two gaps in one theorem can contribute two closures.

`shared_replay` says another ordering supplied a missing proof for replay. Only the original closures receive credit. `completed_targets` lists distinct names from credited gaps when the ordering supplied every proof itself. This list is empty on a shared replay. If all orderings miss the same gap, no replay is available. The report is for comparing strategies on local development inputs. It supplies no held-out solve rate. No model is invoked.

The command checks the base file and observed local dependencies again before returning. If they changed, run the comparison again. A proposal contains the original source digest for review. Applying it needs separate approval and fresh verification.

## Bring an agent's candidates

For a file with one tactic gap on line 2, save the following as `candidates.json`.

```json
{"agent-a":{"2":["rfl","simp"]},"agent-b":{"2":["omega","grind"]}}
```

```bash
prover compare-search Demo/First.lean --attempts 2 --candidates candidates.json
```

Use one entry per gap line and exactly the selected number of distinct candidates per entry. Each gap needs its own line and one proposition. Candidate scripts longer than 2,500 characters and tactics ending in a question mark are excluded because the ordinary solver grants them extra time. Use trusted inputs or an isolated environment. Lean can execute code while checking proofs. The comparison covers submitted tactics. It does not measure how much model work, training or search went into producing them.

## Continue a partial proof

In a trusted Lake project save this example as `Chain.lean`.

```lean
theorem chain (P Q R : Prop) (f : P → Q) (g : Q → R) (h : P) : R := by
  sorry
```

```bash
prover call try_proofs '{"path":"Chain.lean","line":2,"search":"beam","proofs":["apply g"],"attempts":8}' --offline --no-model > chain.json
prover review chain.json
```

Lean returns the goal `Q` after `apply g`. The prover can extend that script with `apply f`, then `assumption`. Pass the same arguments to `try_proofs` through MCP, RPC or an SDK. Omit `proofs` in search mode to use local starting tactics. Omit `search` to try each supplied tactic independently.

| Search mode | What happens after a partial result |
| --- | --- |
| `best_of_n` | Test the next complete candidate in the supplied order. Stop on the first success. |
| `beam` | Keep up to `beam_width` distinct states at each depth, preferring fewer and shorter printed goals. Extend the retained scripts in turn. |
| `sketch` | Preserve the opening script, such as `refine ⟨?_, ?_⟩`. Try solving multiple holes together, then try tactics for the first open goal. |

Each attempt checks a full script from the original gap. A repeated script or repeated printed goal state is skipped. Printed goals may hide differences between states, so pruning can miss proofs. The search is a bounded heuristic. The tool accepts 1–24 attempts (default 8), a beam width of 1–8 (default 2), and 1–120 seconds per attempt before load adjustment (default 10). It requires a single proposition and one gap on the selected line. Pass the saved file's `base_sha256` to catch stale requests.

Check `result.termination` for `closed`, `attempt_limit`, `exhausted` or `cancelled`. Each result row gives an attempt number, its parent, the full script and any remaining goals or error. A closed gap yields a proposal with the source and diff. The file stays unchanged and `verified` stays false until a separate whole-file review. Other gaps can still prevent approval.

## Compare all five strategies

Copy [the three small examples](../benchmark/projects/proof-steps.lean) into a trusted Lake project with Lean 4.33. Run these commands in that project.

```bash
prover compare-search proof-steps.lean --explore --attempts 8 --seconds 5 > comparison.json
prover compare-search proof-steps.lean --explore --attempts 8 --seconds 5 --proposal beam > proposal.json
prover review proposal.json
```

The baseline and guided orderings use the same sequential evaluator as the three additional modes. The cap is per gap per strategy. Each arm stops at its first closure. The report lists actual attempts, timings, proof trees, and distinct whole-file replays. A strategy can export a proposal only if it independently solved every gap and passed replay. An incomplete strategy exits with code 1 when selected for export.

With `--explore`, use `--candidates` to supply your own `beam` or `sketch` starting scripts, one to the attempt limit per gap. For `best_of_n` and custom labels, supply exactly the attempt limit per gap. The CLI comparison supports at most eight attempts per gap. These trials compare Lean work with the same caps. Model inference and its cost are outside the measurement.

# Local experiments

Both commands print JSON and run without model access. Use a trusted Lean project with the matching Mathlib build. `PROVER_LEAN_DIR` can point to a prepared project. Lake uses the project's build configuration. Run `prover doctor` for a local setup check.

## Learn a tactic ordering

From the prover checkout, select a new output filename and run

```bash
export PROVER_OFFLINE=1 PROVER_NO_MODEL=1 LEAN_NUM_THREADS=2
sha256sum corpus/lean_proved.jsonl
prover tactic-ranker train corpus/lean_proved.jsonl --out ranker.json
prover tactic-ranker suggest ranker.json 'theorem add (x y : Nat) : x + y = y + x'
```

Training accepts JSONL with `statement` and `tactic` fields. This pilot covers a single binder group of one to six lower-case, single-letter variables over Nat or Int. It handles a small arithmetic grammar and a fixed list of single tactics, including `ring`, `omega` and `simp`. The trainer skips unsupported records, normalizes parameter names, and keeps the first supported proof per normalized statement. It recompiles the selected examples together in Lean. A failed verification stops training and leaves the destination untouched.

For reproducibility the trainer sorts the goals by SHA-256 and holds out every fifth goal, starting with the first. It trains a multinomial naive Bayes classifier on the rest. The output file contains token counts, class counts, a digest of the checked Lean source and evaluation metrics. No neural model, accelerator or model download is involved.

`top_1_matches` counts exact matches to the recorded tactic among the held-out goals. `baseline_matches` uses the most frequent training tactic for all goals. Several tactics may solve the same theorem. These figures evaluate imitation of the recorded choice. Check each suggestion in Lean before accepting a proof.

### Local measurement

On 26 December 2026 the commands above ran with Lean 4.33.0 and the checkout's Mathlib v4.33.0 project. The corpus contained 109 records. These hashes identify the exact input and generated Lean batch.

| Artifact | SHA-256 |
|---|---|
| `corpus/lean_proved.jsonl` | `310f80e523e0e8cbd98e1b23e58037ef2edaf155c6be6024573623b16166c0bf` |
| Checked Lean batch | `454ba005ad8f720c507caed2902186122f25ef7878a2f96d3bad95f7c5b60ec1` |

Lean checked 23 arithmetic examples. The filter skipped 86 records. The classifier trained on 18 examples and matched the recorded tactic on **1 of 5** held-out goals. Always suggesting `simp` also matched **1 of 5**. For the addition example above, the ordering was `simp`, `omega`, `ring`, `rfl`.

This tiny split showed no improvement over the baseline. Similar theorem families can occur on both sides of the split. The run measured neither proof success rates nor performance on an external benchmark.

## Check a small Python integer function

Save this single function in `square_inc.py`.

```python
def square_inc(x: int) -> int:
    return (x + 1) * (x + 1)
```

Supply an independent expected result in the same arithmetic language.

```bash
prover verify-function square_inc.py --spec 'x*x + 2*x + 1'
prover verify-function square_inc.py --spec 'x*x + 2*x'
```

In the same local run, Lean verified the first translated contract for every integer. For the second, it checked the counterexample `x = 0`, where the function returns 1 and the specification expects 0.

The input must contain one undecorated function with one to six ordinary parameters, all annotated `int`, an `int` result, up to six assignments to fresh local names and a final return statement. The specification uses only the original arguments. Each local becomes a typed integer binding in Lean. Expansion of repeated local references is bounded. Expressions support parameters, integer literals below one billion, parentheses, unary minus, addition, subtraction and multiplication. The combined inputs are limited to 8,192 characters and 128 syntax nodes. Calls, effects, branches, defaults and loops are excluded.

The translator reads the Python syntax tree without executing the function. It maps positional parameters to `v0`, `v1` and so on, and treats inputs as mathematical integers. The result includes the generated Lean source and the digest of the input source for review. Trust in the translation and the expected result remains with the reviewer. The result makes no claim about Python subclasses, overloaded operators, resource exhaustion or other programs.

| Result | Exit | Meaning |
|---|---:|---|
| `verified translation` | 0 | Lean checked the equality for all integer inputs with `ring`. |
| `counterexample` | 1 | Lean checked an inequality at the reported input with `decide`. |
| `unverified` | 1 | No checked result was obtained. Inspect the diagnostics. |
| `invalid input` | 2 | The program or specification falls outside the supported subset, or setup failed. |

Candidate counterexamples come from the Cartesian product of 0, 1, −1, 2 and −2. The absence of a witness in that range never counts as a proof.

## Use and evaluate the trained ranker

```bash
echo '{"statement":"theorem probe (x : Nat) : x + 39 = 39 + x"}' | prover tactic-ranker serve ranker.json
prover compare-search ranked.lean --ranker ranker.json --attempts 4 --seconds 5
```

The first command starts a local JSON-lines process. It returns unverified suggestions, one response per line, and exits on EOF. For the comparison, copy `benchmark/projects/ranked.lean` into a built Lean project. Use the path to the trained model from that folder. The comparison rejects matches to recorded normalized training goals and compares the trained ordering with a frequency ordering under the same attempt cap. The model digest and Lean replays appear in the JSON. Use trusted ranker files. The overlap check covers exact normalized goals, without ruling out similar theorem families.

Both orderings solved the four included examples with four attempts available per goal. This small regression set showed no advantage over frequency ordering.

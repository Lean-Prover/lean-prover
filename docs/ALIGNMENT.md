# Review a proposed theorem before proof search

A Lean statement may compile while changing an assumption or the scope of a quantifier. Compare the proposed theorem against the source passage before accepting it. The review command can read a local draft or the structured output of an agent. It runs no Lean code, sends no model request and writes nothing unless you explicitly save a project.

## Compare a draft with the original passage

For example, put one proposed theorem in `small.lean`.

```lean
theorem small {α : Type} [PartialOrder α] (x y z : α) (h : x ≤ y) : y ≤ z → x ≤ z := by sorry
```

```bash
passage='In a partial order, if x ≤ y and y ≤ z, then x ≤ z.'
prover formalize "$passage" --review small.lean
```

The review lists the implicit type `α`, the `PartialOrder α` instance, the three variables and the named assumption `h : x ≤ y`. It also identifies the implication premise `y ≤ z` and conclusion `x ≤ z`. Check the order on the variables and both assumptions. A total order would add a restriction absent from the original claim.

You can supply notes or LaTeX as the passage. A draft can be a single named theorem or lemma, with no proof or a `sorry` placeholder. One fenced Lean block is also accepted. To inspect a saved JSON response or read from standard input, use one of these forms.

```bash
prover formalize --review proposal.json
prover formalize --review - --json < proposal.json
```

A JSON draft needs a string `statement` and can include `original`, `warning`, and `statement_sha256`. A structured agent response may wrap those fields in `result` or `structuredContent`. Every review recomputes the breakdown and digests. Supplied proof and compilation claims carry no authority. A text review returns `compiled: null` and `proved: false`.

For a new model-generated translation, run `prover formalize "$passage" --json > proposal.json`. This form sends the passage to the configured model and checks the draft with Lean. It can incur charges. Inspect the result with `--review` before saving.

## Review definitions that the theorem uses

Read the bodies of the definitions as well as the final proposition. For example,
consider two possible specifications for `theorem alpha : reviewed_count = 0`.

| Reviewed definition | What a proposed value of `0` means |
|---|---|
| `def reviewed_count : Nat := sorry` | The whole value is an explicit exercise. The candidate must still prove `alpha` against this specification. |
| `def reviewed_count : Nat := Nat.succ (by sorry)` | The successor is part of the problem. Replacing the definition with `0` removes that constraint and must fail comparison. |

The checker conservatively permits filling a whole value only when the Lean
inspector recognizes the entire elaborated body as a non-synthetic placeholder
in a written definition. A hole under a binder, inside a term or applied to
another argument cannot authorize a new body. The type must still match.
The inspector uses [Lean's placeholder recognizer](https://github.com/leanprover/lean4/blob/v4.33.0/src/Lean/Meta/Sorry.lean#L136-L143)
and [its explicit versus synthetic classification](https://github.com/leanprover/lean4/blob/v4.33.0/src/Lean/Util/Sorry.lean).
This check cannot infer a person's intended constraints. Finish or revise an
ambiguous specification under human review, approve its new digest and verify
again. Recheck older results involving unfinished definitions before relying on
them. Neither example above is a proof receipt.

## Confirm a private project task

Use the full **Review SHA-256** printed for the passage and theorem you accepted. Enter it manually after checking the review. The following commands use a shell variable holding your chosen review digest.

```bash
prover formalize "$passage" --review small.lean --save-project plan.json --confirm "$REVIEW_SHA256"
prover project plan.json --plan --offline --no-model
```

For a saved JSON proposal, use `prover formalize --review proposal.json --save-project plan.json --confirm "$REVIEW_SHA256"`. Saving requires a new filename. The manifest stores a single private task and retains the original passage as local metadata. The plan command prints the task graph without proving anything. Once ready, run `prover project plan.json --offline --no-model` for Lean automation alone.

The two digests have different jobs.

- `review_sha256` covers the original passage, proposed Lean text and warning, each stripped of outer whitespace. Changing any of them before saving requires fresh confirmation.
- `statement_sha256` pins the stripped Lean declaration inside the project task. The project loader rejects changes to the declaration that leave its pin stale.

These digests detect mismatches. Anyone able to edit a manifest can also replace its digests. Keep the reviewed copy in trusted storage.

## Limits

The breakdown uses source syntax. It handles grouped binders, implicit parameters, instances, common universal quantifiers and top-level implications. Named premises are suggestions. Lean can infer variables or interpret notation differently, and custom predicates may appear only in the binder list. Check the full declaration, especially under negations, existential quantifiers and equivalences. For unsupported syntax, review the declaration manually. A successful text review gives no evidence that Lean accepts the statement or that its meaning matches the passage. Only run proof search in a trusted workspace.

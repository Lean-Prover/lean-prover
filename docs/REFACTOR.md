# Lean refactoring previews

Use the `refactor` tool from the project workspace. It reads a saved Lean file,
compiles scratch copies in the same Lake project and returns the proposed
`source`, a unified `diff`, the original `base_sha256` and `written: false`.
The file stays unchanged. Pass `base_sha256` back to reject a stale request.
Treat the original and any inline source as executable Lean code.

```json
{
  "path": "Demo/Results.lean",
  "action": "extract",
  "declaration": "Sample.result"
}
```

Use a fully qualified declaration name or a unique suffix. Supported
files can have indented declarations, nested namespaces, sections,
variables, universe declarations, open commands and docstrings. Lean
checks the source ranges before Prover edits them. Named theorem edits
require an explicit statement ending in `:=` and allow multiline signatures.
A same-line `@[simp]` prefix is supported. Other attributes, strings, quoted syntax, tabs and complex statements with
embedded assignments are unsupported. Review comments and whitespace
in the diff.

| Action | Scope |
| --- | --- |
| `extract` | Keep one declaration or a comma-separated selection and transitive local dependencies, including constants used in proof terms. Preserve imports and context commands. See `included` for the resulting names in source order. |
| `factor` | Supply a fresh `new_name`. Move a typed `have` proof or a tactic gap to a helper theorem and replace its proof with a call. See the examples below. |
| `rename` | Supply a fresh `new_name`. Change a theorem name and its references. The compiled dependency graph identifies callers. Prover asks Lean's language server to resolve repeated references and accepts edits in this file only. |
| `normalize` | Set the keyword to `kind` (default `theorem`, or `lemma` where supported) and trim extra spaces. |
| `merge` | Pass a second complete file in `source` and omit `declaration`. Both files must compile independently with identical imports and disjoint declarations. |
| `exercise` | Replace one proof with `by sorry`. Save the returned source separately. The result lists `intentional_gaps` and always reports `ok: false`. |
| `repair` | For one failing tactic line, try reflexivity, assumptions, simplification or decidability. Optionally pass a single replacement tactic as `proof`. The original diagnostics are included. |

A local definition can be passed to a helper as an explicit argument. If the proof needs to unfold that definition, Lean can reject the generalized helper. Review the preview before using it.

## Factor a local fact

For this example, use a file in a built Lake project.

```lean
namespace Logic
  section
    variable (P Q : Prop)

    theorem applyTwice : P → (P → Q) → Q := by
      intro hp hpq
      have result : Q := by
        exact hpq hp
      exact result
  end
end Logic
```

Select the local fact by appending its name to the theorem name.

```sh
prover call refactor '{"path":"Demo/Results.lean","action":"factor","declaration":"Logic.applyTwice:result","new_name":"applyOnce"}' --offline --no-model
```

The helper takes `P`, `Q`, `hp` and `hpq` as arguments. Prover reads the local
context at the selected tactic, keeps the referenced hypotheses and the
earlier variables needed by their types, and gives the helper its own
proof. Tactics such as `assumption` can use unnamed evidence, so Prover
conservatively includes the full context in those cases. Check
`factor.captured` for the explicit argument names. A declaration with no
suffix selects the first typed `have`. Ambiguous names, shadowed
hypotheses and local definitions may require a simpler proof first.

If the last two tactics were replaced by a single `sorry`, use
`"declaration":"Logic.applyTwice:sorry"` and
`"proof":"exact hpq hp"`. The optional proof takes one tactic without
the `by` introducer. Prover tries basic tactics if the proof is omitted.
An unresolved gap anywhere in the resulting file prevents verification.

## Review the result

Inspect `ok` and `check.findings` before using any preview. An unsupported
input or failed preparation returns an `error`. A candidate that fails
verification can still have a diff. Verification compares elaborated
statements and definitions, audits proof dependencies for gaps and unexpected
axioms and runs kernel replay when available. For repair, the reference
retains the original statement and temporarily omits the broken proof.
Pass the returned `repair_declaration` with the candidate and its original
digest to `review_patch` to reconstruct this reference during review.
Checks cover the resulting file, including its local callers. To check built importers, run
`prover review repair.json --dependents` on the saved repair preview. See
[project review](PROJECTS.md#checking-dependents-and-repairs) for its scope.

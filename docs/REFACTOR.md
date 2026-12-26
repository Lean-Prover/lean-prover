# Lean refactoring previews

## Rename a theorem across built modules

In a trusted Lake project, first build every target you want checked. Use the
file that declares the theorem, its full Lean name and a new short identifier.
For example, if `Demo/First.lean` declares `Calc.leftSide`, run

```sh
lake build
prover rename Demo/First.lean Calc.leftSide zeroPlus
```

Review the diffs, including modules with no text changes. To write, repeat
the command with `--apply REVISION`, substituting the digest from the preview.
The CLI repeats verification, matches the revision and checks write permissions
before replacing files. It attempts to restore earlier files if a later write
fails. Run `lake build` again after applying. Add `--json` for structured output.

Agents can request the same preview via MCP, RPC, Code Mode or the CLI.

```sh
prover call refactor '{"action":"rename_project","path":"Demo/First.lean","declaration":"Calc.leftSide","new_name":"zeroPlus"}' --offline --no-model
```

The result contains `files` with per-module diffs and checks, a `revision`
and `written: false`. This action accepts an optional `base_sha256` for the
declaring file. Only the CLI rename command accepts approval. Do not submit
one file from a rename as a standalone patch.

Prover follows the local import graph from a successful standard
[Lake build](https://lean-lang.org/doc/reference/latest/Build-Tools-and-Distribution/Lake/).
It regenerates Lean's [reference index](https://lean-lang.org/doc/api/Lean/Server/References.html)
from saved files. A [rename range](https://lean-lang.org/doc/api/Lean/Server/Watchdog.html#Lean.Server.Watchdog.handleRename)
can include the namespace. Prover checks the [UTF-16 positions](https://lean-lang.org/doc/api/Lean/Data/Lsp/Utf16.html)
and changes just the final name. It stages modules in import order, checks the
original specifications allowing only the requested theorem name to change,
and requires kernel replay. It then uses fresh references to reverse the edit
in memory. A call captured by a local variable fails this check even when
the proof still compiles.

Scope is named theorems and lemmas with simple identifiers in the built
project, using Lean 4.33 reference index version 5. Unbuilt targets, other
packages, editor buffers and names constructed dynamically are outside the
check. Build all relevant targets first. Ambiguous ranges, stale builds,
unsupported syntax and changes to other declarations' types can block a
rename. No model is required. Project Lean and Lake code runs locally.

## Format a Lean file

Use `prover format` for a read-only diff. Limit it to one declaration with
`--declaration Calc.leftSide`. If you omit the namespace, the suffix must
identify exactly one declaration in the file.

```sh
prover format Demo/First.lean --width 88
prover format Demo/First.lean --width 88 --json > layout.json
prover review layout.json --dependents
```

After inspecting the diff, use `prover review layout.json --dependents --apply`
to approve it. Rebuild with Lake to refresh the project's compiled modules.
The usual single-file review is also available without `--dependents`.

For CI, `prover format Demo/First.lean --check` exits 0 for a clean file,
1 for a verified change and 2 for an error or failed verification. Use the
same width for preview and CI. The preferred width defaults to 100 and can
range from 40 to 160. Long tokens or comments may exceed it.

Agents can request the same proposal through `refactor`.

```sh
prover call refactor '{"path":"Demo/First.lean","action":"format","width":88}' --offline --no-model
```

Lean formats declaration commands in their original environments. Prover
preserves text between commands, including imports, namespace boundaries and
comments. It reparses the entire result and checks syntax trees and comments
attached to tokens. The final file must compile, match the original declarations,
pass the axiom audit and replay in the kernel. A failed check blocks approval.
The result reports the number of declaration commands examined in `declarations`
and the original starting line of each changed command in `changed_lines`.

This action needs a saved file with named declarations, working imports and
consistent LF or CRLF endings. It supports strings, docstrings and attributes.
Lean's formatter can decline custom syntax. Since the whole file is checked,
even a gap outside the selection can prevent verification.

## Other single-file previews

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

Use a fully qualified declaration name or a unique suffix. For the actions below other than `format`, supported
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
| `format` | Format declarations with Lean and verify the file. See [formatting](#format-a-lean-file) for the CLI and review flow. |
| `normalize` | Set the keyword to `kind` (default `theorem`, or `lemma` where supported) and trim extra spaces. |
| `merge` | Pass a second complete file in `source` and omit `declaration`. Both files must compile independently with disjoint declarations. Use simple imports, one per line. Every import of the second file must already appear in the destination. Import comments are retained. |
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

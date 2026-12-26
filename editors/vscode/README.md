# Prover for VS Code

Works next to the Lean 4 extension, on `sorry`s in your own files.

- On a `sorry`, use the lightbulb to fill the gap, look for a counterexample,
  find relevant lemmas or choose a tactic Lean accepted for the current goal.
  Place each `sorry` on its own line for suggestions. **Try a tactic at this gap**
  checks your own one-line tactic. Select a lemma to have Lean try it, then
  review the proposed line before inserting it. Press Escape to leave it unchanged.
  Full lemma signatures and unsuccessful tactics appear in the Prover output channel.
- In the command palette, search for **Prover** to fill all gaps, check the file,
  shorten a proof, inspect proof steps and goals, or show the project map.

Prover saves the file before inspecting it. Tactic suggestions, lemma lookup and
proof steps use Lean locally with model access disabled. Select a tactic to apply
it as one undoable change. Prover checks the editor version and the file on disk
before inserting the replacement.
Use **Check this file** to audit the whole file after finishing other gaps. A false
statement gets underlined, with its counterexample. A gap that stays open comes with
lemmas that may help.

## Install

1. Install Prover, so that `prover version` works in a terminal.
2. In VS Code, open the command palette and choose
   **Developer: Install Extension from Location...**, then this folder.

If VS Code does not find `prover`, set `prover.command` to its full path, such as
`/home/me/lean-prover/.venv/bin/prover`. By default the extension uses Lean automation alone.
Enable `prover.useModel` in your machine settings to let Fill send unresolved
goals and surrounding code to the configured provider.

There is nothing to build, and it uses no other packages. `node --test` runs its tests.

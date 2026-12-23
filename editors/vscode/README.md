# Prover for VS Code

Works next to the Lean 4 extension, on `sorry`s in your own files.

- The lightbulb on a `sorry`: **Fill this gap with Prover**, or **Look for a
  counterexample with Prover**.
- In the command palette, under "Prover": fill all gaps of a file, check it, shorten
  the proof at the cursor, show a map of what the project still has to prove.

What Prover finds is one change that you can undo. It is only made when Lean accepts
the whole file with it, and when you did not edit the file in the meantime. A false
statement gets underlined, with its counterexample. A gap that stays open comes with
lemmas that may help.

## Install

1. Install Prover, so that `prover version` works in a terminal.
2. In VS Code, open the command palette and choose
   **Developer: Install Extension from Location...**, then this folder.

If VS Code does not find `prover`, set `prover.command` to its full path, such as
`/home/me/lean-prover/.venv/bin/prover`. With `prover.useModel` off, only Lean's own
automation is used, also when a model is set up.

There is nothing to build, and it uses no other packages. `node --test` runs its tests.

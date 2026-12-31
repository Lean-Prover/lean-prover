# Run Lean Prover locally

Extract the archive and open the `lean-prover-local` directory. The packages include the CLI, terminal app, Python SDK, MCP and ACP servers, Node client, VS Code extension, static site and private workspace viewer. All proof examples below run without a model or API key.

## Check and install

Use a POSIX shell, Python 3.11 or later and the pinned Lean 4 toolchain with Lake. The checksums detect changes to the packages. Keep the original manifest for comparison.

```bash
(cd dist && sha256sum -c SHA256SUMS)
python3 -m venv .venv
. .venv/bin/activate
wheel=$(echo dist/lean_prover-*.whl)
python -m pip install "${wheel}[tui]"
prover version
prover init --demo
cd prover-demo
lake build
prover connect mcp --offline --check-file Ready.lean
prover connect acp --offline --test
```

Pip needs the Python dependencies available locally or from a package index. Elan can download the toolchain specified in `prover-demo/lean-toolchain`. Lake prints two expected warnings for the unfinished proofs. This demo needs no Mathlib download. For the full Mathlib starter, use `prover init --dir my-project` from a parent directory and follow the printed commands.

## Try a proof project

From the demo directory, run a two-worker project and inspect the staged review.

```bash
prover project Demo --fill --workers 2 --check-merged --max-model-calls 0 --offline --no-model
prover review --project prover-project.json --dependents
```

The preview leaves the source files intact. To approve the changes to this demo, append `--apply` to the review command, then run `lake build`. Use `PROVER_OFFLINE=1 PROVER_NO_MODEL=1 prover` for the terminal interface. For a coding agent, `prover connect mcp --offline` prints a launch configuration. The project and its build scripts must be trusted.

## Use the other packages

Return to the extracted bundle directory with the virtual environment active.

- **Node 20+** — Run `npm install --offline --no-audit --no-fund ./dist/lean-prover-client-*.tgz` in a Node project, adjusting the path to the archive. Use `import { ProverStdio } from "lean-prover-client/stdio"`. The compiled client has no runtime npm dependencies.
- **VS Code** — Extract `dist/lean-prover-vscode.zip`. Run **Developer: Install Extension from Location...** and choose the inner folder containing `extension.js`. Set `prover.command` to the installed executable if it is outside VS Code's PATH.
- **Web workspace** — Extract `dist/lean-prover-web.zip`. To view a trusted demo on a machine that permits loopback connections, run the following command from the bundle directory. Keep the private URL it prints local.

```bash
python3 -I -B lean-prover-web/scripts/workspace.py "$PWD/prover-demo" Demo --check-setup
python3 -I -B lean-prover-web/scripts/workspace.py "$PWD/prover-demo" Demo
```

The first command checks the CLI, tool catalog and two pinned files without a server. The second opens the workspace on loopback. The static site alone is in `lean-prover-web/dist/`. The private viewer needs its Python launcher for Lean actions. No cloud deployment is required.

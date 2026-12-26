# Connect and check two independent clients

The Python example uses the MCP SDK over stdio. The Node example speaks the prover's native JSON-lines protocol. Both launch the installed `prover` executable in a trusted Lake project. Defaults are offline and model-free. Lean and Lake can execute project code. Review unfamiliar sources or isolate the project before running these checks.

## Setup

Use a Python 3.12 environment with Lean-Prover on PATH, the project's Lean toolchain and Node 20 or newer. The examples were checked with Node 22 and Python MCP 2.3.0. The MCP package is optional for other interfaces.

```bash
python -m pip install 'mcp==2.3.0'
```

In the repository, run the following from its root. The Node client has no runtime dependencies beyond Node and the installed CLI.

```bash
(cd clients/typescript && npm ci && npm run build && npm test)
```

The downloadable bundle already includes compiled JavaScript in `lean-prover/clients/typescript/dist`. Skip the build there. From the directory containing `clients`, set the example path.

```bash
export CLIENTS="$PWD/clients"
```

## Verify a proof

Start in an existing trusted project after building its imports. In the generated demo, run the following after accepting the two proofs and rebuilding. The first two commands exercise each integration separately. The third repeats both checks and compares the evidence.

```bash
python "$CLIENTS/mcp/check.py" Demo/First.lean Spec/First.lean
node "$CLIENTS/typescript/check.mjs" Demo/First.lean Spec/First.lean
python "$CLIENTS/compare.py" Demo/First.lean Spec/First.lean
```

The paired check requires a separate specification in the workspace. It verifies the file digests before and after each pair, checks both receipts, compares the advertised tool names and compares the full Lean reports except elapsed time. Both integrations use the same Lean verifier. This checks client interoperability and consistency.

| Exit | Interpretation |
|---|---|
| 0 | The clients agree, the file matches the specification, Lean replayed it and there are no findings. |
| 1 | Both clients agree that verification failed or replay is missing. Inspect `check.findings` and `check.replayed`. |
| 2 | The clients disagree, inputs changed or the check could not run. Inspect `error`. |

For a negative control, create a separate `Changed.lean` containing `theorem leftSide (n : Nat) : n = n := by rfl`. This is a valid theorem with a different statement. Run the comparison on `Changed.lean Spec/First.lean`. Expect exit 1 and a `statement` finding.

## Continuous integration

Add this step to a trusted job after installing the clients and toolchain. Adjust both relative file names to your project. Keep the specification under independent review. For submissions from untrusted contributors, use an isolated runner with no secrets and obtain the specification and client code from a trusted revision.

```yaml
- name: Check proof through MCP and native RPC
  run: |
    lake build
    python clients/compare.py Demo/First.lean Spec/First.lean > comparison.json
```

Each check launches two local processes in sequence. A timeout or transport failure blocks approval. Keep reports private when absolute project paths, theorem names or diagnostic excerpts are sensitive. See the [Node client](typescript/README.md) for persistent sessions and [agent integrations](../docs/AGENT-INTEGRATION.md) for other editors and hosts.

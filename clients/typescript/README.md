# Lean Prover client for Node

The archive includes TypeScript source, compiled CommonJS, type declarations and a local example. Use Node 20 or newer. The compiled client has no runtime dependencies. From the extracted directory run `node dist/test.js` to test it with in-memory responses. This test uses no network or Python service.

The combined local build produces `dist/lean-prover-client-<version>.tgz`. Install it into a Node project with `npm install --offline --no-fund --no-audit /path/to/dist/lean-prover-client-*.tgz`. You can use the compiled modules directly after installation.

## Use all tools through standard input and output

The local client starts a single `prover rpc` process in a trusted workspace. It requires the installed CLI and Lean toolchain. It defaults to `--no-model --offline` and needs no HTTP service, open port or service token. Existing tool permissions apply. Lean can execute code during compilation. Keep untrusted projects isolated.

From a built project run `node /path/to/clients/typescript/check.mjs Demo/First.lean Spec/First.lean`. Exit 0 requires a clean replay. A negative result exits 1 and a client failure exits 2. The example checks the original file identities and bytes again before accepting a reply. Supply two separate files. A single path selects a file snapshot without a separately approved specification.

For the inner response from a fresh local `check_file` call, use
`matchesTheoremReply(check, sourceHash, specHash)`. Compute both hashes before
the call and check them again afterwards. The helper requires Lean 4.33.0,
the standard axiom policy, the named theorem, module and replay identities.
Its checks for consistent evidence cannot grant trust to imported JSON.
Use `historical(record)` when reopening a saved report and run a fresh check
against a separately approved specification.

Install this compiled folder with `npm install --install-links --offline /path/to/clients/typescript`. From an ES module, try the following.

```js
import { ProverStdio } from "lean-prover-client/stdio"

const prover = await ProverStdio.connect({ workspace: process.cwd() })
try {
  console.log(prover.tools.map(t => t.name))
  const reply = await prover.call("check_file", {
    path: "Demo/First.lean", against: "Spec/First.lean"
  })
  if (!reply.ok) throw new Error(reply.error)
  const report = reply.result
  console.log(report.findings)
  if (report.ok !== true || report.replayed !== true) process.exitCode = 1
} finally {
  await prover.close()
}
```

Each connection discovers the live tool catalog. TypeScript imports `StdioArguments` from the same subpath. The outer `ok` describes tool execution. Check the proof result separately. The client supports up to 32 outstanding requests with numeric IDs. The server executes them sequentially. Each request has a default 15 minute deadline including queue time. Set `timeoutMs` when connecting to change it. The third argument to `call` accepts an AbortSignal. Once dispatched, aborting or timing out one request closes the entire session and rejects outstanding calls. Start a new session to continue. Use separate clients for independent cancellation.

To select an explicitly authorized local model, supply `model: { provider: "ollama", name: "your-loaded-model" }`. Remote model calls also require `online: true` and a configured provider. Keep credentials out of the command and source files. Use the existing permission system to restrict writes and model calls. A session can perform any operation allowed by that configuration.

## Check a saved Lean file over HTTP

Install the matching Lean Prover wheel in a Python 3.11+ environment and activate it. The local service requires Linux, Bubblewrap (`bwrap`) with working user namespaces and a trusted Lake project with its dependencies built. Keep secrets outside that project. Build it with `lake build` before starting the service.

Run the following in Bash from the extracted directory. Replace the workspace path with the project root.

```bash
export PROVER_SERVICE_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
PROVER_SANDBOX=strict prover serve --workspace /path/to/project --port 8765 &
server_pid=$!
```

Once the service has started, run the example in the same shell. Replace `Main.lean` with a project-relative filename. Keep the service on loopback and the token private. If the sandbox probe fails, check the host's Bubblewrap installation and user namespace support.

```bash
kill -0 "$server_pid" && node example.mjs Main.lean
```

The example prints the check result as JSON to stdout and progress to stderr. It exits with 0 for a successful check, 1 for a negative check and 2 for a service or client error. Stop your service when finished.

```bash
kill "$server_pid"
unset PROVER_SERVICE_TOKEN
```

## Use the client in another project

Install the extracted directory locally with `npm install --install-links --offline /path/to/lean-prover-typescript`. In an ES module, submit a check and stream progress with the matching wheel.

```js
import { randomUUID } from "node:crypto"
import { Prover } from "lean-prover-client"

const client = new Prover(process.env.PROVER_SERVICE_TOKEN)
const key = randomUUID()
const job = await client.submit("check_file", { path: "Main.lean" }, key)
for await (const update of client.stream(job.id)) {
  console.log(update.status, update.progress)
  if (update.report) console.log(update.report.result?.ok, update.report.error)
}
```

Reuse the same key for retries of the same request. A completed job means the tool ran. The verification result is `report.result.ok`. The client also supports `diagnostics`, `proof_steps` and `find_lemmas`. Use `poll(id)` for one status, `watch(id)` for polling, `report(id)` for a finished report and `cancel(id)` to request cancellation. Stopping a stream leaves the job running.

To rebuild from source with a local TypeScript compiler, run `npm run build` followed by `npm test`. Run `python generate.py` with the matching wheel installed to refresh the input types in `tools.ts`.

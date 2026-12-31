# Local HTTP service

`prover serve` offers an optional API on IPv4 loopback for a single operator and a single trusted, pre-built Lake project. The server checks that the strict sandbox can actually launch before binding the port. Keep the project in its own directory, free of secrets. Run the CLI as a dedicated unprivileged user. Do not expose this developer server through a tunnel or reverse proxy. It has no TLS, browser support, tenant separation or durable job queue.

A local service job can complete with diagnostics or a rejected theorem. Check the operation, original input hashes and verdict separately from the HTTP status. For a proof claim use a separately reviewed specification and local kernel replay. This service must stay on the operator's machine. No public tunnel, Cloud project import or hosted runner is part of this workflow. Local tools remain free without the service.

## Launch

Install Bubblewrap on Linux, check that your system permits user namespaces and run `lake build` in the project you intend to serve. Keep the generated token in the process environment. Start your client from another process that has the same token.

```bash
export PROVER_SERVICE_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export PROVER_SANDBOX=strict
prover serve --workspace /path/to/project --port 8765
```

Only the four operations returned by `GET /v1/tools` are available. They inspect saved Lean files through `check_file`, `diagnostics`, `proof_steps` and `find_lemmas`. Use project-relative paths, including for `against`. The HTTP version of `find_lemmas` accepts a single Lean name of up to 256 characters. Goal text and unsaved Lean are unavailable through this service. The service rejects symlink targets, hidden paths, project switches, unsaved source, edits, builds, model access and nested scripts. Lean can use its build and scratch directories. The ordinary Prover permission rules also apply. Strict mode fails if Bubblewrap cannot launch. Secrets from the service environment are excluded from Lean's environment.

Every request needs the exact loopback Host and an `Authorization` header containing `Bearer` followed by a space and the token. Requests with an Origin header are rejected. POST takes UTF-8 `application/json` up to 128 KiB. The service supports stateless [MCP over HTTP](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) at `/mcp` using JSON POST for initialization, ping, tool listing and calls. It returns HTTP 405 for GET on that endpoint. For a running MCP call, send `notifications/cancelled` with the original `requestId`. Use a distinct ID for each concurrent call. The job API provides live progress.

## Jobs and TypeScript

Submit `{"tool":"check_file","arguments":{"path":"Main.lean"}}` to `POST /v1/jobs`. Reuse a unique `Idempotency-Key` header to retry an identical request while the job is retained. A conflicting request or changed input under the same key returns 409. The service checks hashes of `path` and `against` before and after execution. The project directory, Lake files, manifest and toolchain are pinned at startup. Restart after changing the project configuration. Poll `GET /v1/jobs/{id}` or cancel with `DELETE /v1/jobs/{id}`. For live snapshots, read `GET /v1/jobs/{id}/events` as newline-delimited JSON. Ignore blank heartbeat lines. A stream starts with the current state and closes after a terminal snapshot. Reconnect to get the latest state after a disconnect. To fetch just the finished report, use `GET /v1/jobs/{id}/report`. This endpoint returns 409 when the report is unavailable. A running compiler can finish before cancellation takes effect. Up to 16 HTTP handlers share eight queue slots across MCP calls and jobs. One project operation runs at a time. The service keeps up to 64 job entries in memory. Restarting drops all jobs. Each update includes up to 32 recent progress messages. Reports are capped at 1 MiB.

The Node 20+ client lives in `clients/typescript`. Its `stream` method subscribes to live updates. The `watch` method polls instead. Both accept an optional abort signal. Stopping a stream leaves the job available. Call `cancel(id)` for cancellation and `report(id)` for a separate report. A completed job means the operation ran. For `check_file`, read `report.result.ok` for the actual verification result.

```ts
import { Prover } from "./clients/typescript/index.js"

const prover = new Prover(process.env.PROVER_SERVICE_TOKEN!)
const job = await prover.submit("check_file", { path: "Main.lean" }, "check-001")
for await (const update of prover.stream(job.id)) {
  console.log(update.status, update.progress)
  if (update.report) console.log(update.report.result?.ok, update.report.error)
}
```

Regenerate input types from the installed Python package and run the socket-free client check with a local TypeScript compiler.

```bash
python clients/typescript/generate.py
tsc --strict --target es2022 --module commonjs --outDir /tmp/prover-client clients/typescript/test.ts
node /tmp/prover-client/test.js
```

## Restrict the token and test startup

```bash
prover serve --workspace /path/to/project --allow-tool check_file --allow-tool diagnostics --check
```

The same environment settings as launch are required. This checks strict mounts, scratch access, network interfaces, secret exclusion and the pinned Lean command. It exits without opening a port. Remove `--check` to serve. Repeating `--allow-tool` restricts both HTTP jobs and MCP to the specified subset of the four read-only tools. Discovery advertises only those tools. Each process still serves one token and one trusted workspace on loopback.

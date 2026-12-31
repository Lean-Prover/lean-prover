# Inspect a Lean file

Use `inspect_position` for a single query or the Python SDK for a series of
edits. Both use the project's Lean language server over standard input and
output. Use a trusted Lake project with built dependencies. Starting the
server can run project code even when models are disabled.

In a project that provides `Demo.Basic`, save this example as
`Demo/TestPosition.lean`. The unknown identifier is intentional.

```lean
import Demo.Basic

theorem target (𝕜 : Nat) : 𝕜 = 𝕜 := by
  exact missing
```

From the project root, ask Lean for the goals at both ends of the tactic.

```sh
prover call inspect_position '{"path":"Demo/TestPosition.lean","action":"goals","line":4,"column":3,"end_line":4,"end_column":16}' --offline --no-model
```

Input lines and columns begin at **1**. The default `unicode` encoding
counts Unicode code points. With `encoding="utf16"`, the character `𝕜`
occupies two column units. A position between its surrogate halves is
invalid. Output positions use zero-based lines and UTF-16 columns.

Check the outer `ok` field for query success. The response under `result`
includes the following fields.

- `document_version` identifies the open revision within this server.
  Use `sha256` for the inspected text and `base_sha256` for the saved text
  when comparing across sessions.
- `diagnostics` covers the selected lines. Omit the line to include all
  messages. `diagnostic_count` always counts the whole document. Prover
  waits for Lean's diagnostics for this file and version before querying.
- `result` holds the requested value. For a goal range, `before` and
  `after` are the goals at the start and end positions. Either may be
  null when Lean has no goal there.

Other actions are `term`, `hover`, `definition`, `references`, `symbols`,
`completion`, `actions` and `rename`. A rename requires `new_name`.

## Try edits in memory

```python
from agent import sdk

snapshot = sdk.Snapshot.open("Demo/TestPosition.lean")
with snapshot.session() as live:
    start = live.inspect(4, 3, end_line=4, end_column=16)
    if not start["ok"]:
        raise RuntimeError(start["error"])
    print(start["result"]["diagnostics"])

    fixed = live.branch(live.source.replace("exact missing", "exact rfl"))
    term = fixed.inspect(4, 9, "term")
    if not term["ok"]:
        raise RuntimeError(term["error"])
    print(term["result"]["result"]["goal"])

    rename = fixed.inspect(3, 10, "rename", new_name="other")
    if not rename["ok"]:
        raise RuntimeError(rename["error"])
    preview = fixed.with_edit(rename)
    print(preview.source)
```

Each `session()` starts its own server lazily, serializes inspections and
closes the server on exit. Branches share that server within the block.
Switching back to an earlier branch sends its text as a new version.
Repeated queries on unchanged text reuse the current version. Standalone
inspections open fresh servers. Every query goes through the normal tool
permissions and checks the saved file. Reopen the snapshot if the file
changes. A subsequent inspection restarts the server if a project build,
a local compiled module or the Lake configuration has changed. For changes
outside the project, such as replacing a path dependency, rebuild the project
and open a fresh session.

The permission-gated `build_project` operation runs Lake. It refreshes
that project's settings and Lean workers even after a failed or timed-out
build. Active jobs can finish before their workers retire. A timeout reports
`status: "timeout"`. Build failures can leave incomplete artifacts, so check
the result before requesting new proofs.

`with_edit` returns a new branch for a single-file rename or a code action
with text edits. For actions, pass the complete inspection response and
the zero-based `action_index`. It checks the source hashes, target URI,
specified document version and ranges. It never invokes a command or writes
to disk. Inspect the proposed source before applying edits.

Use `fixed.diagnostics()` for an independent compilation. A successful
inspection or a clean diagnostic list cannot certify a proof. For proof
changes against a valid saved specification, `fixed.review()` invokes
`review_patch`. A broken original or a renamed declaration can prevent
this comparison.

## Persistent native document queries

The Blood client starts one `prover rpc --offline --no-model` process
per trusted workspace. Use a separate process per client. To keep the Lean
document alive, send a `tools/call` line with `params.session` set to
`document`. The following Python example sends two goal requests on one
pipe. Run it at the trusted project root with the file above saved.

```python
import hashlib
import json
import subprocess
from pathlib import Path

path = Path("Demo/TestPosition.lean")
saved = path.read_bytes()
base = hashlib.sha256(saved).hexdigest()
frames = []
for seq, col in enumerate((3, 16), start=1):
    args = {
        "action": "goals", "path": path.as_posix(), "base_sha256": base,
        "source": saved.decode("utf-8"), "line": 4, "column": col,
    }
    frames.append(json.dumps({
        "id": seq, "type": "tools/call",
        "params": {"session": "document", "name": "inspect_position", "arguments": args}
    }))
run = subprocess.run(
    ["prover", "rpc", "--offline", "--no-model"],
    input="\n".join(frames) + "\n", text=True, capture_output=True,
    check=True, timeout=210,
)
for reply in run.stdout.splitlines():
    print(json.loads(reply))
```

The base digest always covers the saved bytes. Unsaved text belongs in
`source`. Recompute the base after saving. Check the result's source digest
and current editor revision before displaying it. The server checks path
and revision on every frame and invalidates a session on a change or error.
Closing the pipe releases the document. Normal calls without this option
retain their one-shot behavior. For a cancellable host integration see
[proofkit's session adapter](../agent/proofkit/session.py).

## Checking the integration

Run `python -m pytest tests/test_inspection.py` to exercise isolation,
stale file handling, diagnostic batches and edits. The real-server test
requires Lean and Lake. On one local Lean 4.33.0 run, the first range
query took 11.28 seconds including startup, a second range query on the
corrected branch took 0.48 seconds and a term query on that branch took
0.03 seconds. These timings depend on the project and machine load.
The test fixture bypasses Lean and cannot measure elaboration time.
Set `PROVER_LSP_TIMEOUT` before starting Prover to change the default
90-second timeout per server request.

# Isolated Code Mode

Code Mode lets a client compose a few tool calls and keep just the evidence it needs. It accepts a small expression language. The standalone command reads a file or stdin. The MCP, RPC and Python SDK interfaces accept `{"script": "..."}` through `code_mode`. Responses have a `value` and a short `trace` of tool outcomes.

```bash
prover codemode --offline --no-model <<'SCRIPT'
rows = tool("problems", {"difficulty": "trivial"})["problems"]
[row["id"] for row in rows]
SCRIPT
```

For a trusted, built Lake project with a gap on line 2 of `Main.lean`, try several tactics and select the successful ones.

```bash
prover codemode --offline --no-model <<'SCRIPT'
trials = tool("try_proofs", {"path": "Main.lean", "line": 2, "proofs": ["rfl", "simp"]})
[row["proof"] for row in trials["results"] if row["works"]]
SCRIPT
```

To have Lean guide a multi-step search, try the [chain example](SEARCH.md#continue-a-partial-proof). A trusted project can use built-in starting tactics. The final expression returns only the scripts that closed the selected gap.

```bash
prover codemode --offline --no-model <<'SCRIPT'
trial = tool("try_proofs", {"path":"Chain.lean","line":2,"search":"beam","attempts":8})
[row["proof"] for row in trial["results"] if row["works"]]
SCRIPT
```

Use `search("proof")` to discover schemas. You can assign variables, index objects or arrays, compare with `==` and `!=`, and use conditional expressions or filtered list comprehensions. End with the expression to return. A successful trial is a candidate. After editing the file, run `check_file` against the original specification.

## Isolation and limits

Programmatic mode requires Linux, `libseccomp.so.2` and support for resource limits. Each call launches a fresh isolated Python interpreter with its environment cleared and only two broker pipes and a null error sink. A [seccomp filter](https://man7.org/linux/man-pages/man2/seccomp.2.html) denies system calls outside a short allowlist. The child cannot open files, access sockets, launch a shell or start processes. The parent waits for the worker to confirm confinement before sending the script. The worker interprets an allowlisted subset of the syntax tree. It never evaluates Python source as a program.

| Limit | Value |
| --- | --- |
| Script | 16 KiB UTF-8 |
| Worker CPU and address space | 3 CPU seconds and 128 MiB |
| Elapsed time | 5 minutes for the worker, 10 seconds per broker exchange |
| Expressions and nesting | 2,048 evaluations and 32 levels |
| Comprehension and tool calls | 100 items per comprehension and 16 tool calls in total |
| Values and tool results | 1,000,000 bytes of ASCII-escaped JSON |

The parent rechecks schemas, workspace boundaries and permissions for each tool request. File writes, project builds, comparator commands and nested composition are excluded. The limit on interpreter CPU and memory applies to the worker. Brokered tools run in the parent under their own limits. Cancellation of an already running compiler or model call is cooperative.

Lean files execute code during compilation. Use saved files only in a project you trust. For arbitrary caller-supplied Lean text or custom tactic bodies set `PROVER_SANDBOX=strict` and install Bubblewrap with working user namespaces. Without that isolation, trusted project inspection, name lookup and common built-in tactic trials remain available. Tools may return source or use an external service when permitted. Use `--offline --no-model` to disable remote model access and online search.

## Declarative workflows

When isolation cannot start, Code Mode returns an explicit unsupported error. A separately reviewed sequence can use `workflow` on any platform. The sequence runs under normal tool permissions. It accepts literal arguments and references into preceding results. It cannot execute script expressions.

```bash
prover call workflow --offline --no-model <<'JSON'
{"steps":[
  {"name":"problems","arguments":{"difficulty":"easy"}},
  {"name":"problems","arguments":{"difficulty":{"$ref":"0.problems.0.difficulty"}}}
]}
JSON
```

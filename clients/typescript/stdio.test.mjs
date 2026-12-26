/** No sockets, Lean or model required. Exercise the actual child process and pipe boundaries. */
import assert from "node:assert/strict"
import { mkdtempSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { ProverStdio } from "./dist/stdio.js"

const workspace = mkdtempSync(join(tmpdir(), "prover rpc "))
const executable = join(workspace, "fake-prover")
const options = { executable, workspace, timeoutMs: 15000 }
const handler = `
import json, sys
def send(data):
    print(json.dumps(data, ensure_ascii=False), flush=True)
for line in sys.stdin:
    frame = json.loads(line)
    number = frame["id"]
    if frame["type"] == "capabilities":
        send(dict(id=number, success=True, schema_version="1", server={"name":"lean-prover"},
                  tools=[dict(name="check_file", description="Check", effects=["lean"], inputSchema={})]))
        continue
    path = frame["params"]["arguments"]["path"]
    ok = path != "error"
    reply = dict(id=number, success=ok, ok=ok, tool="check_file", schema_version="1", elapsed_ms=1,
                 result=dict(path=path, ok=False, argv=sys.argv[1:]), error=None if ok else "invalid input")
    if path == "malformed": print("bad", flush=True)
    elif path == "unknown": send(dict(reply, id=0))
    elif path == "wrong": send(dict(reply, tool="wrong"))
    elif path == "hang": continue
    elif path == "drop": sys.exit(3)
    elif path == "first": first = reply
    elif path == "second":
        send(reply)
        send(first)
    else: send(reply)
`

await assert.rejects(ProverStdio.connect({workspace, executable:join(workspace,"missing")}))
await assert.rejects(ProverStdio.connect({...options,timeoutMs:0}), /timeout/)
if (process.platform !== "win32") {
  try {
    writeFileSync(executable, "#!/usr/bin/env python3\n"+handler, {mode:0o700})
    const client = await ProverStdio.connect(options)
    try {
      client.tools[0].name = "wrong"
      const call = path => client.call("check_file", {path})
      const [a,b] = await Promise.all([call("first"),call("second")])
      assert.deepEqual([a.result.path,b.result.path],["first","second"])
      assert.deepEqual(a.result.argv,["rpc","--workspace",workspace,"--offline","--no-model"])
      assert.equal((await call("error")).error,"invalid input")
      await assert.rejects(call("x".repeat(4194304)), /too large/)
      await assert.rejects(client.call("absent", {}), /Unavailable/)
      const unicode=await call("𝕜.lean")
      assert(unicode.ok && !unicode.result.ok && unicode.result.path==="𝕜.lean")
      const controller=new AbortController()
      const task=client.call("check_file",{path:"hang"},controller.signal)
      controller.abort()
      await assert.rejects(task,/aborted/)
      await assert.rejects(call("closed"),/closed/)
    } finally { await client.close() }
    for (const [path,expected] of [["malformed",/frame/],["unknown",/frame/],["wrong",/reply/],["drop",/exited/]]) {
      const c=await ProverStdio.connect(options)
      try { await assert.rejects(c.call("check_file",{path}),expected) } finally { await c.close() }
    }
    const local=await ProverStdio.connect({...options,model:{provider:"ollama",name:"my model"}})
    try {
      const {result}=await local.call("check_file",{path:"sample"})
      assert.deepEqual(result.argv.slice(-3),["--offline","--provider=ollama","--model=my model"])
    } finally { await local.close() }
    writeFileSync(executable, "#!/usr/bin/env python3\nimport time; time.sleep(100)\n")
    await assert.rejects(ProverStdio.connect({...options, timeoutMs:100}), /timed out/)
  } finally { rmSync(workspace,{force:true,recursive:true}) }
} else rmSync(workspace,{force:true,recursive:true})
console.log("stdio client checks passed")

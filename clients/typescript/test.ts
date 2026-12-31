/** Compile with index.ts and run the output with Node. No sockets are opened. */
import { strict as assert } from "node:assert"
import { Prover, historical, matchesPortableReply, matchesTheoremReply, type Job, type VerificationReport } from "./index.js"

function checkReplies() {
  const source = "a".repeat(64), spec = "b".repeat(64), hash = "c".repeat(64)
  const pin = "leanprover/lean4:v4.33.0", name = "t.δ𝔸"
  const proof = {verdict: "verified", audit_ok: true, target_matched: true, partial: false,
    theorems: [{name, line: 1, axioms: []}], axioms: [], allowed_axioms: ["propext"]}
  const base = {...proof, ok: true, verified: true, replayed: true, findings: []}
  const ids = {source_sha256: source, spec_sha256: spec, olean_sha256: hash}
  const toolchain = {pin, lean_sha256: hash, leanchecker_sha256: hash, inspector_source_sha256: hash}
  const python = {...base, ...ids, toolchain, targets: [name], scope: "theorem"}
  const environment = {lean: pin, lean_sha256: hash, helper_sha256: hash, options_sha256: hash,
    project_sha256: {"lean-toolchain": hash}}
  const checker = {name: "leanchecker", status: "passed", sha256: hash, independent: false}
  // Precomputed with the Python checkpoint encoding for this synthetic record.
  const certificate = {...proof, ...ids, environment, checkers: [checker], schema: "lean-prover/v1",
    declarations_sha256: hash, profile: "kernel", targets: ["definition", name],
    sha256: "3bf75c1859b0a642320ec3f3655972fbe15a0d34fb46501b1e101f5fc848cf93"}
  const native = {...base, certificate, declarations_sha256: hash, checkers: [{...checker, message: ""}]}
  // The second scoped identity also hashes correctly but names the definition.
  const scoped = {...native, scope: "theorem", theorem_targets: [name],
    certificate: {...certificate, scope: "theorem", theorem_targets: [name],
      sha256: "0e2dbd80c0b020ff18ed9f582904ea27f4096e38ea3dde36ddf691222b5df8b8"}}
  const wrong = {...scoped, theorem_targets: ["definition"],
    certificate: {...scoped.certificate, theorem_targets: ["definition"],
      sha256: "158e39c796851f6d9a802461998d3fb6bd5e5586c4bef01fd573b306c51d6018"}}
  const portable = {...scoped, ...ids, state: "verified", outcome: "verified",
    schema: "lean-prover-report/v1", revision: "r1",
    environment_sha256: "4a14bbcde3774d3704206ff07452ef0448f88013bbdb37f7dc44674cf96c6d96"}
  assert.equal(matchesPortableReply(portable, source, spec, "r1", [name]), true)
  assert.equal(matchesPortableReply(portable, source, spec, "r2"), false)
  for (const targets of [[], ["definition"], [name, name], [name, "another"]]) {
    assert.equal(matchesPortableReply(portable, source, spec, "r1", targets), false)
  }
  for (const change of [{partial: true}, {verified: false}, {axioms: ["sorryAx"]},
                        {outcome: "stale"}, {theorem_targets: undefined}, {environment_sha256: undefined}]) {
    assert.equal(matchesPortableReply({...portable, ...change}, source, spec, "r1"), false)
  }
  assert.equal(matchesTheoremReply(wrong, source, spec), false)
  assert.equal(matchesTheoremReply({...scoped, scope: undefined}, source, spec), false)
  assert.equal(matchesTheoremReply({...scoped, certificate}, source, spec), false)
  for (const reply of [native, scoped, python, {...python, theorem_targets: [name]}]) {
    assert.equal(matchesTheoremReply(reply, source, spec), true)
    for (const change of [{partial: true}, {audit_ok: false}, {state: "stale"}, {replayed: false},
        {theorems: [{name: "other", line: 1, axioms: []}]}, {source_sha256: spec}, {target_matched: false},
        {theorems: [{name, line: 0, axioms: []}]}, {theorems: [{name, line: 1, axioms: ["unexpected"]}]},
        {allowed_axioms: ["unreviewed"], axioms: ["unreviewed"]}, {allowed_axioms: ["sorryAx"]},
        {theorem_targets: []}, {theorem_targets: ["definition"]},
        {theorems: [{name, line: 1, axioms: ["propext"]}]},
        {certificate: null}, {verdict: "unverified"}, {findings: [{}]}]) {
      assert.equal(matchesTheoremReply({...reply, ...change}, source, spec), false)
    }
  }
  for (const change of [{toolchain: {...toolchain, pin: "latest"}}, {toolchain: {}},
      {targets: [name, "other"]}, {olean_sha256: ""}]) {
    assert.equal(matchesTheoremReply({...python, ...change}, source, spec), false)
  }
  for (const change of [{sha256: hash}, {targets: []}, {profile: "unsupported"}, {olean_sha256: null},
      {environment: {...environment, lean_sha256: hash.replace("c", "e")}}]) {
    assert.equal(matchesTheoremReply({...native, certificate: {...certificate, ...change}}, source, spec), false)
  }
  for (const checkers of [[], [{...checker, status: "skipped"}], [checker, checker]]) {
    assert.equal(matchesTheoremReply({...native, checkers}, source, spec), false)
  }
  const old = historical({...native, state: "verified"} as unknown as VerificationReport)
  assert.equal(old.state, "stale")
  assert.deepEqual(["ok", "verified", "verdict"].map(key => Reflect.get(old, key)), [false, false, "unverified"])
  assert.equal(matchesTheoremReply(old, source, spec), false)
  assert.equal(matchesTheoremReply(native, source, spec), true)
}

async function test() {
  checkReplies()
  const token = "x".repeat(32)
  const client = new Prover(token)
  const job: Job = { id: "a".repeat(32), progress: [], status: "queued", report: null }
  const methods: string[] = []
  globalThis.fetch = async (url, init) => {
    if (!url.toString().startsWith("http://127.0.0.1:8765/v1/jobs") || init?.redirect !== "error") {
      throw new Error("Unexpected endpoint")
    }
    const headers = new Headers(init.headers)
    if (headers.get("Authorization") !== "Bearer " + token) throw new Error("Missing bearer")
    methods.push(String(init.method))
    if (init.method === "POST") {
      if (headers.get("Idempotency-Key") !== "job-1") throw new Error("Bad retry key")
      if (JSON.parse(String(init.body)).arguments.path !== "Main.lean") throw new Error("Bad input")
    } else if (init.method === "GET") {
      job.status = "completed"
      job.report = { ok: true, result: { ok: false } }
      if (url.toString().endsWith("/report")) return Response.json(job.report)
      if (url.toString().endsWith("/events")) {
        const body = new TextEncoder().encode(
          JSON.stringify({ ...job, status: "running", progress: ["⊢"], report: null }) +
          "\n\n" + JSON.stringify(job) + "\n")
        return new Response(new ReadableStream({
          start(controller) {
            const split = body.indexOf(0xe2) + 1
            controller.enqueue(body.slice(0, split))
            controller.enqueue(body.slice(split))
            controller.close()
          }
        }))
      }
    }
    return Response.json(job)
  }
  const submitted = await client.submit("check_file", { path: "Main.lean" }, "job-1")
  for await (const update of client.watch(submitted.id)) {
    if (update.report?.result?.ok !== false) throw new Error("Lost verification result")
  }
  const progress = []
  for await (const update of client.stream(submitted.id)) progress.push(update)
  if (progress.length !== 2 || progress[0].progress[0] !== "⊢") throw new Error("Missing updates")
  if ((await client.report(submitted.id)).result?.ok !== false) throw new Error("Wrong report")
  await client.cancel(submitted.id)
  if (methods.join() !== "POST,GET,GET,GET,DELETE") throw new Error("Unexpected HTTP sequence")
}

void test()

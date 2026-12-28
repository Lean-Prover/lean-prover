// Run after building the repository's existing TypeScript client.
import assert from "node:assert/strict"
import { resolve } from "node:path"
import { ProverStdio } from "../../clients/typescript/dist/stdio.js"

const client = await ProverStdio.connect({
  workspace: process.cwd(),
  executable: resolve(process.env.PROVER_BINARY || "target/prover"),
  timeoutMs: 15000
})
try {
  assert(client.tools.some(t => t.name === "check_file"))
  const tiers = ["trivial", "easy", "medium", "hard"]
  const replies = await Promise.all(tiers.map(difficulty => client.call("problems", { difficulty })))
  for (const [i, reply] of replies.entries()) {
    assert.equal(reply.ok, true)
    assert(reply.result.problems.length > 0)
    assert(reply.result.problems.every(problem => problem.difficulty === tiers[i]))
  }
  const invalid = await client.call("check_file", { path: "../lean/src/Prover.lean" })
  assert.equal(invalid.ok, false)
  assert.match(invalid.error, /outside workspace/)
} finally {
  await client.close()
}

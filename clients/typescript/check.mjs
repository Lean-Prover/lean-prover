import { createHash } from "node:crypto"
import { readFile, realpath, stat } from "node:fs/promises"
import { isAbsolute, relative, sep } from "node:path"
import { matchesTheoremReply } from "./dist/evidence.js"
import { ProverStdio } from "./dist/stdio.js"

const digest = bytes => createHash("sha256").update(bytes).digest("hex")

async function observe(file) {
  const info = await stat(file, {bigint:true})
  if (!info.isFile()) throw new Error("Expected a regular file")
  const identity = [info.dev, info.ino].join("/")
  return {identity, revision:[identity, info.size, info.mtimeNs, info.ctimeNs].join("/")}
}

async function localFile(path) {
  const file = await realpath(path)
  const rel = relative(process.cwd(), file)
  if (isAbsolute(rel) || rel.split(sep).includes("..") || !file.endsWith(".lean")) {
    throw new Error("Select a Lean file inside the trusted workspace")
  }
  const {identity, revision} = await observe(file)
  const data = await readFile(file)
  if ((await observe(file)).revision !== revision || await realpath(path) !== file)
    throw new Error("Source changed while it was being read")
  return {file, identity, revision, data, hash:digest(data)}
}

async function current(path, original) {
  const live = await localFile(path)
  return live.file === original.file && live.revision === original.revision && live.hash === original.hash
}

async function main() {
  const [path, against] = process.argv.slice(2)
  if (!path) throw new Error("Supply a Lean file and optionally its trusted specification")
  const source = await localFile(path)
  const spec = against ? await localFile(against) : source
  if (against && (spec.file === source.file || spec.identity === source.identity))
    throw new Error("Use a separate trusted specification")
  const client = await ProverStdio.connect({ workspace: process.cwd() })
  try {
    const reply = against ? await client.call("check_file", { path, against })
      : await client.call("review_patch", { path, source: source.data.toString("utf8"), base_sha256: source.hash })
    if (!reply.ok) throw new Error(reply.error)
    const check = against ? reply.result : reply.result.check
    const verified = reply.result.ok === true && matchesTheoremReply(check, source.hash, spec.hash)
      && (against ? await current(against, spec) : reply.result.base_sha256 === source.hash)
      && await current(path, source)
    console.log(JSON.stringify({ tools: client.tools.map(t => t.name), check, verified,
      scope: against ? "against" : "file_snapshot" }))
    process.exitCode = verified ? 0 : 1
  } finally {
    await client.close()
  }
}
main().catch(error => { console.error(error.message); process.exitCode = 2 })

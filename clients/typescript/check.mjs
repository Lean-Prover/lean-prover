import { ProverStdio } from "./dist/stdio.js"

async function main() {
  const [path, against] = process.argv.slice(2)
  if (!path) throw new Error("Supply a Lean file and optionally its trusted specification")
  const client = await ProverStdio.connect({ workspace: process.cwd() })
  try {
    const reply = await client.call("check_file", { path, against })
    if (!reply.ok) throw new Error(reply.error)
    const check = reply.result
    const verified = check.ok === true && check.replayed === true && Array.isArray(check.findings) && !check.findings.length
    console.log(JSON.stringify({ tools: client.tools.map(t => t.name), check, verified }))
    process.exitCode = verified ? 0 : 1
  } finally {
    await client.close()
  }
}
main().catch(error => { console.error(error.message); process.exitCode = 2 })

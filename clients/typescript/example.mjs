import { randomUUID } from "node:crypto"
import { Prover } from "./dist/index.js"

async function check() {
  const token = process.env.PROVER_SERVICE_TOKEN
  if (!token) throw new Error("Set PROVER_SERVICE_TOKEN to the server's token")
  const client = new Prover(token)
  const path = process.argv[2] ?? "Main.lean"
  const job = await client.submit("check_file", { path }, randomUUID())
  console.error("Job", job.id)
  for await (const update of client.watch(job.id)) {
    console.error(update.status, update.progress.at(-1) ?? "")
    if (update.status === "queued" || update.status === "running") continue
    if (!update.report?.ok) throw new Error(update.report?.error ?? update.status)
    console.log(JSON.stringify(update.report.result, null, 2))
    if (update.report.result?.ok !== true) process.exitCode = 1
  }
}

check().catch(error => {
  console.error(error.message)
  process.exitCode = 2
})

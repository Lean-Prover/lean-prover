/** Compile with index.ts and run the output with Node. No sockets are opened. */
import { Prover, type Job } from "./index.js"

async function test() {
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

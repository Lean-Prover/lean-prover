/** Node 20+ client for one loopback prover service. */
import type { ToolArguments } from "./tools.js"

export type { ToolArguments }
export { historical, matchesPortableReply, matchesTheoremReply, type ProofState, type VerificationReport } from "./evidence.js"
export interface Report {
  ok: boolean
  tool?: keyof ToolArguments
  result?: Record<string, unknown>
  error?: string
}
export interface Job {
  id: string
  sources?: { path: string; against?: string }
  revision?: number
  status: "queued" | "running" | "completed" | "failed" | "cancelled"
  progress: string[]
  report: Report | null
}

export class Prover {
  readonly #token: string
  readonly #origin: string

  constructor(token: string, port = 8765) {
    if (!/^[!-~]{32,256}$/.test(token)) throw new Error("Invalid service token")
    if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error("Invalid port")
    this.#origin = "http://127.0.0.1:" + port
    this.#token = token
  }

  async #request(method: string, id?: string, body?: string, key?: string,
                 resource = "", signal?: AbortSignal): Promise<Response> {
    if (method !== "POST" && (!id || !/^[a-f0-9]{32}$/.test(id))) throw new Error("Invalid job ID")
    const response = await fetch(this.#origin + "/v1/jobs" + (id ? "/" + id : "") + resource, {
      method, body, redirect: "error", signal: signal ?? AbortSignal.timeout(30000),
      headers: {
        Authorization: "Bearer " + this.#token,
        "Content-Type": "application/json",
        ...(key ? { "Idempotency-Key": key } : {}),
      },
    })
    if (!response.ok) throw new Error("Prover request failed (HTTP " + response.status + ")")
    return response
  }

  async #job(method: string, id?: string, body?: string, key?: string): Promise<Job> {
    return await (await this.#request(method, id, body, key)).json() as Job
  }

  submit<T extends keyof ToolArguments>(tool: T, args: ToolArguments[T], key: string): Promise<Job> {
    if (!/^[a-zA-Z0-9_.-]{1,128}$/.test(key)) throw new Error("Invalid idempotency key")
    return this.#job("POST", undefined, JSON.stringify({ tool, arguments: args }), key)
  }

  poll(id: string) { return this.#job("GET", id) }
  cancel(id: string) { return this.#job("DELETE", id) }

  async report(id: string): Promise<Report> {
    return await (await this.#request("GET", id, undefined, undefined, "/report")).json() as Report
  }

  /** Stream NDJSON updates from the server. Closing this iterator leaves the job active. */
  async *stream(id: string, signal?: AbortSignal): AsyncGenerator<Job> {
    const response = await this.#request("GET", id, undefined, undefined, "/events",
      signal ?? AbortSignal.timeout(3600000))
    const reader = response.body?.getReader()
    if (!reader) throw new Error("Missing job stream")
    const decoder = new TextDecoder("utf-8", { fatal: true })
    let buffer = ""
    try {
      while (true) {
        const { done, value } = await reader.read()
        if (done) throw new Error("Job stream closed before the final result")
        buffer += decoder.decode(value, { stream: true })
        if (buffer.length > 2097152) throw new Error("Job message too large")
        let end
        while ((end = buffer.indexOf("\n")) !== -1) {
          const line = buffer.slice(0, end)
          buffer = buffer.slice(end + 1)
          if (!line.trim()) continue
          const job = JSON.parse(line) as Job
          if (job.id !== id) throw new Error("Unexpected job ID")
          yield job
          if (job.status !== "running" && job.status !== "queued") return
        }
      }
    } finally {
      await reader.cancel()
    }
  }

  /** Yield each changed status or progress snapshot, ending with the final report. */
  async *watch(id: string, signal?: AbortSignal): AsyncGenerator<Job> {
    let previous = ""
    while (!signal?.aborted) {
      const job = await this.poll(id)
      const state = JSON.stringify([job.status, job.progress])
      if (state !== previous) yield job
      if (job.status !== "queued" && job.status !== "running") return
      previous = state
      await new Promise(resolve => setTimeout(resolve, 500))
    }
  }
}

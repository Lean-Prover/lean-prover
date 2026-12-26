/** A persistent native RPC client for local coding agents. */
import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process"
import { resolve } from "node:path"
import type { StdioArguments } from "./tools.js"
export type { StdioArguments }

type Frame = Record<string, unknown>
type Tool = keyof StdioArguments
type Options = {
  workspace: string
  executable?: string
  timeoutMs?: number
  model?: { provider: string; name: string }
  online?: boolean
}
export interface Descriptor {
  name: string
  description: string
  inputSchema: Frame
  effects: string[]
}
export interface Reply<T extends Tool> {
  tool: T
  id: number
  elapsed_ms: number
  result: Frame
  ok: boolean
  error?: string
}
type Pending = {
  resolve: (result: Frame) => void
  reject: (error: Error) => void
  cleanup: () => void
}

function record(value: unknown): value is Frame {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

export class ProverStdio {
  readonly #child: ChildProcessWithoutNullStreams
  readonly #timeout: number
  readonly #pending = new Map<number, Pending>()
  readonly #exited: Promise<void>
  #catalog: Descriptor[] = []
  #next = 1
  #closed = false
  #buffer = ""

  private constructor(options: Options) {
    this.#timeout = options.timeoutMs ?? 900000
    if (!Number.isInteger(this.#timeout) || this.#timeout < 1 || this.#timeout > 2147483647)
      throw new Error("Invalid RPC timeout")
    if (!options.workspace) throw new Error("Expected a trusted workspace")
    const args = ["rpc", "--workspace", resolve(options.workspace)]
    if (!options.online) args.push("--offline")
    if (options.model) {
      if (!options.model.provider || !options.model.name) throw new Error("Expected provider and model")
      args.push("--provider=" + options.model.provider, "--model=" + options.model.name)
    } else args.push("--no-model")
    this.#child = spawn(options.executable ?? "prover", args, { shell: false, windowsHide: true })
    const child = this.#child
    this.#exited = new Promise(done => child.once("close", () => {
      this.#stop(new Error("RPC process exited"))
      done()
    }))
    child.once("error", err => this.#stop(err))
    for (const stream of [child.stdin, child.stdout, child.stderr])
      stream.on("error", err => this.#stop(err))
    // Keep diagnostics out of protocol frames and avoid blocking on a full pipe.
    child.stderr.resume()
    child.stdout.setEncoding("utf8").on("data", (chunk: string) => this.#read(chunk))
  }

  static async connect(options: Options, signal?: AbortSignal): Promise<ProverStdio> {
    signal?.throwIfAborted()
    const client = new ProverStdio(options)
    try {
      const reply = await client.#send({ type: "capabilities" }, signal)
      const tools = reply.tools
      if (reply.schema_version !== "1" || !record(reply.server) || reply.server.name !== "lean-prover" ||
          !Array.isArray(tools) || !tools.every(t => record(t) && typeof t.name === "string" &&
            typeof t.description === "string" && record(t.inputSchema) && Array.isArray(t.effects) &&
            t.effects.every(e => typeof e === "string")) ||
          !tools.some(t => t.name === "check_file") || new Set(tools.map(t => t.name)).size !== tools.length)
        throw new Error("Unsupported prover catalog")
      client.#catalog = tools as Descriptor[]
      return client
    } catch (error) {
      await client.close()
      throw error
    }
  }

  get tools(): Descriptor[] { return structuredClone(this.#catalog) }

  async call<T extends Tool>(name: T, args: StdioArguments[T], signal?: AbortSignal): Promise<Reply<T>> {
    if (!this.#catalog.some(t => t.name === name)) throw new Error("Unavailable prover tool")
    const response = await this.#send({ type: "tools/call", params: { name, arguments: args } }, signal)
    if (response.tool !== name || response.schema_version !== "1" || typeof response.ok !== "boolean" ||
        response.success !== response.ok || !record(response.result) || typeof response.elapsed_ms !== "number" ||
        (!response.ok && typeof response.error !== "string")) {
      const error = new Error("Malformed RPC tool reply")
      this.#stop(error)
      throw error
    }
    return response as unknown as Reply<T>
  }

  async #send(request: Frame, signal?: AbortSignal): Promise<Frame> {
    signal?.throwIfAborted()
    if (this.#closed) throw new Error("RPC client closed")
    if (this.#pending.size >= 32) throw new Error("RPC queue full")
    const id = this.#next++
    const line = JSON.stringify({ id, ...request }) + "\n"
    if (Buffer.byteLength(line) > 4 * 1024 * 1024) throw new Error("RPC request too large")
    return new Promise((resolve, reject) => {
      const abort = () => this.#stop(new Error("RPC session aborted"))
      const timeout = setTimeout(() => this.#stop(new Error("RPC session timed out")), this.#timeout)
      const cleanup = () => {
        clearTimeout(timeout)
        signal?.removeEventListener("abort", abort)
      }
      this.#pending.set(id, { resolve, reject, cleanup })
      signal?.addEventListener("abort", abort, { once: true })
      this.#child.stdin.write(line, err => { if (err) this.#stop(err) })
    })
  }

  #read(chunk: string) {
    if (this.#closed) return
    this.#buffer += chunk
    const limit = 32 * 1024 * 1024
    try {
      let end: number
      while ((end = this.#buffer.indexOf("\n")) !== -1) {
        if (end > limit) throw new Error()
        const frame: unknown = JSON.parse(this.#buffer.slice(0, end))
        this.#buffer = this.#buffer.slice(end + 1)
        if (!record(frame) || typeof frame.id !== "number" || typeof frame.success !== "boolean") throw new Error()
        const request = this.#pending.get(frame.id)
        if (!request) throw new Error()
        this.#pending.delete(frame.id)
        request.cleanup()
        request.resolve(frame)
      }
      if (this.#buffer.length > limit) throw new Error()
    } catch {
      this.#stop(new Error("Invalid or oversized RPC frame"))
    }
  }

  #stop(error: Error) {
    if (this.#closed) return
    this.#closed = true
    for (const pending of this.#pending.values()) {
      pending.cleanup()
      pending.reject(error)
    }
    const interrupt = this.#pending.size !== 0
    this.#pending.clear()
    const child = this.#child
    child.stdin.end()
    if (interrupt) child.kill("SIGINT")
    const kill = setTimeout(() => child.kill("SIGKILL"), 3000)
    kill.unref()
    void this.#exited.then(() => clearTimeout(kill))
  }

  /** Native RPC is sequential. Aborting an in-flight request closes the shared session. */
  close(): Promise<void> {
    this.#stop(new Error("RPC client closed"))
    return this.#exited
  }
}

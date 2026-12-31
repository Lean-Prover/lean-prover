/** Portable receipt shared with the Python SDK, Desktop and Cloud.
 * Stored receipts are historical. The native CLI must compare the local files again.
 */
import { createHash } from "node:crypto"
import { isDeepStrictEqual } from "node:util"

export type ProofState = "draft" | "suggested" | "checking" | "verified" | "refuted"
  | "unresolved" | "failed" | "cancelled" | "timed_out" | "stale"

export interface VerificationReport {
  schema: "lean-prover-report/v1"
  state: ProofState
  /** Additive detail for readers that need to distinguish rejection from unavailable tooling. */
  outcome?: "verified" | "refuted" | "rejected" | "unavailable" | "unresolved" | "cancelled" | "timed_out" | "stale"
  scope?: "theorem"
  /** Reference theorems only. Candidate-only lemmas may also appear in the audit. */
  theorem_targets?: string[]
  reason: string
  environment_sha256: string
  local_sources_sha256?: string
  source_sha256: string
  spec_sha256: string
  revision: string
  duration_ms: number
  checked_at: string
  target_matched: boolean
  audit_ok: boolean
  replayed: boolean
  theorems: {name: string; line: number | null; axioms: string[]}[]
  findings: {kind: string; text: string; name?: string; line?: number}[]
  checkers: {name: string; status: string; message?: string; sha256?: string; config_sha256?: string; independent?: boolean}[]
  certificate: {
    schema: "lean-prover/v1"
    profile: string
    source_sha256: string
    spec_sha256: string | null
    sha256: string
    declarations_sha256: string | null
    olean_sha256: string | null
    verdict: string
    partial: boolean
    audit_ok: boolean
    target_matched: boolean
    allowed_axioms: string[]
    theorems: VerificationReport["theorems"]
    checkers: VerificationReport["checkers"]
    environment: Record<string, unknown>
    targets: string[]
    scope?: "theorem" | "declarations" | "file" | "file_snapshot" | "partial"
    theorem_targets?: string[]
    axioms: string[]
  } | null
}

export function historical(report: VerificationReport) {
  const copy = {...report, state: "stale" as const, outcome: "stale" as const, previous_state: report.state,
    reason: "Run Lean again against the local specification."}
  const fields: Fields = copy
  for (const key of ["ok", "verified", "proved"]) if (key in copy) fields[key] = false
  if ("verdict" in copy) fields.verdict = "unverified"
  return copy
}

type Fields = Record<string, unknown>
function object(value: unknown): value is Fields {
  return value !== null && typeof value === "object" && !Array.isArray(value)
}

const pin = "leanprover/lean4:v4.33.0"
const standard = new Set(["propext", "Classical.choice", "Quot.sound"])

function hash(value: unknown): value is string {
  return typeof value === "string" && /^[a-f0-9]{64}$/.test(value)
}

function names(values: unknown): values is string[] {
  return Array.isArray(values) && values.every(v => typeof v === "string" && v.trim()) &&
    new Set(values).size === values.length
}

// The native checkpoint format is sorted ASCII JSON with Python's punctuation.
// Only integers occur in a certificate. This digest checks consistency, not authorship.
function checkpoint(value: unknown): string {
  if (Array.isArray(value)) return "[" + value.map(checkpoint).join(", ") + "]"
  if (object(value)) {
    return "{" + Object.keys(value).sort().map(k => checkpoint(k) + ": " + checkpoint(value[k])).join(", ") + "}"
  }
  if (typeof value === "string") {
    return JSON.stringify(value).replace(/[\x7f-\uffff]/g, c => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0"))
  }
  if (value === null || typeof value === "boolean" || Number.isSafeInteger(value)) return JSON.stringify(value)
  throw new TypeError("Expected certificate JSON")
}

function identity(value: unknown): string {
  return createHash("sha256").update(checkpoint(value)).digest("hex")
}

function nativeReceipt(check: Fields, receipt: Fields): boolean {
  const env = receipt.environment
  if (receipt.schema !== "lean-prover/v1" || receipt.profile !== "kernel" ||
      !hash(receipt.declarations_sha256) || !object(env) || env.lean !== pin ||
      !hash(env.lean_sha256) || !hash(env.helper_sha256) || !hash(env.options_sha256) ||
      ("local_imports_sha256" in env && !hash(env.local_imports_sha256)) ||
      !object(env.project_sha256) || !hash(env.project_sha256["lean-toolchain"]) ||
      !Object.values(env.project_sha256).every(hash) ||
      ("environment_sha256" in check && check.environment_sha256 !== identity(env))) return false
  for (const field of ["verdict", "partial", "audit_ok", "target_matched", "theorems",
                       "axioms", "allowed_axioms", "declarations_sha256"]) {
    if (!isDeepStrictEqual(receipt[field], check[field])) return false
  }
  if (!Array.isArray(check.checkers)) return false
  const tools = check.checkers.map(c => object(c) ? c.name : undefined)
  if (!names(tools) || !tools.includes("leanchecker")) return false
  const records: Fields[] = []
  for (const checker of check.checkers) {
    if (!object(checker) || checker.status !== "passed" || !hash(checker.sha256) ||
        ("independent" in checker && checker.independent !== false) ||
        (checker.name !== "leanchecker" && !(checker.name === "bubblewrap" && hash(checker.config_sha256)))) return false
    const {message, ...record} = checker
    records.push(record)
  }
  const {sha256, olean_sha256, ...evidence} = receipt
  return isDeepStrictEqual(records, receipt.checkers) && sha256 === identity(evidence)
}

/** Check consistency of a fresh check_file response for the standard axiom policy.
 * This cannot authenticate a stored result or replace a new local Lean check.
 */
export function matchesTheoremReply(check: unknown, source: string, spec: string): boolean {
  if (!object(check) || !hash(source) || !hash(spec) ||
      check.ok !== true || check.verified !== true || check.verdict !== "verified" ||
      check.target_matched !== true || check.audit_ok !== true || check.replayed !== true ||
      check.partial !== false || !Array.isArray(check.findings) || check.findings.length !== 0 ||
      ("scope" in check && check.scope !== "theorem") ||
      ("state" in check && check.state !== "verified") ||
      ("outcome" in check && check.outcome !== "verified")) return false
  const native = "certificate" in check
  const receipt = native ? check.certificate : check
  if (!object(receipt) || receipt.source_sha256 !== source || receipt.spec_sha256 !== spec ||
      ("source_sha256" in check && check.source_sha256 !== source) ||
      ("spec_sha256" in check && check.spec_sha256 !== spec) ||
      !hash(receipt.olean_sha256) || !names(receipt.targets) || !receipt.targets.length ||
      !names(check.allowed_axioms) || !check.allowed_axioms.every(a => standard.has(a)) ||
      !Array.isArray(check.theorems)) return false
  const allowed = new Set(check.allowed_axioms)
  if (!names(check.axioms) || !check.axioms.every(a => allowed.has(a))) return false
  const moduleAxioms = new Set(check.axioms)
  const audited = (items: unknown) => names(items) && items.every(a => moduleAxioms.has(a))
  const proved = new Set<string>()
  for (const row of check.theorems) {
    if (!object(row) || typeof row.name !== "string" || !row.name.trim() || proved.has(row.name) ||
        typeof row.line !== "number" || !Number.isSafeInteger(row.line) || row.line < 1 || !audited(row.axioms)) return false
    proved.add(row.name)
  }
  if (!native) {
    // Python lists theorem targets only.
    const tools = check.toolchain
    return check.scope === "theorem" && receipt.targets.every(name => proved.has(name)) &&
      (!("theorem_targets" in check) || isDeepStrictEqual(check.theorem_targets, receipt.targets)) &&
      object(tools) && tools.pin === pin && hash(tools.lean_sha256) && hash(tools.leanchecker_sha256) &&
      hash(tools.inspector_source_sha256)
  }
  // Native targets also include reviewed definitions and other declarations.
  try {
    const expected = new Set(receipt.targets.filter(name => proved.has(name)))
    if (!expected.size) return false
    if ("scope" in receipt || "theorem_targets" in receipt || "theorem_targets" in check) {
      if (receipt.scope !== "theorem" || check.scope !== "theorem" || !names(receipt.theorem_targets) ||
          !isDeepStrictEqual(check.theorem_targets, receipt.theorem_targets) ||
          !isDeepStrictEqual(new Set(receipt.theorem_targets), expected)) return false
    }
    return nativeReceipt(check, receipt)
  } catch {
    return false
  }
}

/** Compare a portable report with the inputs supplied to this operation.
 * The caller must establish provenance. Always recheck downloaded proposals locally.
 */
export function matchesPortableReply(report: unknown, source: string, spec: string,
                                     revision: string, expectedTargets?: readonly string[]): boolean {
  if (!object(report) || report.schema !== "lean-prover-report/v1" || report.scope !== "theorem" ||
      report.state !== "verified" || report.outcome !== "verified" || !hash(report.environment_sha256) ||
      report.revision !== revision || typeof revision !== "string" ||
      report.source_sha256 !== source || report.spec_sha256 !== spec || !object(report.certificate)) return false
  const cert = report.certificate
  // Fill fields omitted from the portable view without overwriting contradictory values.
  const raw = {ok: true, verified: true, verdict: "verified", partial: cert.partial,
    allowed_axioms: cert.allowed_axioms, axioms: cert.axioms,
    declarations_sha256: cert.declarations_sha256, ...report}
  if (!matchesTheoremReply(raw, source, spec)) return false
  if (expectedTargets === undefined) return true
  if (!names(expectedTargets) || !names(cert.targets) || !Array.isArray(report.theorems)) return false
  const proved = new Set(report.theorems.map(row => row.name))
  return isDeepStrictEqual(new Set(cert.targets.filter(t => proved.has(t))), new Set(expectedTargets))
}

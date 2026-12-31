/** Labels for local replies and stored reports. This code never decides a proof. */
type Fields = Record<string, unknown>;
function fields(value: unknown): value is Fields {
  return !!value && typeof value === "object" && !Array.isArray(value);
}
function names(values: unknown): values is string[] {
  return Array.isArray(values) && values.length > 0 && values.every(
    (value) => typeof value === "string" && !!value.trim(),
  ) && new Set(values).size === values.length;
}

export function reportedTheorems(report: unknown): string[] | undefined {
  if (!fields(report)) return;
  const cert = "certificate" in report ? report.certificate : report;
  if (!fields(cert)) return;
  if (("scope" in report && report.scope !== "theorem") ||
      ("scope" in cert && cert.scope !== "theorem")) return;
  const scoped = "theorem_targets" in cert || "theorem_targets" in report;
  const targets = cert.theorem_targets;
  if (scoped) {
    const outer = report.theorem_targets;
    if (!names(targets) || !names(outer) || targets.length !== outer.length ||
        targets.some((name, i) => name !== outer[i])) return;
  }
  // Earlier v1 certificates include declarations of other kinds in 'targets'.
  // Only display the intersection with the audited theorem rows.
  let selected = names(targets) ? targets : undefined;
  for (const item of cert === report ? [report] : [cert, report]) {
    if (!("theorems" in item)) continue;
    if (!Array.isArray(item.theorems)) return;
    const declared = item.theorems.map((t) => fields(t) && t.name);
    if (!names(declared)) return;
    const audited = new Set(declared);
    if ("targets" in cert) {
      if (!names(cert.targets)) return;
      const expected = cert.targets.filter((name) => audited.has(name));
      if (!expected.length) return;
      if (selected) {
        const chosen = new Set(selected);
        if (selected.length !== expected.length || expected.some((name) => !chosen.has(name))) return;
      } else {
        selected = expected;
      }
    }
    if (selected?.some((name) => !audited.has(name))) return;
  }
  if ("targets" in cert && selected) {
    if (!names(cert.targets)) return;
    const all = new Set(cert.targets);
    if (selected.some((name) => !all.has(name))) return;
  }
  return selected;
}

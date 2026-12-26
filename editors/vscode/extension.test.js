"use strict";
// The extension without VS Code: a small stand-in for its API, and one for `prover`.
// node --test editors/vscode

const assert = require("node:assert/strict");
const { createHash } = require("node:crypto");
const fs = require("node:fs");
const Module = require("node:module");
const os = require("node:os");
const path = require("node:path");
const { after, beforeEach, test } = require("node:test");

class Position {
  constructor(line, character) { Object.assign(this, { line, character }); }
  translate(lines, characters) { return new Position(this.line + lines, this.character + characters); }
}
class Range { constructor(start, end) { Object.assign(this, { start, end }); } }
class Document {
  constructor(file, text) { Object.assign(this, { fileName: file, uri: { path: file }, text, isDirty: false, saves: 0 }); }
  getText() { return this.text; }
  save() { this.saves++; this.isDirty = false; fs.writeFileSync(this.fileName, this.text); return Promise.resolve(true); }
  positionAt(offset) {
    const before = this.text.slice(0, offset).split("\n");
    return new Position(before.length - 1, before.at(-1).length);
  }
  offsetAt({ line, character }) { return this.text.split("\n").slice(0, line).join("\n").length + (line ? 1 : 0) + character; }
  lineAt(line) { return { text: this.text.split("\n")[line] }; }
}

const folder = fs.mkdtempSync(path.join(os.tmpdir(), "prover-vscode-"));
after(() => fs.rmSync(folder, { recursive: true }));
const fake = path.join(folder, "prover");
fs.writeFileSync(fake, `#!${process.execPath}
// Register the stop handler first: a SIGINT that arrives before it would kill
// the process by default, with no "stopped" marker to observe.
process.on("SIGINT", () => { fs.writeFileSync(${JSON.stringify(path.join(folder, "stopped"))}, ""); process.exit(130); });
const fs = require("node:fs"), plan = JSON.parse(fs.readFileSync(${JSON.stringify(path.join(folder, "plan.json"))}));
fs.appendFileSync(${JSON.stringify(path.join(folder, "calls"))}, JSON.stringify(process.argv.slice(2)) + "\\n");
if (plan.page) fs.writeFileSync(process.argv[process.argv.indexOf("--map") + 1], plan.page);
fs.writeSync(2, plan.says ?? "");
if (plan.waits) { setInterval(() => 0, 1000); }
else {
  const out = plan.byTool?.[process.argv[3]] ?? plan.out;
  fs.writeSync(1, typeof out === "string" ? out : JSON.stringify(out ?? ""));
  process.exitCode = plan.code ?? 0;
}
`, { mode: 0o755 });

const commands = {}, listeners = {}, marks = new Map(), panels = [];
let document, said, lamp, config, during, answers, choose, output;
const says = (kind) => async (text, ...buttons) => { said.push([kind, text, ...buttons]); return answers.shift(); };
const vscode = {
  Position, Range,
  Diagnostic: class { constructor(range, message, severity) { Object.assign(this, { range, message, severity }); } },
  DiagnosticSeverity: { Error: 0, Warning: 1, Information: 2, Hint: 3 },
  CodeAction: class { constructor(title, kind) { Object.assign(this, { title, kind }); } },
  CodeActionKind: { QuickFix: "quickfix" },
  ColorThemeKind: { Light: 1, Dark: 2, HighContrast: 3, HighContrastLight: 4 },
  ViewColumn: { Beside: -2 },
  ProgressLocation: { Notification: 15 },
  WorkspaceEdit: class { replace(uri, range, text) { Object.assign(this, { range, text }); } },
  commands: { registerCommand: (name, run) => { commands[name] = run; return {}; }, executeCommand: (...what) => said.push(["runs", ...what]) },
  languages: {
    createDiagnosticCollection: () => ({ set: (uri, found) => marks.set(uri, found), delete: (uri) => marks.delete(uri) }),
    registerCodeActionsProvider: (_, provider) => { lamp = provider; return {}; },
  },
  window: {
    get activeTextEditor() { return document && { document, selection: { active: new Position(0, 0) } }; },
    activeColorTheme: { kind: 2 },
    createWebviewPanel: (...what) => { panels.push(what); return { webview: { set html(page) { what.push(page); } } }; },
    createOutputChannel: () => ({ append() {}, appendLine: (text) => output.push(text), show: () => said.push(["log"]) }),
    showQuickPick: async (options) => choose?.(options),
    showInputBox: async (options) => {
      const value = answers.shift();
      return value && !options.validateInput(value) ? value : undefined;
    },
    showInformationMessage: says("info"), showWarningMessage: says("warning"), showErrorMessage: says("error"),
    withProgress: (options, task) => {
      const token = { isCancellationRequested: false, onCancellationRequested: (f) => { token.stop = f; return { dispose() {} }; } };
      const running = task({ report: ({ message }) => said.push(["progress", message]) }, token);
      during?.(token);
      return running;
    },
  },
  workspace: {
    getConfiguration: () => ({ get: (key, other) => config[key] ?? other }),
    openTextDocument: async () => document,
    applyEdit: async ({ range, text }) => {
      document.text = document.text.slice(0, document.offsetAt(range.start)) + text + document.text.slice(document.offsetAt(range.end));
      return true;
    },
    onDidChangeTextDocument: (f) => { listeners.change = f; return {}; },
    onDidCloseTextDocument: (f) => { listeners.close = f; return {}; },
  },
};
const load = Module._load;
Module._load = (name, ...rest) => (name === "vscode" ? vscode : load(name, ...rest));
const extension = require("./extension.js");
extension.activate({ subscriptions: [] });

const TEXT = `-- sorry, no gap
theorem a (n : Nat) : n < n + 1 := by
  sorry

/- nor -- this: sorry -/
theorem b (n : Nat) : n < 5 := by sorry -- "why"
`;
const plan = (what) => fs.writeFileSync(path.join(folder, "plan.json"), JSON.stringify(what));
const calls = () => fs.readFileSync(path.join(folder, "calls"), "utf8").trim().split("\n").filter(Boolean).map((l) => JSON.parse(l));
const gap = (line, status, more = {}) => ({ line, status, lemmas: [], counterexample: null, ...more });

beforeEach(() => {
  document = new Document(path.join(folder, "Work.lean"), TEXT);
  fs.writeFileSync(document.fileName, TEXT);
  fs.writeFileSync(path.join(folder, "calls"), "");
  said = []; answers = []; during = undefined; choose = undefined; output = []; config = { command: fake };
  marks.clear();
});

test("gaps are found in the code only", () => {
  const { gapsIn } = extension;
  assert.deepEqual(gapsIn(TEXT).map((at) => document.positionAt(at).line), [2, 5]);
  for (const none of ["-- sorry", "/- /- a -/ sorry -/", "\"sorry\"", "sorry'", "sorryAx", "my_sorry", "x.sorry", "/- a -- b", "\"\\\"sorry\""]) {
    assert.deepEqual(gapsIn(none), [], none);
  }
  for (const one of ["(sorry)", "· sorry", "'\"' sorry", "h' sorry", "/- a -- b -/ sorry", "/-- d -/ sorry -- sorry"]) {
    assert.equal(gapsIn(one).length, 1, one);
  }
});

test("a change is as small as possible", () => {
  for (const [a, b] of [["abc", "abXc"], ["aaa", "aa"], ["", "x"], ["x", ""], ["ab", "ab"], ["a sorry b", "a simp b"], ["α sorry β", "α rfl β"]]) {
    const [from, to, by] = extension.difference(a, b);
    assert.equal(a.slice(0, from) + by + a.slice(to), b);
  }
  assert.deepEqual(extension.difference("a sorry b", "a rfl b"), [2, 7, "rfl"]);
});

test("the theorem at the cursor", () => {
  const text = "@[simp] theorem Foo.a : x := y\n\nprivate lemma b' (n : Nat) :\n  n = n := rfl\n";
  assert.equal(extension.theoremAt(text, 5), "Foo.a");
  assert.equal(extension.theoremAt(text, text.length), "b'");
  assert.equal(extension.theoremAt("\n\ntheorem c : x := y", 0), undefined);
});

test("the lightbulb shows where there is a gap", () => {
  const at = (line) => lamp.provideCodeActions(document, new Range(new Position(line, 0), new Position(line, 0)));
  assert.deepEqual([0, 1, 3, 4].flatMap(at), []);
  const [fill, disprove] = at(2);
  assert.deepEqual([fill.command.command, disprove.command.command], ["prover.fill", "prover.disprove"]);
  assert.deepEqual(fill.command.arguments, [document.uri, 2]);
  assert.deepEqual(at(2).slice(2).map((a) => a.command.command), ["prover.suggestTactics", "prover.tryTactic", "prover.findLemmas"]);
});

function trials(source) {
  const start = Buffer.byteLength(source.slice(0, source.indexOf("  sorry") + 2));
  const replacement = { start, stop: start + 5, text: "omega" };
  return { ok: true, result: {
    base_sha256: createHash("sha256").update(source).digest("hex"), goals: ["n : Nat\n⊢ n < n + 1"],
    results: [{ proof: "rfl", works: false, error: "unsolved goals" },
      { proof: "omega", works: true, replacement }, { proof: "simp", works: true, goals: ["⊢ False"] }],
  } };
}

test("choose only a Lean-accepted tactic and replace the correct Unicode byte range", async () => {
  const source = TEXT.replace("Nat", "ℕ");
  document.text = source;
  document.isDirty = true;
  plan({ out: trials(source) });
  choose = (options) => {
    assert.deepEqual(options.map((opt) => opt.label), ["omega"]);
    return options[0];
  };
  await commands["prover.suggestTactics"](document.uri, 2);
  assert.equal(document.saves, 1);
  assert.equal(document.text, source.replace("  sorry", "  omega"));
  const [[call, tool, args, ...flags]] = calls();
  assert.deepEqual([call, tool, ...flags], ["call", "try_proofs", "--no-model", "--offline"]);
  assert.equal(JSON.parse(args).line, 3);
});

test("suggestions never apply after cancellation, a stale digest or a concurrent edit", async () => {
  plan({ out: trials(TEXT) });
  await commands["prover.suggestTactics"](document.uri, 2);
  assert.equal(document.text, TEXT);
  choose = () => assert.fail("stale suggestions shown");
  plan({ out: trials(TEXT + "-- new version") });
  await commands["prover.suggestTactics"](document.uri, 2);
  assert.equal(document.text, TEXT);
  plan({ out: trials(TEXT) });
  choose = (options) => { document.text += "-- changed"; return options[0]; };
  await commands["prover.suggestTactics"](document.uri, 2);
  assert.equal(document.text, TEXT + "-- changed");
});

test("display local lemmas for the actual goal and show proof steps without editing", async () => {
  plan({ byTool: {
    try_proofs: trials(TEXT),
    find_lemmas: { ok: true, result: { lemmas: ["Nat.lt_succ_self"] } },
    proof_steps: { ok: true, result: { proofs: [{ name: "a", rows: [{ code: "sorry", line: 3, goals: ["⊢ n < n + 1"], errors: [] }] }] } },
  } });
  await commands["prover.findLemmas"](document.uri, 2);
  await commands["prover.steps"](document.uri, 2);
  assert.deepEqual(calls().map((args) => args[1]), ["try_proofs", "find_lemmas", "proof_steps"]);
  assert.equal(JSON.parse(calls()[1][2]).query, "n : Nat\n⊢ n < n + 1");
  assert.ok(output.some((line) => line.includes("Nat.lt_succ_self")));
  assert.ok(output.some((line) => line.includes("3  sorry")));
  assert.equal(document.text, TEXT);
});

test("tool failures surface the reported reason without editing", async () => {
  plan({ code: 2, out: { ok: false, error: "permission denied" } });
  await commands["prover.steps"](document.uri, 2);
  assert.equal(said[0][1], "Prover: permission denied");
  assert.equal(document.text, TEXT);
});

test("filling a gap with a model enabled changes only that, and saves first", async () => {
  config.useModel = true;
  document.isDirty = true;
  const filled = TEXT.replace("  sorry\n", "  omega\n");
  plan({ says: "Checking with Lean...\n", out: { gaps: [gap(3, "filled", { proof: "omega" })], text: filled } });
  await commands["prover.fill"](document.uri, 2);
  assert.equal(document.text, filled);
  assert.equal(document.saves, 1);
  assert.deepEqual(calls(), [["fill", `${document.fileName}:3`, "--dry-run", "--json"]]);
  assert.deepEqual(said, [["progress", "Checking with Lean..."]]);
});

test("a false statement is marked with its counterexample", async () => {
  // Lean automation is the default.
  const filled = TEXT.replace("  sorry\n", "  exact\n    Nat.lt_succ_self n\n");       // the second gap moves down
  plan({ code: 1, out: { gaps: [gap(3, "filled"), gap(6, "false", { counterexample: { values: [["n", "5"]] } })], text: filled } });
  await commands["prover.fillFile"]();
  assert.equal(document.text, filled);
  assert.deepEqual(calls(), [["fill", document.fileName, "--dry-run", "--json", "--no-model"]]);
  const [note] = marks.get(document.uri);
  assert.deepEqual([note.message, note.severity, note.range.start.line], ["This is false: n = 5.", 1, 6]);
  assert.deepEqual(said, [["info", "Prover: 1 of 2 gaps filled."]]);
  listeners.change({ document, contentChanges: [{}] });
  assert.equal(marks.size, 0);
});

test("what stays open comes with lemmas", async () => {
  plan({ code: 1, out: { gaps: [gap(3, "open", { lemmas: ["Nat.lt_succ_self n : n < n.succ"] })], text: TEXT } });
  await commands["prover.fill"](document.uri, 2);
  assert.equal(document.text, TEXT);
  assert.match(marks.get(document.uri)[0].message, /^This gap is still open\. These may help:\nNat\.lt_succ_self/);
  assert.deepEqual(said, [["warning", "Prover: This gap is still open. These may help:"]]);
});

test("a file that was edited meanwhile is left alone", async () => {
  plan({ out: { gaps: [gap(3, "filled")], text: TEXT.replace("  sorry", "  omega") } });
  during = () => { document.text += "-- more\n"; };
  answers = ["Show the result"];
  await commands["prover.fill"](document.uri, 2);
  assert.equal(document.text, `${TEXT}-- more\n`);
  assert.match(said[0][1], /edited in the meantime/);
  assert.deepEqual(said.at(-1), ["log"]);
});

test("a counterexample on request", async () => {
  plan({ out: [{ line: 6, verdict: "false", values: [["n", "5"]] }] });
  await commands["prover.disprove"](document.uri, 5);
  assert.deepEqual(calls(), [["disprove", `${document.fileName}:6`, "--json"]]);
  assert.deepEqual(said, [["warning", "Prover: This is false: n = 5."]]);
  assert.equal(marks.get(document.uri)[0].range.start.line, 5);
  plan({ code: 1, out: [{ line: 6, verdict: "unknown", values: null }] });
  await commands["prover.disprove"](document.uri, 5);
  assert.match(said.at(-1)[1], /does not make it true/);
});

test("checking and shortening", async () => {
  plan({ code: 1, out: `not verified: ${document.fileName} (1 problem)\n  2 gaps\n` });
  await commands["prover.check"]();
  assert.deepEqual(said, [["warning", "Prover: not verified: Work.lean (1 problem)", "Show details"]]);
  plan({ out: { changes: [{ saved: 3 }], text: TEXT.replace("sorry -- \"why\"", "simp") } });
  await commands["prover.shorten"](document.uri, 5);
  assert.deepEqual(calls()[1], ["shorten", `${document.fileName}:b`, "--dry-run", "--json"]);
  assert.ok(document.text.endsWith("n < 5 := by simp\n"));
  assert.match(said.at(-1)[1], /b is 3 characters shorter/);
});

test("the map of the project opens beside the editor", async () => {
  plan({ code: 1, page: "<!doctype html>\n<html lang=\"en\">map" });
  await commands["prover.status"]();
  const [[id, title, column, options, page]] = panels;
  assert.deepEqual([id, title, column, options], ["prover.status", "Prover: what is left", -2, { enableScripts: true }]);
  assert.equal(page, "<!doctype html>\n<html style=\"color-scheme: dark\" lang=\"en\">map");
  const [[command, where, flag, file]] = calls();
  assert.deepEqual([command, where, flag], ["status", folder, "--map"]);
  assert.ok(!fs.existsSync(path.dirname(file)));             // nothing is left behind
});

test("stopping ends the command, and changes nothing", async () => {
  plan({ waits: true, says: "ready\n" });
  during = (token) => setTimeout(function wait() {
    if (!said.some(([kind]) => kind === "progress")) return setTimeout(wait, 20);
    token.isCancellationRequested = true;
    token.stop();
  }, 20);
  await commands["prover.fill"](document.uri, 2);
  assert.ok(fs.existsSync(path.join(folder, "stopped")));
  assert.equal(document.text, TEXT);
  assert.deepEqual(said, [["progress", "ready"]]);
});

test("one job for a file at a time", async () => {
  plan({ out: { gaps: [], text: TEXT } });
  await Promise.all([commands["prover.fill"](document.uri, 2), commands["prover.check"]()]);
  assert.deepEqual(calls().length, 1);
  assert.ok(said.some(([, text]) => text.includes("still working on Work.lean")));
});

test("errors say what to do", async () => {
  plan({ code: 2, says: "Checking...\nprover: Demo is imported but not built. Run `lake build`.\n" });
  await commands["prover.fill"](document.uri, 2);
  assert.deepEqual(said.at(-1), ["error", "Prover: Demo is imported but not built. Run `lake build`.", "Show details"]);
  plan({ code: 1, out: "", says: "Traceback...\nMemoryError\n" });
  await commands["prover.fill"](document.uri, 2);
  assert.deepEqual(said.at(-1), ["error", "Prover: MemoryError", "Show details"]);
  config.command = path.join(folder, "nowhere");
  answers = ["Set the path"];
  await commands["prover.fill"](document.uri, 2);
  assert.match(said.at(-2)[1], /nowhere was not found/);
  assert.deepEqual(said.at(-1), ["runs", "workbench.action.openSettings", "prover.command"]);
});

test("package.json offers what the extension has", () => {
  const { contributes, main } = require("./package.json");
  assert.deepEqual(contributes.commands.map((c) => c.command).sort(), Object.keys(commands).sort());
  assert.deepEqual(contributes.menus.commandPalette.map((c) => c.command).sort(), Object.keys(commands).sort());
  assert.ok(fs.existsSync(path.join(__dirname, main)));
  // A project must not decide which program runs.
  assert.equal(contributes.configuration.properties["prover.command"].scope, "machine");
});

test("a lemma selection is checked with Lean and needs a separate confirmation", async () => {
  const proof = "apply Nat.lt_succ_self";
  const success = trials(TEXT);
  const row = success.result.results[1];
  row.proof = row.replacement.text = proof;
  plan({ byTool: {
    try_proofs: success,
    find_lemmas: { ok: true, result: { lemmas: ["Nat.lt_succ_self (n : Nat) : n < n.succ", "invalid;signature"] } },
  } });
  const seen = [];
  choose = (options) => {
    assert.equal(document.text, TEXT);
    seen.push(options.map((item) => item.label));
    return options[0];
  };
  await commands["prover.findLemmas"](document.uri, 2);
  assert.deepEqual(seen, [["Nat.lt_succ_self"], [proof]]);
  assert.deepEqual(calls().map((args) => args[1]), ["try_proofs", "find_lemmas", "try_proofs"]);
  assert.ok(JSON.parse(calls()[2][2]).proofs.includes(proof));
  assert.equal(document.text, TEXT.replace("  sorry", "  " + proof));
});

test("lemma lookup skips stale goals and explains empty results", async () => {
  plan({ out: trials(TEXT + " ") });
  await commands["prover.findLemmas"](document.uri, 2);
  assert.equal(calls().length, 1);
  assert.match(said.at(-1)[1], /file changed/);
  plan({ byTool: { try_proofs: trials(TEXT), find_lemmas: { ok: true, result: { lemmas: [] } } } });
  await commands["prover.findLemmas"](document.uri, 2);
  assert.match(said.at(-1)[1], /no related lemmas/);
  assert.equal(document.text, TEXT);
});

test("manual tactics must be checked and the exact accepted replacement must match", async () => {
  answers = ["sorry", "omega"];
  let offered = false;
  choose = (options) => { offered = true; return options[0]; };
  plan({ out: trials(TEXT) });
  await commands["prover.tryTactic"](document.uri, 2);
  assert.equal(calls().length, 0);
  const bad = trials(TEXT);
  bad.result.results[1].replacement.text = "admit";
  plan({ out: bad });
  await commands["prover.tryTactic"](document.uri, 2);
  assert.equal(offered, false);
  assert.equal(document.text, TEXT);
  answers = [" omega "];
  plan({ out: trials(TEXT) });
  await commands["prover.tryTactic"](document.uri, 2);
  assert.deepEqual(JSON.parse(calls().at(-1)[2]).proofs, ["omega"]);
  assert.equal(document.text, TEXT.replace("  sorry", "  omega"));
});

test("a changed disk file or document version invalidates the open suggestion picker", async () => {
  plan({ out: trials(TEXT) });
  choose = (options) => { fs.writeFileSync(document.fileName, TEXT + "-- external"); return options[0]; };
  await commands["prover.suggestTactics"](document.uri, 2);
  assert.equal(document.text, TEXT);
  assert.equal(fs.readFileSync(document.fileName, "utf8"), TEXT + "-- external");
  fs.writeFileSync(document.fileName, TEXT);
  document.version = 7;
  choose = (options) => { document.version++; return options[0]; };
  await commands["prover.suggestTactics"](document.uri, 2);
  assert.equal(document.text, TEXT);
});

test("cursor actions never target a different line after a gap disappears", async () => {
  document.text = TEXT.replace("  sorry", "  omega");
  await commands["prover.suggestTactics"](document.uri, 2);
  assert.equal(calls().length, 0);
  assert.match(said[0][1], /exactly one sorry/);
});

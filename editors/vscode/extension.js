"use strict";
/**
 * Prover in VS Code: fills the `sorry` at the cursor, looks for counterexamples, checks
 * and shortens proofs. The work is done by the `prover` command; this file only starts
 * it, shows what it says, and puts its result into the editor as one change to undo.
 */

const { spawn } = require("node:child_process");
const { createHash } = require("node:crypto");
const fs = require("node:fs/promises");
const os = require("node:os");
const path = require("node:path");
const vscode = require("vscode");

const LEAN = [{ language: "lean4", scheme: "file" }, { language: "lean", scheme: "file" }];
const SOURCE = "Prover";

/** Where `sorry` stands in the code, and not in a comment or a string. */
function gapsIn(text) {
  const outside = /\/-|--[^\n]*|"(?:[^"\\]|\\[^])*"|(?<![\w'])'(?:[^'\\]|\\[^])'|(?<![\w.'!?])sorry(?![\w'!?])/g;
  const inside = /\/-|-\//g;                          // comments can stand in comments
  const found = [];
  let depth = 0;
  for (let at = 0; ; ) {
    const token = depth ? inside : outside;
    token.lastIndex = at;
    const m = token.exec(text);
    if (!m) return found;
    if (m[0] === "/-") depth++;
    else if (m[0] === "-/") depth--;
    else if (m[0] === "sorry") found.push(m.index);
    at = m.index + m[0].length;
  }
}

/** The theorem whose text has this offset in it: the last one that begins before. */
function theoremAt(text, offset) {
  const start = /^(?:@\[[^\]]*\]\s*)*(?:(?:private|protected|public)\s+)*(?:theorem|lemma)\s+([^\s({[:⦃]+)/gm;
  let name;
  for (const m of text.matchAll(start)) {
    if (m.index > offset) break;
    name = m[1];
  }
  return name;
}

/** The smallest piece to replace: [from, to, by what]. */
function difference(before, after) {
  const most = Math.min(before.length, after.length);
  let head = 0;
  while (head < most && before[head] === after[head]) head++;
  let tail = 0;
  while (tail < most - head && before[before.length - 1 - tail] === after[after.length - 1 - tail]) tail++;
  return [head, before.length - tail, after.slice(head, after.length - tail)];
}

/** Prover marks the replacement in UTF-8 bytes. VS Code counts UTF-16 units.
 * Refuse stale results and edits that do not cover exactly the selected gap. */
function applySuggestion(source, digest, edit, gap) {
  if (createHash("sha256").update(source).digest("hex") !== digest || !edit) return;
  const { start, stop, text } = edit;
  const bytes = Buffer.from(source);
  const at = Buffer.byteLength(source.slice(0, gap));
  if (!Number.isSafeInteger(start) || !Number.isSafeInteger(stop) ||
      start < 0 || start > at || stop !== at + 5 || stop > bytes.length ||
      source.slice(gap, gap + 5) !== "sorry" || typeof text !== "string" || !text.trim()) return;
  const head = bytes.subarray(0, start).toString();
  if (!Buffer.from(head).equals(bytes.subarray(0, start))) return;
  if (!/^(?:exact\s+|\s*)$/.test(bytes.subarray(start, at).toString())) return;
  return head + text + bytes.subarray(stop).toString();
}

function activate(context) {
  const log = vscode.window.createOutputChannel(SOURCE);
  const marks = vscode.languages.createDiagnosticCollection("prover");
  const working = new Set();                           // files that Prover is busy with

  const settings = () => vscode.workspace.getConfiguration("prover");

  /**
   * Run `prover`. The answer has what it `found` (with --json as data), and whether it is
   * `done`. It is null when the user stopped it.
   */
  function run(args, cwd, token, progress) {
    const command = settings().get("command", "prover");
    const tool = args[0] === "call";
    log.appendLine(`\n> ${[command, ...(tool ? args.slice(0, 2) : args)].join(" ")}`);
    return new Promise((resolve, reject) => {
      const child = spawn(command, args, { cwd });
      let out = "";
      let said = "";
      child.stdout.setEncoding("utf8").on("data", (text) => (out += text));
      child.stderr.setEncoding("utf8").on("data", (text) => {
        said += text;
        log.append(text);
        const line = said.trimEnd().split("\n").pop().trim();
        if (line) progress.report({ message: line });
      });
      // Prover closes Lean by itself when it is interrupted, so it gets time for that.
      const stop = token.onCancellationRequested(() => {
        child.kill("SIGINT");
        setTimeout(() => child.kill("SIGKILL"), 10_000).unref();
      });
      child.on("error", (e) => {
        stop.dispose();
        reject(e.code === "ENOENT" ? Object.assign(new Error(`${command} was not found.`), { missing: true }) : e);
      });
      child.on("close", (code) => {
        stop.dispose();
        if (token.isCancellationRequested) return resolve(null);
        try {
          if (tool) {
            const reply = JSON.parse(out);
            if (code !== 0 || !reply.ok || !reply.result) return reject(new Error(reply.error || "Tool call failed."));
            return resolve({ found: reply.result, done: true });
          }
          if (code !== 0 && code !== 1) throw new Error("no answer");
          resolve({ found: args.includes("--json") ? JSON.parse(out) : out, done: code === 0 });
        } catch {
          reject(new Error(said.trim().split("\n").pop().replace(/^prover: /, "") || `prover ended with code ${code}`));
        }
      });
    });
  }

  /** Save the file, then work on it with a note that can be stopped. One job for each file. */
  async function work(document, title, args) {
    if (working.has(document.fileName)) {
      vscode.window.showInformationMessage(`${SOURCE} is still working on ${path.basename(document.fileName)}.`);
      return null;
    }
    working.add(document.fileName);
    try {
      if (document.isDirty && !(await document.save())) return null;
      const before = document.getText();
      const place = { location: vscode.ProgressLocation.Notification, title: `${SOURCE}: ${title}`, cancellable: true };
      const answer = await vscode.window.withProgress(place, (progress, token) =>
        run(args, path.dirname(document.fileName), token, progress));
      return answer && { ...answer, before };
    } catch (e) {
      const choice = await vscode.window.showErrorMessage(`${SOURCE}: ${e.message}`, e.missing ? "Set the path" : "Show details");
      if (choice === "Set the path") vscode.commands.executeCommand("workbench.action.openSettings", "prover.command");
      else if (choice) log.show(true);
      return null;
    } finally {
      working.delete(document.fileName);
    }
  }

  /** Put the new text in, unless the file was edited meanwhile. */
  async function put(document, before, after) {
    if (document.getText() !== before) {
      log.appendLine(after);
      const choice = await vscode.window.showWarningMessage(
        `${SOURCE} is done, but the file was edited in the meantime. Nothing was changed.`, "Show the result");
      if (choice) log.show(true);
      return false;
    }
    const [from, to, by] = difference(before, after);
    const edit = new vscode.WorkspaceEdit();
    edit.replace(document.uri, new vscode.Range(document.positionAt(from), document.positionAt(to)), by);
    return vscode.workspace.applyEdit(edit);
  }

  const values = (found) => (found?.values ?? []).map(([name, value]) => `${name} = ${value}`).join(", ");

  /** What to say about a gap that is still there. */
  function remark(gap) {
    if (gap.status === "false") {
      const with_ = values(gap.counterexample);
      return [`This is false${with_ ? `: ${with_}` : ""}.`, vscode.DiagnosticSeverity.Warning];
    }
    if (gap.status === "data") return ["A value is missing here. Only you can choose it.", vscode.DiagnosticSeverity.Information];
    const help = gap.lemmas?.length ? ` These may help:\n${gap.lemmas.join("\n")}` : "";
    return [`This gap is still open.${help}`, vscode.DiagnosticSeverity.Information];
  }

  /** Underline the gaps that are left. `lines` is where they were before the change. */
  function mark(document, gaps, line) {
    const left = gaps.filter((g) => g.status !== "filled");
    let places = gapsIn(document.getText()).map((at) => document.positionAt(at));
    if (line !== undefined) places = places.filter((p) => p.line === line);
    if (places.length !== left.length) places = left.map((g) => new vscode.Position(g.line - 1, 0));
    marks.set(document.uri, left.map((gap, i) => {
      const [text, severity] = remark(gap);
      const note = new vscode.Diagnostic(new vscode.Range(places[i], places[i].translate(0, "sorry".length)), text, severity);
      note.source = SOURCE;
      return note;
    }));
  }

  async function fill(document, line) {
    const target = line === undefined ? document.fileName : `${document.fileName}:${line + 1}`;
    const model = settings().get("useModel", false) ? [] : ["--no-model"];
    const answer = await work(document, line === undefined ? "filling all gaps" : `filling the gap in line ${line + 1}`,
      ["fill", target, "--dry-run", "--json", ...model]);
    if (!answer) return;
    const { gaps, text } = answer.found;
    if (!gaps.length) return void vscode.window.showInformationMessage(`${SOURCE}: there is no \`sorry\` here.`);
    const filled = gaps.filter((g) => g.status === "filled");
    if (filled.length && !(await put(document, answer.before, text))) return;
    mark(document, gaps, filled.length ? undefined : line);
    const empty = filled.some((g) => g.contradictory_assumptions);
    if (empty) {
      vscode.window.showWarningMessage(`${SOURCE}: filled, but the assumptions contradict each other. So this theorem says nothing.`);
    } else if (gaps.length > 1) {
      vscode.window.showInformationMessage(`${SOURCE}: ${filled.length} of ${gaps.length} gaps filled.`);
    } else if (!filled.length) {
      vscode.window.showWarningMessage(`${SOURCE}: ${remark(gaps[0])[0].split("\n")[0]}`);
    }
  }

  async function disprove(document, line) {
    const answer = await work(document, `looking for a counterexample in line ${line + 1}`,
      ["disprove", `${document.fileName}:${line + 1}`, "--json"]);
    if (!answer) return;
    const [found] = answer.found;
    if (!found) return void vscode.window.showInformationMessage(`${SOURCE}: there is no \`sorry\` here.`);
    if (found.verdict === "false") {
      const gap = { status: "false", line: line + 1, counterexample: found };
      mark(document, [gap], line);
      vscode.window.showWarningMessage(`${SOURCE}: ${remark(gap)[0]}`);
    } else {
      vscode.window.showInformationMessage(found.verdict === "true" ? `${SOURCE}: this is true.`
        : `${SOURCE}: no counterexample found. That does not make it true.`);
    }
  }

  async function check(document) {
    const answer = await work(document, "checking the file", ["check", document.fileName]);
    if (!answer) return;
    log.append(answer.found);
    const say = answer.done ? vscode.window.showInformationMessage : vscode.window.showWarningMessage;
    const first = answer.found.trim().split("\n")[0].replace(document.fileName, path.basename(document.fileName));
    if (await say(`${SOURCE}: ${first}`, "Show details")) log.show(true);
  }

  const call = (document, title, name, args) => work(document, title,
    ["call", name, JSON.stringify({ path: path.basename(document.fileName), ...args }), "--no-model", "--offline"]);

  async function suggest(document, line, mode = "suggest") {
    const text = document.getText();
    const version = document.version;
    const unchanged = () => !document.isClosed && document.version === version && document.getText() === text;
    const changed = () => vscode.window.showWarningMessage(`${SOURCE}: the file changed. Run again for the current goal.`);
    const gaps = gapsIn(text).filter((at) => document.positionAt(at).line === line);
    if (gaps.length !== 1) {
      return void vscode.window.showInformationMessage(`${SOURCE}: choose a line with exactly one sorry.`);
    }
    const digest = createHash("sha256").update(text).digest("hex");
    async function tryProofs(proofs) {
      if (!unchanged()) return void changed();
      const trial = await call(document, "checking tactics", "try_proofs", { line: line + 1, proofs });
      if (!trial) return;
      if (!unchanged() || trial.before !== text || trial.found.base_sha256 !== digest) return void changed();
      return trial.found;
    }

    let proofs = ["rfl", "assumption", "simp", "omega", "ring", "linarith", "aesop", "grind"];
    if (mode === "custom") {
      const tactic = await vscode.window.showInputBox({
        title: "Check a tactic at this gap",
        prompt: "Lean will try this tactic before you choose whether to insert it.",
        placeHolder: "simpa using Nat.lt_succ_self n",
        validateInput: (input) => !input.trim() || input.length > 2000 || /\b(?:sorry|admit)\b/.test(input)
          ? "Enter a tactic of up to 2,000 characters without sorry or admit." : undefined,
      });
      if (!tactic?.trim()) return;
      proofs = [tactic.trim()];
    }
    if (mode === "lemmas") {
      const trial = await tryProofs(["assumption"]);
      if (!trial) return;
      const query = trial.goals?.[0];
      if (!query) return void vscode.window.showInformationMessage(`${SOURCE}: no goal found.`);
      const answer = await call(document, "finding lemmas", "find_lemmas", { query });
      if (!answer) return;
      if (!unchanged() || answer.before !== text) return void changed();
      const lemmas = answer.found.lemmas;
      log.appendLine([query, ...lemmas].join("\n\n"));
      if (!lemmas.length) return void vscode.window.showInformationMessage(`${SOURCE}: no related lemmas in this file's imports.`);
      // Keep the full signatures in Output. Only plain Lean identifiers enter a tactic.
      const options = [];
      for (const signature of lemmas) {
        const name = signature.split(/\s/)[0];
        if (/^[\p{L}_][\p{L}\p{N}_'?!]*(?:\.[\p{L}_][\p{L}\p{N}_'?!]*)*$/u.test(name)) {
          options.push({ label: name, detail: signature });
        }
      }
      if (!options.length) return log.show(true);
      const choice = await vscode.window.showQuickPick(options, {
        title: query.split("\n").at(-1), placeHolder: "Choose a lemma to try with Lean", matchOnDetail: true,
      });
      if (!choice) return;
      const name = choice.label;
      proofs = [`exact ${name}`, `apply ${name}`, `simpa using ${name}`, `simp only [${name}]`];
    }
    const trial = await tryProofs(proofs);
    if (!trial) return;
    const choices = [];
    log.appendLine((trial.goals || []).join("\n"));
    for (const row of trial.results) {
      if (!row.works || row.goals?.length) {
        log.appendLine([row.proof, row.error, row.hint, ...(row.goals || [])].filter(Boolean).join("\n"));
        continue;
      }
      if (!proofs.includes(row.proof)) continue;
      const replacement = row.replacement?.text;
      if (![row.proof, `by ${row.proof}`, `(by ${row.proof})`, `(${row.proof})`].includes(replacement)) continue;
      const after = applySuggestion(text, digest, row.replacement, gaps[0]);
      if (after) choices.push({ label: row.proof, detail: after.split("\n")[line].trim(), after });
    }
    if (!choices.length) {
      const action = await vscode.window.showInformationMessage(`${SOURCE}: no tactic closed this gap.`, "Show details", "Try a tactic");
      if (action === "Show details") log.show(true);
      if (action === "Try a tactic" && unchanged()) return suggest(document, line, "custom");
      return;
    }
    const item = await vscode.window.showQuickPick(choices, {
      title: trial.goals?.[0]?.split("\n").at(-1), placeHolder: "Insert a tactic Lean accepted for this gap",
    });
    if (!item) return;
    // A watcher can lag an external edit while the picker is open.
    const disk = await fs.readFile(document.fileName).catch(() => null);
    if (!disk || createHash("sha256").update(disk).digest("hex") !== digest || !unchanged()) return void changed();
    if (await put(document, text, item.after)) marks.delete(document.uri);
    else vscode.window.showWarningMessage(`${SOURCE}: VS Code could not apply this suggestion.`);
  }

  async function showSteps(document, position) {
    const answer = await call(document, "reading proof steps", "proof_steps", { line: position.line + 1 });
    if (!answer || document.getText() !== answer.before) return;
    if (!answer.found.proofs.length) {
      return void vscode.window.showInformationMessage(`${SOURCE}: place the cursor inside a theorem to see its proof steps.`);
    }
    for (const proof of answer.found.proofs) {
      log.appendLine(proof.name);
      for (const row of proof.rows) {
        log.appendLine([`${row.line}  ${row.code}`, ...row.goals, ...row.errors].join("\n"));
      }
    }
    log.show(true);
  }

  async function shorten(document, position) {
    const name = theoremAt(document.getText(), document.offsetAt(position));
    if (!name) return void vscode.window.showInformationMessage(`${SOURCE}: there is no theorem at the cursor.`);
    const answer = await work(document, `shortening ${name}`, ["shorten", `${document.fileName}:${name}`, "--dry-run", "--json"]);
    if (!answer) return;
    const { changes, text } = answer.found;
    const saved = changes.reduce((sum, c) => sum + c.saved, 0);
    if (saved && !(await put(document, answer.before, text))) return;
    vscode.window.showInformationMessage(saved ? `${SOURCE}: ${name} is ${saved} characters shorter.` : `${SOURCE}: no shorter proof found.`);
  }

  /** The map of the project, as a page next to the editor. */
  async function status(document) {
    const folder = await fs.mkdtemp(path.join(os.tmpdir(), "prover-"));
    try {
      const file = path.join(folder, "map.html");
      const answer = await work(document, "reading the project", ["status", path.dirname(document.fileName), "--map", file]);
      if (!answer) return;
      const page = await fs.readFile(file, "utf8");
      const { Light, HighContrastLight } = vscode.ColorThemeKind;
      const theme = [Light, HighContrastLight].includes(vscode.window.activeColorTheme.kind) ? "light" : "dark";
      const panel = vscode.window.createWebviewPanel("prover.status", `${SOURCE}: what is left`, vscode.ViewColumn.Beside, { enableScripts: true });
      panel.webview.html = page.replace("<html", `<html style="color-scheme: ${theme}"`);
    } finally {
      await fs.rm(folder, { recursive: true, force: true });
    }
  }

  /** The nearest gap: in the line itself, or the only one of the file. */
  function gapLine(document, line) {
    const lines = gapsIn(document.getText()).map((at) => document.positionAt(at).line);
    return lines.includes(line) || lines.length !== 1 ? line : lines[0];
  }

  /** A command for the open file, or for what the lightbulb was about. */
  const command = (name, action) => vscode.commands.registerCommand(name, async (uri, line) => {
    const document = uri ? await vscode.workspace.openTextDocument(uri) : vscode.window.activeTextEditor?.document;
    if (!document) return;
    const cursor = new vscode.Position(line ?? vscode.window.activeTextEditor?.selection.active.line ?? 0, 0);
    await action(document, cursor);
  });

  const lightbulb = {
    provideCodeActions(document, range) {
      const action = (title, name, line) => {
        const found = new vscode.CodeAction(title, vscode.CodeActionKind.QuickFix);
        found.command = { title, command: name, arguments: [document.uri, line] };
        return found;
      };
      // Most lines have no gap: do not read the whole file for those.
      let near = false;
      for (let i = range.start.line; i <= range.end.line && !near; i++) near = document.lineAt(i).text.includes("sorry");
      if (!near) return [];
      const line = gapsIn(document.getText()).map((at) => document.positionAt(at).line)
        .find((l) => l >= range.start.line && l <= range.end.line);
      if (line === undefined) return [];
      return [action("Fill this gap with Prover", "prover.fill", line),
        action("Look for a counterexample with Prover", "prover.disprove", line),
        action("Suggest checked tactics", "prover.suggestTactics", line),
        action("Try a tactic at this gap", "prover.tryTactic", line),
        action("Find lemmas for this goal", "prover.findLemmas", line)];
    },
  };

  context.subscriptions.push(
    log, marks,
    vscode.languages.registerCodeActionsProvider(LEAN, lightbulb, { providedCodeActionKinds: [vscode.CodeActionKind.QuickFix] }),
    vscode.workspace.onDidChangeTextDocument((e) => { if (e.contentChanges.length) marks.delete(e.document.uri); }),
    vscode.workspace.onDidCloseTextDocument((document) => marks.delete(document.uri)),
    command("prover.fill", (document, at) => fill(document, gapLine(document, at.line))),
    command("prover.fillFile", (document) => fill(document)),
    command("prover.disprove", (document, at) => disprove(document, gapLine(document, at.line))),
    command("prover.check", check),
    command("prover.shorten", shorten),
    command("prover.suggestTactics", (document, at) => suggest(document, at.line)),
    command("prover.tryTactic", (document, at) => suggest(document, at.line, "custom")),
    command("prover.findLemmas", (document, at) => suggest(document, at.line, "lemmas")),
    command("prover.steps", showSteps),
    command("prover.status", status),
  );
}

module.exports = { activate, gapsIn, theoremAt, difference, applySuggestion };

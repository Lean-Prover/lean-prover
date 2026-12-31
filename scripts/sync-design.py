"""Emit committed, standalone copies for independently built repositories."""
import argparse
import json
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHARED = ROOT / "shared"
DEST = ROOT.parent
PALETTE = json.loads((SHARED / "tokens.json").read_text())
sys.path.insert(0, str(ROOT / "agent"))
sys.path.insert(0, str(ROOT / "scripts"))
from proofkit.trace import proof_tree
from public_recording import recording_lock


def archive(pin):
    """Index the existing trace_state transcript. Never issue a verdict."""
    org = DEST / "lean-prover-org-web"
    source = (org / "public/even-sum.lean").read_text()
    record = json.loads((org / "src/data/replay.json").read_text())
    transcript = record["rows"]
    if (record["toolchain"] != pin or not transcript or transcript[-1]["goals"]
            or not all("⊢" in row["goals"] for row in transcript[:-1])
            or "\n".join(row["code"] for row in transcript) + "\n" != source):
        raise ValueError("The even_sum recording must match the pinned public source.")
    line, steps = 1, []
    for row in transcript:
        state = row["goals"]
        steps.append({"line": line, "code": row["code"], "goals": [state] if state else []})
        line += row["code"].count("\n") + 1
    tree = proof_tree({"line":1, "name":"even_sum", "rows":steps, "finished":True}, source)
    if tree["ambiguous"] or tree["open"] or len(tree["steps"]) != len(transcript):
        raise ValueError("Review the archived proof transitions.")
    return {"format":"lean-prover-archive/v1", "source":source, "tree":tree,
            "axioms":record["axioms"], "toolchain":pin}


def declarations(theme):
    return "\n".join(f"  --lp-{key}: {color};" for key, color in PALETTE[theme].items())


def assets():
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    pin = (ROOT / "lean/lean-toolchain").read_text().strip()
    recorded = archive(pin)
    yield "lean-prover-studio-web/assets/even-sum.lean", recorded["source"]
    for directory in ("lean-prover-org-web/public", "lean-prover-studio-web/assets",
                      "lean-prover-studio/assets/editor"):
        yield f"{directory}/even-sum-trace.json", json.dumps(
            recorded, indent=2, ensure_ascii=False) + "\n"
    proof = (SHARED / "swap-and.lean").read_text()
    spec = proof.replace("· exact h.left", "· sorry")
    recording = (SHARED / "swap-and-record.json").read_text()
    lock = recording_lock(recording, proof, spec, pin)
    version_fields = {"version":version, "lean":pin.split(":v")[-1], "toolchain":pin}
    yield "lean-prover-studio/assets/versions.json", json.dumps(version_fields, indent=2) + "\n"
    for item in ("lean-prover-org-web/src/data", "lean-prover-studio-web/assets"):
        yield f"{item}/versions.json", json.dumps({**version_fields, "recording": lock}, indent=2) + "\n"
    css = f"""/* Generated from lean-prover-cli/shared by scripts/sync-design.py */
:root {{
  --lp-mono: 'JetBrains Mono', 'SFMono-Regular', Consolas, 'Liberation Mono', 'DejaVu Sans Mono', monospace;
  --lp-font: -apple-system, BlinkMacSystemFont, Inter, 'Segoe UI', system-ui, sans-serif;
}}
:root, :root[data-theme="dark"] {{
  color-scheme: dark;
{declarations('dark')}
}}
:root[data-theme="light"] {{
  color-scheme: light;
{declarations('light')}
}}
@media (prefers-color-scheme: light) {{
  :root[data-theme="system"] {{
    color-scheme: light;
{declarations('light')}
  }}
}}
""" + (SHARED / "components.css").read_text()
    styles = {
        "text": ("identifier", "editor"), "selection": ("text", "selected"),
        "cursor": ("gold", None), "current-line": (None, "line"),
        "line-numbers": ("muted", "editor"), "current-line-number": ("gold", "line"),
        "bracket-match": ("gold", "selected"), "search-match": ("gold", "target"),
        "def:comment": ("comment", None), "def:preprocessor": ("keyword", None),
        "def:keyword": ("keyword", None), "def:string": ("success", None),
        "def:number": ("type", None), "lean-prover:type": ("type", None),
        "lean-prover:tactic": ("tactic", None), "lean-prover:error": ("error", None),
        "lean-prover:keyword": ("keyword", None), "lean:keyword": ("keyword", None),
    }
    for theme, colors in PALETTE.items():
        rows = [f'<style-scheme id="proof-{theme}" name="Proof {theme}" version="1.0">']
        for name, (fg, bg) in styles.items():
            row = f'  <style name="{name}"'
            if fg:
                row += f' foreground="{colors[fg]}"'
            if bg:
                row += f' background="{colors[bg]}"'
            rows.append(row + "/>")
        rows.append("</style-scheme>")
        yield f"lean-prover-studio/assets/editor/proof-{theme}.xml", "\n".join(rows) + "\n"
    schema = (SHARED / "verification-report.schema.json").read_text()
    yield "lean-prover-org-web/public/schemas/verification-report-v1.json", schema
    yield "lean-prover-cli/agent/proofkit/verification-report.schema.json", schema
    # The local viewer ZIP also runs with Python -I and no installed SDK.
    # Ship the exact proofkit reader and Blood encoding with the two launchers.
    reader = (ROOT / "agent/proofkit/report.py").read_text()
    if reader.count("from .toolchain import PIN") != 1:
        raise ValueError("Review the standalone proof reader before syncing")
    yield "lean-prover-org-web/scripts/proof_replies.py", (
        "# Generated from agent/proofkit/report.py by lean-prover-cli/scripts/sync-design.py\n"
        + reader.replace("from .toolchain import PIN", f"PIN = {json.dumps(pin)}")
    )
    for file in ("receipt_json.blood", "receipt_reader.blood"):
        source = (ROOT / "blood" / file).read_text()
        if source.count("namespace prover") != 1:
            raise ValueError(f"Review {file} before syncing")
        for folder, namespace in (("lean-prover-org-web/blood", "leanweb"), ("lean-prover-studio", "studio")):
            header = f"// Generated from blood/{file} by lean-prover-cli/scripts/sync-design.py\n"
            contents = source.replace("namespace prover", f"namespace {namespace}")
            if file == "receipt_reader.blood":
                contents += f"\npriv fn lean_pin() -> str {{ {json.dumps(pin)} }}\n"
            yield f"{folder}/{file}", header + contents
    svg = (SHARED / "tree.svg").read_text()
    for web in ("lean-prover-org-web/public", "lean-prover-studio-web/assets"):
        yield f"{web}/lean-prover.css", css
        yield f"{web}/tree.svg", svg
        yield f"{web}/swap-and.lean", proof
        yield f"{web}/swap-and-spec.lean", spec
        yield f"{web}/swap-and-record.json", recording
    yield "lean-prover-studio/assets/lean-prover-studio.svg", svg
    # One source of truth for the two reviewed development examples.
    demo = (ROOT.parent / "lean-prover-studio/examples/ProofLab/Logic/Basics.lean").read_text()
    yield "lean-prover-studio/assets/editor/swap-and-spec.lean", spec
    yield "lean-prover-studio-web/cloud/fixtures/Logic.lean", spec
    yield "lean-prover-studio-web/cloud/fixtures/Basics.lean", demo
    body = "// Generated by lean-prover-cli/scripts/sync-design.py\nnamespace studio\n\n"
    body += "priv fn color(key: str, light: bool = false) -> str {\n    match key {\n"
    for key, value in PALETTE["dark"].items():
        body += f'        "{key}" => if light {{ "{PALETTE["light"][key]}" }} else {{ "{value}" }},\n'
    body += '        _ => if light { "#132039" } else { "#F1F3F6" },\n    }\n}\n'
    body += f'\npriv fn tree_mark() -> str {{ r##"{svg.strip()}"## }}\n'
    yield "lean-prover-studio/palette.blood", body
    mapping = (ROOT / "blood/prompt_editing.blood").read_text().split(
        "let v = match ui.line[i..ui.cursor] {", 1
    )[1].split("_ => return false,", 1)[0]
    yield "lean-prover-studio/symbols.blood", (
        "// Generated from blood/prompt_editing.blood by scripts/sync-design.py\n"
        "namespace studio\n\npriv fn lean_symbol(key: str) -> str {\n    match key {"
        + mapping + '_ => "",\n    }\n}\n'
    )
    # Generate the same symbol table for the docs practice field and Cloud.
    # Parse the quoted alternatives so a literal "|" or "\\" remains a key.
    quoted = r'"(?:\\.|[^"\\])*"'
    keys = {}
    for aliases, target in re.findall(rf"((?:{quoted}\s*\|?\s*)+)=>\s*({quoted})\s*,", mapping):
        for name in re.findall(quoted, aliases):
            key = json.loads(name)
            if key in keys:
                raise ValueError(f"Duplicate input sequence {key}")
            keys[key] = json.loads(target)
    if len(set(keys.values())) != mapping.count("=>") or not keys:
        raise ValueError("Review changed Blood input syntax before synchronizing")
    symbols = json.dumps(keys, indent=2, ensure_ascii=False)
    code = (SHARED / "lean-input.ts").read_text().replace("/* table */ {}", symbols)
    for folder in ("lean-prover-org-web/src/scripts", "lean-prover-studio-web/frontend"):
        header = "// Generated by lean-prover-cli/scripts/sync-design.py\n"
        yield f"{folder}/lean-input.ts", header + code
        yield f"{folder}/receipt-targets.ts", header + (SHARED / "receipt-targets.ts").read_text()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    stale = []
    for path, content in assets():
        target = DEST / path
        if args.check:
            if not target.is_file() or target.read_text() != content:
                stale.append(path)
        elif not target.is_file() or target.read_text() != content:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
    if stale:
        raise SystemExit("Run scripts/sync-design.py to update " + ", ".join(stale))

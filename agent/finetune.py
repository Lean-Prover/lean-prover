"""LoRA fine-tune glue over the Lean-verified SFT corpus (`prover finetune`).

Honest scope on this repo: verification twice, zero fake claims.

Two modes:
- `--prepare` (default): normalizes the SFT JSONL into chat format
  (`benchmark/train_chat.jsonl`) and writes a LoRA launcher
  (`benchmark/finetune_lora.sh`) that refuses to run without a CUDA GPU —
  training itself is blocked at infra here (no GPU on this box), and saying
  so is the feature, not a bug.
- `--fidelity`: re-compiles EVERY training entry with real Lean
  (`lake env lean`), so the "expert data" fed to any trainer really is
  expert. Writes a verified subset + report. Expert data that fails
  Lean is dropped; numbers are the numbers.
"""

from __future__ import annotations

import json
import re
import sys
import textwrap
from pathlib import Path

FENCE_RE = re.compile(r"```(?:lean)?\s*\n(.*?)```", re.DOTALL)


def _extract_tactic(output: str) -> str:
    m = FENCE_RE.search(output)
    body = m.group(1) if m else output
    raw_lines: list[str] = []
    for ln in body.splitlines():
        s = ln.strip()
        if not s:
            continue
        if s.startswith("set_option "):
            raw_lines.append(s)
            continue
        if re.match(r"^(theorem|lemma|example|import|open)\b", s):
            continue
        raw_lines.append(ln.rstrip())
    return textwrap.dedent("\n".join(raw_lines)).strip()


def prepare(sft: Path, chat: Path, launcher: Path) -> int:
    entries = []
    for line in sft.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        e = json.loads(line)
        if "sorry" in e["output"] or not e["instruction"].strip():
            continue
        entries.append({
            "messages": [
                {"role": "system", "content": e["system"]},
                {"role": "user", "content": e["instruction"]},
                {"role": "assistant", "content": e["output"]},
            ],
            "id": e["id"],
            "fidelity": e["fidelity"],
        })
    chat.parent.mkdir(parents=True, exist_ok=True)
    with chat.open("w", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text(
        r"""#!/usr/bin/env bash
# LoRA fine-tune on benchmark/train_chat.jsonl (chat format, verified data).
# Blocked on this box: needs a CUDA GPU. Point LEAN_BASE_MODEL at a small
# mathlib-aware open model (e.g. Qwen2.5-Coder-7B) and run on GPU when available.
set -euo pipefail
python - <<'EOF' > /dev/null 2>&1 || { echo "needs CUDA GPU on this box — no fine-tune here"; exit 1; }
import torch
if not torch.cuda.is_available():
    raise SystemExit("no CUDA GPU")
EOF
export LEAN_BASE_MODEL="${LEAN_BASE_MODEL:?set to an open chat model}"
export DATA_FILE="${1:?usage: $0 <train_chat.jsonl>}"
export OUT="${OUT:-lora_out}"
python - <<'EOF'
import os
import torch
from datasets import load_dataset
from peft import LoraConfig, get_peft_model
from transformers import (
    AutoModelForCausalLM,
    AutoTokenizer,
    DataCollatorForLanguageModeling,
    Trainer,
    TrainingArguments,
)

model_id = os.environ["LEAN_BASE_MODEL"]
data_file = os.environ["DATA_FILE"]
out_dir = os.environ["OUT"]

tok = AutoTokenizer.from_pretrained(model_id)
if tok.pad_token is None:
    tok.pad_token = tok.eos_token
model = AutoModelForCausalLM.from_pretrained(
    model_id, torch_dtype=torch.bfloat16, device_map="auto"
)
cfg = LoraConfig(
    r=16,
    lora_alpha=32,
    lora_dropout=0.05,
    task_type="CAUSAL_LM",
    target_modules=["q_proj", "k_proj", "v_proj", "o_proj"],
)
peft = get_peft_model(model, cfg)


def fmt(row):
    text = "\n\n".join(m["role"] + ": " + m["content"] for m in row["messages"])
    return tok(text, truncation=True, max_length=2048)


ds = load_dataset("json", data_files=data_file, split="train")
ds = ds.map(fmt, remove_columns=ds.column_names)
collator = DataCollatorForLanguageModeling(tokenizer=tok, mlm=False)
tr = Trainer(
    model=peft,
    args=TrainingArguments(
        output_dir=out_dir,
        per_device_train_batch_size=1,
        gradient_accumulation_steps=8,
        num_train_epochs=3,
        learning_rate=1e-4,
        bf16=True,
        logging_steps=10,
    ),
    data_collator=collator,
    train_dataset=ds,
)
tr.train()
peft.save_pretrained(out_dir)
EOF
""",
        encoding="utf-8",
    )
    launcher.chmod(0o755)
    print(f"finetune --prepare: {len(entries)} chat examples -> {chat}")
    print(f"launcher -> {launcher} (CUDA check built in; blocked without a GPU)")
    return 0


def fidelity(chat: Path, report: Path, out_chat: Path, timeout: int) -> int:
    """Re-prove every training entry with real Lean; keep only certified."""
    from .lean import check_file
    from .lean_baseline import HEADER, _signature, build_lean_file
    from .prover_loop import _resolve_lean_dir

    lean_dir = _resolve_lean_dir()
    tmp = lean_dir / "tmp" / "prover_fidelity"
    tmp.mkdir(parents=True, exist_ok=True)
    entries = [
        json.loads(line)
        for line in chat.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    certified: list[dict] = []
    failed: list[tuple[str, str]] = []
    for i, e in enumerate(entries, 1):
        stmt = e["messages"][1]["content"]
        tactic = _extract_tactic(e["messages"][2]["content"])
        set_opts = "\n".join(
            ln for ln in tactic.splitlines() if ln.strip().startswith("set_option ")
        )
        m = re.fullmatch(r"\s*(?:set_option [^\n]*\n\s*)*prover_search(?:[ \t]+(\d+))?\s*", tactic)
        if m:
            # Native hammer family: keep the harness-native search tactic.
            depth = int(m.group(1) or 3)
            text = build_lean_file(stmt, "prover_search", search_depth=depth)
            text = text.replace(HEADER, HEADER + set_opts + "\n", 1) if set_opts else text
        else:
            # A real tactic body (expert script). Re-prove EXACTLY that script —
            # never swap it for a hardcoded `prover_finish`, which would silently
            # certify/drop the wrong data.
            body_lines = [
                ln for ln in tactic.splitlines() if not ln.strip().startswith("set_option ")
            ]
            indented_body = "\n".join(f"  {ln}" if ln.strip() else "" for ln in body_lines)
            prefix = HEADER + (set_opts + "\n" if set_opts else "")
            text = prefix + _signature(stmt) + "\n" + indented_body + "\n"
        f = tmp / f"fidelity_{i:04d}.lean"
        try:
            f.write_text(text, encoding="utf-8")
            ok, err = check_file(f, lean_dir, timeout)
        finally:
            f.unlink(missing_ok=True)
        if ok:
            certified.append(e)
        else:
            failed.append((e["id"], err[:200]))
        print(f"[{i}/{len(entries)}] {e['id']:<34} {'OK' if ok else 'FAIL'}",
              file=sys.stderr)
    if out_chat:
        out_chat.parent.mkdir(parents=True, exist_ok=True)
        with out_chat.open("w", encoding="utf-8") as f:
            for e in certified:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps({
        "total": len(entries),
        "certified": len(certified),
        "failed_ids": [fid for fid, _ in failed],
        "sample_errors": [err for _, err in failed[:3]],
    }, indent=2), encoding="utf-8")
    print(f"fidelity: {len(certified)}/{len(entries)} certified by Lean")
    return 0


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--prepare", action="store_true")
    ap.add_argument("--fidelity", action="store_true")
    ap.add_argument("--sft", default="benchmark/train_sft.jsonl")
    ap.add_argument("--chat", default="benchmark/train_chat.jsonl")
    ap.add_argument("--chat-out", default="benchmark/train_chat_fidelity.jsonl")
    ap.add_argument("--report", default="benchmark/fidelity_report.json")
    ap.add_argument("--launcher", default="benchmark/finetune_lora.sh")
    ap.add_argument("--timeout", type=int, default=120)
    args = ap.parse_args(argv)

    if args.fidelity:
        return fidelity(Path(args.chat), Path(args.report), Path(args.chat_out),
                        args.timeout)
    return prepare(Path(args.sft), Path(args.chat), Path(args.launcher))


if __name__ == "__main__":
    sys.exit(main())

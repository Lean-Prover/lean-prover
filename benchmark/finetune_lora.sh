#!/usr/bin/env bash
# LoRA fine-tune on benchmark/train_chat.jsonl (chat format, verified data).
# Blocked on this box: needs a CUDA GPU. Point LEAN_BASE_MODEL at a small
# mathlib-aware open model (e.g. Qwen2.5-Coder-7B) and run on GPU when available.
set -euo pipefail
python - <<'EOF' > /dev/null 2>&1 || { echo "needs CUDA GPU on this box — no fine-tune here"; exit 1; }
import torch
assert torch.cuda.is_available()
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

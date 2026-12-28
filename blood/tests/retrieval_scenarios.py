"""Exercise native index construction, optional retrieval and evaluation isolation."""

import hashlib
import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


class RetrievalChecks:
    def test_proof_plan_verified_helpers_only(self):
        proposal = (
            "lemma first : True := by sorry\n"
            "lemma evil : True := by run_tac unsafe\n"
            "lemma second : UNEXPECTED_AXIOM := by sorry\n"
            "lemma final : OtherUNRESOLVED := by sorry"
        )
        result = self.scripted(
            [proposal, "trivial", "exact prover_plan_1"],
            theorem="theorem demo (n : Nat) : True",
            env={**self.env, "PROVER_LEMMA_PLAN": "1"},
        )
        self.assertTrue(result["proved"])
        self.assertEqual(result["model_calls"], 3)
        self.assertEqual(result["tokens"], 30)
        self.assertIn("prover_plan_1", result["proof"])
        self.assertIn("prover_plan_3", result["proof"])
        self.assertNotIn("UNEXPECTED_AXIOM", result["proof"])
        self.assertNotIn("sorry", result["proof"])
        self.assertIn("proof planner", self.prompts[0][0]["content"])
        self.assertNotIn("run_tac", self.prompts[-1][-1]["content"])
        self.assertIn(
            "theorem prover_plan_1 : True := by\n  simp",
            self.prompts[-1][-1]["content"],
        )
        self.assertNotIn("prover_plan_2", self.prompts[-1][-1]["content"])
        self.assertEqual(
            [e["proved"] for e in self.of_type("plan_helper")], [True, False, True]
        )
        self.assertEqual(len(self.of_type("plan_lemmas")[0]["proven"]), 2)

    def test_proof_planning_uses_shared_call_limit(self):
        (self.cwd / "proof-replies.json").write_text(
            json.dumps(["lemma goal : 2 = 2 := by sorry"])
        )
        response = self.cli(
            "call",
            "prove_theorem",
            json.dumps(
                {
                    "statement": "theorem claimUNRESOLVED : True",
                    "max_model_calls": 1,
                    "use_model": True,
                }
            ),
            "--model",
            "sample",
            "--offline",
            env={**self.env, "PROVER_LEMMA_PLAN": "1"},
        )
        result = json.loads(response.stdout)["result"]
        self.assertEqual(result["model_calls"], 1)
        self.assertEqual(result["tokens"], 10)
        self.assertEqual(result["budget_stop"], "max_model_calls")
        self.assertFalse(result["proved"])

    def setup_lemmas(self):
        src = self.cwd / "lean/.lake/packages/mathlib/Mathlib"
        src.mkdir(parents=True)
        file = src / "Example.lean"
        file.write_text(
            "theorem prime_example (p : ℕ) (h : Nat.Prime p) :\n"
            "  Nat.Prime p := by exact h\n"
            "lemma unrelated : True := by trivial\n"
            "  lemma nested : True := by trivial\n"
        )
        return file

    def test_proof_retrieval_from_source_and_corpus(self):
        path = self.setup_lemmas()
        corpus = self.cwd / "corpus/lean_proved.jsonl"
        corpus.parent.mkdir()
        target = "theorem probePrime (p : ℕ) : Nat.Prime p"
        entries = [
            {
                "id": "similar",
                "statement": "lemma examplePrime (p : ℕ) (h : Nat.Prime p) : Nat.Prime p",
                "tactic": "exact h",
            },
            {"id": "self", "statement": target, "tactic": "never use this"},
        ]
        corpus.write_text("".join(json.dumps(r) + "\n" for r in entries))
        env = {**self.env, "PROVER_RETRIEVE": "1", "PROVER_CORPUS_GROW": "0"}
        self.scripted(["trivial"], theorem=target, env=env)
        (event,) = self.of_type("retrieve")
        self.assertEqual(event["method"], "keyword")
        self.assertEqual(event["corpus"], 1)
        self.assertEqual(set(event["lemmas"]), {"similar", "prime_example"})
        prompt = self.prompts[0][-1]["content"]
        self.assertIn("Worked examples", prompt)
        self.assertIn("exact h", prompt)
        self.assertNotIn("never use this", prompt)
        index = self.cwd / "lean/tmp/lemma_index.json"
        data = json.loads(index.read_text())
        self.assertEqual([r["name"] for r in data[:-1]], ["prime_example", "unrelated"])
        self.assertEqual(
            data[-1]["_meta"], {"count": 1, "bytes": path.stat().st_size, "version": 2}
        )
        self.assertEqual(index.stat().st_mode & 0o777, 0o600)
        path.write_text("theorem newPrime (p : ℕ) : Nat.Prime p := by trivial\n")
        self.scripted(["trivial"], theorem=target, env=env)
        self.assertIn("newPrime", self.of_type("retrieve")[0]["lemmas"])
        self.assertNotIn("prime_example", self.prompts[0][-1]["content"])
        self.assertEqual(len(corpus.read_text().splitlines()), 2)

    def test_mathlib_shared_cache_and_ranking(self):
        root = self.cwd / "lean"
        folder = root / ".lake/packages/mathlib/Mathlib"
        (folder / "Group").mkdir(parents=True)
        a, b = folder / "Group/One.lean", folder / "Group.lean"
        a.write_text("theorem\tfoo₂ : Nat.Prime 2 := by decide\n")
        b.write_text("lemma bar : Nat.Prime 2 := by decide\n")
        cache = root / "tmp/lemma_index.json"
        cache.parent.mkdir(exist_ok=True)
        meta = {"count": 2, "bytes": a.stat().st_size + b.stat().st_size, "version": 2}
        old = '{"name":"previous","signature":"lemma previous : Nat.Prime 2"}'
        footer = json.dumps({"_meta": meta}, separators=(",", ":"))
        cache.write_text(f"[{old},\n{footer}]\n")
        statement = "theorem claim : Nat.Prime 2"
        env = {**self.env, "PROVER_RETRIEVE": "1", "PROVER_CORPUS_GROW": "0"}
        self.scripted(["trivial"], theorem=statement, env=env)
        entries = json.loads(cache.read_text())
        self.assertEqual(entries[-1], {"_meta": meta})
        self.assertEqual([r["file"] for r in entries[:-1]], [str(a), str(b)])
        self.assertEqual([r["name"] for r in entries[:-1]], ["foo", "bar"])
        self.assertEqual(self.of_type("retrieve")[0]["lemmas"], ["foo", "bar"])
        self.assertIn("- foo₂ : theorem\tfoo₂", self.prompts[0][-1]["content"])

        # A valid Python-written index should be read directly, without rebuilding.
        cache.write_text(json.dumps(entries))
        original = cache.read_bytes()
        self.scripted(["trivial"], theorem=statement, env=env)
        self.assertEqual(cache.read_bytes(), original)
        self.assertEqual(self.of_type("retrieve")[0]["lemmas"], ["foo", "bar"])

        # A damaged body can still have an intact count and byte stamp.
        cache.write_text(f"[not-json, {footer}]")
        self.scripted(["trivial"], theorem=statement, env=env)
        self.assertEqual(json.loads(cache.read_bytes()), entries)
        self.assertEqual(self.of_type("retrieve")[0]["lemmas"], ["foo", "bar"])

    def test_proof_embeddings_and_fallback(self):
        self.setup_lemmas()
        env = {
            **self.env,
            "PROVER_EMBED": "1",
            "PROVER_EMBED_MODEL": "embed-local",
            "PROVER_CORPUS_GROW": "0",
        }
        target = "theorem target (p : ℕ) : Nat.Prime p"
        log = self.cwd / "embed-log.jsonl"
        self.scripted(["trivial"], theorem=target, env=env)
        events = self.of_type("retrieve")
        self.assertEqual(events[0]["method"], "embedding")
        self.assertEqual(events[0]["lemmas"], ["prime_example"])
        self.assertEqual(len(log.read_text().splitlines()), 2)
        cache = self.cwd / "lean/tmp/lemma_embeddings.json"
        data = json.loads(cache.read_text())
        key = "\n".join(["2", "embed-local", *(r["signature"] for r in data["items"])])
        self.assertEqual(data["key"], hashlib.sha256(key.encode()).hexdigest())
        self.assertEqual(data["items"][0]["vec"], [1, 0])
        self.scripted(["trivial"], theorem=target, env=env)
        self.assertEqual(len(log.read_text().splitlines()), 3)
        self.scripted(
            ["trivial"], theorem=target, env={**env, "PROVER_EMBED_MODEL": "embed-next"}
        )
        self.assertEqual(len(log.read_text().splitlines()), 5)
        (self.cwd / "malformed-vectors").touch()
        self.scripted(["trivial"], theorem=target, env=env)
        self.assertEqual(self.of_type("retrieve")[0]["method"], "keyword")
        self.assertEqual(len(log.read_text().splitlines()), 6)

    def test_proof_holdout_and_budget(self):
        self.setup_lemmas()
        cmd = (
            "project",
            "tasks.json",
            "--max-model-calls",
            "1",
            "--max-steps",
            "1",
            "--offline",
            "--model",
            "sample",
        )
        env = {
            **self.env,
            "PROVER_EMBED": "1",
            "PROVER_EMBED_MODEL": "embed-fixture",
            "PROVER_CORPUS_GROW": "1",
        }
        for split in ["evaluation", ""]:
            row = {
                "id": "sample",
                "statement": "theorem claimUNRESOLVED (n : ℕ) : Nat.Prime n",
            }
            if split:
                row["split"] = split
            (self.cwd / "tasks.json").write_text(json.dumps([row]))
            (self.cwd / "proof-replies.json").write_text('["trivial"]')
            result = json.loads(
                self.cli(*cmd, "--out", f"out-{split}.json", env=env).stdout
            )
            self.assertEqual(result["model_calls"], 1)
            prompt = json.loads(
                (self.cwd / "proof-prompts.jsonl").read_text().splitlines()[-1]
            )[-1]["content"]
            self.assertEqual("prime_example" in prompt, not split)
            self.assertFalse((self.cwd / "embed-log.jsonl").exists())
            self.assertFalse((self.cwd / "corpus").exists())

    def test_proof_growth_concurrent_and_opt_out(self):
        corpus = self.cwd / "corpus/lean_proved.jsonl"

        def prove(i):
            exe = os.environ.get(
                "PROVER_BINARY", Path(__file__).resolve().parents[1] / "target/prover"
            )
            return subprocess.run(
                [exe, "ask", f"theorem fresh{i} : True", "--no-model", "--offline"],
                cwd=self.cwd,
                timeout=20,
                text=True,
                capture_output=True,
                check=True,
                env={**self.env, "PROVER_CORPUS_GROW": "1"},
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(len(list(pool.map(prove, [1, 2, 1, 3]))), 4)
        self.assertFalse(list(self.cwd.rglob("run-*")))
        rows = list(map(json.loads, corpus.read_text().splitlines()))
        self.assertEqual(len(rows), 3)
        for entry in rows:
            statement = entry["statement"]
            key = hashlib.sha1(statement.encode()).hexdigest()[:8]
            self.assertEqual(entry["id"], statement.split()[1] + "_" + key)
            self.assertEqual(entry["tactic"], "simp")
            self.assertEqual(entry["difficulty"], "auto")
        before = corpus.read_bytes()
        self.cli("ask", "theorem noRecord : True", "--no-model", "--no-record")
        self.cli(
            "ask",
            "theorem disabled : True",
            "--no-model",
            env={**self.env, "PROVER_CORPUS_GROW": "0"},
        )
        self.cli("ask", "theorem skipUNRESOLVED : True", "--no-model", code=1)
        self.assertEqual(corpus.read_bytes(), before)

"""Process-level proof and repair protocol tests, using controlled replies."""

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path


class ProofChecks:
    def test_proof_compiled_helper_cache(self):
        root = self.cwd / "lean"
        cache = root / ".lake/prover"
        trace = root / "trace-compiler"
        trace.touch()
        helper_trace = root / "trace-helper"
        helper_trace.touch()
        source = self.cwd / "agent/leantools/ProverTool.lean"
        source.parent.mkdir(parents=True)
        source.write_text("import Lean\n")
        env = {**self.env, "PROVER_ROOT": str(self.cwd)}
        command = ["ask", "theorem t : True", "--offline", "--no-model", "--no-record"]

        def check(count, *, cached=True):
            helper_trace.write_text("")
            run = self.cli(*command, env=env)
            self.assertTrue(json.loads(run.stdout)["proved"])
            self.assertEqual(len(trace.read_text().splitlines()), count)
            helpers = list(map(json.loads, helper_trace.read_text().splitlines()))
            self.assertEqual(
                {x["entry"] for x in helpers},
                {"Run.lean" if cached else "ProverTool.lean"},
            )

        check(1)
        check(1)
        (folder,) = cache.glob("blood-helper-*")
        (folder / "Run.lean").write_text("out of date")
        check(1)
        (folder / "ProverTool.olean").write_text("damaged")
        check(2)
        # A byte change invalidates the cache even if the parsed pin is still supported.
        (root / "lean-toolchain").write_text("leanprover/lean4:v4.33.0\r\n")
        check(3)
        source.write_text("import Lean\n-- new helper\n")
        check(4)
        env["PROVER_LEAN_CACHE"] = "0"
        check(4, cached=False)
        env.pop("PROVER_LEAN_CACHE")
        source.write_text("import Lean\n-- another helper\n")
        (root / "fail-compiler").touch()
        failed = self.cli(*command, env=env, code=2)
        self.assertIn("build interrupted", failed.stdout + failed.stderr)
        self.assertEqual(len(list(cache.glob("*/ProverTool.olean"))), 3)
        (root / "fail-compiler").unlink()
        check(6)

    def http_fixture(self, replies, *, code):
        path = self.cwd / "http-fixture.json"
        path.write_text(json.dumps(replies))
        result = self.cli(
            "ask",
            "theorem tUNRESOLVED : True",
            "--no-record",
            "--model",
            "test",
            "--offline",
            "--max-steps",
            "1",
            code=code,
        )
        self.assertNotIn("never-show-this", result.stdout + result.stderr)
        return json.loads(result.stdout), json.loads(path.read_text())

    def test_proof_transient_errors_retry_and_recover(self):
        for first in [{"status": 503}, {"status": 429}, {"status": 0, "exit": 7}]:
            with self.subTest(first=first):
                answer, rest = self.http_fixture([first, {"status": 200}], code=0)
                self.assertFalse(rest)
                self.assertTrue(answer["proved"])
                self.assertEqual(answer["model_calls"], 1)
                self.assertEqual(answer["tokens"], 10)
                self.assertFalse((self.cwd / ".prover/logs/agent-calls.jsonl").exists())

    def test_proof_diagnostic_record(self):
        (self.cwd / "http-fixture.json").write_text('[{"status":401}]')
        result = self.cli(
            "ask",
            "theorem tUNRESOLVED : True",
            "--offline",
            "--model",
            "test",
            "--max-steps",
            "1",
            code=2,
        )
        answer = json.loads(result.stdout)
        self.assertFalse(answer["proved"])
        path = self.cwd / ".prover/logs/agent-calls.jsonl"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        entry = json.loads(path.read_text())
        self.assertEqual(entry["kind"], "llm_error")
        self.assertEqual(entry["phase"], "step-1")
        self.assertEqual(entry["model"], "test")
        self.assertEqual(entry["problem_id"], "proof")
        self.assertEqual(entry["session_id"], Path(answer["session"]).stem)
        self.assertRegex(entry["run_id"], "^[a-f0-9]{32}$")
        self.assertIsNotNone(datetime.fromisoformat(entry["timestamp"]).utcoffset())
        self.assertEqual(Path(entry["cwd"]), self.cwd / "lean")
        self.assertEqual(entry["error"]["status_code"], 401)
        for value in [
            "fixture-key",
            "never-show-this",
            "tUNRESOLVED",
            "OPENAI_API_KEY",
        ]:
            self.assertNotIn(value, path.read_text())

    def test_proof_diagnostic_concurrent_append(self):
        log = self.cwd / "shared log λ" / "agent-calls.jsonl"
        log.parent.mkdir()
        log.write_text('{"earlier":true}')
        log.chmod(0o600)

        def failure(status):
            case = type(self)()
            case.setUp()
            try:
                case.env["PROVER_LOGS_DIR"] = str(log.parent)
                answer, rest = case.http_fixture([{"status": status}], code=2)
                self.assertIn(f"HTTP {status}", answer["error"])
                self.assertFalse(rest)
                self.assertFalse((case.cwd / ".prover/sessions").exists())
            finally:
                case.doCleanups()

        statuses = [400, 401, 403, 404]
        with ThreadPoolExecutor(max_workers=len(statuses)) as workers:
            list(workers.map(failure, statuses))
        first, *entries = map(json.loads, log.read_text().splitlines())
        self.assertEqual(first, {"earlier": True})
        self.assertCountEqual([e["error"]["status_code"] for e in entries], statuses)
        self.assertEqual(len({e["run_id"] for e in entries}), len(statuses))
        self.assertTrue(all(e["session_id"] is None for e in entries))

    def test_proof_diagnostic_unavailable(self):
        other = self.cwd / "existing"
        other.write_text("unchanged")
        root = self.cwd / "logs"
        root.mkdir()
        (root / "agent-calls.jsonl").symlink_to(other)
        for directory in (other, root):
            self.env["PROVER_LOGS_DIR"] = str(directory)
            answer, rest = self.http_fixture([{"status": 401}], code=2)
            self.assertIn("HTTP 401", answer["error"])
            self.assertFalse(rest)
            self.assertEqual(other.read_text(), "unchanged")

    def test_proof_retry_cap(self):
        answer, rest = self.http_fixture([{"status": 502}] * 6, code=2)
        self.assertEqual(len(rest), 1)
        self.assertIn("HTTP 502", answer["error"])
        self.assertIsNone(answer["cost_usd"])
        row = json.loads((self.cwd / ".prover/logs/agent-calls.jsonl").read_text())
        self.assertEqual(row["error"]["status_code"], 502)

    def test_proof_final_errors_and_truncated_replies(self):
        partial = {
            "choices": [
                {"finish_reason": "length", "message": {"content": "by trivial"}}
            ],
            "usage": {"prompt_tokens": 18, "completion_tokens": 2},
        }
        for first, reason in [
            ({"status": 401}, "HTTP 401"),
            (
                {"status": 429, "reply": {"error": {"type": "insufficient_quota"}}},
                "HTTP 429",
            ),
            ({"status": 0, "exit": 28}, "timed out"),
            ({"status": 200, "reply": partial}, "truncated"),
            ({"status": 200, "reply": "{never-show-this"}, "invalid JSON"),
        ]:
            with self.subTest(reason=reason):
                answer, rest = self.http_fixture([first, {"status": 200}], code=2)
                self.assertEqual(rest, [{"status": 200}])
                self.assertFalse(answer["proved"])
                self.assertIn(reason, answer["error"])
                if reason == "truncated":
                    self.assertEqual(answer["tokens"], 20)

    def test_proof_constrained_jobs_do_not_retry(self):
        path = self.cwd / "http-fixture.json"
        path.write_text('[{"status":429},{"status":200}]')
        tasks = self.cwd / "tasks.json"
        tasks.write_text('[{"id":"t","statement":"theorem tUNRESOLVED : True"}]')
        self.cli(
            "project",
            tasks,
            "--model",
            "sample",
            "--offline",
            "--max-model-calls",
            "1",
            "--max-steps",
            "1",
            code=1,
        )
        self.assertEqual(json.loads(path.read_text()), [{"status": 200}])

    def scripted(self, replies, *args, theorem="theorem t : True", code=0, env=None):
        (self.cwd / "proof-replies.json").write_text(json.dumps(replies))
        prompts = self.cwd / "proof-prompts.jsonl"
        prompts.unlink(missing_ok=True)
        result = self.cli(
            "prove",
            theorem,
            "--offline",
            "--no-hammers",
            "--model",
            "fixture",
            "--max-steps",
            str(len(replies)),
            "--output",
            "json",
            *args,
            code=code,
            env=env,
        )
        self.assertEqual(result.stderr, "")
        self.assertEqual(json.loads((self.cwd / "proof-replies.json").read_text()), [])
        self.events = [json.loads(line) for line in result.stdout.splitlines()]
        self.prompts = [json.loads(line) for line in prompts.read_text().splitlines()]
        return self.events[-1]

    def of_type(self, kind):
        return [e for e in self.events if e["event"] == kind]

    def test_proof_sketch(self):
        draft = "have h : True := by sorry\nexact h"
        reply = (
            "<think>example</think>\n```LEAN4\ntheorem other : False := by\n  "
            + draft.replace("\n", "\n  ")
            + "\n```"
        )
        result = self.scripted([reply])
        self.assertTrue(result["proved"])
        self.assertIn(
            "theorem t : True := by\n  have h : True := by simp\n  exact h",
            result["proof"],
        )
        self.assertNotIn("other", result["proof"])
        self.assertNotIn("sorry", result["proof"])
        self.assertEqual(self.of_type("sketch")[0]["closed"], 1)
        self.assertEqual(self.of_type("sketch")[0]["total"], 1)
        self.assertEqual(self.of_type("llm_response")[0]["body"], draft)
        self.assertEqual(self.of_type("llm_response")[0]["tokens"], 10)
        self.assertEqual(self.of_type("build")[-1]["ok"], True)

    def test_proof_open_sketch(self):
        draft = "have h : True := by sorry\nexact h"
        result = self.scripted([draft], theorem="theorem tUNRESOLVED : True", code=1)
        self.assertFalse(result["proved"])
        self.assertIsNone(result["proof"])
        self.assertIn("Step 1 remains open", result["open_goals"])
        self.assertIn("have h : True := by sorry", result["best_attempt"])
        self.assertFalse(self.of_type("attempt")[0]["ok"])
        self.assertEqual(self.of_type("sketch")[0]["closed"], 0)

    def test_proof_history_and_duplicates(self):
        result = self.scripted(
            ["intro", "intro", "constructor", "unknown_tactic"], code=1
        )
        self.assertEqual(result["model_calls"], 4)
        self.assertEqual(result["tokens"], 40)
        self.assertEqual([e["step"] for e in self.of_type("attempt")], [1, 3, 4])
        self.assertTrue(self.of_type("rejected")[0]["duplicate"])
        self.assertIn("constructor", result["best_attempt"])
        self.assertEqual(result["open_goals"], "⊢ True")
        self.assertIn("already been tried", self.prompts[2][-1]["content"])
        self.assertEqual(
            [m["role"] for m in self.prompts[1]],
            ["system", "user", "assistant", "user"],
        )
        self.assertEqual(self.prompts[1][2]["content"], "intro")
        self.assertEqual(sum(e["tokens"] for e in self.of_type("llm_response")), 40)
        usage = self.cli("usage", "all").stdout
        self.assertIn("4 model calls, 40 tokens", usage)

    def test_proof_adaptive_steps(self):
        (self.cwd / "proof-replies.json").write_text(
            json.dumps(["intro", "constructor", "by trivial"])
        )
        result = self.cli(
            "prove",
            "theorem t : True",
            "--offline",
            "--no-hammers",
            "--model",
            "fixture",
            "--adaptive",
            "--max-steps",
            "2",
            "--output",
            "json",
        )
        events = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(
            [
                (e["from_steps"], e["to_steps"])
                for e in events
                if e["event"] == "extend"
            ],
            [(2, 3)],
        )
        self.assertTrue(events[-1]["proved"])
        self.assertEqual(events[-1]["model_calls"], 3)

    def test_proof_replan_and_compact(self):
        result = self.scripted(
            ["badA", "badB", "badC", "badD", "trivial"],
            env={**self.env, "PROVER_CONTEXT_WINDOW": "200"},
        )
        self.assertTrue(result["proved"])
        self.assertEqual(len(self.of_type("replan")), 1)
        self.assertIn("different idea", self.prompts[-1][-1]["content"])
        self.assertTrue(self.of_type("compaction"))
        self.assertIn("Already attempted", self.prompts[-1][-1]["content"])

    def test_proof_profile_context_window(self):
        config = self.cwd / ".prover"
        config.mkdir(exist_ok=True)
        (config / "models.json").write_text(
            '{"profiles":[{"name":"fixture","provider":"openai","context_window":50}]}'
        )
        self.scripted(["unknown_tactic", "trivial"])
        self.assertTrue(self.of_type("compaction"))
        self.scripted(
            ["unknown_tactic", "trivial"],
            env={**self.env, "PROVER_CONTEXT_WINDOW": "100000"},
        )
        self.assertFalse(self.of_type("compaction"))

    def test_proof_failed_audit_is_feedback(self):
        result = self.scripted(
            ["trivial", "simp"], theorem="theorem tREJECT_KERNEL : True", code=1
        )
        self.assertFalse(result["proved"])
        self.assertIsNone(result["proof"])
        self.assertIn("kernel replay failed", self.prompts[1][-1]["content"])
        self.assertEqual([e["ok"] for e in self.of_type("attempt")], [False, False])

    def test_proof_rejects_invalid_body(self):
        result = self.scripted(["admit", "sorry", "by native_decide", "trivial"])
        self.assertTrue(result["proved"])
        self.assertEqual(len(self.of_type("rejected")), 3)
        self.assertEqual([e["step"] for e in self.of_type("attempt")], [4])
        result = self.scripted(
            ["have h : True := by sorry\nexact h"],
            env={**self.env, "PROVER_AUTOMATION": "0"},
            code=1,
        )
        self.assertFalse(result["proved"])
        self.assertFalse(self.of_type("sketch"))
        self.assertEqual(len(self.of_type("rejected")), 1)

    def test_proof_session_fingerprints(self):
        root = (self.cwd / "lean").resolve()
        (root / "lakefile.toml").write_bytes(b'name = "demo"\n')
        (root / "lean-toolchain").write_text("leanprover/lean4:v4.33.0\n")
        stmt = "theorem t : True"
        self.scripted(["trivial"], theorem=stmt)
        start = self.events[0]
        self.assertEqual(
            start["statement_sha256"], hashlib.sha256(stmt.encode()).hexdigest()
        )
        for name, initial, filename in [
            ("project", str(root), "lakefile.toml"),
            ("toolchain", "", "lean-toolchain"),
        ]:
            h = hashlib.sha256(initial.encode())
            h.update(
                filename.encode()
                + hashlib.sha256((root / filename).read_bytes()).digest()
            )
            self.assertEqual(start[name + "_sha256"], h.hexdigest())
        transcript = next((self.cwd / ".prover/sessions").glob("*.jsonl"))
        self.assertNotIn(str(root), Path(transcript).read_text())

    def test_proof_search_settings(self):
        result = self.cli(
            "ask",
            "theorem t : True",
            "--no-model",
            "--offline",
            env={
                **self.env,
                "PROVER_SEARCH": "1",
                "PROVER_SEARCH_DEPTH": "bad,4,5",
                "PROVER_SEARCH_BUDGET": "40",
            },
        )
        proof = json.loads(result.stdout)["proof"]
        self.assertIn("prover_search.budget 40", proof)
        self.assertIn("prover_search 4", proof)
        result = self.cli(
            "ask",
            "theorem t : True",
            "--no-model",
            "--offline",
            env={**self.env, "PROVER_AUTOMATION": "0"},
        )
        self.assertIn("prover_finish", json.loads(result.stdout)["proof"])

    def test_proof_selects_premises(self):
        root = self.cwd / "lean"
        (root / "trace-helper").touch()
        (root / "Demo").mkdir()
        (root / "Demo/Suggest.lean").write_text(
            "open Nat\ntheorem plus_zero (x : Nat) : x + 0 = x := by simp\n"
        )
        result = self.cli(
            "ask",
            "theorem probePremises (x : Nat) : x + 0 = x",
            "--offline",
            "--no-model",
        )
        proof = json.loads(result.stdout)["proof"]
        self.assertIn("exact Nat.add_zero x", proof)
        records = [
            json.loads(x) for x in (root / "trace-helper").read_text().splitlines()
        ]
        requests = [x["request"] for x in records if x["mode"] == "--serve"]
        self.assertEqual(
            [r["command"] for r in requests],
            ["scan", "names", "names", "signatures", "scan"],
        )
        self.assertNotIn("exact?", requests[0]["tactics"])
        self.assertIn("Demo", requests[0]["own"])
        self.assertEqual(requests[-1]["search"], 30)
        self.assertIn("Nat.add_zero", requests[-1]["premises"][0][1])
        self.assertIn("Demo.earlier", requests[-1]["premises"][0][1])
        self.assertNotIn("Demo.later", requests[-1]["premises"][0][1])
        self.assertEqual(requests[-1]["related"][0][1][0][1][0], ["Nat"])

    def test_proof_split_and_unfold(self):
        result = self.cli(
            "ask", "theorem probeSplit : True ∧ True", "--no-model", "--offline"
        )
        proof = json.loads(result.stdout)["proof"]
        self.assertIn("refine ⟨?_, ?_⟩\n  · simp\n  · simp", proof)
        self.assertNotIn("sorry", proof)
        result = self.cli(
            "ask", "theorem probeUnfold : True", "--no-model", "--offline"
        )
        self.assertIn("simp only [Demo.f] at *", json.loads(result.stdout)["proof"])

    def test_proof_lemma_correction(self):
        result = self.scripted(["exact Nat.add_zerro", "trivial"])
        self.assertTrue(result["proved"])
        last = self.prompts[1][-1]["content"]
        self.assertIn("Similar declarations in scope", last)
        self.assertIn("theorem Nat.add_zero", last)

    def test_proof_lemma_tool(self):
        data = self.call("find_lemmas", {"query": "Nat.add_zero", "limit": 2})["result"]
        self.assertTrue(data["exists"])
        self.assertIn("theorem Nat.add_zero", data["lemmas"][0])
        self.assertEqual(data["provenance"][0]["module"], "Nat")
        self.assertEqual(data["provenance"][0]["first_line"], 12)
        self.assertEqual(data["provenance"][0]["last_line"], 18)

    def test_proof_gap_limits(self):
        original = (
            "-- the first and last goals stay open\n"
            "theorem before : True := by sorry\n"
            "theorem probePremises (x : Nat) : x + 0 = x := by sorry\n"
            "theorem after : True := by sorry\n"
        )
        self.file.write_text(original)
        trace = self.cwd / "trace-helper"
        trace.touch()
        result = self.cli("fill", f"{self.file}:3", "--dry-run", "--json", "--no-model")
        patch = json.loads(result.stdout)
        self.assertFalse(patch["whole_file_verified"])
        self.assertTrue(patch["ok"] and patch["check"]["ok"])
        self.assertEqual(
            patch["text"],
            original.replace("x := by sorry", "x := by exact Nat.add_zero x"),
        )
        self.assertEqual(self.file.read_text(), original)
        self.assertEqual(len(patch["gaps"]), 1)
        requests = [
            json.loads(line)["request"] for line in trace.read_text().splitlines()
        ]
        deep = [r for r in requests if "scripts" in r]
        self.assertEqual(len(deep), 1)
        self.assertEqual(deep[0]["scripts"][0][0], 1)
        start = original.encode().index(
            b"sorry", original.encode().index(b"probePremises")
        )
        self.assertEqual(deep[0]["within"], [[start, start + 5]])

    def test_proof_branch_rechecks_selected_turn(self):
        self.scripted(
            ["intro", "trivial"], theorem="theorem probeStrictStatement : True"
        )
        root = self.cwd / ".prover/sessions"
        (saved,) = [p for p in root.glob("*.jsonl") if p.name != "index.jsonl"]
        before = saved.read_bytes()
        (self.cwd / "lean/lean-toolchain").write_text("leanprover/lean4:v4.33.0\r\n")
        (self.cwd / "lean/lakefile.toml").write_text('name = "changed"\n')
        result = self.cli(
            "tui",
            "--offline",
            "--no-model",
            data=f"/branch {saved.stem} 1\n/export earlier.jsonl\n/branch {saved.stem} 2\n/export later.jsonl\n/quit\n",
        )
        self.assertIn("Changed since this session: project, toolchain", result.stdout)
        self.assertNotIn("Error:", result.stdout)
        for name, script, turns, solved in [
            ("earlier", "intro", 1, False),
            ("later", "trivial", 2, True),
        ]:
            events = list(
                map(json.loads, (self.cwd / f"{name}.jsonl").read_text().splitlines())
            )
            self.assertEqual(events[1]["event"], "resume_warning")
            self.assertEqual(events[1]["changed"], ["project", "toolchain"])
            self.assertEqual(events[2]["event"], "resume")
            self.assertEqual(events[2]["session_id"], saved.stem)
            self.assertEqual(events[2]["seed_turns"], turns)
            self.assertEqual(events[2]["branch_at"], turns)
            (check,) = [e for e in events if e["event"] == "attempt"]
            self.assertEqual(check["step"], 0)
            self.assertEqual(check["tactic"], script)
            self.assertEqual(events[-1]["proved"], solved)
            self.assertEqual(events[-1]["model_calls"], 0)
        self.assertEqual(saved.read_bytes(), before)

    def test_proof_resume_python_history(self):
        root = self.cwd / ".prover/sessions"
        root.mkdir(parents=True)
        records = [
            {"event": "start", "problem_id": "test", "statement": "theorem t : True"},
            {"event": "build", "report": "old diagnostic", "ok": False},
            {"event": "goals", "goals": "old goal"},
            {"event": "llm_response", "body": "by intro"},
            {"event": "build", "report": "later diagnostic", "ok": False},
            {"event": "llm_response", "body": "by decide"},
        ]
        (root / "prior.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in records)
        )
        (self.cwd / "proof-replies.json").write_text(json.dumps(["trivial"]))
        result = self.cli(
            "tui",
            "--offline",
            "--model",
            "fixture",
            "--max-steps",
            "1",
            data="/resume prior\n/fork 1\n/export forked.jsonl\n/quit\n",
            env={**self.env, "PROVER_BRANCH_SUMMARY": "0"},
        )
        self.assertNotIn("Error:", result.stdout)
        self.assertIn("verified", result.stdout)
        self.assertNotIn("Changed since", result.stdout)
        messages = json.loads((self.cwd / "proof-prompts.jsonl").read_text())
        self.assertEqual(
            [m["role"] for m in messages], ["system", "user", "assistant", "user"]
        )
        self.assertIn("old diagnostic", messages[1]["content"])
        self.assertIn("old goal", messages[1]["content"])
        self.assertEqual(messages[2]["content"], "intro")
        self.assertIn("Previous attempt:\nintro", messages[-1]["content"])
        self.assertNotIn("later diagnostic", json.dumps(messages))
        events = list(
            map(json.loads, (self.cwd / "forked.jsonl").read_text().splitlines())
        )
        self.assertEqual(events[-1]["model_calls"], 1)
        self.assertTrue(events[-1]["proved"])

    def test_proof_branch_summary_and_fallback(self):
        folder = self.cwd / ".prover/sessions"
        folder.mkdir(parents=True)
        records = [
            {"event": "start", "problem_id": "test", "statement": "theorem t : True"},
            {"event": "build", "report": "first failure"},
            {"event": "llm_response", "body": "intro"},
            {"event": "build", "report": "later diagnostic"},
            {"event": "goals", "goals": "later goal"},
            {"event": "llm_response", "body": "exact False"},
        ]
        original = "".join(json.dumps(e) + "\n" for e in records)
        (folder / "prior.jsonl").write_text(original)
        prompts = self.cwd / "proof-prompts.jsonl"
        for i, summary in enumerate(["Avoid the previous introduction.", ""]):
            with self.subTest(summary=summary):
                prompts.unlink(missing_ok=True)
                (self.cwd / "proof-replies.json").write_text(
                    json.dumps([summary, "trivial"])
                )
                result = self.cli(
                    "tui",
                    "--offline",
                    "--model",
                    "fixture",
                    "--max-steps",
                    "1",
                    data=f"/branch prior 1\n/export branched-{i}.jsonl\n/quit\n",
                )
                self.assertNotIn("Error:", result.stdout)
                self.assertIn("verified", result.stdout)
                planning, active = map(json.loads, prompts.read_text().splitlines())
                self.assertIn("Summarize a recorded Lean", planning[0]["content"])
                self.assertIn("later diagnostic", planning[-1]["content"])
                self.assertIn("later goal", planning[-1]["content"])
                self.assertNotIn("later diagnostic", json.dumps(active))
                self.assertEqual(active[-2]["content"], "intro")
                if summary:
                    self.assertIn(summary, active[-1]["content"])
                else:
                    self.assertNotIn("Summary of the previous", active[-1]["content"])
                events = list(
                    map(
                        json.loads,
                        (self.cwd / f"branched-{i}.jsonl").read_text().splitlines(),
                    )
                )
                (event,) = [e for e in events if e["event"] == "branch_summary"]
                self.assertEqual(event["available"], bool(summary))
                self.assertEqual(events[-1]["model_calls"], 2)
                self.assertTrue(events[-1]["proved"])
                self.assertEqual((folder / "prior.jsonl").read_text(), original)

    def test_proof_lemma_goals_and_cache(self):
        lean = self.cwd / "lean"
        trace = lean / "trace-helper"
        trace.touch()
        folder = lean / ".lake/prover"
        args = {"query": "x : Nat\n⊢ x + 0 = x", "limit": 2}

        def lookup(expected_miss):
            trace.write_text("")
            result = self.call("find_lemmas", args)["result"]
            self.assertFalse(result["exists"])
            self.assertIn("Nat.add_zero", [h["name"] for h in result["provenance"]])
            events = list(map(json.loads, trace.read_text().splitlines()))
            self.assertEqual(len({e["pid"] for e in events}), 1)
            commands = [e["request"]["command"] for e in events]
            self.assertEqual(
                commands, ["names"] * (1 + expected_miss) + ["scan", "signatures"]
            )
            self.assertEqual(events[-2]["request"]["name"], "LemmaQuery.lean")
            return result

        first = lookup(True)
        (listing,) = folder.glob("blood-names-*.tsv")
        self.assertEqual(listing.stat().st_mode & 0o777, 0o600)
        self.assertEqual(first, lookup(False))
        listing.write_text("incomplete")
        self.assertEqual(first, lookup(True))
        self.assertEqual(first, lookup(False))
        compiled = lean / ".lake/build/lib/lean/Demo/Suggest.olean"
        compiled.parent.mkdir(parents=True)
        compiled.write_text("revision")
        self.assertEqual(first, lookup(True))
        self.assertEqual(first, lookup(False))
        (lean / "lean-toolchain").write_text("local")
        self.assertEqual(first, lookup(True))

    def test_proof_lemma_imports_are_local_and_unverified(self):
        self.file.write_text("import Mathlib.Extra\n")
        query = {"query": "Mathlib.exampleHint", "path": self.file.name}
        self.assertTrue(self.call("find_lemmas", query)["result"]["exists"])
        self.file.write_text("import Nat\n")
        result = self.call("find_lemmas", query)["result"]
        self.assertFalse(result["exists"])
        self.assertEqual(result["suggested_imports"], ["Mathlib.Extra"])
        self.assertFalse(result["imports_verified"])
        query["query"] = "Other.exampleHint"
        result = self.call("find_lemmas", query)["result"]
        self.assertEqual(result["suggested_imports"], [])

    def test_proof_events_arrive_before_model_reply(self):
        import os
        import select
        import subprocess
        import time

        exe = os.environ.get(
            "PROVER_BINARY", Path(__file__).resolve().parents[1] / "target/prover"
        )
        hold = self.cwd / "pause-reply"
        hold.touch()
        seen = bytearray()
        with subprocess.Popen(
            [
                exe,
                "prove",
                "theorem t : True",
                "--offline",
                "--no-hammers",
                "--model",
                "fixture",
                "--max-steps",
                "1",
                "--output",
                "json",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=self.cwd,
            env=self.env,
        ) as proc:
            try:
                deadline = time.monotonic() + 6
                while b'"llm_request"' not in seen:
                    timeout = max(deadline - time.monotonic(), 0)
                    self.assertTrue(
                        select.select([proc.stdout], [], [], timeout)[0], seen
                    )
                    chunk = os.read(proc.stdout.fileno(), 65536)
                    self.assertTrue(chunk, seen)
                    seen.extend(chunk)
                self.assertIsNone(proc.poll())
                (session,) = [
                    x
                    for x in (self.cwd / ".prover/sessions").glob("*.jsonl")
                    if x.name != "index.jsonl"
                ]
                self.assertEqual(session.read_bytes(), bytes(seen))
            finally:
                hold.unlink(missing_ok=True)
                out, err = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(err, b"")
        self.assertEqual(bytes(seen) + out, session.read_bytes())
        events = list(map(json.loads, session.read_text().splitlines()))
        self.assertEqual(events[0]["session_id"], session.stem)
        self.assertEqual(events[-1]["session_id"], session.stem)
        self.assertEqual(events[-1]["session"], str(session))
        self.assertTrue(all(e["t"] > 1_000_000_000 for e in events))
        self.assertEqual(events[-1]["total_tokens"], 10)
        self.assertEqual(
            events[-1]["provider"],
            {
                "kind": "openai_compatible",
                "origin": "http://127.0.0.1:20001",
                "name": "openai",
            },
        )

    def test_proof_difficulty_routing(self):
        (self.cwd / "trace-tiers").touch()
        rows = [
            {"id": f"ex{i}", "statement": f"theorem demo{i} : True", "difficulty": tier}
            for i, tier in enumerate(["easy", "very-hard", "normal"])
        ]
        (self.cwd / "custom.json").write_text(json.dumps(rows))
        args = (
            "bench",
            "--problems",
            "custom.json",
            "--json",
            "--offline",
            "--parallel",
            "3",
            "--no-record",
            "--no-hammers",
            "--max-steps",
            "3",
            "--model",
            "default",
        )
        env = {
            **self.env,
            "PROVER_MODEL_EASY": "good-model",
            "PROVER_TEMP_EASY": "0.2",
            "PROVER_MODEL_VERY_HARD": "bad-model",
            "PROVER_STEPS_VERY_HARD": "2",
            "PROVER_TEMP_VERY_HARD": "0.7",
            "PROVER_TEMP_NORMAL": "nan",
            "PROVER_STEPS_NORMAL": "-8",
        }
        report = self.cwd / "routing.json"
        result = json.loads(self.cli(*args, "--report", report, env=env).stdout)
        self.assertEqual(result["score"], 2)
        overrides = result["settings"]["overrides"]
        self.assertEqual(overrides["easy"]["model"], "good-model")
        self.assertEqual(overrides["very-hard"]["max_steps"], 2)
        self.assertEqual(overrides["very-hard"]["temperature"], 0.7)
        self.assertNotIn("normal", overrides)
        saved = report.read_bytes()
        for key, value in [("PROVER_MODEL_EASY", "other-model"), ("PROVER_STEPS_VERY_HARD", "5"),
                           ("PROVER_TEMP_VERY_HARD", "0.1"), ("PROVER_SEARCH", "1")]:
            result_err = self.cli(*args, "--report", report, "--start", "2", env={**env, key: value}, code=2)
            self.assertIn("settings differ", result_err.stderr)
            self.assertEqual(report.read_bytes(), saved)
        self.assertEqual(
            [row["model"] for row in result["results"]],
            ["good-model", "bad-model", "default"],
        )
        self.assertEqual([row["model_calls"] for row in result["results"]], [1, 2, 1])
        self.assertEqual(result["total_tokens"], 40)
        for name, temp in [("good-model", 0.2), ("bad-model", 0.7), ("default", None)]:
            path = self.cwd / f"{name}.jsonl"
            for req in map(json.loads, path.read_text().splitlines()):
                self.assertEqual(req.get("temperature"), temp)
            path.unlink()
        disabled = json.loads(self.cli(*args, "--no-model", env=env).stdout)
        self.assertEqual(disabled["model_calls"], 0)
        self.assertEqual(disabled["settings"]["overrides"], {})
        self.assertFalse(list(self.cwd.glob("*.jsonl")))

"""Check the native benchmark utilities with local files and controlled tools."""

import hashlib
import json
import os
import subprocess
import tomllib
from pathlib import Path


class BenchmarkChecks:
    def test_benchmark_restore_and_export(self):
        root = Path(self.env["PROVER_ROOT"]) / "benchmark"
        out = self.cwd / "problems.json"
        original = json.loads((root / out.name).read_text())
        out.write_text(
            json.dumps([{"id": "add_comm_nat", "changed": True}, *original[100:]])
        )
        self.cli("bench", "gen-problems", out)
        self.assertEqual(json.loads(out.read_text()), original)
        folder = self.cwd / "problems"
        self.cli("bench", "export-toml", out, folder, "--set", "core")
        paths = [
            Path("sets/core.toml"),
            *(Path("problems") / (r["id"] + ".toml") for r in original),
        ]
        for path in paths:
            self.assertEqual(
                tomllib.loads((root / path).read_text()),
                tomllib.loads((self.cwd / path).read_text()),
                path,
            )
        report = json.loads(
            self.cli(
                "bench",
                "--set",
                "core",
                "--problems",
                out,
                "--no-record",
                "--no-model",
                "--offline",
                "--limit",
                "1",
                "--json",
            ).stdout
        )
        self.assertEqual(report["results"][0]["id"], original[0]["id"])

    def test_benchmark_export_safety_and_multiline(self):
        filename = self.cwd / "source.json"
        dest = self.cwd / "new"
        row = {
            "id": "valid",
            "difficulty": "easy",
            "statement": 'def str := "a\\nb"\n-- triple """ quote"',
            "tags": ["x", "a\\b"],
            "source": "file",
            "visible": False,
            "status": "paused",
            "statement_revision": 4,
        }
        filename.write_text(json.dumps([row, dict(row, id="../escape")]))
        self.cli("bench", "export-toml", filename, dest, code=2)
        self.assertFalse(dest.exists())
        self.assertFalse((self.cwd / "escape.toml").exists())
        filename.write_text(json.dumps([row]))
        self.cli("bench", "export-toml", filename, dest, "--set", "../escape", code=2)
        self.assertFalse(dest.exists())
        self.cli("bench", "export-toml", filename, dest)
        self.assertEqual(tomllib.loads((dest / "valid.toml").read_text()), row)

    def test_benchmark_report_recovery(self):
        directory = self.cwd / "logs"
        directory.mkdir()
        path, out = self.cwd / "items.json", self.cwd / "report.json"
        self.env["PROVER_SESSIONS_DIR"] = str(directory)
        path.write_text(
            json.dumps(
                [
                    {"id": "add_comm'", "difficulty": "easy"},
                    {"id": "β", "difficulty": "hard"},
                    {"id": "absent"},
                ]
            )
        )
        out.write_text("previous")
        run = self.cli("bench", "make-report", path, out, code=1)
        self.assertIn("left unchanged", run.stderr)
        self.assertEqual(out.read_text(), "previous")

        def session(name, pid, ok, stamp, model="m"):
            events = [
                {"event": "start", "problem_id": pid, "model": model},
                {
                    "event": "result",
                    "proved": ok,
                    "steps": 2,
                    "total_tokens": 3,
                    "cost_usd": 0.016,
                },
            ]
            f = directory / (name + ".jsonl")
            f.write_text("\n".join(map(json.dumps, events)) + "\n{invalid\n")
            os.utime(f, (stamp, stamp))

        session("first-add_comm", "add_comm'", False, 1)
        session("latest-add_comm", "add_comm'", True, 2)
        session("other-add_comm", "add_comm", False, 3)
        session("earlier-proof", "β", False, 4, "other")
        summary = self.cli("bench", "make-report", path, out)
        report = json.loads(out.read_text())
        self.assertEqual(
            (report["score"], report["attempted"], report["total"]), (1, 2, 3)
        )
        self.assertEqual([r["id"] for r in report["results"]], ["add_comm'", "β"])
        self.assertEqual((report["total_tokens"], report["total_cost_usd"]), (6, 0.032))
        self.assertEqual(report["model"], "mixed: m, other")
        self.assertIn("MISSING (1)", summary.stdout)
        self.assertIn("2 models", summary.stderr)
        self.cli("bench", "make-report", path, path, code=2)

    def test_benchmark_recover_native_sessions(self):
        problems = self.cwd / "items.json"
        items = [
            {
                "id": name,
                "difficulty": "easy",
                "statement": f"theorem {name} : True := by sorry",
            }
            for name in ("a", "b")
        ]
        problems.write_text(json.dumps(items))
        run = self.cli(
            "bench",
            "--problems",
            problems,
            "--parallel",
            "2",
            "--no-model",
            "--offline",
            "--json",
        )
        recorded = json.loads(run.stdout)
        self.cli("bench", "make-report", problems)
        recovered = json.loads((self.cwd / "report.json").read_text())
        self.assertEqual(recovered["score"], recorded["score"])
        self.assertEqual(recovered["attempted"], len(items))
        for result, row in zip(recovered["results"], recorded["results"], strict=True):
            self.assertEqual(result["trace"], row["trace"])
            self.assertTrue(result["session"].endswith("-" + result["id"] + ".jsonl"))
            self.assertEqual(result["proved"], row["proved"])

    def test_benchmark_merge_retries(self):
        main = self.cwd / "report.json"
        retry = self.cwd / "report-retry.json"
        self.cli("bench", "merge-reports", code=1)

        def result(name, solved, tokens=1):
            return {
                "id": name,
                "proved": solved,
                "tokens": tokens,
                "cost_usd": tokens * 0.25,
            }

        main.write_text(
            json.dumps(
                {
                    "model": "m",
                    "results": [
                        result("a", True),
                        result("b", False),
                        result("c", False),
                    ],
                }
            )
        )
        retry.write_text(
            json.dumps(
                {
                    "results": [
                        result("x", True),
                        result("a", False),
                        result("b", True, 4),
                        result("c", False),
                    ]
                }
            )
        )
        self.assertIn("flips (1): b", self.cli("bench", "merge-reports").stdout)
        report = json.loads(main.read_text())
        self.assertEqual(
            report["results"],
            [result("a", True), result("b", True, 4), result("c", False)],
        )
        self.assertEqual(
            (
                report["total"],
                report["score"],
                report["model"],
                report["total_tokens"],
                report["total_cost_usd"],
            ),
            (3, 2, "m", 6, 1.5),
        )
        self.assertIn("no new flips", self.cli("bench", "merge-reports").stdout)
        retry.write_text(
            json.dumps({"results": [result("c", True), result("c", True)]})
        )
        self.cli("bench", "merge-reports", code=2)
        self.assertEqual(json.loads(main.read_text()), report)

    def test_benchmark_merge_updates_native_usage(self):
        main = self.cwd / "report.json"
        retry = self.cwd / "report-retry.json"
        earlier = {
            "id": "one",
            "proved": True,
            "tokens": 55,
            "model_calls": 2,
            "pricing_status": "estimated",
            "cost_usd": 0.15,
        }
        failed = dict(earlier, id="two", proved=False)
        main.write_text(
            json.dumps(
                {
                    "solver": "blood/1",
                    "results": [earlier, failed],
                    "model_calls": 4,
                    "pricing_status": "estimated",
                    "total_cost_usd": 0.3,
                }
            )
        )
        new = dict(
            failed,
            proved=True,
            model_calls=6,
            tokens=128,
            cost_usd=None,
            pricing_status="unknown_price",
        )
        retry.write_text(json.dumps({"results": [new]}))
        self.cli("bench", "merge-reports")
        result = json.loads(main.read_text())
        self.assertEqual(result["score"], 2)
        self.assertEqual(result["model_calls"], 8)
        self.assertEqual(result["total_tokens"], 183)
        self.assertEqual(result["pricing_status"], "partial")
        self.assertIsNone(result["total_cost_usd"])
        self.assertEqual(result["results"], [earlier, new])

    def test_benchmark_mine_corpus(self):
        lean = Path(self.env["PROVER_LEAN_DIR"])
        (lean / "lean-toolchain").write_text("leanprover/lean4:v4.33.0\n")
        tool = self.cwd / "lean_extract-v4.32.2"
        tool.write_text("")
        args = [
            "bench",
            "mine-corpus",
            "--modules",
            "Mathlib.Data.Nat",
            "Demo",
            "--out",
            "mined",
            "--append-corpus",
            "--jobs",
            "2",
            "--binary",
        ]
        self.assertIn("targets Lean", self.cli(*args, tool, code=2).stderr)
        tool = self.cwd / "lean_extract-v4.33.0"
        tool.write_text(
            "#!/usr/bin/env python3\n"
            + r"""import json, os, sys
from pathlib import Path
assert "OPENAI_API_KEY" not in os.environ
assert os.environ["LD_LIBRARY_PATH"].endswith("/leanprover--lean4---v4.33.0/lib/lean")
assert sys.argv[3:] == ["--jobs","2","--source-root",str(Path.cwd()),"--modules","Mathlib.Data.Nat","--modules","Demo"]
rows=[{"kind":"lemma","name":"t","signature":"lemma t : True := by","proof":"  trivial\n"},
{"declKind":"def","declName":"f","type":"def f := 1","tactics":"exact 1"},
{"name":"t2","signature":"theorem t2 : True","proof":"prover_finish"}]
(Path(sys.argv[2])/"records.jsonl").write_text("\n".join(map(json.dumps,rows))+"\nmalformed\n")
"""
        )
        tool.chmod(0o700)
        self.assertIn("not installed", self.cli(*args, tool, code=2).stderr)
        (self.cwd / ".elan/toolchains/leanprover--lean4---v4.33.0/lib/lean").mkdir(
            parents=True
        )
        self.assertIn("appended 1/1", self.cli(*args, tool).stdout)
        self.assertIn("appended 0/1", self.cli(*args, tool).stdout)
        row = json.loads((self.cwd / "corpus/lean_proved.jsonl").read_text())
        self.assertEqual(
            row,
            {
                "id": "mined_t",
                "difficulty": "mined",
                "statement": "lemma t : True := by\ntrivial",
                "tactic": "trivial",
            },
        )

    def test_benchmark_holdout(self):
        def git(*args):
            return subprocess.run(
                ["git", *args],
                cwd=self.cwd,
                env=self.env,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

        source = self.cwd / "Example.lean"
        original = "import Init\ntheorem t : True := by trivial\n#check t\n"
        source.write_text(original)
        git("init", "--quiet")
        git("add", "Example.lean")
        git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--quiet",
            "-m",
            "test",
        )
        pin = {
            "revision": git("rev-parse", "HEAD"),
            "source_sha256": hashlib.sha256(original.encode()).hexdigest(),
            "toolchain": "leanprover/lean4:v4.33.0",
            "module": "Example",
            "header_through": 1,
            "declarations": [{"start": 2, "end": 2, "name": "t"}],
        }
        (self.cwd / "lean-toolchain").write_text(pin["toolchain"])
        path = self.cwd / "pin.json"

        def run(code=2, **changes):
            path.write_text(json.dumps({**pin, **changes}))
            return json.loads(
                self.cli(
                    "bench", "holdout", ".", "--pin", path, "--seconds", "30", code=code
                ).stdout
            )

        for changes in (
            {"revision": "other"},
            {"source_sha256": "old"},
            {"toolchain": "other"},
            {"module": ".."},
            {"header_through": 2},
        ):
            self.assertEqual(run(**changes)["status"], "setup_failed")
        self.env.update(PROVER_RETRIEVE="1", PROVER_EMBED="1", PROVER_CORPUS_GROW="1")
        checked = run(0)
        self.assertEqual(checked["status"], "verified")
        self.assertTrue(checked["replayed"])
        self.assertEqual(checked["model_calls"], 0)
        self.assertEqual(
            checked["gap_sha256"],
            hashlib.sha256(
                b"import Init\ntheorem t : True := by sorry\n\n"
            ).hexdigest(),
        )
        self.assertFalse(checked["original_module_imported"])
        self.assertEqual(checked["proofs"][0]["status"], "filled")
        self.assertEqual(source.read_text(), original)
        self.assertFalse((self.cwd / "corpus").exists())
        demo = self.cwd / "Demo"
        demo.mkdir()
        (demo / "Suggest.lean").write_text(original)
        self.assertIn(
            "imports its original module", run(module="Demo.Suggest")["error"]
        )

    def import_file(self, name, source):
        file = self.cwd / "upstream" / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(source)
        return file

    def import_suite(self, kind, *args, code=0):
        output = self.cwd / "output.json"
        result = self.cli(
            "bench",
            "import-standard",
            kind,
            "--src",
            "upstream",
            "--dest",
            output,
            *args,
            code=code,
        )
        if code:
            return result.stderr
        self.assertEqual(result.stderr, "")
        return json.loads(output.read_text())

    def test_benchmark_import_minif2f(self):
        self.import_file("MiniF2F/Test/b.lean", "theorem two : True := by trivial")
        self.import_file(
            "MiniF2F/Test/a.lean",
            "import Mathlib\n-- note\n/-\ntheorem fake : False := sorry\n-/\nopen Real\ntheorem one (x : ℕ) :\n  (let y := x; y = x) := by sorry\n",
        )
        rows = self.import_suite("minif2f")
        self.assertEqual([r["id"] for r in rows], ["minif2f_one", "minif2f_two"])
        self.assertEqual(
            rows[0]["statement"],
            "open Real\n\ntheorem prover_one (x : ℕ) :\n  (let y := x; y = x) := by\n  sorry",
        )
        self.assertEqual(
            rows[1]["statement"], "theorem prover_two : True := by\n  sorry"
        )
        self.assertEqual(self.import_suite("minif2f", "--limit", "1"), rows[:1])
        self.import_file("MiniF2F/Valid/c.lean", "theorem valid : 1 = 1 := by sorry")
        self.assertEqual(
            self.import_suite("minif2f", "--split", "valid")[0]["difficulty"],
            "minif2f_valid",
        )
        self.assertIn(
            "--split", self.import_suite("minif2f", "--split", "invalid", code=2)
        )
        self.assertIn(
            "--parallel", self.import_suite("minif2f", "--parallel", "4", code=2)
        )

    def test_benchmark_import_putnam(self):
        self.import_file("lean4/src/putnam_unused.lean", "ignored")
        self.import_file(
            "lean4/src/putnam_2025_b5.lean",
            "import Mathlib\nabbrev putnam_2025_b5_solution : ℕ :=\n  sorry\n-- 1\n/-- statement -/\ndef n :=\n  #{k ∈ Finset.Icc 1 3 | k < 2}\n#eval n\ntheorem putnam_2025_b5 : n = 1 := sorry",
        )
        (row,) = self.import_suite("putnam")
        self.assertEqual(row["difficulty"], "putnam_2025")
        self.assertEqual(row["source"], "putnambench")
        self.assertEqual(
            row["statement"],
            "noncomputable abbrev putnam_2025_b5_solution : ℕ := 1\ndef n :=\n  #{k ∈ Finset.Icc 1 3 | k < 2}\n\ntheorem prover_putnam_2025_b5 : n = 1 := by\n  sorry",
        )
        self.import_file(
            "lean4/src/putnam_2000_a1.lean",
            "lemma dep : True := sorry\ntheorem putnam_2000_a1 : True := by sorry",
        )
        self.assertIn("unexpected declaration", self.import_suite("putnam", code=2))
        self.assertEqual(json.loads((self.cwd / "output.json").read_text()), [row])

    def test_benchmark_import_formalqual(self):
        self.import_file(
            "FormalQualBench/Examples/Main.lean",
            "import Mathlib\n\nnamespace Examples\n\n/-- A definition. -/\ndef x := 1\n\ntheorem MainTheorem : x = 1 := by sorry\nend Examples\n",
        )
        (row,) = self.import_suite("formalqual")
        self.assertEqual(
            row["statement"],
            "namespace Examples\n\n/-- A definition. -/\ndef x := 1\n\ntheorem prover_MainTheorem : x = 1 := by\n  sorry",
        )
        self.assertEqual(row["id"], "formalqual_Examples")
        self.import_file(
            "FormalQualBench/Missing/Main.lean",
            "import Mathlib\ntheorem another : True := by sorry\n",
        )
        self.assertIn("MainTheorem", self.import_suite("formalqual", code=2))

    def test_benchmark_verify_imports(self):
        inputs = [
            "theorem good : True",
            "theorem brokenImport : True",
            "open Left\ntheorem fixed (n : Nat) : range n = n",
            "theorem mismatch : True",
        ]
        for i, body in enumerate(inputs):
            self.import_file(f"MiniF2F/Test/{i}.lean", body + " := by sorry\n")
        root = Path(self.env["PROVER_LEAN_DIR"])
        for persistent in (False, True):
            if persistent:
                (root / "lakefile.toml").write_text('name = "test"\n')
            rows = self.import_suite(
                "minif2f", "--verify", "--parallel", "3", "--lean-dir", root
            )
            self.assertEqual([r["compiles"] for r in rows], [True, False, True, False])
            self.assertEqual(rows[0]["error"], "")
            self.assertEqual(rows[1]["error"].count("unknown constant"), 3)
            self.assertIn("Left.range n", rows[2]["statement"])
            self.assertIn("not the same as the original", rows[3]["error"])
            self.assertIn("changed definition", rows[3]["error"])
        self.env["PROVER_TRUST"] = "never"
        self.assertIn("trusted", self.import_suite("minif2f", "--verify", code=2))

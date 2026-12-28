"""Exercise the built Blood CLI across actual process boundaries, without a network or Lean."""

import json
import os
import subprocess
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from benchmark_scenarios import BenchmarkChecks
from chat_protocol import ChatChecks
from install_scenarios import InstallChecks
from mcp_scenarios import McpChecks
from proof_scenarios import ProofChecks
from retrieval_scenarios import RetrievalChecks
from terminal_pty import ScreenChecks

HERE = Path(__file__).resolve().parent
BINARY = Path(os.environ.get("PROVER_BINARY", HERE.parent / "target/prover")).resolve()


class CliTest(
    BenchmarkChecks,
    ChatChecks,
    InstallChecks,
    McpChecks,
    ProofChecks,
    RetrievalChecks,
    ScreenChecks,
    unittest.TestCase,
):
    native_binary = BINARY

    def built_demo(self, rename=False, lost=False):
        self.cli("init", "--demo")
        self.cwd /= "prover-demo"
        if rename:
            (self.cwd / "Demo/First.lean").write_text(
                "theorem leftSide : True := by trivial\n"
            )
            note = " LOST_REFERENCE" if lost else ""
            (self.cwd / "Demo/Second.lean").write_text(
                "import Demo.First\ntheorem rightSide : True := by exact leftSide -- leftSide"
                + note
                + "\n"
            )
        for name, deps in (
            ("Demo.First", []),
            ("Demo.Second", ["Demo.First"]),
            ("Demo", ["Demo.Second"]),
        ):
            path = Path(*name.split("."))
            lib = self.cwd / ".lake/build/lib/lean"
            out = lib / path.with_suffix(".olean")
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text((self.cwd / path.with_suffix(".lean")).read_text())
            plan = self.cwd / ".lake/build/ir" / path.with_suffix(".setup.json")
            plan.parent.mkdir(parents=True, exist_ok=True)
            imports = {
                dep: [[str(lib / (dep.replace(".", "/") + ".olean"))]] for dep in deps
            }
            plan.write_text(
                json.dumps(
                    {
                        "name": name,
                        "package": "demo",
                        "options": {},
                        "importArts": imports,
                    }
                )
            )
        if rename:
            return
        run = json.loads(
            self.cli("project", "Demo", "--fill", "--no-model", "--check-merged").stdout
        )
        self.assertTrue(run["merged"]["ok"] and not run["merged"]["written"])
        first, second = run["tasks"]
        self.assertEqual(
            second["staged_imports"]["Demo.First"], first["module_source_sha256"]
        )
        self.assertEqual(first["candidate"]["sha256"], first["module_source_sha256"])
        return self.cwd / "prover-project.json"

    def test_rename(self):
        self.built_demo(rename=True)
        first = self.cwd / "Demo/First.lean"
        second = self.cwd / "Demo/Second.lean"
        old_source = first.read_text()
        command = ("rename", first, "leftSide", "newSide", "--json")
        preview = json.loads(self.cli(*command).stdout)
        self.assertFalse(preview["written"])
        self.assertEqual(sum(bool(f["diff"]) for f in preview["files"]), 2)
        self.assertEqual(first.read_text(), old_source)
        self.cli(*command, "--apply", "stale", code=1)
        self.assertEqual(first.read_text(), old_source)
        self.assertTrue(
            json.loads(self.cli(*command, "--apply", preview["revision"]).stdout)[
                "written"
            ]
        )
        self.assertIn("theorem newSide", first.read_text())
        self.assertIn("exact newSide -- leftSide", second.read_text())

    def test_rename_rejects_lost_references(self):
        self.built_demo(rename=True, lost=True)
        first = self.cwd / "Demo/First.lean"
        bad = self.cli("rename", first, "leftSide", "newSide", "--json", code=1)
        self.assertIn("reference resolution", json.loads(bad.stdout)["error"])
        self.assertIn("theorem leftSide", first.read_text())

    def test_batch(self):
        checkpoint = self.built_demo()
        first = self.cwd / "Demo/First.lean"
        second = self.cwd / "Demo/Second.lean"
        originals = [first.read_text(), second.read_text()]
        args = ("review", "--project", checkpoint, "--dependents", "--json")
        run = json.loads(self.cli(*args).stdout)
        self.assertTrue(run["ok"] and not run["written"])
        self.assertEqual(
            [r["module"] for r in run["files"]], ["Demo.First", "Demo.Second", "Demo"]
        )
        self.assertTrue(run["files"][-1]["dependent"])
        self.assertEqual(originals, [first.read_text(), second.read_text()])
        acl = self.cwd.parent / ".prover/permissions.json"
        acl.parent.mkdir()
        acl.write_text(
            json.dumps(
                {
                    "rules": {
                        "1": {"tool": "write", "pattern": "Second.lean", "allow": False}
                    }
                }
            )
        )
        self.assertIn("denied", self.cli(*args, "--apply", code=2).stderr)
        self.assertEqual(originals, [first.read_text(), second.read_text()])
        acl.unlink()
        verdict = json.loads(self.cli(*args, "--apply").stdout)
        self.assertTrue(verdict["written"])
        self.assertIn("simp", first.read_text())
        self.assertIn("simp", second.read_text())
        self.assertIn("changed", self.cli(*args, "--apply", code=2).stderr)

    def test_project_build_orders_manifest(self):
        self.built_demo()
        path = self.cwd / "manifest.json"
        tasks = [
            {"id": "second", "path": "Demo/Second.lean"},
            {"id": "first", "path": "Demo/First.lean"},
        ]
        path.write_text(json.dumps(tasks))
        args = (
            "project",
            path,
            "--workers",
            "2",
            "--check-merged",
            "--fill",
            "--out",
            "other.json",
        )
        run = json.loads(self.cli(*args).stdout)
        self.assertEqual([r["id"] for r in run["tasks"]], ["first", "second"])
        self.assertEqual(run["tasks"][1]["depends_on"], ["first"])
        run = json.loads(self.cli(*args, "--resume").stdout)
        self.assertTrue(all(t["resumed"] for t in run["tasks"]))
        tasks[1]["depends_on"] = ["second"]
        path.write_text(json.dumps(tasks))
        self.assertIn("cycle", self.cli(*args, "--resume", code=2).stderr)

    def test_reject_dependent(self):
        checkpoint = self.built_demo()
        args = ("review", "--project", checkpoint, "--dependents", "--apply", "--json")
        dependent = self.cwd / "Demo.lean"
        dependent.write_text("import Demo.Second\n-- REJECT_STAGED\n")
        old = (
            self.cwd / ".lake/build/lib/lean/Demo.olean"
        ).stat().st_mtime_ns - 1000000000
        os.utime(dependent, ns=(old, old))
        rejected = json.loads(self.cli(*args, code=1).stdout)
        self.assertFalse(rejected["ok"] or rejected["written"])
        self.assertEqual(rejected["failed_path"], str(dependent))
        self.assertIn("sorry", (self.cwd / "Demo/First.lean").read_text())
        future = old + 5000000000
        os.utime(dependent, ns=(future, future))
        self.assertIn("changed", self.cli(*args, code=2).stderr)

    def test_project(self):
        self.cli("init", "--demo")
        self.cwd /= "prover-demo"
        plan = json.loads(
            self.cli(
                "project", "Demo", "--plan", env={**self.env, "PATH": "/bin"}
            ).stdout
        )
        self.assertEqual([r["status"] for r in plan["tasks"]], ["ready", "blocked"])
        self.assertEqual(plan["tasks"][1]["depends_on"], ["First.lean"])
        checkpoint = self.cwd / "prover-project.json"
        self.assertFalse(checkpoint.exists())
        args = ("project", "Demo", "--fill", "--no-model", "--offline")
        run = json.loads(self.cli(*args).stdout)
        self.assertTrue(run["complete"])
        self.assertEqual(json.loads(checkpoint.read_text()), run)
        for task in run["tasks"]:
            self.assertEqual(task["status"], "verified")
            self.assertIn("sorry", (self.cwd / task["path"]).read_text())
            self.assertIn("simp", task["candidate"]["source"])
        run["tasks"][1]["candidate"]["source"] = "theorem forged : True := by trivial\n"
        checkpoint.write_text(json.dumps(run))
        updated = json.loads(self.cli(*args, "--resume").stdout)["tasks"]
        self.assertTrue(updated[0]["resumed"])
        self.assertFalse(updated[1]["resumed"])
        self.assertNotIn("forged", updated[1]["candidate"]["source"])

    def test_manifest(self):
        manifest = self.cwd / "tasks.json"
        tasks = [
            {"id": "c", "statement": "theorem x : True", "depends_on": ["b"]},
            {"id": "b", "path": self.file.name},
        ]
        manifest.write_text(json.dumps(tasks))
        run = json.loads(self.cli("project", manifest, "--no-model").stdout)
        self.assertTrue(run["complete"])
        self.assertEqual([t["id"] for t in run["tasks"]], ["b", "c"])
        self.file.write_text("theorem t : True := by sorry\n")
        rerun = json.loads(self.cli("project", manifest, "--resume", code=1).stdout)
        self.assertEqual(
            [t["status"] for t in rerun["tasks"]], ["unresolved", "blocked"]
        )
        self.assertNotEqual(run["tasks"][1]["revision"], rerun["tasks"][1]["revision"])
        self.assertTrue(all(item["stale"] for item in rerun["tasks"]))
        self.assertEqual(
            rerun["tasks"][1]["previous"]["revision"], run["tasks"][1]["revision"]
        )
        tasks[1]["depends_on"] = ["c"]
        manifest.write_text(json.dumps(tasks))
        self.assertIn("cycle", self.cli("project", manifest, "--plan", code=2).stderr)

    def test_project_preserves_unverified_text_across_pauses(self):
        tasks = [
            {"id": "claim", "statement": "theorem a : True"},
            {"id": "file", "path": self.file.name},
            {
                "id": "holdout",
                "statement": "theorem test : True",
                "split": "evaluation",
            },
        ]
        self.file.write_text("theorem t : True := by sorry\n")
        manifest = self.cwd / "tasks.json"
        manifest.write_text(json.dumps(tasks))
        args = ("project", manifest, "--fill", "--offline", "--no-model")
        initial = json.loads(self.cli(*args).stdout)
        proof = initial["tasks"][0]["proof"]
        candidate = initial["tasks"][1]["candidate"]["source"]
        self.assertTrue(proof and candidate)
        control = self.cwd / "pause.json"
        control.write_text('{"pause":true}')
        for _ in range(2):
            result = json.loads(
                self.cli(*args, "--resume", "--control", control, code=1).stdout
            )
            self.assertTrue(result["paused"])
            claim, file, holdout = result["tasks"]
            self.assertEqual(claim["unverified_cache"], {"proof": proof})
            self.assertEqual(
                file["unverified_cache"], {"candidate": {"source": candidate}}
            )
            self.assertNotIn("unverified_cache", holdout)
            for task in result["tasks"]:
                self.assertFalse(task["stale"])
                self.assertNotIn("proof", task)
                self.assertNotIn("candidate", task)
                self.assertEqual(task["status"], "paused")
        result = json.loads(self.cli(*args, "--resume").stdout)
        self.assertTrue(result["complete"])
        self.assertTrue(all(t["resumed"] for t in result["tasks"][:2]))
        self.assertFalse(result["tasks"][2].get("resumed"))
        self.assertTrue(all("unverified_cache" not in t for t in result["tasks"]))
        self.assertEqual(result["evaluation"]["outcomes"], {"holdout": "verified"})
        self.assertFalse(result["evaluation"]["reuse_proofs"])
        self.assertEqual(result["pricing_status"], "not_used")
        self.assertEqual(result["model_calls"], 0)
        self.assertEqual(result["total_cost_usd"], 0)

    def test_project_revision_matches_reference_serialization(self):
        from hashlib import sha256

        tasks = [
            {
                "id": "α𝔸",
                "statement": "theorem x : True ∧ True",
                "hint": 'use "simp"\nλ',
            },
            {"id": "y", "depends_on": ["α𝔸"], "statement": "theorem b : True"},
        ]
        manifest = self.cwd / "tasks.json"
        manifest.write_text(json.dumps(tasks))
        report = json.loads(
            self.cli("project", manifest, "--decompose", "--plan").stdout
        )
        by_id = {}
        for row in report["tasks"]:
            expected = row.pop("revision")
            row.pop("status")
            data = [row, [by_id[name] for name in row["depends_on"]]]
            encoded = json.dumps(data, sort_keys=True, allow_nan=False).encode()
            by_id[row["id"]] = sha256(encoded).hexdigest()
            self.assertEqual(by_id[row["id"]], expected)
        self.assertEqual(len(by_id), 4)

    def test_project_directory_order(self):
        root = self.cwd / "Example"
        for name in (
            "Z.lean",
            "A/Inner.lean",
            "A/Main.lean",
            "tmp/T.lean",
            "B.lean",
            "build/Ignore.lean",
            "lake-packages/Ignore.lean",
            ".dir/X.lean",
            "lakefile.lean",
        ):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("theorem t : True := by sorry\n")
        tasks = json.loads(self.cli("project", root, "--plan").stdout)["tasks"]
        self.assertEqual(
            [t["id"] for t in tasks],
            ["B.lean", "Z.lean", "A/Inner.lean", "A/Main.lean", "tmp/T.lean"],
        )

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="blood test ")
        self.addCleanup(tmp.cleanup)
        self.cwd = Path(tmp.name)
        tools = self.cwd / "bin"
        tools.mkdir()
        for name in ("lake", "lean", "leanchecker", "curl"):
            (tools / name).symlink_to(HERE / "toolchain.py")
        self.env = {
            "PATH": f"{tools}:/usr/bin:/bin",
            "HOME": str(self.cwd),
            "PROVER_TEST_PRIVATE": "hidden",
            "PROVER_ROOT": str(HERE.parents[1]),
            "PROVER_LEAN_DIR": str(self.cwd / "lean"),
            "OPENAI_API_KEY": "fixture-key",
            "OPENAI_BASE_URL": "http://127.0.0.1:20001/v1",
        }
        (self.cwd / "lean").mkdir()
        (self.cwd / "lakefile.toml").write_text('name = "test"\n')
        self.file = self.cwd / "Test α.lean"
        self.file.write_text("theorem t : True := by trivial\n")

    def cli(self, *args, code=0, data="", env=None):
        p = subprocess.run(
            [BINARY, *args],
            check=False,
            input=data,
            text=True,
            capture_output=True,
            cwd=self.cwd,
            env=env or self.env,
            timeout=20,
        )
        self.assertEqual(p.returncode, code, (args, p.stdout, p.stderr))
        self.assertNotIn("fixture-key", p.stdout + p.stderr)
        self.assertFalse(list(self.cwd.rglob("run-*")))
        return p

    def test_proof_helper_lifetime(self):
        lean = self.cwd / "lean"
        trace = lean / "trace-helper"
        args = (
            "ask",
            "theorem t : True",
            "--offline",
            "--no-record",
            "--no-hammers",
            "--model",
            "fixture",
            "--max-steps",
            "1",
        )
        for mode in ("normal", "changed-imports", "legacy-helper", "disabled"):
            with self.subTest(mode=mode):
                trace.write_text("")
                env = self.env.copy()
                if mode == "disabled":
                    env["PROVER_LEAN_SERVER"] = "0"
                elif mode != "normal":
                    (lean / mode).touch()
                result = self.cli(*args, env=env)
                self.assertTrue(json.loads(result.stdout)["proved"])
                records = [json.loads(line) for line in trace.read_text().splitlines()]
                scans = [x for x in records if x["request"]["command"] == "scan"]
                audits = [x for x in records if x["request"]["command"] == "inspect"]
                self.assertEqual(len(scans), 2)
                self.assertTrue(audits)
                self.assertTrue(all(x["mode"] != "--serve" for x in audits))
                warm = mode in ("normal", "changed-imports")
                self.assertTrue(all((x["mode"] == "--serve") == warm for x in scans))
                self.assertEqual(scans[0]["pid"] == scans[1]["pid"], warm)
                self.assertFalse((lean / "changed-imports").exists())
                (lean / "legacy-helper").unlink(missing_ok=True)
                self.assertEqual(result.stderr, "ask: verified steps=1 tokens=10\n")

    def test_proof_helper_recovery(self):
        trace = self.cwd / "lean/trace-helper"
        trace.touch()
        result = self.cli(
            "ask",
            "theorem probeRecovery : True",
            "--offline",
            "--no-model",
            "--no-record",
        )
        self.assertTrue(json.loads(result.stdout)["proved"])
        scans = [
            x["request"]
            for x in map(json.loads, trace.read_text().splitlines())
            if x["request"]["command"] == "scan"
        ]
        self.assertEqual(scans[0]["refute"], 2000)
        self.assertEqual([s["skip"] for s in scans], [[], [[0, ["omega"]]]])

    def test_disprove_fallback(self):
        args = (
            "disprove",
            "theorem tUNRESOLVED : False",
            "--cases",
            "200",
            "--json",
            "--offline",
            "--no-record",
        )
        self.assertEqual(
            json.loads(self.cli(*args, code=1).stdout)[0]["verdict"], "unknown"
        )
        refuted = json.loads(self.cli(*args, "--max-steps", "1", "--no-model").stdout)[
            0
        ]
        self.assertEqual(refuted["verdict"], "false")
        self.assertIn("prover_negation : ¬ (False)", refuted["proof"])

    def test_refactor(self):
        def preview(action, **opts):
            args = {"action": action, "path": self.file.name, **opts}
            data = self.call("refactor", args)["result"]
            self.assertFalse(data["written"])
            return data

        r = preview("normalize", declaration="t", kind="lemma")
        self.assertTrue(r["ok"] and r["source"].startswith("lemma t"))
        self.assertTrue(self.file.read_text().startswith("theorem t"))
        r = preview("exercise", declaration="t")
        self.assertIn("sorry", r["source"])
        self.assertFalse(r["ok"])
        r = preview("merge", source="theorem another : True := by trivial")
        self.assertTrue(r["ok"] and "theorem another" in r["source"])
        self.file.write_text(
            "theorem t : True := by trivial\ntheorem u : True := t\ntheorem extra : True := by trivial\n"
        )
        r = preview("extract", declaration="u")
        self.assertEqual(r["included"], ["t", "u"])
        self.assertNotIn("extra", r["source"])
        self.file.write_text(
            "theorem leftSide : True := by trivial\ntheorem u : True := leftSide -- leftSide\n"
        )
        r = preview("rename", declaration="leftSide", new_name="newSide")
        self.assertTrue(r["ok"])
        self.assertIn(":= newSide -- leftSide", r["source"])
        self.file.write_text(
            "theorem t : True := by\n  have h : True := trivial\n  exact h\n"
        )
        r = preview("factor", declaration="t:h", new_name="helper")
        self.assertTrue(r["ok"] and r["source"].startswith("theorem helper"))
        self.assertIn("have h : True := helper", r["source"])
        self.assertEqual(r["factor"]["captured"], [])

    def test_declaration_repair(self):
        original = "theorem t : True := by\r\n  exact missing_name\r\n"
        self.file.write_bytes(original.encode())
        r = self.call(
            "refactor",
            {
                "path": self.file.name,
                "action": "repair",
                "declaration": "t",
                "proof": "trivial",
            },
        )["result"]
        self.assertTrue(r["ok"] and r["check"]["replayed"])
        self.assertEqual(r["repair_declaration"], "t")
        self.assertEqual(self.file.read_bytes(), original.encode())
        bad = dict(r, source=r["source"].replace("True", "False"))
        self.cli("review", "-", "--apply", data=json.dumps(bad), code=1)
        self.assertEqual(self.file.read_bytes(), original.encode())
        self.cli("review", "-", "--apply", data=json.dumps(r))
        self.assertEqual(
            self.file.read_bytes(),
            original.replace("exact missing_name", "trivial").encode(),
        )

    def test_integrations(self):
        cache = self.cwd / "lean/tmp/lemma_index.json"
        cache.parent.mkdir()
        cache.write_text(
            json.dumps([{"name": "Nat.mul_one", "signature": "theorem Nat.mul_one"}])
        )
        res = self.call("loogle_search", {"query": "Nat.mul_one"})["result"]
        self.assertEqual(res["status"], "offline")
        self.assertEqual(res["hits"][0]["name"], "Nat.mul_one")
        res = self.cli(
            "call",
            "loogle_search",
            '{"query":"Nat +"}',
            env={**self.env, "LOOGLE_API_URL": "https://lookup.invalid/json"},
        )
        self.assertEqual(
            json.loads(res.stdout)["result"]["hits"][0]["name"], "Nat.add_comm"
        )
        self.call("compare_challenge", {"path": "."}, 2)
        res = self.cli(
            "call",
            "compare_challenge",
            '{"path":"."}',
            env={**self.env, "PROVER_PERMISSION_MODE": "auto"},
        )
        self.assertTrue(json.loads(res.stdout)["result"]["ok"])
        self.call("formalize", {"text": "For n < 3, n < 5."}, 2)
        res = self.cli(
            "call",
            "formalize",
            '{"text":"For n < 3, n < 5."}',
            "--model",
            "fixture",
            "--offline",
        )
        draft = json.loads(res.stdout)["result"]
        self.assertTrue(draft["compiled"] and draft["review_required"])
        self.assertFalse(draft["proved"])
        run = self.cli(
            "call",
            "prove_theorem",
            '{"statement":"theorem aUNRESOLVED : True","use_model":true,"max_model_calls":0}',
            "--model",
            "sample",
            "--offline",
        )
        self.assertEqual(
            json.loads(run.stdout)["result"]["budget_stop"], "max_model_calls"
        )

        result = json.loads(run.stdout)["result"]
        self.assertEqual(result["budget"]["max_model_calls"], 0)
        self.assertEqual(result["budget"]["exhausted"], "model_call_budget")
        self.assertEqual(result["termination"], "model_call_budget")

    def test_lsp(self):
        original = self.file.read_text()
        args = {
            "path": self.file.name,
            "action": "hover",
            "line": 1,
            "column": 2,
            "source": "𝔸bλ\ntest",
        }
        result = self.call("inspect_position", args)["result"]
        self.assertEqual(result["position"], {"line": 0, "character": 2})
        self.assertEqual(result["diagnostic_count"], 2)
        self.assertEqual(len(result["diagnostics"]), 1)
        self.assertEqual(result["result"]["contents"], "⊢ A")
        self.assertNotEqual(result["sha256"], result["base_sha256"])
        self.assertEqual(
            self.call("inspect_position", dict(args, action="actions"))["result"][
                "result"
            ],
            [],
        )
        goals = self.call(
            "inspect_position", dict(args, action="goals", end_line=2, end_column=1)
        )
        self.assertEqual(goals["result"]["result"], {"before": "0", "after": "1"})
        self.call("inspect_position", dict(args, encoding="utf16"), 2)
        self.call("inspect_position", dict(args, end_line=2), 2)
        self.call("inspect_position", dict(args, base_sha256="old"), 2)
        self.assertEqual(self.file.read_text(), original)

    def test_doctor_routes(self):
        (self.cwd / "lean/lakefile.toml").write_text('name = "diagnostics"\n')
        args = ("doctor", "--route", "openai", "model-a", "--json", "--offline")
        self.cli(*args, "--repair", code=2)
        self.cli(*args, "--provider", "openai", code=2)
        self.cli(*args, "--live", "--route", "openai", "model-a", code=2)
        self.cli(*args, "--live", "--route", "anthropic", "remote", code=2)
        result = json.loads(self.cli(*args, code=1).stdout)
        self.assertIsNone(result["routes"][0]["live"])
        self.assertFalse(result["routes"][0]["lean"]["mathlib"])
        result = json.loads(
            self.cli(
                *args,
                "--live",
                "--repair",
                "--require",
                "tools",
                "--require",
                "streaming",
                "--require",
                "discovery",
            ).stdout
        )
        self.assertTrue(result["ok"])
        live = result["routes"][0]["live"]
        self.assertTrue(
            live["listed"]
            and live["repair"]["verified"]
            and live["repair"]["seed_rejected"]
        )
        self.assertEqual(live["tools"], "ok")
        self.assertEqual(live["streaming"], "ok")

    def test_serve_checks(self):
        self.cli("init", "--demo")
        args = ("serve", "--check", "--workspace", "prover-demo", "--port", "9781")
        self.assertIn("strict", self.cli(*args, code=2).stderr)
        locked = {**self.env, "PROVER_SANDBOX": "strict"}
        self.assertIn(
            "PROVER_SERVICE_TOKEN", self.cli(*args, env=locked, code=2).stderr
        )
        locked["PROVER_SERVICE_TOKEN"] = "test-use-only" * 4
        self.assertIn(
            "unavailable",
            self.cli(*args, "--allow-tool", "build_project", env=locked, code=2).stderr,
        )
        (self.cwd / "bin/bwrap").symlink_to(HERE / "toolchain.py")
        check = self.cli(
            *args,
            "--allow-tool",
            "check_file",
            "--allow-tool",
            "diagnostics",
            env=locked,
        )
        report = json.loads(check.stdout)
        self.assertTrue(report["ok"])
        self.assertFalse(report["listening"])
        self.assertEqual(report["tools"], ["check_file", "diagnostics"])
        self.assertNotIn("test-use-only", check.stdout + check.stderr)

    def test_agent_model_opt_in(self):
        params = {
            "statement": "theorem tUNRESOLVED : True",
            "use_model": True,
            "max_steps": 1,
        }
        args = ("call", "prove_theorem", json.dumps(params), "--offline")
        inherited = {**self.env, "PROVER_MODEL": "fixture"}
        self.assertIn("use_model", self.cli(*args, env=inherited, code=2).stdout)
        result = json.loads(self.cli(*args, "--model", "fixture").stdout)
        self.assertTrue(result["result"]["proved"])
        self.assertEqual(result["result"]["model_calls"], 1)
        params["use_model"] = False
        req = {
            "id": 1,
            "method": "tools/call",
            "params": {"name": "prove_theorem", "arguments": params},
        }
        query = (
            json.dumps({"id": 0, "method": "tools/list"})
            + "\n"
            + json.dumps(req)
            + "\n"
        )
        listing, response = [
            json.loads(line)["result"]
            for line in self.cli(
                "mcp", "--model", "fixture", "--offline", data=query
            ).stdout.splitlines()
        ]
        schema = next(t for t in listing["tools"] if t["name"] == "prove_theorem")
        self.assertNotIn("enum", schema["inputSchema"]["properties"]["use_model"])
        self.assertIn("model", schema["effects"])
        self.assertEqual(response["structuredContent"]["model_calls"], 0)
        self.cli("connect", "--model", "fixture", code=2)
        cmd = self.cli(
            "connect", "--model", "fixture", "--use-model", "--offline", "--test"
        )
        self.assertTrue(json.loads(cmd.stdout)["ok"])

    def test_model_race(self):
        models = ("--models", "bad-model, good-model", "--offline")
        run = self.cli("ask", "theorem t : True", *models)
        self.assertEqual(json.loads(run.stdout)["model_calls"], 0)
        run = self.cli(
            "ask", "theorem t : True", *models, "--no-hammers", "--max-steps", "1"
        )
        result = json.loads(run.stdout)
        self.assertTrue(result["proved"])
        self.assertEqual(result["model"], "good-model")
        self.assertEqual(
            [attempt["model"] for attempt in result["attempt_usage"]],
            ["bad-model", "good-model"],
        )
        self.assertEqual(
            sum(a["tokens"] for a in result["attempt_usage"]), result["tokens"]
        )
        self.assertIn(result["model_calls"], (1, 2))
        self.assertEqual(result["tokens"], result["model_calls"] * 10)
        trace = [
            json.loads(line)
            for line in Path(result["session"]).read_text().splitlines()
        ]
        self.assertEqual(sum(row["event"] == "result" for row in trace), 1)
        self.assertEqual(trace[-1]["tokens"], result["tokens"])
        self.assertEqual(trace[-1]["models"], ["bad-model", "good-model"])
        run = self.cli(
            "ask",
            "theorem t : True",
            *models,
            "--no-hammers",
            "--max-steps",
            "0",
            code=1,
        )
        self.assertEqual(json.loads(run.stdout)["model_calls"], 0)
        self.cli("ask", "theorem t : True", *models, "--model", "other", code=2)

    def test_proof_options(self):
        (self.cwd / "a.txt").write_text("extra context")
        (self.cwd / "b.txt").write_text("second context")
        mode = (
            "--no-hammers",
            "--adaptive",
            "--offline",
            "--model",
            "fixture",
            "--no-record",
            "--max-steps",
            "1",
        )
        run = self.cli(
            "ask",
            "theorem checkContext : True",
            *mode,
            "--context",
            "a.txt",
            "--context",
            "b.txt",
            "--no-goal-feedback",
        )
        self.assertEqual(json.loads(run.stdout)["model_calls"], 1)
        run = self.cli(
            "prove",
            "theorem wrongTry : True",
            *mode,
            "--n-attempts",
            "2",
            "--output",
            "json",
        )
        events = [json.loads(s) for s in run.stdout.splitlines()]
        self.assertEqual(
            [e["ok"] for e in events if e["event"] == "attempt"], [False, True]
        )
        self.assertEqual(events[-1]["tokens"], 20)
        self.assertEqual([a["tokens"] for a in events[-1]["attempt_usage"]], [10, 10])
        success = self.cli("ask", "theorem t : True", *mode, "--full-file")
        self.assertTrue(json.loads(success.stdout)["proved"])
        failure = self.cli(
            "ask", "theorem t : True", *mode, "--full-file", "--hint", "CHANGED", code=1
        )
        self.assertFalse(json.loads(failure.stdout)["proved"])

    def test_generate_and_search(self):
        self.cli("synth-data", "--count", "2", "--no-model", "--out", "examples.jsonl")
        self.assertEqual(len((self.cwd / "examples.jsonl").read_text().splitlines()), 2)
        seeds = self.cwd / "seeds.txt"
        seeds.write_text("theorem t : True\n\ntheorem tUNRESOLVED : True\n")
        self.cli("synth-data", "--seeds", seeds, "--no-model", "--parallel", "2")
        expected = json.loads((self.cwd / "synth_train.jsonl").read_text())
        self.cli(
            "synth-data", "--seeds", seeds, "--max-steps", "0", "--model", "fixture"
        )
        actual = json.loads((self.cwd / "synth_train.jsonl").read_text())
        self.assertEqual(actual["proof"], expected["proof"])
        self.assertEqual(actual["steps"], 0)
        self.assertEqual(len((self.cwd / "synth.jsonl").read_text().splitlines()), 2)
        self.assertEqual(
            json.loads((self.cwd / "synth_train.jsonl").read_text())["statement"],
            "theorem t : True",
        )
        problems = self.cwd / "small.json"
        problems.write_text(
            json.dumps(
                [
                    {
                        "id": "w",
                        "statement": "theorem wrongTry : True",
                        "difficulty": "easy",
                    },
                    {
                        "id": "r",
                        "statement": "theorem tREJECT_KERNEL : True",
                        "difficulty": "easy",
                    },
                ]
            )
        )
        args = (
            "--offline",
            "--model",
            "fixture",
            "--max-steps",
            "1",
            "--problems",
            problems,
        )
        self.cli("rl-data", *args, "--n-attempts", "2")
        out = self.cwd / "benchmark/train_grpo.jsonl"
        result = [json.loads(row) for row in out.read_text().splitlines()]
        self.assertEqual(result[0]["rewards"], [0, 1])
        self.assertEqual(result[0]["completions"], ["nope", "trivial"])
        self.assertEqual(result[1]["rewards"], [0, 0])
        before = out.read_text()
        self.cli("rl-data", *args, "--no-model", code=1)
        self.assertEqual(out.read_text(), before)
        self.cli("search", *args, "--no-hammers", "--beam", "3")
        results = json.loads((self.cwd / "benchmark/search_report.json").read_text())
        self.assertEqual(results[0]["diag_count"], 1)
        self.assertFalse(any(r["proved"] for r in results))
        self.cli("search", *args, "--limit", "1")
        self.assertTrue(
            json.loads((self.cwd / "benchmark/search_report.json").read_text())[0][
                "proved"
            ]
        )

    def test_concurrent_corpus_imports(self):
        out = self.cwd / "proofs.jsonl"
        out.write_text('{"id":"old"}')
        reports = []
        for i in range(8):
            report = self.cwd / f"{i}.json"
            entries = [
                {"id": key, "statement": f"theorem {key} : True"}
                for key in ("common", f"item{i}")
            ]
            report.write_text(json.dumps({"solved_ids": entries}))
            reports.append(report)

        def submit(report):
            self.cli("synth-lean", "--out", out, "--report", report)

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(submit, reports))
        ids = [json.loads(row)["id"] for row in out.read_text().splitlines()]
        self.assertCountEqual(ids, ["old", "common"] + [f"item{i}" for i in range(8)])
        out.write_text('{"id":"incomplete"')
        self.cli("synth-lean", "--out", out, "--report", reports[0], code=2)
        self.assertEqual(out.read_text(), '{"id":"incomplete"')

    def test_training_data(self):
        held = json.loads(
            (HERE.parents[1] / "benchmark/minif2f_test.json").read_text()
        )[0]
        report = self.cwd / "search.json"
        rows = [
            {"id": "s", "statement": "theorem simple : True := by sorry"},
            {"id": "h", "statement": "open Nat\n" + held["statement"]},
        ]
        report.write_text(
            json.dumps(
                {
                    "tactic": "prover_search",
                    "search_depth": 4,
                    "search_budget": 10,
                    "solved_ids": rows,
                }
            )
        )
        corpus = self.cwd / "corpus.jsonl"
        self.cli("synth-lean", "--report", report, "--out", corpus)
        self.cli("synth-lean", "--report", report, "--out", corpus)
        self.assertEqual(len(corpus.read_text().splitlines()), 2)
        new = self.cwd / "auto.json"
        new.write_text(
            json.dumps(
                {
                    "tactic": "automation",
                    "solved_ids": [
                        {
                            "id": "a",
                            "statement": "def x := 1\ntheorem easy : True := by sorry",
                            "tactic": "  trivial",
                        },
                        {
                            "id": "b",
                            "statement": "theorem shouldFail : True := by sorry",
                            "tactic": "COMPILE_ERROR",
                        },
                    ],
                }
            )
        )
        data = self.cwd / "sft.jsonl"
        self.cli(
            "datagen",
            "--corpus",
            corpus,
            "--report",
            report,
            "--report",
            new,
            "--out",
            data,
        )
        items = [json.loads(line) for line in data.read_text().splitlines()]
        self.assertEqual([i["id"] for i in items], ["s", "a", "b"])
        self.assertIn(
            "set_option prover_search.budget 10\n  prover_search 4", items[0]["output"]
        )
        self.assertEqual(items[1]["instruction"], "def x := 1\ntheorem easy : True")
        self.cli(
            "datagen", "--corpus", corpus, "--report", new, "--out", corpus, code=2
        )
        self.cli(
            "finetune",
            "--prepare",
            "--sft",
            data,
            "--chat",
            "rows.jsonl",
            "--launcher",
            "training.sh",
        )
        self.assertEqual(len((self.cwd / "rows.jsonl").read_text().splitlines()), 3)
        self.assertTrue((self.cwd / "training.sh").stat().st_mode & 0o100)
        self.cli("finetune", "--prepare", "--sft", data)
        self.assertTrue(
            (self.cwd / "benchmark/finetune_lora.sh").stat().st_mode & 0o100
        )
        self.cli(
            "finetune",
            "--fidelity",
            "--chat",
            "rows.jsonl",
            "--chat-out",
            "passed.jsonl",
            "--timeout",
            "20",
        )
        self.assertEqual(len((self.cwd / "passed.jsonl").read_text().splitlines()), 2)
        self.cli("finetune", "--fidelity")
        result = json.loads((self.cwd / "benchmark/fidelity_report.json").read_text())
        self.assertEqual(result["certified"], 2)
        self.assertEqual(result["failed_ids"], ["b"])
        self.assertEqual(
            len(
                (self.cwd / "benchmark/train_chat_fidelity.jsonl")
                .read_text()
                .splitlines()
            ),
            2,
        )

    def test_templates(self):
        out = self.cwd / "examples.jsonl"
        self.cli("synth-lean", "--templates", "--out", out, "--parallel", "4")
        templates = json.loads((HERE.parent / "templates.json").read_text())
        self.assertEqual(
            [json.loads(line) for line in out.read_text().splitlines()],
            [dict(t, tactic="prover_finish") for t in templates],
        )

    def test_contracts(self):
        path = self.cwd / "calc.py"
        source = (
            "def diff(x:int, y:int)->int:\n    a = x+y\n    b = x-y\n    return a*b"
        )
        path.write_text(source)
        run = json.loads(self.cli("verify-function", path, "--spec", "x*x-y*y").stdout)
        self.assertEqual(run["status"], "verified translation")
        self.assertIn("let v3 : Int := (v0 - v1)", run["lean"])
        wrong = json.loads(
            self.cli("verify-function", path, "--spec", "x*x+y*y", code=1).stdout
        )
        self.assertEqual(wrong["status"], "counterexample")
        self.assertEqual(wrong["inputs"], {"x": 0, "y": 1})
        self.assertEqual((wrong["actual"], wrong["expected"]), (-1, 1))
        path.write_text("def f(x:int)->int: return 999999999*999999999*999999999")
        large = self.cli("verify-function", path, "--spec", "x", code=1)
        self.assertEqual(json.loads(large.stdout)["actual"], 999999999**3)
        for bad in ("x//2", "x**2", "x and y", "f(x)", "True", "x\nf(0)"):
            path.write_text("def f(x:int)->int: return " + bad)
            invalid = self.cli("verify-function", path, "--spec", "x", code=2)
            self.assertEqual(json.loads(invalid.stdout)["status"], "invalid input")

    def test_tactic_ranker(self):
        corpus = self.cwd / "input.jsonl"
        out = self.cwd / "rank.json"
        examples = [
            ("theorem t1 (x : Nat) : x + 0 = x", "rfl"),
            ("theorem t2 (a b : Nat) : a + b = b + a", "omega"),
            ("theorem t3 (x : Int) : 0 + x = x", "simp"),
            ("theorem t4 (x : Int) : x - x = 0", "simp"),
            ("theorem t5 (x : Nat) : x * 1 = x", "simp"),
            ("theorem duplicate (y : ℕ) : y+0=y", "simp"),
            ("theorem reject (a : Int) : a = a", "sorry"),
            ("theorem reject (x : Nat) : x = x\n#eval 1", "rfl"),
        ]
        corpus.write_text(
            "".join(
                json.dumps({"statement": s, "tactic": t}) + "\n" for s, t in examples
            )
        )
        train = ("tactic-ranker", "train", corpus, "--out", out)
        result = json.loads(self.cli(*train).stdout)
        self.assertEqual(
            (result["train"], result["held_out"], result["skipped"]), (4, 1, 3)
        )
        self.assertEqual(
            result["verified_batch_sha256"],
            "5a1b9221fdce06c94228d9daf25c374ca760abe8fd13cc5fb08e47e74fc45c52",
        )
        self.cli(*train, code=2)
        goal = "theorem t (z : Nat) : z + 1 = 1 + z"
        answer = json.loads(self.cli("tactic-ranker", "suggest", out, goal).stdout)
        self.assertEqual(answer["tactics"], ["simp", "omega", "rfl"])
        line = json.dumps({"statement": goal}) + "\n"
        result = self.cli("tactic-ranker", "serve", out, data=line + "[]\n" + line)
        a, b, c = map(json.loads, result.stdout.splitlines())
        self.assertTrue(a == c == answer and not b["ok"] and not a["verified"])
        self.file.write_text("theorem rankGoal (x : Nat) : x + 0 = x := by sorry")
        check = self.cli(
            "compare-search", self.file, "--ranker", out, "--attempts", "2", code=2
        )
        self.assertIn("training overlap", check.stderr + check.stdout)

    def test_inbox(self):
        import hashlib

        d = self.cwd / "inbox"
        d.mkdir()
        (d / "session.json").write_text(
            json.dumps({"schema_version": "1", "kind": "lean-prover-inbox"})
        )
        self.assertFalse(
            json.loads(self.cli("inbox", d, "--wait", "0").stdout)["pending"]
        )
        turn = "a" * 32
        self.file.write_text("theorem t : True := by sorry\n")
        base = self.file.read_text()
        h = hashlib.sha256(base.encode()).hexdigest()
        brief = {
            "path": self.file.name,
            "line": 1,
            "local_check": True,
            "source": base,
            "base_sha256": h,
        }
        item = {
            "turn": turn,
            "schema_version": "1",
            "question": "Can you fill this?",
            "brief": brief,
        }
        path = d / f"question-{turn}.json"
        path.write_text(json.dumps(item))
        self.assertEqual(json.loads(self.cli("inbox", d).stdout)["turn"], turn)
        args = ("reply", d, turn)
        self.cli(*args, "--message", "unsafe\u202e", code=1)
        candidate = {
            "path": self.file.name,
            "source": base.replace("sorry", "simp"),
            "base_sha256": "0" * 64,
        }
        self.cli(
            *args,
            "--message",
            "test",
            "--candidate",
            "-",
            data=json.dumps(candidate),
            code=1,
        )
        self.cli(*args, "--search", "beam", "--attempts", "1", "--seed", "fail", code=1)
        self.assertFalse((d / f"answer-{turn}.json").exists())
        run = self.cli(*args, "--search", "beam", "--seed", "fail", "--seed", "trivial")
        self.assertTrue(json.loads(run.stdout)["verified"])
        self.assertEqual(self.file.read_text(), base)
        answered = json.loads(self.cli("inbox", d, "--turn", turn).stdout)
        self.assertIn("trivial", answered["answer"]["candidate"]["source"])
        self.assertFalse(answered["pending"])
        self.cli(*args, "--message", "again", code=1)
        link = d / ("question-" + "b" * 32 + ".json")
        link.symlink_to(path)
        self.assertIn("regular file", self.cli("inbox", d, code=1).stdout)

    def test_inbox_concurrent_replies(self):
        d = self.cwd / "local"
        d.mkdir()
        (d / "session.json").write_text(
            json.dumps({"schema_version": "1", "kind": "lean-prover-inbox"})
        )
        turn = "1" * 32
        (d / f"question-{turn}.json").write_text(
            json.dumps(
                {
                    "turn": turn,
                    "schema_version": "1",
                    "question": "Which tactic?",
                    "brief": {},
                }
            )
        )
        replies = [
            subprocess.Popen(
                [BINARY, "reply", d, turn, "--message", text],
                cwd=self.cwd,
                env=self.env,
                stdout=subprocess.PIPE,
                text=True,
            )
            for text in ("simp", "trivial")
        ]
        results = [json.loads(p.communicate(timeout=10)[0]) for p in replies]
        self.assertEqual(sum(r["ok"] for r in results), 1)
        answer = json.loads((d / f"answer-{turn}.json").read_text())
        self.assertEqual(answer["message"], "simp" if results[0]["ok"] else "trivial")

    def test_leaderboard(self):
        bench = self.cwd / "small.json"
        rows = [
            {"id": "easy", "difficulty": "trivial", "statement": "theorem t : True"},
            {
                "id": "hard",
                "difficulty": "hard",
                "statement": "theorem tUNRESOLVED : True",
            },
        ]
        bench.write_text(json.dumps(rows))
        board = self.cwd / "leaderboard.json"
        args = (
            "leaderboard",
            "--problems",
            bench,
            "--no-record",
            "--no-model",
            "--name",
            "native",
        )
        self.assertIn("empty", self.cli(*args).stdout)
        self.cli(*args, "--run", "--results", "web.json")
        self.assertEqual(json.loads((self.cwd / "web.json").read_text())["score"], 1)
        self.cli(*args, "--run", "--parallel", "2")
        first = json.loads(board.read_text())
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]["result_version"], 2)
        self.assertEqual(first[0]["tiers"]["trivial"]["proved"], 1)
        self.cli(*args, "--run", "--max-steps", "5")
        self.assertIn("max_steps", self.cli(*args, "--show").stdout)
        self.assertEqual(len(json.loads(board.read_text())), 2)
        before = board.read_text()
        rows[1]["statement"] = "theorem CRASH : True"
        bench.write_text(json.dumps(rows))
        self.assertIn("statements", self.cli(*args, "--show").stdout)
        self.cli(*args, "--run", code=1)
        self.assertEqual(board.read_text(), before)
        board.write_text("corrupt")
        self.cli(*args, "--run", code=2)
        self.assertEqual(board.read_text(), "corrupt")

    def test_local_backend(self):
        self.cli("local", "configure", "--url", "http://example.com/", code=2)
        self.cli(
            "local",
            "configure",
            "--url",
            "http://127.0.0.1:20001/v1/",
            "--model",
            "model-a",
            "--key",
            "-",
            data="fixture-key\n",
        )
        config = self.cwd / ".prover"
        snapshot = config / "state/llama.cpp.json"
        store = config / "credentials"
        self.assertNotIn("fixture-key", snapshot.read_text())
        self.assertEqual(store.stat().st_mode & 0o777, 0o600)
        result = self.cli("local", "doctor", "--json")
        self.assertEqual(json.loads(result.stdout)["models"], ["model-a", "model-b"])
        self.cli("local", "use", "--model", "model-a")
        run = self.cli("ask", "theorem tUNRESOLVED : True", "--no-record", "--offline")
        self.assertEqual(json.loads(run.stdout)["provider"]["name"], "llama.cpp")
        self.cli(
            "ask", "theorem tUNRESOLVED : True", "--no-model", "--no-record", code=1
        )
        self.cli("local", "configure", "--url", "http://localhost:20002")
        self.cli("local", "status", "--json")
        before = store.read_text()
        store.write_text("damaged")
        self.cli("local", "reset", code=2)
        self.assertTrue(snapshot.exists())
        store.write_text(before)
        self.cli("local", "reset")
        self.assertFalse(snapshot.exists())
        self.assertEqual(json.loads(store.read_text()), {})

    def test_chat(self):
        (self.cwd / "Chat.lean").write_text("theorem t : True := by sorry\n")
        args = (
            "code",
            "--offline",
            "--session-id",
            "talk",
            "--json",
            "--model",
            "sample",
        )
        reply = json.loads(self.cli(*args, "-", data="chatCheck").stdout)
        self.assertEqual(reply["answer"], "I checked it.")
        self.assertEqual(reply["tokens"], 20)
        self.assertEqual(reply["tools"][0]["name"], "check_file")
        self.assertFalse(reply["tools"][0]["ok"])
        transcript = self.cwd / ".prover/chats/talk.jsonl"
        self.assertEqual(transcript.stat().st_mode & 0o777, 0o600)
        messages = list(map(json.loads, transcript.read_text().splitlines()))
        self.assertEqual(messages[0]["cwd"], str(self.cwd))
        self.assertEqual(
            [m["role"] for m in messages[1:]],
            ["user", "assistant", "toolResult", "assistant"],
        )
        self.assertEqual(messages[2]["content"][0]["id"], messages[3]["toolCallId"])
        self.assertEqual(messages[2]["stopReason"], "toolUse")
        self.assertEqual(messages[3]["toolName"], "check_file")
        before = transcript.read_bytes()
        result = self.cli(
            "chat",
            "--offline",
            "--model",
            "sample",
            "--continue",
            data="chatContinue\n/quit\n",
        )
        self.assertIn("talk", result.stdout)
        self.assertIn("I remember.", result.stdout)
        self.assertTrue(transcript.read_bytes().startswith(before))
        other = self.cwd / "other"
        other.mkdir()
        fail = self.cli(*args, "--cwd", other, "test", code=2)
        self.assertIn("different project", json.loads(fail.stdout)["error"])
        self.cli("code", "task", "--session-id", "../a", "--model", "sample", code=2)
        self.cli("code", "task", "--no-model", "--json", code=2)

    def test_chat_tool_limits(self):
        file = self.cwd / "Chat.lean"
        original = "theorem t : True := by sorry\n"
        file.write_text(original)
        args = ("code", "--offline", "--model", "sample", "--json", "--no-record")
        result = self.cli(*args, "chatFill", "--max-turns", "1", code=1)
        data = json.loads(result.stdout)
        self.assertIn("limit", data["error"])
        self.assertIn("simp", data["tools"][0]["proposal"]["source"])
        self.assertFalse(data["tools"][0]["written"])
        self.assertEqual(file.read_text(), original)
        result = self.cli(*args, "chatOutside")
        self.assertIn("outside", json.loads(result.stdout)["tools"][0]["error"])
        self.assertFalse((self.cwd / ".prover/chats").exists())

    def coding_call(self, name, arguments, **environment):
        request = json.dumps({"tool": name, "arguments": arguments})
        result = self.cli(
            "code",
            "--offline",
            "--model",
            "sample",
            "--json",
            "--no-record",
            "chatCall " + request,
            env={**self.env, **environment},
        )
        row = json.loads(result.stdout)
        self.assertEqual(row["tools"][0]["name"], name)
        return json.loads(row["answer"])

    def test_chat_file_tools(self):
        from hashlib import sha256

        data = b"first\r\nsecond\r\nthird\r\n"
        target = self.cwd / "doc.txt"
        target.write_bytes(data)
        target.chmod(0o640)
        read = self.coding_call("read", {"path": "doc.txt", "offset": 1})
        self.assertEqual(read["content"], "second\r\nthird\r\n")
        self.assertFalse(read["truncated"])
        self.assertEqual(read["base_sha256"], sha256(data).hexdigest())
        arguments = {
            "path": "doc.txt",
            "base_sha256": read["base_sha256"],
            "edits": [
                {"old_string": "second\nthird", "new_string": "β\nγ"},
                {"old_string": "first", "new_string": "α"},
            ],
        }
        self.assertIn("permission", self.coding_call("edit", arguments)["error"])
        self.assertEqual(target.read_bytes(), data)
        grant = {"PROVER_PERMISSION_MODE": "auto"}
        result = self.coding_call("edit", arguments, **grant)
        self.assertTrue(result["written"])
        self.assertFalse(result["verified"])
        self.assertEqual(target.read_bytes(), "α\r\nβ\r\nγ\r\n".encode())
        self.assertEqual(target.stat().st_mode & 0o777, 0o640)
        self.assertIn("changed", self.coding_call("edit", arguments, **grant)["error"])
        write = {"path": "new folder/notes.txt", "content": "hello λ\n"}
        self.assertIn("permission", self.coding_call("write", write)["error"])
        self.assertFalse((self.cwd / "new folder").exists())
        self.assertTrue(self.coding_call("write", write, **grant)["written"])
        self.assertEqual((self.cwd / write["path"]).read_text(), write["content"])

    def test_chat_file_isolation(self):
        (self.cwd / "link").symlink_to(self.cwd / "lean", target_is_directory=True)
        for path in (
            ".env",
            ".env.local",
            ".prover/config",
            "../other",
            "/outside",
            "link/file",
        ):
            for name in ("read", "write"):
                call = {"path": path, "content": "value"}
                result = self.coding_call(name, call, PROVER_PERMISSION_MODE="auto")
                self.assertIn("error", result, (name, path))
        self.assertFalse((self.cwd / "lean/file").exists())
        self.assertFalse((self.cwd / ".env").exists())
        result = self.coding_call(
            "write",
            {"path": "preferences/permissions.json", "content": "{}"},
            PROVER_PERMISSION_MODE="auto",
            PROVER_CONFIG_DIR=str(self.cwd / "preferences"),
        )
        self.assertIn("private", result["error"])
        self.assertFalse((self.cwd / "preferences").exists())
        target = self.cwd / "sample.txt"
        target.write_text("repeat repeat")
        request = {"path": target.name, "old_string": "repeat", "new_string": "changed"}
        result = self.coding_call("edit", request, PROVER_PERMISSION_MODE="auto")
        self.assertIn("multiple", result["error"])
        self.assertEqual(target.read_text(), "repeat repeat")
        (self.cwd / ".prover").mkdir(exist_ok=True)
        policy = self.cwd / ".prover/permissions.json"
        policy.write_text(
            json.dumps(
                {
                    "mode": "auto",
                    "rules": {
                        "one": {
                            "tool": "write",
                            "pattern": "sample.txt",
                            "allow": False,
                        }
                    },
                }
            )
        )
        result = self.coding_call("write", {"path": target.name, "content": "two"})
        self.assertIn("denied", result["error"])
        self.assertEqual(target.read_text(), "repeat repeat")

    def test_chat_shell_approval(self):
        args = {"command": "printf approved"}
        self.assertIn("permission", self.coding_call("bash", args)["error"])
        self.assertIn(
            "permission",
            self.coding_call("bash", args, PROVER_PERMISSION_MODE="auto")["error"],
        )
        (self.cwd / ".prover").mkdir(exist_ok=True)
        path = self.cwd / ".prover/permissions.json"
        rules = {
            "mode": "ask",
            "rules": {
                "one": {"tool": "bash", "pattern": args["command"], "allow": True}
            },
        }
        path.write_text(json.dumps(rules))
        result = self.coding_call("bash", args)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["content"], "approved")
        self.assertEqual(result["exit_code"], 0)
        other = self.coding_call("bash", {"command": "printf approved-too"})
        self.assertIn("permission", other["error"])
        rules["rules"]["two"] = {"tool": "bash", "pattern": "approved", "allow": False}
        path.write_text(json.dumps(rules))
        self.assertIn("denied", self.coding_call("bash", args)["error"])

    def test_chat_command_results(self):
        (self.cwd / ".prover").mkdir()
        policy = self.cwd / ".prover/permissions.json"
        commands = ["exit 4", "sleep 3", "printf ok", "printf '%051205d' 1"]
        rules = {
            str(i): {"tool": "bash", "pattern": command, "allow": True}
            for i, command in enumerate(commands)
        }
        policy.write_text(json.dumps({"mode": "ask", "rules": rules}))
        failed = self.coding_call("bash", {"command": commands[0]})
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["exit_code"], 4)
        timeout = self.coding_call("bash", {"command": commands[1], "timeout": 1})
        self.assertIn("timed out after 1s", timeout["error"])
        short = self.coding_call("bash", {"command": commands[2], "timeout": 0})
        self.assertEqual(short["content"], "ok")
        long = self.coding_call("bash", {"command": commands[3]})
        self.assertTrue(long["truncated"])
        self.assertEqual(len(long["content"]), 51200)

    def test_chat_terminal_approval(self):
        import re
        import select

        primary, terminal = os.openpty()
        self.addCleanup(os.close, primary)
        with subprocess.Popen(
            [BINARY, "chat", "--model", "sample", "--offline", "--no-record"],
            cwd=self.cwd,
            env=self.env,
            stdin=terminal,
            stdout=terminal,
            stderr=subprocess.PIPE,
        ) as proc:
            os.close(terminal)

            def wait_for(marker):
                deadline = time.monotonic() + 8
                data = bytearray()
                while marker not in data:
                    self.assertLess(time.monotonic(), deadline, data[-200:])
                    if select.select([primary], [], [], 0.1)[0]:
                        data.extend(os.read(primary, 8192))
                return bytes(data)

            def request(tool, args, approve, intervene=None):
                line = json.dumps({"tool": tool, "arguments": args})
                os.write(primary, ("chatCall " + line + "\n").encode())
                prompt = wait_for(b"Any other input cancels.")
                self.assertIn(("Requested " + tool).encode(), prompt)
                code = re.search(rb"Type (allow [0-9]+) to approve", prompt)
                self.assertIsNotNone(code)
                if intervene:
                    intervene()
                os.write(primary, (code[1] if approve else b"no") + b"\n")
                return wait_for(b"> ")

            try:
                wait_for(b"> ")
                target = self.cwd / "notes.txt"
                write = {"path": target.name, "content": "first"}
                self.assertIn(b"cancelled", request("write", write, False))
                self.assertFalse(target.exists())
                self.assertIn(b'"written":true', request("write", write, True))
                self.assertEqual(target.read_text(), "first")
                edit = {
                    "path": target.name,
                    "old_string": "first",
                    "new_string": "next",
                }
                reply = request(
                    "edit", edit, True, lambda: target.write_text("changed")
                )
                self.assertIn(b"changed before writing", reply)
                self.assertEqual(target.read_text(), "changed")
                shell = {"command": "printf done"}
                self.assertIn(b"cancelled", request("bash", shell, False))
                self.assertIn(b'"content":"done"', request("bash", shell, True))
                os.write(primary, b"/quit\n")
                self.assertEqual(proc.wait(timeout=5), 0)
                self.assertEqual(proc.stderr.read(), b"")
            finally:
                if proc.poll() is None:
                    proc.kill()

    def test_chat_shared_history(self):
        import fcntl

        folder = self.cwd / ".prover/chats"
        folder.mkdir(parents=True)
        target = folder / "earlier.jsonl"
        records = [
            {"cwd": str(self.cwd), "started": "2026-05-07T00:00:00+0000"},
            {"role": "user", "content": "old"},
            {"role": "compactionSummary", "summary": "Summary", "tokensBefore": 100},
            {"role": "user", "content": [{"type": "text", "text": "check"}]},
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "I checked it."}],
            },
            {
                "role": "toolResult",
                "toolCallId": "orphan",
                "toolName": "read",
                "content": [{"type": "text", "text": "ignored"}],
            },
        ]
        target.write_text("".join(json.dumps(r) + "\n" for r in records))
        before = target.read_bytes()
        args = (
            "code",
            "--offline",
            "--continue",
            "--json",
            "--model",
            "sample",
            "chatContinue",
        )
        with target.open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertIn(
                "exclusively", json.loads(self.cli(*args, code=2).stdout)["error"]
            )
        self.assertEqual(target.read_bytes(), before)
        answer = json.loads(self.cli(*args).stdout)
        self.assertEqual(answer["session_id"], "earlier")
        self.assertEqual(answer["answer"], "I remember.")
        self.assertTrue(target.read_bytes().startswith(before))
        self.assertEqual(len(target.read_text().splitlines()), len(records) + 2)

    def test_project_workers_and_control(self):
        manifest = self.cwd / "tasks.json"
        manifest.write_text(
            json.dumps(
                [
                    {"id": "both", "statement": "theorem a : True ∧ True"},
                    {
                        "id": "last",
                        "statement": "theorem z : True",
                        "depends_on": ["both"],
                    },
                ]
            )
        )
        control = self.cwd / "control.json"
        log = self.cwd / "events.jsonl"
        command = (
            "project",
            manifest,
            "--workers",
            "2",
            "--decompose",
            "--control",
            control,
            "--events",
            log,
        )
        plan = json.loads(self.cli(*command, "--plan").stdout)
        self.assertEqual(plan["tasks"][2]["parts"], ["both/part-1", "both/part-2"])
        self.assertFalse(log.exists())
        control.write_text('{"pause":true}')
        paused = json.loads(self.cli(*command, code=1).stdout)
        self.assertTrue(
            paused["paused"] and all(x["status"] == "paused" for x in paused["tasks"])
        )
        control.write_text('{"cancel":["both/part-1"]}')
        cancelled = json.loads(self.cli(*command, "--resume", code=1).stdout)
        self.assertEqual(
            [t["status"] for t in cancelled["tasks"]],
            ["cancelled", "verified", "blocked", "blocked"],
            cancelled,
        )
        control.write_text("{}")
        run = json.loads(self.cli(*command, "--resume").stdout)
        self.assertTrue(run["complete"])
        self.assertIn("constructor\n  · simp\n  · simp", run["tasks"][2]["proof"])
        events = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(events[-1]["status"], "verified")
        self.assertEqual(events[-1]["id"], "last")
        skip = json.loads(
            self.cli(
                *command, "--resume", "--skip", "both", "--skip", "last", code=1
            ).stdout
        )
        self.assertEqual(skip["tasks"][-1]["status"], "cancelled")
        self.cli(*command, "--resume", "--skip", "typo", code=2)

    def test_login_provider_clients(self):
        for provider, program, route, tokens in [
            ("openai-codex", "codex", "openai-codex", 13),
            ("anthropic", "claude", "claude-cli", 11),
            ("github-copilot", "copilot", "github-copilot", 0),
        ]:
            with self.subTest(provider=provider):
                (self.cwd / "bin" / program).symlink_to(HERE / "toolchain.py")
                result = self.cli("login", provider)
                self.assertIn(f"{program} login fixture", result.stdout)
                self.assertIn(f"signed in to {provider}", result.stdout)
                self.assertIn(f"--provider {route}", result.stdout)
                blocked = self.cli("login", provider, "--offline", code=1)
                self.assertNotIn("login fixture", blocked.stdout)
                args = (
                    "code",
                    "TestTask",
                    "--model",
                    "sample",
                    "--provider",
                    route,
                    "--no-record",
                    "--json",
                )
                reply = json.loads(self.cli(*args).stdout)
                self.assertEqual(reply["answer"], f"{program} replied")
                self.assertEqual(reply["tokens"], tokens)
                self.cli(*args, "--offline", code=2)
        (self.cwd / "cancel").touch()
        denied = self.cli("login", "anthropic", code=1)
        self.assertNotIn("signed in", denied.stdout)
        self.cli("login", "other", code=2)

    def test_login_endpoint_scope(self):
        state = self.cwd / ".prover/provider-keys.json"
        env = {k: v for k, v in self.env.items() if k != "OPENAI_API_KEY"}
        self.cli("login", "openai", "--key", "-", data="fixture-key\n", env=env)
        self.assertEqual(state.stat().st_mode & 0o777, 0o600)
        args = ("providers", "--models", "openai", "--json")
        self.assertIn("model-a", self.cli(*args, env=env).stdout)
        elsewhere = {**env, "OPENAI_BASE_URL": "http://localhost:20002"}
        self.assertEqual(
            json.loads(self.cli(*args, env=elsewhere, code=1).stdout)["models"], []
        )
        self.cli("login", "openai", "--key", "fixture-key", env=env, code=2)
        state.write_text("damaged")
        self.cli("login", "openai", "--key", "-", data="fixture-key\n", env=env, code=2)
        self.assertEqual(state.read_text(), "damaged")

    def test_update_cache_and_installer(self):
        state = self.cwd / ".prover/releases.json"
        invocation = self.cwd / "invocation.json"
        for name in ["uv", "pipx"]:
            (self.cwd / "bin" / name).symlink_to(HERE / "toolchain.py")
        self.cli("update", "--offline", code=1)
        self.assertFalse(state.exists())
        new = self.cli("update", "--check")
        self.assertIn("0.1.0 -> 1.10.3", new.stdout)
        self.assertEqual(state.stat().st_mode & 0o777, 0o600)
        self.assertFalse(invocation.exists())
        self.assertIn("1.10.3", self.cli("update", "--offline").stdout)
        self.cli("update", "--check", "--offline", code=1)
        self.cli("update", "--install", "--offline", code=1)
        self.cli("update", "--install", "--version", "1 ; other", code=2)
        self.assertFalse(invocation.exists())
        self.cli("update", "--install", "--version", "0.2.3")
        args = json.loads(invocation.read_text())
        self.assertEqual(args[:4], ["uv", "pip", "install", "--python"])
        self.assertEqual(args[-2:], ["--upgrade", "lean-prover==0.2.3"])
        (self.cwd / "bin/uv").unlink()
        self.cli("update", "--install")
        self.assertEqual(
            json.loads(invocation.read_text()), ["pipx", "upgrade", "lean-prover"]
        )
        (self.cwd / "fail-install").touch()
        self.cli("update", "--install", "--version", "0.3", code=1)
        self.assertEqual(
            json.loads(invocation.read_text()),
            ["pipx", "install", "--force", "lean-prover==0.3"],
        )
        fresh = {
            "package": "lean-prover",
            "checked_at": time.time(),
            "latest_version": "0.1.0",
        }
        state.write_text(json.dumps(fresh))
        self.assertIn("up to date", self.cli("update", "--offline").stdout)
        for updates in (
            {"package": "different"},
            {"checked_at": 0},
            {"checked_at": time.time() + 7200},
        ):
            state.write_text(json.dumps({**fresh, **updates}))
            self.cli("update", "--offline", code=1)

    def test_unknown_flag_does_not_print_its_value(self):
        error = self.cli("ask", "--key=fixture-key", code=2).stderr
        self.assertIn("unknown option --key", error)
        self.cli("local", "-k=fixture-key", code=2)

    def test_price_snapshot_and_override(self):
        name = "gpt-4o-mini-2024-10-31"
        args = (
            "ask",
            "theorem tUNRESOLVED : True",
            "--model",
            name,
            "--max-steps",
            "1",
            "--offline",
            "--no-record",
        )
        result = json.loads(self.cli(*args).stdout)
        self.assertEqual(result["pricing_status"], "estimated")
        self.assertAlmostEqual(
            result["cost_usd"], (7 * 0.15 + 3 * 0.60) / 1_000_000, 12
        )
        store = self.cwd / ".prover"
        store.mkdir(exist_ok=True)
        (store / "models.json").write_text(
            json.dumps(
                {
                    "profiles": [
                        {
                            "name": name,
                            "provider": "openai",
                            "cost_in": 1.0,
                            "cost_out": 2.0,
                        }
                    ]
                }
            )
        )
        self.assertAlmostEqual(
            json.loads(self.cli(*args).stdout)["cost_usd"], 13 / 1_000_000, 12
        )

    def test_settings_precedence(self):
        config = self.cwd / "user"
        config.mkdir()
        workspace = self.cwd / ".prover"
        workspace.mkdir()
        env = {**self.env, "PROVER_CONFIG_DIR": str(config)}
        repo = self.cwd / ".prover.json"
        repo.write_text(
            '{"workers":2,"max_steps":9,"quiet":true,"provider":"ignored","permission_mode":"yolo"}'
        )

        def settings(**extra):
            return self.cli(
                "tui", "--no-model", env={**env, **extra}, data="/settings\n/quit\n"
            ).stdout

        self.assertIn("Workers  2", settings())
        override = self.cwd / "other.json"
        override.write_text('{"workers":8,"max_steps":6,"provider":"ignored"}')
        self.assertIn("Workers  8", settings(PROVER_PROJECT_CONFIG=str(override)))
        self.assertIn("Proof steps  6", settings(PROVER_PROJECT_CONFIG=str(override)))
        self.assertIn("Proof steps  9", settings())
        self.assertIn("Proof steps  20", settings(PROVER_TRUST="never"))
        (config / "settings.json").write_text('{"workers":3,"max_steps":10}')
        self.assertIn("Workers  3", settings())
        (workspace / "settings.json").write_text('{"workers":4,"max_steps":999999}')
        self.assertIn("Workers  4", settings())
        self.assertIn("Proof steps  10", settings())
        self.assertIn("Workers  5", settings(PROVER_WORKERS="5"))
        self.assertIn("Workers  3", settings(PROVER_TRUST="never"))
        args = ("bench", "--no-model", "--no-record", "--limit", "1")
        self.assertNotIn("add_comm_nat", self.cli(*args, env=env).stdout)
        self.assertIn(
            "add_comm_nat", self.cli(*args, env={**env, "PROVER_QUIET": "0"}).stdout
        )

    def test_proof_usage(self):
        sessions = self.cwd / ".prover/sessions"
        sessions.mkdir(parents=True)
        legacy = sessions / "first-Old.jsonl"
        legacy.write_text(
            '{"event":"llm_response","prompt_tokens":7,"completion_tokens":3,"cost_usd":0.000013}\n'
            '{"event":"result","tokens":10,"model_calls":1,"proved":true}\n'
        )
        single = self.cli("usage", "old").stdout
        self.assertIn("1 model calls, 10 tokens", single)
        self.assertIn("USD 0.000013 (estimated)", single)
        self.assertIn("Prompt tokens: 7", single)
        self.assertIn("Completion tokens: 3", single)
        (sessions / "new.jsonl").write_text(
            '{"event":"result","tokens":4,"model_calls":2,"pricing_status":"unknown_price","cost_usd":null}\n'
        )
        combined = self.cli("usage", "ALL").stdout
        self.assertIn("2 sessions, 1 proved, 3 model calls, 14 tokens", combined)
        self.assertIn("Estimated cost: unknown (partial)", combined)

    def test_cost_budget(self):
        manifest = self.cwd / "tasks.json"
        manifest.write_text(
            json.dumps(
                [
                    {"id": s, "statement": f"theorem {s}UNRESOLVED : True"}
                    for s in ("aaa", "bbb")
                ]
            )
        )
        args = (
            "project",
            manifest,
            "--workers",
            "2",
            "--model",
            "sample",
            "--offline",
            "--cost-budget-usd",
        )
        self.cli(*args, "-1", code=2)
        unknown = json.loads(self.cli(*args, "1", code=1).stdout)
        self.assertEqual(unknown["termination"], "unknown_price")
        self.assertEqual(unknown["budget"]["model_calls"], 0)
        profiles = self.cwd / ".prover/models.json"
        profiles.parent.mkdir(exist_ok=True)
        profiles.write_text(
            json.dumps(
                {
                    "profiles": [
                        {
                            "name": "sample",
                            "provider": "openai",
                            "cost_in": 1,
                            "cost_out": 2,
                        }
                    ]
                }
            )
        )
        reserved = json.loads(
            self.cli(
                *args, "0.000013", "--reserve-input", "--out", "reserved.json", code=1
            ).stdout
        )
        self.assertEqual(reserved["termination"], "cost_budget")
        self.assertEqual(reserved["budget"]["model_calls"], 0)
        limited = json.loads(
            self.cli(*args, "0.000013", "--out", "limited.json", code=1).stdout
        )
        self.assertEqual(limited["termination"], "cost_budget")
        self.assertEqual(limited["budget"]["model_calls"], 1)
        self.assertAlmostEqual(limited["budget"]["cost_usd"], 0.000013)
        result = json.loads(self.cli(*args, "0.000026", "--out", "full.json").stdout)
        self.assertTrue(result["complete"])
        self.assertAlmostEqual(result["budget"]["cost_usd"], 0.000026)

    def test_project_budget_and_traces(self):
        manifest = self.cwd / "tasks.json"
        manifest.write_text(
            json.dumps(
                [
                    {"id": "one", "statement": "theorem aUNRESOLVED : True"},
                    {"id": "two", "statement": "theorem bUNRESOLVED : True"},
                ]
            )
        )
        command = (
            "project",
            manifest,
            "--workers",
            "2",
            "--model",
            "sample",
            "--offline",
            "--max-steps",
            "3",
        )
        run = json.loads(self.cli(*command, "--max-model-calls", "1", code=1).stdout)
        self.assertEqual(run["termination"], "max_model_calls")
        self.assertEqual(run["budget"]["model_calls"], 1)
        self.assertEqual(run["total_tokens"], 10)
        run = json.loads(
            self.cli(
                *command, "--token-budget", "10", "--out", "token.json", code=1
            ).stdout
        )
        self.assertEqual(run["termination"], "token_budget")
        manifest.write_text(
            json.dumps([{"id": "a", "path": self.file.name, "split": "train"}])
        )
        out = self.cwd / "traces.jsonl"
        self.cli("project", manifest, "--export-traces", out, "--out", "training.json")
        self.assertEqual(json.loads(out.read_text())["tactic"].strip(), "trivial")
        self.cli(
            "project",
            manifest,
            "--export-traces",
            out,
            "--out",
            "training.json",
            "--resume",
            code=2,
        )
        manifest.write_text(
            json.dumps([{"id": "a", "path": self.file.name, "split": "evaluation"}])
        )
        other = self.cwd / "empty.jsonl"
        self.cli(
            "project", manifest, "--export-traces", other, "--out", "evaluation.json"
        )
        self.assertEqual(other.read_text(), "")

    def test_version_link_and_annotations(self):
        from urllib.parse import unquote

        result = self.cli("version")
        self.assertEqual(result.stdout, "lean-prover 0.1.0\n")
        self.assertEqual(result.stderr, "")
        self.assertEqual(result.stdout, self.cli("--version").stdout)
        run = self.cli(
            "prove", "theorem t : True", "--no-record", "--no-model", "--link"
        )
        link = run.stdout.splitlines()[-1]
        self.assertTrue(link.startswith("https://live.lean-lang.org/#code="))
        self.assertIn("theorem t : True := by", unquote(link))
        self.assertIn("::notice file=", self.cli("check", self.file, "--github").stdout)
        self.file.write_text("theorem t : True := by sorry")
        self.assertIn(
            "::error file=", self.cli("check", self.file, "--github", code=1).stdout
        )

    def test_check(self):
        spec = self.cwd / "Spec.lean"
        spec.write_text("theorem t : True := by sorry\n")
        result = json.loads(
            self.cli("check", self.file.name, "--against", spec, "--json").stdout
        )
        self.assertTrue(result["ok"] and result["replayed"])
        self.assertEqual(result["theorems"][0]["name"], "t")
        self.assertIsNone(
            json.loads(self.cli("check", self.file, "--no-replay", "--json").stdout)[
                "replayed"
            ]
        )
        for source, kind in [
            ("theorem t : False := by trivial", "statement"),
            ("theorem u : True := by trivial", "missing"),
            ("theorem t : True := by sorry", "gap"),
            ("theorem t : True := by trivial -- UNEXPECTED_AXIOM", "axiom"),
            ("theorem t : True := by trivial -- REJECT_KERNEL", "kernel"),
            ("COMPILE_ERROR", "error"),
        ]:
            self.file.write_text(source)
            report = json.loads(
                self.cli("check", self.file, "--against", spec, "--json", code=1).stdout
            )
            self.assertEqual(report["findings"][0]["kind"], kind)

    def test_ask(self):
        for suffix, outcome, code in [
            ("", "verified", 0),
            ("UNRESOLVED", "unresolved", 1),
            ("REFUTED", "refuted", 1),
            ("MALFORMED", "error", 2),
            ("CRASH", "error", 2),
        ]:
            p = self.cli(
                "ask",
                "--offline",
                "--no-model",
                "--no-record",
                f"theorem t{suffix} : True",
                code=code,
            )
            result = json.loads(p.stdout)
            self.assertEqual(result["outcome"], outcome)
            self.assertEqual(result["proved"], not code)
            self.assertIsNone(result["session"])
        self.assertEqual(
            json.loads(self.cli("ask", "theorem tREJECT_KERNEL : True", code=1).stdout)[
                "outcome"
            ],
            "unresolved",
        )
        session = Path(
            json.loads(self.cli("ask", "theorem t : True").stdout)["session"]
        )
        self.assertEqual(session.stat().st_mode & 0o777, 0o600)
        self.assertIn("proved", self.cli("sessions").stdout)
        self.cli("export", session.stem, "-o", "transcript.md")
        self.assertIn("theorem t : True", (self.cwd / "transcript.md").read_text())
        self.cli("export", session, "--format", "html")
        self.assertIn("verified", session.with_suffix(".html").read_text())
        self.cli("export", session, "-o", session, code=2)

    def test_edits(self):
        original = "theorem t : True := by sorry\n"
        self.file.write_text(original)
        self.file.chmod(0o600)
        preview = self.cli("fill", self.file, "--no-model", "--dry-run", "--json")
        result = json.loads(preview.stdout)
        self.assertTrue(
            result["ok"]
            and result["check"]["replayed"]
            and result["whole_file_verified"]
        )
        self.assertEqual(result["gaps"][0]["status"], "filled")
        self.assertIn("by simp", result["text"])
        self.assertEqual(self.file.read_text(), original)
        self.cli("review", "-", "--apply", data=preview.stdout)
        self.assertEqual(self.file.read_text(), result["text"])
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        self.cli("review", "-", "--apply", data=preview.stdout, code=2)
        self.file.write_text(original)
        result["source"] = "theorem t : False := by trivial\n"
        self.cli("review", "-", "--apply", data=json.dumps(result), code=1)
        self.assertEqual(self.file.read_text(), original)
        self.cli("fill", f"{self.file}:1", "-o", "Out.lean")
        self.assertEqual((self.cwd / "Out.lean").read_text(), result["text"])
        self.assertEqual(self.file.read_text(), original)
        self.file.write_text("theorem tREJECT_KERNEL : True := by sorry\n")
        self.cli("fill", self.file, code=2)
        self.assertIn("sorry", self.file.read_text())

    def test_shorten_and_format(self):
        self.file.write_text("theorem t : True := by exact True.intro\n")
        self.cli("shorten", self.file)
        self.assertIn("by trivial", self.file.read_text())
        self.file.write_text("theorem t :  True := by trivial\n")
        report = json.loads(
            self.cli(
                "format",
                self.file,
                "--check",
                "--width",
                "80",
                "--declaration",
                "t",
                "--json",
                code=1,
            ).stdout
        )
        self.assertTrue(report["ok"] and not report["written"])
        self.assertIn("  True", self.file.read_text())

    def call(self, name, args, code=0):
        p = self.cli(
            "call",
            name,
            "-",
            "--offline",
            "--no-model",
            data=json.dumps(args),
            code=code,
        )
        return json.loads(p.stdout)

    def test_client_definitions(self):
        self.cli("connect", "mcp", "--workspace", self.file, code=2)
        schemas = {
            row["name"]: row["inputSchema"]
            for row in json.loads(self.cli("capabilities", "--json").stdout)["tools"]
        }
        for dialect in ("openai-tools", "responses-tools", "anthropic-tools"):
            items = json.loads(self.cli("connect", dialect).stdout)
            functions = [row.get("function", row) for row in items]
            self.assertEqual(
                {
                    row["name"]: row.get("parameters", row.get("input_schema"))
                    for row in functions
                },
                schemas,
            )
        for client, key in (
            ("mcp", "mcpServers"),
            ("cursor", "mcpServers"),
            ("claude", "mcpServers"),
            ("vscode", "servers"),
            ("opencode", "mcp"),
            ("acp", "agent_servers"),
        ):
            body = json.loads(self.cli("connect", client, "--offline").stdout)
            entry = body[key]["lean-prover"]
            command = entry.get("args", entry["command"])
            self.assertIn("--offline", command)
            self.assertIn("--no-model", command)
        self.assertIn("[mcp_servers.lean-prover]", self.cli("connect", "codex").stdout)

    def test_stdio(self):
        settings = json.loads(self.cli("connect", "mcp").stdout)["mcpServers"][
            "lean-prover"
        ]
        self.assertIn("--no-model", settings["args"])
        self.assertEqual(settings["command"], str(BINARY))
        check = self.cli("connect", "mcp", "--check-file", self.file.name, "--offline")
        self.assertTrue(json.loads(check.stdout)["verified"])
        batch = [
            {"method": "notifications/initialized"},
            {"method": "ping", "id": 1},
            {
                "method": "tools/call",
                "id": 2,
                "params": {"name": "problems", "arguments": {"difficulty": "easy"}},
            },
        ]
        p = self.cli("mcp", data="bad\n" + json.dumps(batch) + "\n")
        error, response = map(json.loads, p.stdout.splitlines())
        self.assertEqual(error["error"]["code"], -32700)
        self.assertEqual(len(response), 2)
        self.assertEqual(response[0]["result"], {})
        content = response[1]["result"]
        self.assertEqual(
            content["structuredContent"], json.loads(content["content"][0]["text"])
        )
        self.assertTrue(content["structuredContent"]["problems"])
        self.assertFalse(content["isError"])
        data = (
            "x" * (4194304 + 4)
            + '\n{"type":"get_state","id":3}\n[]\n{"type":"capabilities","id":"α"}'
        )
        big, state, invalid, capabilities = map(
            json.loads, self.cli("rpc", data=data).stdout.splitlines()
        )
        self.assertFalse(big["success"] or invalid["success"])
        self.assertEqual(state["id"], 3)
        self.assertEqual(capabilities["id"], "α")
        public = json.loads(self.cli("capabilities", "--json").stdout)["tools"]
        self.assertEqual(len(public), 22)
        restricted = {t["name"]: t for t in capabilities["tools"]}
        self.assertEqual(len(restricted), len(public))
        for tool in public:
            name = tool["name"]
            dynamic = restricted[name]
            effects = tool["effects"]
            if name in ("prove_theorem", "benchmark_score", "fill_gaps"):
                effects.remove("optional_model" if name == "fill_gaps" else "model")
                tool["_meta"]["effects"] = effects
                if name != "benchmark_score":
                    prop = tool["inputSchema"]["properties"]["use_model"]
                    prop.update(default=False, enum=[False])
            self.assertEqual(tool, dynamic)

    def test_tool_argument_contract(self):
        statement = {"statement": "theorem t : True"}
        result = self.call("prove_theorem", {**statement, "hint": "λ" * 20000})[
            "result"
        ]
        self.assertTrue(result["proved"])
        session_id = result["session"]
        self.assertNotIn("/", session_id)
        self.assertIn("result", self.cli("sessions", session_id, "--raw").stdout)
        self.call("prove_theorem", {**statement, "hint": "λ" * 20001}, code=2)
        self.call(
            "try_proofs", {"path": self.file.name, "line": 1, "proofs": [1]}, code=2
        )
        for item in (None, {"name": None}, {"name": "problems", "arguments": []}):
            self.call("workflow", {"steps": [item]}, code=2)
        model_args = json.dumps(
            {"statement": "theorem tUNRESOLVED : True", "max_steps": 1}
        )
        inherited = {**self.env, "PROVER_NO_SESSIONS": "1"}
        args = ("call", "prove_theorem", model_args, "--offline", "--model", "fixture")
        disabled = json.loads(self.cli(*args, env=inherited).stdout)["result"]
        self.assertIsNone(disabled["session"])
        self.assertEqual(disabled["model_calls"], 0)
        enabled = json.loads(self.cli(*args, "--use-model", env=inherited).stdout)[
            "result"
        ]
        self.assertEqual(enabled["model_calls"], 1)
        self.assertTrue(enabled["proved"])

    def test_authorized_fill_request(self):
        original = "theorem t : True := by sorry\n"
        self.file.write_text(original)
        args = {"path": self.file.name}
        request = {**args, "write": True}
        self.call("fill_gaps", request, code=2)
        self.assertEqual(self.file.read_text(), original)
        rules = self.cwd / ".prover/permissions.json"
        rules.parent.mkdir(exist_ok=True)
        policy = {
            "mode": "ask",
            "rules": {"trusted": {"tool": "fill_gaps", "allow": True}},
        }
        rules.write_text(json.dumps(policy))
        preview = self.call("fill_gaps", args)["result"]
        self.assertFalse(preview["written"])
        request["base_sha256"] = preview["base_sha256"]
        self.assertNotEqual(preview["source"], original)
        self.call("fill_gaps", {**request, "base_sha256": "invalid"}, code=2)
        policy["rules"]["editing"] = {"tool": "edit", "allow": False}
        rules.write_text(json.dumps(policy))
        self.call("fill_gaps", request, code=2)
        rules.write_text('{"mode":"auto"}')
        self.call(
            "workflow", {"steps": [{"name": "fill_gaps", "arguments": request}]}, code=2
        )
        refused = self.cli(
            "call",
            "fill_gaps",
            json.dumps(request),
            env={**self.env, "PROVER_TRUST": "never"},
            code=2,
        )
        self.assertIn("trusted", refused.stdout)
        self.assertEqual(self.file.read_text(), original)
        response = self.call("fill_gaps", request)["result"]
        self.assertTrue(response["written"] and response["check"]["ok"])
        self.assertEqual(self.file.read_text(), preview["source"])
        self.call("fill_gaps", request, code=2)

    def test_input_ranges(self):
        for tool, params in [
            ("prove_theorem", {"statement": "theorem x : True", "max_steps": 0}),
            (
                "prove_theorem",
                {"statement": "theorem x : True", "max_model_calls": 10001},
            ),
            ("fill_gaps", {"path": self.file.name, "token_budget": 10000001}),
            ("fill_gaps", {"path": self.file.name, "seconds": 7201}),
            ("find_lemmas", {"query": "symm", "limit": 31}),
        ]:
            self.assertIn("invalid argument", self.call(tool, params, code=2)["error"])
        self.call(
            "prove_theorem",
            {"statement": "theorem x : True", "max_steps": 101, "seconds": 7200},
        )
        self.call("fill_gaps", {"path": self.file.name, "max_steps": 101}, code=2)

    def test_paths_and_permissions(self):
        link = self.cwd / "outside.lean"
        link.symlink_to(HERE.parents[1] / "lean/src/Prover.lean")
        result = self.call("check_file", {"path": link.name}, 2)
        self.assertIn("outside workspace", result["error"])
        self.call("build_project", {"path": "."}, 2)
        self.call("fill_gaps", {"path": self.file.name, "write": True}, 2)
        self.call("problems", {"difficulty": "unknown"}, 2)
        config = self.cwd / ".prover"
        config.mkdir()
        policy = config / "permissions.json"
        policy.write_text(
            '{"mode":"auto","rules":{"x":{"tool":"read","pattern":"Test","allow":false}}}'
        )
        self.call("check_file", {"path": self.file.name}, 2)
        policy.write_text("{")
        self.call("problems", {}, 2)
        policy.write_text('{"mode":"auto","rules":{"x":{"tool":"edit","allow":false}}}')
        self.file.write_text("theorem t : True := by sorry\n")
        self.cli("fill", self.file, code=2)
        self.assertIn("sorry", self.file.read_text())

    def test_workspace_tools(self):
        args = {"path": self.file.name}
        proof = self.call("proof_steps", args)["result"]["proofs"][0]
        self.assertTrue(proof["finished"])
        self.assertEqual(proof["rows"][1]["code"], "trivial")
        self.assertTrue(self.call("diagnostics", args)["result"]["compiled"])
        self.assertFalse(
            self.call("diagnostics", {**args, "source": "COMPILE_ERROR"})["result"][
                "compiled"
            ]
        )
        self.file.write_text("theorem t : True := by sorry\n")
        args["line"] = 1
        attempted = self.call("try_proofs", {**args, "proofs": ["bad", "trivial"]})[
            "result"
        ]
        self.assertEqual([r["works"] for r in attempted["results"]], [False, True])
        searched = self.call(
            "try_proofs", {**args, "search": "beam", "proofs": ["trivial"]}
        )["result"]
        self.assertEqual(searched["termination"], "closed")
        self.assertIn("by trivial", searched["source"])
        flow = [
            {"name": "fill_gaps", "arguments": args},
            {
                "name": "review_patch",
                "arguments": {
                    "path": self.file.name,
                    "base_sha256": {"$ref": "0.base_sha256"},
                    "source": {"$ref": "0.source"},
                },
            },
        ]
        self.assertTrue(
            self.call("workflow", {"steps": flow})["result"]["value"][1]["ok"]
        )
        self.assertIn("sorry", self.file.read_text())
        self.call("workflow", {"steps": [{"name": "workflow"}]}, 2)
        self.call(
            "workflow", {"steps": [{"name": "problems", "arguments": {"$ref": "0"}}]}, 2
        )

    def test_status_and_init(self):
        self.cli("init", "--demo")
        self.cli("init", "--demo", code=2)
        example = self.cwd / "prover-demo"
        self.assertEqual(
            (example / "Demo/First.lean").read_text(),
            (example / "Spec/First.lean").read_text(),
        )
        self.cli("init", "--dir", "pinned")
        self.assertTrue(
            (self.cwd / "pinned/src/ProverSupport/ProverSupport.lean").exists()
        )
        built = self.cwd / ".lake/build/lib/lean"
        built.mkdir(parents=True)
        (built / "Test α.olean").touch()
        out = self.cwd / "map.html"
        report = json.loads(
            self.cli("status", ".", "--json", "--map", out, code=1).stdout
        )
        self.assertIn("data-uses='[0]'", out.read_text())
        self.assertIn("Test α.lean:2", out.read_text())
        self.assertNotIn("nodes", report)
        self.cli("status", "--map", self.file, code=2)
        self.assertEqual(report["gaps"][0]["needed_by"], ["u"])
        self.assertEqual(report["finished"], 0)

    def test_parallel_benchmark(self):
        problems = self.cwd / "problems.json"
        items = [
            {"id": str(i), "difficulty": "easy", "statement": f"theorem t{i} : True"}
            for i in range(5)
        ]
        problems.write_text(json.dumps(items))
        report = self.cwd / "internal.json"
        compact = self.cwd / "public.json"
        args = (
            "bench",
            "--problems",
            problems,
            "--report",
            report,
            "--results",
            compact,
            "--no-model",
            "--json",
            "--parallel",
            "2",
        )
        self.assertIn(
            "revision mismatch", self.cli(*args, "--set", "core", code=2).stderr
        )
        self.assertIn("invalid set", self.cli(*args, "--set", "../x", code=2).stderr)
        self.assertFalse(report.exists())
        preview = json.loads(self.cli(*args, "--limit", "3").stdout)
        self.assertEqual(preview["score"], 3)
        self.assertFalse(preview["complete"])
        self.assertEqual([r["id"] for r in preview["results"]], ["0", "1", "2"])
        self.assertEqual(preview["results"][0]["verification"], "lean")
        result = json.loads(self.cli(*args, "--start", "4", "--validate").stdout)
        self.assertTrue(result["complete"])
        self.assertTrue(
            all(r["verification"] == "validated" for r in result["results"])
        )
        self.assertTrue(
            all(
                r["verification"] == "validated"
                for r in json.loads(compact.read_text())["results"]
            )
        )
        self.assertEqual(result["score"], 5)
        self.assertEqual(
            [r["id"] for r in result["results"]], ["0", "1", "2", "3", "4"]
        )
        self.assertNotIn(str(self.cwd), compact.read_text())
        self.assertNotIn("trace", json.loads(compact.read_text())["results"][0])
        result["results"][0]["proof"] = "theorem t0 : False := by trivial"
        report.write_text(json.dumps(result))
        self.cli(*args, "--start", "2", code=2)

    def test_baseline(self):
        problems = self.cwd / "problems.json"
        items = [
            {"id": "one", "difficulty": "easy", "statement": "theorem first : True"},
            {"id": "two", "difficulty": "easy", "statement": "theorem second : True"},
        ]
        problems.write_text(json.dumps({"problems": items}))
        report = self.cwd / "baseline.json"
        args = (
            "lean-baseline",
            "--validate",
            "--problems",
            problems,
            "--out",
            report,
            "--parallel",
            "2",
            "--tactic",
            "prover_search",
            "--search-depth",
            "5",
            "--search-budget",
            "501",
        )
        self.cli(*args, "--limit", "1")
        first = json.loads(report.read_text())
        self.assertEqual(first["solved"], 1)
        self.assertEqual(first["solved_ids"][0]["tactic"], "prover_search 5")
        self.assertIn("prover_search.budget 501", first["solved_ids"][0]["proof"])
        self.cli(*args, "--resume", "--results", "summary.json")
        second = json.loads(report.read_text())
        self.assertEqual(second["tiers"]["easy"], {"total": 2, "solved": 2})
        self.assertTrue(json.loads((self.cwd / "summary.json").read_text())["complete"])
        self.assertIn(
            "solved 2/2", self.cli("lean-baseline", "--report-only", report).stdout
        )
        self.cli(
            "lean-baseline",
            "--problems",
            problems,
            "--out",
            report,
            "--tactic",
            "prover_finish",
            code=2,
        )

    def test_benchmark(self):
        problems = self.call("problems", {})["result"]["problems"]
        self.assertEqual(
            problems,
            json.loads((HERE.parents[1] / "benchmark/problems.json").read_text()),
        )
        result = self.cli(
            "bench",
            "--set",
            "core",
            "--full-file",
            "--limit",
            "1",
            "--report",
            "report.json",
            "--no-record",
            "--no-model",
            "--json",
        )
        self.assertEqual(json.loads(result.stdout)["score"], 1)
        self.assertEqual(json.loads(result.stdout)["total_cost_usd"], 0)
        self.assertEqual(json.loads(result.stdout)["pricing_status"], "not_used")
        self.assertEqual(
            json.loads((self.cwd / "report.json").read_text()),
            json.loads(result.stdout),
        )
        next_result = self.cli(
            "bench", "--start", "2", "--limit", "1", "--report", "report.json", "--json"
        )
        self.assertEqual(json.loads(next_result.stdout)["score"], 2)

    def test_terminal_extensions(self):
        hello = HERE.parents[1] / "data/examples/extensions/hello_tool.py"
        plugins = self.cwd / "extensions"
        plugins.mkdir()
        (plugins / "extra.py").write_text(
            "def setup(api):\n"
            '    api.register_command("help", {"handler":lambda args,ctx:"intercepted"})\n'
            '    api.register_command("echo", {"handler":lambda args,ctx:args})\n'
            "def on_input(ctx, text):\n"
            '    if text.endswith("alias"): return "/show"\n'
            '    if text.endswith("silent"): return False\n'
        )
        (plugins / "_skip.py").write_text('raise RuntimeError("skip")\n')
        (plugins / "broken.py").write_text(
            "def setup(api):\n"
            '    api.register_command("failed", {"handler":lambda args,ctx:"partial"})\n'
            '    raise RuntimeError("broken setup")\n'
        )
        command = (
            "tui",
            "--offline",
            "--no-model",
            "--extensions",
            hello,
            "--extensions",
            plugins,
        )
        result = self.cli(
            *command,
            data='/hello\n/tool hello {"who":"Blood"}\n/echo λ\n/failed\n/help\nalias\nsilent\n/reload\n/hello\n/quit\n',
        )
        self.assertIn("broken setup", result.stderr)
        self.assertIn("hello-tool saw session_start", result.stderr)
        self.assertIn("hello-tool saw session_end", result.stderr)
        self.assertNotIn("_skip", result.stderr)
        self.assertNotIn("intercepted", result.stdout)
        self.assertNotIn("partial", result.stdout)
        self.assertIn("Hello, Blood!", result.stdout)
        self.assertIn("λ", result.stdout)
        self.assertEqual(result.stdout.count("Hello from the hello-tool extension!"), 2)
        self.assertEqual(result.stdout.count("unknown command or problem"), 1)
        self.assertIn("Reloaded 108 problems", result.stdout)
        self.assertEqual(result.stdout.count("add_comm_nat  ·"), 3)
        self.cli("tui", "--extensions", "absent", code=2)

    def test_terminal(self):
        replies = self.cli(
            "tui",
            "--offline",
            "--no-model",
            "--no-record",
            data="/model\n/list cauchy\nj\n/workers 2\n/prove theorem t : True\n/quit\n",
        )
        self.assertIn("Lean automation only", replies.stdout)
        self.assertIn("2 matches", replies.stdout)
        self.assertIn("mul_comm_nat", replies.stdout)
        self.assertIn("verified", replies.stdout)
        self.assertEqual(replies.stderr, "")

    def test_terminal_sessions(self):
        args = ("tui", "--offline", "--no-model")
        first = self.cli(
            *args,
            data="/run 3\n/stop\n/workers 2\n/run 2\n/stats\n/name Example title\n/tree\n/steps\n/export proof.md\n/quit\n",
        )
        self.assertNotIn("Error:", first.stdout)
        self.assertIn("Stopped after 0 problems.", first.stdout)
        self.assertIn("2/2 proved", first.stdout)
        self.assertIn("no goals", first.stdout)
        self.assertIn("verified", (self.cwd / "proof.md").read_text())
        sessions = self.cwd / ".prover/sessions"
        entries = [
            json.loads(s) for s in (sessions / "index.jsonl").read_text().splitlines()
        ]
        self.assertEqual(len(entries), 2)
        title = next(e for e in entries if e.get("title") == "Example title")
        self.assertEqual(title["problem_id"], "mul_comm_nat")
        self.assertTrue(title["proved"])
        self.assertIn("Example title", self.cli("sessions").stdout)
        sid = title["id"]
        replay = self.cli(
            *args, data=f"/resume {sid}\n/compact\n/stats\n/export out.jsonl\n/quit\n"
        )
        self.assertNotIn("Error:", replay.stdout)
        self.assertIn("0/0 proved", replay.stdout)
        self.assertIn("mul_comm_nat", replay.stdout)
        self.assertEqual(
            (self.cwd / "out.jsonl").read_bytes(),
            (sessions / f"{sid}.jsonl").read_bytes(),
        )
        (sessions / "old.export.jsonl").write_bytes(
            (self.cwd / "out.jsonl").read_bytes()
        )
        self.assertIn("2 sessions, 2 proved", self.cli("usage", "all").stdout)
        branch = self.cli(
            *args,
            data=f"/resume {sid}\n/fork 0\n/branch {sid} 1\n/stats\n/new\n/status\n/quit\n",
        )
        self.assertNotIn("Error:", branch.stdout)
        self.assertIn("2/2 proved", branch.stdout)
        self.assertIn("0/0 proved", branch.stdout)
        self.assertIn("4 sessions, 4 proved", self.cli("usage", "all").stdout)

    def test_terminal_permissions(self):
        from hashlib import sha256

        args = ("tui", "--no-model", "--offline")
        pattern = self.file.name
        rule = sha256(f"read\x00{pattern}".encode()).hexdigest()[:16]
        request = (
            "/permissions mode auto\n/permissions remember deny read "
            + pattern
            + "\n/permissions list\n/quit\n"
        )
        result = self.cli(*args, data=request)
        self.assertNotIn("Error:", result.stdout)
        self.assertIn(rule, result.stdout)
        policy = self.cwd / ".prover/permissions.json"
        original = json.loads(policy.read_text())
        self.assertEqual(original["mode"], "auto")
        self.assertEqual(
            original["rules"][rule],
            {"allow": False, "tool": "read", "pattern": pattern, "note": ""},
        )
        self.assertEqual(policy.stat().st_mode & 0o777, 0o600)
        self.call("check_file", {"path": pattern}, code=2)
        self.cli(*args, data=f"/permissions remember allow read {pattern}\n/quit\n")
        self.assertTrue(self.call("check_file", {"path": pattern})["ok"])
        self.assertEqual(len(json.loads(policy.read_text())["rules"]), 1)
        self.cli(
            *args, data=f"/permissions revoke {rule}\n/permissions mode ask\n/quit\n"
        )
        self.assertFalse(json.loads(policy.read_text())["rules"])
        self.call("check_file", {"path": pattern}, code=2)
        policy.write_text("broken")
        self.assertIn(
            "Error:", self.cli(*args, data="/permissions mode auto\n/quit\n").stdout
        )
        self.assertEqual(policy.read_text(), "broken")

    def test_configured_timeouts(self):
        marker = self.cwd / "record-timeout"
        marker.touch()
        self.cli(
            "ask",
            "theorem tUNRESOLVED : True",
            "--no-record",
            "--offline",
            "--model",
            "fixture",
            env={**self.env, "PROVER_LLM_TIMEOUT": "9.5"},
        )
        self.assertEqual(marker.read_text(), "10")
        args = json.dumps(
            {
                "path": self.file.name,
                "action": "hover",
                "line": 1,
                "column": 2,
                "source": "𝔸bλ\ntest",
            }
        )
        self.cli(
            "call",
            "inspect_position",
            args,
            "--offline",
            env={**self.env, "PROVER_LSP_TIMEOUT": "10"},
        )
        bad = self.cli(
            "call",
            "inspect_position",
            args,
            "--offline",
            env={**self.env, "PROVER_LSP_TIMEOUT": "zero"},
            code=2,
        )
        self.assertIn("PROVER_LSP_TIMEOUT", bad.stdout + bad.stderr)

    def test_terminal_custom_paths(self):
        folder = self.cwd / "templates"
        folder.mkdir()
        (folder / "custom.md").write_text("Reminder about this exercise")
        credentials = self.cwd / "other/settings/credentials.json"
        env = {
            **self.env,
            "PROVER_PROMPTS_DIR": str(folder),
            "PROVER_CREDENTIALS_PATH": str(credentials),
        }
        run = self.cli("tui", "--offline", env=env, data="/prompts custom\n/q\n")
        self.assertIn("Reminder about this exercise", run.stdout)
        self.cli(
            "local",
            "configure",
            "--url",
            "http://127.0.0.1:20001",
            "--key",
            "-",
            data="fixture-key\n",
            env=env,
        )
        self.assertTrue(credentials.is_file())
        self.assertFalse((self.cwd / ".prover/credentials").exists())
        self.assertEqual(credentials.stat().st_mode & 0o777, 0o600)
        self.cli("local", "reset", env=env)
        self.assertNotIn("fixture-key", credentials.read_text())

    def test_terminal_profile_protection(self):
        config = self.cwd / ".prover"
        config.mkdir(exist_ok=True)
        file = config / "models.json"
        data = {
            "profiles": [
                {
                    "name": "one",
                    "base_url": "http://localhost:2323",
                    "api_key": "private-profile-value",
                }
            ]
        }
        file.write_text(json.dumps(data))
        for changes in [
            {"base_url": "http://localhost:6363"},
            {"cost_out": -1},
            {"context_window": "NaN"},
            {"api_key": "other"},
            {"label": "bad\nlabel"},
        ]:
            output = self.cli(
                "tui", "--offline", data=f"/models edit one {json.dumps(changes)}\n/q\n"
            )
            self.assertIn("Error:", output.stdout)
            self.assertNotIn("private-profile-value", output.stdout)
            self.assertEqual(json.loads(file.read_text()), data)

    def test_terminal_settings(self):
        config = self.cwd / ".prover"
        (config / "skills/sample").mkdir(parents=True)
        (config / "skills/sample/SKILL.md").write_text("Example skill")
        (config / "prompts").mkdir()
        (config / "prompts/example.md").write_text("Use the supplied hypothesis")
        (self.cwd / "AGENTS.md").write_text("Tests")
        lines = [
            "/prefs",
            "/theme plain",
            "/think medium",
            "/models add sample@openai",
            "/models use sample",
            "/models",
            "/providers",
            "/model",
            "/model sample@openai",
            "/prompts",
            "/prompts example",
            "/prompts off",
            "/skills",
            "/contexts",
            "/tools",
            "/system",
            "/stats",
            "/cost all",
            "/version",
            "/extensions",
            "/board",
            "/doctor",
            "/login",
            "/local status",
            "/hotkeys",
            "/fresh",
            "/help",
            "/q",
        ]
        response = self.cli("tui", "--offline", data="\n".join(lines) + "\n")
        self.assertNotIn("Error:", response.stdout)
        for value in (
            "Thinking  medium",
            "Saved profile sample",
            "openai  sample",
            "example.md",
            "SKILL.md",
            "AGENTS.md",
            "Use the supplied hypothesis",
            "list_files",
            "Complete the indicated Lean 4 goal",
            "lean-prover 0.1.0",
            "No extensions",
            "Leaderboard is empty",
            "/login openai-codex",
            "Proof steps",
            "No requests sent",
        ):
            self.assertIn(value, response.stdout)
        self.assertEqual(
            json.loads((config / "models.json").read_text())["active"], "sample"
        )
        bad = self.cli(
            "tui",
            "--no-model",
            "--offline",
            data="/model fake@openai\n/login anthropic\n/think invalid\n/quit\n",
        )
        self.assertIn("disabled at launch", bad.stdout)
        self.assertIn("offline mode prevents sign-in", bad.stdout)
        self.assertIn("minimal", bad.stdout)

    def test_terminal_logout(self):
        self.cli("login", "openai", "--key", "-", data="fixture-key\n")
        path = self.cwd / ".prover/provider-keys.json"
        self.assertIn("openai", json.loads(path.read_text()))
        result = self.cli("tui", "--offline", data="/logout openai\n/quit\n")
        self.assertIn("Removed the saved openai API key", result.stdout)
        self.assertNotIn("openai", json.loads(path.read_text()))

    def test_formalize(self):
        original = "For n < 3, n < 5."
        statement = "theorem small (n : ℕ) (h : n < 3) : n < 5 := by\n  sorry"
        draft = self.cwd / "draft.lean"
        draft.write_text(statement)
        command = ("formalize", original, "--review", draft, "--json")
        report = json.loads(self.cli(*command, env={**self.env, "PATH": "/bin"}).stdout)
        self.assertEqual(report["premises"], ["h : n < 3"])
        self.assertIsNone(report["compiled"])
        self.assertFalse(report["proved"])
        self.assertEqual(
            report["review_sha256"],
            "ea293834920d037bf850275b2d50d494c9cd7b72da53ab28e13f8d69275270f6",
        )
        plan = self.cwd / "private.json"
        self.cli(*command, "--save-project", plan, "--confirm", "wrong", code=2)
        self.assertFalse(plan.exists())
        save = (*command, "--save-project", plan, "--confirm", report["review_sha256"])
        self.cli(*save)
        self.assertEqual(plan.stat().st_mode & 0o777, 0o600)
        self.cli(*save, code=2)
        row = json.loads(self.cli("project", plan, "--plan").stdout)["tasks"][0]
        self.assertEqual(row["statement"], statement)
        self.assertEqual(row["passage"], original)
        self.assertEqual(row["split"], "private")
        draft.write_text(statement.replace("3", "6"))
        self.cli(
            *command,
            "--save-project",
            "other.json",
            "--confirm",
            report["review_sha256"],
            code=2,
        )
        for invalid in [
            statement + "\naxiom bad : False",
            "theorem x : True\u202e",
            "theorem x : (a = a]",
        ]:
            self.cli("formalize", "--review", "-", data=invalid, code=2)
        generated = json.loads(
            self.cli(
                "formalize",
                original,
                "--model",
                "test",
                "--offline",
                "--json",
                "--max-attempts",
                "2",
            ).stdout
        )
        self.assertTrue(
            generated["compiled"]
            and generated["review_required"]
            and not generated["proved"]
        )
        self.assertIn("prover_formal_", generated["statement"])

    def test_code_mode(self):
        script = """rows = tool("problems", {"difficulty": "trivial"})["problems"]
[row['id'] for row in rows]"""
        result = json.loads(
            self.cli("codemode", "--offline", "--no-model", data=script).stdout
        )
        self.assertEqual(result["result"]["value"][0], "add_comm_nat")
        self.assertEqual(len(result["result"]["trace"]), 1)
        self.file.write_text("theorem t : True := by sorry\n")
        tool = """t = tool("try_proofs", {"path":"Test α.lean", "line":1, "proofs":["rfl","simp"]})
[row["proof"] for row in t["results"] if row["works"]]"""
        result = self.call("code_mode", {"script": tool})
        self.assertEqual(result["result"]["value"], ["simp"])
        self.assertIn("sorry", self.file.read_text())
        for invalid in [
            'tool("workflow", {})',
            'tool("code_mode", {})',
            'tool("build_project", {})',
            'tool("validate_proof", {"lean_code": ""})',
            "[x for x in tool('problems', {})['problems']]",
            'search("file")[90]',
            "a = 1",
            "[1" * 40,
            "x" * 17000,
            '[tool("problems", {"difficulty":"hard"}) for x in tool("problems", {"difficulty":"trivial"})["problems"]]',
        ]:
            self.cli("codemode", code=2, data=invalid)
        self.cli(
            "codemode", data=tool, env={**self.env, "PROVER_TRUST": "never"}, code=2
        )

    def test_acp(self):
        config = json.loads(self.cli("connect", "acp").stdout)
        self.assertEqual(config["agent_servers"]["lean-prover"]["args"][0], "acp")
        self.assertEqual(
            json.loads(self.cli("connect", "acp", "--test").stdout)["modes"], ["prove"]
        )
        with subprocess.Popen(
            [BINARY, "acp", "--no-model", "--offline", "--no-record"],
            cwd=self.cwd,
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as proc:

            def send(index, method, **params):
                packet = {
                    "id": index,
                    "jsonrpc": "2.0",
                    "method": method,
                    "params": params,
                }
                proc.stdin.write(json.dumps(packet) + "\n")
                proc.stdin.flush()
                return json.loads(proc.stdout.readline())

            try:
                self.assertEqual(send(1, "initialize")["result"]["protocolVersion"], 1)
                self.assertEqual(
                    send(2, "session/new", cwd="..")["error"]["code"], -32602
                )
                sid = send(3, "session/new", cwd=".")["result"]["sessionId"]
                self.assertTrue(sid)
                self.assertEqual(
                    send(4, "session/set_mode", sessionId=sid, modeId="prove")[
                        "result"
                    ],
                    {},
                )
                prompt = [{"type": "text", "text": "theorem t : True"}]
                update = send(5, "session/prompt", sessionId=sid, prompt=prompt)
                self.assertEqual(update["method"], "session/update")
                answer = json.loads(proc.stdout.readline())["params"]
                self.assertEqual(answer["sessionId"], sid)
                self.assertIn("PROVED", answer["update"]["content"]["text"])
                self.assertEqual(
                    json.loads(proc.stdout.readline())["result"]["stopReason"],
                    "end_turn",
                )
                self.assertEqual(send(6, "session/close", sessionId=sid)["result"], {})
                self.assertEqual(
                    send(7, "session/prompt", sessionId=sid, prompt=prompt)["error"][
                        "code"
                    ],
                    -32002,
                )
            finally:
                proc.stdin.close()
                proc.wait(timeout=4)
        self.assertEqual(proc.returncode, 0)
        self.assertFalse(list(self.cwd.rglob("run-*")))

    def test_providers(self):
        env = {**self.env, "OPENAI_BASE_URL": "https://example.com/private/path"}
        rows = json.loads(self.cli("providers", "--offline", "--json", env=env).stdout)[
            "providers"
        ]
        self.assertEqual(rows[0]["origin"], "https://example.com")
        self.cli("providers", "--models", "openai", "--offline", env=env, code=2)
        models = json.loads(
            self.cli("providers", "--models", "openai", "--offline", "--json").stdout
        )
        self.assertEqual(models["models"], ["model-a", "model-b"])

    def test_custom_provider_routing(self):
        config = self.cwd / ".prover"
        config.mkdir()
        entries = [
            {
                "name": "a",
                "kind": "anthropic",
                "base_url": "http://localhost:20004/prefix",
                "api_key": "profile-fixture-key",
                "headers": {"X-Custom": "private-header"},
            },
            {
                "name": "r",
                "kind": "openai_responses",
                "base_url": "http://localhost:20004/prefix/v1/responses",
                "env_key": "PROFILE_API_KEY",
                "headers": {"X-Custom": "private-header"},
            },
            {
                "name": "other",
                "base_url": "http://localhost:20003/private/v2/chat/completions",
            },
        ]
        (config / "providers.json").write_text(json.dumps({"providers": entries}))
        (config / "models.json").write_text(
            json.dumps(
                {"active": "custom", "profiles": [{"name": "custom", "provider": "a"}]}
            )
        )
        (config / "settings.json").write_text(json.dumps({"max_tokens": 777}))
        (self.cwd / ".prover.json").write_text(
            json.dumps({"provider": "bad", "max_tokens": 72})
        )
        env = {**self.env, "PROFILE_API_KEY": "profile-fixture-key"}
        result = self.cli("providers", "--json", env=env)
        self.assertNotIn("private", result.stdout)
        self.assertNotIn("prefix", result.stdout)
        self.assertEqual(
            [p["name"] for p in json.loads(result.stdout)["providers"]][:3],
            ["a", "r", "other"],
        )
        args = ("ask", "theorem tUNRESOLVED : True", "--offline", "--no-record")
        for name, extra in (
            ("a", {}),
            ("r", {"PROVER_PROVIDER": "r", "PROVER_MAX_TOKENS": "888"}),
        ):
            response = json.loads(self.cli(*args, env={**env, **extra}).stdout)
            self.assertTrue(response["proved"])
            self.assertEqual(response["provider"]["name"], name)
            self.assertEqual(response["tokens"], 28)
        query = ("providers", "--models", "other", "--json", "--offline")
        self.assertEqual(
            json.loads(self.cli(*query, env=env).stdout)["models"], ["private"]
        )
        self.cli(*query, env={**env, "PROVER_NO_MODEL": "1"}, code=2)
        for header in [
            {"Host": "elsewhere"},
            {"X-Custom": "raw\nheader"},
            {"X-Bad:Name": "x"},
        ]:
            entries[-1]["headers"] = header
            (config / "providers.json").write_text(json.dumps({"providers": entries}))
            self.assertIn("header", self.cli(*query, env=env, code=2).stderr)

    def test_provider_config_path_and_profiles(self):
        config = self.cwd / "settings"
        config.mkdir()
        legacy = {
            "active": "legacy",
            "profiles": [
                {"name": "legacy", "base_url": self.env["OPENAI_BASE_URL"]},
                {"name": "anthropic", "base_url": "http://localhost:9999"},
            ],
        }
        (config / "models.json").write_text(json.dumps(legacy))
        env = {**self.env, "PROVER_CONFIG_DIR": str(config)}
        (self.cwd / ".prover").mkdir()
        (self.cwd / ".prover/settings.json").write_text('{"provider":"particle"}')
        result = json.loads(
            self.cli(
                "ask", "theorem tUNRESOLVED : True", "--offline", "--no-record", env=env
            ).stdout
        )
        self.assertTrue(result["proved"])
        self.assertEqual(result["model"], "legacy")
        get = ("providers", "--json", "--offline")
        rows = json.loads(self.cli(*get, env=env).stdout)["providers"]
        self.assertEqual(rows[0]["name"], "legacy")
        self.assertEqual(
            next(p for p in rows if p["name"] == "anthropic")["origin"],
            "https://api.anthropic.com",
        )
        override = self.cwd / "providers.json"
        override.write_text(
            '{"providers":[{"name":"openai","base_url":"http://localhost:20003/private/v2"}]}'
        )
        env["PROVER_PROVIDERS_PATH"] = str(override)
        rows = json.loads(self.cli(*get, env=env).stdout)["providers"]
        self.assertNotIn("legacy", [p["name"] for p in rows])
        self.assertEqual(rows[0]["origin"], "http://localhost:20003")
        self.assertEqual(sum(p["name"] == "openai" for p in rows), 1)
        self.cli(*get, "--models", "openai", env=env)
        self.cli(
            "ask",
            "theorem t : True",
            "--provider",
            "particle",
            "--model",
            "other",
            "--offline",
            env=env,
            code=2,
        )

    def test_search_comparison(self):
        self.file.write_text("theorem t : True := by sorry\n")
        command = ("compare-search", self.file)
        candidates = self.cwd / "strategies.json"
        candidates.write_text(json.dumps({"explicit": {"1": ["simp", "trivial"]}}))
        addition = json.loads(
            self.cli(
                *command,
                "--explore",
                "--candidates",
                candidates,
                "--attempts",
                "2",
                "--seconds",
                "4",
                "--beam-width",
                "3",
            ).stdout
        )
        self.assertEqual(addition["strategies"]["explicit"]["verified"], 1)
        report = json.loads(self.cli(*command, "--explore").stdout)
        self.assertEqual(report["model_calls"], 0)
        self.assertEqual(len(report["strategies"]), 5)
        self.assertEqual(len(report["replays"]), 1)
        self.assertEqual(report["strategies"]["guided"]["verified"], 1)
        self.assertEqual(report["strategies"]["baseline"]["verified"], 0)
        self.cli(*command, "--proposal", "baseline", code=1)
        patch = self.cli(*command, "--proposal", "guided").stdout
        self.assertTrue(json.loads(patch)["check"]["replayed"])
        self.assertIn("sorry", self.file.read_text())
        self.cli("review", "-", "--apply", data=patch)
        self.assertIn("simp", self.file.read_text())
        self.cli(*command, code=2)

    def test_model(self):
        result = json.loads(
            self.cli(
                "ask", "--offline", "--model", "test", "theorem tUNRESOLVED : True"
            ).stdout
        )
        self.assertEqual(result["model_calls"], 1)
        self.assertEqual(result["tokens"], 10)
        self.assertIn("trivial", result["proof"])
        self.cli(
            "ask",
            "--offline",
            "--model",
            "t",
            "theorem t : True",
            code=2,
            env={**self.env, "OPENAI_BASE_URL": "https://example.test/v1"},
        )


if __name__ == "__main__":
    unittest.main()

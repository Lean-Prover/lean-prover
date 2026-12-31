"""Integration checks for setup, model feedback and standalone proof limits.

The subprocess fixtures exercise protocols only. Run lean-test separately with
the pinned Lean distribution to exercise elaboration and kernel replay.
"""

import hashlib
import json
import platform
import shutil


class SetupChecks:
    def setup_replies(self, *replies, models=None, anonymous=False):
        self.pin = self.cwd / "lean/lean-toolchain"
        self.pin.write_text("leanprover/lean4:v4.33.0\n")
        self.trace = self.cwd / "bin/setup-trace.jsonl"
        self.trace.unlink(missing_ok=True)
        (self.cwd / "bin/setup-replies.json").write_text(
            json.dumps(
                {"replies": replies, "models": models or {}, "anonymous": anonymous}
            )
        )
        self.env["TMPDIR"] = str(self.cwd)

    def setup_result(self, *options, code=0, env=None):
        result = self.cli("setup", "--json", *options, env=env, code=code)
        self.assertEqual(result.stderr, "")
        data = json.loads(result.stdout)
        self.assertEqual(data["ok"], code == 0)
        self.assertEqual(data["checker"]["model_calls"], 0)
        return data

    def model_requests(self):
        return [
            json.loads(line)
            for line in self.trace.read_text().splitlines()
            if json.loads(line)["body"] is not None
        ]

    def test_setup_clean_no_model_and_missing_installation(self):
        self.setup_replies()
        original = self.file.read_bytes()
        data = self.setup_result("--offline")
        self.assertEqual(len(data["checker"]["cases"]), 6)
        self.assertEqual(data["status"], "passed")
        self.assertFalse(data["proof"]["verified"] or self.trace.exists())
        self.assertFalse((self.cwd / "lean/.lake").exists())
        self.assertEqual(original, self.file.read_bytes())
        for opt in ("--archive", "--model", "--provider", "--save-certificate"):
            self.cli("setup", opt, "fixture", code=2)
        self.cli("setup", "--live", "--max-steps", "11", code=2)
        self.cli("setup", "--live", "--local", code=2)
        self.cli("setup", "--live", "--max-steps", "0", code=2)
        self.cli("setup", "--live", env={**self.env, "PROVER_NO_MODEL": "1"}, code=2)
        (self.cwd / "bin/lean").unlink()
        data = self.setup_result("--local", code=1)
        self.assertEqual(data["status"], "blocked")
        self.assertEqual(data["proof"]["model_calls"], 0)
        self.assertIn("--install-lean", data["reason"])
        self.assertFalse(self.trace.exists())
        doctor = self.cli(
            "doctor",
            "--live",
            "--repair",
            "--offline",
            "--model",
            "demo",
            "--json",
            code=1,
        )
        self.assertEqual(json.loads(doctor.stdout)["live"]["completion"], "skipped")
        self.assertFalse(self.trace.exists())

    def test_setup_checks_precede_even_discovery(self):
        self.setup_replies("simp")
        marker = self.cwd / "bin/miss-axiom"
        marker.touch()
        failed = self.setup_result("--local", code=1)
        self.assertEqual(failed["status"], "failed")
        self.assertIn("Extra axiom", failed["reason"])
        self.assertFalse(self.trace.exists())
        marker.unlink()
        self.pin.write_text("leanprover/lean4:v4.31.1\n")
        mismatch = self.setup_result("--live", "--offline", code=1)
        self.assertIn("does not match", mismatch["reason"])
        self.assertFalse(self.trace.exists())

    def test_setup_live_seed_and_repair_evidence(self):
        self.setup_replies("sorry", "by rfl")
        self.file.write_text("DO_NOT_SEND_THIS_DOCUMENT")
        path = self.cwd / "result.json"
        args = (
            "--live",
            "--offline",
            "--provider",
            "openai",
            "--model",
            "demo",
            "--save-certificate",
            path,
        )
        data = self.setup_result(*args)
        self.assertTrue(data["live"] and data["checker"]["ok"])
        proof = data["proof"]
        self.assertEqual(proof["model_calls"], 2)
        self.assertEqual(proof["replies_rejected"], 1)
        self.assertEqual(proof["tokens"], 20)
        for key in (
            "seed_rejected",
            "target_matched",
            "audited",
            "replayed",
            "verified",
        ):
            self.assertTrue(proof[key], key)
        first, second = self.model_requests()
        self.assertTrue(first["url"].endswith("/chat/completions"))
        self.assertLessEqual(first["body"]["max_tokens"], 512)
        question = first["body"]["messages"][-1]["content"]
        self.assertIn("exact True.intro", question)
        self.assertIn("type mismatch, expected 2 + 1 = 3", question)
        self.assertIn("rejected", second["body"]["messages"][-1]["content"])
        self.assertNotIn("DO_NOT_SEND", self.trace.read_text())
        self.assertNotIn(str(self.cwd), self.trace.read_text())
        self.assertEqual(path.stat().st_mode & 0o077, 0)
        record = json.loads(path.read_text())
        self.assertTrue(record["reference"].endswith("\n  sorry\n"))
        self.assertEqual(record["source"], proof["proof"])
        self.assertIn("import Std\n", record["source"])
        for key in ("source", "reference"):
            self.assertEqual(
                proof[key + "_sha256"], hashlib.sha256(record[key].encode()).hexdigest()
            )
        existing = self.setup_result(*args, code=1)
        self.assertIn("new certificate", existing["reason"])
        self.assertEqual(len(self.model_requests()), 2)
        self.assertEqual(json.loads(path.read_text()), record)

    def test_setup_live_supported_provider_formats(self):
        for provider, suffix in (
            ("responses", "/responses"),
            ("anthropic", "/messages"),
        ):
            with self.subTest(provider=provider):
                self.setup_replies("decide")
                env = {
                    **self.env,
                    "ANTHROPIC_BASE_URL": "http://127.0.0.1:20002",
                    "ANTHROPIC_API_KEY": "fixture-key",
                }
                data = self.setup_result(
                    "--offline",
                    "--live",
                    "--provider",
                    provider,
                    "--model",
                    "fixture",
                    env=env,
                )
                self.assertTrue(data["proof"]["verified"])
                self.assertEqual(data["proof"]["tokens"], 10)
                (call,) = self.model_requests()
                self.assertTrue(call["url"].endswith(suffix))

    def test_setup_live_failures_have_no_receipt(self):
        path = self.cwd / "failed.json"
        args = (
            "--offline",
            "--live",
            "--provider",
            "openai",
            "--model",
            "fixture",
            "--max-steps",
            "2",
            "--save-certificate",
            path,
        )
        for marker, answers, count, message in (
            ("silent-seed", [], 0, "did not report an error"),
            ("reject-repair", ["rfl"], 1, "rejected"),
            ("", ["run_tac skip", "sorry"], 2, "No verified repair"),
            ("", ["HTTP_401"], 1, "auth_required"),
        ):
            with self.subTest(message=message):
                self.setup_replies(*answers)
                if marker:
                    (self.cwd / "bin" / marker).touch()
                data = self.setup_result(*args, code=1)
                if marker:
                    (self.cwd / "bin" / marker).unlink()
                self.assertFalse(data["proof"]["verified"] or path.exists())
                self.assertEqual(data["proof"]["model_calls"], count)
                self.assertIn(message, data["reason"])
                self.assertEqual(
                    len(self.model_requests()) if self.trace.exists() else 0, count
                )

    def test_setup_local_only_discovers_loopback(self):
        url = "http://127.0.0.1:20001/v1/models"
        env = {**self.env, "PROVER_PROVIDER": "anthropic", "PROVER_MODEL": "remote"}
        for ids in ([], ["a", "b"], ["demo", "demo"]):
            self.setup_replies("simp", models={url: ids}, anonymous=True)
            data = self.setup_result("--local", env=env)
            unique = len(set(ids)) == 1
            self.assertEqual(data["status"], "passed" if unique else "skipped")
            self.assertEqual(data["live"], unique)
            self.assertEqual(data["proof"]["verified"], unique)
            self.assertEqual(len(self.model_requests()), int(unique))
            self.assertNotIn("api.anthropic.com", self.trace.read_text())
            self.assertNotIn("remote", self.trace.read_text())
            if unique:
                self.assertEqual(data["proof"]["model"], "demo")
        self.assertFalse((self.cwd / ".prover/models.json").exists())
        self.setup_replies()
        disabled = self.setup_result(
            "--local", env={**self.env, "PROVER_NO_MODEL": "1"}
        )
        self.assertEqual(disabled["status"], "skipped")
        self.assertFalse(self.trace.exists())
        required = self.setup_result("--offline", "--live", code=1)
        self.assertIn("No local model", required["reason"])
        self.assertEqual(self.model_requests(), [])
        self.trace.unlink()
        denied = self.setup_result("--offline", "--live", env=env, code=1)
        self.assertIn("offline", denied["reason"])
        self.assertFalse(self.trace.exists())

    def test_setup_offline_archive_rejected_before_extract(self):
        self.setup_replies()
        args = ("--offline", "--install-lean")
        data = self.setup_result(*args, code=1)
        self.assertIn("--archive", data["reason"])
        archive = self.cwd / "invalid distribution"
        archive.write_bytes(b"never extract this")
        if platform.system() == "Linux" and not shutil.which("zstd"):
            self.skipTest("zstd is unavailable")
        invalid = self.setup_result(*args, "--archive", archive, code=1)
        self.assertIn("SHA-256 mismatch", invalid["reason"])
        self.assertFalse(list(self.cwd.rglob("PROVER-ARCHIVE")))
        self.assertFalse(self.trace.exists())
        self.pin.write_text("leanprover/lean4:v4.31.1\n")
        wrong = self.setup_result(*args, "--archive", archive, code=1)
        self.assertIn("only leanprover/lean4:v4.33.0", wrong["reason"])

    def managed_fixture(self):
        self.setup_replies()
        folder, sha = {
            ("Linux", "x86_64"): (
                "linux",
                "4b3fb03c29a1e0a253fb1d11f9bae3725f19a0dc6fc09b3ea16d2c9df3349e2c",
            ),
            ("Linux", "aarch64"): (
                "linux_aarch64",
                "f961a417cba10b6ea0a9d136712d5952813817ffd6680041f09a233526f803a9",
            ),
            ("Darwin", "arm64"): (
                "darwin_aarch64",
                "127a31b34c29bb9891ff93ffa22589f40e1732518ee5dbd2b2b6c1d62ad4f920",
            ),
        }.get((platform.system(), platform.machine()), ("", ""))
        if not folder:
            self.skipTest("This host uses a system toolchain.")
        dest = self.cwd / f".prover/toolchains/lean-4.33.0-{folder}"
        tools = dest / "bin"
        tools.mkdir(parents=True)
        for name in ("lean", "lake", "leanchecker"):
            shutil.copy(self.cwd / "bin" / name, tools / name)
        marker = dest / "PROVER-ARCHIVE"
        marker.write_text(sha + "\n")
        env = {**self.env, "PATH": "/usr/bin:/bin"}
        library = dest / "lib/lean"
        library.mkdir(parents=True)
        for name in ("Init.olean", "Std.olean"):
            (library / name).write_bytes(b"protocol fixture only")

        return tools, library, marker, sha, env

    def test_managed_check_binds_selected_compiler_and_core_libraries(self):
        tools, library, _, _, env = self.managed_fixture()
        spec = self.cwd / "Spec.lean"
        spec.write_text("theorem t : True := by sorry\n")
        args = ("check", self.file, "--against", spec, "--json")
        checked = json.loads(self.cli(*args, env=env).stdout)
        self.assertTrue(checked["verified"])
        for flag, message in (
            ("different-compiler", "different compiler"),
            ("replace-managed-library", "changed"),
        ):
            with self.subTest(control=flag):
                path = tools / flag
                path.write_bytes((library / "Std.olean").read_bytes())
                try:
                    result = self.cli(*args, code=2, env=env)
                    self.assertIn(message, result.stderr)
                    self.assertFalse(result.stdout)
                finally:
                    path.unlink(missing_ok=True)

    def test_setup_managed_release_selection_and_collisions(self):
        tools, library, marker, sha, env = self.managed_fixture()

        def incomplete():
            reply = self.setup_result("--install-lean", "--offline", code=1, env=env)
            self.assertIn("--archive", reply["reason"])
            self.assertFalse(reply["checker"]["cases"])
            self.assertEqual(marker.read_text(), sha + "\n")

        for item in (
            library / "Init.olean",
            library / "Std.olean",
            tools / "leanchecker",
        ):
            with self.subTest(file=item.name):
                saved = item.with_name(item.name + ".saved")
                item.rename(saved)
                try:
                    incomplete()
                    item.touch(mode=0o700)
                    incomplete()
                    item.unlink()
                    item.symlink_to(saved)
                    incomplete()
                    item.unlink()
                    item.hardlink_to(tools / "lean")
                    incomplete()
                finally:
                    item.unlink(missing_ok=True)
                    saved.rename(item)
        data = self.setup_result("--install-lean", "--offline", env=env)
        self.assertEqual(data["installation"], "already installed")
        self.assertIn("protocol fixture", data["checker"]["version"])
        # A source checkout may have a prepared Mathlib build. Use a private
        # copy of the pinned resources for the first-run workspace test.
        from pathlib import Path

        root = self.cwd / "release"
        project = Path(self.env["PROVER_ROOT"])
        root.mkdir()
        (root / "lean").mkdir()
        (root / "lean/lean-toolchain").write_text(self.pin.read_text())
        (root / "benchmark").symlink_to(project / "benchmark")
        (root / "agent").symlink_to(project / "agent")
        (root / "blood").symlink_to(project / "blood")
        with self.screen(
            workspace=True,
            env={
                **env,
                "PROVER_LEAN_DIR": "",
                "PROVER_ROOT": str(root),
                "NO_COLOR": "1",
            },
            ready="standard library",
        ) as term:
            term.send(b"\x1bOR", "Example draft")
            term.send(b"\r", "Lean 4  ·  verified")
            term.send(b"\x04", b"\x1b[?1049l")
        marker.write_text("different\n")
        refused = self.setup_result(
            "--install-lean", "--offline", "--archive", self.file, code=1, env=env
        )
        self.assertIn("Refusing to replace", refused["reason"])
        self.assertEqual(marker.read_text(), "different\n")
        self.assertFalse(self.trace.exists())

    def test_standalone_proof_budgets(self):
        args = (
            "ask",
            "theorem t : True",
            "--offline",
            "--no-hammers",
            "--no-record",
            "--model",
            "bad-model",
            "--max-steps",
            "3",
        )
        for flags, count, reason in (
            (["--max-model-calls", "1"], 1, "max_model_calls"),
            (["--token-budget", "10"], 1, "token_budget"),
            (["--token-budget", "10", "--reserve-input"], 0, "token_budget"),
            (["--cost-budget-usd", "1"], 0, "unknown_price"),
        ):
            row = json.loads(self.cli(*args, *flags, code=1).stdout)
            self.assertFalse(row["verified"])
            self.assertEqual(row["budget_stop"], reason)
            self.assertEqual(row["model_calls"], count)
            self.assertEqual(row["tokens"], 10 * count)
        self.cli(*args, "--reserve-input", code=2)
        for limit, code in ((1, 1), (2, 0)):
            row = json.loads(
                self.cli(
                    *args[:-4],
                    "--models",
                    "bad-model,good-model",
                    "--max-steps",
                    "1",
                    "--max-model-calls",
                    str(limit),
                    code=code,
                ).stdout
            )
            self.assertEqual(row["model_calls"], limit)
            self.assertEqual(row["verified"], limit == 2)
            self.assertEqual(
                row["budget_stop"], "max_model_calls" if limit == 1 else None
            )

    def test_standalone_stdlib_without_mathlib(self):
        self.setup_replies()
        result = self.cli(
            "ask",
            "theorem t : True",
            "--stdlib",
            "--offline",
            "--no-model",
            "--no-record",
            "--save-certificate",
            "std.json",
        )
        row = json.loads(result.stdout)
        self.assertTrue(row["verified"])
        self.assertTrue(row["proof"].startswith("import Std\n\n"))
        self.assertNotIn("Mathlib", row["proof"])
        self.assertEqual(row["model_calls"], 0)
        self.assertFalse(self.trace.exists())
        self.assertFalse((self.cwd / "lean/.lake").exists())
        record = json.loads((self.cwd / "std.json").read_text())
        self.assertEqual(record["source"], row["proof"])
        self.assertTrue(record["reference"].startswith("import Std\n\n"))
        self.file.write_text(record["source"])
        reference = self.cwd / "Spec.lean"
        reference.write_text(record["reference"])
        verified = self.cli(
            "check",
            self.file,
            "--against",
            reference,
            "--expect-certificate",
            "std.json",
            "--stdlib",
            "--json",
        )
        self.assertTrue(json.loads(verified.stdout)["verified"])
        self.assertFalse((self.cwd / ".lake").exists())
        reference.write_text(record["reference"].replace("True", "True ∧ True"))
        changed = self.cli(
            "check",
            self.file,
            "--against",
            reference,
            "--expect-certificate",
            "std.json",
            "--stdlib",
            "--json",
            code=1,
        )
        self.assertFalse(json.loads(changed.stdout)["verified"])

    def test_standalone_studio_stdin_protocol(self):
        self.setup_replies()
        statement = "theorem studio : True"
        opts = ("-", "--stdlib", "--offline", "--no-model")
        proposal = self.cli(
            "call",
            "prove_theorem",
            *opts,
            data=json.dumps({"statement": statement, "use_model": False}),
        )
        candidate = json.loads(proposal.stdout)["result"]["proof"]
        self.assertTrue(candidate.startswith("import Std\n\n"))
        proof = self.cli(
            "call",
            "validate_proof",
            *opts,
            data=json.dumps({"statement": statement, "lean_code": candidate}),
        )
        checked = json.loads(proof.stdout)["result"]
        self.assertTrue(checked["verified"])
        self.assertEqual(
            checked["check"]["certificate"]["spec_sha256"],
            hashlib.sha256(
                f"import Std\n\n{statement} := by\n  sorry\n".encode()
            ).hexdigest(),
        )
        self.assertFalse(self.trace.exists())
        self.cli("call", "problems", "--stdlib", code=2)

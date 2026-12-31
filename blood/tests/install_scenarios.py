"""Install and upgrade a local release in a disposable prefix."""

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

BINARY = Path(
    os.environ.get(
        "PROVER_BINARY", Path(__file__).resolve().parents[1] / "target/prover"
    )
)


class InstallChecks:
    def make_release(self, version="0.1.0"):
        release = self.cwd / "local release"
        root = Path(self.env["PROVER_ROOT"])
        rows = [f"lean-prover-blood {version}"]
        for path in [
            "bin/prover",
            "agent/leantools/ProverTool.lean",
            "benchmark/problems.json",
            "blood/templates.json",
            "lean/lean-toolchain",
            "lean/lakefile.toml",
        ]:
            target = release / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(BINARY if path == "bin/prover" else root / path, target)
            rows.append(f"{hashlib.sha256(target.read_bytes()).hexdigest()}  {path}")
        raw = ("\n".join(rows) + "\n").encode()
        (release / "BLOOD-RELEASE").write_bytes(raw)
        return release, hashlib.sha256(raw).hexdigest()

    def test_native_install_relocatable(self):
        release, pin = self.make_release()
        cmd = ("update", "--offline", "--from", release, "--sha256", pin)
        prefix = self.cwd / "my λ prefix"
        launcher = prefix / "bin/prover"
        details = self.cli(*cmd, "--check")
        self.assertIn(pin, details.stdout)
        self.assertFalse(prefix.exists())
        self.assertFalse((self.cwd / ".prover/releases.json").exists())
        self.cli(*cmd, "--install", "--prefix", prefix, "--version", "0.1.0")
        self.assertTrue(launcher.is_symlink())
        first = launcher.resolve()
        self.assertEqual(first.read_bytes(), BINARY.read_bytes())
        self.assertEqual(first.parent.parent.name, pin)
        self.cli(*cmd, "--install", "--prefix", prefix)
        self.assertEqual(launcher.resolve(), first)
        second, new_pin = self.make_release("0.2.0")
        self.cli(*cmd, "--install", "--prefix", prefix, code=2)
        self.assertEqual(launcher.resolve(), first)
        self.cli(
            "update",
            "--offline",
            "--from",
            second,
            "--install",
            "--prefix",
            prefix,
            "--sha256",
            new_pin,
        )
        self.assertEqual(launcher.resolve().parent.parent.name, new_pin)
        self.assertTrue(first.exists())
        moved = self.cwd / "moved"
        prefix.rename(moved)
        proc = subprocess.run(
            [moved / "bin/prover", "call", "problems", "{}", "--offline", "--no-model"],
            cwd=self.cwd,
            env={"HOME": str(self.cwd), "PATH": ""},
            capture_output=True,
            check=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.stderr, "")
        self.assertEqual(
            json.loads(proc.stdout)["result"]["problems"],
            json.loads((release / "benchmark/problems.json").read_text()),
        )

    def test_native_install_rejects_bad_release(self):
        release, pin = self.make_release()
        prefix = self.cwd / "native"
        args = (
            "update",
            "--from",
            release,
            "--install",
            "--prefix",
            prefix,
            "--offline",
        )
        self.cli(*args, "--version", "0.5", code=2)
        self.cli(*args, "--sha256", "a" * 64, code=2)
        manifest = release / "BLOOD-RELEASE"
        original = manifest.read_text()
        for bad in ["../other", "/absolute", "agent/.config", "bin/prover"]:
            manifest.write_text(original + "0" * 64 + "  " + bad + "\n")
            self.cli(*args, code=2)
        manifest.write_text(original)
        victim = release / "blood/templates.json"
        victim.write_text("changed")
        self.assertIn("mismatch", self.cli(*args, "--sha256", pin, code=2).stderr)
        victim.unlink()
        victim.symlink_to(Path(self.env["PROVER_ROOT"]) / "blood/templates.json")
        self.cli(*args, code=2)
        self.assertFalse((prefix / "bin/prover").exists())

    def test_native_install_preserves_unmanaged_commands(self):
        release, _ = self.make_release()
        cmd = ("update", "--from", release, "--offline", "--install")
        dst = self.cwd / ".local/bin/prover"
        dst.parent.mkdir(parents=True)
        dst.write_text("original")
        self.cli(*cmd, code=2)
        self.assertEqual(dst.read_text(), "original")
        dst.unlink()
        dst.symlink_to(self.cwd / "not installed")
        self.cli(*cmd, code=2)
        self.assertEqual(dst.readlink(), self.cwd / "not installed")
        self.cli("update", "--prefix", self.cwd, code=2)

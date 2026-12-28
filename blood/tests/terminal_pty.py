"""Pseudo-terminal integration checks for the native screen and line mode."""

import base64
import fcntl
import json
import os
import re
import select
import signal
import struct
import subprocess
import termios
import time
from contextlib import contextmanager
from pathlib import Path

ESC = b"\x1b"
ENTER = b"\r"
OPEN = ESC + b"[?1049h"
CLOSE = ESC + b"[?1049l"
SGR = re.compile(rb"\x1b\[[0-9;]*m")


class ScreenProcess:
    def __init__(self, case, master, slave, proc):
        self.case = case
        self.master = master
        self.slave = slave
        self.proc = proc
        self.seen = bytearray()

    def resize(self, rows, cols):
        fcntl.ioctl(
            self.slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0)
        )

    def wait(self, marker, seconds=8):
        if isinstance(marker, str):
            marker = marker.encode()
        data = bytearray()
        deadline = time.monotonic() + seconds
        while marker not in data:
            if select.select([self.master], [], [], 0.1)[0]:
                data.extend(os.read(self.master, 65536))
                continue
            if self.proc.poll() is not None or time.monotonic() >= deadline:
                self.case.fail(
                    f"Missing {marker!r}, exit={self.proc.poll()}, "
                    f"terminal output={bytes(data[-400:])!r}"
                )
        self.seen.extend(data)
        return bytes(data)

    def send(self, keys, marker):
        if isinstance(keys, str):
            keys = keys.encode()
        os.write(self.master, keys)
        return self.wait(marker)


class ScreenChecks:
    @contextmanager
    def screen(self, *args, rows=22, cols=105, env=None, line=False, model=False):
        binary = os.environ.get(
            "PROVER_BINARY", Path(__file__).resolve().parents[1] / "target/prover"
        )
        master, slave = os.openpty()
        before = termios.tcgetattr(slave)
        try:
            fcntl.ioctl(
                slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0)
            )
            with subprocess.Popen(
                [
                    str(Path(binary).resolve()),
                    "tui",
                    "--offline",
                    *(["--model", "fixture"] if model else ["--no-model"]),
                    "--no-record",
                    *args,
                ],
                cwd=self.cwd,
                env={**self.env, "TERM": "xterm-256color", **(env or {})},
                stdin=slave,
                stdout=slave,
                stderr=subprocess.PIPE,
            ) as child:
                term = ScreenProcess(self, master, slave, child)
                try:
                    term.wait(b"proved  > " if line else OPEN)
                    yield term
                    self.assertEqual(child.wait(8), 0)
                    self.assertEqual(termios.tcgetattr(slave), before)
                    stderr = child.stderr.read()
                    if "--extensions" in args:
                        self.assertEqual(len(stderr.splitlines()), 1)
                        self.assertIn(b"[extensions warn] loading extensions", stderr)
                        self.assertIn(b"fully trusted", stderr)
                    else:
                        self.assertEqual(stderr, b"")
                    self.assertNotIn(b"fixture-key", term.seen)
                    if line:
                        self.assertNotIn(OPEN, term.seen)
                    else:
                        self.assertIn(CLOSE, term.seen)
                        self.assertIn(ESC + b"[?2004l", term.seen)
                        self.assertIn(ESC + b"[?1006l", term.seen)
                        self.assertIn(ESC + b"[?1002l", term.seen)
                finally:
                    if child.poll() is None:
                        child.kill()
                        child.wait()
        finally:
            os.close(master)
            os.close(slave)

    def test_screen_browse_and_edit(self):
        with self.screen() as term:
            term.send(b"j", b"2/108 problems")
            term.send(ESC + b"[A", b"1/108 problems")
            term.send(b"G", b"108/108 problems")
            term.send(b"0", b"1/108 problems")
            term.send("/cauchy\r", b"/2 problems")
            term.send(ENTER, b"Statement  ")
            term.send(ESC, "Filter  cauchy")
            term.send(ESC, b"/108 problems")
            term.send(b"?", b"Keyboard shortcuts")
            term.send(ESC + b"[6~", b"Command prompt")
            term.send(b"\x0b", b"Commands")
            term.send(b"work\t3\r", b"Proof workers  3")
            term.send(b":" + ESC + b"[A", b"/workers 3")
            term.send(b"\x7f2\r", b"Proof workers  2")
            term.send(b"/model\r", b"Lean automation only")
            term.send(b"r", b"Run visible pending problems?")
            term.send(b"n", b"Ready")
            term.send(b"q", CLOSE)

    def test_screen_queue_and_stop(self):
        with self.screen() as term:
            term.send(b"w2\r", b"Proof workers  2")
            term.send(b":/run 3\r", b"1 queued")
            term.send(b"s", b"Stopped after the current group")
            self.assertIn(b"2/2 proved", term.seen)
            self.assertNotIn(b"3/3 proved", term.seen)
            term.send(b"jjp", b"3/3 proved")
            term.send(b" ", b"4/4 proved")
            term.send(b":/stats\r", b"/stats")
            term.send(b":/new\r", b"0/0 proved")
            term.send(b"p", b"verified")
            term.send(b"q", CLOSE)

    def test_screen_stop_prevents_another_model_call(self):
        replies = self.cwd / "proof-replies.json"
        replies.write_text(json.dumps(["unknown_tactic", "trivial"]))
        pause = self.cwd / "pause-reply"
        pause.touch()
        with self.screen(model=True) as term:
            term.send(b":/prove theorem activeUNRESOLVED : True\r", b"Proving")
            deadline = time.monotonic() + 5
            while not (self.cwd / "request-received").exists():
                if time.monotonic() > deadline:
                    self.fail("The model did not receive the first proof request")
                time.sleep(0.01)
            term.send(b"s", b"Stopping")
            pause.unlink()
            term.wait(b"Stopped after the current group")
            self.assertEqual(json.loads(replies.read_text()), ["trivial"])
            term.send(ESC, b"/108 problems")
            term.send(b":/prove theorem newUNRESOLVED : True\r", b"1/2 proved")
            self.assertEqual(json.loads(replies.read_text()), [])
            term.send(b"q", CLOSE)

    def test_screen_branch_worker(self):
        root = self.cwd / ".prover/sessions"
        root.mkdir(parents=True)
        source = root / "prior.jsonl"
        source.write_text(
            '{"event":"start","problem_id":"test","statement":"theorem t : True"}\n'
            '{"event":"llm_response","body":"intro"}\n'
        )
        replies = self.cwd / "proof-replies.json"
        replies.write_text(json.dumps(["Use a simpler tactic.", "trivial"]))
        pause = self.cwd / "pause-reply"
        pause.touch()
        with self.screen(model=True) as term:
            term.send(b":/resume prior\r", b"/resume")
            term.send(b":/fork 1\r", b"Proving")
            limit = time.monotonic() + 5
            while not (self.cwd / "request-received").exists():
                self.assertLess(time.monotonic(), limit)
                time.sleep(0.02)
            term.send(b"j", b"2/108 problems")
            pause.unlink()
            term.wait("1/1 proved")
            self.assertIn(b"2 model calls", term.seen)
            self.assertEqual(json.loads(replies.read_text()), [])
            term.send(b"q", CLOSE)

    def test_screen_themes(self):
        folder = self.cwd / "My Themes"
        folder.mkdir()
        roles = [
            "screen_background",
            "screen_text",
            "chrome_background",
            "chrome_text",
            "muted_text",
            "sidebar_background",
            "border",
            "prompt_background",
            "prompt_text",
            "prompt_border",
            "accent",
            "success",
            "error",
            "warn",
        ]
        colors = dict.fromkeys(roles, "#01020F")
        colors["accent"] = "#FEaa44"
        for name, palette in [
            ("Night Sky", colors),
            ("high-contrast", colors),
            ("unsafe", dict(colors, accent="\x1b]52;c;AAAA\x07")),
            ("missing", {"accent": "#111111"}),
        ]:
            (folder / f"{name}.json").write_text(
                json.dumps({"name": name, "colors": palette})
            )
        (folder / "broken.json").write_text("{")
        env = {"PROVER_THEMES_DIR": str(folder), "COLORTERM": "truecolor"}
        with self.screen(env=env, cols=145) as term:
            term.send(b":/theme\r", b"high-contrast, plain, Night Sky")
            term.send(b":/theme unsafe\r", b"unknown theme")
            term.send(b"\x15/theme missing\r", b"unknown theme")
            term.send(b"\x15/theme high-contrast\r", b"Theme  high-contrast")
            self.assertIn(b"38;2;124;196;255;48;2;0;0;0", term.seen)
            term.send(b":/theme Night Sky\r", b"Theme  Night Sky")
            self.assertIn(b"38;2;254;170;68;48;2;1;2;15", term.seen)
            self.assertNotIn(ESC + b"]52;", term.seen)
            term.send(b"q", CLOSE)
        with self.screen(env=env) as term:
            term.send(b"j", b"2/108 problems")
            self.assertIn(b"38;2;254;170;68;48;2;1;2;15", term.seen)
            term.send(b"q", CLOSE)
        with self.screen(env={**env, "NO_COLOR": "1"}) as term:
            term.send(b"j", b"2/108 problems")
            self.assertIsNone(SGR.search(term.seen))
            term.send(b"q", CLOSE)

    def test_screen_title_and_notifications(self):
        with self.screen(env={"TERM_PROGRAM": "kitty"}) as term:
            term.send(b"j", b"2/108 problems")
            self.assertEqual(term.seen.count(ESC + b"]0;Prover | 108 problems"), 1)
            term.send(b"p", b"1/1 proved")
            self.assertIn(ESC + b"]99;;prover run finished" + ESC + b"\\", term.seen)
            self.assertIn("Prover | 108 problems · proved 1".encode(), term.seen)
            term.send(b"q", CLOSE)
            self.assertIn(ESC + b"]0;Prover\x07", term.seen)
        config = self.cwd / ".prover/tui.json"
        config.parent.mkdir(exist_ok=True)
        config.write_text(
            json.dumps({"window_title_updates": False, "notification": "bell"})
        )
        with self.screen() as term:
            term.send(b"p", b"1/1 proved")
            term.send(b"q", CLOSE)
            self.assertNotIn(ESC + b"]0;", term.seen)
            self.assertEqual(term.seen.count(b"\x07"), 1)
        with self.screen(env={"CI": "true", "TERM_PROGRAM": "kitty"}) as term:
            term.send(b"p", b"1/1 proved")
            term.send(b"q", CLOSE)
            self.assertNotIn(ESC + b"]", term.seen)
            self.assertNotIn(b"\x07", term.seen)

    def test_screen_pane_drag_and_saved_settings(self):
        config = self.cwd / ".prover/tui.json"
        config.parent.mkdir(exist_ok=True)
        config.write_text(json.dumps({"notification": "off"}))
        with self.screen() as term:
            term.send(ESC + b"[<0;10;5M", b"2/108 problems")
            term.send(ESC + b"[<64;10;5M", b"1/108 problems")
            term.send(
                ESC + b"[<0;48;6M" + ESC + b"[<32;30;6M" + ESC + b"[<0;30;6m",
                b"Problem pane  28 columns",
            )
            term.send(b":/theme plain\r", b"Theme  plain")
            term.send(b":/thinking high\r", b"Thinking  high")
            term.send(b"q", CLOSE)
        prefs = json.loads(config.read_text())
        self.assertEqual(prefs["problem_pane_width"], 28)
        self.assertEqual(prefs["theme"], "plain")
        self.assertEqual(prefs["notification"], "off")
        self.assertEqual(prefs["thinking_level"], "high")
        with self.screen() as term:
            click = ESC + b"[<0;30;5M" + ESC + b"[<0;30;5m"
            term.send(click + click, b"Problem pane  46 columns")
            term.send(b"q", CLOSE)
        self.assertEqual(json.loads(config.read_text())["problem_pane_width"], 46)

    def test_screen_live_cost_meter(self):
        profiles = self.cwd / ".prover/models.json"
        profiles.parent.mkdir(exist_ok=True)
        profiles.write_text(
            json.dumps(
                {
                    "profiles": [
                        {
                            "name": "fixture",
                            "provider": "openai",
                            "cost_in": 1,
                            "cost_out": 2,
                        }
                    ]
                }
            )
        )
        (self.cwd / "proof-replies.json").write_text(
            json.dumps(["unknown_tactic", "trivial"])
        )
        pause = self.cwd / "pause-second"
        pause.touch()
        with self.screen(model=True) as term:
            term.send(b":/prove theorem meterUNRESOLVED : True\r", "Proving")
            frame = term.wait("USD 0.000013")
            self.assertIn(b"10 tokens", frame)
            self.assertTrue(pause.exists())
            pause.unlink()
            term.wait("USD 0.000026")
            if b"1/1 proved" not in term.seen:
                term.wait("1/1 proved")
            self.assertIn(b"20 tokens", term.seen)
            term.send(b":/new\r", b"0/0 proved")
            term.send(b"q", CLOSE)

    def test_screen_model_profiles(self):
        file = self.cwd / ".prover/models.json"
        file.parent.mkdir(exist_ok=True)
        file.write_text(
            json.dumps(
                {
                    "active": "first",
                    "profiles": [
                        {
                            "name": "first",
                            "base_url": "http://localhost:5555",
                            "api_key": "profile-private",
                        }
                    ],
                }
            )
        )
        with self.screen(model=True) as term:
            term.send(b"m", b"Model profiles")
            term.send(b"a", b"/models add ")
            term.send(b"second@openai\r", b"Saved profile second")
            term.send(b"\x0f", b"Model profiles")
            term.send(b"j", b">  second")
            term.send(ENTER, b"Selected model  second")
            term.send(b"m", b"Model profiles")
            term.send(b"e", b"/models edit second")
            term.send(
                b'\x15/models edit second {"label":"Research","context_window":800}\r',
                b"Saved profile second",
            )
            store = json.loads(file.read_text())
            self.assertEqual(store["active"], "second")
            self.assertEqual(store["profiles"][1]["label"], "Research")
            self.assertEqual(store["profiles"][1]["provider"], "openai")
            term.send(b"m", b"Model profiles")
            term.send(b"d", b"Delete saved profile second?")
            term.send(b"n", b"Active profile  second")
            self.assertEqual(len(json.loads(file.read_text())["profiles"]), 2)
            term.send(b"dy", b"Deleted profile second")
            self.assertNotIn("active", json.loads(file.read_text()))
            term.send(b"e", b"/models edit first")
            self.assertNotIn(b"profile-private", term.seen)
            term.send(ESC, b"Ready")
            term.send(b"q", CLOSE)
        self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(
            json.loads(file.read_text())["profiles"][0]["api_key"], "profile-private"
        )

    def test_screen_safe_paste_and_unicode(self):
        with self.screen() as term:
            term.send(ESC + b"[200~q\r/run 9\r" + ESC + b"[201~", "q↵/run 9")
            self.assertNotIn(b"Proving", term.seen)
            term.send(b"\x15", b"Enter Prove")
            term.send("theorem 集合α : Tru", "集合α : Tru")
            term.send("e!" + "\x7f\r", b"1/1 proved")
            term.send(b":/reload\r", b"Reloaded 108 problems")
            term.send(b"y", ESC + b"]52;c;")
            statement = (
                "theorem prover_add_comm_nat (a b : ℕ) : a + b = b + a := by\n  sorry"
            )
            self.assertIn(base64.b64encode(statement.encode()), term.seen)
            term.send(b"\x03", CLOSE)

    def test_screen_resize_and_signals(self):
        with self.screen(env={"NO_COLOR": "1"}) as term:
            term.resize(12, 48)
            term.wait(b"1/108 problems")
            term.resize(5, 29)
            term.wait(b"Resize to")
            term.resize(23, 112)
            term.wait("add_comm_nat  ·  trivial")
            self.assertIsNone(SGR.search(term.seen))
            term.proc.send_signal(signal.SIGTERM)
            term.wait(CLOSE)

    def test_screen_catalog_controls(self):
        path = self.cwd / "untrusted.json"
        path.write_text(
            json.dumps(
                [
                    {
                        "id": "\x1b]52;c;AAAA\x07",
                        "difficulty": "test",
                        "statement": "theorem malicious : True\x1b[0J",
                    }
                ]
            )
        )
        with self.screen("--problems", path) as term:
            term.send(ENTER, b"hidden unsafe terminal text")
            term.send(b"q", CLOSE)
            self.assertNotIn(b"\x1b]52", term.seen)
            self.assertNotIn(b"\x1b[0J", term.seen)

    def test_screen_extensions(self):
        plugin = self.cwd / "echo_screen.py"
        plugin.write_text(
            "def setup(api):\n"
            '    api.register_command("echo", {"handler":lambda args,ctx:"returned " + args})\n'
            "def on_input(ctx, text):\n"
            '    if text == "alias": return "/stats"\n'
        )
        with self.screen("--extensions", plugin) as term:
            term.send("/echo αβ\r", "returned αβ")
            term.send(b":alias\r", b"/stats")
            term.send(b"\x12", b"Reloaded 108 problems")
            term.send(b":/extensions\r", b"Extension commands")
            term.send(b":/quit\r", CLOSE)

    def test_terminal_line_fallback(self):
        for args, env, rows in [
            (("--line",), None, 20),
            ((), {"TERM": "dumb"}, 20),
            ((), None, 0),
        ]:
            with (
                self.subTest(args=args, env=env, rows=rows),
                self.screen(*args, env=env, rows=rows, line=True) as term,
            ):
                term.send(b"j\n", b"mul_comm_nat")
                os.write(term.master, b"/quit\n")

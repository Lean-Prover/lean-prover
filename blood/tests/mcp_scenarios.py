"""Full-duplex MCP checks with the actual native process and stdio pipes."""

import json
import queue
import subprocess
import threading
import time


def call(request_id, tool, params, progress=None):
    payload = {"name": tool, "arguments": params}
    if progress is not None:
        payload["_meta"] = {"progressToken": progress}
    return {
        "jsonrpc": "2.0",
        "method": "tools/call",
        "params": payload,
        "id": request_id,
    }


class McpChecks:
    def test_mcp_live_cancellation(self):
        original = "theorem t : True := by sorry -- waitForMcpTest\n"
        self.file.write_text(original)
        config = self.cwd / ".prover"
        config.mkdir(exist_ok=True)
        (config / "permissions.json").write_text('{"mode":"auto"}')
        ready = self.cwd / "mcp-busy"
        proceed = self.cwd / "mcp-go"
        with subprocess.Popen(
            [self.native_binary, "mcp", "--offline", "--no-model"],
            cwd=self.cwd,
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as child:
            messages = queue.Queue()

            def output():
                for line in child.stdout:
                    messages.put(line)

            reader = threading.Thread(target=output, daemon=True)
            reader.start()

            def send(msg):
                child.stdin.write(json.dumps(msg) + "\n")
                child.stdin.flush()

            def receive():
                return json.loads(messages.get(timeout=4))

            try:
                send(call(7, "fill_gaps", {"path": self.file.name, "write": True}, "α"))
                started = receive()
                self.assertEqual(started["method"], "notifications/progress")
                self.assertEqual(
                    started["params"],
                    {"progressToken": "α", "progress": 1, "message": "started"},
                )
                end = time.monotonic() + 4
                while not ready.exists() and time.monotonic() < end:
                    time.sleep(0.01)
                self.assertTrue(ready.exists())
                send({"method": "ping", "id": 8})
                self.assertEqual(receive()["id"], 8)
                send(call("7", "problems", {"difficulty": "easy"}))
                send({"method": "notifications/cancelled", "params": {"requestId": 7}})
                send({"method": "ping", "id": 9})
                actual = []
                ack = receive()
                if ack.get("id") == "7":
                    actual.append(ack)
                    ack = receive()
                self.assertEqual(ack["id"], 9)
                proceed.touch()
                child.stdin.close()
                self.assertEqual(child.wait(timeout=10), 0)
                reader.join(3)
                self.assertFalse(reader.is_alive())
                while not messages.empty():
                    actual.append(receive())
                self.assertEqual([r.get("id") for r in actual], ["7"])
                self.assertTrue(actual[0]["result"]["structuredContent"]["problems"])
                self.assertEqual(child.stderr.read(), "")
                self.assertEqual(self.file.read_text(), original)
                self.assertFalse(list(self.cwd.rglob("run-*")))
            finally:
                proceed.touch()
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=3)

    def test_mcp_progress_and_response_integrity(self):
        options = {
            "statement": "theorem t : True",
            "max_steps": "3",
            "seconds": 10.0,
            "cost_budget_usd": "0.125",
        }
        requests = [call("p", "prove_theorem", options, 0)]
        requests.extend(call(i, "problems", {}) for i in range(12))
        result = self.cli(
            "mcp", "--offline", "--no-model", data="\n".join(map(json.dumps, requests))
        )
        self.assertFalse(result.stderr)
        frames = list(map(json.loads, result.stdout.splitlines()))
        progress = [
            m["params"] for m in frames if m.get("method") == "notifications/progress"
        ]
        self.assertGreaterEqual(len(progress), 2)
        self.assertTrue(all(m["progressToken"] == 0 for m in progress))
        self.assertEqual(
            [m["progress"] for m in progress], list(range(1, len(progress) + 1))
        )
        ids = [m["id"] for m in frames if "id" in m]
        self.assertCountEqual(ids, [m["id"] for m in requests])
        for row in frames:
            if "id" not in row:
                continue
            reply = row["result"]
            self.assertFalse(reply["isError"])
            self.assertEqual(
                reply["structuredContent"], json.loads(reply["content"][0]["text"])
            )
            if row["id"] == "p":
                self.assertTrue(reply["structuredContent"]["proved"])
            else:
                self.assertEqual(len(reply["structuredContent"]["problems"]), 108)

    def test_mcp_nested_progress(self):
        steps = [
            {"name": "problems", "arguments": {"difficulty": difficulty}}
            for difficulty in ("easy", "hard")
        ]
        script = 'tool("problems", {"difficulty": "trivial"})["problems"][0]["id"]'
        batch = [
            call(1, "workflow", {"steps": steps}, "wf"),
            call(2, "code_mode", {"script": script}, 42),
            call(3, "problems", {"difficulty": "hard"}),
        ]
        result = self.cli(
            "mcp", "--offline", "--no-model", data=json.dumps(batch) + "\n"
        )
        self.assertFalse(result.stderr)
        *events, replies = map(json.loads, result.stdout.splitlines())
        self.assertTrue(all(e["method"] == "notifications/progress" for e in events))
        self.assertEqual(
            [(e["params"]["progressToken"], e["params"]["progress"]) for e in events],
            [("wf", 1), ("wf", 2), ("wf", 3), (42, 1), (42, 2)],
        )
        self.assertEqual([r["id"] for r in replies], [1, 2, 3])
        workflow, code, plain = [r["result"]["structuredContent"] for r in replies]
        self.assertEqual(len(workflow["value"]), 2)
        self.assertEqual(workflow["value"][1], plain)
        self.assertEqual(code["value"], "add_comm_nat")

    def test_mcp_rejects_invalid_nested_arguments(self):
        steps = [
            {
                "name": "prove_theorem",
                "arguments": {"statement": "theorem t : True", **opts},
            }
            for opts in (
                {"seconds": True},
                {"seconds": "7201"},
                {"cost_budget_usd": "NaN"},
                {"max_steps": 1.5},
                {"max_steps": "1.0"},
                {"token_budget": "-1"},
            )
        ]
        steps.append(
            {
                "name": "review_patch",
                "arguments": {
                    "path": self.file.name,
                    "source": "import Init\n#eval 1\n",
                    "base_sha256": "0" * 64,
                },
            }
        )
        batch = [call(i, "workflow", {"steps": [step]}) for i, step in enumerate(steps)]
        result = self.cli("mcp", "--offline", "--no-model", data=json.dumps(batch))
        replies = json.loads(result.stdout)
        self.assertEqual(len(replies), len(steps))
        for reply in replies:
            self.assertTrue(reply["result"]["isError"], reply)
        self.assertIn("program construct", replies[-1]["result"]["content"][0]["text"])

"""Inspect the request and reply formats at the provider process boundary."""

import base64
import json

GIF = "R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=="


def chat_reply(wire, text="", calls=()):
    usage = {"input_tokens": 11, "output_tokens": 4}
    if wire == "anthropic":
        parts = [{"type": "thinking", "thinking": "private-block"}]
        if text:
            parts.append({"type": "text", "text": text})
        for ident, name, args in calls:
            parts.append({"type": "tool_use", "name": name, "id": ident, "input": args})
        return {
            "role": "assistant",
            "content": parts,
            "stop_reason": "tool_use" if calls else "end_turn",
            "usage": usage,
        }
    if wire == "responses":
        parts = [{"type": "reasoning", "summary": [{"text": "private-block"}]}]
        if text:
            parts.append(
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": text}],
                }
            )
        for ident, name, args in calls:
            parts.append(
                {
                    "type": "function_call",
                    "call_id": ident,
                    "id": "fc_" + ident,
                    "name": name,
                    "arguments": json.dumps(args),
                }
            )
        return {"output": parts, "usage": usage, "status": "completed"}
    msg = {
        "role": "assistant",
        "content": text or None,
        "reasoning_content": "private-block",
    }
    if calls:
        msg["tool_calls"] = [
            {
                "type": "function",
                "id": ident,
                "function": {"name": name, "arguments": json.dumps(args)},
            }
            for ident, name, args in calls
        ]
    return {
        "choices": [
            {"message": msg, "finish_reason": "tool_calls" if calls else "stop"}
        ],
        "usage": {"prompt_tokens": 11, "completion_tokens": 4},
    }


class ChatChecks:
    def routed_chat(
        self, wire, replies, *args, code=0, env=None, prompt="Please inspect"
    ):
        config = self.cwd / ".prover"
        config.mkdir(exist_ok=True)
        (config / "providers.json").write_text(
            json.dumps(
                {
                    "providers": [
                        {
                            "name": "fixture",
                            "base_url": "http://localhost:20006/v1",
                            "kind": {
                                "openai": "openai_compatible",
                                "responses": "openai_responses",
                                "anthropic": "anthropic",
                            }[wire],
                        }
                    ]
                }
            )
        )
        script = self.cwd / "chat-replies.json"
        script.write_text(json.dumps(replies))
        capture = self.cwd / "chat-prompts.jsonl"
        capture.unlink(missing_ok=True)
        proc = self.cli(
            "code",
            "--offline",
            "--json",
            "--provider",
            "fixture",
            "--model",
            "sample",
            *args,
            prompt,
            code=code,
            env=env,
        )
        self.assertEqual(proc.stderr, "")
        self.assertEqual(json.loads(script.read_text()), [])
        self.sent = list(map(json.loads, capture.read_text().splitlines()))
        self.assertNotIn("private-block", capture.read_text())
        return json.loads(proc.stdout)

    def test_chat_provider_formats(self):
        (self.cwd / "AGENTS.md").write_text("Use the project style.")
        (self.cwd / ".prover.md").write_text("Use the local library.")
        for wire, endpoint in [
            ("openai", "chat/completions"),
            ("responses", "responses"),
            ("anthropic", "messages"),
        ]:
            with self.subTest(wire=wire):
                calls = [
                    ("read_1", "read", {"path": self.file.name}),
                    ("write_2", "write", {"path": "output", "content": "no"}),
                ]
                result = self.routed_chat(
                    wire,
                    [
                        chat_reply(wire, "Checking.", calls),
                        chat_reply(wire, "Finished."),
                    ],
                    "--session-id",
                    wire,
                )
                self.assertEqual(result["answer"], "Finished.")
                self.assertEqual(result["tokens"], 30)
                self.assertEqual(result["model_calls"], 2)
                self.assertEqual(
                    [row["name"] for row in result["tools"]], ["read", "write"]
                )
                self.assertIn("permission", result["tools"][1]["error"])
                self.assertFalse((self.cwd / "output").exists())
                start, end = self.sent
                self.assertEqual(start["url"], "http://localhost:20006/v1/" + endpoint)
                self.assertIn("Use the project style.", json.dumps(start))
                self.assertIn("Use the local library.", json.dumps(start))
                self.assertIn("theorem t : True", json.dumps(end))
                tools = {
                    t.get("function", t)["name"]: t.get("function", t)
                    for t in start["tools"]
                }
                self.assertEqual(len(tools), 19)
                self.assertNotIn("workflow", tools)
                params = "input_schema" if wire == "anthropic" else "parameters"
                self.assertEqual(tools["read"][params]["required"], ["path"])
                self.assertFalse(tools["fill_gaps"][params]["additionalProperties"])
                self.assertEqual(
                    tools["fill_gaps"][params]["properties"]["write"]["enum"], [False]
                )
                if wire == "anthropic":
                    user, assistant, results = end["messages"]
                    self.assertEqual(user["content"], "Please inspect")
                    self.assertEqual(assistant["content"][1]["id"], "read_1")
                    self.assertEqual(results["role"], "user")
                    self.assertEqual(
                        [item["tool_use_id"] for item in results["content"]],
                        ["read_1", "write_2"],
                    )
                    self.assertTrue(results["content"][1]["is_error"])
                elif wire == "responses":
                    self.assertFalse(end["store"])
                    items = end["input"][2:]
                    self.assertEqual(
                        [row["type"] for row in items],
                        ["function_call"] * 2 + ["function_call_output"] * 2,
                    )
                    self.assertEqual(
                        [row["call_id"] for row in items], ["read_1", "write_2"] * 2
                    )
                    self.assertEqual(json.loads(items[0]["arguments"]), calls[0][2])
                else:
                    system, user, assistant, *results = end["messages"]
                    self.assertEqual(system["role"], "system")
                    self.assertEqual(user["content"], "Please inspect")
                    self.assertEqual(assistant["content"], "Checking.")
                    self.assertEqual(assistant["tool_calls"][0]["id"], "read_1")
                    self.assertEqual(
                        [m["tool_call_id"] for m in results], ["read_1", "write_2"]
                    )
                saved = self.cwd / ".prover/chats" / f"{wire}.jsonl"
                self.assertNotIn("private-block", saved.read_text())
                records = list(map(json.loads, saved.read_text().splitlines()))
                self.assertEqual(records[2]["usage"]["totalTokens"], 15)
                self.assertEqual(records[2]["content"][1]["id"], "read_1")
                self.assertEqual(
                    [r["toolCallId"] for r in records[3:5]], ["read_1", "write_2"]
                )

    def test_chat_explicit_text_protocol(self):
        obj = {"tool": "read", "arguments": {"path": self.file.name}}
        reply = chat_reply("openai", json.dumps(obj))
        result = self.routed_chat("openai", [reply], "--no-record")
        self.assertEqual(result["tools"], [])
        self.assertEqual(json.loads(result["answer"]), obj)
        result = self.routed_chat(
            "openai", [reply, chat_reply("openai", "OK")], "--text-tools", "--no-record"
        )
        self.assertEqual(result["tools"][0]["name"], "read")
        self.assertNotIn("tools", self.sent[0])
        messages = self.sent[1]["messages"][1]["content"].splitlines()
        self.assertEqual(
            [json.loads(m)["role"] for m in messages], ["user", "assistant", "tool"]
        )

    def test_chat_invalid_batch_never_runs(self):
        write = ("first", "write", {"path": "danger", "content": "should never run"})
        env = {**self.env, "PROVER_PERMISSION_MODE": "auto"}
        for extra, error in [
            (("first", "list_files", {}), "duplicate"),
            (("another", "read", []), "invalid"),
        ]:
            reply = chat_reply("openai", calls=[write, extra])
            result = self.routed_chat("openai", [reply], "--no-record", code=1, env=env)
            self.assertIn(error, result["error"])
            self.assertFalse((self.cwd / "danger").exists())
            self.assertEqual(result["tools"], [])
        reply = chat_reply("openai", calls=[write])
        reply["choices"][0]["finish_reason"] = "length"
        result = self.routed_chat("openai", [reply], "--no-record", code=1, env=env)
        self.assertIn("output limit", result["error"])
        self.assertFalse((self.cwd / "danger").exists())

    def test_chat_inline_images(self):
        path = self.cwd / "diagram.gif"
        path.write_bytes(base64.b64decode(GIF))
        for wire in ["anthropic", "responses", "openai"]:
            with self.subTest(wire=wire):
                read = chat_reply(
                    wire, calls=[("picture", "read", {"path": path.name})]
                )
                finish = chat_reply(wire, "<think>private-block</think>\nReceived.")
                result = self.routed_chat(wire, [read, finish], "--no-record")
                self.assertNotIn(GIF, json.dumps(self.sent))
                self.assertIn("image content omitted", json.dumps(self.sent[1]))
                self.assertEqual(result["answer"], "Received.")
                result = self.routed_chat(
                    wire, [read, finish], "--images", "--session-id", wire
                )
                self.assertNotIn(GIF, json.dumps(result))
                end = self.sent[-1]
                if wire == "anthropic":
                    item = end["messages"][-1]["content"][0]["content"][1]
                    self.assertEqual(
                        item["source"],
                        {
                            "type": "base64",
                            "media_type": "image/gif",
                            "data": GIF,
                        },
                    )
                elif wire == "responses":
                    item = end["input"][-1]["output"][1]
                    self.assertEqual(item["type"], "input_image")
                    self.assertEqual(item["image_url"], "data:image/gif;base64," + GIF)
                else:
                    self.assertEqual(end["messages"][-2]["role"], "tool")
                    item = end["messages"][-1]["content"][1]
                    self.assertEqual(
                        item["image_url"]["url"], "data:image/gif;base64," + GIF
                    )
                saved = self.cwd / ".prover/chats" / f"{wire}.jsonl"
                record = json.loads(saved.read_text().splitlines()[3])
                self.assertEqual(record["content"][1]["mimeType"], "image/gif")
                self.assertNotIn("private-block", saved.read_text())
                self.routed_chat(wire, [finish], "--session-id", wire)
                self.assertNotIn(GIF, json.dumps(self.sent))
                self.assertIn("image omitted", json.dumps(self.sent))
                self.routed_chat(wire, [finish], "--session-id", wire, "--images")
                self.assertIn(GIF, json.dumps(self.sent))

    def test_chat_context_and_image_permissions(self):
        (self.cwd / "denied.bin").write_bytes(base64.b64decode(GIF))
        (self.cwd / "AGENTS.md").write_text("restricted project content")
        (self.cwd / ".prover.md").symlink_to(self.cwd / "AGENTS.md")
        config = self.cwd / ".prover"
        config.mkdir()
        rules = {
            p: {"tool": "read", "pattern": p, "allow": False}
            for p in ["denied.bin", "AGENTS.md"]
        }
        (config / "permissions.json").write_text(
            json.dumps({"mode": "auto", "rules": rules})
        )
        read = chat_reply("openai", calls=[("picture", "read", {"path": "denied.bin"})])
        result = self.routed_chat(
            "openai", [read, chat_reply("openai", "Done")], "--images"
        )
        self.assertIn("denied", result["tools"][0]["error"])
        self.assertNotIn(GIF, json.dumps(self.sent))
        self.assertNotIn("restricted project content", json.dumps(self.sent))
        proc = self.cli(
            "code",
            "--model",
            "sample",
            "--json",
            "--images",
            "--text-tools",
            "task",
            code=2,
        )
        self.assertIn("native HTTP", json.loads(proc.stdout)["error"])

    def test_chat_resume_incomplete_batch(self):
        config = self.cwd / ".prover/chats"
        config.mkdir(parents=True)
        target = config / "saved.jsonl"
        call = {
            "type": "toolCall",
            "id": "exists",
            "name": "read",
            "arguments": {"path": "old.lean"},
        }
        records = [
            {"cwd": str(self.cwd), "started": "2026-02-01T12:00:00Z"},
            {"role": "user", "content": "older task"},
            {
                "role": "compactionSummary",
                "summary": "New starting point",
                "tokensBefore": 100,
            },
            {"role": "user", "content": [{"type": "text", "text": "Earlier task"}]},
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "private-block"},
                    call,
                    {
                        **call,
                        "id": "missing",
                        "name": "write",
                        "arguments": {"path": "unwanted", "content": "Lost result"},
                    },
                ],
            },
            {
                "role": "toolResult",
                "toolCallId": "exists",
                "toolName": "different",
                "content": [{"type": "text", "text": "Wrong tool"}],
            },
            {
                "role": "toolResult",
                "toolCallId": "exists",
                "toolName": "read",
                "content": [{"type": "text", "text": "Saved result"}],
            },
            {
                "role": "toolResult",
                "toolCallId": "detached",
                "toolName": "read",
                "content": [{"type": "text", "text": "Wrong call"}],
            },
        ]
        raw = "".join(json.dumps(item) + "\n" for item in records)
        target.write_text(raw + '{"incomplete"')
        result = self.routed_chat(
            "responses",
            [chat_reply("responses", "Continuing.")],
            "--continue",
            env={**self.env, "PROVER_PERMISSION_MODE": "auto"},
        )
        self.assertEqual(result["tools"], [])
        self.assertFalse((self.cwd / "unwanted").exists())
        self.assertTrue(target.read_text().startswith(raw))
        items = self.sent[0]["input"]
        self.assertIn("New starting point", json.dumps(items))
        self.assertIn("Saved result", json.dumps(items))
        for omitted in [
            "older task",
            "Wrong tool",
            "Wrong call",
            "Lost result",
            "missing",
        ]:
            self.assertNotIn(omitted, json.dumps(items))
        self.assertEqual(items[2]["type"], "function_call")
        self.assertEqual(items[3]["call_id"], "exists")
        self.assertEqual(items[3]["type"], "function_call_output")

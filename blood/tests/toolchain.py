#!/usr/bin/env python3
"""Controlled process fixtures for the CLI tests. No Lean semantics are implemented."""

import json
import os
import re
import sys
import time
from pathlib import Path

name = Path(sys.argv[0]).name
args = sys.argv[1:]
root = Path.cwd()
bin_dir = Path(sys.argv[0]).absolute().parent
standard_project = (root / "lakefile.toml").is_file() and (
    root / "lakefile.toml"
).read_text() == 'name = "ProverCheckerTest"\n'
assert "OPENAI_API_KEY" not in os.environ and "PROVER_TEST_PRIVATE" not in os.environ


def imported_messages(source):
    assert "set_option autoImplicit false" in source
    assert source.startswith("import Mathlib\n\n")
    if "namespace Original" not in source:
        if "theorem prover_brokenImport" in source:
            return [("error", f"unknown constant {i}") for i in range(5)]
        return []
    assert "end Original" in source and "end Imported" in source
    if "Lean.resolveGlobalName" in source:
        names = re.search(r"for word in \[(.*)\] do", source)[1].split(", ")
        result = []
        for qualifier in ("Left", "Nat"):
            for word in names:
                spelling = f"{qualifier}.range" if word == "`«range»" else ""
                result.append(("info", f"means [{spelling}]"))
        return result
    assert "isDefEq renamed y" in source and "getUsedConstants" in source
    if ": range n" in source.split("namespace Imported", 1)[1]:
        return [("error", "wrong range")]
    if "theorem prover_mismatch" in source:
        return [("error", "changed definition")]
    return []


if name in {"codex", "claude", "copilot"}:
    login = {
        "codex": ["login"],
        "claude": ["auth", "login", "--console"],
        "copilot": ["login", "--device-code"],
    }
    assert root != Path(os.environ["HOME"])
    if args == login[name]:
        print(f"{name} login fixture")
        sys.exit((Path.home() / "cancel").exists())
    assert "fixture-key" not in str(args) and "TestTask" not in str(args)
    assert "TestTask" in sys.stdin.read()
    if name == "codex":
        assert "--sandbox" in args and "read-only" in args
        assert "--no-subagents" in args and "shell_tool" in args and args[-1] == "-"
        print(
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": "codex replied"},
                }
            )
        )
        print(
            json.dumps(
                {
                    "type": "turn.completed",
                    "usage": {"input_tokens": 9, "output_tokens": 4},
                }
            )
        )
    elif name == "claude":
        assert args[args.index("--tools") + 1] == "" and "--strict-mcp-config" in args
        print(
            json.dumps(
                {
                    "result": "claude replied",
                    "usage": {"input_tokens": 5, "output_tokens": 6},
                }
            )
        )
    else:
        assert "--deny-tool=shell" in args and "--silent" in args
        print("copilot replied")
    sys.exit(0)

if name in {"uv", "pipx"}:
    (Path.home() / "invocation.json").write_text(json.dumps([name, *args]))
    sys.exit(1 if (Path.home() / "fail-install").exists() else 0)

if name == "bwrap":
    assert "--unshare-all" in args and "--die-with-parent" in args
    assert "--ro-bind" in args and "--bind" in args and "--chdir" in args
    assert "PROVER_SERVICE_TOKEN" not in os.environ
    inner = args[args.index("--") + 1 :]
    if inner[:2] == ["/bin/sh", "-ec"]:
        assert "PROVER_SERVICE_TOKEN" in inner[2]
    else:
        assert inner == ["lake", "env", "lean", "--version"]
    sys.exit(0)

if name == "lake" and args == ["env", "lean", "--server"]:

    def send(message):
        body = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False).encode()
        sys.stdout.buffer.write(
            f"Content-Length: {len(body)}\r\n\r\n".encode() + body[:3]
        )
        sys.stdout.flush()
        sys.stdout.buffer.write(body[3:])
        sys.stdout.flush()

    while True:
        head = sys.stdin.buffer.readline()
        if not head:
            sys.exit(1)
        length = int(head.partition(b":")[2].strip())
        assert sys.stdin.buffer.readline().strip() == b""
        frame = json.loads(sys.stdin.buffer.read(length))
        method = frame["method"]
        params = frame["params"]
        if (root / "trace-lsp").exists():
            with (root / "trace-lsp").open("a") as log:
                log.write(json.dumps({"pid": os.getpid(), **frame}) + "\n")
        reply = None
        if method == "initialize":
            assert params["rootUri"].startswith("file:///")
            reply = {"capabilities": {}}
        elif method == "textDocument/didOpen":
            td = params["textDocument"]
            assert "𝔸" in td["text"] and "α" not in td["uri"]
            assert "%CE%B1" in td["uri"]
        elif method == "textDocument/didChange":
            updated = params["textDocument"]
            assert updated["version"] == td["version"] + 1
            assert updated["uri"] == td["uri"]
            (change,) = params["contentChanges"]
            assert set(change) == {"text"}
            td = {**updated, "text": change["text"]}
        elif method == "textDocument/waitForDiagnostics":
            assert td["uri"] == params["uri"] and td["version"] == params["version"]
            for i in (td["version"], td["version"] + 8):
                diagnostics = [
                    {
                        "range": {"start": {"line": n}, "end": {"line": n}},
                        "message": "λ warning",
                    }
                    for n in ([0, 1] if i == td["version"] else [8])
                ]
                send(
                    {
                        "method": "textDocument/publishDiagnostics",
                        "params": {
                            "uri": td["uri"],
                            "version": i,
                            "diagnostics": diagnostics,
                        },
                    }
                )
        elif method == "textDocument/hover":
            assert params["position"] == {"line": 0, "character": 2}
            reply = {"contents": "⊢ A"}
        elif method == "$/lean/plainGoal":
            changed = root / "replace-lsp-input"
            if changed.is_file():
                assert root.name.startswith("blood test ") and (root / "trace-lsp").exists()
                target = root / ".lake/build/lib/lean/Test.olean"
                assert target.resolve() == target and target.read_text() == "fixture"
                changed.replace(target)
            reply = {"rendered": str(params["position"]["line"])}
        elif method == "textDocument/codeAction":
            assert len(params["context"]["diagnostics"]) == 1
            reply = []
            if (root / "trace-lsp").exists():
                change = {
                    "textDocument": {"uri": td["uri"], "version": td["version"]},
                    "edits": [{"range": params["range"], "newText": "ℕ"}],
                }
                reply = [
                    {
                        "edit": {"documentChanges": [change]},
                        "command": {"command": "unused"},
                    }
                ]
        elif method == "textDocument/rename":
            reply = {
                "changes": {
                    td["uri"]: [
                        {
                            "range": {
                                "start": {"line": 0, "character": 0},
                                "end": {"line": 0, "character": 2},
                            },
                            "newText": params["newName"],
                        }
                    ]
                }
            }
        elif method == "exit":
            sys.exit(0)
        else:
            assert method in ("initialized", "textDocument/didClose", "shutdown")
        if "id" in frame:
            send({"id": frame["id"], "result": reply})

if name == "lake":
    if args[:2] == ["env", "lean"]:
        file = Path(args[2])
        assert file.is_absolute() and file.is_relative_to(root)
        if file.name == "Probe.lean" and "theorem probe_repair" in file.read_text():
            assert "exact True.intro" in file.read_text()
            issue = "setup error" if (bin_dir / "repair-seed-error").exists() else "Type mismatch"
            print(f"{file}:3:2: error: {issue}")
            sys.exit(1)
        messages = imported_messages(file.read_text())
        for i, (level, message) in enumerate(messages):
            print(f"{file}:{i + 1}:1: {level}: {message}")
        sys.exit(any(level == "error" for level, _ in messages))
    if args == ["env"]:
        selected = bin_dir / "lean"
        if (bin_dir / "different-compiler").exists():
            assert root.name.startswith("blood test ") and bin_dir.is_relative_to(root / ".prover/toolchains")
            selected = root / "bin/lean"
        print(f"LEAN={selected}")
        print("LEAN_PATH=local=library")
    elif args[0] == "setup-file":
        assert Path(args[1]).is_absolute() and args[2] == "--no-build"
        rel = Path(args[1]).relative_to(root)
        meta = root / ".lake/build/ir" / rel.with_suffix(".setup.json")
        print(
            meta.read_text()
            if meta.exists()
            else '{"options":{},"package":"demo","name":"Sample","importArts":{}}'
        )
    elif args == ["--help"]:
        print("  comparator   Compare proofs")
    elif args == ["comparator", "--json"]:
        print('[{"ok":true,"status":"passed"}]')
    elif args == ["--version"]:
        print("Lake version fixture")
    else:
        assert args == ["build"]
    sys.exit(0)

if name == "curl":
    assert args[0] == "--disable" and args[-2:] == ["--config", "-"]
    assert "fixture-key" not in str(args)
    config = sys.stdin.read()
    setup_script = bin_dir / "setup-replies.json"
    if setup_script.exists():
        url = json.loads(
            next(s[6:] for s in config.splitlines() if s.startswith("url = "))
        )
        payload = next(
            (
                json.loads(json.loads(s.partition(" = ")[2]))
                for s in config.splitlines()
                if s.startswith("data-binary = ")
            ),
            None,
        )
        with (bin_dir / "setup-trace.jsonl").open("a") as stream:
            stream.write(json.dumps({"url": url, "body": payload}) + "\n")
        script = json.loads(setup_script.read_text())
        if script["anonymous"]:
            assert "authorization:" not in config.lower()
            assert "x-api-key:" not in config.lower()
            assert "fixture-key" not in config
        if payload is None:
            models = script["models"].get(url, [])
            reply = {"data": [{"id": item} for item in models]}
        else:
            body = script["replies"].pop(0)
            setup_script.write_text(json.dumps(script))
            if body == "HTTP_401":
                print("401", end="")
                Path(args[args.index("--output") + 1]).write_text(
                    '{"error":{"message":"fixture-key"}}'
                )
                sys.exit(22)
            if url.endswith("/messages"):
                assert 'header = "anthropic-version:' in config
                reply = {
                    "content": [{"type": "text", "text": body}],
                    "usage": {"input_tokens": 7, "output_tokens": 3},
                }
            elif url.endswith("/responses"):
                reply = {
                    "output": [
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": body}],
                        }
                    ],
                    "usage": {"input_tokens": 7, "output_tokens": 3},
                }
            else:
                assert url.endswith("/chat/completions")
                reply = {
                    "choices": [{"message": {"content": body}}],
                    "usage": {"prompt_tokens": 7, "completion_tokens": 3},
                }
        Path(args[args.index("--output") + 1]).write_text(json.dumps(reply))
        print("200", end="")
        sys.exit(0)
    script = root / "http-fixture.json"
    if script.exists():
        assert args[args.index("--write-out") + 1] == "%{http_code}"
        assert "--fail-with-body" in args
        queue = json.loads(script.read_text())
        item = queue.pop(0)
        script.write_text(json.dumps(queue))
        code = item["status"]
        print(f"{code:03}", end="")
        if "reply" in item or code != 200:
            body = item.get("reply", {"error": {"message": "never-show-this"}})
            output = body if isinstance(body, str) else json.dumps(body)
            Path(args[args.index("--output") + 1]).write_text(output)
            sys.exit(item.get("exit", 22 if code != 200 else 0))
    if (root / "chat-replies.json").exists():
        settings = next(
            line for line in config.splitlines() if line.startswith("data-binary = ")
        )
        payload = json.loads(json.loads(settings.partition(" = ")[2]))
        path = root / "chat-replies.json"
        replies = json.loads(path.read_text())
        reply = replies.pop(0)
        path.write_text(json.dumps(replies))
        url = json.loads(config.splitlines()[0].partition(" = ")[2])
        with (root / "chat-prompts.jsonl").open("a") as stream:
            stream.write(json.dumps({"url": url, **payload}) + "\n")
        Path(args[args.index("--output") + 1]).write_text(json.dumps(reply))
        sys.exit(0)
    if "https://pypi.org/pypi/lean-prover/json" in config:
        assert "Authorization" not in config and "fixture-key" not in config
        Path(args[args.index("--output") + 1]).write_text(
            '{"info":{"version":"1.10.3"}}'
        )
        sys.exit(0)
    if "lookup.invalid" in config:
        assert "Authorization" not in config and "?q=Nat%20%2B" in config
        Path(args[args.index("--output") + 1]).write_text(
            '{"hits":[{"name":"Nat.add_comm","decl":"test"}]}'
        )
        sys.exit(0)
    if 'url = "http://localhost:20002/v1/models"' in config:
        assert "Authorization" not in config
        Path(args[args.index("--output") + 1]).write_text('{"data": []}')
        sys.exit(0)
    if "http://localhost:20003/" in config:
        assert 'url = "http://localhost:20003/private/v2/models"' in config
        assert "Authorization" not in config and "fixture-key" not in config
        Path(args[args.index("--output") + 1]).write_text(
            '{"data": [{"id":"private"}]}'
        )
        sys.exit(0)
    if "http://localhost:20004/" in config:
        assert "fixture-key" not in config or "profile-fixture-key" in config
        assert "profile-fixture-key" not in str(args)
        assert "X-Custom: private-header" in config
        settings = next(
            line for line in config.splitlines() if line.startswith("data-binary = ")
        )
        params = json.loads(json.loads(settings.partition(" = ")[2]))
        assert params["model"] == "custom"
        if 'url = "http://localhost:20004/prefix/v1/messages"' in config:
            assert 'header = "x-api-key: profile-fixture-key"' in config
            assert "Authorization" not in config and "anthropic-version" in config
            assert "system" in params and params["max_tokens"] == 777
            reply = {"content": [{"type": "text", "text": "by trivial"}]}
        else:
            assert 'url = "http://localhost:20004/prefix/v1/responses"' in config
            assert 'header = "Authorization: Bearer profile-fixture-key"' in config
            assert (
                "input" in params
                and not params["store"]
                and params["max_output_tokens"] == 888
            )
            reply = {
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": "by trivial"}],
                    }
                ]
            }
        reply["usage"] = {"input_tokens": 23, "output_tokens": 5}
        Path(args[args.index("--output") + 1]).write_text(json.dumps(reply))
        sys.exit(0)
    assert 'header = "Authorization: Bearer fixture-key"' in config
    if 'url = "http://127.0.0.1:20001/v1/embeddings"' in config:
        line = next(s for s in config.splitlines() if s.startswith("data-binary = "))
        req = json.loads(json.loads(line.partition(" = ")[2]))
        assert req["model"].startswith("embed") and req["encoding_format"] == "float"
        with (root / "embed-log.jsonl").open("a") as log:
            log.write(json.dumps(req) + "\n")
        rows = [
            {"index": i, "embedding": [0.0, 1.0] if "unrelated" in s else [1.0, 0.0]}
            for i, s in enumerate(req["input"])
        ][::-1]
        if (root / "malformed-vectors").exists():
            rows = [{"index": 50, "embedding": [1.0]}]
        Path(args[args.index("--output") + 1]).write_text(json.dumps({"data": rows}))
        sys.exit(0)
    if 'url = "http://127.0.0.1:20001/v1/models"' in config:
        assert "data-binary" not in config
        data = {"data": [{"id": "model-b"}, {"id": "model-a"}, {"id": "model-b"}]}
        Path(args[args.index("--output") + 1]).write_text(json.dumps(data))
        sys.exit(0)
    assert 'url = "http://127.0.0.1:20001/v1/chat/completions"' in config
    body = "by trivial"
    settings = next(
        line for line in config.splitlines() if line.startswith("data-binary = ")
    )
    payload = json.loads(json.loads(settings.partition(" = ")[2]))
    if (root / "record-timeout").exists():
        (root / "record-timeout").write_text(args[args.index("--max-time") + 1])
    pause = (root / "pause-reply").exists()
    if (root / "pause-second").exists() and (root / "proof-prompts.jsonl").exists():
        pause = True
    if pause:
        (root / "request-received").touch()
        end = time.monotonic() + 8
        while (
            (root / "pause-reply").exists() or (root / "pause-second").exists()
        ) and time.monotonic() < end:
            time.sleep(0.02)
        assert not (root / "pause-reply").exists()
        assert not (root / "pause-second").exists()
    if (root / "trace-tiers").exists():
        assert payload["model"] in {"bad-model", "good-model", "default"}
        with (root / f"{payload['model']}.jsonl").open("a") as stream:
            stream.write(json.dumps(payload) + "\n")
    if payload.get("stream"):
        Path(args[args.index("--output") + 1]).write_text(
            'data: {"choices":[{"delta":{"content":"OK"}}]}\n\ndata: [DONE]\n'
        )
        sys.exit(0)
    if "tools" in payload and payload["tools"][0]["function"]["name"] == "probe":
        response = {
            "choices": [
                {
                    "message": {
                        "tool_calls": [
                            {"function": {"name": "probe", "arguments": "{}"}}
                        ]
                    }
                }
            ]
        }
        Path(args[args.index("--output") + 1]).write_text(json.dumps(response))
        sys.exit(0)
    if "Repair a Lean 4 proof" in config:
        body = "rfl"
        if (bin_dir / "repair-seed-error").exists():
            (bin_dir / "unexpected-repair").touch()
    if payload["model"] == "bad-model":
        body = "by nope"
    if "Lean 4 project assistant" in config:
        if "tools" in payload:
            history = payload["messages"][1:]
            assert "read" in [tool["function"]["name"] for tool in payload["tools"]]
        else:
            history = [
                json.loads(row)
                for row in payload["messages"][1]["content"].splitlines()
            ]
        latest = history[-1]
        if latest["role"] == "tool":
            if "tools" in payload:
                assert latest["tool_call_id"] == history[-2]["tool_calls"][0]["id"]
            if history[-3]["content"].startswith("chatCall "):
                body = latest["content"]
            else:
                body = "I checked it."
        elif latest["content"].startswith("chatCall "):
            body = latest["content"].removeprefix("chatCall ")
        elif latest["content"] == "chatContinue":
            assert history[-2]["content"] == "I checked it."
            body = "I remember."
        else:
            name = {
                "chatCheck": "check_file",
                "chatFill": "fill_gaps",
                "chatOutside": "read",
            }[latest["content"]]
            path = "/etc/hosts" if name == "read" else "Chat.lean"
            body = json.dumps({"tool": name, "arguments": {"path": path}})
        if "tools" in payload and latest["role"] == "user" and body.startswith("{"):
            req = json.loads(body)
            call = {
                "type": "function",
                "id": f"fixture_{len(history)}",
                "function": {
                    "name": req["tool"],
                    "arguments": json.dumps(req["arguments"]),
                },
            }
            msg = {"content": None, "role": "assistant", "tool_calls": [call]}
            reply = {
                "choices": [{"message": msg, "finish_reason": "tool_calls"}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 3},
            }
            Path(args[args.index("--output") + 1]).write_text(json.dumps(reply))
            sys.exit(0)
    if "Complete the Lean 4 file" in config:
        stmt = "False" if "CHANGED" in config else "True"
        body = f"import Mathlib\n\ntheorem t : {stmt} := by trivial"
    if "wrongTry" in config and "Independent attempt 2" not in config:
        body = "by nope"
    if "checkContext" in config:
        assert "extra context" in config and "second context" in config
        assert "⊢ True" not in config
    if "Translate the passage" in config:
        body = "theorem small (n : ℕ) (h : n < 3) : n < 5 := by sorry"
    replies = root / "proof-replies.json"
    if replies.exists():
        scripted = json.loads(replies.read_text())
        body = scripted.pop(0)
        replies.write_text(json.dumps(scripted))
        with (root / "proof-prompts.jsonl").open("a") as stream:
            stream.write(json.dumps(payload["messages"]) + "\n")
    reply = {
        "choices": [{"message": {"content": body}}],
        "usage": {"prompt_tokens": 7, "completion_tokens": 3},
    }
    Path(args[args.index("--output") + 1]).write_text(json.dumps(reply))
    sys.exit(0)

if name == "leanchecker":
    assert args == ["--verbose", "ProverTarget"]
    file = Path(os.environ["LEAN_PATH"].split(":")[0]) / "ProverTarget.olean"
    if (bin_dir / "silent-checker").exists():
        sys.exit(0)
    print("replaying ProverTarget")
    if (bin_dir / "replace-managed-library").is_file():
        assert root.name.startswith("blood test ") and bin_dir.is_relative_to(root / ".prover/toolchains")
        library = bin_dir.parent / "lib/lean/Std.olean"
        assert library.resolve() == library and library.read_bytes() == b"protocol fixture only"
        (bin_dir / "replace-managed-library").replace(library)
    replacement = bin_dir / "replace-on-replay"
    if replacement.is_file():
        assert root.name.startswith("blood test ") and bin_dir == root / "bin"
        options = {
            "source": root / "Test α.lean", "reference": root / "Spec.lean",
            "config": root / "lakefile.toml", "pin": root / "lean-toolchain",
            "import": root / "Shared.lean",
            "artifact": root / ".lake/build/lib/lean/Shared.olean",
            "sidecar": root / ".lake/build/lib/lean/Shared.olean.server",
            "ir": root / ".lake/build/lib/lean/Shared.ir",
        }
        selected = options[replacement.read_text()]
        assert selected.resolve() == selected and selected.is_file()
        other = root / "identical"
        with other.open("xb") as out:
            out.write(selected.read_bytes())
        os.replace(other, selected)
    if "REJECT_KERNEL" in file.read_text() or (
        (bin_dir / "reject-repair").exists() and "probe_repair" in file.read_text()
    ):
        print("leanchecker found a problem in ProverTarget", file=sys.stderr)
        sys.exit(1)
    sys.exit(0)

assert name == "lean"
if args == ["--version"]:
    if (bin_dir / "wrong-version").exists():
        print("Lean (version 4.32.0, protocol fixture)")
    elif standard_project or (root / "lean-toolchain").is_file():
        print("Lean (version 4.33.0, protocol fixture)")
    else:
        print("Lean version fixture")
    sys.exit(0)
if len(args) == 4 and args[1] == "-o" and Path(args[3]).name == "ProverTool.lean":
    base, _, out, source = args
    assert base == f"--root={Path(source).parent}" and Path(source).is_file()
    assert Path(out).parent.parent == root / ".lake/prover"
    assert Path(out).parent.name.startswith("run-")
    assert "blood-helper-" not in os.environ["LEAN_PATH"]
    trace = root / "trace-compiler"
    if trace.exists():
        with trace.open("a") as stream:
            stream.write(out + "\n")
    Path(out).write_text("compiled helper")
    if (root / "fail-compiler").exists():
        print("build interrupted", file=sys.stderr)
        sys.exit(1)
    sys.exit(0)
if args[0].startswith("--root="):
    base, setup, *flags, file = args
    plan = json.loads(Path(setup.removeprefix("--setup=")).read_text())
    assert base == f"--root={Path(file).parent}" and plan["package"] == "demo"
    module = plan["name"]
    source = Path(file).read_text()
    if "-i" in flags:
        references = {}
        for lineno, line in enumerate(source.splitlines()):
            for match in re.finditer(r"\b(leftSide|newSide)\b", line.split("--")[0]):
                owner = "Sample" if module == "Sample" else "Demo.First"
                key = json.dumps({"c": {"m": owner, "n": match[0]}})
                info = references.setdefault(key, {"definition": None, "usages": []})
                span = [lineno, match.start(), lineno, match.end()]
                if module == owner and line[: match.start()].strip() == "theorem":
                    info["definition"] = span
                elif match[0] != "newSide" or "LOST_REFERENCE" not in source:
                    info["usages"].append(span)
        result = {"version": 5, "module": module, "references": references}
        Path(flags[flags.index("-i") + 1]).write_text(json.dumps(result))
    if "-o" in flags:
        folder = Path(os.environ["LEAN_PATH"].split(":")[0])
        out = flags[flags.index("-o") + 1]
        assert Path(out) == folder / (module.replace(".", "/") + ".olean")
        for name, arts in plan["importArts"].items():
            artifact = Path(arts[0][0])
            assert artifact == folder / (name.replace(".", "/") + ".olean")
            assert "sorry" not in artifact.read_text()
        Path(out).write_text(source)
    sys.exit(0)
if args[0] == "--json":
    assert "blood-helper-" not in os.environ["LEAN_PATH"]
    _, base, setup, dash_o, out, file = args
    assert base == f"--root={Path(file).parent}" and dash_o == "-o"
    plan = json.loads(Path(setup.removeprefix("--setup=")).read_text())
    assert plan["name"] == "ProverTarget" and "package" not in plan
    source = Path(file).read_text()
    if "exact missing_name" in source:
        line = source[: source.index("exact missing_name")].count("\n") + 1
        print(
            json.dumps(
                {
                    "severity": "error",
                    "pos": {"line": line},
                    "data": "unknown identifier",
                }
            )
        )
        sys.exit(1)
    if standard_project and "theorem goal : True := by exact Nat.zero" in source:
        print(json.dumps({"severity": "error", "pos": {"line": 1}, "data": "bad term"}))
        sys.exit(1)
    if "probe_repair" in source and "True.intro" in source:
        issue = "Type mismatch" if not (bin_dir / "repair-seed-error").exists() else "setup error"
        line = source[:source.index("True.intro")].count("\n") + 1
        print(json.dumps({"severity": "error", "pos": {"line": line}, "data": issue}))
        sys.exit(1)
    if "COMPILE_ERROR" in source:
        print(json.dumps({"severity": "error", "pos": {"line": 3}, "data": "bad term"}))
        sys.exit(1)
    Path(out).write_text(source)
    sys.exit(0)

assert args[0] == "--run"
wrapper = Path(args[1])
search_path = os.environ["LEAN_PATH"]
if wrapper.name == "Run.lean":
    home, _, search_path = search_path.partition(":")
    assert home == str(wrapper.parent)
    assert wrapper.read_text() == "import ProverTool\n"
    assert (wrapper.parent / "ProverTool.olean").read_text() == "compiled helper"
else:
    assert wrapper.name == "ProverTool.lean"
    assert "blood-helper-" not in search_path


def answer(asked, out):
    request = json.loads(Path(asked).read_text())
    out = Path(out)
    trace = root / "trace-helper"
    if trace.exists():
        with trace.open("a") as f:
            f.write(
                json.dumps(
                    {
                        "pid": os.getpid(),
                        "mode": args[2],
                        "request": request,
                        "entry": wrapper.name,
                    }
                )
                + "\n"
            )
    command = request["command"]
    if command == "inspect":
        assert request["module"] == "ProverTarget"
        folder, _, extra = search_path.partition(":")
        assert extra.split(":")[-1] == "local=library"
        source = (Path(folder) / "ProverTarget.olean").read_text()
        if "probe_repair" in source and (bin_dir / "repair-other-name").exists():
            source = source.replace("probe_repair", "other_task")
        if "probe_repair" in source and "sorry" not in source:
            if (bin_dir / "repair-other-statement").exists():
                source = source.replace("1 = 3", "1 = 4")
            if (bin_dir / "repair-unapproved-axiom").exists():
                source += "\n-- UNEXPECTED_AXIOM"
        if "REJECT_STAGED" in source and ":" in extra:
            source += "\ntheorem dependent : True := by sorry"
        proof = "sorry" not in source
        axioms = [] if proof else ["sorryAx"]
        if "UNEXPECTED_AXIOM" in source:
            axioms.append("custom")
        if (
            standard_project
            and "axiom unapproved" in source
            and not (bin_dir / "miss-axiom").exists()
        ):
            axioms.append("unapproved")
        constants = []
        for match in re.finditer(
            r"(?:theorem|lemma) +(\w+) (.*?) :=", source, re.DOTALL
        ):
            decl, goal = match.groups()
            line = source[: match.start()].count("\n") + 1
            constants.append(
                {
                    "name": decl,
                    "kind": "theorem",
                    "line": line,
                    "parts": [],
                    "levels": 0,
                    "shape": "",
                    "value": None,
                    "type": {"text": " ".join(goal.split()), "used": []},
                    # Scripted inspector data for this simple, binder-free test.
                    "negation": {
                        "text": f": ¬ ({goal.removeprefix(': ').strip()})",
                        "used": [],
                    }
                    if request.get("negate")
                    else None,
                    "hole": not proof,
                    "axioms": axioms,
                }
            )
        # Script the reviewed examples only. The live gate requires Lean
        # to classify the elaborated values itself.
        value = source.partition("\n")[0].removeprefix("def reviewed_count : Nat := ")
        if source.startswith("def reviewed_count : Nat := ") and value in (
            "0", "2", "sorry", "Nat.succ (by sorry)", "(sorry : Nat → Nat) 0"
        ):
            gap = "sorry" in value
            constants.append(
                {
                    "name": "reviewed_count",
                    "kind": "def",
                    "line": 1,
                    "parts": [],
                    "levels": 0,
                    "shape": "",
                    "value": {"text": value, "used": []},
                    "type": {"text": "Nat", "used": []},
                    "hole": gap,
                    "open_value": value == "sorry",
                    "axioms": ["sorryAx"] if gap else [],
                }
            )
        response = {"constants": constants, "axioms": axioms}
    elif command == "status":
        response = {
            "modules": [
                {
                    "module": module,
                    "imports": [],
                    "declared": [
                        {
                            "name": "t",
                            "kind": "theorem",
                            "line": 2,
                            "gap": True,
                            "compiled": False,
                            "uses": [],
                        },
                        {
                            "name": "u",
                            "kind": "theorem",
                            "line": 3,
                            "gap": False,
                            "compiled": False,
                            "uses": ["t"],
                        },
                    ],
                }
                for module, _ in request["files"]
            ]
        }
    else:
        source = Path(request["file"]).read_text()
        if request["options"]:
            assert request["name"] in ("proof", "Formalization.lean")
            assert request["options"] == {"relaxedAutoImplicit": False}
        if (
            "probeStrictStatement" in source
            and command == "scan"
            and "tries" not in request
        ):
            assert request["options"] == {"relaxedAutoImplicit": False}
        if "MALFORMED" in source:
            out.write_text("{")
            sys.exit(0)
        if "CRASH" in source:
            sys.exit(42)
        listing = root / "lemma-listing.tsv"
        if command == "names" and listing.is_file():
            if "modules" in request:
                Path(request["out"]).write_bytes(listing.read_bytes())
                response = {"out": request["out"]}
            else:
                response = {
                    "modules": [
                        line[2:]
                        for line in listing.read_text().splitlines()
                        if line.startswith("> ")
                    ]
                }
        elif command == "names":
            modules = ["Nat", "Demo.Suggest"]
            extra = ""
            if "import Mathlib.Extra" in source:
                modules += ["Mathlib.Extra", "ThirdParty.Extra"]
                extra = (
                    "> Mathlib.Extra\nMathlib.exampleHint\tEq\t\t\t2 2\n"
                    "> ThirdParty.Extra\nOther.exampleHint\tEq\t\t\t3 4\n"
                )
            if "modules" in request:
                assert request["modules"] == modules
                Path(request["out"]).write_text(
                    "> Nat\nNat.add_zero\tNat.add Eq\t\tNat.add_comm\t12 18\n"
                    "Nat.add_comm\tNat.add Eq\t\t\t20 30\n"
                    "> Demo.Suggest\nDemo.plus_zero\tNat.add Eq\t\tNat.add_zero\t2 2\n"
                    + extra
                )
                response = {"out": request["out"]}
            else:
                response = {"modules": modules}
        elif command == "signatures":
            response = {
                "signatures": {
                    n: f"theorem {n} (x : Nat) : x + 0 = x" for n in request["names"]
                }
            }
        elif command == "scan":
            if "waitForMcpTest" in source:
                (Path.home() / "mcp-busy").touch()
                until = time.monotonic() + 8
                while not (Path.home() / "mcp-go").exists():
                    if time.monotonic() >= until:
                        raise RuntimeError("no MCP release")
                    time.sleep(0.01)
            if "probeRecovery" in source and not request.get("skip"):
                lines = [
                    ["start", 0, "simp"],
                    ["start", 0, "omega"],
                    ["end", 0, "simp"],
                ]
                Path(request["log"]).write_text(
                    "".join(json.dumps(x) + "\n" for x in lines)
                )
                sys.exit(42)
            if "probeRecovery" in source:
                assert request.get("skip") == [[0, ["omega"]]]
            sites = []
            for i, m in enumerate(re.finditer(b"sorry", source.encode())):
                goals = (
                    ["x : ℕ\n⊢ x + 0 = x"]
                    if "rankGoal" in source
                    or "probePremises" in source
                    or request.get("name") == "LemmaQuery.lean"
                    else ["⊢ True"]
                )
                if "probeSplit" in source and "refine ⟨?_, ?_⟩" not in source:
                    goals = ["⊢ True ∧ True"]
                if standard_project and "probe_repair" in source:
                    goals = ["⊢ 2 + 1 = 3"]
                tactics = dict(request.get("tries", [])).get(i, [])
                if "scripts" in request:
                    tactics = dict(request["scripts"]).get(i, [])
                    if "probePremises" in source and tactics:
                        assert "Nat.add_zero" in dict(request["premises"])[i]
                        assert "exact?" in tactics
                        assert request["within"] == [[m.start(), m.end()]]
                        tactics = ["exact Nat.add_zero x"]
                    if "probeSplit" in source:
                        tactics = []
                if (
                    "tactics" in request
                    and "UNRESOLVED" not in source
                    and "REFUTED" not in source
                ):
                    assert "simp" in request["tactics"]
                    tactics = ["simp"]
                    if (
                        "probeSplit" in source and "refine ⟨?_, ?_⟩" not in source
                    ) or any(x in source for x in ("probePremises", "probeUnfold")):
                        tactics = ["failed_prepass"]
                attempts = []
                for tactic in tactics:
                    sketch = "have " in tactic and "sorry" in tactic
                    good = tactic in (
                        "simp",
                        "trivial",
                        "have h : True := by simp\nexact h",
                        "constructor\n· simp\n· simp",
                        "refine ⟨?_, ?_⟩\n· simp\n· simp",
                        "exact Nat.add_zero x",
                        "simp only [Demo.f] at *",
                    )
                    if tactic == "exact prover_plan_1":
                        good = "theorem prover_plan_1 : True := by\n  simp" in source
                    if standard_project and "probe_repair" in source:
                        good = tactic in ("rfl", "simp", "omega", "decide")
                    opened = {
                        "intro": ["⊢ True", "⊢ True"],
                        "constructor": ["⊢ True"],
                    }.get(tactic, [])
                    attempts.append(
                        {
                            "tactic": tactic,
                            "ok": good,
                            "sketch": sketch,
                            "goals": opened,
                            "error": "" if good or opened or sketch else "bad tactic",
                            "suggestions": [],
                        }
                    )
                    if tactic == "exact Nat.add_zerro":
                        attempts[-1]["error"] = "Unknown identifier 'Nat.add_zerro'"
                    if standard_project and tactic == "exact True.intro":
                        attempts[-1]["error"] = (
                            ""
                            if (bin_dir / "silent-seed").exists()
                            else "type mismatch, expected 2 + 1 = 3"
                        )
                refutation = (
                    {
                        "values": [],
                        "statement": "False",
                        "proof": "by simp",
                        "lean": "example : ¬ False := by simp",
                    }
                    if "REFUTED" in source
                    else None
                )
                # ProverTool.firstThatWorks reports a duration for each completed
                # tactic, but only returns the first winning Attempt in serial mode.
                timings = {t: 100 for t in tactics}
                if "scripts" in request and "TIMED_ATTEMPTS" in source:
                    assert request["jobs"] == 1
                    win = next((k for k, row in enumerate(attempts) if row["ok"]), None)
                    if win is not None:
                        timings = {t: 100 for t in tactics[:win + 1]}
                    attempts = [] if win is None else [attempts[win]]
                    if "OUTSIDE_PLAN" in source:
                        timings["unexpected_tactic"] = 1
                    if "BAD_DURATION" in source:
                        timings[tactics[0]] = True
                sites.append(
                    {
                        "times": timings,
                        "parts": [[["Nat.add", "Eq"], []]]
                        if "probePremises" in source
                        or request.get("name") == "LemmaQuery.lean"
                        else [],
                        "own": [{"formulas": ["Demo.f"]}]
                        if "probeUnfold" in source
                        else [],
                        "start": m.start(),
                        "stop": m.end(),
                        "decl": "other" if "-- GAP_BELONGS_TO_HELPER" in source else "t",
                        "tactic": True,
                        "proof": True,
                        "goals": goals,
                        "attempts": attempts,
                        "refutation": refutation,
                        "contradiction": None,
                        "statement": "False" if "UNRESOLVED" in source else None,
                    }
                )
            query = root / "lemma-goal.json"
            if request.get("name") == "LemmaQuery.lean" and query.is_file():
                goal, parts = json.loads(query.read_text())
                sites[0]["goals"] = [goal]
                sites[0]["parts"] = [] if parts is None else [parts]
            declarations = list(
                re.finditer(rb"(?m)^(?:theorem|lemma) ", source.encode())
            )
            commands = []
            for idx, m in enumerate(declarations):
                end = (
                    declarations[idx + 1].start()
                    if idx + 1 < len(declarations)
                    else len(source.encode())
                )
                commands.append(
                    {
                        "start": m.start(),
                        "stop": len(source.encode()[:end].rstrip()),
                        "kind": "Lean.Parser.Command.declaration",
                    }
                )
            response = {"messages": [], "sorries": sites, "commands": commands}
            if "probePremises" in source and sites:
                # ProverTool.stated serializes the byte after each theorem as text.
                start = sites[0]["start"]
                response["theorems"] = [
                    ["Demo.earlier", str(start), "Nat.add Eq", "", "Nat.add_zero"],
                    ["Demo.later", str(start + 1), "Nat.add Eq", "", ""],
                ]
            if (
                request.get("name") == "Problem.lean"
                and "set_option autoImplicit false" in source
            ):
                response["messages"] = [
                    {"severity": level, "line": i + 1, "text": msg}
                    for i, (level, msg) in enumerate(imported_messages(source))
                ]
        elif command == "format":
            response = {
                "source": source.replace("  True", " True"),
                "declarations": 1,
                "changed_lines": [1],
            }
        elif command == "shorten":
            start = source.encode().index(b"exact True.intro")
            response = {
                "changed": [
                    {
                        "start": start,
                        "stop": start + 16,
                        "text": "trivial",
                        "decls": ["t"],
                        "notes": ["simplified"],
                    }
                ],
                "finished": True,
            }
        elif command == "steps":
            token = (
                b"have h : True := trivial"
                if "have h" in source
                else b"exact missing_name"
                if "missing_name" in source
                else b"simp"
                if "simp" in source
                else b"trivial"
            )
            step = source.encode().index(token)
            response = {
                "messages": [],
                "proofs": [
                    {
                        "start": 0,
                        "stop": len(source.encode().rstrip()),
                        "decl": "t",
                        "steps": [
                            {
                                "start": step,
                                "stop": step + len(token),
                                "goals": ["⊢ True"],
                                "premises": [],
                            }
                        ],
                        "left": [],
                    }
                ],
            }
        else:
            raise AssertionError(request)
    out.write_text(json.dumps(response))


if args[2:] == ["--serve"]:
    if (root / "legacy-helper").exists():
        sys.exit(2)
    for frame in sys.stdin:
        asked, answered = frame.rstrip("\n").split("\t")
        if (root / "changed-imports").exists():
            (root / "changed-imports").unlink()
            Path(answered).write_text(json.dumps({"error": "other imports"}))
        else:
            answer(asked, answered)
        print("Lean fixture\nanswered", flush=True)
else:
    assert len(args) == 4
    answer(*args[2:])

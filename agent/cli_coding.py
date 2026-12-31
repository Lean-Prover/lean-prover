"""Coding CLI — Tau cli.py port (Tau 37a9e43 src/tau_coding/cli.py), lean-adapted (dispatch layer).

A thin argparse entry point for the Tau-style coding facade:

    prover-coding chat [--model m] [--continue] [--session-id id]    coding session REPL
    prover-coding version                                           print current version
    prover-coding login <provider>                                  OAuth sign-in
    prover-coding update [--install]                                release check
    prover-coding rpc                                               RPC/MCP stdio server
    prover-coding export <session.jsonl> [--format f]               transcript export

The full prover CLI (prove/bench/tui/…) lives in ``agent/cli/``; this module is
the small *coding* facade that main.py delegates login/update/version/chat/
export to.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from .version import current_version

# What a terminal acts on instead of showing: C0 except tab and newline, DEL, C1,
# and the marks that change the direction of writing, which can hide part of a command.
_CONTROL_CHARS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def _printable(text: object) -> str:
    """Text from a model or server, unable to retitle the terminal or set the clipboard."""
    return _CONTROL_CHARS.sub("", str(text))


def cmd_version(args: argparse.Namespace) -> int:
    print(f"lean-prover {current_version()}")
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    from .update_check import check_for_updates
    from .updater import run_updater

    info = check_for_updates(force=args.check)
    if info.error:
        print(f"update check failed: {info.error}", file=sys.stderr)
        return 1
    if info.is_update_available or (args.install and args.version):
        if info.is_update_available:
            print(f"update available: {info.current_version} -> {info.latest_version}")
        if args.install:
            result = run_updater(version=args.version)
            if result.command:
                print(f"{result.command} (exit {result.returncode})")
            print(result.output, file=sys.stdout if result.ok else sys.stderr)
            return 0 if result.ok else 1
        print("update your checkout with git pull to upgrade")
        return 0
    print(f"lean-prover {info.current_version} is up to date")
    return 0


def cmd_login(args: argparse.Namespace) -> int:
    import asyncio

    from .oauth.types import OAuthPrompt

    def _prompt(prompt: OAuthPrompt) -> None:
        print(_printable(prompt.text), flush=True)
        if prompt.url and prompt.url not in prompt.text:
            print(_printable(prompt.url), flush=True)

    provider = args.provider.lower()
    try:
        if provider == "openai-codex":
            from .oauth.codex import login_openai_codex

            credential = login_openai_codex(prompt_callback=_prompt)  # blocking browser flow
        elif provider in ("anthropic", "github-copilot"):
            if provider == "anthropic":
                from .oauth.anthropic import login_anthropic as login_async
            else:
                from .oauth.github_copilot import login_github_copilot as login_async

            credential = asyncio.run(login_async(prompt_callback=_prompt))
        else:
            print(f"unknown provider: {provider} (openai-codex|anthropic|github-copilot)", file=sys.stderr)
            return 2
    except OSError as exc:  # the credential store is damaged or not writable
        print(f"sign-in failed: {exc}", file=sys.stderr)
        return 1
    if credential is None:
        print("sign-in did not complete", file=sys.stderr)
        return 1
    print(f"signed in to {provider}")
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    from .session.flat import read_session
    from .session_export import default_session_export_path, export_session

    session_path = Path(args.session)
    if not session_path.is_file():
        from .session.flat import sessions_dir
        from .session_manager import _safe_session_path

        by_id = _safe_session_path(sessions_dir(), args.session.removesuffix(".jsonl"))
        session_path = by_id if by_id is not None else session_path
    if not session_path.is_file():
        print(f"session not found: {session_path}", file=sys.stderr)
        return 2
    # Prover sessions are flat event dicts; typed entry files round-trip via jsonl too.
    records = read_session(session_path)
    output = (
        Path(args.output)
        if args.output
        else default_session_export_path(session_path, format=args.format)
    )
    export_session(records, output, format=args.format, source=str(session_path))
    print(f"wrote {output}")
    return 0


def _short(text: object, width: int = 90) -> str:
    line = _printable(" ".join(str(text).split()))
    return line if len(line) <= width else f"{line[:width - 3]}..."


def _proposal(name: str, args: dict) -> str:
    """What a call would do, in full: this is what the user agrees to."""
    if name == "bash":
        return "\n".join(f"  $ {line}" for line in _printable(args.get("command")).splitlines())
    lines = [f"  {_printable(args.get('path'))}"]
    if name == "write":
        lines += [f"  + {line}" for line in _printable(args.get("content")).splitlines()]
    for change in args.get("edits") or [args]:
        if isinstance(change, dict) and "old_string" in change:
            lines += [f"  - {line}" for line in _printable(change["old_string"]).splitlines()]
            lines += [f"  + {line}" for line in _printable(change.get("new_string", "")).splitlines()]
    return "\n".join(lines)


def _asker():
    """Asks before a call. `a` allows this tool for the rest of the chat, Ctrl-C stops the answer."""
    import asyncio
    import signal

    always: set[str] = set()

    def ask(call) -> bool:
        if call.name in always:
            return True
        print(_proposal(call.name, call.arguments))
        before = signal.signal(signal.SIGINT, signal.default_int_handler)
        try:
            answer = input(f"Allow {_printable(call.name)}? [y]es, [a]ll in this chat, [N]o: ").strip().lower()
        except EOFError:
            print()
            return False
        except KeyboardInterrupt:
            raise asyncio.CancelledError from None
        finally:
            signal.signal(signal.SIGINT, before)
        if answer in ("a", "all"):
            always.add(call.name)
        return answer in ("y", "yes", "a", "all")

    return ask


def _keeper(chat):
    """Writes messages down as they come. Says so once when that is not possible, and lets the chat go on."""
    working = True

    def keep(*messages) -> None:
        nonlocal working
        if working:
            try:
                chat.add(*messages)
            except (OSError, ValueError) as exc:
                working = False
                print(f"[this chat is not saved from here on] {_printable(exc)}", file=sys.stderr)

    return keep


def _where_it_stands(messages) -> str:
    asked = next((m.text for m in reversed(messages) if m.role == "user"), "")
    said = next((m.text for m in reversed(messages) if m.role == "assistant" and m.text), "")
    if len(said) > 2_000:
        said = f"[...] {said[-2_000:]}"
    return f"goes on after {len(messages)} messages, the last ones:\n> {_short(asked)}\n{_printable(said)}"


async def _show_answer(session, text: str, keep) -> None:
    """Print one answer while it arrives."""
    from contextlib import aclosing

    streamed = False
    async with aclosing(session.prompt(text)) as events:
        async for event in events:
            kind = event.type
            if kind == "message_update":
                part = event.assistant_message_event
                if getattr(part, "type", "") == "text_delta" and part.delta:
                    sys.stdout.write(_printable(part.delta))
                    sys.stdout.flush()
                    streamed = True
                continue
            if streamed:
                print()
            if kind == "message_end":
                folded = event.message.role == "compactionSummary"
                keep(*(session.messages if folded else (event.message,)))
                if folded:
                    print("[older messages folded into a summary to save space]", file=sys.stderr)
            if kind == "message_end" and event.message.role == "assistant":
                if event.message.error_message:
                    print(f"[error] {_printable(event.message.error_message)}", file=sys.stderr)
                elif not streamed and event.message.text:
                    print(_printable(event.message.text))
            elif kind == "tool_execution_start":
                args = event.args if isinstance(event.args, dict) else {}
                about = next((args[key] for key in ("command", "path", "statement", "query") if args.get(key)), "")
                print(f"[tool] {_short(f'{event.tool_name} {about}')}", file=sys.stderr)
            elif kind == "tool_execution_end" and event.is_error:
                reason = " ".join(getattr(part, "text", "") for part in event.result.content)
                print(f"[tool error] {_short(reason)}", file=sys.stderr)
            streamed = False


async def _answer(session, text: str, keep) -> None:
    """Ctrl-C stops the answer; the conversation goes on."""
    import asyncio
    import signal

    loop, task = asyncio.get_running_loop(), asyncio.ensure_future(_show_answer(session, text, keep))
    loop.add_signal_handler(signal.SIGINT, task.cancel)
    try:
        await task
    except asyncio.CancelledError:
        print("\nstopped", file=sys.stderr)
    finally:
        await asyncio.sleep(0)      # the loop hears of a Ctrl-C at a question only now; it is not for the next answer
        loop.remove_signal_handler(signal.SIGINT)


def _read_prompt() -> str:
    """One line, or the lines that were pasted together."""
    import select

    lines = [input("> ")]
    while sys.stdin.isatty() and select.select([sys.stdin], [], [], 0.05)[0]:
        lines.append(input())
    return "\n".join(lines).strip()


def add_chat_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--model", default=None, help="model name (default: PROVER_MODEL, or the one chosen in the terminal app)")
    parser.add_argument("--provider", default="", help="provider of the model (default: chosen by its name)")
    parser.add_argument("--cwd", default=None, metavar="DIR", help="folder of the project (default: here)")
    parser.add_argument("--continue", dest="go_on", action="store_true", help="go on with the last chat in this folder")
    parser.add_argument("--session-id", default=None, metavar="NAME", help="go on with this chat, or give a new one a name")


def add_code_options(parser: argparse.ArgumentParser) -> None:
    add_chat_options(parser)
    parser.add_argument("prompt", nargs="?", help="one coding task, - for stdin, or omit to chat")
    parser.add_argument("--json", action="store_true", help="print a single result object without interactive prompts")
    parser.add_argument("--max-turns", type=int, default=12, metavar="N", help="limit assistant turns per task (default 12)")


async def _open_chat(args, *, ask):
    from . import chats
    from .coding_session import CodingSession, CodingSessionConfig
    from .models import resolved_model_name
    from .permissions import acl_before_tool_call

    cwd = Path(args.cwd or Path.cwd()).expanduser().resolve()
    if not cwd.is_dir():
        raise ValueError(f"project directory not found: {cwd}")
    name = args.session_id or (chats.last(cwd) if args.go_on else None)
    if args.go_on and not name:
        print("no earlier chat in this folder: this is a new one", file=sys.stderr)
    chat = chats.Chat(name, cwd)
    if chat.path.exists():
        with chat.path.open(encoding="utf-8") as stream:
            header = json.loads(stream.readline())
        if not isinstance(header, dict) or header.get("cwd") != str(cwd):
            raise ValueError(f"chat {chat.name} belongs to a different project")
    config = CodingSessionConfig(
        model=args.model or resolved_model_name(), provider_name=args.provider or "",
        cwd=cwd, session_id=chat.name, messages=chat.messages,
        max_turns=getattr(args, "max_turns", None),
        before_tool_call=acl_before_tool_call(cwd=cwd, ask=ask),
    )
    session = await CodingSession.load(config)
    if not config.project_trusted:
        print("note: this project is not trusted; its AGENTS.md, .prover.md, skills and "
              "settings are not used", file=sys.stderr)
    return session, chat


async def _run_code(session, text, keep, result, report=None) -> None:
    """Record the final answer and actual tool outcomes separately."""
    from contextlib import aclosing

    answer = None
    async with aclosing(session.prompt(text)) as events:
        async for event in events:
            if report:
                report(event)
            if event.type == "message_end":
                message = event.message
                keep(*(session.messages if message.role == "compactionSummary" else (message,)))
                if message.role == "assistant":
                    answer = message
            elif event.type == "tool_execution_start":
                tool = {"name": event.tool_name}
                if isinstance(event.args, dict) and isinstance(event.args.get("path"), str):
                    tool["path"] = event.args["path"]
                result["tools"].append(tool)
            elif event.type == "tool_execution_end":
                tool = result["tools"][-1]
                content = " ".join(getattr(block, "text", "") for block in event.result.content)
                if event.is_error:
                    tool["error"] = _short(content, 500)
                elif event.tool_name in ("edit", "write"):
                    tool["written"] = True
                elif event.tool_name in ("check_file", "fill_gaps", "review_patch"):
                    try:
                        evidence = json.loads(content)
                    except (ValueError, RecursionError):
                        continue  # oversized tool output can be truncated
                    key = "written" if event.tool_name == "fill_gaps" else "ok"
                    if isinstance(evidence, dict) and isinstance(evidence.get(key), bool):
                        tool[key] = evidence[key]
    if answer is None:
        result["error"] = "model returned no answer"
        return
    result["answer"] = _printable(answer.text)
    if answer.error_message or answer.stop_reason in ("error", "aborted"):
        result["error"] = _printable(answer.error_message or answer.stop_reason)
    elif answer.stop_reason == "length":
        result["error"] = "reply reached the output limit, increase PROVER_MAX_TOKENS"
    elif not result["answer"].strip():
        result["error"] = "model returned an empty answer"


def cmd_code(args: argparse.Namespace) -> int:
    """One coding task, or the usual interactive chat when given no task."""
    import asyncio

    from .models import resolved_model_name

    if args.prompt is None and not args.json and args.max_turns > 0:
        return cmd_chat(args)
    result = {"session_id": None, "model": args.model or resolved_model_name(),
              "answer": "", "tools": [], "error": None}

    def report(event):
        if event.type == "tool_execution_start":
            print(f"[tool] {_short(event.tool_name)}", file=sys.stderr)
        elif event.type == "tool_execution_end" and event.is_error:
            reason = " ".join(getattr(part, "text", "") for part in event.result.content)
            print(f"[tool error] {_short(reason)}", file=sys.stderr)

    async def run() -> int:
        if args.max_turns < 1:
            raise ValueError("--max-turns must be at least 1")
        text = sys.stdin.read() if args.prompt == "-" else args.prompt
        if not text or not text.strip():
            raise ValueError("give a coding task or use - to read it from stdin")
        interactive = not args.json and args.prompt != "-" and sys.stdin.isatty()
        session, chat = await _open_chat(args, ask=_asker() if interactive else None)
        result["session_id"] = chat.name
        await _run_code(session, text, _keeper(chat), result, None if args.json else report)
        return 1 if result["error"] else 0

    try:
        rc = asyncio.run(run())
    except (OSError, ValueError, RuntimeError) as exc:
        rc, result["error"] = 2, _printable(exc)
    except (KeyboardInterrupt, asyncio.CancelledError):
        rc, result["error"] = 130, "cancelled"
    if args.json:
        print(json.dumps(result))
    else:
        if result["answer"]:
            print(result["answer"])
        if result["error"]:
            print(f"prover code: {result['error']}", file=sys.stderr)
    return rc


def cmd_chat(args: argparse.Namespace) -> int:
    """A conversation in the terminal, with the tools for files, commands and Lean."""
    import asyncio
    import signal
    from contextlib import suppress

    with suppress(ImportError):
        import readline  # noqa: F401 — arrow keys and history in input()

    async def run() -> int:
        try:
            session, chat = await _open_chat(args, ask=_asker() if sys.stdin.isatty() else None)
        except (OSError, ValueError) as exc:  # unknown --provider, a chat that cannot be opened
            print(exc, file=sys.stderr)
            return 2
        print(f"chat {chat.name} · model {session.model_choice.model}")
        if chat.messages:
            print(_where_it_stands(chat.messages))
        print("Ctrl-C stops an answer, Ctrl-D ends the chat.")
        keep = _keeper(chat)
        # asyncio.run would only take note of a Ctrl-C while input() goes on waiting.
        signal.signal(signal.SIGINT, signal.default_int_handler)
        while True:
            try:
                text = _read_prompt()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if text in ("/quit", "/exit"):
                break
            if text:
                await _answer(session, text, keep)
        if session.messages:
            print("To go on with this chat: prover chat --continue")
        return 0

    return asyncio.run(run())


def cmd_rpc(args: argparse.Namespace) -> int:
    from .rpc import serve

    return serve()


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser("prover-coding", description="Lean prover coding facade (Tau CLI parity)")
    sub = ap.add_subparsers(dest="command", required=True)

    c = sub.add_parser("chat", help="open a coding session REPL")
    add_chat_options(c)
    c.set_defaults(func=cmd_chat)

    code = sub.add_parser("code", help="run a coding task or chat interactively")
    add_code_options(code)
    code.set_defaults(func=cmd_code)

    v = sub.add_parser("version", help="print the current version")
    v.set_defaults(func=cmd_version)

    u = sub.add_parser("update", help="check for updates")
    u.add_argument("--install", action="store_true")
    u.add_argument("--check", action="store_true", help="force a fresh PyPI check")
    u.add_argument("--version", default=None, help="pin a specific version")
    u.set_defaults(func=cmd_update)

    l = sub.add_parser("login", help="sign in to a provider")
    l.add_argument("provider", choices=["openai-codex", "anthropic", "github-copilot"])
    l.set_defaults(func=cmd_login)

    e = sub.add_parser("export", help="export a recorded session transcript")
    e.add_argument("session")
    e.add_argument("--output", default=None)
    e.add_argument("--format", default=None, choices=["html", "jsonl", "md", "markdown"])
    e.set_defaults(func=cmd_export)

    r = sub.add_parser("rpc", help="run the RPC/MCP stdio server")
    r.set_defaults(func=cmd_rpc)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

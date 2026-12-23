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
            print(f"{result.command} (exit {result.returncode})")
            print(result.output)
            return 0 if result.ok else 1
        print("run with --install to upgrade")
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


def cmd_chat(args: argparse.Namespace) -> int:
    """A conversation in the terminal, with the tools for files, commands and Lean."""
    import asyncio
    import signal
    from contextlib import suppress

    from . import chats
    from .coding_session import CodingSession, CodingSessionConfig
    from .models import resolved_model_name
    from .permissions import acl_before_tool_call

    with suppress(ImportError):
        import readline  # noqa: F401 — arrow keys and history in input()

    async def run() -> int:
        cwd = Path(args.cwd or Path.cwd()).absolute()
        name = args.session_id or (chats.last(cwd) if args.go_on else None)
        if args.go_on and not name:
            print("no earlier chat in this folder: this is a new one", file=sys.stderr)
        try:
            chat = chats.Chat(name, cwd)
            config = CodingSessionConfig(
                model=args.model or resolved_model_name(),
                provider_name=args.provider or "",
                cwd=cwd,
                session_id=chat.name,
                before_tool_call=acl_before_tool_call(cwd=cwd, ask=_asker() if sys.stdin.isatty() else None),
                messages=chat.messages,
            )
            session = await CodingSession.load(config)
        except ValueError as exc:  # unknown --provider, a chat that cannot be opened
            print(exc, file=sys.stderr)
            return 2
        if not config.project_trusted:
            print("note: this project is not trusted; its AGENTS.md, .prover.md, skills and "
                  "settings are not used", file=sys.stderr)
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

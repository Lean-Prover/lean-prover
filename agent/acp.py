"""ACP (Agent Client Protocol) server — expose `prove` to ACP editors.

Minimal-but-spec-compliant baseline (agentclientprotocol.com): the methods
every ACP agent MUST support — ``initialize``, ``session/new``,
``session/prompt``, ``session/cancel``, ``session/update`` — plus
``session/close``. A prompt is treated as a theorem statement; the agent
proves it and streams the result back as ``agent_message_chunk`` updates,
then answers the prompt with a stop reason. Editors can opt into a bounded
coding session in the server workspace with session/set_mode.

Scope note: a ``session/cancel`` stops the proof between two Lean/LLM calls;
the call that is running when it arrives is finished first. Requests are
answered in order, so a second session waits for the first one's proof.
"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import sys
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

from .mcp import _MALFORMED, _error, _read_message, _reply, _utf8_stdin
from .mcp import _write_message as _write
from .version import current_version

SERVER_INFO = {"name": "lean-prover", "version": current_version()}
PROTOCOL_VERSION = 1


def _can_code(cwd: Path) -> bool:
    return (cwd.resolve() == cwd and cwd.is_relative_to(Path.cwd().resolve()) and cwd.is_dir()
            and os.getenv("PROVER_NO_MODEL", "").strip().lower() not in ("1", "true", "on", "yes"))


def _modes(cwd: Path, active: str) -> dict:
    modes = [{"id": "prove", "name": "Prove a theorem"}]
    if _can_code(cwd):
        modes.append({"id": "code", "name": "Code in this project"})
    return {"currentModeId": active, "availableModes": modes}


def _notify(sid: str, update: dict) -> None:
    _write({"jsonrpc": "2.0", "method": "session/update",
            "params": {"sessionId": sid, "update": update}})


def _agent_chunk(sid: str, mid: str, text: str) -> None:
    _notify(sid, {"sessionUpdate": "agent_message_chunk",
                  "messageId": mid,
                  "content": {"type": "text", "text": text}})


def _prompt_text(blocks) -> str:
    """Concatenate the text blocks of a prompt's ContentBlock[]."""
    if not isinstance(blocks, list):
        return ""
    parts = []
    for b in blocks:
        if isinstance(b, dict) and b.get("type") == "text":
            parts.append(str(b.get("text", "")))
    return "\n".join(parts).strip()


def _acl_denies(text: str) -> bool:
    try:
        from .permissions import PermissionStore

        return PermissionStore().check("prove_theorem", {"statement": text}) == "deny"
    except Exception:  # noqa: BLE001 — fail closed on ACL errors
        return True


def _handle_prompt(sid: str, text: str, state: dict) -> str:
    """Prove `text` and stream the outcome; return the stop reason.

    ``state["cancelled"]`` may be set by another thread at any time.
    """
    from . import events, settings
    from .loop import prove

    if state.get("cancelled"):
        return "cancelled"
    mid = str(uuid.uuid4())
    if not text:
        _agent_chunk(sid, mid, "error: empty prompt")
        return "end_turn"
    from .mcp import _validate_args
    from .prover_loop import proof_outcome

    if os.getenv("PROVER_SKIP_AXIOM_AUDIT") == "1":
        _agent_chunk(sid, mid, "error: agent verification requires axiom auditing")
        return "end_turn"
    if problem := _validate_args("prove_theorem", {"statement": text}):
        _agent_chunk(sid, mid, f"error: {problem}")
        return "end_turn"
    if _acl_denies(text):
        _agent_chunk(sid, mid, "error: permission denied for prove_theorem")
        return "end_turn"
    _agent_chunk(sid, mid, f"Proving: {text}\n")

    def progress(record: dict) -> None:
        if state.get("cancelled") or record.get("event") not in {"hammer", "llm_start", "build", "goals"}:
            return
        if line := events.format(record):
            _agent_chunk(sid, mid, line.strip() + "\n")

    try:
        max_steps = int(settings.get("max_steps"))
    except (TypeError, ValueError):
        max_steps = 20
    try:
        r = prove(text, max_steps=max_steps, verbose=False, problem_id=sid,
                  on_event=progress, should_stop=lambda: bool(state.get("cancelled")))
    except Exception as e:  # noqa: BLE001 — report tool crashes to the client
        _agent_chunk(sid, mid, f"error: {e}")
        return "end_turn"
    if state.get("cancelled") or getattr(r, "stopped", False):
        return "cancelled"
    if error := getattr(r, "error", None):
        _agent_chunk(sid, mid, f"error: {error}")
    elif proof_outcome(r, text) == "verified":
        _agent_chunk(sid, mid, "PROVED ∎\n\n" + (r.proof or ""))
    elif proof_outcome(r, text) == "refuted":
        _agent_chunk(sid, mid, "REFUTED\n\n" + r.refutation["lean"])
    else:
        goals = getattr(r, "open_goals", "")
        unit = "step" if r.steps == 1 else "steps"
        _agent_chunk(sid, mid, f"UNRESOLVED after {r.steps} {unit}" + (f"\n\n{goals}" if goals else ""))
    return "end_turn"


def _permission(sid: str, turn: dict, call) -> bool:
    """Only a matching, explicit allow-once response authorizes this call."""
    rid = f"permission-{uuid.uuid4()}"
    response = queue.SimpleQueue()
    turn["pending"] = (rid, response)
    try:
        _write({"jsonrpc": "2.0", "id": rid, "method": "session/request_permission", "params": {
            "sessionId": sid, "toolCall": {"toolCallId": call.id, "title": call.name, "rawInput": call.arguments},
            "options": [{"kind": "allow_once", "optionId": "allow", "name": "Allow once"},
                        {"kind": "reject_once", "optionId": "deny", "name": "Reject"}]}})
        deadline = time.monotonic() + 120
        while not turn.get("cancelled") and not turn["closed"].is_set() and time.monotonic() < deadline:
            try:
                reply = response.get(timeout=0.1)
            except queue.Empty:
                continue
            return not turn.get("cancelled") and reply == {"outcome": "selected", "optionId": "allow"}
        return False
    finally:
        turn.pop("pending", None)


async def _code(sid: str, cwd: Path, text: str, turn: dict) -> str:
    from .cli_coding import _keeper, _open_chat, _run_code

    if turn.get("cancelled"):
        return "cancelled"
    mid = str(uuid.uuid4())
    if not text:
        _agent_chunk(sid, mid, "error: empty prompt")
        return "end_turn"
    args = SimpleNamespace(cwd=cwd, session_id=sid, go_on=False, model=None, provider="", max_turns=12)
    session, chat = await _open_chat(args, ask=lambda call: _permission(sid, turn, call))

    def progress(event):
        if turn.get("cancelled"):
            raise asyncio.CancelledError
        if event.type == "tool_execution_start":
            _notify(sid, {"sessionUpdate": "tool_call", "toolCallId": event.tool_call_id,
                          "status": "pending", "title": event.tool_name, "rawInput": event.args})
        elif event.type == "tool_execution_end":
            _notify(sid, {"sessionUpdate": "tool_call_update", "toolCallId": event.tool_call_id,
                          "status": "failed" if event.is_error else "completed"})

    result = {"tools": [], "error": None}
    task = asyncio.create_task(_run_code(session, text, _keeper(chat), result, progress))
    while not task.done():
        if turn.get("cancelled"):
            session.cancel()
            task.cancel()
            break
        await asyncio.wait([task], timeout=0.1)
    try:
        await task
    except asyncio.CancelledError:
        return "cancelled"
    _agent_chunk(sid, mid, f"error: {result['error']}" if result["error"] else result["answer"])
    return "end_turn"


def _answer(msg, turn: dict, sessions: dict) -> dict | None:
    """The response to one message, or None for a notification."""
    if msg is _MALFORMED:
        return _error(None, -32700, "parse error")
    if not isinstance(msg, dict):
        return _error(None, -32600, "batches are not supported")
    method = msg.get("method")
    has_id = "id" in msg
    rid = msg.get("id")
    params = {} if msg.get("params") is None else msg["params"]
    if not isinstance(params, dict):
        return _error(rid, -32602, "params must be a JSON object") if has_id else None
    sid = params.get("sessionId")

    if method == "initialize":
        result = {
            "protocolVersion": PROTOCOL_VERSION,
            "agentCapabilities": {
                "sessionCapabilities": {"close": True, "resume": {}},
                "promptCapabilities": {
                    "image": False, "audio": False, "embeddedContext": False},
            },
            "agentInfo": SERVER_INFO,
            "authMethods": [],
        }
    elif method in ("session/new", "session/resume"):
        if not isinstance(params.get("cwd", "."), str):
            return _error(rid, -32602, "cwd must be a directory")
        cwd = Path(params.get("cwd", ".")).resolve()
        mode = "prove"
        if method == "session/new":
            sid = str(uuid.uuid4())
        else:
            from .chats import Chat

            if not isinstance(sid, str) or not sid or not _can_code(cwd):
                return _error(rid, -32602, "expected a coding session in this workspace")
            try:
                chat = Chat(sid, cwd)
                with chat.path.open(encoding="utf-8") as stream:
                    header = json.loads(stream.readline())
                if not isinstance(header, dict) or header.get("cwd") != str(cwd):
                    raise ValueError
            except (OSError, ValueError):
                return _error(rid, -32002, "cannot open this coding session in this workspace")
            mode = "code"
        sessions[sid] = (cwd, mode)
        result = {"sessionId": sid, "modes": _modes(cwd, mode)}
    elif method == "session/set_mode":
        if not isinstance(sid, str) or sid not in sessions:
            return _error(rid, -32002, f"unknown session {sid}")
        cwd, _ = sessions[sid]
        mode = params.get("modeId")
        if mode not in [m["id"] for m in _modes(cwd, "prove")["availableModes"]]:
            return _error(rid, -32602, "unknown or unavailable session mode")
        sessions[sid] = (cwd, mode)
        result = {}
    elif method == "session/prompt":
        if not isinstance(sid, str) or sid not in sessions:
            return _error(rid, -32002, f"unknown session {sid}") if has_id else None
        cwd, mode = sessions[sid]
        text = _prompt_text(params.get("prompt"))
        if mode == "code":
            if not _can_code(cwd):
                return _error(rid, -32602, "coding unavailable for this workspace")
            result = {"stopReason": asyncio.run(_code(sid, cwd, text, turn))}
        else:
            result = {"stopReason": _handle_prompt(sid, text, turn)}
    elif method == "session/cancel":
        return None  # notification; the reading thread has already acted on it
    elif method == "session/close":
        if isinstance(sid, str):
            sessions.pop(sid, None)
        result = {}
    elif method == "ping":
        result = {}
    else:
        return _error(rid, -32601, f"method not found: {method}") if rid is not None else None
    return _reply(rid, result) if has_id else None


def _answer_all(inbox: queue.SimpleQueue) -> None:
    """Worker thread: answer the queued messages in order until it gets None."""
    sessions = {}
    while (item := inbox.get()) is not None:
        msg, turn = item
        try:
            response = _answer(msg, turn, sessions)
        except Exception as e:  # noqa: BLE001 — one bad message must not end the session
            response = _error(msg.get("id"), -32603, f"internal error: {e}")
        if response is not None:
            _write(response)


def _turn_of(msg, turns: dict[str, dict]) -> dict:
    """The state shared by a prompt and a later cancel of its session."""
    params = msg.get("params") if isinstance(msg, dict) else None
    sid = params.get("sessionId") if isinstance(params, dict) else None
    if not isinstance(sid, str):
        return {}
    method = msg.get("method")
    if method == "session/cancel" and sid in turns:
        # Dropping the state keeps the cancel away from prompts sent after it.
        turns.pop(sid)["cancelled"] = True
    elif method == "session/close":
        turns.pop(sid, None)
    elif method == "session/prompt":
        return turns.setdefault(sid, {"cancelled": False})
    return {}


def serve() -> int:
    """Run the ACP stdio server until stdin closes.

    A worker thread answers, so this one is free to read a ``session/cancel``
    while a proof is running.
    """
    inbox: queue.SimpleQueue = queue.SimpleQueue()
    worker = threading.Thread(target=_answer_all, args=(inbox,), daemon=True)
    worker.start()
    turns: dict[str, dict] = {}
    closed = threading.Event()
    stdin = _utf8_stdin()
    while (msg := _read_message(stdin)) is not None:
        if isinstance(msg, dict) and "method" not in msg and ("result" in msg or "error" in msg):
            for turn in turns.values():
                pending = turn.get("pending")
                if pending and msg.get("id") == pending[0]:
                    body = msg.get("result")
                    pending[1].put(body.get("outcome") if isinstance(body, dict) and "error" not in msg else None)
                    break
            continue
        turn = _turn_of(msg, turns)
        turn["closed"] = closed
        inbox.put((msg, turn))
    closed.set()
    inbox.put(None)
    worker.join()
    return 0


def main() -> None:
    # ACP server must not print anything else to stdout.
    sys.exit(serve())


if __name__ == "__main__":
    main()

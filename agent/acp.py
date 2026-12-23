"""ACP (Agent Client Protocol) server — expose `prove` to ACP editors.

Minimal-but-spec-compliant baseline (agentclientprotocol.com): the methods
every ACP agent MUST support — ``initialize``, ``session/new``,
``session/prompt``, ``session/cancel``, ``session/update`` — plus
``session/close``. A prompt is treated as a theorem statement; the agent
proves it and streams the result back as ``agent_message_chunk`` updates,
then answers the prompt with a stop reason.

Scope note: a ``session/cancel`` stops the proof between two Lean/LLM calls;
the call that is running when it arrives is finished first. Requests are
answered in order, so a second session waits for the first one's proof.
"""

from __future__ import annotations

import queue
import sys
import threading
import uuid

from .mcp import _MALFORMED, _error, _read_message, _reply, _utf8_stdin
from .mcp import _write_message as _write
from .version import current_version

SERVER_INFO = {"name": "lean-prover", "version": current_version()}
PROTOCOL_VERSION = 1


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
    from . import settings
    from .loop import prove

    if state.get("cancelled"):
        return "cancelled"
    mid = str(uuid.uuid4())
    if not text:
        _agent_chunk(sid, mid, "error: empty prompt")
        return "end_turn"
    if _acl_denies(text):
        _agent_chunk(sid, mid, "error: permission denied for prove_theorem")
        return "end_turn"
    _agent_chunk(sid, mid, f"Proving: {text}")
    try:
        max_steps = int(settings.get("max_steps"))
    except (TypeError, ValueError):
        max_steps = 20
    try:
        r = prove(text, max_steps=max_steps, verbose=False, problem_id=sid,
                  should_stop=lambda: bool(state.get("cancelled")))
    except Exception as e:  # noqa: BLE001 — report tool crashes to the client
        _agent_chunk(sid, mid, f"error: {e}")
        return "end_turn"
    if state.get("cancelled"):
        return "cancelled"
    if r.proved:
        _agent_chunk(sid, mid, "PROVED ∎\n\n" + (r.proof or ""))
    else:
        _agent_chunk(sid, mid, f"FAILED after {r.steps} steps")
    return "end_turn"


def _answer(msg, turn: dict, sessions: set[str]) -> dict | None:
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
                "sessionCapabilities": {"close": True},
                "promptCapabilities": {
                    "image": False, "audio": False, "embeddedContext": False},
            },
            "agentInfo": SERVER_INFO,
            "authMethods": [],
        }
    elif method == "session/new":
        sid = str(uuid.uuid4())
        sessions.add(sid)
        result = {"sessionId": sid}
    elif method == "session/prompt":
        if not isinstance(sid, str) or sid not in sessions:
            return _error(rid, -32002, f"unknown session {sid}") if has_id else None
        result = {"stopReason": _handle_prompt(sid, _prompt_text(params.get("prompt")), turn)}
    elif method == "session/cancel":
        return None  # notification; the reading thread has already acted on it
    elif method == "session/close":
        if isinstance(sid, str):
            sessions.discard(sid)
        result = {}
    elif method == "ping":
        result = {}
    else:
        return _error(rid, -32601, f"method not found: {method}") if rid is not None else None
    return _reply(rid, result) if has_id else None


def _answer_all(inbox: queue.SimpleQueue) -> None:
    """Worker thread: answer the queued messages in order until it gets None."""
    sessions: set[str] = set()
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
    stdin = _utf8_stdin()
    while (msg := _read_message(stdin)) is not None:
        inbox.put((msg, _turn_of(msg, turns)))
    inbox.put(None)
    worker.join()
    return 0


def main() -> None:
    # ACP server must not print anything else to stdout.
    sys.exit(serve())


if __name__ == "__main__":
    main()

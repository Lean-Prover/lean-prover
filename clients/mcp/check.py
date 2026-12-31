"""Independent MCP client. From a built project, supply a file and optional trusted spec."""
import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import anyio
from mcp import ClientSession, StdioServerParameters, stdio_client

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agent.proofkit.modules import FileRevision
from agent.proofkit.report import _same
from agent.sdk import matches_theorem_reply


def launch_config():
    raw = subprocess.check_output(["prover", "connect", "mcp", "--offline"], timeout=60)
    command = json.loads(raw)["mcpServers"]["lean-prover"]
    env = {k: os.environ[k] for k in ("PROVER_CONFIG_DIR", "PROVER_SESSIONS_DIR", "PROVER_SANDBOX",
                                     "PROVER_PERMISSION_MODE", "ELAN_HOME", "LEAN_NUM_THREADS") if k in os.environ}
    return StdioServerParameters(**command, env=env)


def _read(name):
    path = Path(name).resolve(strict=True)
    if not path.is_relative_to(Path.cwd()) or path.suffix != ".lean" or not path.is_file():
        raise ValueError("Select a Lean file inside the trusted workspace")
    return FileRevision.capture(Path(name))


async def check(server, arguments):
    source = _read(arguments["path"])
    reference = _read(arguments["against"]) if "against" in arguments else source
    source_hash = hashlib.sha256(source.data).hexdigest()
    spec_hash = hashlib.sha256(reference.data).hexdigest()
    snapshot = "against" not in arguments
    if not snapshot:
        source.require_separate(reference)
    name = "review_patch" if snapshot else "check_file"
    if snapshot:
        arguments = {**arguments, "source": source.data.decode(), "base_sha256": source_hash}
    async with stdio_client(server) as (reader, writer), ClientSession(reader, writer) as session:
        info = await session.initialize()
        tools = [t.name for t in (await session.list_tools()).tools]
        if name not in tools:
            raise ValueError(f"{name} was not advertised")
        response = await session.call_tool(name, arguments)
        data = response.model_dump(by_alias=True, exclude_none=True)
        if data.get("isError"):
            raise ValueError(data["content"][0]["text"])
        report = data["structuredContent"]
        if not _same(json.loads(data["content"][0]["text"]), report):
            raise ValueError("MCP text and structured evidence disagree")
        audit = report["check"] if snapshot else report
        verified = (report.get("ok") is True and matches_theorem_reply(audit, source_hash, spec_hash)
                    and (report.get("base_sha256") == source_hash if snapshot else reference.current())
                    and source.current())
        return {"protocol": info.model_dump(by_alias=True)["protocolVersion"], "tools": tools,
                "check": audit, "verified": verified, "scope": "file_snapshot" if snapshot else "against"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path")
    parser.add_argument("against", nargs="?")
    args = {key: value for key, value in vars(parser.parse_args()).items() if value}
    try:
        result = anyio.run(check, launch_config(), args)
    except Exception as exc:  # noqa: BLE001 — turn SDK and transport failures into a CLI error
        while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
            exc = exc.exceptions[0]
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(result))
    return 0 if result["verified"] else 1


if __name__ == "__main__":
    sys.exit(main())

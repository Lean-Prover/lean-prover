"""Independent MCP client. From a built project, supply a file and optional trusted spec."""
import argparse
import json
import os
import subprocess
import sys

import anyio
from mcp import ClientSession, StdioServerParameters, stdio_client


def launch_config():
    raw = subprocess.check_output(["prover", "connect", "mcp", "--offline"], timeout=60)
    command = json.loads(raw)["mcpServers"]["lean-prover"]
    env = {k: os.environ[k] for k in ("PROVER_CONFIG_DIR", "PROVER_SESSIONS_DIR", "PROVER_SANDBOX",
                                     "PROVER_PERMISSION_MODE", "ELAN_HOME", "LEAN_NUM_THREADS") if k in os.environ}
    return StdioServerParameters(**command, env=env)


async def check(server, arguments):
    async with stdio_client(server) as (reader, writer), ClientSession(reader, writer) as session:
        info = await session.initialize()
        tools = [t.name for t in (await session.list_tools()).tools]
        if "check_file" not in tools:
            raise ValueError("check_file was not advertised")
        response = await session.call_tool("check_file", arguments)
        data = response.model_dump(by_alias=True, exclude_none=True)
        if data.get("isError"):
            raise ValueError(data["content"][0]["text"])
        report = data["structuredContent"]
        if json.loads(data["content"][0]["text"]) != report:
            raise ValueError("MCP text and structured evidence disagree")
        verified = report.get("ok") is True and report.get("replayed") is True and report.get("findings") == []
        return {"protocol": info.model_dump(by_alias=True)["protocolVersion"], "tools": tools,
                "check": report, "verified": verified}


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

"""Run both independent stdio clients against the same trusted Lean specification."""
import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if not __package__:
    sys.path.insert(0, str(HERE.parent))

from agent.proofkit.modules import FileRevision
from agent.proofkit.report import _same
from agent.sdk import matches_theorem_reply


def _target(name):
    path = Path(name).resolve(strict=True)
    if path.suffix != ".lean" or not path.is_file() or not path.is_relative_to(Path.cwd()):
        raise ValueError("expected a Lean file below the workspace")
    return path


def _run(command, path, against):
    result = subprocess.run([*command, str(path), str(against)], capture_output=True, check=False, text=True, timeout=1000)
    if result.returncode not in (0, 1):
        raise ValueError(f"{command[1]} failed with exit {result.returncode}: {result.stderr[-500:]}")
    reply = json.loads(result.stdout)
    if reply["verified"] is not (result.returncode == 0):
        raise ValueError("inconsistent client exit status")
    return reply


def _compare(mcp, rpc, sources):
    """Ignore elapsed time. Check the actual inputs and every semantic report field."""
    tools = sorted(mcp["tools"])
    if tools != sorted(rpc["tools"]) or len(set(tools)) != len(tools) or "check_file" not in tools:
        raise ValueError("tool catalogs disagree or lack check_file")
    checks = [{k: v for k, v in reply["check"].items() if k != "seconds"} for reply in (mcp, rpc)]
    if not _same(*checks):
        raise ValueError("MCP and RPC proof reports disagree")
    check = checks[0]
    if (check["file"], check["spec"]) != tuple(sources) or check["receipt"]["sha256"] != sources:
        raise ValueError("receipt does not match the input files")
    verified = matches_theorem_reply(check, sources[check["file"]], sources[check["spec"]])
    if any(reply["verified"] is not verified for reply in (mcp, rpc)):
        raise ValueError("reported verification does not match the evidence")
    return {"protocol": mcp["protocol"], "tools": tools, "verified": verified, "check": check}


def compare(path, against, node_client):
    path, against = _target(path), _target(against)
    source, reference = FileRevision.capture(path), FileRevision.capture(against)
    source.require_separate(reference)
    before = {str(item.real): hashlib.sha256(item.data).hexdigest() for item in (source, reference)}

    def checked(command):
        result = _run(command, path, against)
        if not source.current() or not reference.current():
            raise ValueError("source changed during comparison")
        return result

    mcp = checked([sys.executable, str(HERE / "mcp" / "check.py")])
    rpc = checked(["node", str(node_client)])
    return _compare(mcp, rpc, before)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file")
    parser.add_argument("against")
    parser.add_argument("--node-client", type=Path, default=HERE / "typescript" / "check.mjs")
    args = parser.parse_args()
    try:
        result = compare(args.file, args.against, args.node_client)
    except (ValueError, OSError, KeyError, TypeError, AttributeError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"agreement": False, "error": str(exc)}))
        return 2
    print(json.dumps({"agreement": True, **result}))
    return 0 if result["verified"] else 1


if __name__ == "__main__":
    sys.exit(main())

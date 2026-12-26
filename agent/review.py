"""Human handoff for checked candidates produced by any client."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from . import fill, mcp_files, sdk
from .operations import digest


def load(filename: str, *, unapplied: bool = False) -> dict:
    if filename == "-":
        text = sys.stdin.read(4_194_305)
    else:
        with Path(filename).open(encoding="utf-8") as input_file:
            text = input_file.read(4_194_305)
    if len(text) > 4_194_304:
        raise ValueError("review document too large")
    data = json.loads(text)
    if isinstance(data, dict):
        data = data.get("result", data)
    if isinstance(data, dict):
        data = data.get("structuredContent", data)
    keys = ("path", "source", "base_sha256")
    if not isinstance(data, dict) or not all(isinstance(data.get(k), str) and data[k] for k in keys):
        raise ValueError("expected a candidate with path, source and base_sha256")
    if unapplied and any(data.get(key) for key in ("written", "write", "dependents", "repair_declaration")):
        raise ValueError("expected an unapplied, single-file proposal without repairs")
    # Discard all supplied status, diff and verification fields.
    if "dependents" in data:
        if not isinstance(data["dependents"], bool):
            raise ValueError("expected boolean dependents option")
        if data["dependents"]:
            keys += ("dependents",)
    if "repair_declaration" in data:
        if not isinstance(data["repair_declaration"], str) or not data["repair_declaration"].strip():
            raise ValueError("expected a theorem name for the repair")
        keys += ("repair_declaration",)
    return {key: data[key] for key in keys}


def verify(candidate: dict) -> dict:
    answer = sdk.call("review_patch", candidate)
    if not answer["ok"]:
        raise ValueError(answer["error"])
    return answer["result"]


def apply(candidate: dict, report: dict) -> None:
    """Only called following an explicit human approval of our recomputed report."""
    from . import check, leantool
    from .permissions import PermissionStore

    path = Path(candidate["path"]).resolve(strict=True)
    if path.suffix != ".lean" or not path.is_relative_to(Path.cwd()):
        raise ValueError("expected a Lean file inside the workspace")
    if not report["ok"] or digest(candidate["source"]) != report["sha256"]:
        raise ValueError("the proposed change did not pass review")
    if not mcp_files._may_write(path) or PermissionStore().lookup("fill_gaps", {"path": str(path), "write": True}) == "deny":
        raise ValueError("file changes denied by permissions")
    if (check.receipt(leantool.open_project(path), path) != report["check"]["receipt"]
            or digest(path.read_bytes().decode()) != report["base_sha256"]):
        raise ValueError("project changed since review")
    fill.write_file(path, candidate["source"])
    report["written"] = True


def command(args) -> int:
    try:
        return _run(args)
    except (ValueError, OSError) as exc:
        if not args.json:
            raise
        print(json.dumps({"ok": False, "written": False, "error": str(exc)}))
        return 1


def _run(args) -> int:
    if getattr(args, "project", False) or getattr(args, "dependents", False):
        from . import queue_review

        return queue_review.command(args)
    candidate = load(args.patch)
    if candidate.get("dependents"):
        from . import queue_review

        return queue_review.command(args, candidate=candidate)
    report = verify(candidate)
    if args.apply and report["ok"]:
        if args.patch != "-" and load(args.patch) != candidate:
            raise ValueError("candidate changed during review")
        apply(candidate, report)
    if args.json:
        print(json.dumps(report))
    else:
        print(report["diff"])
        for finding in report["check"]["findings"]:
            print(finding["text"])
        print("Applied" if report["written"] else "Checked, no changes made" if report["ok"] else "Check failed")
    return 0 if report["ok"] else 1

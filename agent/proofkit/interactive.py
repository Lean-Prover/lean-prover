"""Interactive operations shared between the local editor and a trusted worker."""
from __future__ import annotations

from .engine import Cancelled, Engine, EngineError, Timeout
from .report import digest
from .trace import (
    choose_proof,
    goal_parts,
    isolated_branch,
    plain_goals,
    proof_tree,
    tactic_edit,
    tactic_options,
)


def describe(engine: Engine, request: dict) -> dict:
    source = request["source"]
    line, column = int(request["line"]), int(request["column"])
    path = request["path"]
    spec = request.get("specification", "")
    action = request["action"]
    revision = str(request["revision"])
    data = {"source_sha256": digest(source), "spec_sha256": digest(spec), "revision": revision,
            "path": path, "line": line, "column": column, "output": [], "diagnostics": []}
    log = data["output"]
    if action == "verify":
        report = engine.verify(path, source, spec, revision=revision,
                               standalone=request.get("standalone") is True)
        data["report"] = report
        log.extend([report["reason"], *(f["text"] for f in report["findings"])])
        for check in report["checkers"]:
            log.append(f"{check['name']}  {check['status']}  {check.get('message', '')}".rstrip())
        if report["state"] in ("stale", "timed_out"):
            return data
    branch, holes = isolated_branch(source)
    if holes:
        log.append("Inspecting an isolated skip at empty bullet lines " + ", ".join(map(str, holes))
                   + ". The original buffer is unchanged.")
    goal_data: list[str] = []
    if action != "cursor":
        try:
            proof = choose_proof(engine.steps(path, branch), line)
            if proof:
                tree = proof_tree(proof, source, holes)
                data["tree"] = tree
                if tree["ambiguous"]:
                    log.append("Simultaneous goal changes. Inspect the steps for exact goal order.")
                for step in tree["steps"]:
                    for message in step["errors"]:
                        log.append(f"Line {step['line']}  {message}")
                        data["diagnostics"].append({"line":step["line"], "message":message})
                if tree["open"]:
                    goal_data = [tree["nodes"][x]["raw"] for x in tree["open"]]
        except (Cancelled, Timeout):
            raise
        except EngineError as exc:
            log.append(f"Proof trace unavailable. {exc}")
    # The saved file's digest and the in-memory branch revision are checked
    # independently by the native client.
    try:
        response = engine.inspect(path, branch, line, column)
        data["lsp"] = True
        data["document_version"] = response.get("document_version")
        rendered = response.get("goals")
        if not isinstance(rendered, list) or not all(isinstance(goal, str) for goal in rendered):
            rendered = plain_goals(response.get("result"))
        if rendered and not data.get("tree", {}).get("finished"):
            goal_data = rendered
        for diagnostic in response.get("diagnostics", []):
            if holes and "unsolved goals" in diagnostic.get("message", ""):
                continue
            at = diagnostic.get("range", {}).get("start", {})
            item = {"line": 1 + at.get("line", 0), "character": at.get("character", 0),
                    "severity": diagnostic.get("severity"), "message": diagnostic.get("message", "")}
            data["diagnostics"].append(item)
            log.append(f"Line {item['line']}  {item['message']}")
    except (Cancelled, Timeout):
        raise
    except EngineError as exc:
        log.append(f"Language server unavailable. {exc}")
    if data.get("report", {}).get("state") == "verified":
        goal_data = []
    data["goals"] = [goal_parts(goal) for goal in goal_data]
    data["known"] = bool(goal_data or data.get("tree", {}).get("finished")
                         or data.get("report", {}).get("state") == "verified")
    # A candidate is kept separate from the user's current proof. Do not infer
    # success from a local heuristic, a drawing, or the number of visible goals.
    if goal_data:
        options = tactic_options(goal_data[0])
        if options:
            suggestion = options[0]
            edit = tactic_edit(source, line, column, suggestion["code"])
            candidate = source[:edit["start"]] + edit["text"] + source[edit["end"]:]
            data["suggestion"] = suggestion
            suggestion.update(checked=False, edit=edit, candidate_sha256=digest(candidate))
            at_gap = line in holes or edit["start"] < edit["end"]
            if (action != "cursor" and spec and at_gap
                    and len(goal_data) == 1 and not engine.cancelled()):
                try:
                    result = engine.verify(path, candidate, spec, revision=revision,
                                           standalone=request.get("standalone") is True)
                    suggestion["checked"] = (result["state"] == "verified"
                                             and result.get("source_sha256") == suggestion["candidate_sha256"]
                                             and result.get("spec_sha256") == data["spec_sha256"])
                    log.append(f"Tried {suggestion['code']} in a private branch. {result['reason']}")
                except (Cancelled, Timeout):
                    raise
                except EngineError as exc:
                    log.append(f"Could not precheck the suggestion. {exc}")
    return data

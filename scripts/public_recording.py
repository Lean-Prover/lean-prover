"""Check consistency of the reviewed swap_and example before a static build.

A recording is a historical teaching aid. This module cannot issue a verdict.
Only record-example.py runs the fresh native check. Both sites pin the exact
recording checked here alongside their source, specification and toolchain.
"""

from __future__ import annotations

import json
from datetime import datetime

from proofkit.report import digest, matches_portable_reply
from proofkit.trace import goal_parts, proof_tree

FORMAT = "lean-prover-recording/v1"
THEOREM = "Logic.swap_and"
TARGETS = {5: ["Q ∧ P"], 6: ["Q", "P"], 7: ["P"], 8: []}


def _trace(tree, source):
    steps = tree["steps"]
    if (
        tree["name"] not in {"swap_and", THEOREM}
        or tree["line"] != 5
        or not isinstance(steps, list)
        or [step["line"] for step in steps] != list(TARGETS)
    ):
        return False
    lines = source.splitlines()
    rows = []
    for step in steps:
        line = step["line"]
        goals = step["after"]
        if (
            type(line) is not int
            or not isinstance(goals, list)
            or any(not isinstance(goal, str) or "⊢" not in goal for goal in goals)
            or [goal_parts(goal)["target"] for goal in goals] != TARGETS[line]
            or not isinstance(step["premises"], list)
        ):
            return False
        rows.append(
            {
                "line": line,
                "code": lines[line - 1],
                "goals": goals,
                "errors": [],
                "premises": step["premises"],
            }
        )

    # The complete reconstruction binds each frame to its exact tactic and
    # preceding frame, including sibling identities and final branch closure.
    rebuilt = proof_tree(
        {"name": tree["name"], "line": 5, "finished": True, "rows": rows}, source
    )
    if rebuilt["ambiguous"] or not rebuilt["finished"] or rebuilt["open"]:
        return False
    return json.dumps(tree, sort_keys=True, allow_nan=False) == json.dumps(
        rebuilt, sort_keys=True, allow_nan=False
    )


def report_matches(report, source, spec, pin, *, editor=False):
    """Compare the two original inputs and the checker's normalized evidence."""
    cert = report["certificate"]
    env = cert["environment"]
    return (
        report["schema"] == "lean-prover-report/v1"
        and report["state"] == "verified"
        and report["source_sha256"] == digest(source)
        and isinstance(report["revision"], str)
        and (
            report["revision"].isdecimal()
            if editor
            else report["revision"] == digest(source)
        )
        and report["spec_sha256"] == digest(spec)
        and env["lean"] == pin
        and report["environment_sha256"]
        == digest(json.dumps(env, sort_keys=True, allow_nan=False))
        and type(report["duration_ms"]) is int
        and report["duration_ms"] >= 0
        and isinstance(report["reason"], str)
        and report["reason"].strip()
        and datetime.fromisoformat(report["checked_at"]).utcoffset() is not None
        and cert["targets"] == [THEOREM]
        and [t["name"] for t in report["theorems"]] == [THEOREM]
        and matches_portable_reply(
            report, digest(source), digest(spec), report["revision"], expected_targets=(THEOREM,)
        )
    )


def _unique(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("Duplicate recording property.")
        result[key] = value
    return result


def recording_lock(text: str, source: str, spec: str, pin: str) -> dict:
    """Refuse a mismatched snapshot or a misleading unavailable marker."""
    try:
        demo = json.loads(text, object_pairs_hook=_unique)
        if demo["format"] != FORMAT:
            raise ValueError("Unknown recording format.")
        status = demo["status"]
        if status == "unavailable":
            valid = (
                set(demo) == {"format", "status", "reason"}
                and isinstance(demo["reason"], str)
                and demo["reason"].strip()
            )
        else:
            valid = (
                status == "recorded"
                and set(demo)
                == {
                    "format",
                    "status",
                    "pin",
                    "source",
                    "specification",
                    "report",
                    "tree",
                }
                and demo["pin"] == pin
                and demo["source"] == source
                and demo["specification"] == spec
                and source != spec
                and report_matches(demo["report"], source, spec, pin)
                and _trace(demo["tree"], source)
            )
    except (
        AttributeError,
        IndexError,
        KeyError,
        TypeError,
        ValueError,
        RecursionError,
        OverflowError,
    ) as exc:
        raise ValueError("Malformed public proof recording.") from exc
    if not valid:
        raise ValueError(
            "The public recording disagrees with its trace, proof evidence or pinned inputs."
        )
    return {
        "status": status,
        "sha256": digest(text),
        "source_sha256": digest(source),
        "spec_sha256": digest(spec),
    }

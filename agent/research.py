"""Local DAG runner. Workers only check files or propose proof text."""
from __future__ import annotations

import argparse
import json
import os
import re
import textwrap
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import nullcontext
from contextvars import copy_context
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

from . import lean, llm, retrieval, sdk
from .check import verified_reply
from .cli.bench import _atomic_write_text
from .disprove import is_refuted
from .operations import digest
from .provider_config import models_disabled
from .validate import matches_proof, validation_source


def add_commands(sub) -> None:
    p = sub.add_parser("project", help="plan, verify or resume a proof graph or Lean directory")
    p.add_argument("manifest", type=Path, help="JSON tasks or a directory of Lean files")
    p.add_argument("--out", type=Path, default=Path("prover-project.json"), help="atomic checkpoint")
    p.add_argument("--workers", type=int, choices=range(1, 17), default=1)
    p.add_argument("--max-steps", type=int, default=20, help="model steps per proof")
    p.add_argument("--max-model-calls", type=int, help="hard limit on model attempts across this invocation")
    p.add_argument("--token-budget", type=int, help="stop new calls after this many reported tokens")
    p.add_argument("--reserve-input", action="store_true",
                   help="reserve prompt bytes before authorizing output under a token or cost budget")
    p.add_argument("--cost-budget-usd", type=float, help="stop new calls at this estimated USD cost or unknown pricing")
    p.add_argument("--seconds", type=int, default=3600, help="cooperative time budget for this run")
    p.add_argument("--resume", action="store_true", help="recheck saved proofs and retry incomplete tasks")
    p.add_argument("--plan", action="store_true", help="print the graph without running Lean or writing a file")
    p.add_argument("--skip", action="append", default=[], metavar="ID", help="cancel a task and block its dependents")
    p.add_argument("--control", type=Path, help='live JSON control file with "pause" and "cancel" fields')
    p.add_argument("--events", type=Path, help="append task transitions and progress to a local JSONL log")
    p.add_argument("--use-model", action="store_true", help="also send unresolved --fill gaps to the selected model")
    p.add_argument("--decompose", action="store_true", help="split simple conjunctions into parallel proof tasks and recheck the combined theorem")
    p.add_argument("--check-merged", action="store_true", help="with --fill, stage and verify all files and built dependents together")
    p.add_argument("--fill", action="store_true", help="try to fill gaps in memory and check candidate files")
    p.add_argument("--export-traces", type=Path, help="export proof steps for explicitly marked training files")
    p.set_defaults(fn=command)


def _hash(value: object) -> str:
    return digest(json.dumps(value, sort_keys=True, allow_nan=False))


def _file(name: str) -> Path:
    path = Path(name).resolve(strict=True)
    if not path.is_relative_to(Path.cwd()) or path.suffix != ".lean" or not path.is_file():
        raise ValueError(f"expected a Lean file in the workspace: {name}")
    from .permissions import PermissionStore

    if PermissionStore().lookup("read", {"path": str(path)}, Path.cwd()) == "deny":
        raise ValueError(f"reading {name} was denied")
    return path


def _folder_tasks(source: Path) -> list[dict]:
    root = source.resolve(strict=True)
    if not root.is_relative_to(Path.cwd()):
        raise ValueError("project folder outside the workspace")
    files = {}
    for folder, subdirs, names in os.walk(root):
        subdirs[:] = sorted(s for s in subdirs if not s.startswith(".") and s not in ("build", "lake-packages"))
        for name in sorted(names):
            if not name.startswith(".") and name.endswith(".lean") and name != "lakefile.lean":
                path = Path(folder, name)
                files[path] = str(path.relative_to(root))
                if len(files) > 10000:
                    raise ValueError("too many project files")
    # Match unambiguous local imports without invoking Lake while planning.
    modules = {}
    for path, key in files.items():
        parts = path.relative_to(Path.cwd()).with_suffix("").parts
        for i in range(len(parts)):
            alias = ".".join(parts[i:])
            modules[alias] = key if alias not in modules else None
    items = []
    for path, key in files.items():
        deps = set()
        for line in lean.mask_comments(_file(str(path)).read_text(encoding="utf-8")).splitlines():
            if not line.strip() or line.strip() in ("module", "prelude"):
                continue
            match = re.fullmatch(r"\s*(?:(?:public|meta|private)\s+)*import\s+(.+)", line)
            if not match:
                break
            for module in match[1].split():
                if dep := modules.get(module):
                    deps.add(dep)
        items.append({"path": str(path.relative_to(Path.cwd())), "id": key, "depends_on": sorted(deps)})
    return items


def _conjuncts(task):
    """Only split unambiguous top-level conjunctions with simple explicit binders."""
    statement = task.get("statement", "").strip()
    if ("∧" not in statement or lean.mask_comments(statement) != statement
            or any(c in statement for c in '"`«»\n') or ":=" in statement or "->" in statement):
        return []
    head = re.fullmatch(r"(theorem|lemma) +([A-Za-z_]\w*)((?: *\([^()]*\))*) *: *(.+)", statement)
    if not head:
        return []
    target = head[4]
    start = depth = 0
    parts = []
    for i, char in enumerate(target):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif depth == 0 and char in "→↔∀∃∨,;:[]{}|>":
            return []
        elif depth == 0 and char == "∧":
            parts.append(target[start:i].strip())
            start = i + 1
        if depth < 0:
            return []
    parts.append(target[start:].strip())
    if depth or not 2 <= len(parts) <= 8 or not all(parts):
        return []
    return [f"{head[1]} {head[2]}_part{i}{head[3]} : {part}" for i, part in enumerate(parts, 1)]


def _replay(statement, source, stopped):
    """Trust only fresh, consistent evidence from this process for the supplied text."""
    reply = sdk.call("validate_proof", {"statement": statement, "lean_code": source}, cancelled=stopped)
    result = reply.get("result")
    if (reply.get("ok") is True and isinstance(result, dict)
            and result.get("ok") is True and result.get("verified") is True
            and result.get("input_sha256") == digest(source)
            and result.get("statement_sha256") == digest(statement)
            and matches_proof(statement, validation_source(source), result.get("check"))):
        return result["check"]
    return None


def _combine(task, by_id, stopped):
    """Reassemble only the tactic bodies. Lean judges the original reviewed statement."""
    from .prover_loop import HEADER

    tactics = []
    for key in task["parts"]:
        helper = by_id[key]
        _, sep, body = helper.get("proof", "").rpartition(lean.split_signature(helper["statement"]))
        if not sep or not body.strip():
            return {"status": "unresolved", "error": f"cannot isolate the proof of {key}"}
        tactics.append(textwrap.dedent(body.strip("\n")).strip())
    proof = tactics.pop()
    for tactic in reversed(tactics):
        proof = "constructor\n· " + textwrap.indent(tactic, "  ").lstrip() + "\n· " + textwrap.indent(proof, "  ").lstrip()
    source = HEADER + lean.split_signature(task["statement"]) + "\n" + textwrap.indent(proof, "  ") + "\n"
    check = _replay(task["statement"].strip(), source, stopped)
    if not check:
        return {"status": "unresolved", "error": "combined proof failed verification"}
    return {"status": "verified", "proof": source, "check": check}


def tasks_for(source: Path, *, decompose=False) -> list[dict]:
    if source.is_dir():
        items = _folder_tasks(source)
    else:
        data = json.loads(source.read_text(encoding="utf-8"))
        items = data.get("tasks") if isinstance(data, dict) else data
    if not isinstance(items, list) or not items or len(items) > 10000:
        raise ValueError("expected between 1 and 10000 tasks")
    by_id = {}
    for entry in items:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str) or not entry["id"].strip():
            raise ValueError("every task needs a nonempty string id")
        key = entry["id"]
        deps = entry.get("depends_on", [])
        if key in by_id:
            raise ValueError(f"duplicate task {key}")
        if not isinstance(deps, list) or not all(isinstance(dep, str) for dep in deps):
            raise ValueError(f"invalid dependencies for {key}")
        fields = {k: entry[k] for k in ("statement", "path", "against", "hint", "passage") if k in entry}
        if (("path" in fields) == ("statement" in fields) or ("against" in fields and "path" not in fields)
                or any(not isinstance(x, str) or not x.strip() for x in fields.values())):
            raise ValueError(f"expected a path or a statement for {key}")
        split = entry.get("split", "private")
        if split not in ("private", "train", "evaluation"):
            raise ValueError(f"invalid split for {key}")
        task = {"id": key, "depends_on": deps, "split": split, **fields}
        if "statement" in task:
            task["statement_sha256"] = digest(task["statement"].strip())
            if entry.get("statement_sha256", task["statement_sha256"]) != task["statement_sha256"]:
                raise ValueError(f"reviewed statement changed for {key}")
        else:
            for field in ("path", "against"):
                if field in task:
                    task[field + "_sha256"] = digest(_file(task[field]).read_bytes().decode())
                    if entry.get(field + "_sha256", task[field + "_sha256"]) != task[field + "_sha256"]:
                        raise ValueError(f"pinned {field} changed for {key}")
        if decompose and (parts := _conjuncts(task)):
            task["parts"] = []
            for i, part in enumerate(parts, 1):
                part_id = f"{key}/part-{i}"
                if part_id in by_id:
                    raise ValueError(f"duplicate task {part_id}")
                by_id[part_id] = {**{k: task[k] for k in ("split", "hint") if k in task},
                                  "id": part_id, "parent": key, "statement": part,
                                  "statement_sha256": digest(part), "depends_on": deps}
                task["parts"].append(part_id)
            task["depends_on"] = task["parts"]
        if len(by_id) >= 10000:
            raise ValueError("too many project tasks after decomposition")
        by_id[key] = task
    _split_check(by_id.values())
    deps = {k: t["depends_on"] for k, t in by_id.items()}
    unknown = set().union(*deps.values()) - set(by_id)
    if unknown:
        raise ValueError(f"unknown dependencies: {sorted(unknown)}")
    try:
        order = list(TopologicalSorter(deps).static_order())
    except CycleError as exc:
        raise ValueError(f"dependency cycle: {exc.args[1]}") from exc
    tasks = [by_id[k] for k in order]
    _revisions(tasks)
    return tasks


def _revisions(tasks):
    by_id = {task["id"]: task for task in tasks}
    for task in tasks:
        task.pop("revision", None)
        task.pop("status", None)
        task["revision"] = _hash([task, [by_id[d]["revision"] for d in task["depends_on"]]])
        task["status"] = "blocked" if task["depends_on"] else "ready"


def _split_check(tasks):
    """Keep whole evaluation projects and identical file contents out of training."""
    from .leantool import find_root

    groups = {}
    for task in tasks:
        if task["split"] == "private":
            continue
        for key in ("path", "against"):
            if key in task:
                for item in (find_root(_file(task[key])), task[key + "_sha256"]):
                    if groups.setdefault(item, task["split"]) != task["split"]:
                        raise ValueError("training and evaluation inputs overlap")
        if "statement" in task and groups.setdefault(task["statement_sha256"], task["split"]) != task["split"]:
            raise ValueError("training and evaluation statements overlap")


def _training_rows(tasks):
    """Only export explicitly shared, fully replayed files with no generated changes."""
    for task in tasks:
        if (task["split"] != "train" or not task.get("path") or task.get("candidate", {}).get("source")
                or task.get("staged_imports")
                or task["status"] != "verified" or task.get("check", {}).get("replayed") is not True):
            continue
        path = _file(task["path"])
        result = sdk.call("proof_steps", {"path": str(path)})
        if not result["ok"]:
            raise ValueError(result["error"])
        if digest(path.read_bytes().decode()) != task["path_sha256"]:
            raise ValueError("source changed while exporting")
        receipt = task["check"]["receipt"]
        for proof in result["result"]["proofs"]:
            if proof["finished"]:
                for before, after in zip(proof["rows"], proof["rows"][1:], strict=False):
                    yield {"source_sha256": task["path_sha256"], "name": proof["name"], "line": after["line"],
                           "lean": receipt["lean"], "packages": sorted(receipt["packages"]),
                           "task_revision": task["revision"], "split": "train", "premises": after.get("premises", []),
                           "goals": before["goals"], "tactic": after["code"], "remaining": after["goals"]}


def _run(task, args, cached, stopped, progress):
    def call(name, **values):
        reply = sdk.call(name, values, cancelled=stopped, progress=progress)
        if not reply["ok"]:
            raise ValueError(reply["error"])
        if name == "review_patch" and not isinstance(reply["result"].get("check"), dict):
            raise ValueError("review_patch returned no check")
        return reply["result"]

    if path := task.get("path"):
        if args.fill and task.get("against"):
            raise ValueError("use the original file as the specification for --fill")
        proposal = None
        usage = {}
        resumed = False
        if args.fill:
            prior = cached.get("candidate")
            if (cached.get("revision") == task["revision"] and isinstance(prior, dict)
                    and isinstance(prior.get("source"), str) and prior["source"]):
                # Only reuse text. A saved diff or verdict can be forged.
                fresh = sdk.call("review_patch", {"path": path, "source": prior["source"],
                                 "base_sha256": task["path_sha256"]}, cancelled=stopped)
                if fresh["ok"] and fresh["result"]["ok"]:
                    proposal = fresh["result"]
                    resumed = True
            if proposal is None:
                proposal = call("fill_gaps", path=path, base_sha256=task["path_sha256"], write=False,
                                use_model=args.use_model, max_steps=min(args.max_steps, 100),
                                **({"hint": task["hint"]} if "hint" in task else {}))
                usage = {k: proposal[k] for k in ("tokens", "cost_usd", "model", "provider",
                                                  "model_calls", "pricing_status", "termination") if k in proposal}
        if resumed:
            report = proposal["check"]
        elif proposal and proposal.get("source"):
            result = call("review_patch", path=path, source=proposal["source"], base_sha256=task["path_sha256"])
            report = result["check"]
        elif task.get("against"):
            report = call("check_file", path=path, against=task["against"])
        else:
            snapshot = _file(path).read_bytes().decode()
            report = call("review_patch", path=path, source=snapshot, base_sha256=task["path_sha256"])["check"]
        for key in ("path", "against"):
            if key in task and digest(_file(task[key]).read_bytes().decode()) != task[key + "_sha256"]:
                raise ValueError("source changed during project run")
        checked = digest(proposal["source"]) if proposal and proposal.get("source") else task["path_sha256"]
        verified = verified_reply(report, checked, task.get("against_sha256", task["path_sha256"]))
        return {"status": "verified" if verified else "unresolved", "check": report, **usage,
                **({"candidate": proposal, "resumed": resumed} if proposal else {})}
    statement = task["statement"].strip()
    # A checkpoint supplies candidate text only. Even a positive saved result needs replay.
    if cached.get("revision") == task["revision"] and isinstance(cached.get("proof"), str) and cached["proof"]:
        check = _replay(statement, cached["proof"], stopped)
        if check:
            return {"status": "verified", "proof": cached["proof"], "check": check, "resumed": True}
        if stopped():
            return {"status": "cancelled"}
    result = call("prove_theorem", statement=statement, statement_sha256=task["statement_sha256"],
                  hint=task.get("hint", ""), max_steps=args.max_steps, use_model=not models_disabled())
    payload = {k: result[k] for k in ("steps", "tokens", "cost_usd", "open_goals", "session", "error",
                                      "model", "provider", "model_calls", "pricing_status", "termination") if k in result}
    status = result.get("outcome")
    if status in {"unresolved", "error", "cancelled", "timed_out", "unavailable", "rejected"}:
        return {"status": status, **payload}
    if (result.get("statement_sha256") == task["statement_sha256"] and result.get("statement") == statement
            and not result.get("error")):
        check = result.get("check")
        if (status == "verified" and result.get("proved") is True and result.get("verified") is True
                and not result.get("refutation_check") and matches_proof(statement, result.get("proof"), check)
                and check["spec_sha256"] == result.get("reference_sha256")):
            return {"status": status, "proof": result["proof"], "check": check, **payload}
        refutation = result.get("refutation_check")
        if (status == "refuted" and result.get("proved") is False and result.get("verified") is False
                and not result.get("proof") and is_refuted(statement, refutation)
                and result.get("reference_sha256") == refutation["original_sha256"]):
            return {"status": status, "counterexample": refutation, **payload}
    return {**payload, "status": "unresolved", "error": "missing or inconsistent theorem evidence"}


def _control(path, by_id):
    if not path or not path.exists():
        return False, set()
    if not path.is_file() or path.stat().st_size > 1024 * 1024:
        raise ValueError("invalid control file")
    obj = json.loads(path.read_bytes())
    if not isinstance(obj, dict) or obj.keys() - {"pause", "cancel"}:
        raise ValueError("expected pause or cancel in --control")
    pause, ids = obj.get("pause", False), obj.get("cancel", [])
    if not isinstance(pause, bool) or not isinstance(ids, list) or any(
            not isinstance(k, str) or k not in by_id for k in ids):
        raise ValueError("invalid pause value or unknown ID in --control")
    return pause, set(ids)


def command(args: argparse.Namespace) -> int:
    if args.export_traces and (args.export_traces.suffix != ".jsonl" or args.export_traces.exists()):
        raise ValueError("use a new .jsonl file for exported traces")
    if args.seconds < 1 or not 1 <= args.max_steps <= 1000:
        raise ValueError("expected positive seconds and 1 to 1000 steps")
    if args.use_model and (not args.fill or models_disabled()):
        raise ValueError("--use-model requires --fill without --no-model")
    limits = (args.max_model_calls, args.token_budget, args.cost_budget_usd)
    metered = args.reserve_input or any(limit is not None for limit in limits)
    budget = llm.ModelBudget(*limits, reserve_input=args.reserve_input) if metered else None
    tasks = tasks_for(args.manifest, decompose=args.decompose)
    if args.decompose and not any("statement" in t for t in tasks):
        raise ValueError("--decompose requires a manifest with statement tasks")
    if args.check_merged and (not args.fill or not all("path" in t for t in tasks)):
        raise ValueError("--check-merged requires --fill and file tasks in one project")
    merged = None
    by_id = {t["id"]: t for t in tasks}
    if set(args.skip) - by_id.keys():
        raise ValueError("unknown task in --skip")
    if args.out.suffix != ".json" or args.out.resolve() == args.manifest.resolve():
        raise ValueError("use a separate .json checkpoint")
    paths = [p.resolve() for p in (args.control, args.out, args.manifest, args.events, args.export_traces) if p]
    if len(paths) != len(set(paths)):
        raise ValueError("use distinct paths for inputs, checkpoints and logs")
    if args.events and (args.events.suffix != ".jsonl" or args.events.is_symlink()):
        raise ValueError("use a .jsonl file for events")
    if args.out.exists() and not args.resume and not args.plan:
        raise ValueError("checkpoint exists, choose another --out or --resume")
    start = time.monotonic()
    cancelled = threading.Event()

    def stopped():
        return cancelled.is_set() or time.monotonic() - start >= args.seconds

    stage = None
    if args.check_merged and len(tasks) > 1 and not args.plan:
        from .project_stage import ProjectStage

        stage = ProjectStage(tasks, stopped)
        _revisions(tasks)
        by_id = {t["id"]: t for t in tasks}
    cache = {}
    if args.resume:
        prior = json.loads(args.out.read_text(encoding="utf-8"))
        if not isinstance(prior, dict) or prior.get("schema_version") != sdk.VERSION or not isinstance(prior.get("tasks"), list):
            raise ValueError("invalid project checkpoint")
        cache = {t["id"]: t for t in prior["tasks"] if isinstance(t, dict) and isinstance(t.get("id"), str)}
        for task in tasks:
            if task["id"] in cache:
                old = cache[task["id"]]
                if isinstance(old.get("unverified_cache"), dict):
                    old = cache[task["id"]] = {**old, **{key: value for key, value in old["unverified_cache"].items()
                                                        if key in ("candidate", "proof")}}
                task["stale"] = old.get("revision") != task["revision"]
                previous = {k: old[k] for k in ("status", "revision", "error", "open_goals", "proof")
                            if isinstance(old.get(k), (str, list))}
                if isinstance(proposal := old.get("candidate"), dict):
                    previous.update({k: proposal[k] for k in ("diff", "gaps") if k in proposal})
                task["previous"] = previous
    paused = False
    skipped = set(args.skip)
    pauses = {}

    def saved(task):
        # A paused resume or a second interruption must not discard the
        # previous proof while it still awaits fresh verification.
        old = cache.get(task["id"], {})
        if (task["status"] not in ("running", "ready", "blocked", "paused", "cancelled")
                or old.get("revision") != task["revision"]):
            return task
        if "statement" in task and isinstance(old.get("proof"), str):
            return {**task, "unverified_cache": {"proof": old["proof"]}}
        prior = old.get("candidate")
        if "path" in task and isinstance(prior, dict) and isinstance(prior.get("source"), str):
            return {**task, "unverified_cache": {"candidate": {"source": prior["source"]}}}
        return task

    def snapshot(finished=False):
        rows = [saved(t) for t in tasks]
        extra = {}
        if any(t["split"] == "evaluation" for t in rows):
            extra["evaluation"] = {
                "retrieval": False, "reuse_proofs": False, "corpus_growth": False,
                "workers": args.workers, "max_steps": args.max_steps, "seconds": args.seconds,
                "outcomes": {t["id"]: t["status"] for t in rows if t["split"] == "evaluation"},
            }
        if merged is not None:
            extra["merged"] = merged
            finished = finished and merged["ok"]
        if budget:
            state, usage = budget.snapshot()
            rows = [{**t, **usage.get(t["id"], {})} for t in rows]
            extra["budget"] = state
            if state["termination"] and not all(row["status"] == "verified" for row in rows):
                extra["termination"] = state["termination"]
                finished = False
        if stopped():
            extra["termination"] = "cancelled" if cancelled.is_set() else "time_budget"
            finished = False
        data = {"schema_version": sdk.VERSION, "tasks": rows, "complete": finished, **extra,
                "wall_seconds": round(time.monotonic() - start, 3),
                "total_tokens": sum(t.get("tokens", 0) for t in rows),
                "paused": paused, **llm.cost_summary(rows)}
        result = json.dumps(data, allow_nan=False)
        if not args.plan:
            _atomic_write_text(args.out, result + "\n")
        return result

    if args.plan:
        print(snapshot())
        return 0
    pending = set(by_id)
    running = {}
    lock = threading.Lock()
    if args.events:
        with args.events.open("a" if args.resume else "x", encoding="utf-8"):
            pass

    def event(key, status, detail=None):
        if args.events:
            row = {"id": key, "status": status, "seconds": round(time.monotonic() - start, 3)}
            if detail:
                row["message"] = str(detail)[:1024]
            with lock, args.events.open("a", encoding="utf-8") as log:
                log.write(json.dumps(row) + "\n")

    def worker(task):
        key = task["id"]

        def stop():
            return stopped() or pauses[key].is_set()

        evaluation = task["split"] == "evaluation"
        with (budget.task(key, stop) if budget else nullcontext(),
              retrieval.holdout() if evaluation else nullcontext()):
            if task.get("parts"):
                return _combine(task, by_id, stop)
            prior = {} if evaluation else cache.get(key, {})

            def progress(msg):
                event(key, "progress", msg)

            def execute():
                return _run(task, args, prior, stop, progress)

            if stage:
                return stage.run(folder, task, by_id, execute, stop, progress)
            return execute()

    def controls():
        nonlocal paused
        pause, ids = _control(args.control, by_id)
        paused = paused or pause
        skipped.update(ids)
        for key in ids:
            if key in pauses:
                pauses[key].set()

    controls()
    snapshot()
    with (stage.project.workdir() if stage else nullcontext()) as folder, ThreadPoolExecutor(args.workers) as pool:
        try:
            while pending or running:
                controls()
                dirty = False
                for key in sorted(skipped & pending):
                    pending.remove(key)
                    by_id[key]["status"] = "cancelled"
                    event(key, "cancelled")
                    dirty = True
                if not stopped() and not paused:
                    for key, task in by_id.items():
                        if len(running) >= args.workers:
                            break
                        if key in pending and all(by_id[dep]["status"] == "verified" for dep in task["depends_on"]):
                            pending.remove(key)
                            task["status"] = "running"
                            pauses[key] = threading.Event()
                            event(key, "running")
                            running[pool.submit(copy_context().run, worker, task)] = task
                            dirty = True
                if not running:
                    break
                if dirty:
                    snapshot()
                done, _ = wait(running, timeout=0.25 if args.control else None, return_when=FIRST_COMPLETED)
                if done:
                    controls()
                for future in done:
                    task = running.pop(future)
                    key = task["id"]
                    try:
                        task.update(future.result())
                    except (ValueError, OSError) as exc:
                        task.update(status="cancelled" if stopped() else "error", error=str(exc))
                    if pauses.pop(key).is_set():
                        task["status"] = "cancelled"
                    event(key, task["status"], task.get("error") or task.get("termination"))
                if done:
                    snapshot()
        except KeyboardInterrupt:
            cancelled.set()
            for task in running.values():
                task["status"] = "cancelled"
                event(task["id"], "cancelled")
        except BaseException:
            cancelled.set()
            raise
    for key in pending:
        by_id[key]["status"] = "cancelled" if stopped() else "paused" if paused else "blocked"
        event(key, by_id[key]["status"])
    verified = all(t["status"] == "verified" for t in tasks)
    if args.check_merged and verified and not stopped() and not paused:
        from .queue_review import Rejected, verify

        try:
            if stage:
                stage.current()
            reviewed = verify({"tasks": tasks}, dependents=True, allow_unchanged=True, stop=stopped)
            merged = reviewed.result
            if any(f["check"].get("replayed") is not True for f in merged["files"]):
                merged.update(ok=False, error="kernel replay unavailable for one or more modules")
        except Rejected as exc:
            merged = exc.result()
        except (ValueError, OSError) as exc:
            merged = {"ok": False, "error": str(exc)}
    print(snapshot(verified and not stopped() and not skipped and not paused))
    if cancelled.is_set():
        return 130
    if paused:
        return 1
    if args.export_traces and not stopped():
        rows = "".join(json.dumps(row) + "\n" for row in _training_rows(tasks))
        with args.export_traces.open("x", encoding="utf-8") as output:
            output.write(rows)
    return 0 if verified and not stopped() and (not args.check_merged or merged and merged["ok"]) else 1

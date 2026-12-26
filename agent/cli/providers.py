"""List providers locally or explicitly probe one endpoint."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from .. import llm, models
from ..provider_config import (
    ProviderConfig,
    effective_provider_configs,
    offline,
)


def add_provider_commands(sub) -> None:
    providers = sub.add_parser("providers", help="list providers without contacting them")
    providers.add_argument("--models", metavar="NAME", help="query one provider for model IDs")
    providers.add_argument("--json", action="store_true")
    providers.add_argument("--offline", action="store_true", help="only query loopback endpoints")
    providers.set_defaults(fn=_providers, ai_options=True)
    doctor = sub.add_parser("doctor", help="check Lean and model configuration")
    doctor.add_argument("--provider", help="provider to inspect")
    doctor.add_argument("--model", help="model ID to inspect")
    doctor.add_argument("--route", nargs=2, action="append", metavar=("PROVIDER", "MODEL"),
                        help="compare explicit provider/model pairs, repeat for additional routes")
    doctor.add_argument("--require", action="append", choices=["discovery", "streaming", "tools"],
                        help="with --live, fail if this optional capability is unavailable (repeatable)")
    doctor.add_argument("--live", action="store_true", help="send model probes, which may incur charges")
    doctor.add_argument("--repair", action="store_true",
                        help="with --live, ask the model to repair a fixed failing proof and run Lean")
    doctor.add_argument("--json", action="store_true")
    doctor.set_defaults(fn=_doctor)


def _providers(args: argparse.Namespace) -> int:
    if args.models:
        with models.provider_scope(args.models) as config:
            ids = llm.available_models()
            if args.json:
                print(json.dumps({"provider": config.public_info(), "models": ids}))
            elif ids:
                print("\n".join(ids))
            else:
                print("No models listed. Check the endpoint, credentials and offline settings.")
            return 0 if ids else 1
    rows = [p.public_info() for p in effective_provider_configs()]
    if args.json:
        print(json.dumps({"providers": rows}))
    else:
        for row in rows:
            print(f"{row['name']:<18} {row['kind']:<19} {row['origin']}")
    return 0


def _lean_checks() -> dict:
    from ..prover_loop import _resolve_lean_dir

    root = Path(_resolve_lean_dir()).resolve()
    version = root / "lean-toolchain"
    try:
        toolchain = version.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        toolchain = None
    return {
        "project": str(root),
        "lakefile": any((root / name).is_file() for name in ("lakefile.lean", "lakefile.toml")),
        "lean": shutil.which("lean"),
        "lake": shutil.which("lake"),
        "toolchain": toolchain,
        "mathlib": (root / ".lake/packages/mathlib/.lake/build/lib/lean/Mathlib.olean").is_file(),
        "writable": os.access(root, os.W_OK),
        "sandbox": shutil.which("bwrap") or shutil.which("landrun"),
    }


def _failure(error: str) -> str:
    """Expose failure categories only. Gateways can echo credentials in errors."""
    message = error.lower()
    for reason, patterns in (
        ("authentication failed", ("401", "403", "api key", "unauthorized", "authentication")),
        ("timeout", ("timeout", "timed out")),
        ("rate limited", ("429", "rate limit")),
        ("connection failed", ("connection", "unreachable", "refused")),
        ("blocked", ("offline", "disabled")),
    ):
        if any(pattern in message for pattern in patterns):
            return reason
    return "failed"


async def _stream_probe(config: ProviderConfig, model: str, tools: bool) -> str:
    from ..messages import UserMessage
    from ..providers import make_provider

    provider = make_provider(config)
    probe = SimpleNamespace(name="probe", description="Test tool. No side effects.",
                            parameters={"type": "object", "properties": {}})
    prompt = "Call the probe tool once with no arguments." if tools else "Reply with OK."
    # Never execute a model's tool requests.
    async for event in provider.stream_response(
            model=model, system="Test the API.", messages=[UserMessage(content=prompt)],
            tools=[probe] if tools else []):
        if event.type == "error":
            return _failure(event.error.error_message or "")
        if event.type == "done":
            if tools:
                return "ok" if any(t.name == "probe" and t.arguments == {}
                                   for t in event.message.tool_calls) else "no tool call"
            if not getattr(provider, "streamed", True):
                return "buffered JSON"
            return "ok" if event.message.text.strip() else "empty response"
    return "incomplete"


def live_probe(config: ProviderConfig, model: str, *, stop=lambda: False) -> dict:
    """Send explicit sample probes, checking for cancellation between requests."""
    result = dict.fromkeys(("discovery", "completion", "streaming", "tools"), "not tested")
    if stop():
        return result
    if problem := llm.missing_key(model):
        result["completion"] = _failure(problem)
        return result
    ids = llm.available_models(timeout=10, model_name=model)
    result["discovery"] = "ok" if ids else "unavailable"
    result["listed"] = model in ids if ids else None
    if stop():
        return result
    reply = llm.chat("Test the API.", [{"role": "user", "content": "Reply with OK."}],
                     model_name=model, retries=0, timeout=30)
    if reply.content.startswith("[LLM error"):
        result["completion"] = _failure(reply.content)
        if result["completion"] != "failed":
            return result
    else:
        result["completion"] = "ok"
    for key in ("streaming", "tools"):
        if stop():
            break
        try:
            result[key] = asyncio.run(asyncio.wait_for(_stream_probe(config, model, key == "tools"), 30))
        except TimeoutError:
            result[key] = "timeout"
        except Exception as exc:  # noqa: BLE001 — optional capabilities are independent
            result[key] = _failure(str(exc))
    return result


def _repair_probe(model: str, project: Path) -> dict:
    """Check the diagnostic-to-repair path on one fixed input without running arbitrary output."""
    from .. import lean

    signature = "theorem prover_probe : (2 : Nat) + 1 = 3 := by"
    seed = "exact True.intro"
    tactics = ("rfl", "exact rfl", "decide", "simp", "trivial")
    report = {"status": "not tested", "seed_rejected": False, "verified": False}
    if lean.strict_sandbox():
        scratch = project / "tmp"
        if scratch.is_symlink():
            raise ValueError("unsafe scratch directory")
        scratch.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="prover_probe_", dir=project / "tmp" if lean.strict_sandbox() else project) as tmp:
        path = Path(tmp) / "Probe.lean"

        def check(tactic: str) -> tuple[bool, str]:
            path.write_text(f"import Init\n{signature}\n  {tactic}\n", encoding="utf-8")
            return lean.check_file(path, project, timeout=45)

        accepted, output = check(seed)
        # Distinguish a genuine compiler rejection from a missing toolchain,
        # setup failure or timeout. Never forward raw diagnostics or paths.
        if accepted or not any(
            d.severity == "error" and d.line == 3 and Path(d.file).name == path.name
            and "type mismatch" in d.message.lower() for d in lean.parse_diagnostics(output)
        ):
            return {**report, "status": "seed check failed"}
        report["seed_rejected"] = True
        prompt = (f"{signature}\n  {seed}\nLean reports a type mismatch. The proof has type True "
                  "but should prove 2 + 1 = 3. Repair the proof. Return only one of these tactics "
                  f"with no explanation or additional commands: {', '.join(tactics)}.")
        reply = llm.chat("Repair a Lean 4 proof.", [{"role": "user", "content": prompt}],
                         model_name=model, temperature=0, retries=0, timeout=45)
        report.update(llm.response_cost(reply, model), tokens=reply.total_tokens)
        if reply.content.startswith("[LLM error"):
            return {**report, "status": _failure(reply.content)}
        tactic = " ".join(llm.extract_lean_code(reply.content).split()).removeprefix("by ")
        if tactic not in tactics:
            return {**report, "status": "unexpected tactic"}
        verified, _ = check(tactic)
        return {**report, "status": "ok" if verified else "repair failed",
                "tactic": tactic, "verified": verified}


def _doctor(args: argparse.Namespace) -> int:
    if args.repair and not args.live:
        raise ValueError("--repair requires --live, which can incur model charges")
    if args.require and not args.live:
        raise ValueError("--require needs --live")
    if args.route and (args.provider or args.model):
        raise ValueError("use either --route pairs or --provider and --model")
    routes = args.route or [(args.provider, args.model or llm.model())]
    if args.route:
        from ..provider_config import require_provider

        if len(routes) > 32 or len(set(map(tuple, routes))) != len(routes):
            raise ValueError("provide up to 32 unique --route pairs")
        # Validate the entire list before the first potentially billable probe.
        for provider, model in routes:
            if not provider.strip() or not model.strip():
                raise ValueError("expected provider and model IDs")
            require_provider(provider)
    lean = _lean_checks()
    reports = [_diagnose(args, provider, model, lean) for provider, model in routes]
    ok = all(r["ok"] for r in reports)
    if args.json:
        print(json.dumps({"ok": ok, "routes": reports} if args.route else reports[0]))
    else:
        for report in reports:
            config = report["provider"]
            print(f"Provider  {config['name']} ({config['kind']})  {config['origin']}")
            print(f"Model     {report['model']}")
            for key, value in lean.items():
                print(f"{key:<12} {value if value is not None else 'unavailable'}")
            for fix in report["fixes"]:
                print(fix)
            if args.live:
                for key, value in report["live"].items():
                    print(f"{key:<12} {value if value is not None else 'unknown'}")
            else:
                print("No requests sent. Use --live to test the endpoint.")
    return int(not ok)


def _diagnose(args, provider, model, lean):
    with models.provider_scope(provider) if provider else nullcontext():
        config = llm.provider_for_run(model)
        fixes = []
        if not lean["lakefile"]:
            fixes.append("Run prover init or set PROVER_LEAN_DIR to the Lean project containing the Lake file.")
        if not lean["lean"] or not lean["lake"]:
            fixes.append("Install Lean and Lake with elan and check PATH.")
        if not lean["writable"]:
            fixes.append("Choose a writable workspace for scratch files.")
        # A repair probe imports only Init and can run in a standard-library project.
        if not lean["mathlib"] and not args.repair:
            fixes.append("Install the project's Mathlib dependencies and obtain the build cache.")
        report = {"lean": lean, "provider": config.public_info(), "model": model,
                  "offline": offline(), "fixes": fixes, "live": live_probe(config, model) if args.live else None}
        if args.repair:
            repair = {"status": "not tested", "seed_rejected": False, "verified": False}
            if report["live"]["completion"] == "ok" and not fixes:
                try:
                    repair = _repair_probe(model, Path(lean["project"]))
                except OSError:
                    repair["status"] = "workspace unavailable"
            report["live"]["repair"] = repair
    required = ["completion", *(args.require or [])] if args.live else []
    failed = [name for name in required if report["live"][name] != "ok"]
    if args.repair and not report["live"]["repair"]["verified"]:
        failed.append("repair")
    return {**report, "ok": not fixes and not failed, "failed": failed}

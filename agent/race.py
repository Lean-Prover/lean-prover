"""Several models on the same theorem at once: the first proof wins.

Models fail on different problems, so two of them solve more than one with
twice the steps. Lean's automation runs once, before any model is asked.
"""

from __future__ import annotations

import queue
import threading
from collections.abc import Callable
from dataclasses import replace

from .prover_loop import Result

GRACE_SECONDS = 5            # for the others to notice that the race is over


def race(prove: Callable[..., Result], statement: str, models: list[str], *,
         on_event: Callable[[dict], None] | None = None, should_stop: Callable[[], bool] | None = None,
         verbose: bool = True, problem_id: str | None = None, **options) -> Result:
    """Run ``prove`` once per model and return the first proof, or the attempt
    that came closest. All results are in ``Result.attempts``."""
    from . import events

    def opening(record: dict) -> None:
        """Everything but the result, when automation alone found nothing."""
        if record["event"] == "result" and not (record["proved"] or record["stopped"] or
                                                record.get("error") or record.get("refutation")):
            return
        if on_event:
            on_event(record)
        if verbose and (line := events.format(record)):
            print(line, flush=True)

    automation = prove(statement, **{**options, "max_steps": 0, "record_session": False}, verbose=False,
                       on_event=opening, should_stop=should_stop, problem_id=problem_id)
    if automation.proved or automation.refutation or automation.error or automation.stopped:
        return automation

    over = threading.Event()
    lock = threading.Lock()

    def tell(model: str) -> Callable[[dict], None]:
        def handle(record: dict) -> None:
            with lock:
                if on_event:
                    on_event({**record, "model": model})
                line = events.format(record) if verbose and not over.is_set() else None
                if line:
                    print(f"[{model}] {line.strip()}", flush=True)
        return handle

    def work(number: int, model: str) -> None:
        try:
            done.put(prove(
                statement, **options, model_name=model, skip_hammers=True, verbose=False, on_event=tell(model),
                should_stop=lambda: over.is_set() or bool(should_stop and should_stop()),
                problem_id=f"{problem_id}__{number}" if problem_id else None))
        except Exception as exc:  # noqa: BLE001 — reported below when no model gets anywhere
            done.put(exc)

    # Daemon threads: a slow model must not keep the program open once another has won.
    done: queue.Queue[Result | Exception] = queue.Queue()
    for number, model in enumerate(models, 1):
        threading.Thread(target=work, args=(number, model), daemon=True, name=f"race-{model}").start()
    results: list[Result] = []
    errors: list[Exception] = []
    try:
        for _ in models:
            try:
                got = done.get(timeout=GRACE_SECONDS if over.is_set() else None)
            except queue.Empty:
                break
            (errors if isinstance(got, Exception) else results).append(got)
            if isinstance(got, Result) and got.proved:
                over.set()
    finally:
        over.set()
    if not results:
        raise errors[0]
    best = next((r for r in results if r.proved), None) or min(results, key=_distance)
    return replace(
        best, attempts=results, seconds=automation.seconds + max(r.seconds for r in results),
        **{name: sum(getattr(r, name) for r in results) for name in (
            "total_prompt_tokens", "total_completion_tokens", "total_tokens", "estimated_cost_usd")})


def _distance(r: Result) -> tuple[bool, int, int]:
    """How far a failed run was from a proof."""
    return not r.best_attempt, r.open_goals.count("⊢"), -r.steps

"""TUI proof-run handlers (extracted from the former ``agent/tui.py`` monolith).

``ProverRunMixin`` carries the proof-run orchestration, live event rendering,
proof-diff, terminal-title / clipboard / selection plumbing that the dashboard
app needs. It is mixed into ``ProverApp`` (``agent.tui.app``) so the app class
stays focused on composition, bindings, and command dispatch while this module
owns the "proving" behaviour.

All widget access goes through ``call_from_thread`` (these methods run on
``thread=True`` Textual workers); the parallel pool is a bounded
``ThreadPoolExecutor`` running inside a single Textual worker.
"""

from __future__ import annotations

import asyncio
import os
import re
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace

from rich.markup import escape
from textual import events, on, work
from textual.widgets import RichLog

from agent import session as sess
from agent.loop import prove
from agent.tui.screens import ProofDiffScreen, ReplayScreen
from agent.tui_render import ProblemRow, render_event

# `theorem name (x : T) : ...` or `example : ...`, with optional attributes and
# modifiers, anywhere at the start of a line. A sentence such as "theorem about
# primes: ..." does not match: after the name comes a binder or the colon.
_LEAN_STATEMENT = re.compile(
    r"^\s*(?:@\[[^\]]*\]\s*)?(?:(?:private|protected|noncomputable|nonrec)\s+)*"
    r"(?:(?:theorem|lemma)\s+[^\s:({\[⦃]+|example)\s*[:({\[⦃]",
    re.MULTILINE,
)


def is_lean_statement(text: str) -> bool:
    """Whether text declares a theorem, lemma or example that can be proved."""
    return _LEAN_STATEMENT.search(text) is not None


class ProverRunMixin:
    """Proof-run + live-rendering methods for the TUI dashboard app."""

    # ---------------------------------------------------------------- proving

    def _start_run(self, problems: list[dict]) -> None:
        self._stop_flag = False
        self._run_active = True
        self._sync_text_selection_state()
        self._refresh_status()
        self._sync_terminal_title()
        self._run_problems(problems, self.n_workers)

    @work(group="prove")
    async def _run_problems(self, problems: list[dict], workers: int) -> None:
        """Run problems bounded to at most ``workers`` concurrent OS threads."""
        sem = asyncio.Semaphore(max(1, workers))

        async def _run_one(problem: dict) -> None:
            async with sem:
                if self._stop_flag:
                    return
                worker = self._pool_prove(problem)
                await worker.wait()

        await asyncio.gather(*(_run_one(problem) for problem in problems))
        if self._stop_flag:
            self._mark_pending_skipped(problems)
        self._run_done()

    @work(thread=True, group="prove", exit_on_error=False)
    def _pool_prove(self, problem: dict) -> None:
        """Run one problem on a Textual thread worker."""
        if self._stop_flag:
            return
        try:
            self._prove_one(problem)
        except Exception as exc:  # noqa: BLE001 — a single failure must not kill the TUI
            pid = str(problem.get("id", "?"))
            self.call_from_thread(
                self._log, f"[red]prove {escape(pid)} failed: {escape(str(exc))}[/red]"
            )
            self.call_from_thread(
                self._finish_row,
                pid,
                "failed",
                SimpleNamespace(proved=False, proof=""),
            )

    def _mark_pending_skipped(self, problems: list[dict]) -> None:
        """Mark rows that were still pending when a run stopped as skipped."""
        for problem in problems:
            row = self._row_by_id(problem["id"])
            if row is not None and row.status == "pending":
                row.set_status("stopped")
                self.outcomes[problem["id"]] = "stopped"
        self._refresh_status()

    def _prove_one(self, problem: dict) -> None:
        """Prove a single problem (called from a worker thread)."""
        if self._stop_flag:
            return
        pid = problem["id"]
        self.call_from_thread(self._set_row_status, pid, "running")
        result = prove(
            problem["statement"],
            max_steps=self.proof_steps,
            verbose=False,
            problem_id=pid,
            goal_feedback=True,
            on_event=lambda ev, p=pid: self._probe_event(p, ev),
            should_stop=lambda: self._stop_flag,
        )
        status = "proved" if result.proved else ("stopped" if result.stopped else "failed")
        self.call_from_thread(self._finish_row, pid, status, result)

    def _probe_event(self, problem_id: str, ev: dict) -> None:
        """Forward a prove() event to the UI thread."""
        self.call_from_thread(self._render_event, problem_id, ev)
        # Show diff panel on file write events (full-file mode)
        if ev.get("event") == "llm_response" and ev.get("accepted"):
            body = ev.get("body")
            if body and ("\ntheorem" in body or "\nlemma" in body):
                self.call_from_thread(self._show_proof_diff, problem_id, body)

    def _render_event(self, problem_id: str, ev: dict) -> None:
        """Render a prove() event record into the main panels."""
        tag = f"{problem_id[:16]}: " if self.n_workers > 1 else ""
        render_event(ev, problem_id,
                     self.query_one("#log", RichLog),
                     self.query_one("#goals", RichLog),
                     self.query_one("#errors", RichLog),
                     self.query_one("#proof", RichLog),
                     tag=tag)
        # Track live token usage for cost meter
        if ev.get("event") == "llm_response":
            tokens = ev.get("tokens", 0)
            if isinstance(tokens, (int, float)):
                self._live_tokens += int(tokens)
        elif ev.get("event") == "result":
            cost = ev.get("cost_usd", ev.get("cost", 0.0))
            if isinstance(cost, (int, float)):
                self._live_cost += float(cost)
        # Auto-compact warning: check context window usage
        elif ev.get("event") == "compaction":
            dropped = ev.get("dropped", 0)
            self._log(f"[dim]auto-compacted: dropped {dropped} turns[/dim]")
            if problem_id not in self._compact_warning_shown:
                self._compact_warning_shown.add(problem_id)
                self.notify(
                    f"Session {problem_id} auto-compacted "
                    f"(dropped {dropped} turns to stay within context window)",
                    severity="warning",
                )
        self._refresh_status()

    # ---------------------------------------------------------------- rows/status

    def _row_by_id(self, problem_id: str) -> ProblemRow | None:
        for row in self.query(ProblemRow):
            if row.problem["id"] == problem_id:
                return row
        return None

    def _set_row_status(self, problem_id: str, status: str) -> None:
        row = self._row_by_id(problem_id)
        if row:
            row.set_status(status)

    def _finish_row(self, problem_id: str, status: str, result) -> None:
        if self.outcomes.get(problem_id) != "proved":  # a proof stays a proof
            self.outcomes[problem_id] = status
        self._set_row_status(problem_id, self.outcomes[problem_id])
        proof = result.proof if result.proved else ""
        self._last_proof = proof or self._last_proof
        if proof and self.n_workers <= 1:
            panel = self.query_one("#proof", RichLog)
            panel.clear()
            panel.write(escape(proof))
        self._refresh_status()

    def _finish_custom_row(self, problem_id: str, status: str, result) -> None:
        """Finish handler for runs not backed by a ProblemRow (branch/custom)."""
        self.outcomes[problem_id] = status
        proof = result.proof if result.proved else ""
        self._last_proof = proof or self._last_proof
        if proof:
            panel = self.query_one("#proof", RichLog)
            panel.clear()
            panel.write(escape(proof))
        self._run_active = False
        self._sync_text_selection_state()
        self._refresh_status()
        self._sync_terminal_title()
        if self.tui_settings.terminal_bell:
            self.bell()
        self._terminal_notification.notify_turn_finished()
        self._drain_queued_prompts()

    def _run_done(self) -> None:
        self._run_active = False
        self._sync_text_selection_state()
        self._refresh_status()
        self._sync_terminal_title()
        self._log(f"[bold]run finished[/bold] — proved {self.counts['proved']} so far")
        if self.tui_settings.terminal_bell:
            self.bell()
        self._terminal_notification.notify_turn_finished()
        self._drain_queued_prompts()

    def _drain_queued_prompts(self) -> None:
        """Prove prompts queued while a run was active (tau's queued follow-ups).

        Starts exactly one: when it finishes, _run_done re-enters here, so
        queued prompts prove sequentially instead of racing on the shared
        #proof/#goals panels.
        """
        if not self._queued_prompts:
            return
        text = self._queued_prompts.pop(0)
        self._log(f"[dim]applying queued:[/dim] {escape(text[:60])}")
        self._prove_statement(text)

    def _prove_statement(self, statement: str) -> None:
        """Prove an inline theorem from /prove <statement>."""
        m = re.search(r"\b(?:theorem|lemma|example)\s+(\w+)", statement)
        base = m.group(1) if m else "custom"
        self._custom_seq += 1
        problem = {
            "id": f"{base}-{self._custom_seq}",
            "statement": statement,
            "difficulty": "custom",
        }
        self._log(f"\n[bold magenta]custom: {escape(problem['id'])}[/bold magenta]")
        self._start_run([problem])

    def _replay_by_id(self, session_id: str) -> None:
        for sp in sess.list_sessions():
            if sp.stem == session_id:
                self.push_screen(ReplayScreen(sp))
                return

    def _branch_run(self, session_id: str, branch_at: int | None) -> None:
        """Re-run a recorded session's theorem, seeded from its history
        (tau: branch_to_entry repoints the leaf; here prove(resume_from=...))."""
        from agent.session_manager import SessionManager

        if self._run_active:
            self.notify("Already running — press s to stop first.", severity="warning")
            return
        rec = SessionManager().get(session_id)
        if rec is None:
            self.notify(f"Session not found: {session_id}", severity="error")
            return
        records = sess.read_session(Path(rec.path))
        start = next((r for r in records if r.get("event") == "start"), {})
        statement = start.get("statement")
        if not statement:
            self.notify("Session has no recorded statement.", severity="error")
            return
        pid = start.get("problem_id") or "branch"

        self._stop_flag = False
        self._run_active = True
        self._sync_text_selection_state()
        self._refresh_status()
        self._log(f"\n[bold]── branch {escape(session_id)}"
                  f"{' @ turn ' + str(branch_at) if branch_at is not None else ''}[/bold]")
        self._branch_worker(session_id, branch_at, statement, pid, records)

    @work(thread=True, group="prove", exit_on_error=False)
    def _branch_worker(
        self, session_id: str, branch_at: int | None, statement: str, pid: str, records: list
    ) -> None:
        """Prove a resumed/branched session on a Textual thread worker."""
        status = "failed"
        result = SimpleNamespace(proved=False, stopped=False, proof="")
        try:
            summary = None
            if self.proof_steps and branch_at is not None and os.environ.get("PROVER_BRANCH_SUMMARY", "1") != "0":
                from agent.branch_summary import summarize_branch_with_model

                summary = summarize_branch_with_model(records)
                if summary:
                    self.call_from_thread(
                        self._log, "[dim]branch summary generated[/dim]")
                else:
                    self.call_from_thread(
                        self._log,
                        "[dim]branch summary unavailable — continuing with "
                        "recorded history only[/dim]")
            result = prove(
                statement, max_steps=self.proof_steps, verbose=False,
                problem_id=pid, goal_feedback=True,
                on_event=lambda ev: self._probe_event(pid, ev),
                should_stop=lambda: self._stop_flag,
                resume_from=session_id, branch_at=branch_at,
                branch_summary=summary,
            )
            status = ("proved" if result.proved
                      else "stopped" if result.stopped else "failed")
        except Exception as exc:  # noqa: BLE001 — never leave _run_active stuck True
            self.call_from_thread(
                self._log, f"[red]branch {escape(session_id)} failed: {escape(str(exc))}[/red]"
            )
        finally:
            self.call_from_thread(self._finish_custom_row, pid, status, result)

    # ---------------------------------------------------------------- diff

    def _show_proof_diff(self, problem_id: str, body: str) -> None:
        """Show what changed when full-file mode answers with a new proof file.

        It compares recorded answers and never looks for the Lean file: a second
        run of the same problem writes to a file of its own, and that name is
        only known once the run ends (Result.lean_file).

        Only one diff modal is shown at a time: accepted llm_responses can
        arrive mid-run across problems, and stacking a modal per response
        would bury the live run behind a pile of diffs.
        """
        try:
            if any(isinstance(s, ProofDiffScreen) for s in self.screen_stack):
                return
            old = self._get_last_proof_body(problem_id) or ""
            if old == body and (recorded := self._proof_bodies(problem_id)):
                # This answer is on record already: compare with the one before it.
                old = next((earlier for earlier in recorded if earlier != body), "")
            diff = self._compute_diff(old, body)
            if diff:
                self.push_screen(ProofDiffScreen(problem_id, diff))
                self._log(f"[dim]diff for {escape(problem_id)}: {len(diff.splitlines())} lines[/dim]")
        except Exception as exc:  # noqa: BLE001 — diff is best-effort
            self._log(f"[dim]diff failed: {escape(str(exc))}[/dim]")

    def _proof_bodies(self, problem_id: str) -> list[str]:
        """Recorded proofs of a problem, newest first, over all its sessions.

        Session files are named after the time they started, so the problem is
        found through the id recorded in them.
        """
        from agent.session_manager import SessionManager

        bodies: list[str] = []
        try:
            for record in SessionManager().list_sessions():
                if record.problem_id != problem_id:
                    continue
                for event in reversed(sess.read_session(Path(record.path))):
                    kind = event.get("event")
                    if kind == "llm_response" and event.get("body"):
                        bodies.append(str(event["body"]))
                    elif kind == "hammer" and event.get("ok") and event.get("tactic"):
                        bodies.append(str(event["tactic"]))
        except Exception as exc:  # noqa: BLE001 — earlier proofs are extra information
            self._log(f"[dim]failed to read earlier proofs: {escape(str(exc))}[/dim]")
        return bodies

    def _get_last_proof_body(self, problem_id: str) -> str | None:
        """The last proof recorded for a problem."""
        return next(iter(self._proof_bodies(problem_id)), None)

    @staticmethod
    def _compute_diff(old: str, new: str) -> str:
        """Compute a simple unified diff between two strings."""
        import difflib

        old_lines = old.splitlines(keepends=True)
        new_lines = new.splitlines(keepends=True)
        return "".join(difflib.unified_diff(old_lines, new_lines,
                                            fromfile="old", tofile="new", n=3))

    # ---------------------------------------------------------------- clipboard

    def _sync_terminal_title(self) -> None:
        """Reflect run state in the terminal tab title (tau parity)."""
        if not self.tui_settings.window_title_updates:
            return
        title = f"{len(self.problems)} problems · proved {self.counts['proved']}"
        self._terminal_title.update(title, running=self._run_active)

    def _sync_text_selection_state(self) -> None:
        """Follow the run state: text selection is off while the transcript is
        mutating (tau parity), and the footer offers "Stop" only then."""
        type(self).ALLOW_SELECT = not self._run_active
        if self.screen_stack:
            self.refresh_bindings()
        if self._run_active and self.screen_stack:
            with suppress(Exception):
                self.screen.clear_selection()

    def copy_to_clipboard(self, text: str) -> None:
        """Copy text using pyperclip when available, then Textual's fallback (tau parity)."""
        if self._supports_pyperclip is None:
            try:
                import pyperclip  # type: ignore[import-untyped]
            except ImportError:
                self._supports_pyperclip = False
            else:
                if pyperclip is not None:
                    self._supports_pyperclip = True
        if self._supports_pyperclip:
            import pyperclip  # type: ignore[import-untyped]

            with suppress(Exception):
                pyperclip.copy(text)
        super().copy_to_clipboard(text)

    @on(events.TextSelected)
    async def on_text_selected(self) -> None:
        """Optionally copy selected text automatically (tau parity)."""
        active_screen = self.screen
        if not (
            self.tui_settings.auto_copy_selection
            or getattr(active_screen, "auto_copy_selection", False)
        ):
            return
        selection = active_screen.get_selected_text()
        if selection:
            self.copy_to_clipboard(selection)
            self.notify("Copied selection to clipboard.")

"""View changing worker results and approve changes only after a fresh Lean review."""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import ClassVar

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.screen import ModalScreen
from textual.widgets import Button, OptionList, Static
from textual.widgets.option_list import Option

from .. import queue_review
from .screens import ConfirmScreen, MessageScreen, dialog, mark_row


def prioritize(tasks):
    count = Counter(dep for task in tasks for dep in task.get("depends_on", []))
    order = {"error": 0, "unresolved": 0, "running": 1, "ready": 1, "blocked": 3, "verified": 4}
    rows = sorted(tasks, key=lambda t: (order.get(str(t.get("status")), 2), -count[t["id"]], t["id"]))
    return [(row, count[row["id"]]) for row in rows]


def detail(task):
    """Display saved evidence as data. Only the separate review action executes Lean."""
    fields = ("path", "statement", "passage", "hint", "status", "error", "open_goals", "proof",
              "counterexample", "depends_on", "model", "tokens", "cost_usd", "pricing_status", "previous")
    lines = ["Saved result · use Review to verify current sources"]
    if task.get("stale"):
        lines.append("Input changed since the previous run")
    for key in fields:
        value = task.get(key)
        if value is not None and value != []:
            label = key.replace("_", " ").capitalize()
            lines.append(f"{label}  {value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)}")
    for key, fields in (("candidate", ("gaps", "diff")), ("check", ("theorems", "axioms", "findings", "replayed"))):
        block = task.get(key)
        if isinstance(block, dict):
            for field in fields:
                if field in block:
                    val = block[field]
                    lines.extend(["", field.capitalize(), val if isinstance(val, str) else json.dumps(val, indent=2, ensure_ascii=False)])
    return "\n".join(lines)


class ProjectScreen(ModalScreen[None]):
    CSS_PATH: ClassVar[str] = "screens.tcss"
    BINDINGS: ClassVar[list[Binding]] = [
        Binding("r", "review", "Review"),
        Binding("d", "dependents", "Include dependents"),
        Binding("q,escape", "dismiss(None)", "Close"),
    ]

    def __init__(self, path: Path):
        super().__init__()
        self.path = path
        self.rows = []
        self.stamp = None
        self.checking = False
        self.data = None

    def compose(self) -> ComposeResult:
        yield dialog("project-queue", "Project queue", Static("", markup=False, id="project-summary"),
                     OptionList(id="project-tasks", classes="dialog-body"),
                     hint="Enter inspect · r check batch · d include dependents · q close",
                     buttons=(Button("Review", id="project-review"), Button("Close", id="close")), size="-tall")

    def on_mount(self):
        self.reload_queue()
        self.set_interval(1, self.reload_queue)
        self.query_one(OptionList).focus()

    def reload_queue(self):
        if self.checking:
            return
        options = self.query_one(OptionList)
        summary = self.query_one("#project-summary", Static)
        try:
            stat = self.path.stat()
            stamp = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
            if stamp == self.stamp:
                return
            data = queue_review.load(self.path)
        except (ValueError, OSError, RecursionError) as exc:
            self.stamp = self.data = None
            self.rows = []
            options.clear_options()
            summary.update(str(exc))
            return
        self.stamp, self.data = stamp, data
        selected = self.rows[options.highlighted][0]["id"] if options.highlighted is not None else None
        self.rows = prioritize(data["tasks"])
        statuses = Counter(str(t.get("status", "unknown")) for t, _ in self.rows)
        summary.update("    ".join(f"{num} {state}" for state, num in statuses.items()))
        options.clear_options()
        index = 0
        for i, (task, count) in enumerate(self.rows):
            status = str(task.get("status", "?"))
            label = Text(f"{status:<12}  {task['id']}")
            if count:
                label.append(f"    {count} dependent", style="dim")
            if task.get("stale"):
                label.append("    revised", style="yellow")
            options.add_option(Option(label))
            if selected == task["id"]:
                index = i
        mark_row(options, index)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected):
        if event.option_index < len(self.rows):
            row = self.rows[event.option_index][0]
            self.app.push_screen(MessageScreen(row["id"], detail(row)))

    def on_button_pressed(self, event: Button.Pressed):
        if event.button.id == "project-review":
            self.action_review()
        else:
            self.dismiss(None)

    def action_dependents(self):
        self.action_review(dependents=True)

    def action_review(self, *, dependents=False):
        if not self.data or self.checking:
            return
        if any(t.get("status") == "running" for t in self.data["tasks"]):
            self.notify("Wait for active workers to finish before review")
            return
        self.checking = True
        self.query_one("#project-summary", Static).update("Rebuilding the batch with Lean…")
        self._check(self.data, dependents)

    @work(thread=True, exit_on_error=False)
    def _check(self, data, dependents):
        def update(message):
            if self.is_mounted and self.checking:
                self.query_one("#project-summary", Static).update(message)

        try:
            batch = queue_review.verify(data, dependents=dependents, stop=lambda: not self.is_mounted,
                                        progress=lambda msg: self.app.call_from_thread(update, msg))
        except (OSError, ValueError, RuntimeError) as exc:
            self.app.call_from_thread(self._show, data, None, str(exc))
            return
        self.app.call_from_thread(self._show, data, batch, "")

    def _show(self, data, batch, error):
        self.checking = False
        if not self.is_mounted or self.app.screen is not self:
            return
        self.stamp = None
        self.reload_queue()
        if self.data != data:
            error = "Checkpoint changed during review. Check the new queue before applying."
        if error:
            self.app.push_screen(MessageScreen("Review failed", error))
            return

        def approve(yes):
            if yes:
                try:
                    queue_review.ensure_current(self.path, data)
                    batch.apply()
                except (ValueError, OSError) as exc:
                    self.app.push_screen(MessageScreen("Apply failed", str(exc)))
                    return
                self.notify("Applied checked changes")
                self.dismiss(None)

        def confirm(_):
            try:
                queue_review.ensure_current(self.path, data)
            except (ValueError, OSError) as exc:
                self.app.push_screen(MessageScreen("Review expired", str(exc)))
                return
            changed = sum(entry.changed for entry in batch.entries)
            self.app.push_screen(ConfirmScreen(f"Apply changes to {changed} file(s)?", str(self.path)), approve)

        self.app.push_screen(MessageScreen("Lean checked the batch", queue_review.render(batch.result)), confirm)

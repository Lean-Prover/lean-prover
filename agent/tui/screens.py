"""TUI modal screens (extracted from the former ``agent/tui.py`` monolith).

One screen class per modal, plus ``build_session_label``. These are pushed via
``app.push_screen`` from ``ProverApp`` (see ``agent.tui.app``). Each one builds
its box with ``dialog()``; ``screens.tcss`` makes that box fit any terminal.

``REPO`` / ``MAX_WORKERS`` are read through the ``agent.tui`` package namespace
at call time so tests that ``monkeypatch.setattr("agent.tui.REPO", ...)`` keep
working after the split.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import ClassVar

from rich.markup import escape
from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import (
    Button,
    Checkbox,
    DataTable,
    Input,
    OptionList,
    RichLog,
    Select,
    Static,
    TabbedContent,
    TabPane,
    TextArea,
)
from textual.widgets.option_list import Option

import agent.tui as _tui
from agent import session as sess
from agent.models import ModelProfile
from agent.session_manager import SessionManager
from agent.session_stats import calculate_session_stats
from agent.tui_render import SelectableRichLog, _shorten, render_event
from agent.tui_settings import TuiSettings

# Terminals often send plain enter for ctrl+enter, so editors take ctrl+s too.
SUBMIT_KEYS = "ctrl+s,ctrl+enter"


def dialog(box_id: str, title: str, *content: Widget, detail: str = "", hint: str = "",
           buttons: Sequence[Button] = (), size: str = "") -> Vertical:
    """The box of every dialog: title, content, then hint and buttons.

    `size` is "" (as tall as its content), "-small", "-tall" or "-full".
    """
    heading = Text(title, style="bold")
    if detail:
        heading = Text.assemble(heading, "\n", (detail, "dim"))
    foot: list[Widget] = [Static(hint, classes="dialog-hint", markup=False)] if hint else []
    if buttons:
        for button in buttons:
            button.compact = True
        foot.append(Horizontal(*buttons, classes="dialog-buttons"))
    return Vertical(
        Static(heading, classes="dialog-title"),
        *content,
        Vertical(*foot, classes="dialog-foot"),
        id=box_id, classes=f"dialog {size}".rstrip(),
    )


def mark_row(options: OptionList, index: int | None) -> None:
    """Mark a row after (re)filling a list, so the letter keys have a visible target."""
    if options.option_count:
        options.highlighted = min(index or 0, options.option_count - 1)


def field(label: str, control: Widget) -> Horizontal:
    """A labelled control on one line."""
    return Horizontal(Static(label, markup=False), control, classes="field")


def _tiers(entry: dict) -> dict:
    tiers = entry.get("tiers")
    return tiers if isinstance(tiers, dict) else {}


def _tier_score(tier: object) -> str:
    """`proved/total` of one tier; entries of an interrupted run can lack either."""
    if not isinstance(tier, dict):
        return "—"
    return f"{tier.get('proved', 0)}/{tier.get('total', '?')}"


def _standing(entry: dict) -> tuple[float, float]:
    """(share solved, problems solved): runs of different sizes compare by share."""
    solved, total = entry.get("score"), entry.get("total")
    solved = solved if isinstance(solved, (int, float)) else 0
    known = isinstance(total, (int, float)) and total > 0
    return (solved / total if known else -1), solved


class LeaderboardScreen(ModalScreen[None]):
    """Recorded benchmark runs, best share of solved problems first."""

    TIERS: ClassVar[tuple[str, ...]] = ("trivial", "easy", "medium", "hard")

    CSS_PATH: ClassVar[str] = "screens.tcss"
    BINDINGS: ClassVar[list[Binding]] = [
        Binding("r", "refresh", "Refresh", show=False),
        Binding("q", "dismiss(None)", "Close"),
        Binding("escape", "dismiss(None)", "Close"),
    ]

    def compose(self) -> ComposeResult:
        yield dialog("board-box", "leaderboard",
                     DataTable(id="board-table", classes="dialog-body", cursor_type="row"),
                     hint="best share of solved problems first · r refresh · q close")

    def on_mount(self) -> None:
        self._load()

    def action_refresh(self) -> None:
        self._load()
        self.notify("Leaderboard refreshed.")

    def _load(self) -> None:
        table = self.query_one(DataTable)
        table.clear(columns=True)
        board_file = _tui.REPO / "leaderboard.json"
        try:
            board = json.loads(board_file.read_text()) if board_file.exists() else []
        except (ValueError, OSError) as exc:
            table.add_column("problem")
            table.add_row(escape(f"unreadable leaderboard.json: {exc}"))
            return
        entries = [e for e in board if isinstance(e, dict)] if isinstance(board, list) else []
        if not entries:
            table.add_column("no results yet")
            table.add_row("run `prover leaderboard --run` to record one")
            return
        found = {str(tier) for entry in entries for tier in _tiers(entry)}
        tiers = [t for t in self.TIERS if t in found] + sorted(found - {*self.TIERS})
        wide = self.app.size.width >= 100
        table.add_columns("#", "name", "share", *tiers, *(("solved", "date") if wide else ()))
        for rank, entry in enumerate(sorted(entries, key=_standing, reverse=True), 1):
            share, solved = _standing(entry)
            score = f"{solved:g}/{entry.get('total', '?')}"
            row = [
                str(rank),
                escape(_shorten(str(entry.get("name") or "?"), 22)),
                f"{share:.0%}" if share >= 0 else score,
                *(_tier_score(_tiers(entry).get(tier)) for tier in tiers),
            ]
            if wide:
                row += [score, escape(str(entry.get("date") or ""))]
            table.add_row(*row)


class LocalConfigureScreen(ModalScreen[tuple[str, str | None] | None]):
    """Prompt for a llama.cpp endpoint (+ optional model) to persist."""

    CSS_PATH: ClassVar[str] = "screens.tcss"
    BINDINGS: ClassVar[list[Binding]] = [
        Binding("escape", "cancel", "Cancel"),
    ]

    def __init__(self, endpoint: str = "") -> None:
        super().__init__()
        self._endpoint = endpoint

    def compose(self) -> ComposeResult:
        yield dialog(
            "local-config-box", "configure llama.cpp",
            Vertical(
                field("endpoint", Input(value=self._endpoint, id="local-url",
                                        placeholder="http://127.0.0.1:8080")),
                field("model", Input(id="local-model", placeholder="optional")),
                classes="dialog-body",
            ),
            hint="enter save · esc cancel",
            buttons=(Button("Save", variant="primary", id="ok"), Button("Cancel", id="cancel")),
        )

    def _submit(self) -> None:
        url = self.query_one("#local-url", Input).value.strip()
        if not url:
            self.notify("An endpoint URL is required.", severity="warning")
            return
        model = self.query_one("#local-model", Input).value.strip() or None
        self.dismiss((url, model))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id in ("local-url", "local-model"):
            self._submit()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "ok":
            self._submit()
        else:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class LocalScreen(ModalScreen[None]):
    """llama.cpp local backend — status, discovered models, doctor (Tau /local)."""

    CSS_PATH: ClassVar[str] = "screens.tcss"
    BINDINGS: ClassVar[list[Binding]] = [
        Binding("c", "configure", "Configure", show=False),
        Binding("u", "use_model", "Use model", show=False),
        Binding("d", "doctor", "Doctor", show=False),
        Binding("r", "refresh", "Refresh", show=False),
        Binding("q", "dismiss(None)", "Close"),
        Binding("escape", "dismiss(None)", "Close"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._discovered_ids: list[str] = []

    def compose(self) -> ComposeResult:
        yield dialog(
            "local-box", "local llama.cpp",
            Static("", id="local-status"),
            DataTable(id="local-models", classes="dialog-body", cursor_type="row"),
            hint="u use model · c configure · d doctor · r refresh · q close",
            size="-tall",
        )

    def _backend(self):
        from ..local_backend import LlamaCppBackend

        return LlamaCppBackend()

    def on_mount(self) -> None:
        self._refresh()

    def action_refresh(self) -> None:
        self._refresh()
        self.notify("Local backend refreshed.")

    def _refresh(self) -> None:
        backend = self._backend()
        snap = backend.snapshot()
        self._discovered_ids = []
        self.query_one("#local-status", Static).update(
            f"endpoint: {escape(backend.effective_endpoint())}\n"
            f"configured model: {escape(str(snap.get('model') or '(none)'))}\n"
            "[dim]probing…[/dim]"
        )
        table = self.query_one("#local-models", DataTable)
        table.clear(columns=True)
        table.add_columns("model", "status")
        self._probe_worker(backend)

    @work(thread=True, exclusive=True, group="local-probe", exit_on_error=False)
    def _probe_worker(self, backend) -> None:
        snap = backend.snapshot()
        try:
            ids = backend.probe()
            error = None
        except Exception as exc:  # noqa: BLE001 — status is diagnostic
            ids = []
            error = str(exc)
        self.app.call_from_thread(self._apply_probe, backend.effective_endpoint(), snap, ids, error)

    def _apply_probe(self, endpoint: str, snap: dict, ids: list[str], error: str | None) -> None:
        if not self.is_mounted:
            return
        self.query_one("#local-status", Static).update(
            f"endpoint: {escape(endpoint)}\n"
            f"configured model: {escape(str(snap.get('model') or '(none)'))}"
        )
        table = self.query_one("#local-models", DataTable)
        table.clear(columns=True)
        table.add_columns("model", "status")
        if error is not None:
            self._discovered_ids = []
            table.add_row("(unreachable)", escape(error))
            return
        if not ids:
            self._discovered_ids = []
            table.add_row("(none discovered)", "")
            return
        self._discovered_ids = list(ids)
        for mid in ids:
            table.add_row(escape(mid), "available")

    def action_configure(self) -> None:
        backend = self._backend()
        self.app.push_screen(
            LocalConfigureScreen(backend.effective_endpoint()),
            self._configured,
        )

    def _configured(self, result: tuple[str, str | None] | None) -> None:
        if not result:
            return
        url, model = result
        try:
            self._backend().configure(endpoint=url, model=model)
        except ValueError as exc:
            self.notify(f"Invalid endpoint: {exc}", severity="error")
            return
        self._refresh()
        self.notify(f"Configured llama.cpp → {url}")

    def action_doctor(self) -> None:
        self.query_one("#local-status", Static).update("[dim]running doctor…[/dim]")
        self._doctor_worker(self._backend())

    @work(thread=True, exclusive=True, group="local-doctor", exit_on_error=False)
    def _doctor_worker(self, backend) -> None:
        report = backend.doctor()
        self.app.call_from_thread(self._apply_doctor, report)

    def _apply_doctor(self, report: dict) -> None:
        if not self.is_mounted:
            return
        lines = [
            f"endpoint: {escape(str(report['endpoint']))}",
            f"reachable: {'yes' if report['reachable'] else 'no'}",
        ]
        if report["models"]:
            lines.append(f"models: {escape(', '.join(report['models']))}")
        if report["streaming"]:
            lines.append("streaming: yes")
        if report["warning"]:
            lines.append(f"warning: {escape(str(report['warning']))}")
        self.query_one("#local-status", Static).update("\n".join(lines))

    def action_use_model(self) -> None:
        if not self._discovered_ids:
            self.notify("No models discovered — start llama.cpp and refresh.",
                        severity="warning")
            return
        table = self.query_one("#local-models", DataTable)
        cursor = table.cursor_coordinate
        if cursor is None or not (0 <= cursor.row < len(self._discovered_ids)):
            self.notify("Select a model row first.", severity="warning")
            return
        model = self._discovered_ids[cursor.row]
        backend = self._backend()
        from ..models import load_profiles, selection_warning
        from ..provider_config import models_disabled

        if self.app._run_active or models_disabled():
            self.notify("Switching models is disabled during a run or with --no-model.", severity="warning")
            return
        if warning := selection_warning(model, backend.id):
            self.notify(warning, severity="warning")
            return
        existing = [p for p in load_profiles() if p.name != model]
        existing.append(ModelProfile(
            name=model,
            provider=backend.id,
        ))
        if not save_models(self, active=model, profiles=existing):
            return
        backend.configure(model=model)
        self.app.lean_only = False
        if hasattr(self.app, "_refresh_model_cache"):
            self.app._refresh_model_cache()
        self._refresh()
        self.notify(f"Targeting local model {model}.")


def save_models(widget, active: str, profiles: list[ModelProfile] | None = None) -> bool:
    """Store the model profiles. When that fails, say so instead of claiming it worked."""
    from agent import models

    if models.save_store(active=active, profiles=profiles):
        return True
    widget.notify(f"{models.models_store_path()} could not be written: nothing was saved.", severity="error")
    return False


class ProofDiffScreen(ModalScreen[None]):
    """Interactive, navigable diff of the last proof file written for a problem.

    j/k scroll, space page, 0/G jump to top/bottom, q/escape close.
    """

    CSS_PATH: ClassVar[str] = "screens.tcss"

    BINDINGS: ClassVar[list[Binding]] = [
        Binding("q", "dismiss(None)", "Close"),
        Binding("escape", "dismiss(None)", "Close"),
        Binding("j", "scroll_down", "Down", show=False),
        Binding("k", "scroll_up", "Up", show=False),
        Binding("space", "page_down", "Page down", show=False),
        Binding("0", "top", "Top", show=False),
        Binding("G", "bottom", "Bottom", show=False),
    ]

    def __init__(self, problem_id: str, diff: str) -> None:
        super().__init__()
        self._problem_id = problem_id
        self._diff = diff

    def compose(self) -> ComposeResult:
        yield dialog(
            "diff-box", f"proof diff — {self._problem_id}",
            VerticalScroll(Static(Text.from_markup(self._diff_markup(self._diff))),
                           id="diff-body", classes="dialog-body"),
            hint="j k scroll · space next page · 0 G top, bottom · q close",
            size="-full",
        )

    @staticmethod
    def _diff_markup(diff: str) -> str:
        """Colorize a unified diff: +/- hunks, headers, and @@ positions."""
        lines = []
        for line in diff.splitlines():
            if line.startswith(("+++", "---")):
                lines.append(f"[bold cyan]{escape(line)}[/bold cyan]")
            elif line.startswith("@@"):
                lines.append(f"[cyan]{escape(line)}[/cyan]")
            elif line.startswith("+"):
                lines.append(f"[green]{escape(line)}[/green]")
            elif line.startswith("-"):
                lines.append(f"[red]{escape(line)}[/red]")
            else:
                lines.append(escape(line))
        return "\n".join(lines)

    def _body(self) -> VerticalScroll:
        return self.query_one("#diff-body", VerticalScroll)

    def action_scroll_down(self) -> None:
        self._body().scroll_down()

    def action_scroll_up(self) -> None:
        self._body().scroll_up()

    def action_page_down(self) -> None:
        self._body().scroll_page_down()

    def action_top(self) -> None:
        self._body().scroll_home()

    def action_bottom(self) -> None:
        self._body().scroll_end()


class MessageScreen(ModalScreen[None]):
    """Output modal for slash commands (tau's CommandOutputScreen analogue).

    Its content is the copy target regardless of the global auto-copy setting
    — same rule tau applies to the session modal.
    """

    CSS_PATH: ClassVar[str] = "screens.tcss"

    auto_copy_selection: bool = True

    BINDINGS: ClassVar[list[Binding]] = [
        Binding("c", "copy", "Copy"),
        Binding("q", "dismiss(None)", "Close"),
        Binding("escape", "dismiss(None)", "Close"),
    ]

    def __init__(self, title: str, body: str) -> None:
        super().__init__()
        self._title = title
        self._body = body

    def compose(self) -> ComposeResult:
        yield dialog(
            "command-output", self._title,
            VerticalScroll(Static(self._body, id="command-output-body", markup=False),
                           id="command-output-scroll", classes="dialog-body"),
            hint="up down scroll · c copy · q close",
            buttons=(Button("Copy", id="copy"), Button("Close", id="close")),
        )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "copy":
            self.action_copy()
        else:
            self.dismiss(None)

    def action_copy(self) -> None:
        self.app.copy_to_clipboard(self._body)
        self.notify("Copied.")


class ProveScreen(ModalScreen[str | None]):
    """Free-form theorem input."""

    CSS_PATH: ClassVar[str] = "screens.tcss"

    BINDINGS: ClassVar[list[Binding]] = [
        Binding("escape", "cancel", "Cancel"),
        Binding(SUBMIT_KEYS, "submit", "Prove", priority=True),
    ]

    # Not the name of a Mathlib lemma: Lean refuses to declare one of those again.
    PLACEHOLDER = "theorem my_square_nonneg (x : ℤ) : 0 ≤ x ^ 2 := by sorry"

    def __init__(self, text: str = "") -> None:
        super().__init__()
        self.text = text  # also what was typed when the dialog is cancelled

    def compose(self) -> ComposeResult:
        yield dialog(
            "prove-box", "prove your own theorem",
            TextArea(self.text, placeholder=self.PLACEHOLDER, id="prove-input",
                     classes="dialog-body", soft_wrap=True),
            detail="A Lean statement with := by. The proof can be sorry.",
            hint="ctrl+s prove · tab buttons · esc cancel",
            buttons=(Button("Prove", variant="primary", id="ok"), Button("Cancel", id="cancel")),
            size="-tall",
        )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "ok":
            self.action_submit()
        else:
            self.dismiss(None)

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        self.text = event.text_area.text

    def action_submit(self) -> None:
        code = self.query_one("#prove-input", TextArea).text.strip()
        if not code:
            self.notify("Enter a theorem statement first.", severity="warning")
            return
        self.dismiss(code)

    def action_cancel(self) -> None:
        self.dismiss(None)


class WorkersScreen(ModalScreen[int | None]):
    """Prompt for the number of parallel workers."""

    CSS_PATH: ClassVar[str] = "screens.tcss"

    BINDINGS: ClassVar[list[Binding]] = [
        Binding("escape", "cancel", "Cancel"),
    ]

    def compose(self) -> ComposeResult:
        yield dialog(
            "workers-box", "parallel workers",
            Input(value=str(self.app.n_workers), type="integer", id="workers-input"),
            hint=f"1 to {_tui.MAX_WORKERS} · enter set · esc cancel", size="-small",
        )

    def on_input_submitted(self, event: Input.Submitted) -> None:
        try:
            n = int(event.value)
        except ValueError:
            self.notify("Enter a number.", severity="warning")
            return
        self.dismiss(min(max(n, 1), _tui.MAX_WORKERS))

    def action_cancel(self) -> None:
        self.dismiss(None)


class ReplayScreen(ModalScreen[None]):
    """Replay a recorded JSONL session.

    Like tau's session modal, this screen always allows copying selections —
    the session text is the copy target regardless of the global setting.
    """

    CSS_PATH: ClassVar[str] = "screens.tcss"

    auto_copy_selection: bool = True
    AUTO_FOCUS = "#rlog"

    BINDINGS: ClassVar[list[Binding]] = [
        Binding("q", "dismiss(None)", "Close"),
        Binding("escape", "dismiss(None)", "Close"),
        Binding("j", "raw", "Raw JSON"),
    ]

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = path
        self.recs: list[dict] = []

    def compose(self) -> ComposeResult:
        self.recs = sess.read_session(self.path)
        statement = next((str(r.get("statement") or "") for r in self.recs
                          if r.get("event") == "start"), "")
        with dialog(
            "replay-box", f"replay — {self.path.stem}",
            detail=_shorten(statement, 200),
            hint=f"{len(self.recs)} events · j raw records · tab next pane · q close",
            buttons=(Button("Copy log", id="copy"), Button("Close", id="close")),
            size="-full",
        ), Horizontal(id="replay-main", classes="dialog-body"):
            yield SelectableRichLog(id="rlog", markup=True, auto_scroll=False)
            with Vertical(id="replay-side"), TabbedContent(initial="tab-rproof"):
                with TabPane("Goals", id="tab-rgoals"):
                    yield SelectableRichLog(id="rgoals", markup=True)
                with TabPane("Errors", id="tab-rerrors"):
                    yield SelectableRichLog(id="rerrors", markup=True)
                with TabPane("Proof", id="tab-rproof"):
                    yield SelectableRichLog(id="rproof", markup=True)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "copy":
            from textual.selection import SELECT_ALL

            log = self.query_one("#rlog", SelectableRichLog)
            text = log.get_selection(SELECT_ALL)
            self.app.copy_to_clipboard((text[0] if text else "") + "\n")
            self.notify("Copied.")
        else:
            self.dismiss(None)

    def on_mount(self) -> None:
        start = next((r for r in self.recs if r.get("event") == "start"), {})
        pid = start.get("problem_id") or self.path.stem
        for rec in self.recs:
            render_event(rec, pid,
                         self.query_one("#rlog", RichLog),
                         self.query_one("#rgoals", RichLog),
                         self.query_one("#rerrors", RichLog),
                         self.query_one("#rproof", RichLog),
                         skip_failed_hammers=True)

    def action_raw(self) -> None:
        log = self.query_one("#rlog", RichLog)
        end = len(log.lines)
        log.write(Text("── raw records ──", style="bold"))
        for rec in self.recs:
            log.write(Text(json.dumps(rec, ensure_ascii=False, default=str)))
        log.scroll_to(y=end, animate=False)


def build_session_label(sp: Path, rec, recs: list[dict]) -> str:
    """The two lines the session list shows: what it proved, then its details."""
    start = next((r for r in recs if r.get("event") == "start"), {})
    result = next((r for r in recs if r.get("event") == "result"), {})
    mark = "✓" if result.get("proved") else ("◼" if result.get("stopped") else "✘")
    pid = start.get("problem_id") or "?"
    steps = result.get("steps", "?")
    secs = result.get("seconds", "?")
    stats = calculate_session_stats(recs)
    title = rec.title if rec is not None and rec.title else ""
    try:
        when = datetime.fromtimestamp(sp.stat().st_mtime).strftime("%m-%d %H:%M")  # local time on purpose
    except OSError:
        when = ""
    return (f"{mark} {pid}{f'  {title[:40]}' if title else ''}\n"
            f"  [{when}]  steps={steps}  {secs}s  {stats.total_tokens} tokens  {sp.stem}")


class SessionRenameScreen(ModalScreen[str | None]):
    """Prompt for a new session title (rename-inline for SessionsScreen)."""

    CSS_PATH: ClassVar[str] = "screens.tcss"

    BINDINGS: ClassVar[list[Binding]] = [
        Binding("escape", "cancel", "Cancel"),
    ]

    def __init__(self, session_id: str, title: str = "") -> None:
        super().__init__()
        self._session_id = session_id
        self._title = title

    def compose(self) -> ComposeResult:
        yield dialog("rename-box", "rename session",
                     Input(value=self._title, id="rename-input", placeholder="new title"),
                     detail=self._session_id, hint="enter save · esc cancel", size="-small")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip())

    def action_cancel(self) -> None:
        self.dismiss(None)


class SessionsScreen(ModalScreen[Path | None]):
    """Browse ~/.prover/sessions — replay (Enter), rename (r), delete (d),
    or make the highlighted session the active/current one (s)."""

    CSS_PATH: ClassVar[str] = "screens.tcss"

    BINDINGS: ClassVar[list[Binding]] = [
        Binding("enter", "open_selected", "Replay", show=False),
        Binding("r", "rename_selected", "Rename", show=False),
        Binding("d", "delete_selected", "Delete", show=False),
        Binding("s", "switch_selected", "Switch", show=False),
        Binding("ctrl+a", "delete_all", "Delete all", show=False),
        Binding("q", "dismiss(None)", "Close"),
        Binding("escape", "dismiss(None)", "Close"),
    ]

    MAX_ROWS = 50

    def __init__(self) -> None:
        super().__init__()
        self._paths: dict[str, Path] = {}
        self._ids: list[str] = []
        self._all_paths: dict[str, Path] = {}
        self._search: str = ""

    def compose(self) -> ComposeResult:
        search = Input(placeholder="part of a session id", id="sess-search")
        search.border_title = "filter"
        yield dialog(
            "sess-box", "sessions", search,
            Static("", id="sess-count"),
            OptionList(id="sess-list", classes="dialog-body"),
            hint="enter replay · s make active · r rename · d delete · "
                 "ctrl+a delete all · q close",
            size="-tall",
        )

    def on_mount(self) -> None:
        self._reload()
        # Keep focus on the list (primary interaction) so r/d/s/enter fire the
        # screen bindings; the search box is reached by tab/click.
        self.query_one("#sess-list", OptionList).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "sess-search":
            self._search = event.value.strip().lower()
            self._reload()

    def _reload(self) -> None:
        opt_list = self.query_one(OptionList)
        marked = opt_list.highlighted
        opt_list.clear_options()
        self._paths = {}
        self._ids = []
        recorded = sess.list_sessions()
        self._all_paths = {sp.stem: sp for sp in recorded[: self.MAX_ROWS]}
        ids = list(self._all_paths)
        if self._search:
            ids = [sid for sid in ids if self._search in sid.lower()]
        total = len(recorded)
        shown = len(ids)
        self.query_one("#sess-count", Static).update(
            f"[dim]{shown} of {total} sessions"
            + (f" (showing first {self.MAX_ROWS})" if total > self.MAX_ROWS else "")
            + "[/dim]"
        )
        if not ids:
            opt_list.add_option(Option(Text(
                "no session matches the filter" if self._search and self._all_paths
                else f"no sessions in {sess.sessions_dir()}", style="dim"), id=None))
            return
        records = {r.id: r for r in SessionManager().list_sessions()}
        for sid in ids:
            sp = self._all_paths[sid]
            rec = records.get(sid)
            recs = sess.read_session(sp)
            mark, details = build_session_label(sp, rec, recs).split("\n", 1)
            style = {"✓": "green", "✘": "red"}.get(mark[0], "yellow")
            opt_list.add_option(Option(Text.assemble(
                (mark[0], f"bold {style}"), mark[1:], "\n", (details, "dim")), id=sid))
            self._paths[sid] = sp
            self._ids.append(sid)
        mark_row(opt_list, marked)

    def _highlighted_id(self) -> str | None:
        idx = self.query_one(OptionList).highlighted
        if idx is None or not (0 <= idx < len(self._ids)):
            return None
        return self._ids[idx]

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option.id:
            self.dismiss(self._paths.get(event.option.id))
        else:
            self.dismiss(None)

    def action_open_selected(self) -> None:
        sid = self._highlighted_id()
        if sid is not None:
            self.dismiss(self._paths.get(sid))

    def action_rename_selected(self) -> None:
        sid = self._highlighted_id()
        if sid is None:
            return
        rec = SessionManager().get(sid)
        current = rec.title if rec is not None else ""
        self.app.push_screen(
            SessionRenameScreen(sid, current),
            lambda title: self._on_renamed(sid, title),
        )

    def _on_renamed(self, sid: str, title: str | None) -> None:
        if title:
            SessionManager().rename(sid, title)
            self.notify(f"Session renamed to {title}")
            self._reload()

    def action_delete_selected(self) -> None:
        sid = self._highlighted_id()
        if sid is None:
            return
        self.app.push_screen(
            ConfirmScreen(f"Delete session {sid}?",
                          "This permanently removes the recorded session."),
            lambda ok: self._do_delete(sid) if ok else None,
        )

    def _do_delete(self, sid: str) -> None:
        if SessionManager().delete(sid):
            self.notify(f"Deleted session {sid}")
            if getattr(self.app, "_active_session_id", None) == sid:
                self.app._active_session_id = None
            self._reload()
        else:
            self.notify(f"Session not found: {sid}", severity="error")

    def action_delete_all(self) -> None:
        """Delete every recorded session (ctrl+a, confirmed)."""
        count = len(self._all_paths)
        if not count:
            self.notify("No sessions to delete.", severity="information")
            return
        self.app.push_screen(
            ConfirmScreen(f"Delete {count} sessions?",
                          "This permanently removes every recorded session."
                          if count < self.MAX_ROWS else
                          f"This permanently removes the {count} newest sessions, "
                          "also those the filter hides."),
            lambda ok: self._do_delete_all() if ok else None,
        )

    def _do_delete_all(self) -> None:
        deleted = sum(SessionManager().delete(sid) for sid in self._all_paths)
        self._reload()  # older sessions move up when there were more than MAX_ROWS
        self.notify(f"Deleted {deleted} sessions.")

    def action_switch_selected(self) -> None:
        sid = self._highlighted_id()
        if sid is None:
            return
        from agent.commands import CommandResult

        self.app._apply_command(CommandResult(
            handled=True, switch_session_id=sid,
        ))
        self.dismiss(None)


class TrustScreen(ModalScreen[str | None]):
    """First-run project-input trust decision (tau's trust modal, trimmed).

    Protected inputs are listed by category/count only — the modal never
    displays their contents.
    """

    CSS_PATH: ClassVar[str] = "screens.tcss"

    BINDINGS: ClassVar[list[Binding]] = [
        Binding("escape", "cancel", "Cancel"),
    ]

    CHOICES: ClassVar[dict[str, str]] = {
        "trust-exact": "Trust this folder",
        "trust-parent": "Trust its parent folder and everything in it",
        "trust-run": "Trust it this time only",
        "decline-exact": "Never load its files",
        "decline-run": "Do not load them this time",
    }

    def __init__(self, request: object) -> None:
        super().__init__()
        self._request = request

    def compose(self) -> ComposeResult:
        from agent.project_trust import ProjectTrustRequest

        request = self._request
        assert isinstance(request, ProjectTrustRequest)
        counts = ", ".join(f"{category} ({request.resources.counts[category]})"
                           for category in request.resources.categories)
        entry = request.inherited_entry
        about = [f"It provides: {counts}",
                 "Trust decides what the prover loads. It is not a sandbox."]
        if entry is not None:
            about.insert(1, f"Now {entry.decision} through {entry.path.value}")
        yield dialog(
            "trust-box", "Trust the files of this project?",
            Static("\n".join(about) + "\n", markup=False),
            OptionList(*[Option(text, id=choice) for choice, text in self.CHOICES.items()],
                       id="trust-list"),
            detail=str(request.cwd.value), hint="up down choose · enter decide · esc cancel",
        )

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option.id:
            self.dismiss(event.option.id)
        else:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class PromptsScreen(ModalScreen[str | None]):
    """Pick a markdown prompt template (tau's /prompts picker)."""

    CSS_PATH: ClassVar[str] = "screens.tcss"

    BINDINGS: ClassVar[list[Binding]] = [
        Binding("a", "add_template", "Add", show=False),
        Binding("d", "delete_template", "Delete", show=False),
        Binding("e", "edit_template", "Edit", show=False),
        Binding("escape", "dismiss(None)", "Close"),
    ]

    def __init__(self, templates: list) -> None:
        super().__init__()
        self._templates = templates
        self._search = ""

    def compose(self) -> ComposeResult:
        search = Input(placeholder="name or description", id="prompts-search")
        search.border_title = "filter"
        yield dialog("prompts-box", "prompt templates", search,
                     OptionList(id="prompts-list", classes="dialog-body"),
                     hint="enter use · a add · e edit · d delete · esc close", size="-tall")

    def on_mount(self) -> None:
        self._reload()
        self.query_one("#prompts-list", OptionList).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "prompts-search":
            self._search = event.value.strip().lower()
            self._reload()

    def _highlighted_template(self):
        opt_list = self.query_one(OptionList)
        idx = opt_list.highlighted
        if idx is None:
            return None
        option = opt_list.get_option_at_index(idx)
        if option is None or option.id is None:
            return None
        return next((t for t in self._templates if t.name == option.id), None)

    def action_edit_template(self) -> None:
        """Edit the highlighted template's content in place (e)."""

        template = self._highlighted_template()
        if template is None:
            self.notify("No template highlighted.", severity="warning")
            return
        self.app.push_screen(PromptEditScreen(template), self._on_edited)

    def _on_edited(self, edited) -> None:
        if edited is None:
            return
        from agent.prompt_templates import _load_prompt_template

        try:
            refreshed = _load_prompt_template(edited.path)
            self._templates = [
                refreshed if t.name == edited.name else t
                for t in self._templates
            ]
        except OSError:
            pass
        self.notify(f"Saved template {edited.name}")
        self._reload()

    def action_add_template(self) -> None:
        """Create a new prompt template in the user prompts dir (a)."""
        from agent.prompt_templates import prompt_templates_dirs

        dirs = prompt_templates_dirs()
        target = dirs[0] if dirs else None
        if target is None:
            self.notify("No prompts directory available.", severity="error")
            return
        self._prompts_dir = target
        self.app.push_screen(PromptNewScreen(target), self._on_new)

    def _on_new(self, result) -> None:
        if result is None:
            return
        name, content = result
        from agent.prompt_templates import (
            _load_prompt_template,
            is_prompt_template_candidate,
        )

        if not is_prompt_template_candidate(Path(f"{name}.md")):
            self.notify(f"Invalid or reserved template name: {name}", severity="warning")
            return
        path = self._prompts_dir / f"{name}.md"
        if path.exists():
            self.notify(f"Template {name} already exists.", severity="warning")
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            created = _load_prompt_template(path)
        except OSError as exc:
            self.notify(f"Create failed: {exc}", severity="error")
            return
        self._templates = sorted(
            [*[t for t in self._templates if t.name != created.name], created],
            key=lambda t: t.name,
        )
        self.notify(f"Created template {name}")
        self._reload()

    def action_delete_template(self) -> None:
        """Delete the highlighted template's file (d, confirmed)."""
        template = self._highlighted_template()
        if template is None:
            self.notify("No template highlighted.", severity="warning")
            return
        name = template.name
        self.app.push_screen(
            ConfirmScreen(f"Delete template {name}?",
                          f"This removes {template.path}."),
            lambda ok: self._do_delete_template(name, template.path) if ok else None,
        )

    def _do_delete_template(self, name: str, path: Path) -> None:
        try:
            path.unlink()
        except OSError as exc:
            self.notify(f"Delete failed: {exc}", severity="error")
            return
        self._templates = [t for t in self._templates if t.name != name]
        self.notify(f"Deleted template {name}")
        self._reload()

    def _reload(self) -> None:
        opt_list = self.query_one(OptionList)
        marked = opt_list.highlighted
        opt_list.clear_options()
        if not self._templates:
            opt_list.add_option(Option("no templates yet — press a to add one", id=None))
            return
        templates = self._templates
        if self._search:
            templates = [
                t for t in templates
                if self._search in t.name.lower()
                or (t.description and self._search in t.description.lower())
            ]
        if not templates:
            opt_list.add_option(Option("no template matches the filter", id=None))
            return
        for template in templates:
            label = Text(template.name)
            if template.description:
                label.append(f"  {template.description}", style="dim")
            opt_list.add_option(Option(label, id=template.name))
        mark_row(opt_list, marked)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)


class PromptEditScreen(ModalScreen[object | None]):
    """Edit a prompt template's markdown content in place (tau /prompt edit)."""

    CSS_PATH: ClassVar[str] = "screens.tcss"

    BINDINGS: ClassVar[list[Binding]] = [
        Binding("escape", "cancel", "Cancel"),
        Binding(SUBMIT_KEYS, "save", "Save", priority=True),
    ]

    def __init__(self, template) -> None:
        super().__init__()
        self._template = template

    def compose(self) -> ComposeResult:
        yield dialog(
            "prompt-edit-box", f"edit template — {self._template.name}",
            TextArea(self._template.content, id="prompt-edit-input",
                     classes="dialog-body", soft_wrap=True),
            detail=str(self._template.path), hint="ctrl+s save · tab buttons · esc cancel",
            buttons=(Button("Save", variant="primary", id="ok"), Button("Cancel", id="cancel")),
            size="-tall",
        )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "ok":
            self.action_save()
        else:
            self.dismiss(None)

    def action_save(self) -> None:
        content = self.query_one("#prompt-edit-input", TextArea).text
        try:
            self._template.path.write_text(content, encoding="utf-8")
        except OSError as exc:
            self.notify(f"Save failed: {exc}", severity="error")
            return
        self.dismiss(self._template)

    def action_cancel(self) -> None:
        self.dismiss(None)


class PromptNewScreen(ModalScreen[tuple[str, str] | None]):
    """Create a new prompt template (name + markdown content)."""

    CSS_PATH: ClassVar[str] = "screens.tcss"

    BINDINGS: ClassVar[list[Binding]] = [
        Binding("escape", "cancel", "Cancel"),
        Binding(SUBMIT_KEYS, "submit", "Create", priority=True),
    ]

    def __init__(self, prompts_dir: Path) -> None:
        super().__init__()
        self._prompts_dir = prompts_dir

    def compose(self) -> ComposeResult:
        yield dialog(
            "prompt-new-box", "new prompt template",
            field("name", Input(placeholder="for example brief", id="new-name")),
            TextArea("description: \n\nProve {{ arguments }} tersely.",
                     id="new-content", classes="dialog-body", soft_wrap=True),
            detail=str(self._prompts_dir), hint="ctrl+s create · tab next field · esc cancel",
            buttons=(Button("Create", variant="primary", id="ok"), Button("Cancel", id="cancel")),
            size="-tall",
        )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "ok":
            self.action_submit()
        else:
            self.dismiss(None)

    def action_submit(self) -> None:
        name = self.query_one("#new-name", Input).value.strip()
        if not name:
            self.notify("A template name is required.", severity="warning")
            return
        content = self.query_one("#new-content", TextArea).text
        self.dismiss((name, content))

    def action_cancel(self) -> None:
        self.dismiss(None)


class ModelsScreen(ModalScreen[None]):
    """Browse/select/add/edit/delete model profiles (agent/models.py store).

    Enter selects the highlighted profile as the active model; `a` adds a new
    one, `e` edits the highlighted one, `d` deletes it. All changes persist
    to ~/.prover/models.json and take effect immediately (llm.client() and
    llm.model() read the store live).
    """

    CSS_PATH: ClassVar[str] = "screens.tcss"

    BINDINGS: ClassVar[list[Binding]] = [
        Binding("p", "provider_setup", "Providers", show=False),
        Binding("l", "lean_only", "Lean only", show=False),
        Binding("enter", "select_profile", "Select", show=False),
        Binding("a", "add_profile", "Add", show=False),
        Binding("e", "edit_profile", "Edit", show=False),
        Binding("d", "delete_profile", "Delete", show=False),
        Binding("q", "dismiss(None)", "Close"),
        Binding("escape", "dismiss(None)", "Close"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._active = ""
        self._profiles: list = []
        self._search = ""

    def compose(self) -> ComposeResult:
        search = Input(placeholder="part of a model name", id="models-search")
        search.border_title = "filter"
        yield dialog("models-box", "model profiles",
                     Static("", id="models-title"), search,
                     OptionList(id="models-list", classes="dialog-body"),
                     hint="p providers · l Lean only · enter use · a add · e edit · d delete · q close", size="-tall")

    def on_mount(self) -> None:
        self._reload()
        # Keep focus on the list so a/e/d/enter fire the screen bindings.
        self.query_one("#models-list", OptionList).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "models-search":
            self._search = event.value.strip().lower()
            self._reload()

    def _reload(self) -> None:
        from .. import models as models_mod
        from ..provider_config import endpoint_origin, models_disabled
        from .setup import active_route

        self._profiles = models_mod.load_profiles()
        self._active = models_mod.resolved_model_name()
        if models_disabled():
            title = "Lean only · model access disabled at launch"
        elif self.app.lean_only:
            title = "Lean only · select a model to resume assisted proofs"
        elif config := active_route():
            route = config.public_info()
            title = f"{self._active} · {route['name']} · {route['kind']} · {route['origin']}"
        else:
            title = "Lean only · saved provider unavailable · press p to choose another"
        self.query_one("#models-title", Static).update(Text(title, style="cyan"))
        opt_list = self.query_one(OptionList)
        marked = opt_list.highlighted
        opt_list.clear_options()
        if not self._profiles:
            opt_list.add_option(Option("no profiles yet — press p to choose a provider", id=None))
            return
        profiles = self._profiles
        if self._search:
            profiles = [p for p in profiles if self._search in p.name.lower()]
        if not profiles:
            opt_list.add_option(Option("no profile matches the filter", id=None))
            return
        for profile in profiles:
            active = profile.name == self._active
            label = profile.display if profile.display != profile.name else ""
            opt_list.add_option(Option(Text.assemble(
                ("▸ " if active else "  ", "bold cyan"),
                (profile.name, "bold cyan" if active else ""),
                f"  {label}" if label else "",
                (f"  {profile.provider or (endpoint_origin(profile.base_url) if profile.base_url else 'automatic')}", "dim"),
            ), id=profile.name))
        if marked is None:
            marked = next((i for i, p in enumerate(profiles) if p.name == self._active), 0)
        mark_row(opt_list, marked)

    def _highlighted(self) -> int | None:
        # None (nothing highlighted) must stay None — mapping it to 0 made
        # e/d act on the first profile when the list had no selection.
        return self.query_one(OptionList).highlighted

    def _current(self) -> ModelProfile | None:
        # Resolve by the highlighted option's id, not its display index — a
        # search filter changes which indices map to which profiles.
        opt_list = self.query_one(OptionList)
        idx = opt_list.highlighted
        if idx is None:
            return None
        option = opt_list.get_option_at_index(idx)
        if option is None or option.id is None:
            return None
        return next((p for p in self._profiles if p.name == option.id), None)

    def action_provider_setup(self) -> None:
        from .setup import ProviderScreen

        self.app.push_screen(ProviderScreen(), lambda _: self._reload())

    def action_lean_only(self) -> None:
        if self.app._run_active:
            self.notify("Wait for the proof run to finish.", severity="warning")
            return
        self.app.lean_only = True
        self.app._refresh_model_cache()
        self._reload()

    def action_select_profile(self) -> None:
        from ..provider_config import models_disabled

        if self.app._run_active or models_disabled():
            self.notify("Switching models is disabled during a run or with --no-model.", severity="warning")
            return
        profile = self._current()
        if profile is None:
            return
        from ..models import selection_warning
        from ..provider_config import require_provider

        if profile.provider:
            try:
                require_provider(profile.provider)
            except ValueError:
                self.notify("Provider unavailable. Press p to choose another.", severity="warning")
                return
        if warning := selection_warning(profile.name, profile.provider):
            self.notify(warning, severity="warning")
            return
        if not save_models(self, active=profile.name, profiles=self._profiles):
            return
        self.app.lean_only = False
        self.notify(f"Active model: {profile.name}")
        if hasattr(self.app, "_refresh_model_cache"):
            self.app._refresh_model_cache()
        self._reload()

    def action_add_profile(self) -> None:
        self.app.push_screen(ModelFormScreen(), self._on_form_result)

    def action_edit_profile(self) -> None:
        profile = self._current()
        if profile is None:
            return
        self.app.push_screen(ModelFormScreen(profile), self._on_form_result)

    def _on_form_result(self, profile: ModelProfile | None) -> None:
        if profile is None:
            return
        idx = next((i for i, p in enumerate(self._profiles)
                    if p.name == profile.name), -1)
        if idx >= 0:
            self._profiles[idx] = profile
        else:
            self._profiles.append(profile)
        if save_models(self, active=self._active, profiles=self._profiles):
            self.notify(f"Saved profile: {profile.name}")
        self._reload()

    def action_delete_profile(self) -> None:
        profile = self._current()
        if profile is None:
            return
        name = profile.name
        self.app.push_screen(
            ConfirmScreen(f"Delete model profile {name}?",
                          "This cannot be undone."),
            lambda ok: self._do_delete_profile(name) if ok else None,
        )

    def _do_delete_profile(self, name: str) -> None:
        self._profiles = [p for p in self._profiles if p.name != name]
        active = self._active if self._active != name else ""
        if save_models(self, active=active, profiles=self._profiles):
            self.notify(f"Deleted profile: {name}")
        self._reload()


class ModelFormScreen(ModalScreen[ModelProfile | None]):
    """Add/edit a model profile (name + optional endpoint/overrides)."""

    CSS_PATH: ClassVar[str] = "screens.tcss"

    BINDINGS: ClassVar[list[Binding]] = [
        Binding("escape", "cancel", "Cancel"),
        Binding(SUBMIT_KEYS, "submit", "Save", priority=True),
    ]

    FIELDS = (
        ("f-name", "model name", "the id sent to the endpoint"),
        ("f-label", "display name", "optional"),
        ("f-base", "base URL", "empty: OPENAI_BASE_URL"),
        ("f-key", "API key", "optional, endpoint-specific"),
        ("f-provider", "provider", "optional, e.g. anthropic or ollama"),
        ("f-ctx", "context window", "tokens, optional"),
        ("f-in", "price per 1M input", "USD, optional"),
        ("f-out", "price per 1M output", "USD, optional"),
    )

    def __init__(self, profile: ModelProfile | None = None) -> None:
        super().__init__()
        self._profile = profile

    def compose(self) -> ComposeResult:
        yield dialog(
            "model-form", "edit model profile" if self._profile else "add model profile",
            VerticalScroll(*(field(label, Input(placeholder=note, password=fid == "f-key", id=fid))
                             for fid, label, note in self.FIELDS),
                           classes="dialog-body", can_focus=False),
            hint="ctrl+s save · tab next field · esc cancel",
            buttons=(Button("Save", variant="primary", id="ok"), Button("Cancel", id="cancel")),
        )

    def on_mount(self) -> None:
        profile = self._profile
        if profile is None:
            return
        self.query_one("#f-name", Input).value = profile.name
        self.query_one("#f-label", Input).value = profile.label
        self.query_one("#f-provider", Input).value = profile.provider
        self.query_one("#f-base", Input).value = profile.base_url
        self.query_one("#f-key", Input).value = profile.api_key
        if profile.context_window is not None:
            self.query_one("#f-ctx", Input).value = str(profile.context_window)
        if profile.cost_in is not None:
            self.query_one("#f-in", Input).value = str(profile.cost_in)
        if profile.cost_out is not None:
            self.query_one("#f-out", Input).value = str(profile.cost_out)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "ok":
            self.action_submit()
        else:
            self.dismiss(None)

    def _value(self, fid: str) -> str:
        return self.query_one(f"#{fid}", Input).value.strip()

    def action_submit(self) -> None:
        name = self._value("f-name")
        if not name:
            self.notify("A model name is required.", severity="warning")
            return
        try:
            ctx = int(self._value("f-ctx")) if self._value("f-ctx") else None
            cost_in = float(self._value("f-in")) if self._value("f-in") else None
            cost_out = float(self._value("f-out")) if self._value("f-out") else None
        except ValueError:
            self.notify("Context window and costs must be numbers.", severity="warning")
            return
        from ..provider_config import provider_config_from_name

        provider = self._value("f-provider")
        if provider and provider_config_from_name(provider) is None:
            self.notify("Unknown provider. Run prover providers to list names.", severity="warning")
            return
        if provider and (self._value("f-base") or self._value("f-key")):
            self.notify("A named provider supplies its own URL and key. Clear those fields.", severity="warning")
            return
        self.dismiss(ModelProfile(
            name=name,
            provider=provider,
            label=self._value("f-label"),
            base_url=self._value("f-base"),
            api_key=self.query_one("#f-key", Input).value,
            context_window=ctx,
            cost_in=cost_in,
            cost_out=cost_out,
        ))

    def action_cancel(self) -> None:
        self.dismiss(None)


class SettingsScreen(ModalScreen[TuiSettings | None]):
    """Edit and persist TUI preferences (theme, notification, toggles).

    Dismisses the new :class:`TuiSettings` on Save (the app applies + persists
    it), or None on Cancel. Wires the prefs that were previously persisted but
    never read (window_title_updates, terminal_bell, large_paste_threshold).
    """

    CSS_PATH: ClassVar[str] = "screens.tcss"

    BINDINGS: ClassVar[list[Binding]] = [
        Binding("escape", "dismiss(None)", "Close"),
        Binding(SUBMIT_KEYS, "save", "Save", priority=True),
    ]

    def __init__(self, settings: TuiSettings) -> None:
        super().__init__()
        self._settings = settings

    def compose(self) -> ComposeResult:
        from agent.themes import available_tui_theme_names
        from agent.thinking import THINKING_LEVELS

        def choice(options: Sequence[tuple[str, str]], value: str, wid: str) -> Select:
            known = [option for _, option in options]
            return Select(options, value=value if value in known else known[0],
                          allow_blank=False, compact=True, id=wid)

        now = self._settings
        yield dialog(
            "settings-box", "settings",
            VerticalScroll(
                field("theme", choice([(t, t) for t in available_tui_theme_names()],
                                      now.theme, "s-theme")),
                field("notification", choice([(m, m) for m in ("auto", "bell", "off")],
                                             now.notification, "s-notification")),
                field("thinking level", choice(
                    [("from PROVER_THINKING", ""), *((level, level) for level in THINKING_LEVELS)],
                    now.thinking_level, "s-thinking")),
                field("warn on pastes over", Input(value=str(now.large_paste_threshold),
                                                   type="integer", id="s-threshold")),
                Checkbox("copy text as soon as it is selected",
                         now.auto_copy_selection, compact=True, id="s-copy"),
                Checkbox("show the run state in the title of the terminal tab",
                         now.window_title_updates, compact=True, id="s-title"),
                Checkbox("ring the terminal bell when a run finishes",
                         now.terminal_bell, compact=True, id="s-bell"),
                id="settings-scroll", classes="dialog-body", can_focus=False,
            ),
            hint="ctrl+s save · tab next setting · esc cancel",
            buttons=(Button("Save", variant="primary", id="ok"), Button("Cancel", id="cancel")),
        )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "ok":
            self.action_save()
        else:
            self.dismiss(None)

    def action_save(self) -> None:
        try:
            threshold = int(self.query_one("#s-threshold", Input).value or "2000")
        except ValueError:
            self.notify("The paste limit must be a number.", severity="warning")
            return
        self.dismiss(TuiSettings(
            auto_copy_selection=self.query_one("#s-copy", Checkbox).value,
            theme=str(self.query_one("#s-theme", Select).value),
            notification=str(self.query_one("#s-notification", Select).value),
            thinking_level=str(self.query_one("#s-thinking", Select).value),
            problem_pane_width=self._settings.problem_pane_width,
            large_paste_threshold=max(200, threshold),
            terminal_bell=self.query_one("#s-bell", Checkbox).value,
            window_title_updates=self.query_one("#s-title", Checkbox).value,
        ))

    def action_cancel(self) -> None:
        self.dismiss(None)


class ConfirmScreen(ModalScreen[bool]):
    """Yes/No confirmation for actions that destroy or cost something (delete,
    quit-while-running, run all).

    Dismisses True on Yes, False on No/esc — callers gate the side effect on
    the boolean.
    """

    AUTO_FOCUS = "#no"  # a stray enter must not delete anything

    CSS_PATH: ClassVar[str] = "screens.tcss"

    BINDINGS: ClassVar[list[Binding]] = [
        Binding("y", "confirm", "Yes", show=False),
        Binding("n", "cancel", "No", show=False),
        Binding("escape", "cancel", "Cancel"),
    ]

    def __init__(self, title: str, body: str = "") -> None:
        super().__init__()
        self._title = title
        self._body = body

    def compose(self) -> ComposeResult:
        body = [Static(self._body, id="confirm-body", markup=False)] if self._body else []
        yield dialog("confirm-box", self._title, *body,
                     hint="y yes · n no · esc cancel",
                     buttons=(Button("Yes", variant="error", id="yes"), Button("No", id="no")),
                     size="-small")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "yes":
            self.dismiss(True)
        else:
            self.dismiss(False)

    def action_confirm(self) -> None:
        self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(False)

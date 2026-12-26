"""TUI rendering helpers — event rendering, selectable logs, widgets.

Extracted from ``agent/tui.py`` (the TUI monolith). These are the leaf
rendering pieces with no dependency on the ``ProverApp`` class, so they can
live outside the app module without a circular import. ``tui.py`` re-exports
them for existing call sites.
"""

from __future__ import annotations

from dataclasses import replace
from typing import ClassVar, NamedTuple, Self

from rich.cells import cell_len, get_character_cell_size
from rich.errors import MarkupError
from rich.highlighter import Highlighter
from rich.markup import escape
from rich.text import Text
from textual import events
from textual.binding import Binding
from textual.containers import Vertical
from textual.geometry import Size
from textual.selection import Selection
from textual.strip import Strip
from textual.timer import Timer
from textual.widgets import Input, ListItem, RichLog, Static

from .events import findings, one_line, result_summary
from .events import format as format_event
from .file_drop import normalize_dropped_paths
from .tui_settings import save_tui_settings

# The logo in terminal type: O, V and E drawn as the box, "or" and "equivalent".
WORDMARK = "PRO∨≡R"

STATUS_MARK = {"pending": "·", "running": "▶", "proved": "✔", "failed": "✘", "stopped": "◼"}
STATUS_STYLE = {"pending": "dim", "running": "bold blue", "proved": "bold green",
                "failed": "bold red", "stopped": "yellow"}
# Difficulty reads as increasing emphasis. Red and green stay reserved for results.
TIER_STYLE = {"trivial": "dim", "easy": "cyan", "medium": "blue", "hard": "bold",
              "custom": "magenta"}


def _put(log: RichLog, text: str, style: str = "") -> None:
    """Write a plain-text line (no markup interpretation of the content)."""
    log.write(Text(text, style=style)) if style else log.write(Text(text))


def _shorten(text: str, limit: int) -> str:
    """One line of at most `limit` characters, marked when something was cut."""
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


class _Row(NamedTuple):
    """The part of a log line that one screen row shows."""

    line: int
    start: int
    end: int
    indent: int


def wrap_rows(text: str, width: int) -> list[tuple[int, int, int]]:
    """Split one line into (start, end, indent) rows of at most `width` cells.

    Breaks at spaces where it can. Continuation rows are indented two cells past
    the line's own indentation, so wrapped lines stay apart from new ones.
    """
    lead = len(text) - len(text.lstrip(" "))
    hang = min(lead + 2, max(0, width // 3))
    rows: list[tuple[int, int, int]] = []
    start, indent = 0, 0
    while True:
        room, end = max(1, width - indent), start
        while end < len(text) and (size := get_character_cell_size(text[end])) <= room:
            room -= size
            end += 1
        if end >= len(text):
            rows.append((start, len(text), indent))
            return rows
        end = max(end, start + 1)
        first = start if rows else lead
        space = text.rfind(" ", first + 1, end + 1)
        cut = space if space > first else end
        rows.append((start, cut, indent))
        start = cut
        while start < len(text) and text[start] == " ":
            start += 1
        indent = hang
        if start >= len(text):
            return rows


class SelectableRichLog(RichLog):
    """A log that wraps to its pane and whose text can be selected and copied.

    RichLog renders a write once, at the width of that moment, and has no notion
    of selection. This keeps the original lines, so they re-wrap when the pane is
    resized, and knows which part of which line every screen row shows, so a copy
    returns the text as it was written, without the wrapping.
    """

    MAX_LINES_KEPT = 20_000

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **{"wrap": True, "min_width": 1, **kwargs})
        self._text_lines: list[Text] = []
        self._rows: list[_Row] = []
        self._wrapped_width = 0
        self._rewrap_timer: Timer | None = None

    # ---- writing

    def _as_text(self, content: object) -> Text:
        if isinstance(content, Text):
            text = content.copy()
        elif isinstance(content, str) and self.markup:
            try:
                text = Text.from_markup(content)
            except MarkupError:
                text = Text(content)
        else:
            text = Text(str(content))
        text.expand_tabs(4)
        return text

    def write(self, content: object, width: int | None = None, expand: bool = False,
              shrink: bool = True, scroll_end: bool | None = None,
              animate: bool = False) -> Self:
        """Append content; each of its lines wraps to the current pane width."""
        # Follow new output only while the reader is at the end of the log.
        follow = self.auto_scroll and self.is_vertical_scroll_end
        first = len(self._text_lines)
        self._text_lines.extend(self._as_text(content).split("\n", allow_blank=True)
                                or [Text()])
        if not self._wrapped_width:
            return self  # not on screen yet: on_resize lays everything out
        if len(self._text_lines) > self.MAX_LINES_KEPT:
            del self._text_lines[: self.MAX_LINES_KEPT // 5]
            self._rewrap()
        else:
            self._lay_out(first)
        if follow if scroll_end is None else scroll_end:
            self.scroll_end(animate=animate, immediate=False, x_axis=False)
        return self

    def clear(self) -> Self:
        self._text_lines.clear()
        self._rows.clear()
        return super().clear()

    def _lay_out(self, first: int) -> None:
        """Render the lines from index `first` on into screen rows."""
        console = self.app.console
        for number in range(first, len(self._text_lines)):
            text = self._text_lines[number]
            rows = (wrap_rows(text.plain, self._wrapped_width) if self.wrap
                    else [(0, len(text.plain), 0)])
            for start, end, indent in rows:
                # append_text() keeps the style of the whole line, render() alone does not.
                piece = Text(" " * indent).append_text(text[start:end])
                strip = Strip(piece.render(console))
                self._rows.append(_Row(number, start, end, indent))
                self.lines.append(strip)
                self._widest_line_width = max(self._widest_line_width, strip.cell_length)
        self.virtual_size = Size(self._widest_line_width, len(self.lines))
        self.refresh()

    def on_resize(self, event: events.Resize) -> None:
        """Re-wrap for the new width (dragging the divider sends many of these)."""
        width = self.scrollable_content_region.width
        if not width or width == self._wrapped_width:
            return
        if self._rewrap_timer is not None:
            self._rewrap_timer.stop()
            self._rewrap_timer = None
        if self._wrapped_width and len(self._text_lines) > 500:
            self._rewrap_timer = self.set_timer(0.1, self._rewrap)
        else:
            self._rewrap()

    def _rewrap(self) -> None:
        """Lay out every line again, keeping the reader's place."""
        at_end = self.auto_scroll and self.is_vertical_scroll_end
        top = self.scroll_offset.y
        anchor = self._rows[top] if top < len(self._rows) else None
        self._wrapped_width = self.scrollable_content_region.width
        self._rows.clear()
        super().clear()
        self._lay_out(0)
        if at_end:
            self.scroll_end(animate=False, immediate=False, x_axis=False)
        elif anchor is not None:
            row = next((i for i, r in enumerate(self._rows)
                        if (r.line, r.end) >= (anchor.line, anchor.start + 1)), 0)
            self.scroll_to(y=row, animate=False)

    # ---- selecting

    def render_line(self, y: int) -> Strip:
        strip = super().render_line(y)
        scroll_x, scroll_y = self.scroll_offset
        row = scroll_y + y
        selection = self.text_selection
        if selection is not None and row < len(self._rows):
            span = selection.get_span(row)
            if span is not None:
                plain = strip.text
                start = cell_len(plain[: max(0, span[0] - scroll_x)])
                stop = plain.rstrip() if span[1] == -1 else plain[: max(0, span[1] - scroll_x)]
                end = max(start, cell_len(stop))
                before, chosen, after = strip.divide([start, end, strip.cell_length])
                style = self.screen.get_component_rich_style("screen--selection")
                strip = Strip.join([before, chosen.apply_style(style), after])
        return strip.apply_offsets(scroll_x, row)

    def _locate(self, row: int, column: int) -> tuple[int, int]:
        """The (line, character) shown at a screen position."""
        if row >= len(self._rows):
            return len(self._text_lines) - 1, len(self._text_lines[-1])
        line, start, end, indent = self._rows[row]
        return line, min(max(start, start + column - indent), end)

    def get_selection(self, selection: Selection) -> tuple[str, str] | None:
        lines = [text.plain for text in self._text_lines]
        if not lines:
            return None
        first, begin = 0, 0
        last, end = len(lines) - 1, len(lines[-1])
        if self._rows and selection.start is not None:
            first, begin = self._locate(selection.start.y, selection.start.x)
        if self._rows and selection.end is not None:
            last, end = self._locate(selection.end.y, selection.end.x)
        if first == last:
            chosen = lines[first][begin:end]
        else:
            chosen = "\n".join([lines[first][begin:], *lines[first + 1:last], lines[last][:end]])
        return (chosen, "\n") if chosen else None


class _ShowLineBreaks(Highlighter):
    """A pasted theorem keeps its line breaks; the one-line prompt shows them as ↵."""

    def highlight(self, text: Text) -> None:
        text.plain = text.plain.translate({ord("\n"): "↵", ord("\r"): " ", ord("\t"): " "})


class PromptInput(Input):
    """Single-line prompt with (single) file-drop insertion (tau Parity:
    terminal drops arrive as a Paste; the app reroutes them here via
    `insert_pasted_text` so the normalized paths land with separating
    whitespace)."""

    BINDINGS: ClassVar[list[Binding]] = [Binding("enter", "submit", "Prove or run")]

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, highlighter=_ShowLineBreaks(), **kwargs)

    def _insert_dropped_paths(self, inserted: str) -> None:
        """Insert dropped paths at the cursor, separated from surrounding text."""
        position = self.cursor_position
        before = self.value[:position]
        after = self.value[position:]
        if before and not before[-1].isspace():
            inserted = f" {inserted}"
        if not after or not after[0].isspace():
            inserted = f"{inserted} "
        self.insert_text_at_cursor(inserted)

    def insert_pasted_text(self, text: str) -> None:
        """Insert pasted text that Textual could not deliver to this widget.

        Used for drops that arrive while the terminal is unfocused, where no
        default paste handler runs (tau's insert_pasted_text parity).
        """
        dropped = normalize_dropped_paths(text)
        if dropped is not None:
            self._insert_dropped_paths(dropped)
            return
        self.insert_text_at_cursor(text)


def render_event(ev: dict, pid: str, log: RichLog, goals: RichLog,
                 errors: RichLog, proof: RichLog, tag: str = "",
                 skip_failed_hammers: bool = False) -> None:
    """Render one prove() event record into the given panels.

    Shared by the live view and the session-replay screen (agent/events.py
    defines the record shapes).
    """
    t = ev.get("event")
    if t == "start":
        goals.clear()
        errors.clear()
        proof.clear()
        _put(log, f"{tag}── {pid}  {_shorten(str(ev.get('statement', '')), 240)}", "bold")
    elif t == "hammer":
        if ev.get("ok"):
            _put(log, f"{tag}  proved without a model: {one_line(ev['tactic'])}", "bold green")
        elif ev.get("tactic") == "automation":
            _put(log, f"{tag}  Lean's automation alone does not prove it", "dim")
        elif not skip_failed_hammers:
            _put(log, f"{tag}  hammer {ev['i']}/{ev['total']}: {one_line(ev['tactic'])} ✗", "dim")
    elif t == "llm_start":
        _put(log, f"{tag}  asking the model", "cyan")
    elif t in ("extend", "replan", "plan_lemmas", "resume_warning"):
        _put(log, f"{tag}{format_event(ev)}", "yellow")
    elif t == "build":
        if ev.get("ok"):
            return
        report = str(ev.get("report") or "(no detailed report)")
        errors.clear()
        errors.write(escape(report))
        summary = _shorten(str(ev.get("summary", "")), 240)
        _put(log, f"{tag}  [step {ev['step']}] {ev['diagnostics']} diagnostics — {summary}")
    elif t == "goals":
        goals.clear()
        goals.write(escape(str(ev.get("goals", ""))))
    elif t == "llm_request":
        _put(log, f"{tag}  step {ev['step']}: asking LLM…", "cyan")
    elif t == "llm_response":
        _put(log, f"{tag}  step {ev['step']}: LLM replied ({ev.get('tokens', '?')} tokens)")
        proof.clear()
        proof.write(escape(str(ev.get("body", "")) or "(empty)"))
    elif t == "llm_error":
        _put(log, f"{tag}  step {ev['step']}: {_shorten(str(ev.get('error', '')), 400)}", "red")
    elif t == "result":
        style = "yellow" if ev.get("stopped") else "bold green" if ev.get("proved") else "bold red"
        _put(log, f"{tag}  {_shorten(result_summary(ev), 400)}", style)
        panels = {"Proof": proof, "Best attempt": proof, "Still open": goals, "Refutation": errors, "Problem": errors}
        for title, text in findings(ev):
            panels[title].clear()
            if title != "Proof":
                panels[title].write(Text(title, style="bold"))
            panels[title].write(escape(text))
        sid = ev.get("session_id")
        if sid:
            _put(log, f"{tag}  session {sid}", "dim")


class ProblemRow(ListItem):
    """One benchmark problem with a live status marker."""

    def __init__(self, problem: dict) -> None:
        super().__init__()
        self.problem = problem
        self.status = "pending"

    def render(self) -> Text:
        tier = str(self.problem.get("difficulty", "?"))
        return Text.assemble(
            (STATUS_MARK[self.status], STATUS_STYLE[self.status]), " ",
            (f"{tier:<7}", TIER_STYLE.get(tier, "")), " ",
            (str(self.problem["id"]), "bold" if self.status == "running" else ""),
            no_wrap=True, overflow="ellipsis",
        )

    def set_status(self, status: str) -> None:
        self.status = status
        self.refresh()


class PaneDivider(Static):
    """Draggable divider between the problem list and the side panels.

    Textual 8.2.8 ships no Split container, so the drag is implemented here:
    left-drag resizes the `#problems` pane (changes are persisted to
    ~/.prover/tui.json on release), double-click resets it to the default.
    """

    ALLOW_SELECT = False
    DEFAULT_WIDTH = 46
    MIN_WIDTH = 20
    MAX_WIDTH = 400
    MIN_SIDE_WIDTH = 40

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._dragging = False
        self._drag_start_x = 0.0
        self._drag_start_width = 0

    def _problems(self) -> Vertical:
        return self.app.query_one("#problems", Vertical)

    def _max_width(self) -> int:
        terminal = self.app.size.width
        return max(self.MIN_WIDTH, terminal - self.MIN_SIDE_WIDTH)

    def fit(self) -> None:
        """Apply the saved width, as far as this terminal has room for it."""
        wanted = self.app.tui_settings.problem_pane_width
        self._problems().styles.width = min(max(wanted, self.MIN_WIDTH), self._max_width())

    def _set_width(self, width: int) -> None:
        width = min(max(int(width), self.MIN_WIDTH), self._max_width())
        self.app.tui_settings = replace(
            self.app.tui_settings, problem_pane_width=width
        )
        self.fit()

    def on_mouse_down(self, event: events.MouseDown) -> None:
        if event.button != 0 or self.app is None:
            return
        self._dragging = True
        self._drag_start_x = event._screen_x
        current = self._problems().styles.width
        self._drag_start_width = int(getattr(current, "value", current))
        self.add_class("-dragging")
        self.capture_mouse(True)

    def on_mouse_move(self, event: events.MouseMove) -> None:
        if not self._dragging:
            return
        width = self._drag_start_width + int(event._screen_x - self._drag_start_x)
        self._set_width(width)

    def on_mouse_up(self, event: events.MouseUp) -> None:
        if not self._dragging:
            return
        self._dragging = False
        self.remove_class("-dragging")
        self.capture_mouse(False)
        save_tui_settings(self.app.tui_settings)
        self.app._refresh_status()

    def on_click(self, event: events.Click) -> None:
        if event.button != 0 or event.chain < 2 or self.app is None:
            return
        self._set_width(self.DEFAULT_WIDTH)
        save_tui_settings(self.app.tui_settings)
        self.app._refresh_status()
        self.app.notify("Pane width reset to default.")

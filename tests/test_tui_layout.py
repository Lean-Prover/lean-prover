"""What the dashboard shows on screen, at a common size and at 80x24.

These tests render the app and read the characters the terminal would show, so
a widget that exists but is covered, clipped or zero rows high fails here.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from textual.containers import VerticalScroll
from textual.events import Paste
from textual.geometry import Offset
from textual.screen import ModalScreen
from textual.selection import SELECT_ALL, Selection
from textual.widgets import Button, DataTable, Input, ListView, TabbedContent

from agent import llm, tui
from agent.commands import CommandResult, create_default_command_registry
from agent.models import ModelProfile, save_store
from agent.oauth.types import OAuthPrompt
from agent.project_trust import (
    ProjectTrustRequest,
    ProtectedResourceSummary,
    canonicalize_project_path,
)
from agent.prompt_templates import PromptTemplate
from agent.session_manager import SessionManager, SessionRecord
from agent.tui import ProblemRow, ProverApp, SelectableRichLog, screens
from agent.tui.handlers import is_lean_statement
from agent.tui_render import WORDMARK

SIZES = [(120, 36), (80, 24)]
STATEMENT = "theorem demo (a b : Nat) : a + b = b + a := by sorry"


@pytest.fixture(autouse=True)
def _own_config(monkeypatch, tmp_path):
    monkeypatch.setenv("PROVER_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("PROVER_SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("PROVER_NOTIFICATION", "off")
    for name in ("PROVER_MODEL", "PROVER_THEME", "PROVER_TRUST", "PROVER_PROMPTS_DIR",
                 "PROVER_THINKING"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "sessions").mkdir()
    yield
    from agent import thinking

    thinking.clear_thinking_level()


def shown(app: ProverApp) -> str:
    """The characters on the terminal, one line per row."""
    rows = app.screen._compositor.render_strips()
    return "\n".join("".join(segment.text for segment in row).rstrip() for row in rows)


def shown_in(app: ProverApp, selector: str) -> str:
    """The characters on the terminal inside one widget of the top screen."""
    region = app.screen.query_one(selector).region
    rows = app.screen._compositor.render_strips()[region.y:region.bottom]
    return "\n".join(row.crop(region.x, region.right).text for row in rows)


@asynccontextmanager
async def running(size: tuple[int, int] = (80, 24), **options):
    """The app on a terminal of that size, once its start-up work is done."""
    app = ProverApp()
    async with app.run_test(size=size, **options) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()
        yield app, pilot


async def wait_until(pilot, done: Callable[[], object]) -> None:
    """Let the app go on until done(). A busy machine needs longer than a fixed pause."""
    for _ in range(400):
        if done():
            return
        await pilot.pause(0.05)
    raise AssertionError(f"waited in vain, the screen shows:\n{shown(pilot.app)}")


def log_text(app: ProverApp, log: str = "#log") -> str:
    selection = app.query_one(log, SelectableRichLog).get_selection(SELECT_ALL)
    return selection[0] if selection else ""


def record_session(tmp_path: Path, name: str, *events: dict) -> Path:
    path = tmp_path / "sessions" / f"{name}.jsonl"
    path.write_text("\n".join(json.dumps(event) for event in events))
    return path


async def submit(pilot, text: str) -> Input:
    prompt = pilot.app.query_one("#prompt", Input)
    prompt.focus()
    prompt.value = text
    await pilot.pause()
    await pilot.press("enter")
    await pilot.pause()
    return prompt


# ---------------------------------------------------------------- main screen


@pytest.mark.anyio
@pytest.mark.parametrize("size", SIZES)
async def test_main_screen_shows_all_of_its_parts(size) -> None:
    async with running(size) as (app, pilot):
        await wait_until(pilot, lambda: "Quit" in shown(app))
        text = shown(app)
        rows = text.splitlines()
        assert len(rows) == size[1]
        assert WORDMARK in rows[0]
        assert "name, statement or tier" in text
        assert "a Lean theorem to prove" in text
        # Bottom to top: keys, status, prompt. Each has rows of its own.
        assert "Prove" in rows[-1] and "Quit" in rows[-1]
        assert "idle" in rows[-2] and "remaining" in rows[-2] and "workers 1" in rows[-2]
        assert "a Lean theorem to prove" in rows[-4]
        # The log keeps a usable width beside the problem list.
        assert app.query_one("#log").region.width >= 36


@pytest.mark.anyio
@pytest.mark.parametrize("size", SIZES)
async def test_inputs_show_typed_text_and_their_focus(size) -> None:
    async with running(size) as (app, pilot):
        for selector in ("#search-bar", "#prompt"):
            box = app.query_one(selector, Input)
            blurred = box.styles.border_top
            box.focus()
            await pilot.press("s", "q", "_", "n", "o", "n")
            await pilot.pause()
            assert "sq_non" in shown(app)
            assert box.styles.border_top != blurred


@pytest.mark.anyio
async def test_footer_offers_the_keys_that_work_where_the_focus_is() -> None:
    async with running() as (app, pilot):
        def footer() -> str:
            return shown_in(app, "Footer")

        await wait_until(pilot, lambda: "Run all" in footer())
        assert "Stop" not in footer()
        app.query_one("#prompt").focus()
        await wait_until(pilot, lambda: "Problem list" in footer())
        assert "Run all" not in footer()
        await pilot.press("escape")
        await wait_until(pilot, lambda: "Run all" in footer())
        assert app.focused is app.query_one("#problems-list")
        for active in (True, False):
            app._run_active = active
            app._sync_text_selection_state()
            await wait_until(pilot, lambda active=active: ("Stop" in footer()) is active)


@pytest.mark.anyio
async def test_run_all_asks_before_it_starts_many_proofs() -> None:
    """The letter keys are live from the start, so a sentence typed too early reaches r."""
    async with running() as (app, pilot):
        app.problems = [{"id": name, "difficulty": "easy", "statement": STATEMENT} for name in "ab"]
        await app._filter_problems("")
        started: list[dict] = []
        app._start_run = started.extend
        await pilot.press("r")
        await wait_until(pilot, lambda: "Prove 2 problems?" in shown(app))
        await pilot.press("enter")  # "No" is marked
        await pilot.pause()
        assert started == [] and len(app.screen_stack) == 1
        await pilot.press("r", "y")
        await pilot.pause()
        assert [problem["id"] for problem in started] == ["a", "b"]
        await submit(pilot, "/run")  # typed on purpose: no question
        assert len(started) == 4


def test_app_keeps_textuals_meaning_of_is_running() -> None:
    """Overriding it makes Textual drop its signals, and the footer stays empty."""
    assert "is_running" not in vars(ProverApp)


@pytest.mark.anyio
async def test_commands_see_whether_a_proof_runs() -> None:
    async with running() as (app, pilot):
        await submit(pilot, "/status")
        assert "idle" in app.screen._body
        await pilot.press("q")
        app._run_active = True
        await submit(pilot, "/status")
        assert "running" in app.screen._body
        app._run_active = False


@pytest.mark.anyio
async def test_status_line_drops_whole_items_when_it_is_narrow() -> None:
    async with running() as (app, pilot):
        app._status_model = "organisation/a-very-long-model-name-with-options"
        app._live_tokens, app._live_cost = 1_234_567, 1.5
        app._refresh_status()
        await pilot.pause()
        line = shown(app).splitlines()[-2].strip()
        assert app._status_model in line
        assert all(part in app._status_text().split(" · ") for part in line.split(" · "))


@pytest.mark.anyio
async def test_problem_rows_line_up_and_a_cleared_search_shows_all() -> None:
    problems = [{"id": f"{tier}_one", "difficulty": tier, "statement": STATEMENT}
                for tier in ("trivial", "easy", "medium", "hard")]
    async with running() as (app, pilot):
        app.problems = problems
        await app._filter_problems("no such problem")
        assert "remaining 0" in str(app.query_one("#status-bar").render())
        await app._filter_problems("medium")
        assert [row.problem["id"] for row in app.query(ProblemRow)] == ["medium_one"]
        await app._filter_problems("")
        await pilot.pause()
        rows = [line for line in shown(app).splitlines() if "_one" in line]
        assert len(rows) == 4
        assert len({line.index("_one") - len(tier) for line, tier in
                    zip(rows, ("trivial", "easy", "medium", "hard"), strict=True)}) == 1


@pytest.mark.anyio
async def test_enter_in_the_search_goes_to_the_results() -> None:
    async with running() as (app, pilot):
        app.problems = [{"id": "alpha", "difficulty": "easy", "statement": STATEMENT}]
        app.query_one("#search-bar").focus()
        await pilot.press("a", "l", "p", "enter")
        await pilot.pause()
        assert app.focused is app.query_one("#problems-list", ListView)
        assert app._selected_problem()["id"] == "alpha"


# ---------------------------------------------------------------- dialogs


def every_dialog(tmp_path: Path) -> list[ModalScreen]:
    """One of each dialog, with content that is long enough to cause trouble."""
    session = record_session(
        tmp_path, "20260101-000000-a_long_problem_name_for_the_list",
        {"event": "start", "problem_id": "a_long_problem_name", "statement": STATEMENT * 3},
        {"event": "llm_response", "step": 1, "tokens": 3, "body": "  simp\n" * 40},
        {"event": "result", "proved": True, "steps": 1, "seconds": 1.0})
    save_store(active="m0", profiles=[
        ModelProfile(name=f"m{i}", base_url="http://127.0.0.1:8000/v1/" + "x" * 90)
        for i in range(30)])
    template = PromptTemplate(name="brief", path=tmp_path / ("deep/" * 20) / "brief.md",
                              content="Prove it. " * 60, description="short " * 30)
    folder = canonicalize_project_path(tmp_path)
    request = ProjectTrustRequest(folder, ProtectedResourceSummary(
        cwd=folder, categories=("problems", "prompts"), counts={"problems": 1, "prompts": 2},
        sample_paths=()), inherited_entry=None)
    return [
        screens.LeaderboardScreen(),
        screens.LocalConfigureScreen("http://127.0.0.1:8080"),
        screens.LocalScreen(),
        screens.ProofDiffScreen("p1", "@@ -1 +1 @@\n-old\n+new\n" * 40),
        screens.MessageScreen("a long message", "word " * 900),
        screens.ProveScreen(),
        screens.WorkersScreen(),
        screens.ReplayScreen(session),
        screens.SessionRenameScreen(session.stem, "title"),
        screens.SessionsScreen(),
        screens.TrustScreen(request),
        screens.PromptsScreen([template] * 1),
        screens.PromptEditScreen(template),
        screens.PromptNewScreen(tmp_path / ("deep/" * 20)),
        screens.ModelsScreen(),
        screens.ModelFormScreen(),
        screens.SettingsScreen(tui.TuiSettings()),
        screens.ConfirmScreen("Delete it?", "This cannot be undone. " * 4),
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("size", SIZES)
async def test_every_dialog_fits_the_terminal(size, monkeypatch, tmp_path) -> None:
    (tmp_path / "leaderboard.json").write_text(json.dumps(
        [{"name": f"a run with a long name {i}", "score": i, "total": 100, "date": "2026-01-01",
          "tiers": {t: {"proved": i, "total": 100} for t in ("hard", "easy", "medium", "trivial")}}
         for i in range(40)]))
    monkeypatch.setattr("agent.tui.REPO", tmp_path)
    dialogs = every_dialog(tmp_path)
    classes = {cls for cls in vars(screens).values()
               if isinstance(cls, type) and issubclass(cls, ModalScreen) and cls is not ModalScreen}
    assert {type(dialog) for dialog in dialogs} == classes, "a dialog is missing from this test"

    async with running(size) as (app, pilot):
        for dialog in dialogs:
            name = type(dialog).__name__
            await app.push_screen(dialog)
            hint = str(dialog.query_one(".dialog-hint").render())
            await wait_until(pilot, lambda hint=hint: hint[:30] in shown(app))
            box = dialog.query_one(".dialog")
            region, area = box.region, app.screen.region
            assert area.contains_region(region), f"{name} is larger than the terminal"
            assert abs(region.x - (area.right - region.right)) <= 1, f"{name} is off centre"
            assert abs(region.y - (area.bottom - region.bottom)) <= 1, f"{name} is off centre"
            inside = box.content_region
            for part in dialog.query(".dialog > *, .dialog-foot > *, .dialog-buttons > *"):
                assert inside.contains_region(part.region), f"{name}: {part} is cut off"
            text = shown(app)
            title = str(dialog.query_one(".dialog-title").render()).splitlines()[0]
            assert title[:40] in text, f"{name}: title is not visible"
            for button in dialog.query(Button):
                assert str(button.label) in text, f"{name}: button {button.label} is not visible"
            app.pop_screen()
            await pilot.pause()


@pytest.mark.anyio
async def test_dialogs_with_one_question_stay_small() -> None:
    async with running((120, 36)) as (app, pilot):
        for dialog in (screens.WorkersScreen(), screens.ConfirmScreen("Quit?", "Really."),
                       screens.SessionRenameScreen("s1"), screens.MessageScreen("done", "ok")):
            app.push_screen(dialog)
            await pilot.pause()
            assert dialog.query_one(".dialog").region.height <= 11
            app.pop_screen()
            await pilot.pause()


@pytest.mark.anyio
async def test_long_message_scrolls_inside_its_dialog() -> None:
    async with running() as (app, pilot):
        app.push_screen(screens.MessageScreen("long", "\n".join(f"line {i}" for i in range(99))))
        await pilot.pause()
        assert "line 0" in shown(app) and "line 98" not in shown(app)
        app.screen.query_one("#command-output-scroll", VerticalScroll).scroll_end(animate=False)
        await wait_until(pilot, lambda: "line 98" in shown(app))


@pytest.mark.anyio
async def test_enter_on_a_fresh_confirmation_declines() -> None:
    async with running() as (app, pilot):
        answers: list[bool | None] = []
        app.push_screen(screens.ConfirmScreen("Delete everything?"), answers.append)
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert answers == [False]


@pytest.mark.anyio
async def test_lists_open_with_a_marked_row(tmp_path) -> None:
    save_store(active="second", profiles=[ModelProfile(name="first"), ModelProfile(name="second")])
    async with running() as (app, pilot):
        app.push_screen(screens.ModelsScreen())
        await pilot.pause()
        assert app.screen._current().name == "second"


@pytest.mark.anyio
async def test_delete_all_says_how_many_and_shows_what_is_left(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(screens.SessionsScreen, "MAX_ROWS", 2)
    for number in range(3):
        record_session(tmp_path, f"2026010{number}-000000-p", {"event": "start", "problem_id": "p"})
    async with running(notifications=True) as (app, pilot):
        app.push_screen(screens.SessionsScreen())
        await pilot.pause()
        assert "2 of 3 sessions" in shown(app)
        app.screen._do_delete_all()
        await wait_until(pilot, lambda: "Deleted 2 sessions." in shown(app))
        assert "1 of 1 sessions" in shown(app)


@pytest.mark.anyio
async def test_cancelled_theorem_is_still_there_next_time() -> None:
    async with running() as (app, pilot):
        await pilot.press("c")
        await pilot.pause()
        app.screen.query_one("#prove-input").text = STATEMENT
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        await pilot.press("c")
        await pilot.pause()
        assert app.screen.query_one("#prove-input").text == STATEMENT


def test_example_theorem_can_be_declared() -> None:
    """Lean rejects a new theorem that has the name of a Mathlib lemma."""
    name = screens.ProveScreen.PLACEHOLDER.split()[1]
    assert name.startswith("my_")
    assert is_lean_statement(screens.ProveScreen.PLACEHOLDER)


# ---------------------------------------------------------------- log


@pytest.mark.anyio
async def test_log_wraps_long_lines_and_copies_them_whole() -> None:
    line = "error: linarith failed to find a contradiction with " + "h1 : a ≤ b, " * 20 + "END"
    async with running() as (app, pilot):
        log = app.query_one("#log", SelectableRichLog)
        log.clear()
        log.write(line)
        await pilot.pause()
        assert "END" in shown(app)
        rows = len(log.lines)
        assert rows > 3
        assert log.get_selection(SELECT_ALL) == (line, "\n")
        # A selection that crosses the wrap copies the text without a line break.
        part, _ = log.get_selection(Selection(Offset(7, 0), Offset(12, 1)))
        assert "\n" not in part and part in line
        await pilot.resize_terminal(140, 40)
        await wait_until(pilot, lambda: len(log.lines) < rows)
        assert log.get_selection(SELECT_ALL) == (line, "\n")


@pytest.mark.anyio
async def test_log_keeps_line_styles_and_text_that_is_not_markup() -> None:
    async with running() as (app, pilot):
        log = app.query_one("#log", SelectableRichLog)
        log.clear()
        app._render_event("p1", {"event": "start", "statement": STATEMENT})
        log.write("unbalanced [/tag] stays")
        await pilot.pause()
        assert all(segment.style and segment.style.bold
                   for segment in log.lines[0] if segment.text.strip())
        assert "unbalanced [/tag] stays" in log_text(app)


@pytest.mark.anyio
async def test_text_written_to_a_hidden_tab_appears_once() -> None:
    async with running() as (app, pilot):
        proof = app.query_one("#proof", SelectableRichLog)
        proof.write("  exact rfl")
        assert log_text(app, "#proof") == "  exact rfl"
        app.query_one(TabbedContent).active = "tab-proof"
        await wait_until(pilot, lambda: "exact rfl" in shown(app))
        assert log_text(app, "#proof") == "  exact rfl"
        assert shown(app).count("exact rfl") == 1


# ---------------------------------------------------------------- help


def test_help_fits_a_narrow_dialog_and_lists_every_command() -> None:
    registry = create_default_command_registry()
    message = registry.execute(None, "/help").message
    assert max(map(len, message.splitlines())) <= 64
    for command in registry.list_commands():
        assert f"  {command.usage}" in message


def test_help_lists_commands_it_does_not_know_a_group_for() -> None:
    from agent.commands import SlashCommand

    registry = create_default_command_registry()
    registry.register(SlashCommand("brandnew", "Do a new thing.", "/brandnew",
                                   lambda context: CommandResult(handled=True)))
    message = registry.execute(None, "/help").message
    assert "/brandnew" in message.split("Other")[1]


def test_hotkeys_lists_every_key_of_the_app() -> None:
    message = create_default_command_registry().execute(None, "/hotkeys").message
    listed = {key for line in message.splitlines() if line.startswith("  ")
              for key in line[2:18].split()}
    bound = {key for binding in ProverApp.BINDINGS for key in binding.key.split(",")}
    assert {"?" if key == "question_mark" else key for key in bound} <= listed


@pytest.mark.anyio
async def test_help_dialogs_have_their_own_titles() -> None:
    async with running() as (app, pilot):
        for command, title in (("/help", "commands"), ("/hotkeys", "keyboard shortcuts"),
                               ("/status", "status")):
            await submit(pilot, command)
            assert app.screen._title == title
            await pilot.press("q")
            await pilot.pause()


# ---------------------------------------------------------------- completions, history


@pytest.mark.anyio
async def test_completion_marks_what_tab_inserts() -> None:
    async with running() as (app, pilot):
        prompt = app.query_one("#prompt", Input)
        prompt.focus()
        await pilot.press("/", "r")
        await pilot.pause()
        marked = next(line for line in shown(app).splitlines() if "▸" in line)
        assert "/reload" in marked
        await pilot.press("down")
        await pilot.pause()
        marked = next(line for line in shown(app).splitlines() if "▸" in line)
        assert "/resume" in marked
        assert prompt.value == "/r"
        await pilot.press("tab")
        await pilot.pause()
        assert prompt.value == "/resume "
        assert "▸" not in shown(app)
        # The list is closed, so tab moves the focus as it does everywhere else.
        await pilot.press("tab")
        assert app.focused is not prompt


@pytest.mark.anyio
async def test_all_commands_can_be_reached_with_the_arrow_keys() -> None:
    async with running() as (app, pilot):
        await pilot.press("ctrl+k")
        await pilot.pause()
        names = {f"/{command.name}" for command in app.command_registry.list_commands()}
        assert {item.text for item in app._completions.items} == names
        await pilot.press("up")  # from the first to the last
        await pilot.pause()
        marked = next(line for line in shown(app).splitlines() if "▸" in line)
        assert max(names) in marked


@pytest.mark.anyio
async def test_enter_on_a_chosen_command_runs_it_or_waits_for_arguments() -> None:
    async with running() as (app, pilot):
        prompt = app.query_one("#prompt", Input)
        prompt.focus()
        await pilot.press("/", "s", "t", "a", "down", "enter")  # /stats, /status
        await pilot.pause()
        assert prompt.value == "" and app._prompt_history == ["/status"]
        await pilot.press("q")
        await pilot.pause()
        prompt.focus()
        await pilot.press("/", "e", "x", "down", "enter")  # /exit, /export <path>
        await pilot.pause()
        assert prompt.value == "/export "


@pytest.mark.anyio
async def test_escape_closes_the_command_list_before_leaving_the_prompt() -> None:
    async with running() as (app, pilot):
        prompt = app.query_one("#prompt", Input)
        prompt.focus()
        await pilot.press("/", "p", "escape")
        await pilot.pause()
        assert app.focused is prompt and prompt.value == "/p"
        assert not app.query_one("#prompt-completions").display
        await pilot.press("escape")
        assert app.focused is app.query_one("#problems-list")


@pytest.mark.anyio
async def test_arrow_keys_step_through_history_past_slash_commands() -> None:
    async with running() as (app, pilot):
        for text in ("/workers 2", "/clear", "/new"):
            await submit(pilot, text)
        prompt = app.query_one("#prompt", Input)
        recalled = []
        for key in ("up", "up", "up", "down"):
            await pilot.press(key)
            await pilot.pause()
            recalled.append(prompt.value)
        assert recalled == ["/new", "/clear", "/workers 2", "/clear"]


# ---------------------------------------------------------------- prompt text


@pytest.mark.parametrize("text", [
    STATEMENT,
    "lemma foo {n : ℕ} (h : 0 < n) : n ≠ 0 := by omega",
    "example : 1 + 1 = 2 := rfl",
    "example (p : Prop) (h : p) : p := h",
    "@[simp] private theorem a.b' : True := trivial",
    "open Nat in\ntheorem u.{v} (α : Type v) : α = α := rfl",
])
def test_lean_statements_are_recognised(text: str) -> None:
    assert is_lean_statement(text)


@pytest.mark.parametrize("text", [
    "prove that there are infinitely many primes",
    "theorem about primes: there are infinitely many",
    "for example: 1 + 1 = 2",
    "the lemma (easy) : x",
    "theorem",
    "",
])
def test_sentences_are_not_lean_statements(text: str) -> None:
    assert not is_lean_statement(text)


@pytest.mark.anyio
async def test_text_the_prompt_cannot_use_stays_there() -> None:
    async with running(notifications=True) as (app, pilot):
        started: list[dict] = []
        app._start_run = started.extend
        for text in ("there are infinitely many primes", "/pvoe theorem x : True"):
            for active in (False, True):
                app._run_active = active
                prompt = await submit(pilot, text)
                assert prompt.value == text
                assert text in shown(app), "the message must not cover the prompt"
        assert started == [] and app._queued_prompts == []
        await submit(pilot, "an English sentence")
        await wait_until(pilot, lambda: "Still in the prompt" in shown(app))
        await submit(pilot, "/status")
        await wait_until(pilot, lambda: "Still in the prompt" not in shown(app))
        assert "state:" in shown_in(app, ".dialog")


@pytest.mark.anyio
async def test_lean_statement_in_the_prompt_is_proved_or_queued() -> None:
    async with running() as (app, pilot):
        started: list[dict] = []
        app._start_run = started.extend
        prompt = await submit(pilot, STATEMENT)
        assert [problem["statement"] for problem in started] == [STATEMENT]
        assert prompt.value == ""
        app._run_active = True
        for text in (STATEMENT, f"/prove {STATEMENT}"):
            prompt = await submit(pilot, text)
            assert prompt.value == ""
        assert app._queued_prompts == [STATEMENT, STATEMENT]
        assert len(started) == 1


@pytest.mark.anyio
async def test_pasted_theorem_keeps_its_lines_and_fits_the_prompt() -> None:
    pasted = "theorem t (n : ℕ) :\n    n + 0 = n := by\n  simp"
    async with running() as (app, pilot):
        started: list[dict] = []
        app._start_run = started.extend
        app.query_one("#search-bar").focus()
        await pilot.pause()
        await app.on_event(Paste("nat"))
        await pilot.pause()
        assert app.query_one("#search-bar", Input).value == "nat"
        app.query_one("#problems-list").focus()  # as after the start
        await pilot.pause()
        await app.on_event(Paste(pasted))
        await wait_until(pilot, lambda: pasted.replace("\n", "↵") in shown(app))
        await pilot.press("enter")
        await pilot.pause()
        assert started[0]["statement"] == pasted


@pytest.mark.anyio
async def test_template_without_a_statement_is_shown_and_kept(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("PROVER_PROMPTS_DIR", str(tmp_path))
    (tmp_path / "brief.md").write_text("Prove {{ arguments }} tersely.")
    (tmp_path / "add.md").write_text("theorem t : {{ arguments }} := by sorry")
    async with running() as (app, pilot):
        started: list[dict] = []
        app._start_run = started.extend
        for active in (True, False):  # a run must not queue it either
            app._run_active = active
            prompt = await submit(pilot, "/brief 2+2=4")
            assert prompt.value == "/brief 2+2=4"
            assert "Prove 2+2=4 tersely." in log_text(app)
            assert started == [] and app._queued_prompts == []
        prompt = await submit(pilot, "/add 2+2=4")
        assert prompt.value == ""
        assert started[0]["statement"] == "theorem t : 2+2=4 := by sorry"


# ---------------------------------------------------------------- earlier proofs


@pytest.mark.anyio
async def test_last_proof_is_found_by_the_recorded_problem_id(tmp_path) -> None:
    start = {"event": "start", "problem_id": "add_comm"}
    record_session(tmp_path, "20260101-000000-add_comm", start,
                   {"event": "llm_response", "body": "first try"},
                   {"event": "llm_response", "body": "second try"})
    record_session(tmp_path, "20260102-000000-other", {"event": "start", "problem_id": "other"},
                   {"event": "hammer", "tactic": "omega", "ok": True})
    async with running() as (app, _):
        assert app._get_last_proof_body("add_comm") == "second try"
        assert app._get_last_proof_body("other") == "omega"
        assert app._get_last_proof_body("missing") is None


@pytest.mark.anyio
async def test_new_proof_file_is_compared_with_the_answer_before_it(monkeypatch, tmp_path) -> None:
    # No Prover_add_comm.lean here: a second run of a problem writes to another file.
    monkeypatch.setattr("agent.tui.REPO", tmp_path)
    old, new = ("import Mathlib\ntheorem x := " + proof for proof in ("old", "new"))
    record_session(tmp_path, "20260101-000000-add_comm",
                   {"event": "start", "problem_id": "add_comm"},
                   {"event": "llm_response", "body": old},
                   {"event": "llm_response", "body": new})
    async with running() as (app, pilot):
        # The answer is already in the session file when its diff is shown.
        answer = {"event": "llm_response", "step": 2, "accepted": True, "body": new}
        await asyncio.to_thread(app._probe_event, "add_comm", answer)
        await pilot.pause()
        assert "-theorem x := old" in shown(app) and "+theorem x := new" in shown(app)


@pytest.mark.anyio
async def test_usage_prices_a_session_with_the_model_it_recorded(monkeypatch, tmp_path) -> None:
    def price(model: str) -> str:
        return f"${llm.estimate_cost(1_000_000, 0, model):.2f}"

    monkeypatch.setenv("PROVER_MODEL", "gpt-4o")  # active now, but no session ran it
    assert llm.model() == "gpt-4o" and price("gpt-4o") != price("gpt-4o-mini")
    start = {"event": "start", "problem_id": "p"}
    reply = {"event": "llm_response", "prompt_tokens": 1_000_000, "tokens": 1_000_000}
    record_session(tmp_path, "in-log", {**start, "model": "gpt-4o-mini"}, reply)
    path = record_session(tmp_path, "in-index", start, reply)
    SessionManager().upsert(SessionRecord("in-index", str(path), "p", "gpt-4o-mini"))
    record_session(tmp_path, "nowhere", start, reply)
    expected = {"in-log": ("gpt-4o-mini", price("gpt-4o-mini")),
                "in-index": ("gpt-4o-mini", price("gpt-4o-mini")),
                "nowhere": ("unknown", "N/A")}

    def costs(body: str) -> list[str]:
        return [line.split()[-1] for line in body.splitlines() if "Estimated cost" in line]

    async with running((120, 36)) as (app, pilot):
        for session, (model, cost) in expected.items():
            await submit(pilot, f"/usage {session}")
            assert app.screen._body.startswith(f"{session} · {model}\n")
            assert costs(app.screen._body) == [cost]
            await pilot.press("q")
            await pilot.pause()
        await submit(pilot, "/usage all")
        assert sorted(costs(app.screen._body)) == sorted(cost for _, cost in expected.values())
        await pilot.press("q")
        await pilot.pause()
        await submit(pilot, "/usage models")
        assert price("gpt-4o") not in app.screen._body


# ---------------------------------------------------------------- names with brackets


@pytest.mark.anyio
async def test_brackets_in_names_and_messages_stay_visible(monkeypatch, tmp_path) -> None:
    # With an address of its own a model needs no key, and the status bar shows its name.
    save_store(active="m", profiles=[
        ModelProfile(name="m"), ModelProfile(name="qwen[red]4b", base_url="http://127.0.0.1:1/v1")])
    record_session(tmp_path, "s[bold]1", {"event": "start", "problem_id": "p"})
    async with running((120, 36), notifications=True) as (app, pilot):
        app._switch_model("qwen[red]4b")
        app._switch_session("s[bold]1")
        app.notify("cannot read /tmp/[draft]/x.json", severity="error")
        await wait_until(pilot, lambda: "/tmp/[draft]/x.json" in shown(app))
        assert "qwen[red]4b" in log_text(app)
        assert "s[bold]1" in log_text(app)
        assert "qwen[red]4b" in shown_in(app, "#status-bar")
        await app.push_screen(screens.ModelsScreen())
        await wait_until(pilot, lambda: "qwen[red]4b" in shown_in(app, "#models-list"))


# ---------------------------------------------------------------- leaderboard


@pytest.mark.anyio
async def test_leaderboard_ranks_by_share_and_accepts_partial_entries(monkeypatch, tmp_path) -> None:
    (tmp_path / "leaderboard.json").write_text(json.dumps([
        {"name": "large", "score": 60, "total": 100,
         "tiers": {"hard": {"proved": 5, "total": 40}, "trivial": {"proved": 20, "total": 20}}},
        {"name": "small [beta]", "score": 9, "total": 10, "tiers": {"easy": {"proved": 9}}},
        {"name": "stopped", "score": 70, "tiers": {"medium": None}},
        "not an entry",
        {},
    ]))
    monkeypatch.setattr("agent.tui.REPO", tmp_path)
    async with running((120, 36)) as (app, pilot):
        await app.push_screen(screens.LeaderboardScreen())
        await wait_until(pilot, lambda: "small [beta]" in shown(app))
        table = app.screen.query_one(DataTable)
        headers = [str(column.label) for column in table.ordered_columns]
        assert headers == ["#", "name", "share", "trivial", "easy", "medium", "hard",
                           "solved", "date"]
        text = shown(app)
        order = [text.index(name) for name in ("small [beta]", "large", "stopped")]
        assert order == sorted(order)
        assert "90%" in text and "60%" in text


# ---------------------------------------------------------------- trust, sign-in


@pytest.mark.anyio
@pytest.mark.parametrize(("trust", "names"), [("never", ["mine"]), ("always", ["mine", "theirs"])])
async def test_project_prompts_load_only_when_trusted(monkeypatch, tmp_path, trust, names) -> None:
    project = tmp_path / "project"
    for folder, name in ((tmp_path / "config" / "prompts", "mine"),
                         (project / ".prover" / "prompts", "theirs")):
        folder.mkdir(parents=True)
        (folder / f"{name}.md").write_text(f"theorem {name} : {{{{ arguments }}}} := by sorry")
    monkeypatch.chdir(project)
    monkeypatch.setenv("PROVER_TRUST", trust)
    async with running() as (app, pilot):
        app.action_prompts()
        await pilot.pause()
        assert [template.name for template in app.screen._templates] == names
        app.pop_screen()
        await pilot.pause()
        started: list[dict] = []
        app._start_run = started.extend
        await submit(pilot, "/theirs 1 = 1")
        assert bool(started) is ("theirs" in names)


@pytest.mark.anyio
@pytest.mark.parametrize(("provider", "target"), [
    ("openai-codex", "agent.oauth.codex.login_openai_codex"),
    ("anthropic", "agent.oauth.anthropic.login_anthropic"),
    ("github-copilot", "agent.oauth.github_copilot.login_github_copilot"),
])
async def test_sign_in_shows_where_to_go(monkeypatch, provider, target) -> None:
    url = "https://auth.example.test/device?state=" + "a1" * 60

    def tell(prompt_callback) -> None:
        prompt_callback(OAuthPrompt(kind="url", text="Open this page [code AB-12]", url=url))
        prompt_callback(OAuthPrompt(kind="wait", text="Waiting for sign-in"))

    async def login_async(prompt_callback=None, **_):
        tell(prompt_callback)

    def login(prompt_callback=None, **_):
        tell(prompt_callback)

    monkeypatch.setattr(target, login if provider == "openai-codex" else login_async)
    async with running() as (app, pilot):
        app.query_one(TabbedContent).active = "tab-goals"
        app._login_provider(provider)
        await wait_until(pilot, lambda: "Waiting" in log_text(app))
        assert "Open this page [code AB-12]" in log_text(app)
        assert url in log_text(app)
        assert app.query_one(TabbedContent).active == "tab-log"

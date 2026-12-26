"""The Textual dashboard app (extracted from the former ``agent/tui.py``).

``ProverApp`` is the interactive proof-agent dashboard: problem browser, live
proof watch, slash-command bar, model/theme/session managers. Proof-run and
event-rendering logic lives in ``agent.tui.handlers.ProverRunMixin`` (mixed in
here); the modal screens live in ``agent.tui.screens``; styling is in
``agent/tui/app.tcss`` loaded via ``CSS_PATH``.
"""

from __future__ import annotations

import atexit
import json
import os
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from rich.cells import cell_len
from rich.markup import escape
from rich.text import Text
from textual import events, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.reactive import Reactive
from textual.widgets import (
    Footer,
    Input,
    ListView,
    RichLog,
    Static,
    TabbedContent,
    TabPane,
)

from agent import session as sess
from agent.autocomplete import CompletionState, build_completion_state
from agent.commands import CommandResult, create_default_command_registry
from agent.models import ModelProfile
from agent.session_manager import SessionManager
from agent.terminal_notification import TerminalNotificationController
from agent.terminal_title import TerminalTitleController
from agent.themes import (
    TuiTheme,
    ansi_colors,
    available_tui_theme_names,
    get_tui_theme,
    load_custom_themes,
    textual_theme_variables,
    theme_css_variables,
)
from agent.tui import MAX_WORKERS, load_problems
from agent.tui.handlers import ProverRunMixin, is_lean_statement
from agent.tui.screens import (
    ConfirmScreen,
    LeaderboardScreen,
    MessageScreen,
    ModelsScreen,
    PromptsScreen,
    ProveScreen,
    ReplayScreen,
    SessionsScreen,
    SettingsScreen,
    TrustScreen,
    WorkersScreen,
    save_models,
)
from agent.tui_render import (
    WORDMARK,
    PaneDivider,
    ProblemRow,
    PromptInput,
    SelectableRichLog,
)
from agent.tui_settings import (
    TuiSettings,
    load_tui_settings,
    resolved_theme,
    save_tui_settings,
    tui_settings_path,
)

if TYPE_CHECKING:
    from agent.oauth.types import OAuthPrompt
    from agent.session_manager import SessionRecord
    from agent.session_usage import SessionUsage


class _CommandView:
    """The app as slash-command handlers see it (commands.CommandSession).

    They ask `is_running` for the proof run. On the app itself that name belongs
    to Textual ("the event loop is up"): overriding it there silences Textual's
    signals, which left the footer without keys.
    """

    def __init__(self, app: ProverApp) -> None:
        self._app = app

    @property
    def is_running(self) -> bool:
        return self._app._run_active

    def __getattr__(self, name: str) -> Any:
        return getattr(self._app, name)


class ProverApp(ProverRunMixin, App):
    """Interactive proof agent dashboard."""

    TITLE = WORDMARK
    CSS_PATH: ClassVar[str] = "app.tcss"
    # Worker count for parallel proof runs (Textual Reactive: assignment
    # centralizes the value; callers still refresh the status bar explicitly).
    n_workers: Reactive[int] = 1
    # Letter keys act on the problem list: a focused input types them instead,
    # and check_action() then leaves them out of the footer.
    BINDINGS: ClassVar[list[Binding]] = [
        Binding("tab,ctrl+space", "complete_prompt", "Complete", priority=True),
        Binding("p", "prove_selected", "Prove"),
        Binding("c", "custom_prove", "Custom"),
        Binding("r", "run_all", "Run all"),
        Binding("s", "stop", "Stop"),
        Binding("/", "focus_search", "Search"),
        Binding("v", "sessions", "Sessions"),
        Binding("l", "leaderboard", "Board"),
        Binding("question_mark", "show_hotkeys", "Keys", key_display="?"),
        Binding("q", "quit_app", "Quit"),
        Binding("escape", "blur_search", "Problem list"),
        Binding("ctrl+k", "open_command_palette", "Commands", show=False),
        Binding("ctrl+e", "edit_queued_message", "Edit queued", show=False),
        Binding("ctrl+r", "reload", "Reload", show=False),
        Binding("w", "set_workers", "Workers", show=False),
        Binding("m,ctrl+o", "open_models", "Models", show=False),
        Binding("enter", "inspect_problem", "Inspect", show=False),
        Binding("y", "copy_statement", "Copy stmt", show=False),
        Binding("space", "vim_queue", "Queue", show=False),
        Binding("j", "vim_down", "Down", show=False),
        Binding("k", "vim_up", "Up", show=False),
        Binding("0", "vim_home", "Home", show=False),
        Binding("G", "vim_end", "End", show=False),
    ]
    LETTER_ACTIONS: ClassVar[frozenset[str]] = frozenset({
        "prove_selected", "custom_prove", "run_all", "stop", "focus_search",
        "sessions", "leaderboard", "show_hotkeys", "quit_app",
    })
    COMPLETION_ROWS = 8

    def __init__(
        self,
        parallel: int = 1,
        tui_settings: TuiSettings | None = None,
        extension_runtime: Any = None,
    ) -> None:
        super().__init__()
        self.problems: list[dict] = []
        self._filtered_problems: list[dict] = []
        self._search_text: str = ""
        self._total_problems_in_file: int = 0
        self.n_workers = min(max(parallel, 1), MAX_WORKERS)
        self.tui_settings = tui_settings or load_tui_settings()
        self.extension_runtime = extension_runtime
        self._supports_pyperclip: bool | None = None
        self._terminal_title = TerminalTitleController()
        # Reset the tab title even if the process dies abnormally (the Textual
        # on_unmount restore only runs on graceful shutdown).
        atexit.register(self._terminal_title.restore)
        self._active_session_id: str | None = None
        self._custom_seq = 0
        self._queued_prompts: list[str] = []
        # Prompt-bar input history for up/down recall (bounded, disk-backed).
        self._prompt_history: list[str] = self._load_prompt_history()
        self._history_index: int | None = None
        self._history_draft: str = ""
        self._completions = CompletionState()
        self._completion_chosen = False  # an arrow key picked it, so enter takes it
        self._prompts_trusted = False
        self._statement_draft = ""  # a theorem typed in the editor but not submitted
        # The outcome of each problem tried in this session, by id. What is left to
        # run and every number shown come from here, also when the list is filtered.
        self.outcomes: dict[str, str] = {}
        self.command_registry = create_default_command_registry()
        self._live_tokens: int = 0
        self._live_cost: float = 0.0
        self.lean_only = False
        self._status_model: str = self._model_label
        self._run_active: bool = False
        self._stop_flag: bool = False
        self._last_proof = ""      # for /steps
        self._compact_warning_shown: set[str] = set()  # track per-session
        mode = os.environ.get("PROVER_NOTIFICATION", self.tui_settings.notification)
        self._terminal_notification = TerminalNotificationController(mode)

    def get_theme_variables(self) -> dict[str, str]:
        """CSS variables from the active theme (tau's get_theme_variable_defaults)."""
        return theme_css_variables(self.resolved_theme)

    @property
    def resolved_theme(self) -> TuiTheme:
        """Active theme with tau-dark fallback (tau's TuiSettings.resolved_theme)."""
        try:
            return get_tui_theme(self.tui_settings.theme)
        except KeyError:
            return get_tui_theme("prover-dark")

    def _apply_saved_theme(self) -> None:
        """Apply the saved theme, honoring the PROVER_THEME env override.

        ``resolved_theme()`` (agent.tui_settings) prefers PROVER_THEME when
        set; using it here fixes the env override being silently ignored.
        """
        with suppress(Exception):
            self.theme = resolved_theme(self.tui_settings)

    def watch_theme(self, name: str) -> None:
        """Show the terminal color names used in log lines in the theme's own colors."""
        with suppress(KeyError):
            palette = get_tui_theme(name)
            if palette.dark:
                self.ansi_theme_dark = ansi_colors(palette)
            else:
                self.ansi_theme_light = ansi_colors(palette)

    def notify(self, message: str, *, title: str = "", severity: Any = "information",
               timeout: float | None = None, markup: bool = False) -> None:
        """Messages quote names, paths and errors, so brackets in them stay text."""
        super().notify(message, title=title, severity=severity, timeout=timeout, markup=False)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Offer only the keys that do something where the focus is now."""
        typing = isinstance(self.screen_stack[0].focused, Input)
        if action == "complete_prompt":
            return self._completions.active and isinstance(self.focused, PromptInput)
        if action == "blur_search":
            return typing
        if action == "stop" and not self._run_active:
            return False
        return not (typing and action in self.LETTER_ACTIONS)

    def _register_prover_themes(self) -> None:
        """Register every available theme with Textual's theme system."""
        from textual.theme import Theme

        load_custom_themes()
        for name in available_tui_theme_names():
            palette = get_tui_theme(name)
            css_vars = textual_theme_variables(palette)
            self.register_theme(Theme(
                name=name,
                primary=palette.accent,
                secondary=palette.border,
                accent=palette.accent,
                warning=palette.warn,
                error=palette.error,
                success=palette.success,
                foreground=palette.screen_text,
                background=palette.screen_background,
                surface=palette.chrome_background,
                panel=palette.sidebar_background,
                dark=palette.dark,
                variables=css_vars,
            ))
        active_name = resolved_theme(self.tui_settings)
        try:
            self.dark = get_tui_theme(active_name).dark
        except KeyError:
            self.dark = self.resolved_theme.dark

    # ------------------------------------------------------ CommandSession protocol

    @property
    def model(self) -> str:
        from agent import llm

        return llm.model()

    @property
    def _model_label(self) -> str:
        """The model as the user should see it: without a key there is none to ask."""
        from agent import llm

        if self.proof_steps == 0:
            return "Lean only"
        return "no model" if llm.missing_key(self.model) else self.model

    @property
    def proof_steps(self) -> int:
        """The process-wide no-model option always wins over a session choice."""
        from agent.provider_config import models_disabled

        from .setup import active_route

        return 0 if self.lean_only or models_disabled() or active_route() is None else 20

    @property
    def session_dir(self) -> Path:
        return sess.sessions_dir()

    @property
    def session_ids(self) -> list[str]:
        return [sp.stem for sp in sess.list_sessions()]

    @property
    def current_session_id(self) -> str | None:
        """The most recently updated recorded session (tau's active session),
        or the explicitly live-switched one when set."""
        if self._active_session_id is not None:
            if any(sp.stem == self._active_session_id for sp in sess.list_sessions()):
                return self._active_session_id
            self._active_session_id = None  # switched session was deleted
        sessions = sess.list_sessions()
        return sessions[0].stem if sessions else None

    @property
    def session_manager(self) -> SessionManager:
        return SessionManager()

    @property
    def problems_total(self) -> int:
        return len(self.problems)

    @property
    def max_workers(self) -> int:
        return MAX_WORKERS

    @property
    def thinking_level(self) -> str:
        from agent import thinking as thinking_mod

        return self.tui_settings.thinking_level or thinking_mod.thinking_level_from_env()

    def compose(self) -> ComposeResult:
        yield Static(Text.assemble((WORDMARK, "bold blue"), ("  Lean 4 proof agent", "dim")),
                     id="top-bar")
        with Horizontal(id="main"):
            with Vertical(id="problems"):
                yield Input(placeholder="name, statement or tier, then enter", id="search-bar")
                yield ListView(id="problems-list")
                yield Static("", id="problems-hint")
            yield PaneDivider("⋮", id="pane-divider")
            with Vertical(id="side"), TabbedContent(initial="tab-log"):
                for name in ("log", "goals", "errors", "proof"):
                    with TabPane(name.capitalize(), id=f"tab-{name}"):
                        yield SelectableRichLog(id=name, markup=True)
        with Vertical(id="prompt-box"):
            yield Static("", id="prompt-completions")
            yield PromptInput(placeholder="a Lean theorem to prove, or / for commands", id="prompt")
        yield Static("", id="status-bar")
        yield Footer(show_command_palette=False, compact=True)

    def on_mount(self) -> None:
        self._register_prover_themes()
        self._apply_saved_theme()
        self.query_one("#search-bar", Input).border_title = "search"
        self.query_one("#prompt", PromptInput).border_title = "prompt"
        self._refresh_status()
        self._apply_thinking_level()
        self._sync_terminal_title()
        self.query_one("#problems-list", ListView).focus()  # the letter keys work at once
        mode = os.environ.get("PROVER_TRUST", "always")
        self._trust_summary = None
        self._trust_resolution = None
        self.run_worker(self._mount_trust_flow(mode), name="project-trust")

    def on_resize(self) -> None:
        self.query_one(PaneDivider).fit()
        self._refresh_status()

    # -------------------------------------------------------------- search

    def action_focus_search(self) -> None:
        """Focus the search bar (/)."""
        self.query_one("#search-bar", Input).focus()

    def action_blur_search(self) -> None:
        """Escape: close the command list, or else leave the input for the problem list."""
        if self._completions.active:
            self._hide_completions()
        else:
            self.query_one("#problems-list", ListView).focus()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        """Enter on a problem opens the inspect modal (ListView consumes enter)."""
        self.action_inspect_problem()

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "search-bar":
            await self._filter_problems(event.value)
            if self._active_pool():
                self.query_one("#problems-list", ListView).focus()
            return
        if event.input.id != "prompt":
            return
        text = event.value.strip()
        if self._completion_chosen and self._completions.active:
            self.action_complete_prompt()
            text = event.input.value.strip()
            if self._takes_arguments(text):
                return
        self._hide_completions()
        self.clear_notifications()  # messages about earlier input would cover what opens now
        # Text that could not be used stays in the prompt, ready to be corrected.
        if text and self._submit_prompt(text):
            self._remember_prompt(text)
            event.input.clear()

    def _takes_arguments(self, text: str) -> bool:
        """Whether a completed command still waits for something to be typed."""
        name = text.removeprefix("/")
        return any(name in (command.name, *command.aliases)
                   and any(mark in command.usage for mark in "[<")
                   for command in self.command_registry.list_commands())

    def _submit_prompt(self, text: str) -> bool:
        """Act on submitted text. Returns False when it could not be used."""
        statement = text
        name = text.split()[0]
        argument = text.removeprefix(name).strip()
        if name == "/prove" and self._run_active and is_lean_statement(argument):
            statement = argument  # the command refuses during a run; queue it instead
        elif text.startswith("/"):
            try:
                result = self.command_registry.execute(_CommandView(self), text)
                if result.handled:
                    self._apply_command(result, title=name.removeprefix("/"))
                    return True
                # Not a command: maybe a prompt template (commands take precedence).
                from agent.prompt_templates import expand_prompt_template_command

                expanded = expand_prompt_template_command(text, self._prompt_templates())
            except Exception:  # noqa: BLE001 — command isolation boundary
                # A command handler that raises (file/session I/O, etc.) must
                # never tear down the Textual app — surface it and continue.
                import traceback

                self._log(f"[red]command error:[/red] {escape(traceback.format_exc())}")
                self.notify("Command failed — see the log for details", severity="error")
                return False
            if expanded is None:
                self.notify(result.message or f"Unknown command: {name}", severity="warning")
                return False
            statement = expanded.strip()
            if not is_lean_statement(statement):
                self._log(f"[bold]{escape(name)}[/bold] expands to:\n{escape(statement)}")
                self.notify("The template does not give a Lean statement. The log shows its text.",
                            title="Still in the prompt", severity="warning")
                return False
        elif not is_lean_statement(text):
            self.notify("This is not a Lean statement. Start it with theorem, lemma or example, "
                        "for example: theorem t : 1 + 1 = 2 := by sorry\n"
                        "`prover formalize` turns a sentence into Lean.",
                        title="Still in the prompt", severity="warning", timeout=10)
            return False
        if self._run_active:
            # A run is going: prove it afterwards (tau's queue_follow_up).
            self._queued_prompts.append(statement)
            self._log(f"[dim]queued:[/dim] {escape(statement[:60])}")
            self.notify(f"Queued ({len(self._queued_prompts)} pending). "
                        "ctrl+e to edit the last one back.")
            return True
        self._prove_statement(statement)
        return True

    def _remember_prompt(self, text: str) -> None:
        """Record a submission for up/down recall (no repeats, bounded, saved)."""
        self._history_index = None
        self._history_draft = ""
        if self._prompt_history and self._prompt_history[-1] == text:
            return
        self._prompt_history.append(text)
        del self._prompt_history[:-50]
        self._save_prompt_history()

    def _prompt_templates(self) -> list:
        """The user's prompt templates, and the project's own once it is trusted."""
        from agent.prompt_templates import load_prompt_templates, prompt_templates_dirs

        dirs = prompt_templates_dirs()
        return load_prompt_templates(dirs if self._prompts_trusted else dirs[:1])

    async def _filter_problems(self, query: str) -> None:
        """Filter problems by query and render the list."""
        self._search_text = query.strip().lower()
        if not self._search_text:
            self._filtered_problems = []
            await self._render_problem_list(self.problems)
            return
        q = self._search_text
        results = [
            p for p in self.problems
            if q in p.get("id", "").lower()
            or q in p.get("statement", "").lower()
            or q in p.get("difficulty", "").lower()
        ]
        self._filtered_problems = results
        await self._render_problem_list(results)
        self._log(f"[dim]found {len(results)} problems matching '{escape(query)}'[/dim]")

    async def _render_problem_list(self, problems: list[dict]) -> None:
        """Render the problem list ListView."""
        list_view = self.query_one("#problems-list", ListView)
        # ListView.clear() removes ListItem children asynchronously; await it
        # so re-filters never leave stale rows behind the new ones. Hints live
        # in a separate Static so the list stays a pure List<ProblemRow> and
        # ListView indices map 1:1 onto the filtered pool.
        await list_view.clear()
        self._refresh_status()
        hint = self.query_one("#problems-hint", Static)
        if not problems:
            hint.update("[dim]No problem matches. Press / to search again, "
                        "or c to write your own theorem.[/dim]" if self._search_text else
                        "[dim]No problems loaded. Press c to write your own theorem.[/dim]")
            hint.display = True
            return
        if len(problems) > 100:  # cap at 100 for performance
            hint.update(f"[dim]{len(problems) - 100} more: search to find them[/dim]")
            hint.display = True
        else:
            hint.display = False
        for p in problems[:100]:
            list_view.append(ProblemRow(p))
        # Give the list a cursor so enter (ListView.Selected) fires inspect.
        list_view.index = 0

    # --------------------------------------------------------------- vim nav

    def action_vim_down(self) -> None:
        """Move cursor down in problem list (j)."""
        list_view = self.query_one("#problems-list", ListView)
        count = len(list_view.children)
        if not count:
            return
        idx = list_view.index
        if idx is None:
            list_view.index = 0
        elif idx < count - 1:
            list_view.index = idx + 1

    def action_vim_up(self) -> None:
        """Move cursor up in problem list (k)."""
        list_view = self.query_one("#problems-list", ListView)
        if not list_view.children:
            return
        idx = list_view.index
        if idx is not None and idx > 0:
            list_view.index = idx - 1

    def action_vim_home(self) -> None:
        """Jump to top of problem list (0)."""
        list_view = self.query_one("#problems-list", ListView)
        if list_view.children:
            list_view.index = 0

    def action_vim_end(self) -> None:
        """Jump to bottom of problem list (G)."""
        list_view = self.query_one("#problems-list", ListView)
        if list_view.children:
            list_view.index = len(list_view.children) - 1

    def action_vim_queue(self) -> None:
        """Queue the selected problem for proof (space)."""
        list_view = self.query_one("#problems-list", ListView)
        idx = list_view.index
        pool = self._active_pool()
        if idx is None or idx >= len(pool):
            return
        problem = pool[idx]
        self._log(f"[dim]queued: {escape(str(problem['id']))}[/dim]")
        if not self._run_active:
            self._start_run([problem])
        else:
            self._queued_prompts.append(problem["statement"])
        self.notify(f"Queued: {problem['id']}")

    def action_open_models(self) -> None:
        """Open model profiles manager (m or Ctrl+O)."""
        self.action_models()

    def _apply_thinking_level(self) -> None:
        """Let the level chosen in the TUI, if any, win over the configured one."""
        from agent import thinking as thinking_mod

        if self.tui_settings.thinking_level:
            thinking_mod.set_thinking_level(self.tui_settings.thinking_level)
        else:
            thinking_mod.clear_thinking_level()

    async def _mount_trust_flow(self, mode: str) -> None:
        """Resolve project-input trust for the repo (tau parity; the TUI
        defaults to always so headless/tests are unaffected, and
        PROVER_TRUST=ask enables the interactive modal)."""
        self._register_prover_themes()
        self._apply_saved_theme()
        self._trust_summary, self._trust_resolution = (
            await self._resolve_project_trust(mode)
        )
        self._prompts_trusted = await self._resolve_prompts_trust(mode)
        if not self._trust_resolution or not self._trust_resolution.trusted:
            self.problems = []
            self._filtered_problems = []
            self._log("[red]project inputs untrusted — problems not loaded; "
                      "set PROVER_TRUST=always to allow[/red]")
            self._emit_reload_summary(problems=0)
            return
        try:
            self.problems = load_problems()
        except ValueError as exc:
            self.problems = []
            self._filtered_problems = []
            self._log(f"[red]{escape(str(exc))}[/red]")
            self._emit_reload_summary(problems=0)
            return
        self._total_problems_in_file = len(self.problems)
        self._filtered_problems = list(self.problems)
        if not self.problems:
            self._filtered_problems = []
            self._log("[dim]benchmark/problems.json not found. Press c to write your own "
                      "theorem.[/dim]")
            await self._render_problem_list([])
            self._emit_reload_summary(problems=0)
            return
        # Render the full problem browser up front so p/space/r all act on a
        # visible list (a search then narrows it). Previously the list stayed
        # empty until the user searched, which left p proving an invisible
        # problem and space/r silently no-oping.
        await self._render_problem_list(self.problems)
        self._refresh_status()
        self._log(f"[bold cyan]{escape(self._model_label)}[/bold cyan] · {len(self.problems)} problems")
        if self._model_label != self.model:
            self._log("[dim]Lean's own automation works without one. Press[/dim] [bold blue]m[/bold blue] "
                      "[dim]to choose a model for the rest.[/dim]")
        if not hasattr(self, "_reload_before"):  # a reload reports what changed instead
            for key, what in (("p", "prove the marked problem"), ("/", "search the problems"),
                              ("c", "write your own theorem"), ("?", "all keys")):
                self._log(f"[bold blue]{key}[/bold blue] [dim]{what}[/dim]")
        self._emit_reload_summary(problems=len(self.problems))

    def _emit_reload_summary(self, problems: int) -> None:
        """Log a Pi-style before/after resource reload summary (tau parity)."""
        from agent.reload import (
            ReloadSnapshot,
            build_reload_summary,
            take_reload_snapshot,
        )

        before = getattr(self, "_reload_before", None)
        if not isinstance(before, ReloadSnapshot):
            return
        after = take_reload_snapshot()
        after = replace(after, problems=problems)
        summary = build_reload_summary(before, after)
        self._log(f"reload: {summary.render()}")

    async def _resolve_prompts_trust(self, mode: str) -> bool:
        """Whether `.prover/prompts` of the current folder may load.

        Those files come from the folder the TUI was started in, which is often
        not the folder the problems come from, so it needs its own decision.
        """
        import agent.tui as _tui

        resolution = self._trust_resolution
        if Path.cwd().resolve() != Path(_tui.REPO).resolve():
            _, resolution = await self._resolve_project_trust(mode, Path.cwd())
        return bool(resolution and resolution.trusted)

    async def _resolve_project_trust(self, mode: str, folder: Path | None = None):
        """Resolve project-input trust, by default for the repo (tau parity; the
        TUI defaults to always so headless/tests are unaffected, and
        PROVER_TRUST=ask enables the interactive modal)."""
        from agent.project_trust import (
            ProjectTrustCoordinator,
            ProjectTrustStore,
            format_trust_diagnostic,
        )

        async def ask(request):
            return await self.push_screen_wait(
                TrustScreen(request)
            ) if self._trust_user_visible() else None

        if mode == "ask":
            default = "ask"
            interactive = self._trust_user_visible()
        else:
            default = "always" if mode == "always" else "never"
            interactive = False
        store = ProjectTrustStore()
        try:
            import agent.tui as _tui

            summary, resolution = await ProjectTrustCoordinator(store).resolve(
                folder or _tui.REPO, default=default, interactive=interactive, prompt=ask
            )
        except Exception as exc:  # noqa: BLE001 - trust must never crash the TUI
            self._log(f"[red]project trust failed closed: {escape(str(exc))}[/red]")
            summary, resolution = None, None
        if summary is not None and resolution is not None and mode != "always":
            self._log(f"[dim]{escape(format_trust_diagnostic(summary, resolution))}[/dim]")
        return summary, resolution

    def _trust_user_visible(self) -> bool:
        """Whether an interactive trust prompt can reach the user."""
        try:
            return bool(os.environ.get("TERM") or os.environ.get("PROVER_TRUST") == "ask")
        except Exception:  # noqa: BLE001
            return False

    @property
    def counts(self) -> dict[str, int]:
        """How many problems ended how. Trying one again does not count it twice."""
        ended = list(self.outcomes.values())
        return {status: ended.count(status) for status in ("proved", "failed", "stopped")}

    def _status_parts(self) -> list[tuple[str, str]]:
        """(text, style) of each status item, the most important first."""
        proved, failed, stopped = self.counts.values()
        parts = [
            ("proving", "bold blue") if self._run_active else ("idle", ""),
            (self._status_model, ""),
            (f"proved {proved}", "bold green" if proved else ""),
            (f"failed {failed}", "bold red" if failed else ""),
            (f"remaining {len(self._not_proved_yet())}", ""),
            (f"workers {self.n_workers}", ""),
        ]
        if stopped:
            parts.insert(4, (f"stopped {stopped}", ""))
        if self.thinking_level != "off":
            parts.append((f"thinking {self.thinking_level}", ""))
        if self._live_tokens > 0:
            parts.append((f"{self._live_tokens:,} tokens", ""))
        if self._live_cost > 0:
            parts.append((f"${self._live_cost:.4f}", ""))
        return parts

    def _status_text(self) -> str:
        return " · ".join(text for text, _ in self._status_parts())

    def _refresh_model_cache(self) -> None:
        """Re-read the active model name into the status bar (cheap, on demand)."""
        self._status_model = self._model_label
        self._refresh_status()

    def _refresh_status(self) -> None:
        bar = self.query_one("#status-bar", Static)
        parts = self._status_parts()
        room = bar.content_region.width or self.size.width - 2
        # Leave out what does not fit instead of cutting the last item in half.
        while len(parts) > 2 and cell_len(" · ".join(text for text, _ in parts)) > room:
            parts.pop()
        bar.update(Text(" · ").join(Text(text, style) for text, style in parts))

    def _log(self, msg: str) -> None:
        self.query_one("#log", RichLog).write(msg)

    # ------------------------------------------------------------- slash commands

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "prompt":
            return
        recalled = (self._history_index is not None
                    and event.value == self._prompt_history[self._history_index])
        if recalled:  # keep up/down on the history while stepping through it
            self._hide_completions()
        else:
            self._refresh_completions(event.input.value)

    def _refresh_completions(self, text: str) -> None:
        if not text.lstrip().startswith("/"):
            self._hide_completions()
            return
        self._completions = build_completion_state(
            self.command_registry, text, session_ids=self.session_ids, max_items=100
        )
        self._completion_chosen = False
        self._show_completions()

    def _show_completions(self) -> None:
        """List the matches; `▸` marks the one that tab inserts."""
        items = self._completions.items or []
        widget = self.query_one("#prompt-completions", Static)
        widget.styles.display = "block" if items else "none"
        self.refresh_bindings()
        if not items:
            return
        rows = self.COMPLETION_ROWS
        first = min(max(0, self._completions.index - rows + 2), max(0, len(items) - rows))
        width = max(len(item.text) for item in items)
        lines = []
        for number, item in enumerate(items[first:first + rows], first):
            marked = number == self._completions.index
            lines.append(Text.assemble(
                ("▸ " if marked else "  ", "bold blue"),
                (item.text.ljust(width), "bold blue" if marked else ""),
                "  ", (item.description, "" if marked else "dim"),
            ))
        if len(items) > rows:
            lines.append(Text(f"  {self._completions.index + 1} of {len(items)}", style="dim"))
        widget.update(Text("\n").join(lines))

    def _hide_completions(self) -> None:
        self._completions.clear()
        self._completion_chosen = False
        self._show_completions()

    def action_complete_prompt(self) -> None:
        """Insert the marked command or session id (tab, ctrl+space)."""
        choice = self._completions.current
        if choice is None:
            return
        prompt = self.query_one("#prompt", Input)
        if choice.kind == "session":
            command, _, _ = prompt.value.strip().partition(" ")
            text = f"{command} {choice.text}"
        else:
            text = choice.text + " "
        with prompt.prevent(Input.Changed):
            prompt.value = text
        prompt.cursor_position = len(text)
        self._hide_completions()

    def action_open_command_palette(self) -> None:
        """Ctrl+k: open the slash-command palette in the prompt (tau parity)."""
        prompt = self.query_one("#prompt", Input)
        prompt.focus()
        prompt.value = "/"
        prompt.cursor_position = len(prompt.value)
        self._refresh_completions(prompt.value)

    def action_edit_queued_message(self) -> bool:
        """Ctrl+e: move the latest queued prompt back into the input (tau parity)."""
        if not self._queued_prompts:
            return False
        prompt = self.query_one("#prompt", Input)
        if prompt.value.strip():
            return False
        prompt.value = self._queued_prompts.pop()
        prompt.cursor_position = len(prompt.value)
        self._log("[dim]edited queued prompt back into input[/dim]")
        return True

    def _history_path(self) -> Path:

        return tui_settings_path().parent / "history.json"

    def _load_prompt_history(self) -> list[str]:
        """Load the disk-backed prompt history (bounded, best-effort)."""
        try:
            data = json.loads(self._history_path().read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [str(x) for x in data][-50:]
        except (json.JSONDecodeError, OSError, TypeError):
            pass
        return []

    def _save_prompt_history(self) -> None:
        """Persist the prompt history so it survives restarts."""
        try:
            path = self._history_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(self._prompt_history, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError:
            pass

    def _history_back(self) -> None:
        """Recall an earlier prompt-bar submission (up)."""
        if not self._prompt_history:
            return
        prompt = self.query_one("#prompt", PromptInput)
        if self._history_index is None:
            self._history_draft = prompt.value
            self._history_index = len(self._prompt_history) - 1
        elif self._history_index > 0:
            self._history_index -= 1
        prompt.value = self._prompt_history[self._history_index]
        prompt.cursor_position = len(prompt.value)

    def _history_forward(self) -> None:
        """Move toward the newest submission (down), restoring the draft at the end."""
        prompt = self.query_one("#prompt", PromptInput)
        if self._history_index is None:
            return
        self._history_index += 1
        if self._history_index >= len(self._prompt_history):
            self._history_index = None
            prompt.value = self._history_draft
        else:
            prompt.value = self._prompt_history[self._history_index]
        prompt.cursor_position = len(prompt.value)

    def on_key(self, event: events.Key) -> None:
        """Up/down in the prompt: choose a completion while the list is open,
        otherwise recall earlier submissions."""
        if event.key not in ("up", "down") or not isinstance(self.focused, PromptInput):
            return
        event.stop()
        if self._completions.active:
            step = self._completions.previous if event.key == "up" else self._completions.next
            step()
            self._completion_chosen = True
            self._show_completions()
        elif event.key == "up":
            self._history_back()
        else:
            self._history_forward()

    def _new_session(self) -> None:
        """Start fresh: reset statuses, counts and panels (tau's _new_session)."""
        self.outcomes = {}
        self._live_tokens = 0
        self._live_cost = 0.0
        self._compact_warning_shown = set()
        self._custom_seq = 0
        self._queued_prompts = []
        self._active_session_id = None
        for row in self.query(ProblemRow):
            row.set_status("pending")
        for wid in ("#log", "#goals", "#errors", "#proof"):
            widget = self.query_one(wid)
            if hasattr(widget, "clear"):
                widget.clear()
        self._refresh_status()
        self._sync_terminal_title()
        self._log("[bold]── new session[/bold] — statuses reset")

    def _request_compaction(self, instructions: str | None) -> None:
        """Manual compaction request. The loop compacts deterministically on its
        own, so from the dashboard this is informational (tau's compact flag)."""
        if self._run_active:
            self._log("[dim]compaction: waiting for the active run "
                      "(auto-compaction is already active inside the loop)[/dim]")
            return
        msg = ("History compaction is automatic inside prove(): after 18 turns, "
               "old attempts fold into a failed-attempts summary.")
        if instructions:
            msg = f"{msg}\n(per-run instructions: {instructions})"
        self._show_command_message(msg)

    def _rename_session(self, session_id: str, title: str) -> None:
        """Apply a /name rename to a recorded session (tau's touch_session)."""
        record = SessionManager().rename(session_id, title)
        if record is None:
            self.notify(f"Session not found: {session_id}", severity="error")
        else:
            self._log(f"session [cyan]{escape(session_id)}[/cyan] renamed to "
                      f"[bold]{escape(title)}[/bold]")

    def _apply_command(self, result: CommandResult, title: str = "") -> None:
        """Apply a CommandResult's flags (tau's TUI dispatch order)."""
        if result.message:
            if "\n" in result.message:
                self._show_command_message(result.message, title)
            else:
                self.notify(result.message)
        if result.clear_requested:
            self.query_one("#log", RichLog).clear()
        if result.stop_requested:
            self.action_stop(notify=not result.message)
        if result.run_requested:
            self.action_run_remaining()
        if result.prove_requested:
            if result.prove_statement:
                self._prove_statement(result.prove_statement)
            else:
                self.action_custom_prove()
        if result.workers_requested is not None:
            self.n_workers = result.workers_requested
            self._refresh_status()
        if result.sessions_picker_requested:
            self.action_sessions()
        if result.branch_requested and result.replay_session_id:
            self._branch_run(result.replay_session_id, result.branch_at)
        elif result.replay_session_id:
            self._replay_by_id(result.replay_session_id)
        if result.leaderboard_requested:
            self.action_leaderboard()
        if result.project_file:
            from .project import ProjectScreen

            self.push_screen(ProjectScreen(Path(result.project_file)))
        if result.review_file:
            self.notify("Checking proposed changes with Lean")
            self._review_patch(result.review_file)
        if result.steps_requested:
            self._show_steps()
        if result.prompts_requested:
            self.action_prompts()
        if result.reload_requested:
            self._reload_resources()
        if result.theme:
            self._set_theme(result.theme)
        if result.thinking_level:
            self._set_thinking(result.thinking_level)
        if result.export_requested and result.export_destination:
            self._export_log(result.export_destination)
        if result.usage_requested:
            if result.message:
                self._log(f"[dim]{escape(result.message)}[/dim]")
            self._show_usage(result.usage_session_id)
        if result.new_session_requested:
            self._new_session()
        if result.compact_requested or result.compact_summary is not None:
            self._request_compaction(result.compact_summary)
        if result.rename_requested and result.rename_session_id:
            self._rename_session(result.rename_session_id, result.rename_title or "")
        if result.models_requested:
            self.action_models()
        if result.tree_picker_requested:
            self._show_session_tree()
        if result.fork_requested:
            self._fork_session(result.fork_path)
        if result.set_model_choice:
            self._switch_model(result.set_model_choice, result.set_model_provider)
        if result.switch_session_id:
            self._switch_session(result.switch_session_id)
        if result.login_requested and result.login_provider:
            self._login_provider(result.login_provider)
        if result.logout_requested and result.login_provider:
            self._logout_provider(result.login_provider)
        if result.skills_requested:
            self._show_skills()
        if result.contexts_requested:
            self._show_contexts()
        if result.tools_requested:
            self._show_tools()
        if result.update_check_requested:
            self._check_update()
        if result.permissions_requested:
            self._handle_permissions(result)
        if result.settings_requested:
            self.action_settings()
        if result.local_requested:
            self.action_local()
        if result.exit_requested:
            self.exit()

    # --------------------------------------------------------- tau commands

    def _show_session_tree(self) -> None:
        """/tree — render the current session's event records as a flat tree."""
        current = self.current_session_id
        if current is None:
            self.notify("No recorded session yet — prove something first.", severity="warning")
            return
        records = sess.read_session(self.session_dir / f"{current}.jsonl")
        lines = [f"session {current} ({len(records)} records)", ""]
        for rec in records:
            ev = rec.get("event", "?")
            step = rec.get("step", "")
            extra = ""
            if ev == "result":
                extra = " PROVED" if rec.get("proved") else " failed"
            lines.append(f"  {len(lines) - 1}. {ev}{f' step={step}' if step != '' else ''}{extra}")
        self.push_screen(MessageScreen("session tree", "\n".join(lines[:200])))

    def _fork_session(self, fork_path: str | None) -> None:
        """/fork — re-run the current session from an earlier step
        (prover has no entry tree; fork maps onto /branch <id> <turn>)."""
        current = self.current_session_id
        if current is None:
            self.notify("No recorded session to fork.", severity="warning")
            return
        turn = None
        if fork_path is not None:
            try:
                turn = max(0, int(fork_path))
            except ValueError:
                self.notify("Usage: /fork [step-number]", severity="warning")
                return
        self._branch_run(current, turn)

    def _switch_model(self, name: str, provider: str | None = None) -> bool:
        """/model <name>[@provider] — activate a model profile, optionally bound
        to a named provider's endpoint."""
        from agent import models as models_mod
        from agent.provider_config import models_disabled, provider_config_from_name

        if models_disabled():
            self.notify("Model access is disabled at launch.", severity="warning")
            return False
        if self._run_active:
            self.notify("Wait for the proof run to finish before switching models.", severity="warning")
            return False
        if warning := models_mod.selection_warning(name, provider):
            self.notify(warning, severity="warning")
            return False
        if provider:
            pc = provider_config_from_name(provider)
            if pc is None:
                self.notify(f"No provider named {provider}.", severity="warning")
                return False
            profiles = models_mod.load_profiles()
            existing = next((p for p in profiles if p.name == name), None)
            profile = ModelProfile(
                name=name,
                label=existing.label if existing else "",
                provider=pc.name,
                context_window=(existing.context_window if existing
                                else pc.max_context_window),
                cost_in=existing.cost_in if existing else None,
                cost_out=existing.cost_out if existing else None,
            )
            profiles = [p for p in profiles if p.name != name] + [profile]
            if not save_models(self, active=name, profiles=profiles):
                return False
            self._log(f"model set to [bold]{escape(name)}[/bold] "
                      f"via [cyan]{escape(provider)}[/cyan]")
            self.notify(f"Model set to {name} ({provider}).")
        else:
            try:
                profile = models_mod.profile_for(name)
            except ValueError:
                self.notify("This provider is unavailable. Open /models and press p.", severity="warning")
                return False
            if profile is None:
                self.notify(f"No profile named {name} — use /models to add one.",
                            severity="warning")
                return False
            if not save_models(self, active=name):
                return False
            self._log(f"model set to [bold]{escape(name)}[/bold]")
            self.notify(f"Model set to {name}.")
        self.lean_only = False
        self._refresh_model_cache()
        return True

    def _switch_session(self, session_id: str) -> None:
        """Make a recorded session the active/current one (live session switch)."""
        if not any(sp.stem == session_id for sp in sess.list_sessions()):
            self.notify(f"No recorded session named {session_id}.", severity="warning")
            return
        self._active_session_id = session_id
        self._refresh_status()
        self._log(f"active session switched to [bold]{escape(session_id)}[/bold]")
        self.notify(f"Active session: {session_id}")

    def _login_provider(self, provider: str) -> None:
        """/login — run the provider's OAuth flow in a background worker."""
        from agent.provider_config import offline

        if offline():
            self.notify("Sign-in is disabled in offline mode.", severity="warning")
            return
        self._log(f"starting [bold]{escape(provider)}[/bold] sign-in…")
        self.query_one(TabbedContent).active = "tab-log"  # the address to open appears there
        self._login_worker(provider)

    @work(thread=True, exit_on_error=False)
    def _login_worker(self, provider: str) -> None:
        import asyncio

        def _prompt(prompt: OAuthPrompt) -> None:
            line = f"[bold cyan]{escape(provider)}[/bold cyan] {escape(prompt.text)}"
            if prompt.url and prompt.url not in prompt.text:
                line += f"\n{escape(prompt.url)}"
            self.call_from_thread(self._log, line)
            self.call_from_thread(self.notify, prompt.text, title=f"{provider} sign-in",
                                  timeout=20)

        try:
            if provider == "openai-codex":
                from agent.oauth.codex import login_openai_codex

                credential = login_openai_codex(prompt_callback=_prompt)
            else:
                if provider == "anthropic":
                    from agent.oauth.anthropic import login_anthropic as login_async
                else:
                    from agent.oauth.github_copilot import (
                        login_github_copilot as login_async,
                    )
                credential = asyncio.run(login_async(prompt_callback=_prompt))
        except Exception as exc:  # noqa: BLE001 — OAuth errors must not kill the TUI
            self.call_from_thread(
                self._log, f"[red]{escape(provider)} sign-in failed: {escape(str(exc))}[/red]"
            )
            self.call_from_thread(
                self.notify, f"{provider} sign-in failed: {exc}", severity="error"
            )
            return
        if credential is None:
            self.call_from_thread(self.notify, "sign-in did not complete", severity="error")
        else:
            self.call_from_thread(self.notify, f"signed in to {provider}")

    def _logout_provider(self, provider: str) -> None:
        """/logout — remove stored credentials for a provider."""
        from agent.credentials import FileCredentialStore

        if FileCredentialStore().delete(provider):
            self.notify(f"removed {provider} credentials")
        else:
            self.notify(f"no stored credentials for {provider}")

    def _show_skills(self) -> None:
        """/skills — list discovered skills."""
        from agent.skills import load_skills

        skills = load_skills()
        body = "\n".join(f"- {s.name}: {s.description}" for s in skills) or "(none discovered)"
        self.push_screen(MessageScreen("skills", body))

    def _show_contexts(self) -> None:
        """/contexts — list project context files."""
        from pathlib import Path as _P

        from agent.context import discover_project_context_with_diagnostics

        files, _ = discover_project_context_with_diagnostics(_P.cwd())
        body = "\n".join(f"- {f['path']} ({len(f['content'])} chars)" for f in files) or "(none found)"
        self.push_screen(MessageScreen("project contexts", body))

    def _show_tools(self) -> None:
        """/tools — what the model can use in `prover chat`."""
        from agent.coding_tools import create_coding_tools
        from agent.tools import lean_tools

        tools = [(t.name, t.description) for t in lean_tools(Path.cwd())]
        tools += [(t["name"], t["description"]) for t in create_coding_tools()]
        self.push_screen(MessageScreen("tools of prover chat", "\n".join(
            f"- {name}: {description.split('. ')[0].split(': ')[0].rstrip('.')}" for name, description in tools)))

    @work(thread=True, group="review", exit_on_error=False)
    def _review_patch(self, filename: str) -> None:
        from .. import queue_review, review

        batch = None
        try:
            candidate = review.load(filename)
            if candidate.get("dependents"):
                batch = queue_review.verify(queue_review.candidate_tasks(candidate), dependents=True)
                report = {"ok": True, "diff": queue_review.render(batch.result), "check": {"findings": []}}
            else:
                report = review.verify(candidate)
        except (OSError, ValueError) as exc:
            self.call_from_thread(self.notify, str(exc), severity="error")
            return

        def approved(yes: bool) -> None:
            if not yes:
                return
            try:
                if review.load(filename) != candidate:
                    raise ValueError("candidate changed during review")
                if batch:
                    batch.apply()
                else:
                    review.apply(candidate, report)
            except (OSError, ValueError, RuntimeError) as exc:
                self.notify(str(exc), severity="error")
                return
            self.notify("Applied checked proof")

        def confirm(_) -> None:
            if report["ok"] and report["diff"]:
                self.push_screen(ConfirmScreen("Apply these changes?", candidate["path"]), approved)

        def show() -> None:
            findings = [f["text"] for f in report["check"]["findings"]]
            title = "Checked proof" if report["ok"] else "Proof rejected"
            self.push_screen(MessageScreen(title, "\n".join([report["diff"], *findings])), confirm)

        self.call_from_thread(show)

    def _show_steps(self) -> None:
        """/steps — the last proof, with the goals after every line (off the UI thread)."""
        if not self._last_proof:
            self.notify("Nothing is proved yet. Prove something first: p for the marked problem.", severity="warning")
            return
        self.query_one(TabbedContent).active = "tab-goals"
        panel = self.query_one("#goals", RichLog)
        panel.clear()
        panel.write("[dim]Lean goes through the proof...[/dim]")
        self._steps_worker(self._last_proof)

    @work(thread=True, exclusive=True, group="steps", exit_on_error=False)
    def _steps_worker(self, proof: str) -> None:
        from agent import steps
        from agent.leantool import LeanToolError

        colors = {steps.GOAL: "blue", steps.PROBLEM: "red"}
        try:
            lines = "\n\n".join(steps.render(p) for p in steps.steps_of_text(proof)).splitlines()
        except (LeanToolError, OSError) as exc:
            lines = [f"{steps.PROBLEM}{line}" for line in str(exc).splitlines()]
        color = [next((c for start, c in colors.items() if line.startswith(start)), None) for line in lines]
        text = "\n".join(f"[{c}]{escape(line)}[/{c}]" if c else escape(line) for line, c in zip(lines, color, strict=True))

        def show() -> None:
            panel = self.query_one("#goals", RichLog)
            panel.clear()
            panel.write(text)

        self.call_from_thread(show)

    def _check_update(self) -> None:
        """/update — check PyPI for a newer release (off the UI thread)."""
        self._update_worker()

    @work(thread=True, name="update-check")
    def _update_worker(self) -> None:
        from agent.update_check import check_for_updates

        info = check_for_updates()
        if info.error:
            self.call_from_thread(
                self.notify, f"update check failed: {info.error}",
                severity="warning")
        elif info.is_update_available:
            self.call_from_thread(
                self.notify,
                f"update available: {info.current_version} -> {info.latest_version}")
        else:
            self.call_from_thread(
                self.notify, f"lean-prover {info.current_version} is up to date")

    def _handle_permissions(self, result: CommandResult) -> None:
        """/permissions — list, remember, revoke or set baseline mode (fx ACL)."""
        from agent.permissions import VALID_MODES, PermissionStore

        store = PermissionStore()
        action = result.permissions_action

        if action is None and result.message:
            return
        if action == "list" or action is None:
            rules = store.rules()
            lines = [f"mode: {store.mode}  (" + ", ".join(VALID_MODES) + ")",
                     f"rules: {len(rules)}", ""]
            for rid, r in sorted(rules.items()):
                dec = "allow" if r.get("allow") else "deny"
                pat = f" when args contain {r['pattern']!r}" if r.get("pattern") else ""
                lines.append(f"  {rid}  {dec}  {r['tool']}{pat}")
            if not rules:
                lines.append("  (no explicit rules — tools open by default)")
            self.push_screen(MessageScreen("permissions", "\n".join(lines)))
            return

        def saved() -> bool:
            try:
                store.save()
            except (ValueError, OSError) as exc:
                self.notify(f"permissions not saved: {exc}", severity="error")
                return False
            return True

        if action == "remember":
            try:
                rid = store.add_rule(
                    result.permissions_tool or "", result.permissions_pattern or "",
                    bool(result.permissions_allow), note="via /permissions",
                )
            except ValueError as exc:
                self.notify(f"permissions: {exc}", severity="warning")
                return
            if not saved():
                return
            verb = "allow" if result.permissions_allow else "deny"
            self._log(escape(f"permissions: {verb} {result.permissions_tool} → [{rid}]"))
            self.notify(f"Remembered: {verb} {result.permissions_tool}.")
            return

        if action == "revoke":
            rid = result.permissions_tool or ""
            if store.remove_rule(rid):
                if saved():
                    self._log(escape(f"permissions: revoked rule [{rid}]"))
            else:
                self.notify(f"permissions: no rule with id {rid!r}", severity="warning")
            return

        if action == "mode":
            mode = result.permissions_mode or ""
            if mode not in VALID_MODES:
                self.notify(f"permissions: invalid mode {mode!r}", severity="warning")
                return
            store.mode = mode
            if saved():
                self._log(f"permissions: baseline mode → {mode}")
            return

    def _show_command_message(self, body: str, title: str = "") -> None:
        """Show command output in a modal (tau's _show_command_message)."""
        names = {"": "output", "help": "commands", "hotkeys": "keyboard shortcuts"}
        self.push_screen(MessageScreen(names.get(title, title), body))

    def _set_theme(self, name: str) -> None:
        """Apply a theme by name (tau's /theme wiring)."""
        try:
            get_tui_theme(name)
        except KeyError:
            self.notify(f"Unknown theme: {name}", severity="error")
            return
        self.tui_settings = replace(self.tui_settings, theme=name)
        save_tui_settings(self.tui_settings)
        with suppress(Exception):
            self.theme = name
        self.dark = get_tui_theme(name).dark

    def _set_thinking(self, level: str) -> None:
        """Apply a thinking level (tau's /thinking wiring, persisted)."""
        from agent import thinking as thinking_mod

        try:
            thinking_mod.set_thinking_level(level)
        except ValueError as exc:
            self.notify(str(exc), severity="error")
            return
        if self.tui_settings.thinking_level != level:
            self.tui_settings = replace(self.tui_settings, thinking_level=level)
            save_tui_settings(self.tui_settings)
        self._refresh_status()

    @staticmethod
    def _session_usage(record: SessionRecord) -> SessionUsage:
        """Token usage of a recorded session, priced with the model that ran it."""
        from agent.session_usage import collect_session_usage

        events = sess.read_session(Path(record.path))
        in_log = any(event.get("model") for event in events)
        indexed = record.model if record.model != "?" else None  # "?": not in the index
        return collect_session_usage(events, None if in_log else indexed)

    def _usage_report(self, record: SessionRecord) -> str:
        from agent.session_usage import render_usage_dashboard

        usage = self._session_usage(record)
        models = dict.fromkeys(request.model for request in usage.requests)
        return " · ".join((record.id, *models)) + "\n" + render_usage_dashboard(usage)

    def _show_usage(self, session_arg: str | None) -> None:
        from agent.session_usage import aggregate_usage_by_model, render_usage_by_model

        records = {r.id: r for r in SessionManager().list_sessions()}
        if session_arg == "models":
            if not records:
                self.notify("No sessions recorded.", severity="error")
                return
            usages = [self._session_usage(rec) for rec in records.values()]
            self._show_command_message(render_usage_by_model(aggregate_usage_by_model(usages)),
                                       "usage")
            return
        if session_arg is None or session_arg == "all":
            if not records:
                self.notify("No sessions recorded.", severity="error")
                return
            reports = [self._usage_report(rec) for rec in records.values()]
            self._show_command_message("\n\n".join(["all sessions", *reports]), "usage")
        else:
            sid = session_arg
            rec = records.get(sid)
            if rec is None:
                self.notify(f"Session not found: {sid}", severity="error")
                return
            self._show_command_message(self._usage_report(rec), "usage")

    def _export_log(self, destination: Path) -> None:
        from agent.session_export import export_session

        session_id = self.current_session_id
        if session_id is not None:
            entries = sess.read_session(self.session_dir / f"{session_id}.jsonl")
            if entries:
                try:
                    export_session(
                        entries,
                        destination,
                        title=f"Prover session {session_id}",
                        source=str(self.session_dir / f"{session_id}.jsonl"),
                    )
                except OSError as exc:
                    self.notify(f"Export failed: {exc}", severity="error")
                    return
                self.notify(f"Session exported to {destination}")
                return
        from textual.selection import SELECT_ALL

        log = self.query_one("#log", SelectableRichLog)
        text = log.get_selection(SELECT_ALL)
        try:
            destination.write_text((text[0] if text else "") + "\n")
        except OSError as exc:
            self.notify(f"Export failed: {exc}", severity="error")
            return
        self.notify(f"Log exported to {destination}")

    # ---------------------------------------------------------------- actions

    def _active_pool(self) -> list[dict]:
        """The pool of problems the list currently shows.

        ``_filtered_problems`` is populated only while a search filter is
        active; with no filter the whole ``self.problems`` set is the pool.
        Every p/space/r/status path must agree on this so a search never
        makes an action target the wrong (or an invisible) problem.
        """
        return self._filtered_problems if self._search_text else self.problems

    def _selected_problem(self) -> dict | None:
        problems_list = self.query_one(ListView)
        idx = problems_list.index
        if idx is None:
            idx = 0  # default to first row when nothing is focused yet
        # The list renders the *filtered* pool; index into the same pool the
        # rows came from, otherwise an active search maps p onto the wrong
        # problem (or past the 100-row cap, onto an arbitrary one).
        pool = self._active_pool()
        if not (0 <= idx < len(pool)):
            return None
        return pool[idx]

    def action_prove_selected(self) -> None:
        if self._run_active:
            self.notify("Already running — press s to stop first.", severity="warning")
            return
        problem = self._selected_problem()
        if problem is None:
            return
        self._start_run([problem])

    def action_inspect_problem(self) -> None:
        """Show the selected problem's full statement and saved proof (enter)."""
        problem = self._selected_problem()
        if problem is None:
            return
        body = (f"id: {problem['id']}  "
                f"difficulty: {problem.get('difficulty', '?')}\n\n"
                f"statement:\n{problem.get('statement', '')}\n")
        proof = self._get_last_proof_body(problem["id"])
        if proof:
            body += f"\nlast proof:\n{proof}"
        self.push_screen(MessageScreen(f"problem — {problem['id']}", body))

    def action_copy_statement(self) -> None:
        """Copy the selected problem's statement to the clipboard (y)."""
        problem = self._selected_problem()
        if problem is None:
            return
        self.copy_to_clipboard(problem.get("statement", ""))
        self.notify(f"Copied statement for {problem['id']}.")

    def action_custom_prove(self) -> None:
        if self._run_active:
            self.notify("Already running — press s to stop first.", severity="warning")
            return

        editor = ProveScreen(self._statement_draft)

        def got(code: str | None) -> None:
            self._statement_draft = "" if code else editor.text
            if code:
                self._prove_statement(code)

        self.push_screen(editor, got)

    def action_set_workers(self) -> None:
        def got(n: int | None) -> None:
            if n is None:
                return
            self.n_workers = n
            self._log(f"workers set to {n}")
            self._refresh_status()

        self.push_screen(WorkersScreen(), got)

    def _not_proved_yet(self) -> list[dict]:
        return [p for p in self._active_pool() if self.outcomes.get(p["id"]) != "proved"]

    def action_run_all(self) -> None:
        """r: ask before a long run. The letter keys are live whenever no input has
        the focus, so text typed too early must not start a hundred proofs."""
        count = len(self._not_proved_yet())
        if self._run_active or count < 2:
            self.action_run_remaining()
            return
        self.push_screen(
            ConfirmScreen(f"Prove {count} problems?",
                          f"With {self._status_model}, {self.n_workers} at a time. This can take "
                          "long and use many tokens. s stops the run."),
            lambda ok: self.action_run_remaining() if ok else None,
        )

    def action_run_remaining(self) -> None:
        if self._run_active:
            self.notify("Already running — press s to stop first.", severity="warning")
            return
        todo = self._not_proved_yet()
        if not todo:
            self.notify("Nothing left to run.", severity="information")
            return
        self._start_run(todo)

    def action_stop(self, *, notify: bool = True) -> None:
        if not self._run_active:
            return
        self._stop_flag = True
        if notify:
            self.notify("Stopping after current step…", severity="warning")
        self._log("[yellow]stop requested[/yellow]")

    def action_sessions(self) -> None:
        def opened(path: Path | None) -> None:
            if path is not None:
                self.push_screen(ReplayScreen(path))

        self.push_screen(SessionsScreen(), opened)

    def action_leaderboard(self) -> None:
        self.push_screen(LeaderboardScreen())

    def action_local(self) -> None:
        from agent.tui import LocalScreen

        self.push_screen(LocalScreen())

    def action_show_hotkeys(self) -> None:
        """Show the keyboard-shortcuts overlay (?)."""
        result = self.command_registry.execute(_CommandView(self), "/hotkeys")
        if result.message:
            self._show_command_message(result.message, "hotkeys")

    def action_models(self) -> None:
        """Open the model-profiles manager (agent/models.py store)."""
        self.push_screen(ModelsScreen())

    def action_prompts(self) -> None:
        """Pick and insert a prompt template into the bar (tau's /prompts)."""
        from agent.prompt_templates import ResourceError

        try:
            templates = self._prompt_templates()
        except ResourceError as exc:
            self.notify(str(exc), severity="error")
            templates = []
        if not templates:
            self.notify(
                "No prompt templates yet — press 'a' to create one.",
                severity="information",
            )
        self.push_screen(PromptsScreen(templates), callback=self._prompt_template_chosen)

    def action_settings(self) -> None:
        """Open the TUI settings screen (/settings)."""
        self.push_screen(SettingsScreen(self.tui_settings), self._settings_saved)

    def _settings_saved(self, settings: TuiSettings | None) -> None:
        """Apply + persist settings edited in the SettingsScreen."""
        if settings is None:
            return
        was_updating_title = self.tui_settings.window_title_updates
        self.tui_settings = settings
        save_tui_settings(settings)
        self._terminal_notification.mode = os.environ.get(
            "PROVER_NOTIFICATION", settings.notification
        )
        self._apply_saved_theme()
        self._apply_thinking_level()
        self._refresh_status()
        if was_updating_title and not settings.window_title_updates:
            self._terminal_title.restore()
        else:
            self._sync_terminal_title()
        self.notify("Settings saved.")

    def action_reload(self) -> None:
        """Reload problems, themes and prompts from disk (ctrl+r)."""
        self._reload_resources()

    def _reload_resources(self) -> None:
        """Re-run discovery: trust, problems, themes (tau's /reload)."""
        from agent.reload import take_reload_snapshot

        mode = os.environ.get("PROVER_TRUST", "always")
        self._reload_before = take_reload_snapshot()
        self._reload_before = replace(self._reload_before, problems=len(self.problems))
        self.run_worker(self._mount_trust_flow(mode), name="project-trust-reload")

    def _prompt_template_chosen(self, name: str | None) -> None:
        if not name:
            return
        prompt = self.query_one("#prompt", PromptInput)
        prompt.value = f"/{name} "
        prompt.cursor_position = len(prompt.value)
        prompt.focus()

    def action_quit_app(self) -> None:
        if self._run_active:
            self.push_screen(
                ConfirmScreen("Quit while a run is active?",
                              "In-flight proofs will be abandoned."),
                self._quit_confirmed,
            )
        else:
            self.exit()

    def _quit_confirmed(self, ok: bool | None) -> None:
        if ok:
            self._stop_flag = True
            with suppress(Exception):
                self.workers.cancel_all()
            self.exit()

    def on_unmount(self) -> None:
        self._terminal_title.restore()
        atexit.unregister(self._terminal_title.restore)

    async def on_event(self, event: events.Event) -> None:
        """Reroute drops/pastes that target the prompt (tau file-drop parity).

        Textual dispatches every MRO handler for a message, so an
        `_on_paste` override on the input would double-insert (our spaced
        version plus the built-in verbatim one).  Instead intercept here,
        before the built-in forwarding runs, and hand the text to the
        prompt's `insert_pasted_text`, unless another input has the focus:
        a theorem pasted while the list has it belongs in the prompt too.
        """
        if isinstance(event, events.Paste):
            prompt = self.query_one_optional("#prompt", PromptInput)
            elsewhere = isinstance(self.focused, Input) and self.focused is not prompt
            if prompt is not None and not elsewhere and len(self.screen_stack) == 1:
                event.stop()
                prompt.focus()
                threshold = self.tui_settings.large_paste_threshold
                if threshold and len(event.text) > threshold:
                    self.notify(
                        f"Large paste: {len(event.text)} chars "
                        f"(threshold {threshold})",
                        severity="warning",
                    )
                prompt.insert_pasted_text(event.text)
                return
        await super().on_event(event)


def main(parallel: int = 1, extension_runtime: Any = None) -> None:
    ProverApp(parallel=parallel, extension_runtime=extension_runtime).run()


if __name__ == "__main__":
    main()

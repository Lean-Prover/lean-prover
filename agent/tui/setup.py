"""Choose a proof provider without sending a theorem or persisting credentials."""
from __future__ import annotations

from threading import Event
from typing import ClassVar

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.screen import ModalScreen
from textual.widgets import Button, Input, OptionList, Select, Static
from textual.widgets.option_list import Option

from .. import llm, models
from ..cli.providers import live_probe
from ..provider_config import (
    ProviderConfig,
    check_endpoint,
    effective_provider_configs,
    models_disabled,
    require_provider,
)
from .screens import ConfirmScreen, dialog, field, mark_row


def active_route() -> ProviderConfig | None:
    """Let the user repair a profile whose provider has been removed."""
    try:
        return llm.provider_for_run(llm.model())
    except ValueError:
        return None


def _model_id(name: str) -> bool:
    return isinstance(name, str) and 0 < len(name) <= 512 and name == name.strip() and name.isprintable()


def _destination(config: ProviderConfig) -> str:
    return f"{config.name} · {config.kind} · {config.public_info()['origin']}"


class ProviderScreen(ModalScreen[None]):
    CSS_PATH: ClassVar[str] = "screens.tcss"
    BINDINGS: ClassVar = [Binding("escape", "dismiss(None)", "Back")]

    def __init__(self) -> None:
        super().__init__()
        self.closed = Event()
        self.providers = {}
        for config in effective_provider_configs(include_legacy=False):
            if config.name and config.name.isprintable():
                self.providers.setdefault(config.name, config)
        self.ids: list[str] = []
        self.pending = False
        self._previous: ProviderConfig | None = None

    def on_unmount(self) -> None:
        self.closed.set()

    def compose(self) -> ComposeResult:
        current = active_route()
        name = current.name if current and current.name in self.providers else next(iter(self.providers))
        same_route = current and current.public_info() == self.providers[name].public_info()
        choices = [(Text(n), n) for n in self.providers]
        yield dialog(
            "provider-box", "Choose a proof provider",
            field("Provider", Select(choices, value=name, allow_blank=False, compact=True, id="setup-provider")),
            Static("", markup=False, id="setup-route"),
            field("Model ID", Input(value=llm.model() if same_route else "",
                                    placeholder="Type an ID or list models", id="setup-id")),
            Static("", markup=False, id="setup-result"),
            OptionList(id="setup-list", classes="dialog-body"),
            hint="Enter selects a listed ID · Esc back",
            buttons=(Button("List IDs", id="setup-discover"), Button("Test", id="setup-test"),
                     Button("Use model", variant="primary", id="setup-use")), size="-tall")

    def _config(self) -> ProviderConfig:
        return self.providers[self.query_one("#setup-provider", Select).value]

    def _message(self, text: str) -> None:
        self.query_one("#setup-result", Static).update(text)

    def _blocked(self, config: ProviderConfig) -> str:
        try:
            if require_provider(config.name) != config:
                return "Provider changed. Reopen setup to review its address."
            check_endpoint(config.base_url or config.public_info()["origin"])
        except ValueError:
            if models_disabled():
                return "Model access disabled at launch."
            return "Check the provider URL, API kind and offline settings."
        return ""

    def on_select_changed(self, event: Select.Changed) -> None:
        config = self._config()
        self.query_one("#setup-route", Static).update(_destination(config))
        self.ids.clear()
        self.query_one("#setup-list", OptionList).clear_options()
        if self._previous and self._previous != config:
            self.query_one("#setup-id", Input).value = ""
        self._previous = config
        self._message(self._blocked(config) or "List IDs contacts this provider. Test sends sample prompts.")

    def on_input_changed(self, event: Input.Changed) -> None:
        if not self.pending:
            self._message(self._blocked(self._config()) or "Test is optional. Use model saves this selection.")

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id == "setup-list" and event.option_index < len(self.ids):
            self.query_one("#setup-id", Input).value = self.ids[event.option_index]

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if self.pending:
            return
        config = self._config()
        if warning := self._blocked(config):
            self._message(warning)
            return
        model = self.query_one("#setup-id", Input).value.strip()
        if event.button.id == "setup-discover":
            self._start(config, "")
        elif not _model_id(model):
            self._message("Enter a printable model ID of up to 512 characters.")
        elif event.button.id == "setup-test":
            self.app.push_screen(ConfirmScreen(
                "Test this model?", f"{_destination(config)}\n{model}\n"
                "Discovery, generation, streaming and tool tests may incur charges. No theorem is sent."),
                lambda yes: self._start(config, model) if yes else None)
        elif event.button.id == "setup-use":
            if warning := models.selection_warning(model, config.name):
                self._message(warning)
                return
            old = next((p for p in models.load_profiles() if p.name == model), None)
            if old and (old.api_key or old.base_url):
                self._message("This ID has a custom endpoint or key. Edit that profile first.")
            elif old and old.provider != config.name:
                self.app.push_screen(ConfirmScreen(
                    "Switch the saved provider?", f"{model}\n{old.provider or 'automatic'} → {_destination(config)}"),
                    lambda yes: self._activate(config, model) if yes else None)
            else:
                self._activate(config, model)

    def _activate(self, config: ProviderConfig, model: str) -> None:
        if warning := self._blocked(config):
            self._message(warning)
        elif self.app._switch_model(model, config.name):
            self.dismiss(None)

    def _busy(self, busy: bool) -> None:
        self.pending = busy
        for item in self.query("Button, Select, Input, #setup-list"):
            item.disabled = busy

    def _start(self, config: ProviderConfig, model: str) -> None:
        if warning := self._blocked(config):
            self._message(warning)
            return
        self._busy(True)
        self._message("Testing model…" if model else "Loading model IDs…")
        self._probe(config, model)

    @work(thread=True, exit_on_error=False)
    def _probe(self, config: ProviderConfig, model: str) -> None:
        ids = None
        try:
            if self.closed.is_set():
                return
            with models.provider_scope(config.name) as selected:
                if selected != config:
                    message = "Provider changed. Reopen setup."
                elif model:
                    report = live_probe(selected, model, stop=self.closed.is_set)
                    message = " · ".join(f"{k} {report[k]}" for k in ("discovery", "completion", "streaming", "tools"))
                else:
                    listed = llm.available_models(timeout=10)
                    ids = list(dict.fromkeys(mid for mid in listed if _model_id(mid)))
                    message = (f"{len(ids)} model IDs. Select one or enter an ID." if ids
                               else "No IDs returned. Check access or type the ID manually.")
        except Exception:  # noqa: BLE001 — never display credentials echoed by an endpoint
            message = "Request failed. Check the endpoint and credentials."
        if not self.closed.is_set():
            self.app.call_from_thread(self._finish, config, message, ids)

    def _finish(self, config, message, ids) -> None:
        if not self.is_mounted:
            return
        self._busy(False)
        if config != self._config():
            return
        if warning := self._blocked(config):
            self._message(warning)
            return
        self._message(message)
        if ids is not None:
            self.ids = ids
            options = self.query_one("#setup-list", OptionList)
            options.clear_options()
            options.add_options(Option(Text(mid)) for mid in self.ids)
            if ids:
                mark_row(options, 0)
                options.focus()

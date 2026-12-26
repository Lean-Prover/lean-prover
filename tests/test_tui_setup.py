"""Exercise provider setup through the real Textual event loop."""
import json
from types import SimpleNamespace

import pytest
from textual.widgets import Button, Input, OptionList, Select, Static

from agent import llm, models
from agent.cli.parser import _build_parser, _run_options
from agent.tui import ConfirmScreen, ModelsScreen, ProverApp
from agent.tui.setup import ProviderScreen


@pytest.fixture(autouse=True)
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("PROVER_CONFIG_DIR", str(tmp_path / "config"))
    for name in ("PROVER_PROVIDER", "PROVER_MODEL", "PROVER_NO_MODEL", "PROVER_OFFLINE", "PROVER_PROVIDERS_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://localhost:1190/prefix/v1?key=secret")
    monkeypatch.setenv("OLLAMA_API_KEY", "test-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "test-cloud")
    monkeypatch.setattr("agent.tui.PROBLEMS_FILE", tmp_path / "nothing")


async def open_setup(pilot):
    await pilot.pause()
    pilot.app.action_models()
    await pilot.pause()
    await pilot.press("p")
    await pilot.pause()
    screen = pilot.app.screen
    assert isinstance(screen, ProviderScreen)
    return screen


async def wait_result(pilot, screen):
    for _ in range(100):
        await pilot.pause(0.02)
        if not screen.pending:
            return
    pytest.fail("provider worker did not complete")


@pytest.mark.anyio
async def test_discover_test_and_select(monkeypatch):
    calls = []

    def listing(**kwargs):
        calls.append(llm.provider_for_run("alias").name)
        return ["alias", "alias", "other", "bad\nname"]

    def probe(config, model, *, stop):
        assert not stop()
        calls.append((llm.provider_for_run(model).name, model))
        return {"discovery": "ok", "completion": "ok", "streaming": "ok", "tools": "no tool call"}

    monkeypatch.setattr(llm, "available_models", listing)
    monkeypatch.setattr("agent.tui.setup.live_probe", probe)
    app = ProverApp()
    async with app.run_test(size=(82, 24)) as pilot:
        screen = await open_setup(pilot)
        screen.query_one(Select).value = "ollama"
        await pilot.pause()
        assert screen.query_one("#setup-id", Input).value == ""
        assert not calls
        route = str(screen.query_one("#setup-route", Static).content)
        assert "http://localhost:1190" in route and "secret" not in route
        assert await pilot.click("#setup-discover")
        await wait_result(pilot, screen)
        assert screen.ids == ["alias", "other"] and calls == ["ollama"]
        assert screen.query_one("#setup-list", OptionList).highlighted == 0
        await pilot.press("enter")
        await pilot.pause()
        assert screen.query_one("#setup-id", Input).value == "alias"
        await pilot.click("#setup-test")
        assert isinstance(app.screen, ConfirmScreen)
        await pilot.press("n")
        assert calls == ["ollama"]
        await pilot.pause(0.3)
        await pilot.click("#setup-test")
        await pilot.press("y")
        await wait_result(pilot, screen)
        assert calls == ["ollama", ("ollama", "alias")]
        assert "completion ok" in str(screen.query_one("#setup-result", Static).content)
        assert not models.models_store_path().exists()
        await pilot.click("#setup-use")
        await pilot.pause()
        assert isinstance(app.screen, ModelsScreen)
        assert llm.provider_for_run(llm.model()).name == "ollama"
        stored = models.models_store_path().read_text()
        assert json.loads(stored)["active"] == "alias"
        assert "secret" not in stored and "localhost" not in stored
        assert "localhost:1190" in str(app.screen.query_one("#models-title", Static).content)


@pytest.mark.anyio
async def test_lean_only_session_and_process_lock(monkeypatch):
    app = ProverApp()
    async with app.run_test(size=(100, 32)) as pilot:
        app.action_models()
        await pilot.pause()
        await pilot.press("l")
        assert app.proof_steps == 0 and app._status_model == "Lean only"
        assert not models.models_store_path().exists()
        results = []
        monkeypatch.setattr(app, "call_from_thread", lambda *a: None)
        monkeypatch.setattr("agent.tui.handlers.prove", lambda *a, **kw: results.append(kw) or SimpleNamespace(proved=True))
        app._prove_one({"id": "example", "statement": "theorem foo : True"})
        assert results[0]["max_steps"] == 0
        assert app._switch_model("alias", "ollama")
        assert app.proof_steps == 20
        args = _build_parser().parse_args(["tui", "--no-model", "--offline"])
        with _run_options(args):
            assert app.proof_steps == 0 and not app._switch_model("alias", "openai")
        assert app.proof_steps == 20


@pytest.mark.anyio
async def test_blocked_route_and_changed_endpoint(monkeypatch):
    monkeypatch.setenv("PROVER_OFFLINE", "1")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.org/v1")
    monkeypatch.setattr(llm, "available_models", lambda **kw: pytest.fail("unexpected request"))
    async with ProverApp().run_test(size=(96, 32)) as pilot:
        screen = await open_setup(pilot)
        screen.query_one("#setup-discover", Button).press()
        await pilot.pause()
        assert "offline" in str(screen.query_one("#setup-result", Static).content)
        screen.query_one(Select).value = "ollama"
        await pilot.pause()
        screen.query_one("#setup-id", Input).value = "alias"
        monkeypatch.setenv("OLLAMA_BASE_URL", "http://localhost:9090")
        await pilot.click("#setup-use")
        assert "changed" in str(screen.query_one("#setup-result", Static).content)
        assert not models.models_store_path().exists()


@pytest.mark.anyio
async def test_same_id_switch_requires_confirmation_and_preserves_custom_keys():
    models.save_store("alias", [models.ModelProfile("alias", provider="ollama"),
                                models.ModelProfile("private", base_url="https://example.org/token", api_key="test-only")])
    async with ProverApp().run_test(size=(80, 24)) as pilot:
        screen = await open_setup(pilot)
        screen.query_one(Select).value = "lmstudio"
        await pilot.pause()
        screen.query_one("#setup-id", Input).value = "private"
        await pilot.click("#setup-use")
        assert "custom endpoint" in str(screen.query_one("#setup-result", Static).content)
        assert models.load_profiles()[1].api_key == "test-only"
        screen.query_one("#setup-id", Input).value = "alias"
        await pilot.pause(0.35)
        await pilot.click("#setup-use")
        assert isinstance(pilot.app.screen, ConfirmScreen)
        await pilot.press("n")
        assert llm.provider_for_run("alias").name == "ollama"
        await pilot.pause(0.35)
        await pilot.click("#setup-use")
        await pilot.press("y")
        await pilot.pause()
        assert llm.provider_for_run("alias").name == "lmstudio"
        assert next(p for p in models.load_profiles() if p.name == "private").api_key == "test-only"


@pytest.mark.anyio
async def test_deleted_provider_can_be_repaired_without_contacting_it(monkeypatch):
    models.save_store("alias", [models.ModelProfile("alias", provider="removed")])
    app = ProverApp()
    assert app.proof_steps == 0
    async with app.run_test(size=(80, 24)) as pilot:
        screen = await open_setup(pilot)
        screen.query_one(Select).value = "ollama"
        await pilot.pause()
        screen.query_one("#setup-id", Input).value = "new-model"
        await pilot.click("#setup-use")
        await pilot.pause()
        assert app.proof_steps == 20 and llm.provider_for_run(llm.model()).name == "ollama"

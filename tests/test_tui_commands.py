"""Slash-command TUI integration tests — the frontend half of tau's
test_commands.py (which only exercises the pure parser).

Drives the real app headlessly: prompt bar submission, command result
dispatch, message modals, and Tab-equivalent (ctrl+space) completion.
"""

from __future__ import annotations

import pytest
from textual.widgets import Input

from agent.tui import (
    MessageScreen,
    ModelsScreen,
    ProverApp,
    ProveScreen,
    SelectableRichLog,
)


async def submit(pilot, text: str) -> None:
    """Type into the prompt bar and press Enter (tau's _submit equivalent)."""
    prompt = pilot.app.query_one("#prompt", Input)
    prompt.focus()
    prompt.value = text
    await pilot.pause()
    res = pilot.press("enter")
    if hasattr(res, "__await__"):
        await res
    await pilot.pause()


@pytest.mark.anyio
async def test_status_command_shows_modal() -> None:
    app = ProverApp()
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        await submit(pilot, "/status")
        assert isinstance(app.screen, MessageScreen)
        assert "Qwen" in app.screen._body or "idle" in app.screen._body
        await pilot.press("q")
        await pilot.pause()


@pytest.mark.anyio
async def test_workers_command_sets_parallelism() -> None:
    app = ProverApp()
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        await submit(pilot, "/workers 4")
        assert app.n_workers == 4


@pytest.mark.anyio
async def test_help_command_lists_commands() -> None:
    app = ProverApp()
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        await submit(pilot, "/help")
        assert isinstance(app.screen, MessageScreen)
        assert "/prove" in app.screen._body
        assert "/quit" in app.screen._body
        await pilot.press("q")
        await pilot.pause()


@pytest.mark.anyio
async def test_clear_command_empties_log() -> None:
    from textual.selection import SELECT_ALL

    app = ProverApp()
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        await submit(pilot, "/clear")
        selected = app.query_one("#log", SelectableRichLog).get_selection(SELECT_ALL)
        assert selected is None or selected[0].strip() == ""


@pytest.mark.anyio
async def test_completions_appear_and_ctrl_space_completes() -> None:
    app = ProverApp()
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", Input)
        prompt.focus()
        prompt.value = "/prov"
        await pilot.pause()
        assert app.query_one("#prompt-completions").styles.display == "block"

        res = pilot.press("ctrl+space")
        if hasattr(res, "__await__"):
            await res
        await pilot.pause()
        assert prompt.value.startswith("/prove")


@pytest.mark.anyio
async def test_prove_command_opens_editor_modal() -> None:
    app = ProverApp()
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        await submit(pilot, "/prove")
        assert isinstance(app.screen, ProveScreen)
        await pilot.press("escape")
        await pilot.pause()


@pytest.mark.anyio
async def test_models_command_opens_profile_manager(monkeypatch, tmp_path) -> None:
    from agent import models

    monkeypatch.setenv("PROVER_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.delenv("PROVER_MODEL", raising=False)
    models.save_store(active="qwen-27b", profiles=[
        models.ModelProfile(name="qwen-27b", label="Qwen 27B",
                            base_url="http://profile-test/v1"),
        models.ModelProfile(name="deepseek-r1"),
    ])
    app = ProverApp()
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        await submit(pilot, "/models")
        assert isinstance(app.screen, ModelsScreen)
        assert app.screen._active == "qwen-27b"
        assert len(app.screen._profiles) == 2
        await pilot.press("q")
        await pilot.pause()


@pytest.mark.anyio
async def test_unknown_command_does_not_crash() -> None:
    app = ProverApp()
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        await submit(pilot, "/bads")  # unknown command — must not raise


@pytest.mark.anyio
async def test_permissions_list_shows_modal(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("PROVER_CONFIG_DIR", str(tmp_path / "config"))
    app = ProverApp()
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        await submit(pilot, "/permissions list")
        assert isinstance(app.screen, MessageScreen)
        assert "mode:" in app.screen._body
        await pilot.press("q")
        await pilot.pause()


@pytest.mark.anyio
async def test_permissions_remember_writes_store(monkeypatch, tmp_path) -> None:
    from agent.permissions import PermissionStore

    config = tmp_path / "config"
    monkeypatch.setenv("PROVER_CONFIG_DIR", str(config))
    app = ProverApp()
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        await submit(pilot, "/permissions remember deny prove_theorem")
        await pilot.pause()

    store = PermissionStore(path=config / "permissions.json")
    rules = store.rules()
    assert len(rules) == 1
    rule = next(iter(rules.values()))
    assert rule["tool"] == "prove_theorem"
    assert rule["allow"] is False


@pytest.mark.anyio
async def test_permissions_mode_sets_baseline(monkeypatch, tmp_path) -> None:
    from agent.permissions import PermissionStore

    config = tmp_path / "config"
    monkeypatch.setenv("PROVER_CONFIG_DIR", str(config))
    app = ProverApp()
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        await submit(pilot, "/permissions mode yolo")
        await pilot.pause()

    store = PermissionStore(path=config / "permissions.json")
    assert store.mode == "yolo"


@pytest.mark.anyio
async def test_steps_show_the_goals_along_the_last_proof(monkeypatch) -> None:
    from textual.selection import SELECT_ALL
    from textual.widgets import TabbedContent

    from agent import leantool, steps

    def look(text: str) -> list[steps.Proof]:
        if text != "theorem t : [p] := by\n  simp":
            raise leantool.LeanToolError("Lean is not here.\nInstall it.")
        return [steps.Proof("t", 1, [steps.Row(1, "theorem t : [p] := by", ["h : [q]\n⊢ [p]"]), steps.Row(2, "  simp")])]

    monkeypatch.setattr(steps, "steps_of_text", look)
    app = ProverApp()
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        await submit(pilot, "/steps")
        assert app.query_one(TabbedContent).active == "tab-log"        # nothing is proved yet
        for proof, shown in (("theorem t : [p] := by\n  simp", "theorem t : [p] := by\n      | h : [q]\n      | ⊢ [p]\n  simp\n      | no goals"),
                             ("theorem u : q := r", "      ! Lean is not here.\n      ! Install it.")):
            app._last_proof = proof
            await submit(pilot, "/steps")
            await app.workers.wait_for_complete([w for w in app.workers if w.group == "steps"])
            await pilot.pause()
            assert app.query_one(TabbedContent).active == "tab-goals"
            text = app.query_one("#goals", SelectableRichLog).get_selection(SELECT_ALL)[0]
            assert "\n".join(line.rstrip() for line in text.splitlines()) == shown


@pytest.mark.anyio
async def test_the_last_proof_is_kept() -> None:
    from types import SimpleNamespace

    app = ProverApp()
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        app._finish_custom_row("a", "proved", SimpleNamespace(proved=True, proof="theorem a : 1 = 1 := rfl"))
        app._finish_custom_row("b", "failed", SimpleNamespace(proved=False, proof="theorem b : 1 = 2 := rfl"))
        assert app._last_proof == "theorem a : 1 = 1 := rfl"

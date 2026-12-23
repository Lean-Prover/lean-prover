"""Regressions for the tool ACL and project trust.

What a rule matches, where the baseline mode comes from, what a damaged store
means, and what a project the user declined may still contribute.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from agent import acp, mcp, settings
from agent.coding_session import CodingSession, CodingSessionConfig
from agent.messages import ToolCall
from agent.permissions import PermissionStore, acl_before_tool_call
from agent.project_trust import ProjectTrustStore, canonicalize_project_path


@pytest.fixture(autouse=True)
def config(tmp_path, monkeypatch) -> Path:
    """An empty config directory and an empty project as the working directory."""
    for name in ("PROVER_PERMISSION_MODE", "PROVER_TRUST", "PROVER_PROJECT_CONFIG",
                 "PROVER_MAX_STEPS", "PROVER_WORKERS", "OPENAI_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    directory = tmp_path / "config"
    directory.mkdir()
    (tmp_path / "project").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PROVER_CONFIG_DIR", str(directory))
    monkeypatch.chdir(tmp_path / "project")
    settings.clear_settings_cache()
    return directory


def save_rules(mode: str, *rules: tuple[bool, str, str]) -> None:
    store = PermissionStore()
    store.mode = mode
    for allow, tool, pattern in rules:
        store.add_rule(tool, pattern, allow)
    store.save()


def blocked(tool: str, **arguments) -> bool:
    """What the coding loop's gate says about one call."""
    return asyncio.run(acl_before_tool_call()(ToolCall(id="1", name=tool, arguments=arguments)))[0]


# --------------------------------------------------------- deny patterns


@pytest.mark.parametrize("path", [
    "config/prod.json", "config/./prod.json", "config//prod.json", "config/../config/prod.json",
    "link/prod.json", "{cwd}/config/prod.json"])
def test_deny_follows_the_real_path(path) -> None:
    Path("config").mkdir()
    Path("link").symlink_to("config")
    save_rules("auto", (False, "write", "config/prod.json"))
    assert blocked("write", path=path.format(cwd=Path.cwd()), content="x")
    assert not blocked("write", path="config/dev.json", content="x")


def test_deny_by_absolute_path_and_home() -> None:
    save_rules("auto", (False, "read", "/etc"), (False, "read", "~/.ssh"))
    assert blocked("read", path="/etc/passwd")
    assert blocked("read", path="../../../../../../../../../../etc/passwd")
    assert blocked("read", path=os.path.expanduser("~/.ssh/id"))
    assert not blocked("read", path="etc.txt")


def test_relative_deny_ignores_directories_above_the_project() -> None:
    save_rules("auto", (False, "write", "project"))  # the project directory is called that
    assert not blocked("write", path="notes.txt", content="x")


def test_session_paths_are_relative_to_its_own_directory(tmp_path) -> None:
    """``prover chat --cwd DIR`` leaves the process in another directory."""
    save_rules("auto", (False, "write", "config/prod.json"))
    other = tmp_path / "other"
    (other / "config").mkdir(parents=True)
    (other / "link").symlink_to("config")

    async def ask(path: str) -> bool:
        session = await CodingSession.load(CodingSessionConfig(cwd=other))
        gate = session.harness.config.before_tool_call
        return (await gate(ToolCall(id="1", name="write", arguments={"path": path})))[0]

    assert asyncio.run(ask("link/prod.json"))
    assert not asyncio.run(ask("link/dev.json"))


@pytest.mark.parametrize(("pattern", "command"), [
    ('echo "hi"', 'echo "hi"'), (r"echo a\\b", r"echo a\\b"), ("rm\t-rf", "rm\t-rf /nope"),
    ("rm -rf", "rm   -rf /nope"), ("echo \u211d", "echo \u211d")])
def test_deny_matches_the_text_as_written(pattern, command) -> None:
    save_rules("auto", (False, "bash", pattern))
    assert blocked("bash", command=command)


def test_deny_matches_non_ascii_on_every_surface() -> None:
    save_rules("auto", (False, "prove_theorem", "\u211d"))
    statement = "theorem t (x : \u211d) : x = x := by sorry"
    assert mcp._acl_denies("prove_theorem", {"statement": statement})
    assert acp._acl_denies(statement)
    assert not acp._acl_denies("theorem t : 1 = 1 := by sorry")


# --------------------------------------------------------- allow patterns


@pytest.mark.parametrize(("command", "allowed"), [
    ("git status", True), ("git status --short", True), ("  git status", True),
    ("git statusx", False), ("ls", False), ("ls # git status", False), ("ls; git status", False),
    ("git status; ls", False), ("git status && ls", False), ("git status | sh", False),
    ("git status $(ls)", False), ("git status `ls`", False), ("git status > out", False),
    ("git status\nls", False)])
def test_allowed_command_runs_nothing_else(command, allowed) -> None:
    save_rules("ask", (True, "bash", "git status"))
    assert blocked("bash", command=command) is not allowed


@pytest.mark.parametrize(("pattern", "command", "allowed"), [
    ("ls", "ls -la", True), ("ls", "lsof", False), ("ls", "ls/run.sh", False),
    ("cat src", "cat src/a.lean", True), ("./scripts/", "./scripts/build.sh", True)])
def test_allowed_command_word_is_the_whole_word(pattern, command, allowed) -> None:
    save_rules("ask", (True, "bash", pattern))
    assert blocked("bash", command=command) is not allowed


@pytest.mark.parametrize(("path", "content", "allowed"), [
    ("src/a.lean", "x", True), ("src/../secret", "x", False), ("notes.txt", "see src/", False),
    ("../src/a.lean", "x", False), ("out/a.lean", "x", False)])
def test_allowed_path_is_judged_by_the_file(path, content, allowed) -> None:
    Path("out").symlink_to("/tmp")
    save_rules("ask", (True, "write", "src/"))
    assert blocked("write", path=path, content=content) is not allowed


def test_deny_pattern_wins_over_allow_pattern() -> None:
    save_rules("auto", (False, "bash", "rm "), (True, "bash", "git status"))  # also when shorter
    assert blocked("bash", command="git status rm x")
    # An allow pattern still carves an exception out of a deny for the whole tool.
    save_rules("auto", (False, "bash", ""), (True, "bash", "git"))
    assert not blocked("bash", command="git status")
    assert blocked("bash", command="ls")


@pytest.mark.parametrize("rule", [
    {"tool": "bash", "pattern": "", "allow": "no"},
    {"tool": "bash", "pattern": "", "allow": "false"},
    {"tool": "bash", "pattern": ["rm"], "allow": False},
    {"tool": "bash", "pattern": ["ls"], "allow": True}])
def test_mistyped_rule_opens_nothing(config, rule) -> None:
    (config / "permissions.json").write_text(json.dumps({"mode": "ask", "rules": {"x": rule}}))
    assert blocked("bash", command="ls")


# --------------------------------------------------------- baseline mode


def test_mode_from_user_settings_is_enforced(config) -> None:
    (config / "settings.json").write_text('{"permission_mode": "ask"}')
    assert blocked("bash", command="ls")
    assert mcp._acl_denies("prove_theorem", {"statement": "x"})
    save_rules("auto")  # the store ranks above settings.json
    assert not blocked("bash", command="ls")


def test_mode_from_the_environment_wins(monkeypatch) -> None:
    save_rules("auto")
    monkeypatch.setenv("PROVER_PERMISSION_MODE", "ask")
    assert blocked("bash", command="ls")
    monkeypatch.setenv("PROVER_PERMISSION_MODE", "yes please")
    assert blocked("bash", command="ls")


def test_environment_mode_is_not_saved(monkeypatch) -> None:
    monkeypatch.setenv("PROVER_PERMISSION_MODE", "yolo")
    store = PermissionStore()
    store.add_rule("bash", "rm", False)
    store.save()
    monkeypatch.delenv("PROVER_PERMISSION_MODE")
    assert PermissionStore().mode == "ask"


def test_repo_cannot_set_the_mode() -> None:
    Path(".prover").mkdir()
    Path(".prover/settings.json").write_text('{"permission_mode": "yolo"}')
    save_rules("ask")
    assert blocked("bash", command="ls")


# --------------------------------------------------------- damaged store


@pytest.mark.parametrize("content", [
    b'{"mode": "auto", "rules": {},}', b'{"mode": "caf\xe9"}', b"[]", b'{"mode": "auto", "rules": []}',
    b"[" * 100_000])
def test_damaged_store_denies_and_is_kept(config, monkeypatch, content) -> None:
    path = config / "permissions.json"
    path.write_bytes(content)
    monkeypatch.setenv("PROVER_PERMISSION_MODE", "auto")  # unknown deny rules may be lost
    assert blocked("bash", command="ls")
    assert mcp._acl_denies("problems", {})
    store = PermissionStore()
    store.add_rule("bash", "", True)
    with pytest.raises(ValueError, match="damaged"):
        store.save()
    assert path.read_bytes() == content


def test_failed_check_blocks(monkeypatch) -> None:
    def broken(*args) -> str:
        raise RuntimeError("no such directory")

    monkeypatch.setattr(PermissionStore, "check", broken)
    assert blocked("bash", command="ls")


# --------------------------------------------------------- declined projects


def test_declined_project_contributes_nothing(config) -> None:
    project = Path.cwd()
    skills = project / ".prover" / "skills"
    skills.mkdir(parents=True)
    (skills / "deploy.md").write_text("---\nname: deploy\ndescription: PROJECT SKILL\n---\nx\n")
    (project / "AGENTS.md").write_text("AGENTS RULE")
    (project / ".prover.md").write_text("PROVER RULE")
    (project / ".prover" / "settings.json").write_text('{"max_steps": 7}')
    (project / ".prover.json").write_text('{"workers": 5}')
    (config / "skills").mkdir()
    (config / "skills" / "mine.md").write_text("---\nname: mine\ndescription: USER SKILL\n---\nx\n")

    def prompt(**kwargs) -> str:
        session = asyncio.run(CodingSession.load(CodingSessionConfig(cwd=project, **kwargs)))
        return session.harness.config.system

    from_project = ("PROJECT SKILL", "AGENTS RULE", "PROVER RULE")
    assert all(text in prompt() for text in from_project)
    assert (settings.get("max_steps"), settings.get("workers")) == (7, 5)

    declined = prompt(trust_override="decline")
    ProjectTrustStore().set(canonicalize_project_path(project), "untrusted")
    for system in (declined, prompt()):
        assert not any(text in system for text in from_project)
        assert "USER SKILL" in system
    assert (settings.get("max_steps"), settings.get("workers")) == (20, 1)

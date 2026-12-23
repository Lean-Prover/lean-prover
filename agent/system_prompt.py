"""System prompt builder — Tau system_prompt.py port, lean-adapted.

Builds the system prompt from tools, skills, context files, custom prompt
overrides, and extra guidelines.  The lean prover has its own hardcoded
``SYSTEM`` constant in ``prover_loop.py``; this builder is used by the
``CodingSession`` path.
"""

from __future__ import annotations

from typing import Any

PROMPT = """You help with Lean 4 projects: stating theorems, proving them, and finding out what is wrong.

Only Lean decides what is proved. Say that something is proved after `fill_gaps` or `check_file` has confirmed it, and \
never change a statement to make it provable without saying so. Lemma names differ between versions of Mathlib, so look \
them up with `find_lemmas`. When a statement may be false, `disprove` looks for a counterexample."""


def build_system_prompt(
    tools: list | None = None,
    skills: list | None = None,
    custom_prompt: str | None = None,
    append_system_prompt: str | None = None,
    context_files: list[dict[str, str]] | None = None,
    extra_guidelines: str | None = None,
) -> str:
    """Build a system prompt from its components (tau BuildSystemPromptOptions)."""
    parts: list[str] = []

    if custom_prompt:
        parts.append(custom_prompt)
    else:
        parts.append(PROMPT)

    if context_files:
        for file in context_files:
            path = file.get("path", "?")
            content = file.get("content", "")
            if content:
                parts.append(f"<context file=\"{path}\">\n{content}\n</context>")

    if skills:
        formatted_skills = format_skills_for_prompt(skills)
        if formatted_skills:
            parts.append(formatted_skills)

    if extra_guidelines:
        parts.append(extra_guidelines)

    if append_system_prompt:
        parts.append(append_system_prompt)

    return "\n\n".join(parts)


def format_skills_for_prompt(skills: list[Any]) -> str:
    """Format discovered skills for the system prompt (tau format_skills_for_prompt)."""
    visible = [s for s in skills if not getattr(s, "disable_model_invocation", False)]
    if not visible:
        return ""
    lines = ["## Available Skills"]
    for skill in visible:
        name = getattr(skill, "name", str(skill))
        desc = getattr(skill, "description", "")
        lines.append(f"- **{name}**: {desc}")
    return "\n".join(lines)
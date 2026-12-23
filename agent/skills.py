"""Skill discovery and loading — Tau skills.py port, lean-adapted.

``Skill`` is a named, loaded skill file (``SKILL.md``) with optional
``disable_model_invocation`` flag.  Discovery scans the resource dirs from
``TauResourcePaths.skills_dirs``; frontmatter parsing follows the
``---``-delimited convention.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)


@dataclass(frozen=True, slots=True)
class Skill:
    name: str
    description: str
    content: str
    path: Path | None = None
    disable_model_invocation: bool = False


def _iter_skill_files(skills_dir: Path) -> list[Path]:
    files: list[Path] = []
    if not skills_dir.is_dir():
        return files
    for p in sorted(skills_dir.glob("*.md")):
        if p.is_file():
            files.append(p)
    for p in sorted(skills_dir.glob("*/SKILL.md")):
        if p.is_file():
            files.append(p)
    return files


def load_skills(skills_dir: Path | None = None) -> list[Skill]:
    from .paths import ProverPaths

    d = skills_dir or ProverPaths().config_dir / "skills"
    skills, _ = load_skills_with_diagnostics((d,))
    return skills


def load_skills_with_diagnostics(skills_dirs: tuple[Path, ...] = ()) -> tuple[list[Skill], list[Any]]:
    """Load skills from multiple dirs, returning (skills, diagnostics)."""
    skills: list[Skill] = []
    seen_names: set[str] = set()
    diagnostics: list[Any] = []
    for skills_dir in skills_dirs:
        if not skills_dir.is_dir():
            continue
        for p in _iter_skill_files(skills_dir):
            try:
                skill = _parse_skill_file(p)
                if skill is not None and skill.name not in seen_names:
                    seen_names.add(skill.name)
                    skills.append(skill)
            except (OSError, UnicodeDecodeError) as exc:
                diagnostics.append({"kind": "skill_parse_error", "path": str(p), "error": str(exc)})
    return skills, diagnostics


def _unquote_yaml_scalar(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def _parse_skill_file(path: Path) -> Skill | None:
    text = path.read_text(encoding="utf-8", errors="replace")
    default_name = path.parent.name if path.name.upper() == "SKILL.MD" else path.stem
    name = default_name
    description = name
    disable_model_invocation = False
    match = _FRONTMATTER_RE.match(text)
    if match:
        frontmatter = match.group(1)
        body = text[match.end():].strip()
        for line in frontmatter.splitlines():
            line = line.strip()
            if line.startswith("name:"):
                parsed = _unquote_yaml_scalar(line.split(":", 1)[1])
                if parsed:
                    name = parsed
            elif line.startswith("description:"):
                description = _unquote_yaml_scalar(line.split(":", 1)[1])
            elif line.startswith("disable_model_invocation:"):
                val = _unquote_yaml_scalar(line.split(":", 1)[1]).lower()
                disable_model_invocation = val in ("true", "yes", "1")
        return Skill(
            name=name,
            description=description,
            content=body,
            path=path,
            disable_model_invocation=disable_model_invocation,
        )
    return Skill(name=name, description=description, content=text, path=path)


def expand_skill_command(text: str) -> str:
    """Expand a skill invocation (tau expand_skill_command)."""
    skill_name, rest = parse_skill_invocation(text)
    if not skill_name:
        return text.strip()
    skill = _find_skill(skill_name)
    if skill is None:
        return f"Skill not found: {skill_name}"
    if rest:
        return f"{skill.content}\n\n{rest}" if skill.content else rest
    return skill.content


def parse_skill_invocation(text: str) -> tuple[str | None, str | None]:
    """Parse (skill_name, rest) from a skill invocation (tau parse_skill_invocation)."""
    stripped = text.strip()
    if stripped.startswith("/skill:"):
        rest = stripped[len("/skill:"):].strip()
    elif stripped.startswith(("/skill ", "/skill\t")):
        rest = stripped[len("/skill"):].strip()
    else:
        return None, None
    if not rest:
        return None, None
    parts = rest.split(None, 1)
    return parts[0].strip(), parts[1].strip() if len(parts) > 1 else None


def _find_skill(name: str) -> Skill | None:
    from .resources import discover_resources

    skills, _ = load_skills_with_diagnostics(discover_resources().skills_dirs)
    for skill in skills:
        if skill.name == name:
            return skill
    return None
"""TUI themes (ported from huggingface/tau tui/themes — themes are data, not code).

Built-in themes ship as parsed JSON records; custom themes can be dropped
in ~/.prover/themes/*.json with the same shape. A theme is registered with
Textual as a real Theme plus a CSS-variable map, so every screen that uses
$theme variables picks the palette up automatically.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from rich.terminal_theme import TerminalTheme


@dataclass(frozen=True, slots=True)
class TuiTheme:
    """Color palette for the prover TUI (subset of tau's TuiTheme)."""

    name: str
    dark: bool
    screen_background: str
    screen_text: str
    chrome_background: str
    chrome_text: str
    muted_text: str
    sidebar_background: str
    border: str
    prompt_background: str
    prompt_text: str
    prompt_border: str
    accent: str
    success: str
    error: str
    warn: str


# Same blue and white as the website (lean-prover-org-web, src/styles/global.css).
# Text colors keep at least 4.5:1 contrast on every background of their theme.
_PROVER_DARK_JSON = """{
  "name": "prover-dark",
  "dark": true,
  "colors": {
    "screen_background": "#0b1120",
    "screen_text": "#eaf0fd",
    "chrome_background": "#111b33",
    "chrome_text": "#aebbd6",
    "muted_text": "#93a1c0",
    "sidebar_background": "#0f172b",
    "border": "#3d5288",
    "prompt_background": "#111b33",
    "prompt_text": "#eaf0fd",
    "prompt_border": "#83a8ff",
    "accent": "#83a8ff",
    "success": "#4ed494",
    "error": "#ff8fa3",
    "warn": "#f5b26b"
  }
}"""

_PROVER_LIGHT_JSON = """{
  "name": "prover-light",
  "dark": false,
  "colors": {
    "screen_background": "#ffffff",
    "screen_text": "#101b33",
    "chrome_background": "#f3f6fd",
    "chrome_text": "#45516a",
    "muted_text": "#5b6780",
    "sidebar_background": "#f3f6fd",
    "border": "#a9b9dc",
    "prompt_background": "#ffffff",
    "prompt_text": "#101b33",
    "prompt_border": "#2c5ce6",
    "accent": "#2c5ce6",
    "success": "#0b7a45",
    "error": "#b8234a",
    "warn": "#9a5f00"
  }
}"""

_HIGH_CONTRAST_JSON = """{
  "name": "high-contrast",
  "dark": true,
  "colors": {
    "screen_background": "#000000",
    "screen_text": "#ffffff",
    "chrome_background": "#101010",
    "chrome_text": "#ffffff",
    "muted_text": "#b0b0b0",
    "sidebar_background": "#080808",
    "border": "#ffffff",
    "prompt_background": "#101010",
    "prompt_text": "#ffffff",
    "prompt_border": "#7cc4ff",
    "accent": "#7cc4ff",
    "success": "#00ff66",
    "error": "#ff6b6b",
    "warn": "#ffb84d"
  }
}"""

BUILTIN_TUI_THEMES: dict[str, TuiTheme] = {}
_custom_themes: dict[str, TuiTheme] = {}


def _parse_theme(record: dict) -> TuiTheme:
    name = record.get("name")
    if not isinstance(name, str) or not name:
        raise ValueError("theme JSON requires a string 'name'")
    colors = record.get("colors")
    if not isinstance(colors, dict):
        raise TypeError(f"theme {name!r}: 'colors' must be a JSON object")
    fields = TuiTheme.__dataclass_fields__
    missing = [f for f in fields if f not in ("name", "dark") and f not in colors]
    if missing:
        raise ValueError(f"theme {name!r}: missing colors: {', '.join(missing)}")
    dark = record.get("dark", "dark" in name)
    return TuiTheme(name=name, dark=bool(dark),
                    **{f: str(colors[f]) for f in fields if f not in ("name", "dark")})


def _load_builtin_themes() -> None:
    if BUILTIN_TUI_THEMES:
        return
    for raw in (_PROVER_DARK_JSON, _PROVER_LIGHT_JSON, _HIGH_CONTRAST_JSON):
        theme = _parse_theme(json.loads(raw))
        BUILTIN_TUI_THEMES[theme.name] = theme


_load_builtin_themes()


def themes_dir() -> Path:
    from .paths import ProverPaths

    return ProverPaths().themes_dir


def load_custom_themes() -> None:
    """Load user themes from ~/.prover/themes/*.json (tau parity)."""
    _custom_themes.clear()
    d = themes_dir()
    if not d.exists():
        return
    for p in sorted(d.glob("*.json")):
        try:
            theme = _parse_theme(json.loads(p.read_text(encoding="utf-8")))
        except (ValueError, TypeError, json.JSONDecodeError, OSError):
            continue
        if theme.name in BUILTIN_TUI_THEMES:
            continue
        _custom_themes[theme.name] = theme


def available_tui_theme_names() -> tuple[str, ...]:
    """Built-ins first, then custom themes sorted (tau ordering)."""
    return (*BUILTIN_TUI_THEMES, *sorted(_custom_themes))


def get_tui_theme(name: str) -> TuiTheme:
    if not _custom_themes:
        load_custom_themes()
    theme = BUILTIN_TUI_THEMES.get(name) or _custom_themes.get(name)
    if theme is None:
        raise KeyError(f"unknown theme: {name}")
    return theme


def theme_css_variables(theme: TuiTheme) -> dict[str, str]:
    """CSS variables exposed to the app's CSS (tau's theme_css_variables)."""
    return {
        "prover-screen-background": theme.screen_background,
        "prover-chrome-background": theme.chrome_background,
        "prover-sidebar-background": theme.sidebar_background,
        "prover-border": theme.border,
        "prover-muted": theme.muted_text,
        "prover-accent": theme.accent,
        "prover-warn": theme.warn,
        "prover-prompt-border": theme.prompt_border,
    }


def textual_theme_variables(theme: TuiTheme) -> dict[str, str]:
    """Textual Theme color overrides (tau's mapping: primary=accent, etc.)."""
    return {
        "primary": theme.accent,
        "secondary": theme.border,
        "background": theme.screen_background,
        "surface": theme.chrome_background,
        "panel": theme.chrome_background,
        "foreground": theme.screen_text,
        "error": theme.error,
        "warning": theme.warn,
        "success": theme.success,
        # The marked row of a list is a tint: status and tier colors stay readable.
        "block-cursor-background": f"{theme.accent} 28%",
        "block-cursor-foreground": theme.screen_text,
        "block-cursor-blurred-background": f"{theme.accent} 14%",
        "scrollbar": theme.border,
        "scrollbar-hover": theme.accent,
        "scrollbar-active": theme.accent,
        "scrollbar-background": theme.screen_background,
        "scrollbar-background-hover": theme.screen_background,
        "scrollbar-background-active": theme.screen_background,
        "scrollbar-corner-color": theme.screen_background,
    }


def ansi_colors(theme: TuiTheme) -> TerminalTheme:
    """What `cyan`, `green` and the other terminal color names in log lines look like."""
    from textual.color import Color

    cyan, magenta = ("#6cc7ff", "#b3a1ff") if theme.dark else ("#0b6fb8", "#6b46c8")
    background, text, *normal = (
        Color.parse(value).rgb for value in (
            theme.screen_background, theme.screen_text,
            theme.border, theme.error, theme.success, theme.warn,
            theme.accent, magenta, cyan, theme.screen_text,
        )
    )
    return TerminalTheme(background, text, normal)

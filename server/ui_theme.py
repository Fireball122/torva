"""UI colour theme: persisted choice plus a broadcast hook to every connected screen.

Palettes themselves live in ui-src/theme.js (the browser owns colour maths); this module only knows
the names, so a spoken "make it green" can be validated, remembered across restarts and pushed out.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Awaitable, Callable

logger = logging.getLogger("torva.theme")

THEMES = ("blue", "green", "teal", "purple", "pink", "red", "orange", "amber", "white")
DEFAULT = "blue"

# Spoken synonyms. Keep in sync with ALIASES in ui-src/theme.js.
ALIASES = {
    "default": "blue", "original": "blue", "sky": "blue", "cyan": "blue",
    "light blue": "blue", "dark blue": "blue", "navy": "blue", "royal blue": "blue",
    "baby blue": "blue", "ice blue": "blue", "azure": "blue", "cerulean": "blue",
    "emerald": "green", "lime": "green", "mint": "green",
    "light green": "green", "dark green": "green", "forest": "green", "olive": "green",
    "sage": "green", "jade": "green",
    "turquoise": "teal", "aqua": "teal", "aquamarine": "teal", "seafoam": "teal",
    "blue green": "teal", "blue-green": "teal",
    "violet": "purple", "lavender": "purple", "indigo": "purple",
    "light purple": "purple", "dark purple": "purple", "lilac": "purple", "plum": "purple",
    "magenta": "pink", "rose": "pink", "fuchsia": "pink",
    "light pink": "pink", "hot pink": "pink", "salmon": "pink", "blush": "pink", "bubblegum": "pink",
    "crimson": "red", "scarlet": "red", "coral": "red",
    "dark red": "red", "maroon": "red", "burgundy": "red", "ruby": "red", "cherry": "red", "brick": "red",
    "tangerine": "orange", "peach": "orange", "apricot": "orange", "rust": "orange",
    "burnt orange": "orange", "sunset": "orange",
    "gold": "amber", "yellow": "amber", "warm": "amber", "cream": "amber",
    "honey": "amber", "mustard": "amber", "champagne": "amber", "bronze": "amber", "brown": "amber",
    "silver": "white", "grey": "white", "gray": "white", "mono": "white", "monochrome": "white",
    "light grey": "white", "light gray": "white", "charcoal": "white", "black": "white",
    "neutral": "white", "ice": "white", "snow": "white",
}

Sender = Callable[[dict[str, Any]], Awaitable[None]]


def resolve(name: str | None) -> str | None:
    key = (name or "").strip().lower()
    if key in THEMES:
        return key
    return ALIASES.get(key)


def all_names() -> list[str]:
    """Every word that selects a theme, for building router patterns."""
    return sorted(set(THEMES) | set(ALIASES), key=len, reverse=True)


class ThemeState:
    def __init__(self) -> None:
        self._send: Sender | None = None
        self._path: Path | None = None
        self.name = DEFAULT

    def attach(self, sender: Sender, path: Path | None) -> None:
        """Wire the broadcaster and load the saved choice. `path=None` keeps the theme in memory (tests)."""
        self._send = sender
        self._path = path
        if path is not None and path.exists():
            try:
                saved = resolve(json.loads(path.read_text(encoding="utf-8")).get("theme"))
                if saved:
                    self.name = saved
            except (OSError, ValueError) as exc:
                logger.warning("could not read saved theme %s: %s", path, exc)

    async def set(self, name: str) -> str | None:
        """Switch theme everywhere. Returns the canonical name, or None if `name` is unknown."""
        key = resolve(name)
        if key is None:
            return None
        self.name = key
        if self._path is not None:
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                self._path.write_text(json.dumps({"theme": key}), encoding="utf-8")
            except OSError as exc:
                logger.warning("could not save theme: %s", exc)
        if self._send is not None:
            await self._send({"type": "theme", "name": key})
        return key


THEME = ThemeState()

"""Verify zero emojis anywhere in server code, UI, prompts, or CSS."""

from __future__ import annotations

import re

from server.config import SERVER_DIR

EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001F9FF"
    "\U0001FA00-\U0001FAFF"
    "\U00002700-\U000027BF"
    "\U00002600-\U000026FF"
    "]",
    flags=re.UNICODE,
)


def test_zero_emojis_in_server_tree() -> None:
    """Assert no file under server/ contains any emoji codepoints."""
    offenders: list[str] = []
    for path in SERVER_DIR.rglob("*"):
        if not path.is_file():
            continue
        if path.suffix not in {".py", ".html", ".css", ".js", ".svg", ".md", ".txt"}:
            continue
        if path.name == "test_no_emojis.py":
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if EMOJI_RE.search(text):
            offenders.append(str(path.relative_to(SERVER_DIR)))
    assert offenders == [], f"Emoji found in files: {offenders}"


def test_zero_backdrop_filter_blur_in_static() -> None:
    """Assert CSS/HTML never uses backdrop-filter blur."""
    static_dir = SERVER_DIR / "static"
    for path in static_dir.rglob("*"):
        if path.is_file() and path.suffix in {".html", ".css", ".js"}:
            content = path.read_text(encoding="utf-8")
            assert "backdrop-filter" not in content

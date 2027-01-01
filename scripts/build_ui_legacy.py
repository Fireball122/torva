#!/usr/bin/env python3
"""Build Torva UI into server/static with Chrome 74 compatibility fallbacks."""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

# Defaults to the checkout this script lives in, so a second install (the dev instance) builds itself.
ROOT = Path(os.environ.get("TORVA_PROJECT_DIR") or Path(__file__).resolve().parent.parent)
SRC = ROOT / "ui-src"
OUT = ROOT / "server" / "static"


def expand_css(css: str) -> str:
    def inset_repl(match: re.Match[str]) -> str:
        vals = match.group(1).strip().split()
        if len(vals) == 1:
            vals = vals * 4
        elif len(vals) == 2:
            vals = [vals[0], vals[1], vals[0], vals[1]]
        elif len(vals) == 3:
            vals = [vals[0], vals[1], vals[2], vals[1]]
        if len(vals) != 4:
            return match.group(0)
        top, right, bottom, left = vals
        return f"top: {top}; right: {right}; bottom: {bottom}; left: {left};"

    css = re.sub(r"(?<![\w-])inset\s*:\s*([^;{}]+);", inset_repl, css)
    # Chrome 74 ignores overflow: clip. Keep it for modern browsers but provide a hidden fallback.
    css = re.sub(
        r"(?<![\w-])overflow\s*:\s*clip\s*;",
        "overflow: hidden; overflow: clip;",
        css,
    )
    return css


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)

    (OUT / "fonts").mkdir(exist_ok=True)
    for font in (SRC / "fonts").iterdir():
        (OUT / "fonts" / font.name).write_bytes(font.read_bytes())

    for name in ("styles.css", "views.css", "shell.css", "pages.css", "demo.css"):
        css = expand_css((SRC / name).read_text(encoding="utf-8"))
        (OUT / name).write_text(css, encoding="utf-8")

    # compat.js is already ES5 and copied verbatim.
    (OUT / "compat.js").write_text((SRC / "compat.js").read_text(encoding="utf-8"), encoding="utf-8")

    # Hash the built assets (before index) to version asset URLs.
    hash_files = ("app.js", "cards.js", "player.js", "theme.js", "eyes.js", "styles.css", "views.css", "shell.css", "compat.js", "demo.js", "demo-data.js", "demo.css")
    h = hashlib.sha256()
    for name in hash_files:
        h.update(name.encode())
        h.update((OUT / name).read_bytes())
    version = h.hexdigest()[:8]

    html = (SRC / "index.html").read_text(encoding="utf-8")
    replacements = {
        'href="styles.css"': f'href="/static/styles.css?v={version}"',
        'href="views.css"': f'href="/static/views.css?v={version}"',
        'href="shell.css"': f'href="/static/shell.css?v={version}"',
        'src="compat.js"': f'src="/static/compat.js?v={version}"',
        'src="eyes.js"': f'src="/static/eyes.js?v={version}"',
        'src="cards.js"': f'src="/static/cards.js?v={version}"',
        'src="player.js"': f'src="/static/player.js?v={version}"',
        'src="theme.js"': f'src="/static/theme.js?v={version}"',
        '"demo.css"': f'"/static/demo.css?v={version}"',
        '"demo-data.js"': f'"/static/demo-data.js?v={version}"',
        '"demo.js"': f'"/static/demo.js?v={version}"',
        '"app.js"': f'"/static/app.js?v={version}"',
    }
    for old, new in replacements.items():
        if old not in html:
            raise SystemExit(f"expected {old!r} in index.html")
        html = html.replace(old, new)
    (OUT / "index.html").write_text(html, encoding="utf-8")

    # demo.html stays a simple redirect to index.html?demo=1 (copy as-is).
    if (SRC / "demo.html").exists():
        (OUT / "demo.html").write_text((SRC / "demo.html").read_text(encoding="utf-8"), encoding="utf-8")

    print(f"UI built into {OUT} (version {version})")


if __name__ == "__main__":
    main()

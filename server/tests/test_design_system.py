"""The display's design rules (see the head of ui-src/styles.css), so the interface cannot drift back into many styles."""
from __future__ import annotations

import re

import pytest

from server.config import PROJECT_ROOT

UI = PROJECT_ROOT / "ui-src"
SHEETS = ("styles.css", "views.css", "shell.css")


def _css(name: str) -> str:
    text = (UI / name).read_text(encoding="utf-8")
    return re.sub(r"/\*[\s\S]*?\*/", "", text)


def _rules(name: str) -> list[tuple[str, str]]:
    return [(sel.strip(), body) for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", _css(name)) if not sel.strip().startswith(":root")]


def _all() -> list[tuple[str, str, str]]:
    return [(name, sel, body) for name in SHEETS for sel, body in _rules(name)]


def test_the_typeface_is_shipped_with_its_licence_and_reloads_displays() -> None:
    from server.main import UI_HASH_FILES

    assert (UI / "fonts/figtree.woff2").stat().st_size > 10_000
    assert "Open Font License" in (UI / "fonts/OFL.txt").read_text(encoding="utf-8")
    assert 'url("fonts/figtree.woff2")' in (UI / "styles.css").read_text(encoding="utf-8")
    assert "fonts/figtree.woff2" in UI_HASH_FILES


def test_every_text_size_comes_from_the_scale() -> None:
    wrong = [(n, s, m) for n, s, b in _all() for m in re.findall(r"font-size:\s*([^;]+);", b) if not re.fullmatch(r"var\(--t[1-7]\)", m)]
    assert not wrong, wrong
    root = (UI / "styles.css").read_text(encoding="utf-8")
    sizes = [int(x) for x in re.findall(r"--t[1-7]:\s*(\d+)px", root)]
    assert len(sizes) == 7 and min(sizes) >= 18, "nothing on a wall display is smaller than 18px"


def test_two_weights_no_capitals_no_italics() -> None:
    for name, sel, body in _all():
        for weight in re.findall(r"font-weight:\s*([^;]+);", body):
            assert weight in ("var(--regular)", "var(--strong)", "inherit") or sel == "@font-face", (name, sel, weight)
        assert "text-transform: uppercase" not in body, (name, sel)
        assert "font-style: italic" not in body, (name, sel)


def test_spacing_sits_on_the_grid() -> None:
    wrong = []
    for name, sel, body in _all():
        for prop, value in re.findall(r"(?<![\w-])(margin|margin-\w+|padding|padding-\w+|gap|column-gap|row-gap):\s*([^;]+);", body):
            for px in re.findall(r"(?<![\w.])-?(\d+(?:\.\d+)?)px", value):
                if float(px) % 4 and float(px) not in (6.0,):
                    wrong.append((name, sel, prop, value))
    assert not wrong, wrong


def test_no_glows_shadows_or_decorative_gradients() -> None:
    for name, sel, body in _all():
        assert "box-shadow" not in body and "text-shadow" not in body and "filter:" not in body, (name, sel)
        assert "radial-gradient" not in body, (name, sel)
        if "linear-gradient" in body:
            assert re.search(r"scrim|video-hud", sel), (name, sel, "a gradient may only make text readable over a picture")
    eyes = (UI / "eyes.js").read_text(encoding="utf-8")
    assert "shadowBlur" not in eyes and "createRadialGradient" not in eyes


def test_touch_targets_are_large_enough() -> None:
    root = (UI / "styles.css").read_text(encoding="utf-8")
    assert int(re.search(r"--tap:\s*(\d+)px", root).group(1)) >= 60
    small = []
    for name, sel, body in _all():
        if re.search(r"(^|[\s.])(btn|menu-row|toggle-row|app-btn|device-tile|row-x|field|video-btn)\b(?!.*::)", sel) and " " not in sel:
            for h in re.findall(r"(?<![\w-])(?:min-)?height:\s*(\d+)px", body):
                if int(h) < 60:
                    small.append((name, sel, h))
    assert not small, small


def test_every_class_in_the_sheets_is_used() -> None:
    source = "".join((UI / f).read_text(encoding="utf-8") for f in ("index.html", "app.js", "cards.js", "player.js", "theme.js"))
    source += "".join(p.read_text(encoding="utf-8") for p in (PROJECT_ROOT / "server/pages").glob("*.html"))
    names = {c for _n, sel, _b in _all() for c in re.findall(r"\.([a-zA-Z][\w-]*)", sel)}
    unused = sorted(c for c in names if not re.search(rf"(?<![\w-]){re.escape(c)}(?![\w-])", source))
    assert not unused, unused


@pytest.mark.parametrize("name", ["index.html", "cards.js", "app.js"])
def test_the_interface_talks_like_a_person(name: str) -> None:
    text = (UI / name).read_text(encoding="utf-8")
    for jargon in ("hot-swap", "Hot-swap", "openWakeWord model", "ONNX\u2026", "Whisper majority", "TELEMETRY", "LIVE LOOKUP", "HANDS-FREE"):
        assert jargon not in text, jargon


def test_win_chance_is_never_made_up() -> None:
    cards = (UI / "cards.js").read_text(encoding="utf-8")
    assert "0.54, 0.61" not in cards and "never drawn from nothing" in cards

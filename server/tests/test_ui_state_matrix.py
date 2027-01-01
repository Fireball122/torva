"""Static guards for the kiosk UI state matrix.

The display cannot run in CI, so these check the shipped source for the pieces the
visual review depends on: the mic mute state, the offline banner, the dev-only
`?_state=` override and its production gate, touch targets (test_design_system.py) and no emoji.
"""

from __future__ import annotations

import re

from server.config import PROJECT_ROOT

UI = PROJECT_ROOT / "ui-src"


def _read(name: str) -> str:
    return (UI / name).read_text(encoding="utf-8")


def test_index_has_mic_state_offline_banner_and_glance() -> None:
    html = _read("index.html")
    for needle in ('id="mic-state"', 'id="offline-banner"', 'id="chrome-glance"', 'id="ambient-glance"', 'id="menu-drawer"', 'id="mic-btn"'):
        assert needle in html, needle
    # the mute control is a real button with a pressed state and a text label
    assert re.search(r'<button[^>]+id="mic-state"[^>]+aria-pressed="false"', html)
    assert 'id="mic-state-label"' in html


def test_mic_state_drives_off_existing_state_frames_and_sends_mute_frame() -> None:
    js = _read("app.js")
    assert 'type: "mute"' in js
    assert "micMuted" in js
    assert "function updateMicState" in js
    # phase and mute both feed the indicator (updateWakeUi runs on every phase change; renderTick covers the rest)
    assert re.search(r"function updateWakeUi\(\) \{[\s\S]*?updateMicState\(\);\s*\}", js)
    assert re.search(r"function renderTick\(\) \{[\s\S]*?updateMicState\(\)", js)


def test_dev_state_override_is_gated_and_documented() -> None:
    js = _read("app.js")
    assert "_state" in js
    gate = re.search(r"function devOverridesAllowed\(\)[\s\S]*?\n  \}", js)
    assert gate, "dev gate function missing"
    body = gate.group(0)
    assert "localhost" in body and "__TORVA_DEV__" in body
    # the override is only read after the gate says yes
    read_at = js.index('get("_state")')
    assert "if (!devOverridesAllowed()) return out;" in js[max(0, read_at - 400) : read_at]
    assert "?_state=" in _read("README.txt")


def test_every_card_type_has_overflow_sample_and_state_meta() -> None:
    cards = _read("cards.js")
    for fn in ("function stateMeta", "function devSample"):
        assert fn in cards, fn
    for kind in ("empty", "error", "offline", "overflow"):
        assert kind in cards
    types = re.search(r"const RENDERERS = \{([\s\S]*?)\n  \};", cards)
    assert types
    for card_type in ("weather", "timer", "directions", "recipe", "music", "lists", "home", "devices", "energy", "servers", "notice", "camera", "sports", "briefing", "search", "calendar"):
        assert re.search(rf"\b{card_type}\b", types.group(1)), card_type
        assert re.search(rf"\b{card_type}\s*[:(]", cards[cards.index("function devSample") :]), card_type


def test_no_emoji_or_pictographs_in_ui_sources() -> None:
    pictograph = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF\u2B50\u2B06\u2B07\u2705\u274C]")
    for name in ("index.html", "app.js", "cards.js", "styles.css", "views.css", "shell.css", "theme.js"):
        text = _read(name)
        assert not pictograph.search(text), name

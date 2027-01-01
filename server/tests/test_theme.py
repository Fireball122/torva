"""Theme switching: routing of spoken requests, persistence, and the broadcast to the display."""
import json

import pytest

from server.router import try_route
from server.tools import theme as theme_tool
from server.ui_theme import THEME, ThemeState, resolve


@pytest.mark.parametrize(
    "text,color",
    [
        ("change the theme to green", "green"),
        ("set the color to red", "red"),
        ("make it purple", "purple"),
        ("make the eyes pink", "pink"),
        ("switch to the orange theme", "orange"),
        ("go back to the default colors", "default"),
        ("change the theme to emerald", "emerald"),
        ("I want a teal theme please", "teal"),
    ],
)
@pytest.mark.asyncio
async def test_router_sends_theme_requests_to_the_theme_tool(text: str, color: str) -> None:
    routed = await try_route(text, None)
    assert routed is not None and routed.tool_call == {"name": "theme", "args": {"color": color}}, text


@pytest.mark.parametrize(
    "text",
    ["turn the lights red", "make the bedroom lights green", "what color is the sky", "what is a banana yellow"],
)
@pytest.mark.asyncio
async def test_router_does_not_hijack_other_colour_talk(text: str) -> None:
    routed = await try_route(text, None)
    assert routed is None or (routed.tool_call or {}).get("name") != "theme", text


@pytest.mark.asyncio
async def test_set_broadcasts_and_persists(tmp_path) -> None:
    sent: list[dict] = []

    async def sender(frame: dict) -> None:
        sent.append(frame)

    path = tmp_path / "ui_theme.json"
    state = ThemeState()
    state.attach(sender, path)
    assert await state.set("Emerald") == "green"
    assert sent == [{"type": "theme", "name": "green"}]
    assert json.loads(path.read_text()) == {"theme": "green"}

    reloaded = ThemeState()
    reloaded.attach(sender, path)
    assert reloaded.name == "green"  # survives a restart


@pytest.mark.asyncio
async def test_unknown_colour_is_refused_and_changes_nothing() -> None:
    state = ThemeState()
    assert await state.set("chartreuse-ish") is None
    assert state.name == "blue"


def test_aliases_resolve() -> None:
    assert resolve("Crimson") == "red" and resolve("grey") == "white" and resolve("nonsense") is None


@pytest.mark.asyncio
async def test_tool_reports_and_lists_colours() -> None:
    from server.config import Settings

    assert "green" in (await theme_tool.run({}, Settings()))["summary"]
    assert "don't have" in (await theme_tool.run({"color": "ultraviolet"}, Settings()))["summary"]
    THEME.name = "blue"
    assert (await theme_tool.run({"color": "blue"}, Settings()))["summary"] == "Already blue."

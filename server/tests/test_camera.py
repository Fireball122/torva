"""The camera tool: spoken phrases route to it, and it asks the display to open the camera card."""
import pytest

from server.config import Settings
from server.router import try_route
from server.tools import camera
from server.ui_bus import UiBus


@pytest.mark.parametrize(
    "text",
    ["take a picture", "Take a photo.", "snap a selfie", "can you take a quick pic", "what do you see", "room check", "take me a picture"],
)
@pytest.mark.asyncio
async def test_picture_requests_route_to_the_camera_tool(text: str) -> None:
    routed = await try_route(text, None)
    assert routed is not None and routed.tool_call == {"name": "camera", "args": {}}, text


@pytest.mark.parametrize(
    "text,expected",
    [
        ("what time is it", "It's 12:34 AM."),
        ("What's the time?", "It's 12:34 AM."),
        ("what day is it", "It's Friday, December 18th."),
        ("what's the date", "It's Friday, December 18th."),
        ("what is today's date", "It's Friday, December 18th."),
    ],
)
@pytest.mark.asyncio
async def test_clock_questions_are_answered_from_the_clock_not_the_llm(monkeypatch: pytest.MonkeyPatch, text: str, expected: str) -> None:
    from datetime import datetime

    import server.router as router

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return datetime(2026, 12, 18, 0, 34)

    monkeypatch.setattr(router, "datetime", FixedDateTime)
    routed = await try_route(text, None)
    assert routed is not None and routed.reply == expected and routed.tool_call is None


@pytest.mark.parametrize("n,s", [(1, "1st"), (2, "2nd"), (3, "3rd"), (4, "4th"), (11, "11th"), (12, "12th"), (13, "13th"), (21, "21st"), (22, "22nd"), (23, "23rd"), (30, "30th")])
def test_ordinals(n: int, s: str) -> None:
    from server.router import _ordinal

    assert _ordinal(n) == s


@pytest.mark.asyncio
async def test_time_in_another_city_still_goes_to_the_llm() -> None:
    routed = await try_route("what time is it in Tokyo", None)
    assert routed is None or routed.intent != "time"


@pytest.mark.asyncio
async def test_tool_tells_the_display_to_open_the_camera(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict] = []

    async def sender(frame: dict) -> None:
        sent.append(frame)

    bus = UiBus()
    bus.attach(sender)
    monkeypatch.setattr(camera, "UI_BUS", bus)
    out = await camera.run({}, Settings())
    assert sent == [{"type": "open_card", "card_type": "camera"}]
    assert out["data"] == {"action": "take_picture"} and out["summary"]


@pytest.mark.asyncio
async def test_tool_is_honest_when_no_display_is_attached(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(camera, "UI_BUS", UiBus())
    out = await camera.run({}, Settings())
    assert "isn't connected" in out["summary"]

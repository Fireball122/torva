"""Whisper drops the "r" from "timer" on the Echo mic: 'Set a time of for 10 minutes' must still set a timer."""
import asyncio

import pytest

from server import router as router_mod
from server.router import try_route
from server.timers import TimerManager


@pytest.fixture(autouse=True)
def _clean_global_state(monkeypatch: pytest.MonkeyPatch):
    from server.tools import recipes

    monkeypatch.setattr(recipes, "_active", None)
    monkeypatch.setattr(router_mod, "_music_playing", lambda: False)


@pytest.mark.parametrize(
    "text,seconds",
    [
        ("Set a time of for 10 minutes", 600),
        ("set a time for ten minutes", 600),
        ("start time for 5 minutes", 300),
        ("make a time of for two minutes", 120),
    ],
)
def test_dropped_r_still_sets_the_timer(text: str, seconds: int) -> None:
    mgr = TimerManager()
    routed = asyncio.run(try_route(text, mgr))
    assert routed is not None and routed.intent == "set_timer", text
    assert [t["total_seconds"] for t in mgr.list_active()] == [seconds]


@pytest.mark.parametrize("text", ["set the time to 5 pm", "what time is it", "set the time for the oven clock", "it is time for dinner"])
def test_ordinary_time_sentences_are_not_timers(text: str) -> None:
    mgr = TimerManager()
    routed = asyncio.run(try_route(text, mgr))
    assert not mgr.list_active()
    assert routed is None or routed.intent != "set_timer"

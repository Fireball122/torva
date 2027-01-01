"""The home screen stays quiet: alarms are one line and an answer, and what fills the screen is the user's choice."""
import asyncio

import pytest

from server.config import Settings
from server.router import try_route
from server.timers import TimerManager
from server.tools import display as display_tool
from server.tools import timers as timers_tool


@pytest.fixture()
def alarms(monkeypatch):
    def make(*times):
        mgr = TimerManager()
        monkeypatch.setattr(timers_tool, "_manager", mgr)

        async def fill():
            for hour, minute, label in times:
                await mgr.add_alarm(hour, minute, label=label)

        asyncio.run(fill())
        return mgr

    return make


async def _ask(text: str, mgr: TimerManager) -> dict:
    routed = await try_route(text, mgr)
    assert routed is not None and routed.tool_call, text
    assert routed.tool_call["name"] == "timers", text
    return await timers_tool.run(routed.tool_call["args"], Settings())


@pytest.mark.parametrize("text", ["what alarms do I have", "what are my alarms", "list my alarms", "how many alarms do I have", "do I have any alarms set"])
def test_asking_about_alarms_reads_every_time(alarms, text: str) -> None:
    mgr = alarms((6, 0, ""), (7, 30, "Work"), (9, 15, ""))
    result = asyncio.run(_ask(text, mgr))
    assert result["summary"].startswith("You have 3 alarms: ")
    for part in ("6am", "7:30am for Work", "9:15am"):
        assert part in result["summary"]
    assert "card" not in result


@pytest.mark.parametrize("text", ["what time are the others", "what time are the other alarms for", "when are the others"])
def test_the_others_leaves_out_the_one_on_screen(alarms, text: str) -> None:
    mgr = alarms((6, 0, ""), (7, 30, "Work"), (9, 15, ""))
    first = mgr.list_active("alarm")[0]
    summary = asyncio.run(_ask(text, mgr))["summary"]
    assert summary.startswith("The others are at ")
    spoken = {"06:00": "6am", "07:30": "7:30am", "09:15": "9:15am"}[mgr._entries[first["id"]].wall_hhmm]
    assert f" {spoken}" not in summary.replace("7:30am for Work", "7:30am")


def test_one_or_no_alarm(alarms) -> None:
    assert asyncio.run(_ask("what alarms do I have", alarms()))["summary"] == "You have no alarms set."
    assert asyncio.run(_ask("when is my alarm", alarms((6, 0, ""))))["summary"] == "Your alarm is at 6am."


def test_the_card_only_comes_when_asked_to_show(alarms) -> None:
    assert asyncio.run(_ask("show my alarms", alarms((6, 0, ""))))["card"]["type"] == "timer"


@pytest.mark.parametrize("text", ["set an alarm for 6 am", "cancel my alarm"])
def test_setting_or_cancelling_an_alarm_opens_nothing(alarms, text: str) -> None:
    routed = asyncio.run(try_route(text, alarms((7, 0, ""))))
    assert routed.intent in ("set_alarm", "cancel_alarm") and not routed.telemetry


def test_the_model_setting_an_alarm_opens_nothing_either(alarms) -> None:
    alarms()
    for args in ({"action": "set_alarm", "hour": 6}, {"action": "cancel_alarm"}):
        result = asyncio.run(timers_tool.run(args, Settings()))
        assert "card" not in result and "telemetry" not in result


@pytest.mark.parametrize(
    "text, action",
    [
        ("don't let timers fill the screen", "timers_small"),
        ("don't make timers full screen", "timers_small"),
        ("keep timers small", "timers_small"),
        ("let timers fill the screen", "timers_full"),
        ("make timers full screen again", "timers_full"),
        ("open the menu", "menu"),
        ("show me the settings", "menu"),
    ],
)
def test_screen_choices_by_voice(monkeypatch, text: str, action: str) -> None:
    sent: list = []

    async def send(payload):
        sent.append(payload)
        return True

    monkeypatch.setattr(display_tool.UI_BUS, "send", send)
    routed = asyncio.run(try_route(text, TimerManager()))
    assert routed.tool_call == {"name": "display", "args": {"action": action}}
    asyncio.run(display_tool.run(routed.tool_call["args"], Settings()))
    assert sent == [{"type": "display_mode", "mode": action}]


@pytest.mark.parametrize("text", ["set a timer for 5 minutes", "set an alarm for 7", "what time is it", "what are the others up to", "cancel the alarm"])
def test_ordinary_requests_are_not_swallowed(text: str) -> None:
    routed = asyncio.run(try_route(text, TimerManager()))
    assert routed is None or routed.intent not in ("list_alarms", "display")

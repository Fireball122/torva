"""Everyday requests other home assistants are known to fumble: commands for later, weekday alarms, pausing a timer,
sums, dates, and lists. The sentences are the ones people say."""
from __future__ import annotations

import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import server.main as main_mod
from server import day_facts
from server.config import Settings
from server.later import LATER, has_a_when, parse_later
from server.router import RouteResult, try_route
from server.tests.test_audit_conversation import _device
from server.tests.test_homelab_exposure import SETTINGS, Home, _ent
from server.timers import TimerManager, ringable
from server.tools import later as later_tool
from server.tools import lists, units
from server.tools import timers as timers_tool
from server.tools import weather

ROOT = Path(__file__).resolve().parents[2]
TODAY = date(2026, 3, 4)  # a Wednesday


@pytest.fixture()
def runtime():
    app = main_mod.create_app(preload_stt=False)
    with TestClient(app):
        yield app.state.runtime


@pytest.fixture()
def waiting():
    before, LATER.manager = LATER.manager, TimerManager()
    yield LATER.manager
    LATER.manager = before


async def _route(text: str, timers: TimerManager | None = None) -> RouteResult | None:
    return await try_route(text, timers or TimerManager())


# ------------------------------------------------------------------------------------------------- a command for later
@pytest.mark.parametrize(
    ("said", "expected"),
    [
        ("turn off the lights in 10 minutes", {"command": "turn off the lights", "in_seconds": 600}),
        ("in half an hour turn off the kitchen lights", {"command": "turn off the kitchen lights", "in_seconds": 1800}),
        ("can you turn off the fan at 10 pm", {"command": "turn off the fan", "time": "22:00"}),
        ("turn on the porch light at sunset", {"command": "turn on the porch light", "sun": "sunset"}),
        ("turn on the fan for 20 minutes", {"command": "turn off the fan", "in_seconds": 1200, "first": "turn on the fan"}),
        ("turn off the lights tomorrow at 7 am", {"command": "turn off the lights", "time": "07:00", "date": "2026-03-05"}),
        ("set a sleep timer for 30 minutes", {"command": "stop the music", "in_seconds": 1800}),
        ("sleep timer 45 minutes", {"command": "stop the music", "in_seconds": 2700}),
        ("stop the music in 30 minutes", {"command": "stop the music", "in_seconds": 1800}),
        ("turn off the lights every night at 11", {"command": "turn off the lights", "time": "23:00", "repeat_days": list(range(7))}),
    ],
)
def test_a_time_in_a_command_is_understood(said: str, expected: dict[str, Any]) -> None:
    assert parse_later(said, TODAY) == {"action": "add", **expected}


@pytest.mark.parametrize(
    "said",
    [
        "turn off the lights", "set a timer for 10 minutes", "remind me to turn off the oven in 10 minutes", "play thriller at midnight",
        "turn off the lights when the movie ends", "set an alarm for 7", "turn off the timer in 5 minutes", "what happens in 10 minutes",
    ],
)
def test_other_sentences_are_not_scheduled(said: str) -> None:
    assert parse_later(said, TODAY) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "said",
    ["turn off the lights when the movie ends", "turn off the lights after the timer", "turn off the light in 5",
     "turn on the lights if it gets dark", "turn everything off"],
)
async def test_a_condition_is_never_done_right_away(said: str) -> None:
    assert await _route(said) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["I've set an alarm for 8:45 AM tomorrow,", "I have set a timer for ten minutes", "I just set an alarm for 7"])
async def test_a_report_is_not_a_request(said: str) -> None:
    """The first is Torva's own voice, picked up by the microphone."""
    timers = TimerManager()
    assert await _route(said, timers) is None and timers.list_active() == []


def test_only_a_time_counts_as_a_when() -> None:
    assert has_a_when("turn off the lights in ten minutes")
    assert not has_a_when("turn off the lights in the kitchen")


@pytest.mark.asyncio
async def test_scheduling_checks_the_device_without_switching_it(monkeypatch: pytest.MonkeyPatch, waiting: TimerManager) -> None:
    home = Home(monkeypatch, [_ent("light.kitchen", "Kitchen Light", "kitchen", "Kitchen")])
    ok = await later_tool.run({"action": "add", "command": "turn off the kitchen light", "in_seconds": 600}, SETTINGS)
    assert ok["summary"] == "Okay, I'll turn off the kitchen light in 10 minutes."
    bad = await later_tool.run({"action": "add", "command": "turn off the garden fountain", "in_seconds": 600}, SETTINGS)
    assert "Okay" not in bad["summary"]
    assert home.posts == []
    assert [w["label"] for w in LATER.waiting()] == ["turn off the kitchen light"]


@pytest.mark.asyncio
async def test_doors_are_locked_later_but_never_opened(monkeypatch: pytest.MonkeyPatch, waiting: TimerManager) -> None:
    home = Home(monkeypatch, [_ent("lock.main", "Front Door"), _ent("cover.garage_door", "Garage Door")])
    for command in ("unlock the front door", "open the garage door", "turn on the front door"):
        refused = await later_tool.run({"action": "add", "command": command, "in_seconds": 60}, SETTINGS)
        assert "I won't" in refused["summary"], command
    # The second half of "... for five minutes" is gated as well.
    refused = await later_tool.run(
        {"action": "add", "command": "turn off the front door", "first": "turn on the front door", "in_seconds": 60}, SETTINGS
    )
    assert "I won't" in refused["summary"]
    assert LATER.waiting() == [] and home.posts == []
    done = await later_tool.run({"action": "add", "command": "lock the front door", "in_seconds": 60}, SETTINGS)
    assert done["summary"].startswith("Okay, I'll lock the front door")


@pytest.mark.asyncio
async def test_on_for_a_while_switches_now_and_back_later(monkeypatch: pytest.MonkeyPatch, waiting: TimerManager) -> None:
    home = Home(monkeypatch, [_ent("light.kitchen", "Kitchen Light", "kitchen", "Kitchen")])
    routed = await _route("turn on the kitchen light for 20 minutes")
    assert routed is not None and routed.tool_call is not None
    said = await later_tool.run(routed.tool_call["args"], SETTINGS)
    assert said["summary"] == "Done, I'll turn off the kitchen light in 20 minutes."
    assert len(home.posts) == 1
    assert [w["label"] for w in LATER.waiting()] == ["turn off the kitchen light"]


@pytest.mark.asyncio
async def test_what_was_scheduled_can_be_heard_and_cancelled(waiting: TimerManager) -> None:
    await later_tool.run({"action": "add", "command": "stop the music", "in_seconds": 1800}, SETTINGS)
    assert (await later_tool.run({"action": "list"}, SETTINGS))["summary"].startswith("Coming up: stop the music")
    undo = await _route("cancel that")
    assert undo is not None and undo.tool_call is not None
    assert (await later_tool.run(undo.tool_call["args"], SETTINGS))["summary"] == "Okay, I won't stop the music."
    assert LATER.waiting() == []


def test_a_due_command_runs_quietly_and_speaks_only_on_failure(runtime: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    ran: list[tuple[str, dict[str, Any]]] = []
    said: list[str] = []
    answer = {"summary": "Turned off Kitchen Light."}

    async def execute(name: str, args: dict[str, Any], *a: Any, **k: Any) -> dict[str, Any]:
        ran.append((name, args))
        return answer

    async def say(text: str, device_id: Any = None) -> None:
        said.append(text)

    monkeypatch.setattr(runtime.registry, "execute", execute)
    monkeypatch.setattr(runtime, "say", say)

    async def due(command: str) -> None:
        entry = await TimerManager().add_reminder(command, time.time() + 60, media={"device": "echo"})
        await runtime._on_later_due(entry)

    asyncio.run(due("turn off the kitchen light"))
    assert ran == [("home", {"action": "control", "query": "the kitchen light", "command": "off"})] and said == []
    answer = {"summary": "I couldn't reach Home Assistant."}
    asyncio.run(due("turn off the kitchen light"))
    assert said == ["I was supposed to turn off the kitchen light, but it didn't work."]


def test_scheduled_commands_survive_a_restart(tmp_path: Path) -> None:
    import asyncio

    path = tmp_path / "later.db"
    asyncio.run(TimerManager(db_path=path).add_reminder("turn off the fan", time.time() + 600, media={"device": "echo"}))
    kept = TimerManager(db_path=path).list_active()
    assert [w["label"] for w in kept] == ["turn off the fan"]


# ----------------------------------------------------------------------------------------------------- timers and alarms
def test_every_button_on_the_timer_card_has_an_action() -> None:
    """Pause, Resume and Add a minute were drawn for months while the tool knew none of them."""
    cards = (ROOT / "ui-src" / "cards.js").read_text(encoding="utf-8")
    used = set()
    for call in re.findall(r"timerArgs\(\{ action: ([^,}]+)", cards):
        used.update(re.findall(r'"(\w+)"', call))
    known = set(timers_tool.TOOL_SPEC["function"]["parameters"]["properties"]["action"]["enum"])
    assert {"pause", "resume", "extend", "cancel"} <= used <= known


@pytest.mark.asyncio
async def test_the_timer_card_buttons_work(monkeypatch: pytest.MonkeyPatch) -> None:
    timers = TimerManager()
    monkeypatch.setattr(timers_tool, "_manager", timers)
    entry = await timers.add_timer(600, label="pasta")

    async def press(**args: Any) -> dict[str, Any]:
        await timers_tool.run({**args, "cancel_id": entry.id}, Settings())
        return (timers.list_active() or [{}])[0]

    assert (await press(action="pause"))["paused"]
    longer = await press(action="extend", seconds=60)
    assert longer["paused"] and longer["remaining_seconds"] in {659, 660}
    assert not (await press(action="resume"))["paused"]
    assert await press(action="cancel") == {}


@pytest.mark.asyncio
async def test_a_paused_timer_keeps_its_time_and_is_kept_from_the_echo(tmp_path: Path) -> None:
    now = [1_800_000_000.0]
    path = tmp_path / "timers.db"
    timers = TimerManager(db_path=path, clock=lambda: now[0])
    await timers.add_timer(600, label="pasta")
    now[0] += 60
    paused = await _route("pause the timer", timers)
    assert paused is not None and paused.reply == "Paused your pasta timer with 9 minutes left."
    assert ringable(timers.list_active()) == []

    now[0] += 3600
    timers = TimerManager(db_path=path, clock=lambda: now[0])  # a restart an hour later
    shown = timers.list_active()[0]
    assert shown["paused"] and shown["remaining_seconds"] == 540
    await _route("resume the timer", timers)
    shown = timers.list_active()[0]
    assert not shown["paused"] and shown["remaining_seconds"] == 540
    assert len(ringable(timers.list_active())) == 1


@pytest.mark.asyncio
async def test_time_can_be_taken_off_but_not_more_than_is_left() -> None:
    timers = TimerManager()
    await timers.add_timer(600, label="pasta")
    changed = await _route("take 2 minutes off the timer", timers)
    assert changed is not None and "8 minutes left" in changed.reply
    refused = await _route("take 20 minutes off the timer", timers)
    assert refused is not None and "only has" in refused.reply
    assert timers.list_active()[0]["remaining_seconds"] in {479, 480}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("said", "days", "words"),
    [
        ("set an alarm for 7 on weekdays", [0, 1, 2, 3, 4], "every weekday"),
        ("wake me up every weekday at 7", [0, 1, 2, 3, 4], "every weekday"),
        ("wake me up at 7 every monday and friday", [0, 4], "Monday and Friday"),
    ],
)
async def test_weekday_alarms(tmp_path: Path, said: str, days: list[int], words: str) -> None:
    path = tmp_path / "timers.db"
    timers = TimerManager(db_path=path)
    reply = await _route(said, timers)
    assert reply is not None and words in reply.reply, reply
    alarm = TimerManager(db_path=path).list_active(kind="alarm")[0]
    assert datetime.fromtimestamp(alarm["fire_at"]).weekday() in days
    assert not alarm["repeat_daily"]  # the Echo re-arms a daily alarm by itself, on days it should stay quiet


@pytest.mark.asyncio
async def test_the_model_names_days_instead_of_numbering_them(monkeypatch: pytest.MonkeyPatch) -> None:
    """Asked for "6 on weekdays" as numbers, the model answered [1, 2, 3, 4, 5]: Tuesday to Saturday."""
    from server.tools import routines

    for spec in (timers_tool.TOOL_SPEC, routines.TOOL_SPEC):
        assert spec["function"]["parameters"]["properties"]["days"]["items"]["enum"][0] == "monday"
    timers = TimerManager()
    monkeypatch.setattr(timers_tool, "_manager", timers)
    names = ["monday", "Tuesday", "wednesday", "thursday", "friday"]
    await timers_tool.run({"action": "set_alarm", "hour": 6, "minute": 0, "days": names}, Settings())
    assert timers.list_active()[0]["repeat"] == "every weekday"


@pytest.mark.asyncio
async def test_an_alarm_for_tomorrow_is_for_tomorrow() -> None:
    timers = TimerManager()
    reply = await _route("set an alarm for tomorrow at 8", timers)
    assert reply is not None and reply.reply == "Alarm set for 8:00 AM tomorrow."
    assert datetime.fromtimestamp(timers.list_active()[0]["fire_at"]).date() == date.today() + timedelta(days=1)


@pytest.mark.asyncio
async def test_cancelling_one_alarm_never_removes_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    timers = TimerManager()
    await timers.add_alarm(7, 0)
    await timers.add_alarm(9, 30)
    asked = await _route("cancel my alarm", timers)
    assert asked is not None and "Which one" in asked.reply
    monkeypatch.setattr(timers_tool, "_manager", timers)
    await timers_tool.run({"action": "cancel_alarm"}, Settings())  # the model naming no alarm used to wipe them all
    assert len(timers.list_active()) == 2
    await _route("cancel my 7 am alarm", timers)
    assert [datetime.fromtimestamp(a["fire_at"]).hour for a in timers.list_active()] == [9]


# ------------------------------------------------------------------------------------------- sums, dates, other places
@pytest.mark.parametrize(
    ("said", "answer"),
    [
        ("what's 15 percent of 80", "15 percent of 80 is 12."), ("what's two plus two", "That comes to 4."),
        ("half of 90", "That comes to 45."), ("how many cups in a gallon", "1 gallon is 16 cups."),
        ("what's the 5 percent song", None), ("play 24 at midnight", None), ("what is over there", None),
    ],
)
def test_sums(said: str, answer: str | None) -> None:
    assert units.quick(said) == answer


@pytest.mark.parametrize(
    ("said", "answer"),
    [
        ("how many days until christmas", "296 days. It's on Friday, December 25th."),
        ("how many days until march 5th", "That's tomorrow."),
        ("what day is january 5th", "It falls on Tuesday, January 5th, 2027."),
        ("when is thanksgiving", "It falls on Thursday, November 26th."),
        ("when is easter", "It falls on Sunday, April 5th."),
        ("what's tomorrow's date", "Tomorrow is Thursday, March 5th."),
        ("when is my dentist appointment", None),
        ("what day is trash day", None),
        ("how long until 5 pm", None),
    ],
)
def test_dates(said: str, answer: str | None) -> None:
    assert day_facts.answer(said, datetime(2026, 3, 4, 12, 0)) == answer


def test_the_time_somewhere_else() -> None:
    assert re.fullmatch(r"It's \d+:\d\d [AP]M( tomorrow| yesterday)? in Tokyo\.", day_facts.answer("what time is it in tokyo") or "")
    assert day_facts.answer("what time is it in australia") is None  # several zones: the model asks which city


# ------------------------------------------------------------------------------------------------------------- weather
CARD = {
    "temperature": 48,
    "daily": [
        {"date": "2026-03-04", "high": 55, "low": 38, "precip": 80, "condition": "Rain", "icon": "rain"},
        {"date": "2026-03-05", "high": 78, "low": 58, "precip": 5, "condition": "Clear sky", "icon": "clear"},
    ],
}


@pytest.mark.parametrize(
    ("day", "ask", "starts"),
    [
        ("today", "umbrella", "Yes, take an umbrella."), ("tomorrow", "umbrella", "No, you can leave it."),
        ("today", "jacket", "Yes, take one."), ("tomorrow", "jacket", "You won't need one."), ("today", "rain", "Probably, yes."),
    ],
)
def test_umbrella_and_jacket_get_a_yes_or_no(day: str, ask: str, starts: str) -> None:
    said = weather.forecast_summary(CARD, {"day": day, "ask": ask}, TODAY)
    assert said is not None and said.startswith(starts), said


@pytest.mark.asyncio
async def test_inside_is_not_the_weather() -> None:
    for said in ("what's the temperature inside", "how warm is it in here"):
        assert await _route(said) is None


# ----------------------------------------------------------------------------------------------- lists and reminders
@pytest.mark.parametrize(
    ("said", "items"),
    [
        ("milk, eggs and bread", ["milk", "eggs", "bread"]), ("mac and cheese", ["mac and cheese"]),
        ("milk and mac and cheese", ["milk", "mac and cheese"]), ("Oreos and Dr Pepper", ["Oreos", "Dr Pepper"]),
        ("salt and pepper, and some butter", ["salt and pepper", "butter"]), ("hand soap", ["hand soap"]),
    ],
)
def test_several_things_are_several_items(said: str, items: list[str]) -> None:
    assert lists.split_items(said) == items


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("said", "tool", "args"),
    [
        ("delete my reminder to call mum", "lists", {"action": "delete_reminder", "title": "call mum"}),
        ("tell me what you have planned to do later", "later", {"action": "list"}),
        ("what's scheduled", "later", {"action": "list"}),
        ("is milk on the list", "lists", {"action": "has_grocery", "item": "milk"}),
        ("clear my shopping list", "lists", {"action": "clear_groceries"}),
        ("announce that dinner is ready", "announce", {"message": "dinner is ready"}),
        ("turn the kitchen light off", "home", {"action": "control", "query": "the kitchen light", "command": "off"}),
    ],
)
async def test_routes(said: str, tool: str, args: dict[str, Any]) -> None:
    routed = await _route(said)
    assert routed is not None and routed.tool_call == {"name": tool, "args": args}


@pytest.mark.asyncio
async def test_a_repeating_reminder_becomes_a_routine_that_says_it() -> None:
    routed = await _route("remind me every day at 9 to take my pills")
    assert routed is not None and routed.tool_call is not None and routed.tool_call["name"] == "routines"
    args = routed.tool_call["args"]
    assert (args["time"], args["days"], args["steps"]) == ("09:00", list(range(7)), [{"say": "Reminder: take my pills."}])
    where = await _route("remind me when i get home to call mum")
    assert where is not None and "Give me a time" in where.reply and where.tool_call is None


# --------------------------------------------------------------------------------------------------------- say it again
@pytest.mark.asyncio
async def test_what_did_you_say_repeats_the_last_reply(runtime: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    session = _device(runtime)
    session._record_history("what's the weather", "It is 48 degrees.")
    spoken: list[str] = []

    async def speak(text: str, *a: Any, **k: Any) -> None:
        spoken.append(text)

    monkeypatch.setattr(session, "_speak_single", speak)
    for said in ("What did you say?", "Sorry, can you repeat that?"):
        await session._run_turn_impl(said, session.generation_id)
    assert spoken == ["It is 48 degrees."] * 2
    assert main_mod._SAY_AGAIN_RE.fullmatch("what did you say")
    assert not main_mod._SAY_AGAIN_RE.fullmatch("what did you say about the dentist")

"""Waking for nobody, and questions left unanswered."""
from __future__ import annotations

import asyncio
from datetime import date, datetime
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import server.main as main_mod
from server import jellyfin_media as jm
from server.addressed import is_false_wake_complaint, judge, judged_for_assistant
from server.config import Settings
from server.llm import ANSWER_NOW_NOTE, NO_ANSWER_REPLY
from server.router import is_multi_step_request, try_route
from server.tests.test_audit_conversation import _device
from server.tests.test_planner_escalation import _brain, _call, _Registry, _run
from server.timers import TimerManager
from server.tools import calendar as cal
from server.tools import display, lists, weather
from server.tools import timers as timers_tool
from server.vocab import VOCAB
from server.wake_verify import TENTATIVE_REASONS, decide_wake, phrase_matches


@pytest.fixture()
def runtime():
    app = main_mod.create_app()
    with TestClient(app):
        app.state.runtime.audio.wake_phrase = "torva"
        yield app.state.runtime


# ---------------------------------------------------------------- was that said to Torva?
@pytest.mark.parametrize(
    "text",
    [
        "Alex left all of the chairs outside.", "Carry them inside.", "La la- la-la.", "Oh, I'm sleepy.",
        "Pronounced that window did a canoe.", "All Brick Lanterns.", "Admiral.", "That's right.", "You'll get a paper moon.",
        "He's not even packed, that's the silly part. He's still at the table, I'm at the door.", "No, I'm not painting.",
        "I left the bike there. Oh, that's fine. Okay.", "Uncle Pat's shed is a museum.", "Let Her Sew.", "",
    ],
)
def test_talk_in_the_room_is_not_a_request(text: str) -> None:
    assert judge(text) == "no"


@pytest.mark.parametrize(
    "text",
    [
        "Show me the lyrics.", "Set my volume to 35%.", "Play Emperor's New Groove.", "Stop.", "Skip.", "volume 30%?",
        "I want you to play me the river's new boat.", "What's the weather going to be for the next two days?", "What time is it?",
        "Set an alarm for 630", "remind me to call mom", "turn off the kitchen lights", "Can you full screen it and skip to twenty minutes in?",
    ],
)
def test_plain_requests_need_no_second_opinion(text: str) -> None:
    assert judge(text) == "yes"


@pytest.mark.parametrize(
    "text",
    [
        "So what about summer? Will we have a cool summer?", "Now, who did you sit with before?",
        "Do you have a locker key? Does it not come with the membership?",
    ],
)
def test_questions_anybody_could_be_asking_are_left_to_the_model(text: str) -> None:
    assert judge(text) == "maybe"


def test_the_models_verdict_is_read_strictly() -> None:
    assert judged_for_assistant("Assistant.") and judged_for_assistant(" assistant")
    assert not any(judged_for_assistant(t) for t in ("people", "", "not the assistant", None))


def test_complaints_about_waking_are_recognised() -> None:
    for text in (
        "Stop waking up so often, I'm not saying your name.", "I wasn't speaking to you. Shut up!", "I wasn't talking to you",
        "nobody asked you", "that wasn't for you", "we're not talking to you", "that was a false alarm",
    ):
        assert is_false_wake_complaint(text), text
    for text in ("I'm talking to you", "turn off the alarm", "tell him I'm not talking about that", "stop", "stop listening to jazz"):
        assert not is_false_wake_complaint(text), text


def test_a_word_before_the_name_only_counts_when_it_is_a_scrap() -> None:
    assert not phrase_matches("Northern Grove.", "torva")
    assert phrase_matches("No, Torva.", "torva") and phrase_matches("He drove him.", "torva")


# ---------------------------------------------------------------- a doubtful wake makes no sound
class _Judge:
    def __init__(self, answer: str = "people") -> None:
        self.answer, self.asked = answer, 0

    async def __call__(self, *_a: Any, **_kw: Any) -> tuple[str, list]:
        self.asked += 1
        return self.answer, []


async def _after_doubtful_wake(runtime: Any, monkeypatch: pytest.MonkeyPatch, said: str, answer: str = "people"):
    """Whisper hears mush where the name should be, then `said`. Returns (session, turns started, wake log)."""
    heard = iter(["minutes.", said])
    turns: list[str] = []
    log: list[tuple[bool, str]] = []

    async def transcribe(_clip: bytes, **_kw: Any) -> str:
        return next(heard)

    async def save(_clip: bytes) -> str:
        return ""

    monkeypatch.setattr(runtime.audio, "wake_verify_lenient", True)
    monkeypatch.setattr(runtime.stt, "transcribe", transcribe)
    monkeypatch.setattr(runtime.llm, "chat_once", _Judge(answer))
    monkeypatch.setattr(runtime, "save_utterance", save)
    monkeypatch.setattr(main_mod.LOG, "wake", lambda ok, heard, score, ms, why: log.append((ok, why)))
    monkeypatch.setattr(main_mod.DeviceSession, "_keep_unverified", staticmethod(lambda clip: None))
    s = _device(runtime)
    monkeypatch.setattr(s, "start_turn", lambda text, whisper_mode=False: turns.append(text))
    await s._verify_then_capture(0.91)
    assert s.collecting, "it still listens"
    assert not s.handle.types(), "but nothing is played or shown"
    await s._finish_capture(b"\x01\x00" * 16000)
    return s, turns, log


@pytest.mark.parametrize("said", ["Alex left all of the chairs outside.", "Now, who did you sit with before?"])
def test_talk_after_a_doubtful_wake_leaves_no_trace(runtime, monkeypatch, said: str) -> None:
    s, turns, log = asyncio.run(_after_doubtful_wake(runtime, monkeypatch, said))
    assert turns == [] and s.handle.sent == [] and not s.collecting
    assert log == [(False, f"short garble, but \u201c{said}\u201d was not a request")]


@pytest.mark.parametrize("said, answer", [("Set my volume to 35%.", "people"), ("Will I have a snowy Christmas?", "assistant")])
def test_a_request_after_a_doubtful_wake_is_answered(runtime, monkeypatch, said: str, answer: str) -> None:
    s, turns, log = asyncio.run(_after_doubtful_wake(runtime, monkeypatch, said, answer))
    assert turns == [said] and "transcript" in s.handle.types()
    assert log == [(True, "short garble, then a request")]


def test_the_name_said_again_turns_it_into_an_ordinary_wake(runtime, monkeypatch) -> None:
    s, turns, log = asyncio.run(_after_doubtful_wake(runtime, monkeypatch, "Torva."))
    assert turns == [] and s.collecting and s._tentative is None
    assert "wake" in s.handle.types(), "now it chimes"


def test_a_model_that_does_not_answer_means_staying_quiet(runtime, monkeypatch) -> None:
    async def go() -> bool:
        async def broken(*_a: Any, **_kw: Any):
            raise RuntimeError("down")

        monkeypatch.setattr(runtime.llm, "chat_once", broken)
        return await _device(runtime)._meant_for_torva("Did you fold all of them?")

    assert asyncio.run(go()) is False


def test_a_doubtful_wake_never_cuts_off_a_reply(runtime, monkeypatch) -> None:
    monkeypatch.setattr(runtime.audio, "wake_verify_lenient", True)

    async def go():
        async def transcribe(_clip: bytes, **_kw: Any) -> str:
            return "minutes."

        monkeypatch.setattr(runtime.stt, "transcribe", transcribe)
        monkeypatch.setattr(runtime.enroller, "record_feedback", lambda *a: None)
        s = _device(runtime)
        monkeypatch.setattr(s, "_playback_remaining", lambda: 3.0)
        await s._verify_then_capture(0.93)
        return s.collecting, s.handle.types()

    assert asyncio.run(go()) == (False, [])


def test_a_clear_wake_still_chimes_at_once(runtime, monkeypatch) -> None:
    async def go():
        async def transcribe(_clip: bytes, **_kw: Any) -> str:
            return "Torvah."

        monkeypatch.setattr(runtime.stt, "transcribe", transcribe)
        s = _device(runtime)
        await s._verify_then_capture(0.88)
        return s.collecting, s.handle.types()

    collecting, types = asyncio.run(go())
    assert collecting and types[0] == "wake"


def test_every_weak_rule_is_tentative() -> None:
    weak = [decide_wake("minutes.", "torva", 0.91), decide_wake("Don't worry.", "torva", 0.977),
            decide_wake("", "torva", 0.86, seconds_since_reject=5.0)]
    assert all(ok and why in TENTATIVE_REASONS for ok, why in weak)
    assert decide_wake("Torvah.", "torva", 0.86)[1] not in TENTATIVE_REASONS


# ---------------------------------------------------------------- "I wasn't talking to you"
def test_a_complaint_files_the_wake_before_it_and_makes_torva_stricter(runtime, monkeypatch) -> None:
    saved: list = []
    monkeypatch.setattr(main_mod, "save_wake_feedback", lambda cfg, kind, pcm: saved.append((kind, pcm)) or "x")

    monkeypatch.setattr(runtime.audio, "wake_verify_lenient", True)

    async def go():
        now = main_mod.time.time()
        s = _device(runtime)
        runtime.voice_sessions["echo"] = s
        s._recent_wakes.extend([(now - 20, "short garble", b"wrong"), (now, "phrase heard", b"Torva")])
        s._turn_mode = "wake"
        s.start_turn("I wasn't speaking to you. Shut up!")
        await s.active_task
        quiet = "tts_chunk" not in s.handle.types()

        async def transcribe(_clip: bytes, **_kw: Any) -> str:
            return "minutes."

        monkeypatch.setattr(runtime.stt, "transcribe", transcribe)
        monkeypatch.setattr(runtime.enroller, "record_feedback", lambda *a: None)
        await s._verify_then_capture(0.93)
        return quiet, s.collecting, s._may_reopen_mic("Want me to play it?")

    assert asyncio.run(go()) == (True, False, False)
    assert saved == [("false_positive", b"wrong")], "the real name must never be filed as a mistake"


def test_not_for_you_on_an_open_microphone_does_not_blame_the_real_wake(runtime, monkeypatch) -> None:
    saved: list = []
    monkeypatch.setattr(main_mod, "save_wake_feedback", lambda *a: saved.append(a) or "x")

    async def go():
        s = _device(runtime)
        s.wake_candidate, s._turn_mode = b"Torva", "followup"
        await s.handle_wakeword_feedback({"kind": "false_positive"})
        return s.handle.types()

    assert asyncio.run(go()) == ["feedback_saved"] and saved == []


# ---------------------------------------------------------------- a question never ends in silence
def test_the_same_call_again_and_again_ends_in_an_answer() -> None:
    reg = _Registry({"weather": {"summary": "Tomorrow: overcast, high 22."}})
    seen: list[dict] = []
    brain = _brain(reg, [("", [_call("weather")]), ("", [_call("weather")]), ("Too early to say.", [])], seen)
    notes: list[bool] = []
    inner = brain._stream_once

    async def spy(ep, messages, on_token, cancel, max_tokens=None, think=False, answer_only=False):
        notes.append(answer_only and messages[-1]["content"] == ANSWER_NOW_NOTE)
        return await inner(ep, messages, on_token, cancel, max_tokens, think)

    brain._stream_once = spy  # type: ignore[method-assign]
    out, spoken, _esc = asyncio.run(_run(brain))
    assert out == "Too early to say." and spoken == ["Too early to say."]
    assert len(reg.calls) == 1, "the repeat is not run again"
    assert notes == [False, False, True]


def test_a_turn_with_no_words_reads_out_what_the_tool_said() -> None:
    reg = _Registry({"weather": {"summary": "Tomorrow: overcast, high 22."}})
    out, spoken, _ = asyncio.run(_run(_brain(reg, [("", [_call("weather")]), ("", [])], [])))
    assert spoken == ["Tomorrow: overcast, high 22."] and out == spoken[0]


def test_an_empty_reply_is_tried_again_and_then_owned_up_to() -> None:
    assert asyncio.run(_run(_brain(_Registry({}), [("", []), ("Paris.", [])], [])))[1] == ["Paris."]
    assert asyncio.run(_run(_brain(_Registry({}), [("", []), ("", [])], [])))[1] == [NO_ANSWER_REPLY]


# ---------------------------------------------------------------- requests that missed the quick route
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text, intent, action",
    [
        ("raise the volume by 20%.", "volume_up", {"action": "volume_delta", "delta": 20}),
        ("turn the volume down by 10 percent", "volume_down", {"action": "volume_delta", "delta": -10}),
        ("Volume of 50.", "volume_set", {"action": "volume_set", "level": 50}),
        ("Turned down to 30.", "volume_set", {"action": "volume_set", "level": 30}),
    ],
)
async def test_volume_by_an_amount(text: str, intent: str, action: dict) -> None:
    routed = await try_route(text, TimerManager())
    assert routed is not None and (routed.intent, routed.device_action) == (intent, action)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text, args",
    [
        ("What's the weather going to be for the next two days?", {"action": "forecast", "days": 2}),
        ("what's the forecast for the next few days in boulder", {"action": "forecast", "days": 3, "location": "boulder"}),
        ("will it snow in the next 3 days", {"action": "forecast", "days": 3}),
        ("Will we get a white Christmas this year?", {"action": "forecast", "day": "christmas", "snow": True}),
        ("Skip this one too.", {"action": "next"}),
        ("What's on my calendar?", {"action": "today"}),
        ("put dentist on my calendar for friday at 3", {"action": "add", "title": "dentist", "due": "friday at 3"}),
        ("full screen the movie", {"action": "video_fill"}),
    ],
)
async def test_quick_routes(text: str, args: dict) -> None:
    routed = await try_route(text, TimerManager())
    assert routed is not None and routed.tool_call is not None and routed.tool_call["args"] == args


@pytest.mark.asyncio
async def test_thanks_and_rude_ways_to_say_stop() -> None:
    for text in ("All right, thank you.", "Thanks.", "ok great, thanks"):
        assert (await try_route(text, TimerManager())).intent == "thanks", text
    assert await try_route("no thanks", TimerManager()) is None, "that answers a question"
    assert (await try_route("Shut the hell up.", TimerManager())).abort
    for text in ("turn up the heat to 70", "turn down the lights to 30"):
        routed = await try_route(text, TimerManager())
        assert routed is None or not routed.intent.startswith("volume"), text


def test_full_screen_and_seek_are_two_steps() -> None:
    assert is_multi_step_request("Can you full screen it and skip to twenty minutes in?")


def test_go_to_is_not_the_singer() -> None:
    assert VOCAB.correct("Gotye by home page.") == "go to my home page."
    assert VOCAB.correct("Pause the music and gotye my home page.") == "Pause the music and go to my home page."
    assert VOCAB.correct("Go to the home age.") == "Go to the home page."
    assert "Gotye" in VOCAB.correct("play Somebody That I Used to Know by Gotye")


# ---------------------------------------------------------------- weather for later days
def _week() -> dict[str, Any]:
    rows = [("cloudy", 29, 10, 1, 0.0), ("snow", 31, 22, 63, 1.4), ("clear", 36, 18, 0, 0.0), ("rain", 45, 35, 70, 0.0)]
    return {"daily": [
        {"date": f"2026-12-{24 + i}", "icon": icon, "condition": icon.title(), "high": hi, "low": lo, "precip": p, "snow_inches": s}
        for i, (icon, hi, lo, p, s) in enumerate(rows)
    ]}


def test_a_later_day_or_a_run_of_days_is_read_out() -> None:
    today = date(2026, 12, 24)

    def ask(**args: Any) -> str | None:
        return weather.forecast_summary(_week(), args, today)

    assert ask() is None
    assert ask(days=2) == "Today: cloudy, high 29, low 10. Tomorrow: snow, high 31, low 22, 63 percent chance of snow."
    assert ask(day="christmas", snow=True) == "It looks like it. Christmas Day has about 1 inch of snow in the forecast, high 31, low 22."
    assert ask(day="sunday").startswith("Sunday: rain, high 45, low 35, 70 percent chance of rain")
    assert ask(day="2027-01-20") == "The forecast only reaches Sunday, December 27, so I can't see Wednesday, January 20 yet."
    assert "Rain or snow is likely tomorrow and Sunday." in ask(days=4)


def test_christmas_after_christmas_is_next_year() -> None:
    assert weather.day_wanted("Christmas", date(2026, 12, 26)) == (date(2027, 12, 25), "Christmas Day")


# ---------------------------------------------------------------- a calendar without a linked account
def test_events_added_by_voice_are_on_the_calendar(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv(cal.ENV_VAR, raising=False)
    monkeypatch.setattr(cal, "_tz_from_config", lambda: datetime.now().astimezone().tzinfo)
    monkeypatch.setattr(timers_tool, "_manager", TimerManager())
    settings = Settings(data_dir=str(tmp_path))

    async def go():
        empty = await cal.run({"action": "tomorrow"}, settings)
        timed = await cal.run({"action": "add", "title": "dentist", "due": "tomorrow at 3 pm"}, settings)
        whole = await cal.run({"action": "add", "title": "trash day", "due": "tomorrow"}, settings)
        missing = await cal.run({"action": "add", "title": "party"}, settings)
        return empty, timed, whole, missing, await cal.run({"action": "tomorrow"}, settings)

    empty, timed, whole, missing, out = asyncio.run(go())
    assert cal.HOW_TO_ADD in empty["summary"]
    assert timed["summary"] == "Added dentist tomorrow at 3 PM." and whole["summary"] == "Added trash day tomorrow."
    assert missing["summary"] == "What day is party?"
    assert out["summary"] == "You have 2 events tomorrow: trash day, all day and dentist at 3 PM."
    assert [t["label"] for t in timers_tool._manager.list_active()] == ["dentist"], "a day on its own must not ring"


def test_dates_with_a_time_and_holidays() -> None:
    ref = lists.datetime(2026, 12, 24, 12, 0)
    for text, want in (
        ("december 28 at 4pm", (12, 28, 16, 0)), ("the 5th at 3", (1, 5, 15, 0)), ("christmas at 5", (12, 25, 17, 0)),
        ("new year's eve at 8:30 pm", (12, 31, 20, 30)), ("christmas", (12, 25, 9, 0)),
    ):
        due = lists.datetime.fromtimestamp(lists.parse_due(text, ref)[0])
        assert (due.month, due.day, due.hour, due.minute) == want, text


# ---------------------------------------------------------------- movies
def test_one_misheard_word_still_finds_the_movie() -> None:
    req = jm.parse_request("play emperor's new group")
    items = [{"Id": "1", "Name": "The Emperor's New Groove", "Type": "Movie"}, {"Id": "2", "Name": "New Rules", "Type": "Audio"}]
    score, best = jm.rank(items, req)[0]
    assert best["Id"] == "1" and score >= jm.MIN_SCORE
    assert not jm._one_word_off("lord of rings", "lord of kings") and not jm._one_word_off("new rules", "new roles")


def test_play_a_movie_plays_a_movie() -> None:
    asked: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(dict(request.url.params))
        return httpx.Response(200, json={"Items": [{"Id": "m", "Name": "Moana", "Type": "Movie"}]})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await jm.resolve(client, "http://jf", {}, "play a movie on jellyfin")

    queue, label = asyncio.run(go())
    assert asked[0]["IncludeItemTypes"] == "Movie" and label == "Moana" and queue[0]["Id"] == "m"


def test_display_tool_moves_the_volume_and_fills_the_screen(monkeypatch) -> None:
    sent: list[dict] = []

    async def send(frame: dict) -> bool:
        sent.append(frame)
        return True

    monkeypatch.setattr(display.UI_BUS, "send", send)
    up = asyncio.run(display.run({"action": "volume_change", "level": -15}, Settings()))
    assert up == {"summary": "Down 15 percent.", "device_action": {"action": "volume_delta", "delta": -15}}
    assert "no video" in asyncio.run(display.run({"action": "video_fill"}, Settings()))["summary"] and not sent
    monkeypatch.setattr(type(display.PLAYER), "active", property(lambda self: True))
    monkeypatch.setattr(display.PLAYER, "snapshot", lambda: {"kind": "video"})
    asyncio.run(display.run({"action": "video_fill"}, Settings()))
    assert sent == [{"type": "display_mode", "mode": "video_fill"}]

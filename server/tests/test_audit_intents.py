"""Regression tests for audit findings [1], [3], [4], [5], [6], [8], timer mishearings, and theme aliases."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from server import capabilities as caps
from server import jellyfin_media, router as router_mod
from server.config import Settings
from server.local_player import LocalPlayer
from server.router import _parse_alarm_time, is_multi_step_request, split_compound, try_route
from server.timers import TimerManager
from server.tools import music, theme as theme_tool
from server.ui_bus import UI_BUS
from server.ui_theme import THEMES, resolve


class _FakePlayer(LocalPlayer):
    def __init__(self) -> None:
        super().__init__()
        self.sent: list[dict[str, Any]] = []

        async def sender(msg: dict[str, Any]) -> None:
            self.sent.append(msg)

        self.attach(sender)


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch: pytest.MonkeyPatch, tmp_path):
    from server.tools import recipes

    monkeypatch.setattr(recipes, "_active", None)
    monkeypatch.setattr(router_mod, "_music_playing", lambda: False)
    monkeypatch.setenv("TORVA_CAPABILITIES_DIR", str(tmp_path / "capabilities"))
    caps.clear_pending()
    caps.pop_queued_open()
    yield
    caps.clear_pending()
    caps.pop_queued_open()


# --------------------------------------------------------------------------- [1] Alarm times


@pytest.mark.parametrize(
    "when,expected_hour,expected_minute",
    [
        ("6 in the evening", 18, 0),
        ("8 tonight", 20, 0),
        ("5:30 this afternoon", 17, 30),
        ("7 this evening", 19, 0),
        ("9 at night", 21, 0),
        ("12 at night", 0, 0),
        ("7 in the morning", 7, 0),
        ("12 in the morning", 0, 0),
    ],
)
def test_alarm_time_of_day_inference(when: str, expected_hour: int, expected_minute: int) -> None:
    parsed = _parse_alarm_time(when)
    assert parsed is not None, when
    hour, minute, _daily = parsed
    assert (hour, minute) == (expected_hour, expected_minute), when


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text,expected_label",
    [
        ("set an alarm for 6 in the evening", "6:00 PM"),
        ("set an alarm for 8 tonight", "8:00 PM"),
        ("set an alarm for 5:30 this afternoon", "5:30 PM"),
        ("set an alarm for 12 at night", "12:00 AM"),
        ("wake me up in the morning at 7", "7:00 AM"),
    ],
)
async def test_alarm_route_uses_time_of_day(text: str, expected_label: str) -> None:
    mgr = TimerManager()
    routed = await try_route(text, mgr)
    assert routed is not None and routed.intent == "set_alarm", text
    assert expected_label in routed.reply, (text, routed.reply)


# --------------------------------------------------------------------------- [3] Confirmations


@pytest.mark.parametrize("text", ["okay don't", "yeah no leave it", "okay how old is Tom Hanks"])
def test_non_affirmative_utterances_are_not_yes(text: str) -> None:
    assert not caps.is_affirmative(text), text


@pytest.mark.parametrize("text", ["okay don't", "yeah no leave it"])
def test_negated_confirmations_are_negative(text: str) -> None:
    assert caps.is_negative(text), text


@pytest.mark.parametrize("text", ["yes", "yeah go ahead", "sure please", "okay do it"])
def test_affirmative_utterances_are_yes(text: str) -> None:
    assert caps.is_affirmative(text), text
    assert not caps.is_negative(text), text


@pytest.mark.parametrize("text", ["okay how old is Tom Hanks", "what is the weather outside"])
def test_unrelated_sentences_are_neither(text: str) -> None:
    assert not caps.is_affirmative(text), text
    assert not caps.is_negative(text), text


# --------------------------------------------------------------------------- [4] Negation, stop anchor, compound


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "don't turn off the kitchen lights",
        "do not stop the music",
        "never set a timer for 10 minutes",
        "turn off the lights, don't pause the music",
    ],
)
async def test_negated_action_sentences_route_to_llm(text: str) -> None:
    mgr = TimerManager()
    assert await try_route(text, mgr) is None, text


@pytest.mark.asyncio
async def test_turn_off_lights_and_show_weather_does_not_stop_music() -> None:
    mgr = TimerManager()
    routed = await try_route("Turn off the kitchen lights and show me the weather", mgr)
    assert routed is None or routed.intent != "media_stop"
    clauses = [c for c, _ in split_compound("Turn off the kitchen lights and show me the weather")]
    assert clauses == ["Turn off the kitchen lights", "show me the weather"]
    first = await try_route(clauses[0], mgr)
    second = await try_route(clauses[1], mgr)
    assert first is not None and first.intent == "home_control"
    assert second is not None and second.intent == "weather"


@pytest.mark.asyncio
async def test_pause_music_and_show_weather_splits_and_routes_both() -> None:
    text = "Pause the music and show me the weather"
    assert is_multi_step_request(text)
    clauses = [c for c, _ in split_compound(text)]
    assert clauses == ["Pause the music", "show me the weather"]
    mgr = TimerManager()
    first = await try_route(clauses[0], mgr)
    second = await try_route(clauses[1], mgr)
    assert first is not None and first.tool_call == {"name": "music", "args": {"action": "pause"}}
    assert second is not None and second.tool_call == {"name": "weather", "args": {"action": "current"}}


@pytest.mark.parametrize(
    "text,expected",
    [
        ("pause the music but show me the weather", ["pause the music", "show me the weather"]),
        ("turn on the fan but close the blinds", ["turn on the fan", "close the blinds"]),
        ("turn off the tv and display the weather", ["turn off the tv", "display the weather"]),
        ("turn on the lamp and resume the music", ["turn on the lamp", "resume the music"]),
        ("dim the lights and skip this song", ["dim the lights", "skip this song"]),
        ("pause the music and what's the weather", ["pause the music", "what's the weather"]),
    ],
)
def test_compound_separator_but_and_shared_verbs(text: str, expected: list[str]) -> None:
    assert [c for c, _ in split_compound(text)] == expected


# --------------------------------------------------------------------------- [5] Display tool and routes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action,expected_frame",
    [
        ("close", {"type": "app_view", "action": "close"}),
        ("home", {"type": "app_view", "action": "close"}),
        ("night_on", {"type": "display_mode", "mode": "night"}),
        ("night_off", {"type": "display_mode", "mode": "day"}),
    ],
)
async def test_display_tool_emits_expected_ui_frames(action: str, expected_frame: dict[str, Any]) -> None:
    from server.tools import display as display_tool

    sent: list[dict[str, Any]] = []

    async def sender(frame: dict[str, Any]) -> None:
        sent.append(frame)

    UI_BUS.attach(sender)
    try:
        assert display_tool.TOOL_SPEC["function"]["name"] == "display"
        assert set(display_tool.TOOL_SPEC["function"]["parameters"]["properties"]["action"]["enum"]) >= {
            "close",
            "home",
            "night_on",
            "night_off",
        }
        result = await display_tool.run({"action": action}, Settings())
        assert "summary" in result and sent == [expected_frame]
    finally:
        UI_BUS._send = None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text,action",
    [
        ("close the home assistant page", "close"),
        ("go back to your page and close the home assistant page", "home"),
        ("go back into the Torva app", "home"),
        ("end night mode", "night_off"),
        ("stop night mode", "night_off"),
        ("turn off night mode", "night_off"),
        ("exit night mode", "night_off"),
        ("turn on night mode", "night_on"),
    ],
)
async def test_display_routes_bypass_llm(text: str, action: str) -> None:
    routed = await try_route(text, TimerManager())
    assert routed is not None and routed.tool_call == {"name": "display", "args": {"action": action}}, text


def test_app_opener_ignores_compound_sentences() -> None:
    settings = Settings(jellyfin_url="http://192.168.50.20:8096")
    assert caps.match_open_request("open Jellyfin and set a timer for 10 minutes", settings) is None


# --------------------------------------------------------------------------- [6] Music


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "spoken,item_name",
    [
        ("play good kid from the start", "Good Kid - From the Start"),
        ("play great balls of fire", "Great Balls of Fire"),
        ("play random access memories", "Random Access Memories"),
    ],
)
async def test_music_searches_full_title_before_stripping_descriptors(spoken: str, item_name: str) -> None:
    seen_terms: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        term = request.url.params.get("searchTerm", "")
        seen_terms.append(term.lower())
        if term.lower() in item_name.lower():
            return httpx.Response(200, json={"Items": [{"Id": "1", "Name": item_name, "Type": "Audio"}]})
        return httpx.Response(200, json={"Items": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        queue, label = await jellyfin_media.resolve(client, "http://jf", {}, spoken)
    assert queue and label == item_name
    assert seen_terms[0] == spoken.removeprefix("play ").lower()


def test_music_tool_spec_has_restart_and_count() -> None:
    props = music.TOOL_SPEC["function"]["parameters"]["properties"]
    assert "restart" in props["action"]["enum"]
    count = props["count"]
    assert count["type"] == "integer" and count["minimum"] == 1 and count["maximum"] == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("text,expected_count", [("Skip the next two", 2), ("skip two songs", 2)])
async def test_skip_count_routes_directly(text: str, expected_count: int) -> None:
    routed = await try_route(text, TimerManager())
    assert routed is not None and routed.tool_call == {"name": "music", "args": {"action": "next", "count": expected_count}}


@pytest.mark.asyncio
async def test_next_with_count_advances_multiple_tracks(monkeypatch: pytest.MonkeyPatch) -> None:
    player = _FakePlayer()
    tracks = [{"id": str(i), "title": f"Track {i}", "artist": "A", "kind": "audio", "url": f"u{i}"} for i in range(5)]
    await player.play(tracks)
    monkeypatch.setattr(music, "PLAYER", player)
    result = await music._run_jellyfin({"action": "next", "count": 2}, Settings())
    assert player.index == 2
    assert "2" in result["summary"]


@pytest.mark.asyncio
async def test_from_the_start_named_searches_even_while_playing(monkeypatch: pytest.MonkeyPatch) -> None:
    player = _FakePlayer()
    await player.play([{"id": "9", "title": "Yellow", "artist": "Coldplay", "kind": "audio", "url": "u9"}])
    player.status, player.position = "playing", 60.0
    monkeypatch.setattr(music, "PLAYER", player)
    monkeypatch.setattr(music, "_cfg", lambda _s: ("http://jf.invalid", "k"))
    called: list[str] = []

    async def fake_play(_client, _base, _key, q: str) -> dict[str, Any]:
        called.append(q)
        return {"summary": "Playing From the Start.", "data": {"status": "loading"}}

    monkeypatch.setattr(music, "_play_on_display", fake_play)
    res = await music._run_jellyfin({"action": "restart", "query": "play the song named from the start"}, Settings())
    assert called == ["play the song named from the start"]
    assert "From the Start" in res["summary"]


@pytest.mark.asyncio
async def test_from_the_start_restarts_when_playing_without_named_called(monkeypatch: pytest.MonkeyPatch) -> None:
    player = _FakePlayer()
    await player.play([{"id": "9", "title": "Yellow", "artist": "Coldplay", "kind": "audio", "url": "u9"}])
    player.status, player.position = "playing", 60.0
    monkeypatch.setattr(music, "PLAYER", player)
    monkeypatch.setattr(music, "_cfg", lambda _s: ("http://jf.invalid", "k"))

    async def fail_play(_client, _base, _key, _q: str) -> dict[str, Any]:
        raise AssertionError("Should not search library while playing without named/called")

    monkeypatch.setattr(music, "_play_on_display", fail_play)
    res = await music._run_jellyfin({"action": "restart", "query": "play it from the start"}, Settings())
    assert res["summary"] == "Starting it over."
    assert player.sent[-1] == {"type": "player", "op": "seek", "position": 0.0}


# --------------------------------------------------------------------------- [8] Question & weather guards


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "how do I set a timer for 10 minutes",
        "how do I change the theme to red",
        "is the theme blue",
        "why is the theme green",
        "what is wild mode",
        "is relaxed mode on",
        "what's the weather in the living room",
        "what's the weather in the bedroom",
        "what's the temperature in the living room",
        "what's the weather next weekend",  # "on Monday" is answered directly now: test_real_requests.test_weather_questions
    ],
)
async def test_questions_and_room_or_future_weather_go_to_llm(text: str) -> None:
    assert await try_route(text, TimerManager()) is None, text


# --------------------------------------------------------------------------- [7] Timer mishearings


@pytest.mark.asyncio
@pytest.mark.parametrize("text,seconds", [("set the time of for 10 minutes", 600), ("set a 10 minute time", 600)])
async def test_extra_timer_mishearings(text: str, seconds: int) -> None:
    mgr = TimerManager()
    routed = await try_route(text, mgr)
    assert routed is not None and routed.intent == "set_timer", text
    assert [t["total_seconds"] for t in mgr.list_active()] == [seconds]


# --------------------------------------------------------------------------- [8] Theme enum & aliases


def test_theme_tool_uses_real_theme_enum_and_closest_guidance() -> None:
    spec = theme_tool.TOOL_SPEC["function"]
    color_prop = spec["parameters"]["properties"]["color"]
    assert color_prop["enum"] == list(THEMES)
    assert "closest" in spec["description"].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text,expected_theme",
    [
        ("change the theme to peach", "orange"),
        ("make it light blue", "blue"),
        ("change the theme to orange", "orange"),
        ("change the theme to pink", "pink"),
        ("change the theme to teal", "teal"),
    ],
)
async def test_theme_router_maps_common_colours(text: str, expected_theme: str) -> None:
    routed = await try_route(text, TimerManager())
    assert routed is not None and routed.tool_call is not None and routed.tool_call["name"] == "theme", text
    assert resolve(routed.tool_call["args"]["color"]) == expected_theme, (text, routed.tool_call)


# --------------------------------------------------------------------------- Server stats & music card


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "show me my server stats",
        "display my server stats",
        "show my server utilization",
        "can you open a page that shows my utilization",
        "show me the dashboards for my servers",
        "how are my servers doing",
    ],
)
async def test_server_stats_routes_to_home_servers(text: str) -> None:
    routed = await try_route(text, TimerManager())
    assert routed is not None and routed.tool_call == {"name": "home", "args": {"action": "servers"}}, (text, routed)


@pytest.mark.asyncio
async def test_server_stats_compound_request() -> None:
    clauses = [c for c, _ in split_compound("resume the music but show me my server stats")]
    assert clauses == ["resume the music", "show me my server stats"]
    assert is_multi_step_request("resume the music but show me my server stats")
    first = await try_route(clauses[0], TimerManager())
    second = await try_route(clauses[1], TimerManager())
    assert first is not None and first.intent == "media_resume"
    assert second is not None and second.tool_call == {"name": "home", "args": {"action": "servers"}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "show the album art",
        "why can't I see the album art",
        "show me the cover",
        "show what's playing",
    ],
)
async def test_music_card_routes_open_card_music(text: str) -> None:
    routed = await try_route(text, TimerManager())
    assert routed is not None and routed.extra.get("open_card") == "music", (text, routed)
    assert routed.reply, text


@pytest.mark.asyncio
async def test_bare_whats_playing_stays_music_now() -> None:
    routed = await try_route("what's playing", TimerManager())
    assert routed is not None and routed.intent == "music_now"


@pytest.mark.parametrize("text", ["Talk about something serious", "talk to me about the wild west"])
def test_a_topic_is_not_a_personality(text: str) -> None:
    result = asyncio.run(try_route(text, TimerManager()))
    assert result is None or result.intent != "persona"


@pytest.mark.parametrize(
    "text, is_title",
    [
        ("play the song from the start", True),
        ("play from the start", True),
        ("play it from the start", False),
        ("play this song from the start", False),
        ("start the song from the beginning", False),
    ],
)
def test_from_the_start_is_a_title_only_when_it_names_one(text: str, is_title: bool) -> None:
    assert bool(music._TITLE_FROM_START_RE.search(text)) is is_title


@pytest.mark.parametrize(
    "name, tags, expected",
    [  # how ripped files are named
        ("Bruno Mars - Grenade (Lyrics)", ["Dan Music"], ("Grenade", "Bruno Mars")),
        ("Laufey - From The Start (Official Audio)", ["Laufey"], ("From The Start", "Laufey")),
        ("Good Kid - From The Start (Official Lyric Video)", ["Good Kid"], ("From The Start", "Good Kid")),
        ("Flo Rida - Good Feeling \uff5c Lyrics", [], ("Good Feeling", "Flo Rida")),
        ("Fun.\uff1a Some Nights [OFFICIAL VIDEO]", [], ("Some Nights", "Fun.")),
        ("Daniel Powter - Bad Day (Official Music Video) [HD]", [], ("Bad Day", "Daniel Powter")),
        ("Mike Posner - I Took A Pill In Ibiza (SeeB Remix)", [], ("I Took A Pill In Ibiza (SeeB Remix)", "Mike Posner")),
        ("Hallelujah", ["Panic! At the Disco"], ("Hallelujah", "Panic! At the Disco")),
        ("Hey Jude - Remastered 2015", ["The Beatles"], ("Hey Jude - Remastered 2015", "The Beatles")),
        ("Anti-Hero", ["Taylor Swift"], ("Anti-Hero", "Taylor Swift")),
    ],
)
def test_song_names_are_fit_to_show_and_say(name: str, tags: list[str], expected: tuple[str, str]) -> None:
    assert jellyfin_media.clean_track_name(name, tags) == expected

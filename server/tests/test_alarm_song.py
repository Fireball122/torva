"""An alarm set "to <song> <artist>" must carry that track, or the display has nothing to play but its tone."""

from __future__ import annotations

import asyncio
from datetime import datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from server import main as main_mod, router, self_improve, vocab
from server.config import Settings
from server.timers import TimerManager
from server.ui_bus import CURRENT_DEVICE
from server.tools import lists, media_grabber, music, timers as timers_tool

LIBRARY = [{"Id": "ftsid", "Name": "Laufey - From The Start (Official Audio)", "Type": "Audio", "Artists": []}]


@pytest.fixture
def jellyfin(monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Jellyfin as it really searches: the term is matched against item names only, as one substring."""

    def handler(request: httpx.Request) -> httpx.Response:
        term = request.url.params.get("searchTerm", "").lower()
        return httpx.Response(200, json={"Items": [i for i in LIBRARY if term and term in i["Name"].lower()]})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        media_grabber.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler))
    )
    return Settings(jellyfin_url="http://jf", jellyfin_api_key="k")


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["from the start laufey", "From the Start by Laufey", "from the start"])
async def test_alarm_song_is_found_with_the_artist_in_the_request(jellyfin: Settings, query: str) -> None:
    media = await timers_tool._build_media({"media_query": query}, jellyfin)
    assert media is not None
    assert media.get("cache_url") == "/api/music/cache/ftsid"


@pytest.mark.asyncio
async def test_a_song_already_owned_is_not_downloaded_again(jellyfin: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _must_not_run(*_a: object, **_k: object) -> None:
        raise AssertionError("downloaded a song the library already has")

    monkeypatch.setattr(media_grabber, "check_internet", _must_not_run)
    result = await media_grabber.run({"query": "From the Start Laufey"}, jellyfin)
    assert result["item_id"] == "ftsid"


@pytest.mark.parametrize(
    "query,title,artist,same",
    [
        ("Come Together Imagine Dragons", "Come Together", "The Beatles", False),
        ("Come Together The Beatles", "Come Together", "The Beatles", True),
        ("From The Start remix", "From The Start", "Laufey", False),
    ],
)
def test_only_the_requested_recording_counts_as_owned(query: str, title: str, artist: str, same: bool) -> None:
    assert media_grabber._same_song(query, title, artist) is same


@pytest.mark.parametrize(
    "when",
    ["4 a.m. to the song from the start from laufey", "7 pm with music", "8 called school run", "6 at volume 8"],
)
def test_quick_route_leaves_alarms_with_extras_to_the_model(when: str) -> None:
    assert router._parse_alarm_time(when) is None


@pytest.mark.parametrize(
    "when,wake,expected",
    [
        ("855", False, (20, 55)),  # said at 8:41 PM
        ("7", False, (7, 0)),
        ("9", True, (9, 0)),
        ("9", False, (21, 0)),
        ("855 a.m.", False, (8, 55)),
    ],
)
def test_bare_time_is_the_next_one(when: str, wake: bool, expected: tuple[int, int]) -> None:
    parsed = router._parse_alarm_time(when, wake=wake, now=datetime(2026, 12, 21, 20, 41))
    assert parsed is not None and parsed[:2] == expected


@pytest.mark.asyncio
async def test_alarm_volume_changes_the_alarm_not_the_speaker() -> None:
    timers = TimerManager()
    first = await timers.add_alarm(20, 49)
    route = await router.try_route("Set that alarm volume to 70%.", timers)
    assert route is not None and route.intent == "alarm_volume" and route.device_action is None
    (alarm,) = timers.list_active()
    assert alarm["volume_level"] == 7 and alarm["id"] != first.id


@pytest.mark.asyncio
async def test_a_long_complaint_about_alarm_volume_goes_to_the_model() -> None:
    said = "You changed the speaker volume to 60%. I asked you to change my alarm volume to 60%, put the speaker volume back."
    assert await router.try_route(said, TimerManager()) is None


@pytest.mark.asyncio
async def test_updating_an_alarm_moves_it_without_adding_another() -> None:
    timers = TimerManager()
    await timers.add_alarm(8, 45, volume_level=8)
    result = await timers.update_alarm(hour=20, minute=45)
    assert result is not None and result.wall_hhmm == "20:45" and result.volume_level == 8
    assert len(timers.list_active()) == 1


@pytest.mark.parametrize(
    "request_text,beyond",
    [  # hollow tools, then ordinary lookups
        ("Skip ahead or back within a currently playing movie by a given amount of time.", True),
        ("I want to just tell you what I'm doing today and have you save it.", True),
        ("Can you make a GPU utilization monitor for my server, and display it for me?", True),
        ("what is the price of bitcoin", False),
        ("where is the international space station right now", False),
    ],
)
def test_the_builder_refuses_what_a_plugin_cannot_do(request_text: str, beyond: bool) -> None:
    assert self_improve.needs_core_change(request_text) is beyond


@pytest.mark.parametrize(
    "said,args",
    [
        ("skip to an hour in", {"position_seconds": 3600}),
        ("skip an hour in", {"position_seconds": 3600}),
        ("go to the 45 minute mark", {"position_seconds": 2700}),
        ("fast forward 10 minutes", {"offset_seconds": 600}),
        ("rewind 30 seconds", {"offset_seconds": -30}),
        ("go back 2 minutes", {"offset_seconds": -120}),
        ("skip the next two", None),
        ("skip this song", None),
        ("go to sleep in 10 minutes", None),
    ],
)
def test_spoken_seeks(said: str, args: dict | None) -> None:
    expected = {"action": "seek", **args} if args else None
    assert router._seek_args(said) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("moves", [True, False])
async def test_a_seek_is_only_reported_when_the_display_moved(monkeypatch: pytest.MonkeyPatch, moves: bool) -> None:
    async def _display(frame: dict) -> None:
        if moves and frame["op"] == "seek":
            music.PLAYER.position = frame["position"]

    monkeypatch.setattr(music, "SEEK_CONFIRM_S", 0.5)
    monkeypatch.setattr(music.PLAYER, "_send", _display)
    monkeypatch.setattr(music.PLAYER, "queue", [{"id": "m", "title": "Movie", "kind": "video", "url": "/v"}])
    monkeypatch.setattr(music.PLAYER, "index", 0)
    monkeypatch.setattr(music.PLAYER, "status", "playing")
    monkeypatch.setattr(music.PLAYER, "position", 0.0)
    monkeypatch.setattr(music.PLAYER, "duration", 5400.0)
    result = await music._seek(3600, None)
    assert result["summary"].startswith("Skipping to 1 hour") is moves


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "said", ["Stop the video and go to my home page.", "Stop the moving, go to the home page.", "stop the music and go home"]
)
async def test_stop_and_go_home_is_one_command(said: str) -> None:
    route = await router.try_route(said, TimerManager())
    assert route is not None and route.tool_call == {"name": "music", "args": {"action": "stop"}}
    assert route.extra == {"app_view": {"action": "close"}}


@pytest.mark.parametrize(
    "heard,meant",
    [
        ("set an alarm for 630 to allow fees from the start", "set an alarm for 630 to Laufey from the start"),
        ("play mr brightside from jelly fit", "play mr brightside from Jellyfin"),
        ("does the card allow fees", "does the card allow fees"),
    ],
)
def test_names_whisper_gets_wrong(heard: str, meant: str) -> None:
    assert vocab.correct(heard) == meant


@pytest.mark.parametrize(
    "due,expected",
    [("December 24", (2026, 12, 24)), ("Dec 25th", (2026, 12, 25)), ("the 24th", (2026, 12, 24)),
     ("the 3rd", (2027, 1, 3)), ("January 2", (2027, 1, 2))],
)
def test_spoken_dates_are_dated_reminders(due: str, expected: tuple[int, int, int]) -> None:
    ts, _ = lists.parse_due(due, datetime(2026, 12, 21, 15, 47))
    assert ts is not None and datetime.fromtimestamp(ts).timetuple()[:3] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["what am I doing today", "what's on my plate today"])
async def test_asking_about_the_day_gives_the_briefing(said: str) -> None:
    route = await router.try_route(said, TimerManager())
    assert route is not None and route.intent == "briefing"


@pytest.mark.parametrize(
    "said,day,plans",
    [
        ("here is what I am doing today, laundry, then the dentist at 3 pm", "today", [("laundry", ""), ("the dentist", "at 3 pm")]),
        ("Okay, here's what I'm doing today. I'm going to clean the garage, call Mom, and pick up groceries.", "today",
         [("clean the garage", ""), ("call Mom", ""), ("pick up groceries", "")]),
        ("My plan for tomorrow is dinner with Mom and Dad", "tomorrow", [("dinner with Mom and Dad", "")]),
    ],
)
def test_spoken_plans_are_split_and_never_run_as_commands(said: str, day: str, plans: list[tuple[str, str]]) -> None:
    parsed = router.parse_plans(said)
    assert parsed == {"day": day, "plans": [{"title": t, "due": d} for t, d in plans]}
    assert not router.is_multi_step_request(said)


@pytest.mark.parametrize("said", ["what am I doing today", "here's what I'm doing today", "play today's hits, then stop"])
def test_other_sentences_are_not_plans(said: str) -> None:
    assert router.parse_plans(said) is None


@pytest.mark.asyncio
async def test_plans_are_really_saved_and_untimed_ones_do_not_ring(tmp_path) -> None:
    settings = Settings(data_dir=str(tmp_path))
    route = await router.try_route("here's what I'm doing today, laundry, call Mom", TimerManager())
    assert route is not None and route.intent == "plans_add"
    result = await lists.run(route.tool_call["args"], settings)
    assert result["summary"] == "Saved for today: laundry, call Mom."
    today = lists._read_state(lists._db_path(settings))["reminders"]["today"]
    assert {(r["title"], r["due"], r["timer_id"]) for r in today} == {("laundry", "Today", None), ("call Mom", "Today", None)}


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [{"media_query": "music"}, {"media_query": "some music"}, {"media_type": "jellyfin_item"}])
async def test_an_alarm_with_unnamed_music_gets_a_random_track(monkeypatch: pytest.MonkeyPatch, args: dict) -> None:
    async def _mix(*_a: object) -> list[dict]:
        return [{"Id": "rnd1", "Name": "Anything", "Type": "Audio", "Artists": ["Someone"]}]

    monkeypatch.setattr(timers_tool.jellyfin_media, "default_mix", _mix)
    media = await timers_tool._build_media(args, Settings(jellyfin_url="http://jf", jellyfin_api_key="k"))
    assert media is not None and media["cache_url"] == "/api/music/cache/rnd1"


@pytest.mark.asyncio
async def test_a_song_that_is_not_found_is_not_reported_as_playing(jellyfin: Settings) -> None:
    media = await timers_tool._build_media({"media_query": "no such song at all"}, jellyfin)
    assert "cache_url" not in media
    assert "couldn't find" in timers_tool._media_summary(media)


@pytest.mark.parametrize(
    "suggested,expected",
    [([{"Id": "seed", "Type": "Audio"}, {"Id": "b", "Type": "Audio"}], ["b"]), ([], ["random"])],
)
def test_the_songs_after_an_alarm_song(monkeypatch: pytest.MonkeyPatch, suggested: list, expected: list) -> None:
    async def _items(*_a: object) -> list[dict]:
        return suggested

    async def _random(*_a: object) -> list[dict]:
        return [{"Id": "random", "Type": "Audio"}]

    monkeypatch.setattr(main_mod.jellyfin_media, "_items", _items)
    monkeypatch.setattr(main_mod.jellyfin_media, "default_mix", _random)
    with TestClient(main_mod.create_app(), base_url="http://127.0.0.1") as client:
        got = client.get("/api/alarms/mix/seed")
    assert got.status_code == 200, got.text
    assert got.json()["tracks"] == [f"/api/music/cache/{i}" for i in expected]


def test_an_alarm_set_from_a_phone_reaches_the_echo() -> None:
    app = main_mod.create_app()
    with TestClient(app):
        runtime = app.state.runtime
        got: list[str] = []

        async def _record(payload: dict) -> None:
            got.append(payload["type"])

        handle = runtime.hub.add(object(), kind="device", device_id="echo-show-5")
        handle.send = _record

        async def _from_phone() -> None:
            CURRENT_DEVICE.set("phone-abc")
            await runtime._on_timers_change([])

        asyncio.run(_from_phone())
        runtime.hub.remove(handle.ws)
    assert got == ["timers"]

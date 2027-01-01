"""Stress regressions for the tools and stores behind the router: lists, reminders, memory, timers, music requests."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from server import jellyfin_media, memory, spotify_music
from server.config import Settings
from server.jellyfin_media import parse_request, phonetic_key, phonetic_match
from server.llm import tool_result_failed
from server.routines import RoutineError, RoutineStore, normalise_phrase, validate_definition
from server.tools import lists, timers as timers_tool
from server.timers import TimerManager


def _settings(tmp_path: Path) -> Settings:
    s = Settings()
    s.data_dir = str(tmp_path)
    return s


# -- reminders: "at 5pm" and "in ten minutes" used to be stored with no due time and never fired --

NOW = datetime(2026, 12, 19, 10, 30)  # a Saturday


@pytest.mark.parametrize(
    "text,expected",
    [
        ("5pm", datetime(2026, 12, 19, 17, 0)),
        ("at 5:30 pm", datetime(2026, 12, 19, 17, 30)),
        ("9am", datetime(2026, 12, 20, 9, 0)),  # already past today
        ("tomorrow at 9am", datetime(2026, 12, 20, 9, 0)),
        ("tomorrow at 5", datetime(2026, 12, 20, 17, 0)),
        ("friday at 3pm", datetime(2026, 12, 25, 15, 0)),
        ("tonight at 8", datetime(2026, 12, 19, 20, 0)),
        ("in ten minutes", datetime(2026, 12, 19, 10, 40)),
        ("in an hour and a half", datetime(2026, 12, 19, 12, 0)),
        ("in half an hour", datetime(2026, 12, 19, 11, 0)),
        ("at 11", datetime(2026, 12, 19, 11, 0)),
        ("noon", datetime(2026, 12, 19, 12, 0)),
    ],
)
def test_parse_due_understands_spoken_times(text: str, expected: datetime) -> None:
    due, _ = lists.parse_due(text, now=NOW)
    assert due is not None, text
    assert datetime.fromtimestamp(due) == expected, text


@pytest.mark.parametrize("text", ["", "someday", "whenever", "25pm", "at 13pm", "sometime soon"])
def test_parse_due_rejects_what_it_cannot_read(text: str) -> None:
    assert lists.parse_due(text, now=NOW)[0] is None


@pytest.mark.parametrize(
    "body,title,due",
    [
        ("call mom at 5pm", "call mom", "at 5pm"),
        ("take out the trash tomorrow", "take out the trash", "tomorrow"),
        ("check the oven in ten minutes", "check the oven", "in 10 minutes"),
        ("in 10 minutes to check the oven", "check the oven", "in 10 minutes"),
        ("tomorrow to call mom", "call mom", "tomorrow"),
        ("the dentist on friday", "the dentist", "on friday"),
        ("call mom tomorrow at nine am", "call mom", "tomorrow at 9 am"),
        ("buy milk", "buy milk", ""),
        ("buy 2 percent milk", "buy 2 percent milk", ""),
    ],
)
def test_split_due(body: str, title: str, due: str) -> None:
    assert lists.split_due(body) == (title, due)


@pytest.mark.asyncio
async def test_timed_reminder_is_scheduled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mgr = TimerManager()
    monkeypatch.setattr(timers_tool, "_manager", mgr)
    out = await lists.run({"action": "add_reminder", "title": "check the oven", "due": "in ten minutes"}, _settings(tmp_path))
    assert "Reminder added: check the oven for" in out["summary"]
    assert len(mgr.list_active(kind="reminder")) == 1


# -- lists: wildcards and empty names must not match everything --

@pytest.mark.asyncio
async def test_grocery_names_with_sql_wildcards_and_empty_names(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    for item in ("milk", "100% juice", "snake_case bread"):
        await lists.run({"action": "add_grocery", "item": item}, s)
    out = await lists.run({"action": "check_grocery", "item": ""}, s)
    assert out["summary"] == "Which grocery item do you mean?"
    assert out["card"]["counts"]["groceries_open"] == 3
    out = await lists.run({"action": "remove_grocery", "item": "%"}, s)
    assert out["card"]["counts"]["groceries"] == 2  # only the item that literally contains a percent sign went
    out = await lists.run({"action": "remove_grocery", "item": "_"}, s)
    assert out["card"]["counts"]["groceries"] == 1
    out = await lists.run({"action": "check_grocery", "item": "nothing like this"}, s)
    assert "could not find" in out["summary"]


@pytest.mark.asyncio
async def test_exact_grocery_name_wins_and_uncheck_prefers_checked(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    await lists.run({"action": "add_grocery", "item": "milk"}, s)
    await lists.run({"action": "add_grocery", "item": "almond milk"}, s)
    out = await lists.run({"action": "check_grocery", "item": "milk"}, s)
    assert out["summary"] == "Checked off milk."
    out = await lists.run({"action": "uncheck_grocery", "item": "milk"}, s)
    assert out["summary"] == "Unchecked milk."


@pytest.mark.asyncio
async def test_hostile_text_is_stored_as_text(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    evil = "'); DROP TABLE grocery_items;-- <script>alert(1)</script> %s {0}"
    out = await lists.run({"action": "add_grocery", "item": evil}, s)
    assert out["card"]["groceries"][0]["name"] == evil
    out = await lists.run({"action": "add_grocery", "item": "x" * 10000}, s)
    assert len(out["card"]["groceries"][0]["name"]) == lists.MAX_TEXT_CHARS


@pytest.mark.asyncio
async def test_fifty_concurrent_list_writes_do_not_lock(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    results = await asyncio.gather(*[lists.run({"action": "add_grocery", "item": f"i{n}"}, s) for n in range(50)])
    assert all("Added" in r["summary"] for r in results)
    out = await lists.run({"action": "list"}, s)
    assert out["card"]["counts"]["groceries"] == 50
    await asyncio.gather(*[lists.run({"action": "remove_grocery", "item": f"i{n}"}, s) for n in range(0, 50, 2)])
    assert (await lists.run({"action": "list"}, s))["card"]["counts"]["groceries"] == 25


# -- memory --

@pytest.fixture()
def mem_db(tmp_path: Path):
    memory.set_db_path(tmp_path / "memory.db")
    yield
    memory.set_db_path(None)


def test_forget_never_treats_percent_or_underscore_as_a_wildcard(mem_db) -> None:
    for key, value in (("coffee", "black"), ("tea", "green"), ("wifi", "on the fridge"), ("a_b", "literal underscore")):
        memory.remember(key, value)
    assert memory.forget("%") == 0
    assert memory.forget("_") == 1  # only the key that really contains an underscore
    assert len(memory.recall()) == 3
    assert len(memory.recall(query="%")) == 0


def test_forget_refuses_a_broad_substring(mem_db) -> None:
    for i in range(5):
        memory.remember(f"pref {i}", "likes tea")
    with pytest.raises(ValueError):
        memory.forget("tea")
    assert len(memory.recall()) == 5
    assert memory.forget("pref 3") == 1


def test_memory_size_limits(mem_db) -> None:
    with pytest.raises(ValueError):
        memory.remember("k", "v" * (memory.MAX_VALUE_CHARS + 1))
    memory.remember("quote", "it's \"fine\"; DROP TABLE memory;--")
    assert memory.recall(query="drop table")[0]["value"].startswith("it's")


@pytest.mark.asyncio
async def test_memory_tool_survives_junk_arguments(mem_db) -> None:
    from server.tools import memory as memory_tool

    out = await memory_tool.run({"action": "recall_facts", "limit": "lots"}, Settings())
    assert "summary" in out
    for i in range(5):
        memory.remember(f"pref {i}", "likes tea")
    out = await memory_tool.run({"action": "forget_fact", "query": "tea"}, Settings())
    assert "matches 5" in out["summary"]


# -- timers tool arguments from the model --

@pytest.mark.asyncio
async def test_timers_tool_tolerates_string_and_float_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    mgr = TimerManager()
    monkeypatch.setattr(timers_tool, "_manager", mgr)
    s = Settings()
    assert "set for 10 minutes" in (await timers_tool.run({"action": "set_timer", "duration_seconds": "600"}, s))["summary"]
    assert "set for 1 minute" in (await timers_tool.run({"action": "set_timer", "duration_seconds": 60.0}, s))["summary"]
    assert "How long" in (await timers_tool.run({"action": "set_timer", "duration_seconds": "ten minutes"}, s))["summary"]
    assert "too long" in (await timers_tool.run({"action": "set_timer", "duration_seconds": 10**12}, s))["summary"]
    assert "What time" in (await timers_tool.run({"action": "set_alarm", "hour": "seven"}, s))["summary"]
    assert "Alarm set for 7:00 AM" in (await timers_tool.run({"action": "set_alarm", "hour": "7", "minute": None}, s))["summary"]
    assert "Snoozed for 1 second" in (await timers_tool.run({"action": "snooze", "seconds": -5}, s))["summary"]
    assert len(mgr.list_active()) == 4


@pytest.mark.asyncio
async def test_timers_tool_cancel_does_not_guess(monkeypatch: pytest.MonkeyPatch) -> None:
    mgr = TimerManager()
    monkeypatch.setattr(timers_tool, "_manager", mgr)
    await mgr.add_timer(300, "Tea")
    await mgr.add_alarm(7, 0)
    s = Settings()
    assert "could not find" in (await timers_tool.run({"action": "cancel", "label": "pasta"}, s))["summary"]
    assert "could not find" in (await timers_tool.run({"action": "cancel", "cancel_id": "nope"}, s))["summary"]
    assert len(mgr.list_active()) == 2
    assert "Cancelled your Tea timer" in (await timers_tool.run({"action": "cancel", "label": "tea"}, s))["summary"]


# -- planner: a successful tool whose summary contains the user's own words must not be replanned --

@pytest.mark.parametrize(
    "name,summary",
    [
        ("music", "Playing Can't Stop the Feeling by Justin Timberlake."),
        ("music", "Playing Couldn't Be Happier."),
        ("lists", "Added can't find my keys to your grocery list."),
        ("lists", "Reminder added: the dishwasher failed again."),
        ("recipes", "Starting Pasta. Step 1: do not skip it, you cannot undo it."),
    ],
)
def test_successful_actions_are_not_replanned(name: str, summary: str) -> None:
    assert not tool_result_failed(name, {"summary": summary})


@pytest.mark.parametrize("name,summary", [("music", "I couldn't find \u201cfoo\u201d in your Jellyfin library."), ("lists", "I could not find that grocery item.")])
def test_real_failures_are_still_replanned(name: str, summary: str) -> None:
    assert tool_result_failed(name, {"summary": summary})


# -- routines --

def test_routine_phrases_cannot_shadow_stop_commands() -> None:
    for phrase in ("stop", "Stop!", "never mind", "pause", "hey torva, cancel"):
        with pytest.raises(RoutineError):
            validate_definition({"kind": "voice", "phrase": phrase}, [{"say": "hi"}])
    validate_definition({"kind": "voice", "phrase": "good morning"}, [{"say": "hi"}])


def test_routine_match_ignores_edge_fillers() -> None:
    store = RoutineStore()
    store.create("morning", {"kind": "voice", "phrase": "good morning"}, [{"say": "hello"}])
    for text in ("Good morning.", "hey torva good morning", "good morning, thanks", "um good morning please", "run good morning"):
        assert store.match_voice(text) is not None, text
    assert store.match_voice("good morning how did you sleep") is None
    assert normalise_phrase("a" * 10000) == "a" * 300


# -- music requests --

@pytest.mark.parametrize(
    "text,title,artist,vague",
    [
        ("play songs by laufey", "", "laufey", False),
        ("play the song bewitched by artist laufey", "bewitched", "laufey", False),
        ("play something relaxing", "relaxing", "", True),
        ("play something that sounds calm", "calm", "", True),
        ("play something by queen", "", "queen", False),
        ("play lofey", "lofey", "", False),
    ],
)
def test_parse_play_request(text: str, title: str, artist: str, vague: bool) -> None:
    req = parse_request(text)
    assert (req.title, req.artist, req.vague) == (title, artist, vague)


def test_parse_request_is_linear_on_whitespace_and_long_input() -> None:
    import time

    t0 = time.perf_counter()
    parse_request("play" + " " * 20000 + "song")
    parse_request("play " + "a" * 20000)
    assert time.perf_counter() - t0 < 0.2


def test_version_notes_are_not_an_artist() -> None:
    assert jellyfin_media.clean_track_name("Hey Jude - Remastered 2015", []) == ("Hey Jude - Remastered 2015", "")
    assert jellyfin_media.clean_track_name("Ed Sheeran - Perfect", []) == ("Perfect", "Ed Sheeran")


def test_phonetic_match_finds_a_misheard_artist() -> None:
    assert phonetic_key("lofey") == phonetic_key("Laufey")
    names = ["Laufey", "Life", "Love", "Queen", "Taylor Swift"]
    assert phonetic_match("lofey", names) == "Laufey"
    assert phonetic_match("tailor swift", names) == "Taylor Swift"
    assert phonetic_match("xyz", names) is None
    assert phonetic_match("lf", ["life"]) is None  # too short to be distinguishing


def _library_client(calls: list[dict]) -> httpx.AsyncClient:
    artists = [{"Id": "a1", "Name": "Laufey", "Type": "MusicArtist"}, {"Id": "a2", "Name": "Life", "Type": "MusicArtist"}]
    tracks = [{"Id": f"t{i}", "Name": f"Song {i}", "Type": "Audio", "Artists": ["Laufey"]} for i in range(3)]

    def handler(request: httpx.Request) -> httpx.Response:
        p = dict(request.url.params)
        calls.append(p)
        if request.url.path == "/MusicGenres":
            return httpx.Response(200, json={"Items": []})
        if p.get("IncludeItemTypes") == "MusicArtist,MusicAlbum":
            return httpx.Response(200, json={"Items": artists})
        if p.get("ArtistIds") == "a1":
            return httpx.Response(200, json={"Items": tracks})
        if p.get("SortBy") == "Random" and "ArtistIds" not in p:
            return httpx.Response(200, json={"Items": [{"Id": "r1", "Name": "Random Song", "Type": "Audio"}]})
        return httpx.Response(200, json={"Items": []})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_lofey_plays_laufey() -> None:
    jellyfin_media._NAME_CACHE.clear()
    calls: list[dict] = []
    async with _library_client(calls) as client:
        queue, label = await jellyfin_media.resolve(client, "http://jf", {}, "play lofey")
    assert label == "Laufey" and len(queue) == 3


@pytest.mark.asyncio
async def test_something_relaxing_falls_back_to_a_mix_instead_of_not_found() -> None:
    jellyfin_media._NAME_CACHE.clear()
    async with _library_client([]) as client:
        queue, label = await jellyfin_media.resolve(client, "http://jf", {}, "play something relaxing")
    assert label == "a mix from your music library" and queue


@pytest.mark.asyncio
async def test_unknown_title_still_says_not_found() -> None:
    jellyfin_media._NAME_CACHE.clear()
    async with _library_client([]) as client:
        queue, label = await jellyfin_media.resolve(client, "http://jf", {}, "play zzzzqqq xxyy")
    assert queue == [] and label == "zzzzqqq xxyy"


@pytest.mark.parametrize(
    "query,kind,term",
    [
        ("play songs by laufey", "", "laufey"),
        ("play the album bewitched by laufey", "album", "bewitched laufey"),
        ("play love song", "", "love song"),
        ("play the song hey jude", "", "hey jude"),
        ("play abbey road album", "album", "abbey road"),
    ],
)
def test_spotify_search_term(query: str, kind: str, term: str) -> None:
    assert spotify_music._hint_and_term(query) == (kind, term)


# -- directions --

def test_route_map_labels_point_inward_from_both_edges() -> None:
    from server.tools import directions

    svg = directions._build_map_svg(
        [[-104.99, 39.74], [-105.22, 39.76]], (39.74, -104.99), (39.76, -105.22), "Denver, CO", "Golden, CO"
    )
    assert '<text x="391.0" y="' in svg and 'text-anchor="end">Denver, CO</text>' in svg
    assert '<text x="29.0" y="' in svg and 'fill="#DCD7C9">Golden, CO</text>' in svg
    assert 'text-anchor="end" fill="#DCD7C9">Golden' not in svg


@pytest.mark.asyncio
async def test_directions_to_private_places_are_not_geocoded_to_random_addresses(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.tools import directions

    calls: list[str] = []

    async def no_network(self, request, **kw):
        calls.append(str(request.url))
        raise httpx.ConnectError("offline", request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", no_network)
    home = {"location": {"name": "Denver, CO", "latitude": 39.7392, "longitude": -104.9903}}
    assert (await directions.geocode("my house", home))[2] == "Denver, CO"
    with pytest.raises(ValueError, match="where home is"):
        await directions.geocode("my house", {})
    for place in ("work", "my work", "Mom's house", "school"):
        with pytest.raises(ValueError, match="don't know where"):
            await directions.geocode(place, {})
    assert calls == []  # none of them went out to a geocoder


@pytest.mark.asyncio
async def test_directions_failure_is_spoken_without_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.tools import directions

    async def no_network(self, request, **kw):
        raise httpx.ConnectError("Client error '400 Bad Request' for url https://router.example/route", request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", no_network)
    out = await directions.run({"destination": "some new cafe"}, Settings())
    assert "http" not in out["summary"] and "routing service did not answer" in out["summary"]


# -- lyrics --

@pytest.mark.asyncio
async def test_lyrics_item_id_cannot_walk_to_another_jellyfin_endpoint() -> None:
    from server import lyrics

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={"Lyrics": [{"Start": "junk", "Text": "a"}, "not a dict", {"Start": 10_000_000, "Text": "b"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        out = await lyrics._from_jellyfin(client, "http://jf", {}, "../../Users/abc")
    assert seen == ["http://jf/Audio/..%2F..%2FUsers%2Fabc/Lyrics"]
    assert out is not None and out["synced"] == [{"t": 1.0, "text": "b"}]


@pytest.mark.asyncio
async def test_lyrics_survive_odd_json_shapes() -> None:
    from server import lyrics

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[1, 2, 3])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await lyrics._from_jellyfin(client, "http://jf", {}, "abc") is None
        assert await lyrics._from_lrclib(client, "http://lrc", "t", "a", "", 0.0) is None


# -- LLM loop --

def test_llm_caps_pasted_text_and_survives_non_object_tool_arguments() -> None:
    from server.tests.test_planner_escalation import _Registry, _brain, _call

    reg = _Registry({"search": {"summary": "ok result"}})
    seen_messages: list[str] = []
    seen: list[dict] = []
    brain = _brain(reg, [("", [_call("search", "[1, 2]")]), ("Done then.", [])], seen)
    original = brain._stream_once

    async def spying(endpoint, messages, on_token, cancel_event, max_tokens=None, think=False):
        seen_messages.append(messages[-1]["content"] if messages[-1]["role"] == "user" else "")
        return await original(endpoint, messages, on_token, cancel_event, max_tokens=max_tokens, think=think)

    brain._stream_once = spying  # type: ignore[method-assign]

    async def go():
        from server.llm import MAX_USER_TEXT_CHARS

        spoken: list[str] = []

        async def on_sentence(s):
            spoken.append(s)

        async def on_tel(_c):
            return None

        out = await brain.run_turn("x" * 10000, [], on_sentence, on_tel, asyncio.Event())
        return out, MAX_USER_TEXT_CHARS

    out, cap = asyncio.run(go())
    assert out == "Done then."
    assert reg.calls == [("search", {})]  # a JSON list became empty arguments instead of reaching the tool as a list
    assert seen_messages and all(len(m) <= cap for m in seen_messages)


def test_spotify_provider_phrase() -> None:
    assert spotify_music.detect_provider("play laufey on my spotify") == ("spotify", "play laufey")
    assert spotify_music.detect_provider("play laufey on the spotify")[0] == "spotify"

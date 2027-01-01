"""Music fixes: filler titles are never searched, genre and mood mixes, and queue control on the local player."""
import asyncio
from typing import Any

import httpx
import pytest

from server import jellyfin_media
from server.jellyfin_media import junk_request, match_genres, parse_request
from server.local_player import LocalPlayer
from server.router import try_route
from server.tools import music

# -- title extraction (utterances from the failures log) ---------------------------------------------------------


def _music_args(routed: Any) -> dict[str, Any] | None:
    call = getattr(routed, "tool_call", None)
    return call["args"] if call and call.get("name") == "music" else None


@pytest.mark.asyncio
async def test_garbled_restart_request_restarts() -> None:
    routed = await try_route("He drove to play that song from the start.", None)
    args = _music_args(routed)
    assert args is not None and args["action"] == "restart"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "I want you to play the song from the start like that's the song name a...",
        "I want you to please play the song that is named from the start.",
    ],
)
async def test_song_titled_from_the_start_is_searched_by_that_title(text: str) -> None:
    args = _music_args(await try_route(text, None))
    assert args is not None and args["action"] == "play"
    req = parse_request(args["query"])
    assert req.title == "from the start" and not req.junk and not req.generic


@pytest.mark.asyncio
async def test_whisper_complaint_is_not_a_music_search() -> None:
    text = "I can't hear you, you're whispering. Stop whispering."
    assert _music_args(await try_route(text, None)) is None
    assert junk_request(text)


@pytest.mark.asyncio
async def test_play_jazz_still_routes_to_play() -> None:
    args = _music_args(await try_route("play jazz", None))
    assert args == {"action": "play", "query": "play jazz"}
    assert parse_request("play jazz").title == "jazz"


@pytest.mark.parametrize("text", ["play that's the", "play the song that is named", "play it", "play that is named", "play this"])
def test_filler_only_titles_are_junk_candidates(text: str) -> None:
    req = parse_request(text)
    assert req.junk and req.title == "" and req.candidate and not req.generic


@pytest.mark.parametrize("text", ["play that's the", "play that is named", "play that\u2019s the", "play   that is   the"])
def test_known_filler_phrases_are_junk_outright(text: str) -> None:
    assert junk_request(text)


@pytest.mark.parametrize("text", ["play it", "play this", "play the song that is named", "play yeah"])
def test_single_filler_words_wait_for_the_library(text: str) -> None:
    assert not junk_request(text)


@pytest.mark.parametrize(
    "text",
    [
        "play the song", "play music", "play something", "play from the start", "play it's a sin", "play whisper by evanescence",
        "play this is it", "Play This Is It", "play yeah", "play it's", "play that is it",
    ],
)
def test_real_requests_are_not_junk_before_the_library_is_asked(text: str) -> None:
    assert not junk_request(text)


@pytest.mark.parametrize("text,title", [("play this is it", "this is it"), ("Play Yeah", "yeah"), ("play that is it", "that is it")])
def test_multi_word_and_unlisted_filler_titles_are_searched(text: str, title: str) -> None:
    req = parse_request(text)
    assert req.title == title and not req.junk


def _titles_client(calls: list[dict[str, str]], names: list[str]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        calls.append({"path": request.url.path, **params})
        term = params.get("searchTerm", "")
        items = [{"Id": f"id{i}", "Name": n, "Type": "Audio"} for i, n in enumerate(names) if term.lower() in n.lower()]
        return httpx.Response(200, json={"Items": items})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
@pytest.mark.parametrize("text,name", [("Play It's", "It's"), ("play it", "It"), ("play that's the", "That's The"), ("play this", "This")])
async def test_filler_candidate_with_an_exact_library_match_is_played(text: str, name: str) -> None:
    calls: list[dict[str, str]] = []
    async with _titles_client(calls, [name, f"{name} Again"]) as client:
        queue, label = await jellyfin_media.resolve(client, "http://jf", {}, text)
    assert label == name and [q["Name"] for q in queue] == [name]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["play it", "play that's the", "play this", "play that is named"])
async def test_filler_candidate_without_an_exact_match_is_rejected(text: str) -> None:
    calls: list[dict[str, str]] = []
    async with _titles_client(calls, ["Italy", "Thisbe"]) as client:
        queue, label = await jellyfin_media.resolve(client, "http://jf", {}, text)
    assert (queue, label) == ([], "")
    assert not any(c.get("Genres") or c.get("SortBy") for c in calls)  # no genre lookup, no random mix, no ranked search
    assert len(calls) <= 1


@pytest.mark.asyncio
async def test_exact_lookup_failure_is_a_plain_miss() -> None:
    def handler(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await jellyfin_media.resolve(client, "http://jf", {}, "play it") == ([], "")


# -- regexes stay linear on adversarial input ---------------------------------------------------------------------

_ADVERSARIAL = [
    " " * 20000 + "x", "a" + " " * 20000, "play" + " " * 20000 + "x", "stop" + " " * 20000, "you" + " " * 20000 + "were",
    "x" + " " * 20000 + "like" + " " * 20000, "play " + "like " * 4000, "x" + " " * 20000 + "music", "music" + " " * 20000,
    "the song" + " " * 20000 + "that is", "x " + "that is " * 2500,
]


@pytest.mark.parametrize("text", _ADVERSARIAL)
def test_new_regexes_are_fast_on_adversarial_input(text: str) -> None:
    import time

    started = time.perf_counter()
    for rx in (
        jellyfin_media._EXPLAIN_TAIL, jellyfin_media._GENRE_TAIL, jellyfin_media._NOT_A_SONG_RE, jellyfin_media._KIND_LEAD,
    ):
        rx.search(text)
    jellyfin_media.parse_request(text)
    jellyfin_media.parse_request("play " + text)
    junk_request(text)
    jellyfin_media.genre_request(text)
    assert time.perf_counter() - started < 0.5


@pytest.mark.asyncio
@pytest.mark.parametrize("text", _ADVERSARIAL)
async def test_router_music_rules_are_fast_on_adversarial_input(text: str, idle_player: Any) -> None:
    import time

    started = time.perf_counter()
    for lead in ("", "play ", "add ", "what's ", "turn repeat ", "something "):
        await try_route(lead + text, None)
    assert time.perf_counter() - started < 0.5


@pytest.mark.asyncio
async def test_junk_title_is_not_routed_to_music() -> None:
    assert _music_args(await try_route("play that's the", None)) is None


@pytest.mark.asyncio
async def test_junk_title_never_hits_jellyfin() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json={"Items": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        queue, label = await jellyfin_media.resolve(client, "http://jf", {}, "play that's the")
    assert (queue, label) == ([], "") and len(calls) <= 1 and not any("Genres" in c or "SortBy" in c for c in calls)


class _Settings:
    jellyfin_url = "http://jf.invalid"
    jellyfin_api_key = "k"


@pytest.mark.asyncio
async def test_music_tool_asks_instead_of_searching_for_filler(monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("must not search")

    monkeypatch.setattr(jellyfin_media, "resolve", boom)
    monkeypatch.setattr(music, "PLAYER", LocalPlayer())
    for query in ("that's the", "that is named", "I can't hear you, you're whispering. Stop whispering."):
        for action in ("play", "search"):
            result = await music.run({"action": action, "query": query}, _Settings())  # type: ignore[arg-type]
            assert "which song" in result["summary"].lower(), (action, query)


@pytest.mark.asyncio
async def test_single_filler_word_with_no_library_match_asks_which_song(monkeypatch: pytest.MonkeyPatch) -> None:
    async def nothing(*_a: Any, **_k: Any) -> tuple[list[dict[str, Any]], str]:
        return [], ""

    monkeypatch.setattr(jellyfin_media, "resolve", nothing)
    monkeypatch.setattr(music, "PLAYER", LocalPlayer())
    for query in ("play it", "that"):
        result = await music._play_on_display(None, "http://jf.invalid", "k", query)  # type: ignore[arg-type]
        assert "which song" in result["summary"].lower(), query
    result = await music._play_on_display(None, "http://jf.invalid", "k", "zzzz")  # type: ignore[arg-type]
    assert "couldn't find" in result["summary"]


# -- genre and mood search ----------------------------------------------------------------------------------------

GENRES = ["Jazz", "Classical", "Rock", "Pop", "Hip-Hop", "Ambient"]


@pytest.fixture(autouse=True)
def _clear_caches() -> None:
    jellyfin_media._GENRE_CACHE.clear()
    jellyfin_media._NAME_CACHE.clear()


def _genre_library(calls: list[dict[str, str]], genres: list[str] | None = None, genre_status: int = 200) -> httpx.AsyncClient:
    names = GENRES if genres is None else genres

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        calls.append({"path": request.url.path, **params})
        if request.url.path == "/MusicGenres":
            if genre_status != 200:
                return httpx.Response(genre_status, json={})
            return httpx.Response(200, json={"Items": [{"Name": n} for n in names]})
        if params.get("Genres"):
            return httpx.Response(200, json={"Items": [{"Id": f"t{i}", "Name": f"Track {i}", "Type": "Audio"} for i in range(3)]})
        if params.get("SortBy") == "Random":
            return httpx.Response(200, json={"Items": [{"Id": "r1", "Name": "Random Song", "Type": "Audio"}]})
        return httpx.Response(200, json={"Items": []})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _genre_query(calls: list[dict[str, str]]) -> dict[str, str]:
    return next(c for c in calls if c.get("Genres"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text,genre,label",
    [
        ("play jazz", "Jazz", "some jazz"),
        ("play JAZZ", "Jazz", "some jazz"),
        ("play some rock", "Rock", "some rock"),
        ("play classical music", "Classical", "some classical"),
        ("play clasical", "Classical", "some clasical"),
        ("play hip hop", "Hip-Hop", "some hip hop"),
    ],
)
async def test_genre_requests_use_the_servers_genres(text: str, genre: str, label: str) -> None:
    calls: list[dict[str, str]] = []
    async with _genre_library(calls) as client:
        queue, got = await jellyfin_media.resolve(client, "http://jf", {}, text)
    assert len(queue) == 3 and got == label
    query = _genre_query(calls)
    assert query["Genres"] == genre
    assert query["Recursive"] == "true" and query["IncludeItemTypes"] == "Audio" and query["SortBy"] == "Random"


@pytest.mark.asyncio
async def test_mood_maps_to_genres_the_library_has() -> None:
    calls: list[dict[str, str]] = []
    async with _genre_library(calls) as client:
        queue, label = await jellyfin_media.resolve(client, "http://jf", {}, "play something upbeat")
    assert queue and label == "some upbeat"
    assert set(_genre_query(calls)["Genres"].split("|")) == {"Pop", "Rock"}  # the library has no funk, dance or disco


@pytest.mark.asyncio
@pytest.mark.parametrize("mood,expected", [("chill", {"Ambient", "Jazz"}), ("focus", {"Classical", "Ambient"}), ("sleep", {"Ambient", "Classical"})])
async def test_other_moods(mood: str, expected: set[str]) -> None:
    calls: list[dict[str, str]] = []
    async with _genre_library(calls) as client:
        queue, _ = await jellyfin_media.resolve(client, "http://jf", {}, f"play {mood} music")
    assert queue
    assert set(_genre_query(calls)["Genres"].split("|")) == expected


@pytest.mark.asyncio
async def test_unknown_genre_says_not_found_plainly() -> None:
    async with _genre_library([]) as client:
        queue, label = await jellyfin_media.resolve(client, "http://jf", {}, "play polka")
    assert queue == [] and label == "polka"


@pytest.mark.asyncio
async def test_genre_lookup_failure_falls_back_to_search() -> None:
    calls: list[dict[str, str]] = []
    async with _genre_library(calls, genre_status=500) as client:
        queue, label = await jellyfin_media.resolve(client, "http://jf", {}, "play jazz")
    assert queue == [] and label == "jazz"
    assert not jellyfin_media._GENRE_CACHE  # a failure is not remembered


@pytest.mark.asyncio
async def test_genre_list_is_fetched_once() -> None:
    calls: list[dict[str, str]] = []
    async with _genre_library(calls) as client:
        await jellyfin_media.resolve(client, "http://jf", {}, "play jazz")
        await jellyfin_media.resolve(client, "http://jf", {}, "play rock")
    assert sum(1 for c in calls if c["path"] == "/MusicGenres") == 1


def test_match_genres() -> None:
    assert match_genres("jazz", ["Free Jazz", "Jazz", "Rock"]) == ["Jazz", "Free Jazz"]
    assert match_genres("RnB", ["R&B"]) == []
    assert match_genres("r&b", ["R&B"]) == ["R&B"]
    assert match_genres("clasical", ["Classical"]) == ["Classical"]
    assert match_genres("", ["Jazz"]) == []
    assert match_genres("jazz", []) == []
    assert match_genres("xyz", ["Jazz"]) == []  # too short to guess at


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["something upbeat", "something that's chill", "Something relaxing."])
async def test_bare_mood_routes_to_a_mix(text: str) -> None:
    args = _music_args(await try_route(text, None))
    assert args is not None and args["action"] == "play" and parse_request(args["query"]).vague


# -- queue control ------------------------------------------------------------------------------------------------


def _item(n: int) -> dict[str, Any]:
    return {"id": str(n), "title": f"Song {n}", "artist": f"Artist {n}", "kind": "audio", "url": "u"}


class FakePlayer(LocalPlayer):
    def __init__(self) -> None:
        super().__init__()
        self.sent: list[dict[str, Any]] = []

        async def sender(msg: dict[str, Any]) -> None:
            self.sent.append(msg)

        self.attach(sender)


async def _playing(count: int = 4) -> FakePlayer:
    player = FakePlayer()
    await player.play([_item(i) for i in range(count)])
    player.status = "playing"
    return player


@pytest.mark.asyncio
async def test_enqueue_next_and_end() -> None:
    player = await _playing(3)
    assert player.enqueue([_item(10)], play_next=True) == 1
    assert player.enqueue([_item(11), _item(12)]) == 2
    assert [q["id"] for q in player.queue] == ["0", "10", "1", "2", "11", "12"]
    assert [q["id"] for q in player.upcoming(2)] == ["10", "1"]


@pytest.mark.asyncio
async def test_enqueue_when_idle_or_empty_adds_nothing() -> None:
    player = FakePlayer()
    assert player.enqueue([_item(1)]) == 0 and player.queue == []
    player = await _playing(1)
    assert player.enqueue([]) == 0


@pytest.mark.asyncio
async def test_enqueue_is_capped() -> None:
    player = await _playing(1)
    assert player.enqueue([_item(i) for i in range(1000)]) == 499
    assert player.enqueue([_item(1)]) == 0 and len(player.queue) == 500


@pytest.mark.asyncio
async def test_shuffle_keeps_current_and_the_same_items() -> None:
    player = await _playing(30)
    player.index = 5
    before = {q["id"] for q in player.queue}
    assert player.shuffle_upcoming() == 24
    assert player.queue[5]["id"] == "5" and [q["id"] for q in player.queue[:5]] == ["0", "1", "2", "3", "4"]
    assert {q["id"] for q in player.queue} == before
    assert FakePlayer().shuffle_upcoming() == 0


@pytest.mark.asyncio
async def test_queue_changes_do_not_send_player_frames() -> None:
    player = await _playing(3)
    sent = len(player.sent)
    player.enqueue([_item(9)], play_next=True)
    player.shuffle_upcoming()
    player.set_repeat("all")
    assert len(player.sent) == sent  # the display only ever hears about load, pause, stop ...


async def _ended(player: FakePlayer) -> None:
    player.on_ui_state({"item_id": player.current["id"], "status": "idle", "ended": True})  # type: ignore[index]
    for _ in range(3):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_repeat_off_advances_and_stops_at_the_end() -> None:
    player = await _playing(2)
    await _ended(player)
    assert player.index == 1
    await _ended(player)
    assert not player.active


@pytest.mark.asyncio
async def test_repeat_one_reloads_the_same_track() -> None:
    player = await _playing(3)
    assert player.set_repeat("one")
    await _ended(player)
    assert player.index == 0 and player.sent[-1]["op"] == "load" and player.sent[-1]["item"]["id"] == "0"


@pytest.mark.asyncio
async def test_repeat_all_wraps_to_the_first() -> None:
    player = await _playing(2)
    player.set_repeat("all")
    await _ended(player)
    await _ended(player)
    assert player.index == 0 and player.active and player.sent[-1]["item"]["id"] == "0"


@pytest.mark.asyncio
async def test_bad_repeat_mode_is_rejected_and_new_play_resets_it() -> None:
    player = await _playing(2)
    assert not player.set_repeat("sideways") and player.repeat == "off"
    player.set_repeat("all")
    await player.play([_item(7)])
    assert player.repeat == "off"
    player.set_repeat("one")
    await player.stop()
    assert player.repeat == "off"


@pytest.fixture
def cfg(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(music, "_cfg", lambda _s: ("http://jf.invalid", "k"))


@pytest.mark.asyncio
async def test_whats_next_speaks_the_next_track(monkeypatch: pytest.MonkeyPatch, cfg: None) -> None:
    player = await _playing(4)
    monkeypatch.setattr(music, "PLAYER", player)
    result = await music._run_jellyfin({"action": "whats_next"}, _Settings())  # type: ignore[arg-type]
    assert result["summary"] == "Up next is Song 1 by Artist 1, with 2 more after that."
    player.index = 3
    result = await music._run_jellyfin({"action": "whats_next"}, _Settings())  # type: ignore[arg-type]
    assert "last one" in result["summary"]


@pytest.mark.asyncio
async def test_whats_next_with_nothing_playing(monkeypatch: pytest.MonkeyPatch, cfg: None) -> None:
    monkeypatch.setattr(music, "PLAYER", FakePlayer())
    result = await music._run_jellyfin({"action": "whats_next"}, _Settings())  # type: ignore[arg-type]
    assert "Nothing's playing" in result["summary"]


@pytest.mark.asyncio
@pytest.mark.parametrize("action,expected", [("queue_next", ["0", "99", "1", "2"]), ("queue_add", ["0", "1", "2", "99"])])
async def test_queue_add_and_next(monkeypatch: pytest.MonkeyPatch, cfg: None, action: str, expected: list[str]) -> None:
    player = await _playing(3)
    monkeypatch.setattr(music, "PLAYER", player)

    async def fake_resolve(_c: Any, _b: str, _h: dict[str, str], text: str) -> tuple[list[dict[str, Any]], str]:
        return [{"Id": "99", "Name": "Hey Jude", "Type": "Audio", "Artists": ["The Beatles"]}], "Hey Jude"

    monkeypatch.setattr(jellyfin_media, "resolve", fake_resolve)
    result = await music._run_jellyfin({"action": action, "query": "hey jude"}, _Settings())  # type: ignore[arg-type]
    assert [q["id"] for q in player.queue] == expected
    assert "Hey Jude" in result["summary"]


@pytest.mark.asyncio
async def test_queue_add_not_found_and_jellyfin_down(monkeypatch: pytest.MonkeyPatch, cfg: None) -> None:
    player = await _playing(2)
    monkeypatch.setattr(music, "PLAYER", player)

    async def empty(*_a: Any, **_k: Any) -> tuple[list[dict[str, Any]], str]:
        return [], "zzz"

    monkeypatch.setattr(jellyfin_media, "resolve", empty)
    result = await music._run_jellyfin({"action": "queue_add", "query": "zzz"}, _Settings())  # type: ignore[arg-type]
    assert "couldn't find" in result["summary"] and len(player.queue) == 2

    async def down(*_a: Any, **_k: Any) -> Any:
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(jellyfin_media, "resolve", down)
    result = await music._run_jellyfin({"action": "queue_next", "query": "zzz"}, _Settings())  # type: ignore[arg-type]
    assert "didn't answer" in result["summary"] and len(player.queue) == 2

    result = await music._run_jellyfin({"action": "queue_add", "query": ""}, _Settings())  # type: ignore[arg-type]
    assert "Which song" in result["summary"]


@pytest.mark.asyncio
async def test_queue_add_with_nothing_playing_starts_playback(monkeypatch: pytest.MonkeyPatch, cfg: None) -> None:
    player = FakePlayer()
    monkeypatch.setattr(music, "PLAYER", player)

    async def fake_resolve(_c: Any, _b: str, _h: dict[str, str], text: str) -> tuple[list[dict[str, Any]], str]:
        return [{"Id": "99", "Name": "Hey Jude", "Type": "Audio"}], "Hey Jude"

    monkeypatch.setattr(jellyfin_media, "resolve", fake_resolve)
    result = await music._run_jellyfin({"action": "queue_add", "query": "hey jude"}, _Settings())  # type: ignore[arg-type]
    assert player.sent[-1]["op"] == "load" and "Hey Jude" in result["summary"]


@pytest.mark.asyncio
async def test_shuffle_and_repeat_actions(monkeypatch: pytest.MonkeyPatch, cfg: None) -> None:
    player = await _playing(5)
    monkeypatch.setattr(music, "PLAYER", player)
    result = await music._run_jellyfin({"action": "shuffle"}, _Settings())  # type: ignore[arg-type]
    assert "Shuffled" in result["summary"]
    for mode, repeat in (("on", "all"), ("one", "one"), ("off", "off")):
        await music._run_jellyfin({"action": "repeat", "mode": mode}, _Settings())  # type: ignore[arg-type]
        assert player.repeat == repeat
    result = await music._run_jellyfin({"action": "repeat", "mode": "sideways"}, _Settings())  # type: ignore[arg-type]
    assert "on, off" in result["summary"] and player.repeat == "off"
    single = await _playing(1)
    monkeypatch.setattr(music, "PLAYER", single)
    assert "nothing after" in (await music._run_jellyfin({"action": "shuffle"}, _Settings()))["summary"]  # type: ignore[arg-type]
    monkeypatch.setattr(music, "PLAYER", FakePlayer())
    assert "nothing to repeat" in (await music._run_jellyfin({"action": "repeat", "mode": "on"}, _Settings()))["summary"]  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_shuffle_with_nothing_playing_plays_a_mix(monkeypatch: pytest.MonkeyPatch, cfg: None) -> None:
    player = FakePlayer()
    monkeypatch.setattr(music, "PLAYER", player)
    seen: list[str] = []

    async def fake_resolve(_c: Any, _b: str, _h: dict[str, str], text: str) -> tuple[list[dict[str, Any]], str]:
        seen.append(text)
        return [{"Id": "5", "Name": "Anything", "Type": "Audio"}], "a mix from your music library"

    monkeypatch.setattr(jellyfin_media, "resolve", fake_resolve)
    await music._run_jellyfin({"action": "shuffle"}, _Settings())  # type: ignore[arg-type]
    assert seen == ["shuffle"] and player.sent[-1]["op"] == "load"


# -- queue routing ------------------------------------------------------------------------------------------------


@pytest.fixture
def idle_player(monkeypatch: pytest.MonkeyPatch) -> FakePlayer:
    from server import local_player

    player = FakePlayer()
    monkeypatch.setattr(local_player, "PLAYER", player)
    return player


@pytest.fixture
def active_player(monkeypatch: pytest.MonkeyPatch) -> FakePlayer:
    from server import local_player

    player = FakePlayer()
    player.queue, player.index, player.status = [_item(1), _item(2)], 0, "playing"
    monkeypatch.setattr(local_player, "PLAYER", player)
    return player


@pytest.mark.asyncio
async def test_whats_next_routes_to_the_queue_only_when_music_plays(active_player: FakePlayer) -> None:
    for text in ("what's next", "What's next?", "what's up next", "what song is next", "what's the next song"):
        args = _music_args(await try_route(text, None))
        assert args == {"action": "whats_next"}, text


@pytest.mark.asyncio
async def test_bare_whats_next_without_music_is_still_the_recipe(idle_player: FakePlayer) -> None:
    routed = await try_route("what's next", None)
    assert routed is not None and routed.intent == "recipe_next"
    assert _music_args(await try_route("what's the next song", None)) == {"action": "whats_next"}


@pytest.mark.asyncio
async def test_play_x_next_and_add_x_to_the_queue(active_player: FakePlayer) -> None:
    assert _music_args(await try_route("play despacito next", None)) == {"action": "queue_next", "query": "despacito"}
    assert _music_args(await try_route("play next hey jude", None)) == {"action": "queue_next", "query": "hey jude"}
    assert _music_args(await try_route("add hey jude to the queue", None)) == {"action": "queue_add", "query": "hey jude"}
    assert _music_args(await try_route("play the next song", None)) == {"action": "next"}


@pytest.mark.asyncio
async def test_play_x_next_without_music_is_not_a_queue_request(idle_player: FakePlayer) -> None:
    args = _music_args(await try_route("play despacito next", None))
    assert args is None or args["action"] != "queue_next"


@pytest.mark.asyncio
async def test_not_queue_requests() -> None:
    routed = await try_route("add milk to the shopping list", None)
    assert routed is not None and routed.intent != "music_queue"
    assert await try_route("queue Hey Jude", None) is None
    assert _music_args(await try_route("add the song to the queue", None)) is None
    assert _music_args(await try_route("shuffle my music", None)) == {"action": "play", "query": "shuffle my music"}


@pytest.mark.asyncio
async def test_shuffle_and_repeat_phrases() -> None:
    for text in ("shuffle", "shuffle the queue", "turn shuffle on"):
        assert _music_args(await try_route(text, None)) == {"action": "shuffle"}, text
    cases = {
        "turn repeat on": "on", "turn repeat off": "off", "turn on repeat": "on", "repeat off": "off",
        "repeat this song": "one", "loop the song": "one", "repeat the queue": "all", "stop repeating": "off",
    }
    for text, mode in cases.items():
        assert _music_args(await try_route(text, None)) == {"action": "repeat", "mode": mode}, text
    routed = await try_route("repeat that step", None)
    assert _music_args(routed) is None

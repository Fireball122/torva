"""Film requests, talk running on after the request, AI news."""
from __future__ import annotations

from typing import Any

import httpx
import pytest

from server import jellyfin_media as jm
from server.config import Settings
from server.local_player import LocalPlayer
from server.router import is_multi_step_request, split_compound, try_route
from server.timers import TimerManager
from server.tools import music, news


async def _call(said: str) -> tuple[str, dict[str, Any]] | None:
    routed = await try_route(said, TimerManager())
    if routed is None or not routed.tool_call:
        return None
    return routed.tool_call["name"], routed.tool_call["args"]


# ------------------------------------------------------------------------------- a film, from a point in it
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("said", "query", "seconds"),
    [
        ("play emperor's new groove and skip to an hour in", "play emperor's new groove", 3600),
        ("I want you to play me Emperor's New Groove, and could you skip to an hour in?", "play me emperor's new groove", 3600),
        ("I want you to play Emperor's new groove and skip two an hour in. Now playing movies?", "play emperor's new groove", 3600),
        ("play Moana and start at 20 minutes", "play moana", 1200),
        ("play Moana starting at the 45 minute mark", "play moana", 2700),
        ("play Moana then skip to an hour in", "play moana", 3600),
    ],
)
async def test_playing_from_a_time_is_one_request(said: str, query: str, seconds: int) -> None:
    assert not is_multi_step_request(said)
    assert await _call(said) == ("music", {"action": "play", "query": query, "position_seconds": seconds})


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["play the final countdown", "play skip to my lou", "play go your own way", "play 25 or 6 to 4", "play start me up"])
async def test_a_title_that_sounds_like_a_time_stays_a_title(said: str) -> None:
    assert await _call(said) == ("music", {"action": "play", "query": said})


def test_the_weather_before_a_film_is_still_its_own_step() -> None:
    said = "Tell me the weather for Friday, then I want you to play me Emperor's New Groove, and could you skip to an hour in?"
    clauses = [c for c, _ in split_compound(said)]
    assert len(clauses) == 2 and clauses[1].endswith("skip to an hour in?")
    assert [c for c, _ in split_compound("play some jazz and skip to an hour in and turn off the lights")][1] == "turn off the lights"


class _Display(LocalPlayer):
    """A display that starts what it is sent, and reports the time it started at when it can seek."""

    def __init__(self, seeks: bool = True) -> None:
        super().__init__()
        self.sent: list[dict[str, Any]] = []
        self.seeks = seeks
        self.attach(self._receive)

    async def _receive(self, frame: dict[str, Any]) -> None:
        self.sent.append(frame)
        if frame["op"] == "load":
            self.status, self.position = "playing", float(frame.get("start") or 0) if self.seeks else 1.0
        elif frame["op"] == "seek" and self.seeks:
            self.position = frame["position"]


async def _play(monkeypatch: pytest.MonkeyPatch, player: _Display, seconds: float, position: int | None) -> str:
    film = {"Id": "m", "Type": "Movie", "Name": "Moana", "RunTimeTicks": int(seconds * 10_000_000)}

    async def resolve(*_: Any) -> tuple[list[dict[str, Any]], str]:
        return [film], "Moana"

    monkeypatch.setattr(jm, "resolve", resolve)
    monkeypatch.setattr(music, "PLAYER", player)
    monkeypatch.setattr(music, "SEEK_CONFIRM_S", 0.3)
    monkeypatch.setattr(music, "START_CONFIRM_S", 0.3)
    async with httpx.AsyncClient() as client:
        return (await music._play_on_display(client, "http://jf", "key", "play moana", position))["summary"]


@pytest.mark.asyncio
async def test_the_film_starts_where_it_was_asked_to(monkeypatch: pytest.MonkeyPatch) -> None:
    player = _Display()
    assert await _play(monkeypatch, player, 6000, 3600) == "Playing Moana, from 1 hour in."
    assert player.sent[0]["op"] == "load" and player.sent[0]["start"] == 3600
    await player.previous()
    await player._load()
    assert "start" not in player.sent[-1]  # playing it again is from the beginning


@pytest.mark.asyncio
async def test_a_film_that_did_not_move_is_not_reported_as_moved(monkeypatch: pytest.MonkeyPatch) -> None:
    said = await _play(monkeypatch, _Display(seeks=False), 6000, 3600)
    assert said == "Playing Moana, but I couldn't skip to 1 hour."


@pytest.mark.asyncio
async def test_a_time_past_the_end_plays_from_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    player = _Display()
    assert await _play(monkeypatch, player, 1800, 3600) == "Playing Moana from the start, since it's only 30 minutes long."
    assert "start" not in player.sent[0]


@pytest.mark.asyncio
async def test_playing_without_a_time_says_nothing_about_one(monkeypatch: pytest.MonkeyPatch) -> None:
    player = _Display()
    assert await _play(monkeypatch, player, 6000, None) == "Playing Moana."
    assert "start" not in player.sent[0]


# ------------------------------------------------------------------------------- any film, or a kind of film
@pytest.mark.parametrize(
    ("said", "kind", "show"),
    [
        ("play one of my movies", "", False),
        ("Play a random movie.", "", False),
        ("play a movie", "", False),
        ("put on a funny movie", "funny", False),
        ("can you play a christmas movie", "christmas", False),
        ("let's watch an action movie", "action", False),
        ("play one of my shows", "", True),
    ],
)
def test_asking_for_any_film(said: str, kind: str, show: bool) -> None:
    assert jm.any_video(said) == (kind, show)


@pytest.mark.parametrize("said", ["play the lego movie", "play scary movie", "play a lego movie", "play the simpsons movie", "play a star is born", "play one", "play some music"])
def test_a_named_film_is_not_any_film(said: str) -> None:
    assert jm.any_video(said) is None


LIBRARY = [
    {"Id": "groove", "Type": "Movie", "Name": "The Emperor's New Groove", "Genres": ["Comedy"], "Tags": []},
    {"Id": "potter", "Type": "Movie", "Name": "Harry Potter and the Goblet of Fire", "Genres": ["Fantasy"], "Tags": ["christmas"]},
    {"Id": "muppet", "Type": "Movie", "Name": "The Muppet Christmas Carol", "Genres": ["Family"], "Tags": ["christmas"]},
    {"Id": "iron2", "Type": "Movie", "Name": "Iron Man 2", "Genres": ["Action"], "Tags": []},
    {"Id": "iron3", "Type": "Movie", "Name": "Iron Man 3", "Genres": ["Action"], "Tags": []},
    {"Id": "song", "Type": "Audio", "Name": "Groove Is in the Heart", "Genres": [], "Tags": []},
]


def _jellyfin() -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        p = dict(request.url.params)
        found = [i for i in LIBRARY if i["Type"] in (p.get("IncludeItemTypes") or i["Type"]).split(",")]
        found = [i for i in found if (p.get("searchTerm") or "").lower() in i["Name"].lower()]
        if p.get("Genres"):
            found = [i for i in found if set(p["Genres"].split("|")) & set(i["Genres"])]
        if p.get("Tags"):
            found = [i for i in found if p["Tags"] in i["Tags"]]
        return httpx.Response(200, json={"Items": found[: int(p.get("Limit") or 100)]})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture(autouse=True)
def _no_caches() -> None:
    jm._NAME_CACHE.clear()
    jm._GENRE_CACHE.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("said", "expected"),
    [
        ("play a funny movie", "groove"),
        ("play a christmas movie", "muppet"),  # named for it beats merely tagged with it
        ("Play Edver's New Groove.", "groove"),
        ("play iron men 3", "iron3"),
    ],
)
async def test_the_right_film_is_found(said: str, expected: str) -> None:
    async with _jellyfin() as client:
        queue, _ = await jm.resolve(client, "http://jf", {}, said)
    assert [i["Id"] for i in queue] == [expected]


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["play a horror movie", "play iron men 7", "play the new blue groove", "play emperor penguins"])
async def test_nothing_close_plays_nothing(said: str) -> None:
    async with _jellyfin() as client:
        queue, _ = await jm.resolve(client, "http://jf", {}, said)
    assert queue == []


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["put on a christmas movie", "let's watch a movie"])
async def test_asking_to_watch_reaches_the_player(said: str) -> None:
    call = await _call(said)
    assert call is not None and call[0] == "music" and call[1]["action"] == "play"


# ------------------------------------------------------------------------------- talk after the request
@pytest.mark.asyncio
async def test_talk_after_the_request_is_not_part_of_it() -> None:
    assert await _call("Skip to an hour in. That's the part with the boat race.") == ("music", {"action": "seek", "position_seconds": 3600})
    call = await _call(
        "Can you play the anniversary? and hook it up. Because the neighbors are away this week, you know, and you know that everybody else is... asleep."
    )
    assert call == ("music", {"action": "play", "query": "play the anniversary"})


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["play Dr. Stone", "play Mr. Robot", "play Kaiju No. 8", "play Guardians of the Galaxy Vol. 2"])
async def test_a_full_stop_inside_a_title_does_not_end_the_request(said: str) -> None:
    assert await _call(said) == ("music", {"action": "play", "query": said.lower()})


@pytest.mark.asyncio
async def test_a_second_request_is_not_dropped_as_talk() -> None:
    call = await _call("Play some jazz. Turn off the kitchen lights.")
    assert call != ("music", {"action": "play", "query": "play some jazz"})


@pytest.mark.asyncio
async def test_no_before_a_new_request_is_ignored() -> None:
    assert await _call("No, can you start playing music?") == ("music", {"action": "play", "query": "play music"})
    routed = await try_route("No.", TimerManager())
    assert routed is None or not routed.tool_call


# ------------------------------------------------------------------------------- weather and news
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("said", "day", "ask"),
    [
        ("What's the chance of snow for today?", "today", "snow"),
        ("what are the chances of rain tomorrow", "tomorrow", "rain"),
        ("what is the chance of it raining on saturday", "saturday", "rain"),
        ("Can you tell me whether or not it's going train tomorrow?", "tomorrow", "rain"),
    ],
)
async def test_the_chance_of_rain_or_snow(said: str, day: str, ask: str) -> None:
    assert await _call(said) == ("weather", {"action": "current", "day": day, "ask": ask})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "said",
    [
        "Tell me about the current AI news right now.",
        "Can you give me a run down of the current situation with AI? Oh, one second.",
        "what's new in ai",
        "give me the latest artificial intelligence news",
        "any news about ai",
    ],
)
async def test_ai_news_is_headlines(said: str) -> None:
    assert await _call(said) == ("news", {"action": "headlines", "topic": "ai"})


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["what is ai", "tell me about ai", "what's new in the kitchen", "give me a rundown of my day"])
async def test_questions_that_are_not_about_the_news(said: str) -> None:
    call = await _call(said)
    assert call is None or call[0] != "news"


@pytest.mark.asyncio
async def test_ai_is_a_topic_with_a_feed(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    async def stories(url: str) -> list[dict[str, Any]]:
        assert url == news.FEEDS["ai"][1]
        return [{"title": "A model", "summary": "", "published": None}]

    monkeypatch.setattr(news, "_stories", stories)
    result = await news.run({"action": "headlines", "topic": "ai"}, Settings(data_dir=str(tmp_path)))
    assert result["card"]["topic"] == "ai" and "ai" in result["card"]["topics"]

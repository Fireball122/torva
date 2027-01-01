"""'Play the song from the start' must restart or find the song, never shuffle the whole library."""
import asyncio
from typing import Any

import pytest

from server.jellyfin_media import parse_request
from server.local_player import LocalPlayer
from server.router import try_route
from server.tools import music


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "play the song from the start", "play it from the beginning", "start it over", "restart this song",
        "play that again", "replay the song", "can you play it again please",
    ],
)
async def test_restart_phrases_route_to_restart(text: str) -> None:
    routed = await try_route(text, None)
    assert routed is not None and routed.tool_call["args"]["action"] == "restart", text


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["play from the start by laufey", "play the song from the start by laufey", "play despacito again"])
async def test_named_songs_are_searched_not_restarted(text: str) -> None:
    routed = await try_route(text, None)
    assert routed is not None and routed.tool_call["args"]["action"] == "play", text


def test_from_the_start_is_a_title_not_filler() -> None:
    req = parse_request("play from the start by laufey")
    assert (req.title, req.artist) == ("from the start", "laufey")
    assert not req.generic
    assert parse_request("play the song from the start").title == "from the start"


class FakePlayer(LocalPlayer):
    def __init__(self) -> None:
        super().__init__()
        self.sent: list[dict[str, Any]] = []

        async def sender(msg: dict[str, Any]) -> None:
            self.sent.append(msg)

        self.attach(sender)


class Settings:
    jellyfin_url = "http://jf.invalid"
    jellyfin_api_key = ""


def _run(monkeypatch: pytest.MonkeyPatch, player: FakePlayer, query: str) -> dict[str, Any]:
    monkeypatch.setattr(music, "PLAYER", player)
    monkeypatch.setattr(music, "_cfg", lambda _s: ("http://jf.invalid", ""))
    return asyncio.run(music._run_jellyfin({"action": "restart", "query": query}, Settings()))  # type: ignore[arg-type]


def test_restart_while_playing_seeks_to_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    player = FakePlayer()
    asyncio.run(player.play([{"id": "1", "title": "Yellow", "artist": "Coldplay", "kind": "audio", "url": "u"}]))
    player.status, player.position = "playing", 120.0
    result = _run(monkeypatch, player, "play the song from the start")
    assert result["summary"] == "Starting it over."
    assert player.sent[-1] == {"type": "player", "op": "seek", "position": 0.0}


def test_restart_after_stop_replays_the_last_song(monkeypatch: pytest.MonkeyPatch) -> None:
    player = FakePlayer()
    asyncio.run(player.play([{"id": "1", "title": "Yellow", "artist": "Coldplay", "kind": "audio", "url": "u"}]))
    asyncio.run(player.stop())
    result = _run(monkeypatch, player, "play it again")
    assert "Yellow" in result["summary"] and player.sent[-1]["op"] == "load"


def test_restart_with_no_history_asks_instead_of_shuffling(monkeypatch: pytest.MonkeyPatch) -> None:
    player = FakePlayer()
    result = _run(monkeypatch, player, "start it over")
    assert "Nothing has played yet" in result["summary"]
    assert player.sent == []

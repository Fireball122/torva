"""Lyrics, the Spotify provider, provider routing in the music tool, and phone-only directions."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from server import lyrics, spotify, spotify_music
from server.config import Settings
from server.router import try_route
from server.timers import TimerManager
from server.tools import directions as directions_tool
from server.tools import music as music_tool
from server.ui_bus import CURRENT_DEVICE


@pytest.fixture(autouse=True)
def _fresh_lyrics_memory() -> None:
    lyrics._memory.clear()


# ---------------------------------------------------------------------------------------------- lyrics
def test_parse_lrc_handles_multiple_stamps_and_metadata() -> None:
    text = "[ar:Someone]\n[00:05.50]First\n[00:10.00][00:20.25]Chorus\n[01:02]Last\nnot a lyric line"
    assert lyrics.parse_lrc(text) == [
        {"t": 5.5, "text": "First"},
        {"t": 10.0, "text": "Chorus"},
        {"t": 20.25, "text": "Chorus"},
        {"t": 62.0, "text": "Last"},
    ]


def _client(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_jellyfin_lyrics_win_over_lrclib() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        assert request.url.path == "/Audio/abc/Lyrics"
        return httpx.Response(200, json={"Lyrics": [{"Text": "hello", "Start": 50_000_000}, {"Text": "world", "Start": 100_000_000}]})

    async with _client(handler) as client:
        result = await lyrics.get_lyrics("Song", "Artist", item_id="abc", jellyfin_base="http://jf", client=client)
    assert result["source"] == "Jellyfin"
    assert result["synced"] == [{"t": 5.0, "text": "hello"}, {"t": 10.0, "text": "world"}]
    assert seen == ["jf"]


@pytest.mark.asyncio
async def test_lrclib_search_fallback_and_caching(tmp_path: Path) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/api/get":
            return httpx.Response(404)
        if request.url.path == "/api/search":
            return httpx.Response(200, json=[{"plainLyrics": "plain only", "syncedLyrics": ""}, {"syncedLyrics": "[00:01.00]sync me"}])
        return httpx.Response(500)

    async with _client(handler) as client:
        first = await lyrics.get_lyrics("Song (feat. X)", "Artist", "Album", 200, cache_dir=tmp_path, client=client)
        second = await lyrics.get_lyrics("Song (feat. X)", "Artist", "Album", 200, cache_dir=tmp_path, client=client)
    assert first["source"] == "LRCLIB" and first["synced"] == [{"t": 1.0, "text": "sync me"}]
    assert second == first
    assert calls == ["/api/get", "/api/search"]  # the second call came from memory
    lyrics._memory.clear()
    async with _client(lambda r: httpx.Response(500)) as client:  # and from disk once memory is gone
        assert (await lyrics.get_lyrics("Song (feat. X)", "Artist", "Album", 200, cache_dir=tmp_path, client=client))["found"]


@pytest.mark.asyncio
async def test_lyrics_miss_is_not_cached_and_instrumental_is_reported() -> None:
    state = {"up": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if not state["up"]:
            raise httpx.ConnectError("offline")
        return httpx.Response(200, json={"instrumental": True})

    async with _client(handler) as client:
        assert (await lyrics.get_lyrics("Song", "Artist", client=client))["found"] is False
        state["up"] = True
        result = await lyrics.get_lyrics("Song", "Artist", client=client)
    assert result["found"] and result["instrumental"] and result["synced"] == []


def test_lyrics_route_returns_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    import server.main as main_mod

    seen: dict[str, Any] = {}

    async def fake(title: str, artist: str = "", album: str = "", duration: float = 0.0, **kw: Any) -> dict[str, Any]:
        seen.update(title=title, artist=artist, duration=duration, item_id=kw.get("item_id"))
        return {"found": True, "source": "Test", "synced": [], "plain": "la", "instrumental": False}

    monkeypatch.setattr(main_mod.lyrics_mod, "get_lyrics", fake)
    with TestClient(main_mod.create_app(preload_stt=False)) as client:
        res = client.get("/api/music/lyrics", params={"title": "T", "artist": "A", "duration": 123, "item_id": "x"})
    assert res.json()["plain"] == "la"
    assert seen == {"title": "T", "artist": "A", "duration": 123.0, "item_id": "x"}


# ---------------------------------------------------------------------------------------------- providers
@pytest.mark.parametrize(
    "text,expected",
    [
        ("play blinding lights on spotify", ("spotify", "play blinding lights")),
        ("play abbey road from Spotify", ("spotify", "play abbey road")),
        ("play something on jellyfin", ("jellyfin", "play something")),
        ("play blinding lights", ("", "play blinding lights")),
    ],
)
def test_detect_provider(text: str, expected: tuple[str, str]) -> None:
    assert spotify_music.detect_provider(text) == expected


def test_spotify_card_from_state() -> None:
    state = {
        "is_playing": True, "progress_ms": 61_000, "device": {"name": "Pixel"},
        "item": {"id": "t1", "uri": "spotify:track:t1", "name": "Song", "duration_ms": 200_000,
                 "artists": [{"name": "A"}, {"name": "B"}],
                 "album": {"name": "Alb", "images": [{"url": "big", "width": 640}, {"url": "mid", "width": 300}, {"url": "small", "width": 64}]}},
    }
    card = spotify.card_from_state(state, [{"id": "n", "uri": "u", "name": "Next", "artists": [{"name": "C"}]}])
    assert card["provider"] == "spotify" and card["playing"] and not card["paused"]
    assert (card["title"], card["artist"], card["album"], card["art_url"]) == ("Song", "A, B", "Alb", "mid")
    assert card["position_seconds"] == 61.0 and card["duration_seconds"] == 200.0
    assert card["device"] == "Spotify · Pixel" and card["queue"][0]["title"] == "Next"
    assert spotify.card_from_state(None)["playing"] is False


class _FakeSpotify:
    def __init__(self, state: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self._state = state

    async def state(self) -> dict[str, Any] | None:
        return self._state

    async def queue(self) -> list[dict[str, Any]]:
        return []

    async def search(self, query: str, kinds: str = "", limit: int = 6) -> dict[str, list[dict[str, Any]]]:
        self.calls.append(("search", query))
        return {
            "tracks": [{"id": "t1", "uri": "spotify:track:t1", "name": "Blinding Lights", "artists": [{"name": "The Weeknd"}], "album": {"name": "After Hours"}}],
            "albums": [{"id": "a1", "uri": "spotify:album:a1", "name": "Abbey Road", "artists": [{"name": "The Beatles"}]}],
            "artists": [], "playlists": [],
        }

    async def play(self, *, uri: str = "", context_uri: str = "", prefer_phone: bool = False) -> str:
        self.calls.append(("play", uri, context_uri, prefer_phone))
        return "Pixel"

    async def transport(self, action: str) -> bool:
        self.calls.append(("transport", action))
        return True


@pytest.fixture
def fake_spotify(monkeypatch: pytest.MonkeyPatch) -> _FakeSpotify:
    fake = _FakeSpotify({"is_playing": True, "progress_ms": 1000, "item": {"id": "t1", "name": "Song", "duration_ms": 1000, "artists": [], "album": {}}})
    monkeypatch.setattr(spotify, "configured", lambda: True)
    monkeypatch.setattr(spotify_music, "CLIENT", fake)
    monkeypatch.setattr(music_tool.spotify, "CLIENT", fake)
    return fake


@pytest.mark.asyncio
async def test_play_on_spotify_picks_track_and_prefers_phone_on_phone_turns(fake_spotify: _FakeSpotify) -> None:
    token = CURRENT_DEVICE.set("phone-pixel")
    try:
        result = await music_tool.run({"action": "play", "query": "blinding lights on spotify"}, Settings())
    finally:
        CURRENT_DEVICE.reset(token)
    assert ("play", "spotify:track:t1", "", True) in fake_spotify.calls
    assert "Blinding Lights by The Weeknd on Pixel" in result["summary"]
    assert result["card"]["provider"] == "spotify"


@pytest.mark.asyncio
async def test_album_hint_plays_the_album_as_context(fake_spotify: _FakeSpotify) -> None:
    await music_tool.run({"action": "play", "query": "the album abbey road", "provider": "spotify"}, Settings())
    assert ("search", "abbey road") in fake_spotify.calls
    assert ("play", "", "spotify:album:a1", False) in fake_spotify.calls


@pytest.mark.asyncio
async def test_card_pick_plays_exact_uri(fake_spotify: _FakeSpotify) -> None:
    await music_tool.run({"action": "play", "query": "x", "provider": "spotify", "uri": "spotify:track:zzz"}, Settings())
    assert ("play", "spotify:track:zzz", "", False) in fake_spotify.calls


@pytest.mark.asyncio
async def test_pause_follows_whatever_is_playing(fake_spotify: _FakeSpotify, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(music_tool.PLAYER, "queue", [])
    result = await music_tool.run({"action": "pause"}, Settings())
    assert ("transport", "pause") in fake_spotify.calls and result["summary"] == "Paused Spotify."


@pytest.mark.asyncio
async def test_spotify_not_set_up_says_so_and_never_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(spotify, "configured", lambda: False)
    called: list[str] = []

    async def jelly(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
        called.append("jellyfin")
        return {"summary": "jf"}

    monkeypatch.setattr(music_tool, "_run_jellyfin", jelly)
    result = await music_tool.run({"action": "play", "query": "song on spotify"}, Settings())
    assert "isn't set up" in result["summary"] and called == []
    assert result["card"]["online"] is False


@pytest.mark.asyncio
async def test_default_provider_is_jellyfin_and_lyrics_open_the_panel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(spotify, "configured", lambda: False)
    seen: list[dict[str, Any]] = []

    async def jelly(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
        seen.append(args)
        return {"summary": "x", "card": {"type": "music", "playing": True, "title": "Song"}}

    monkeypatch.setattr(music_tool, "_run_jellyfin", jelly)
    result = await music_tool.run({"action": "lyrics"}, Settings())
    assert seen[0]["action"] == "now_playing"
    assert result["card"]["show_lyrics"] is True and result["card"]["provider"] == "jellyfin"
    assert result["summary"] == "Here are the lyrics for Song."


@pytest.mark.asyncio
async def test_router_sends_lyrics_requests_to_the_music_tool() -> None:
    routed = await try_route("show me the lyrics", TimerManager())
    assert routed is not None and routed.tool_call == {"name": "music", "args": {"action": "lyrics"}}
    other = await try_route("play the lyrics video", TimerManager())
    assert other is None or other.intent != "music_lyrics"


def test_pkce_and_redirect_parsing() -> None:
    verifier, challenge = spotify.make_pkce()
    assert 43 <= len(verifier) <= 128 and "=" not in challenge
    assert spotify.code_from_redirect(f"{spotify.REDIRECT_URI}?code=abc&state=s1", "s1") == "abc"
    with pytest.raises(spotify.SpotifyError):
        spotify.code_from_redirect(f"{spotify.REDIRECT_URI}?code=abc&state=other", "s1")


@pytest.mark.asyncio
async def test_client_refreshes_token_and_reports_premium_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "spotify.json").write_text(json.dumps({"refresh_token": "r1"}))
    monkeypatch.setattr(spotify, "token_path", lambda: tmp_path / "spotify.json")
    monkeypatch.setattr(spotify, "client_id", lambda: "cid")
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/api/token":
            assert b"refresh_token=r1" in request.content
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        assert request.headers["Authorization"] == "Bearer tok"
        return httpx.Response(403, json={"error": {"reason": "PREMIUM_REQUIRED"}})

    client = spotify.SpotifyClient(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with pytest.raises(spotify.SpotifyError, match="Premium"):
        await client.transport("pause")
    with pytest.raises(spotify.SpotifyError):
        await client.transport("next")
    assert seen.count("/api/token") == 1  # the access token is reused
    await client.aclose()


# ---------------------------------------------------------------------------------------------- directions
async def _fake_fetch(destination: str, origin: str = "", mode: str = "driving", cfg: Any = None) -> dict[str, Any]:
    return {
        "type": "directions", "origin": "here", "destination": "Union Station", "dest_lat": 39.75, "dest_lon": -104.98,
        "mode": mode, "distance_miles": 3.0, "distance": "3.0 mi", "duration_minutes": 8, "duration": "8 min",
        "eta": "5:00 PM", "steps": [{"instruction": "Turn left"}], "map_svg": "<svg/>",
    }


@pytest.mark.asyncio
async def test_echo_gets_a_spoken_answer_without_a_card(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(directions_tool, "fetch_directions", _fake_fetch)
    token = CURRENT_DEVICE.set("echo-show-5")
    try:
        result = await directions_tool.run({"destination": "Union Station"}, Settings())
        empty = await directions_tool.run({"destination": ""}, Settings())
    finally:
        CURRENT_DEVICE.reset(token)
    assert "card" not in result and "device_action" not in result and "telemetry" not in result
    assert "8 minutes" in result["summary"] and "your phone" in result["summary"]
    assert "card" not in empty


@pytest.mark.asyncio
async def test_phone_and_untagged_contexts_still_get_the_card(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(directions_tool, "fetch_directions", _fake_fetch)
    token = CURRENT_DEVICE.set("phone-pixel")
    try:
        phone = await directions_tool.run({"destination": "Union Station"}, Settings())
    finally:
        CURRENT_DEVICE.reset(token)
    assert phone["card"]["type"] == "directions" and phone["device_action"]["action"] == "navigate"
    untagged = await directions_tool.run({"destination": "Union Station"}, Settings())  # no turn, e.g. the dev console
    assert untagged["card"]["type"] == "directions"

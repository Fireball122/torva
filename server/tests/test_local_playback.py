"""On-device Jellyfin playback: request parsing, ranking, playlist hygiene, and the player state machine."""
import asyncio

import pytest

from server.jellyfin_media import parse_request, playable, rank, rewrite_playlist
from server.local_player import LocalPlayer


# -- request parsing ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "text,title,prefer",
    [
        ("play emperor's new groove on jellyfin", "emperor's new groove", ""),
        ("play the movie The Emperor's New Groove", "the emperor's new groove", "video"),
        ("play Hallelujah", "hallelujah", ""),
        ("play the album Abbey Road", "abbey road", "audio"),
        ("watch breaking bad on jellyfin", "breaking bad", ""),
        ("play Planet Earth show", "planet earth", "video"),
    ],
)
def test_parse_strips_filler_and_detects_kind(text: str, title: str, prefer: str) -> None:
    req = parse_request(text)
    assert req.title == title
    assert req.prefer == prefer


def test_parse_artist_split() -> None:
    req = parse_request("play american pie by don mclean")
    assert (req.title, req.artist) == ("american pie", "don mclean")


@pytest.mark.parametrize(
    "text",
    [
        "", "music", "play music", "play some music", "play something", "play songs",
        # Reported live: the router used to leave "on jellyfin" / "random music on jellyfin" as the "title".
        "on jellyfin", "random music on jellyfin", "can you play music on jellyfin", "play random music on jellyfin",
        "play a random song", "shuffle music", "play something on jellyfin", "put on some music from jellyfin",
    ],
)
def test_generic_requests_have_no_title(text: str) -> None:
    assert parse_request(text).generic


@pytest.mark.parametrize("text,title", [("play some random jazz", "jazz"), ("play some good rock", "rock"), ("play random hallelujah", "hallelujah")])
def test_descriptors_are_not_part_of_the_title(text: str, title: str) -> None:
    assert parse_request(text).title == title


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    ["can you play music on jellyfin", "play random music on jellyfin", "shuffle music", "put on some music", "i want to listen to some music"],
)
async def test_router_sends_open_ended_music_requests_to_the_player(text: str) -> None:
    from server.jellyfin_media import parse_request as parse
    from server.router import try_route

    routed = await try_route(text, None)
    assert routed is not None and routed.tool_call["name"] == "music" and routed.tool_call["args"]["action"] == "play", text
    assert parse(routed.tool_call["args"]["query"]).generic, routed.tool_call


def test_shuffle_flag() -> None:
    assert parse_request("shuffle my music").shuffle


# -- ranking: real library shape from mediaserver ----------------------------------------------------

LIBRARY = [
    {"Id": "studio", "Type": "Studio", "Name": "Emperor Motion Pictures"},
    {"Id": "ep", "Type": "Episode", "Name": "The Late Emperor"},
    {"Id": "movie", "Type": "Movie", "Name": "The Emperor's New Groove"},
]


def test_movie_beats_episode_with_similar_words() -> None:
    ranked = rank([i for i in LIBRARY if i["Type"] != "Studio"], parse_request("play emperor's new groove on jellyfin"))
    assert ranked[0][1]["Id"] == "movie"
    assert ranked[0][0] > 90


def test_unrelated_title_scores_below_play_threshold() -> None:
    from server.jellyfin_media import MIN_SCORE

    ranked = rank(LIBRARY[1:], parse_request("play thunderstruck"))
    assert ranked[0][0] < MIN_SCORE


def test_artist_hint_prefers_matching_artist() -> None:
    songs = [
        {"Id": "a", "Type": "Audio", "Name": "American Pie", "Artists": ["Madonna"]},
        {"Id": "b", "Type": "Audio", "Name": "American Pie", "Artists": ["Don McLean"]},
    ]
    assert rank(songs, parse_request("play american pie by don mclean"))[0][1]["Id"] == "b"


def test_playable_video_uses_hls_proxy_without_credentials() -> None:
    p = playable({"Id": "0123456789abcdef0123456789abcdef", "Type": "Movie", "Name": "X", "RunTimeTicks": 60_000_000_000})
    assert p["kind"] == "video" and p["duration"] == 6000.0
    assert p["url"].startswith("/api/jf/Videos/0123456789abcdef0123456789abcdef/master.m3u8?")
    assert "MaxWidth=960" in p["url"] and "ApiKey" not in p["url"]


@pytest.mark.parametrize(
    "raw,title,artist",
    [
        ("Queen \u2013 Bohemian Rhapsody (Official Video Remastered)", "Bohemian Rhapsody", "Queen"),
        ("Laufey - From The Start (Official Audio)", "From The Start", "Laufey"),
        ("Avicii - The Nights (Lyrics) \uff02my father told me\uff02", "The Nights", "Avicii"),
        ("Hallelujah", "Hallelujah", ""),
        ("Ed Sheeran - Perfect", "Perfect", "Ed Sheeran"),
    ],
)
def test_rip_style_titles_are_split_for_display(raw: str, title: str, artist: str) -> None:
    from server.jellyfin_media import clean_track_name

    assert clean_track_name(raw, []) == (title, artist)


def test_playable_audio_uses_music_cache() -> None:
    p = playable({"Id": "abc", "Type": "Audio", "Name": "Song", "Artists": ["A", "B"]})
    assert p["url"] == "/api/music/cache/abc" and p["artist"] == "A, B"


# -- playlist hygiene ---------------------------------------------------------------------------

def test_rewrite_playlist_strips_api_key_and_trickplay() -> None:
    raw = (
        "#EXTM3U\n"
        '#EXT-X-IMAGE-STREAM-INF:BANDWIDTH=9538,URI="Trickplay/320/tiles.m3u8?MediaSourceId=x&ApiKey=SECRET"\n'
        "main.m3u8?ApiKey=SECRET&MediaSourceId=x\n"
        "hls1/main/0.ts?MediaSourceId=x&ApiKey=SECRET&runtimeTicks=0\n"
        "hls1/main/1.ts?MediaSourceId=x&ApiKey=SECRET\n"
    )
    out = rewrite_playlist(raw)
    assert "SECRET" not in out and "ApiKey" not in out and "IMAGE-STREAM" not in out
    assert "main.m3u8?MediaSourceId=x" in out
    assert "hls1/main/0.ts?MediaSourceId=x&runtimeTicks=0" in out
    assert "hls1/main/1.ts?MediaSourceId=x\n" in out


def test_proxy_refuses_non_media_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from server.main import create_app

    with TestClient(create_app(preload_stt=False)) as client:
        for path in ("Users", "System/Info", "Items/abc", "videos/not-an-id/x", "Library/Refresh"):
            assert client.get(f"/api/jf/{path}").status_code == 404, path


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["stop the movie", "turn off the music", "stop playing", "stop the song."])
async def test_router_sends_media_stop_to_the_player(text: str) -> None:
    from server.router import try_route

    routed = await try_route(text, None)
    assert routed is not None and routed.tool_call == {"name": "music", "args": {"action": "stop"}}


@pytest.mark.asyncio
async def test_bare_stop_stays_a_barge_in() -> None:
    from server.router import try_route

    routed = await try_route("stop", None)
    assert routed is not None and routed.abort and routed.tool_call is None


# -- player state machine -----------------------------------------------------------------------

def _player() -> tuple[LocalPlayer, list[dict]]:
    sent: list[dict] = []

    async def sender(frame: dict) -> None:
        sent.append(frame)

    p = LocalPlayer()
    p.attach(sender)
    return p, sent


def _items(n: int) -> list[dict]:
    return [{"id": f"t{i}", "title": f"Track {i}", "kind": "audio", "url": f"/u/{i}", "duration": 100} for i in range(n)]


@pytest.mark.asyncio
async def test_play_loads_first_item_and_reports_active() -> None:
    p, sent = _player()
    assert await p.play(_items(3))
    assert sent[-1]["op"] == "load" and sent[-1]["item"]["id"] == "t0"
    p.on_ui_state({"item_id": "t0", "status": "playing", "position": 3, "duration": 100})
    assert p.active and p.card()["title"] == "Track 0" and p.card()["playing"] and not p.card()["paused"]


@pytest.mark.asyncio
async def test_item_end_advances_and_last_end_stops() -> None:
    p, sent = _player()
    await p.play(_items(2))
    p.on_ui_state({"item_id": "t0", "status": "idle", "ended": True})
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert p.current["id"] == "t1"
    p.on_ui_state({"item_id": "t1", "status": "idle", "ended": True})
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not p.active and sent[-1]["op"] == "stop"


@pytest.mark.asyncio
async def test_stale_report_about_previous_item_is_ignored() -> None:
    p, _ = _player()
    await p.play(_items(2))
    await p.next()
    p.on_ui_state({"item_id": "t0", "status": "paused"})  # late frame from the track we left
    assert p.current["id"] == "t1" and p.status == "loading"


@pytest.mark.asyncio
async def test_playback_error_skips_to_next_item() -> None:
    p, _ = _player()
    await p.play(_items(2))
    p.on_ui_state({"item_id": "t0", "status": "idle", "error": "media error 4"})
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert p.current["id"] == "t1"


@pytest.mark.asyncio
async def test_pause_resume_are_optimistic_and_stop_clears_queue() -> None:
    p, sent = _player()
    await p.play(_items(2))
    await p.pause()
    assert p.status == "paused" and sent[-1]["op"] == "pause"
    await p.resume()
    assert p.status == "playing"
    await p.stop()
    assert not p.active and p.queue == []


@pytest.mark.asyncio
async def test_previous_restarts_when_far_into_track_else_goes_back() -> None:
    p, sent = _player()
    await p.play(_items(3), index=1)
    p.position = 30
    await p.previous()
    assert sent[-1]["op"] == "seek" and p.index == 1
    p.position = 2
    await p.previous()
    assert p.index == 0 and sent[-1]["op"] == "load"


@pytest.mark.asyncio
async def test_orphaned_playback_is_adopted_so_it_can_be_stopped() -> None:
    p, sent = _player()  # a fresh server: empty queue, but the display is still playing a track
    p.on_ui_state({"item_id": "t9", "status": "playing", "position": 40, "title": "Old Song", "kind": "audio"})
    assert p.active and p.card()["title"] == "Old Song"
    assert await p.stop()
    assert sent[-1]["op"] == "stop" and not p.active


@pytest.mark.asyncio
async def test_late_reports_after_stop_do_not_resurrect_playback() -> None:
    p, _ = _player()
    await p.play(_items(1))
    await p.stop()
    p.on_ui_state({"item_id": "t0", "status": "playing", "position": 41, "title": "Track 0"})  # in-flight timeupdate
    assert not p.active


@pytest.mark.asyncio
async def test_no_display_connected_reports_failure() -> None:
    p = LocalPlayer()  # nothing attached
    assert await p.play(_items(1)) is False

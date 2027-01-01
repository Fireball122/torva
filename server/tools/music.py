"""Jellyfin music playback control, search, and rich now-playing metadata."""

from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime
from typing import Any
from urllib.parse import quote

import httpx

from server import jellyfin_media
from server.config import Settings, load_runtime_config, not_set_up
from server import spotify, spotify_music
from server.local_player import PLAYER
from server.ui_bus import CURRENT_DEVICE

_FROM_START_RE = re.compile(r"\bfrom the (?:start|beginning)\b", re.I)
# "Play the song from the start" names a song that exists; "play it/this from the start", "restart" and "start it over"
# are how people ask for the beginning. The title wins only when the library really has it.
_TITLE_FROM_START_RE = re.compile(r"^(?:please\s+|can you\s+|could you\s+)*play\s+(?:me\s+)?(?:the\s+(?:song|track)\s+)?from the start(?:\s+please)?$", re.I)
_NAMED_SONG_RE = re.compile(r"\b(?:song|track)\s+(?:that(?:'s|\s+is)\s+)?(?:named|called)\b", re.I)
_LOCAL_TRANSPORT = {"pause", "unpause", "toggle", "next", "previous", "stop"}
# Queue control only exists for the display's own player, so these never go to Spotify.
_QUEUE_ACTIONS = {"queue_next", "queue_add", "whats_next", "shuffle", "repeat"}
_REPEAT_MODES = {"on": "all", "all": "all", "one": "one", "off": "off"}
_MAX_QUEUE_ADD = 50

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "music",
        "description": (
            "Play Jellyfin music, movies and shows ON THIS DISPLAY and control playback. Actions: play "
            "(query is any title, album, artist or movie, or a kind such as \"a funny movie\"; empty query plays a mix of the "
            "music library; position_seconds starts it that far in), "
            "now_playing, time_left (how much of it remains and when it ends), pause, unpause, toggle, next (optional count 1-10 to skip multiple tracks), previous, stop, "
            "restart (restart the current track from the beginning), seek (move within the current movie or song: "
            "position_seconds to go to a time, offset_seconds to skip forward, negative for back), search (query), "
            "lyrics (show the lyrics of "
            "the current song), queue_next (query: play this right after the current song), queue_add (query: add to "
            "the end of the queue), whats_next, shuffle (shuffle the queue), repeat (mode: on, off or one). Jellyfin is "
            "the default; set provider to spotify when the user asks for Spotify."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "now_playing", "time_left", "status", "play", "pause", "unpause", "toggle", "next", "previous", "stop",
                        "restart", "seek", "search", "lyrics", "queue_next", "queue_add", "whats_next", "shuffle", "repeat",
                    ],
                    "default": "now_playing",
                },
                "query": {"type": "string", "description": "Song, artist, or album to search/play."},
                "position_seconds": {"type": "integer", "minimum": 0, "description": "For seek and play: time from the start."},
                "offset_seconds": {"type": "integer", "description": "For seek: seconds to skip, negative for back."},
                "count": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 10,
                    "description": "Number of tracks to skip forward for the next action (1-10).",
                },
                "mode": {"type": "string", "enum": ["on", "off", "one", "all"], "description": "Repeat mode for the repeat action."},
                "provider": {"type": "string", "enum": ["jellyfin", "spotify"], "description": "Music service; omit for the default."},
                "uri": {"type": "string", "description": "Spotify URI of a chosen track, album or playlist."},
            },
            "additionalProperties": False,
        },
    },
}

_SESSION_CACHE: dict[str, Any] = {"ts": 0.0, "sessions": []}


def _cfg(settings: Settings) -> tuple[str, str]:
    cfg = load_runtime_config()
    music_cfg = cfg.get("tools", {}).get("music", {})
    base = str(settings.jellyfin_url or music_cfg.get("jellyfin_url") or "").rstrip("/")
    key = str(settings.jellyfin_api_key or music_cfg.get("api_key") or "")
    return base, key


def _headers(key: str) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if key:
        headers["X-Emby-Token"] = key
        headers["Authorization"] = (
            f'MediaBrowser Token="{key}", Client="Torva", Device="Torva", '
            'DeviceId="torva", Version="2.0"'
        )
    return headers


def _ticks_to_seconds(ticks: Any) -> float:
    try:
        return round(float(ticks or 0) / 10_000_000.0, 1)
    except (TypeError, ValueError):
        return 0.0


def _playing_session(sessions: list[dict[str, Any]]) -> dict[str, Any] | None:
    for sess in sessions:
        if sess.get("NowPlayingItem"):
            return sess
    return None


async def _get_sessions(client: httpx.AsyncClient, base: str, key: str) -> list[dict[str, Any]]:
    if not key:
        return []
    resp = await client.get(f"{base}/Sessions", headers=_headers(key))
    resp.raise_for_status()
    data = resp.json()
    return data if isinstance(data, list) else []


def _card_from_sessions(
    base: str,
    sessions: list[dict[str, Any]],
    server_name: str = "Jellyfin",
) -> dict[str, Any]:
    now = time.time()
    playing = _playing_session(sessions)
    queue: list[dict[str, Any]] = []
    for sess in sessions:
        item = sess.get("NowPlayingItem")
        if item:
            title, artist = _names(item)
            queue.append({"id": item.get("Id"), "title": title, "artist": artist})
    if not playing:
        return {
            "type": "music",
            "source": server_name,
            "online": True,
            "playing": False,
            "paused": False,
            "title": "Nothing playing",
            "artist": "Jellyfin",
            "album": "",
            "progress": 0.0,
            "position_seconds": 0,
            "duration_seconds": 0,
            "art_url": "",
            "queue": [],
            "sessions": len(sessions),
            "updated": now,
        }
    item = playing.get("NowPlayingItem") or {}
    play_state = playing.get("PlayState") or {}
    duration = _ticks_to_seconds(item.get("RunTimeTicks"))
    position = _ticks_to_seconds(play_state.get("PositionTicks"))
    tags = item.get("ImageTags") or {}
    item_id = item.get("Id") or ""
    art_url = ""
    if item_id and tags.get("Primary"):
        art_url = f"/api/music/art/{quote(str(item_id))}?tag={quote(str(tags['Primary']))}"
    elif item_id:
        art_url = f"/api/music/art/{quote(str(item_id))}"
    title, artist = _names(item)
    return {
        "type": "music",
        "source": server_name,
        "online": True,
        "playing": True,
        "paused": bool(play_state.get("IsPaused")),
        "title": title,
        "artist": artist,
        "album": item.get("Album") or "",
        "item_id": item_id,
        "session_id": playing.get("Id"),
        "device": playing.get("DeviceName") or "",
        "progress": round(position / duration, 3) if duration > 0 else 0.0,
        "position_seconds": position,
        "duration_seconds": duration,
        "volume": play_state.get("VolumeLevel"),
        "art_url": art_url,
        "queue": queue,
        "sessions": len(sessions),
        "updated": now,
    }


async def _search(
    client: httpx.AsyncClient, base: str, key: str, query: str
) -> list[dict[str, Any]]:
    resp = await client.get(
        f"{base}/Items",
        headers=_headers(key),
        params={
            "searchTerm": query,
            "IncludeItemTypes": "Audio,MusicAlbum,MusicArtist",
            "Recursive": "true",
            "Limit": 10,
            "Fields": "PrimaryImageAspectRatio,Artists,Album",
        },
    )
    if resp.status_code != 200:
        return []
    items = resp.json().get("Items") or []
    out: list[dict[str, Any]] = []
    for item in items:
        title, artist = _names(item)
        out.append(
            {
                "id": item.get("Id"),
                "title": title,
                "type": item.get("Type") or "Audio",
                "artist": artist,
                "album": item.get("Album") or "",
            }
        )
    return out


def _names(item: dict[str, Any]) -> tuple[str, str]:
    """Title and artist fit to show and say: many files are called "Artist - Title (Official Video)"."""
    if item.get("Type") not in (None, "Audio"):
        return str(item.get("Name") or "Unknown"), ""
    title, artist = jellyfin_media.clean_track_name(str(item.get("Name") or ""), item.get("Artists") or [])
    return title, artist or item.get("AlbumArtist") or ""


def _skip_count(raw: Any) -> int:
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return 1
    return max(1, min(10, n))


async def _local_transport(action: str, count: int = 1) -> dict[str, Any]:
    """Pause/resume/skip/stop the player running on this display."""
    if action == "toggle":
        action = "unpause" if PLAYER.status == "paused" else "pause"
    if action == "pause":
        ok, spoken = await PLAYER.pause(), "Paused."
    elif action == "unpause":
        ok, spoken = await PLAYER.resume(), "Resuming."
    elif action == "next":
        steps = _skip_count(count)
        if steps == 1:
            had_next = PLAYER.index + 1 < len(PLAYER.queue)
            ok = await PLAYER.next()
            spoken = "Skipping ahead." if had_next else "That was the last one, so I've stopped."
            ok = ok or not had_next
        else:
            remaining = len(PLAYER.queue) - PLAYER.index - 1
            if remaining <= 0:
                ok = await PLAYER.stop()
                spoken = "That was the last one, so I've stopped."
            elif steps <= remaining:
                PLAYER.index += steps
                ok = await PLAYER._load()
                spoken = f"Skipping {steps} tracks."
            else:
                ok = await PLAYER.stop()
                spoken = f"There were only {remaining} left, so I've stopped."
    elif action == "previous":
        ok, spoken = await PLAYER.previous(), "Going back."
    else:
        ok, spoken = await PLAYER.stop(), "Stopped."
    if not ok:
        return {"summary": "The display isn't connected, so I can't control playback.", "card": PLAYER.card()}
    return {"summary": spoken, "card": PLAYER.card(), "data": PLAYER.snapshot()}


_NO_SONG_NAMED = "Sorry, I didn't catch which song you wanted. Which one should I play?"


SEEK_CONFIRM_S = 6.0
START_CONFIRM_S = 10.0  # a film needs a few seconds to load before it can be anywhere
_SEEK_SLACK_S = 20.0


def _spoken_time(seconds: float) -> str:
    h, rest = divmod(int(seconds), 3600)
    m, s = divmod(rest, 60)
    parts = [f"{n} {unit}{'' if n == 1 else 's'}" for n, unit in ((h, "hour"), (m, "minute"), (s, "second")) if n]
    return " ".join(parts) or "the start"


async def _reached(target: float, within: float) -> bool:
    """True once the display reports playing at about `target` seconds."""
    waited = 0.0
    while abs(PLAYER.position - target) > _SEEK_SLACK_S:
        if waited >= within or not PLAYER.active:
            return False
        await asyncio.sleep(0.25)
        waited += 0.25
    return True


async def _seek(position: Any, offset: Any) -> dict[str, Any]:
    """Move within what this display is playing, and only say it moved once the display reports that it did."""
    if not PLAYER.active:
        return {"summary": "Nothing's playing, so there's nothing to skip through."}
    try:
        target = float(position) if position is not None else PLAYER.position + float(offset)
    except (TypeError, ValueError):
        return {"summary": "What time should I skip to?"}
    target = max(0.0, target)
    if PLAYER.duration and target >= PLAYER.duration:
        return {"summary": f"This is only {_spoken_time(PLAYER.duration)} long.", "card": PLAYER.card()}
    if not await PLAYER.seek(target):
        return {"summary": "The display isn't connected, so I can't control playback.", "card": PLAYER.card()}
    if not await _reached(target, SEEK_CONFIRM_S):
        return {"summary": "The picture didn't move, so skipping isn't working on this one.", "card": PLAYER.card()}
    return {"summary": f"Skipping to {_spoken_time(target)}.", "card": PLAYER.card(), "data": PLAYER.snapshot()}


def _time_left() -> dict[str, Any]:
    if not PLAYER.active:
        return {"summary": "Nothing's playing right now."}
    card = PLAYER.card()
    length = float(card.get("duration_seconds") or 0)
    left = length - float(card.get("position_seconds") or 0)
    if not length or left < 0:
        return {"summary": f"I can't tell how long {card['title']} is.", "card": card}
    if left < 60:
        return {"summary": "Less than a minute.", "card": card}
    left = round(left / 60) * 60
    ends = "" if card["paused"] or left < 600 else f" It ends at {datetime.fromtimestamp(time.time() + left).strftime('%I:%M %p').lstrip('0')}."
    return {"summary": f"{_spoken_time(left)} left in {card['title']}.{ends}", "card": card, "data": card}


def _whats_next() -> dict[str, Any]:
    if not PLAYER.active:
        return {"summary": "Nothing's playing, so there's no queue yet.", "card": PLAYER.card()}
    ahead = PLAYER.upcoming(1)
    if not ahead:
        return {"summary": "That's the last one in the queue.", "card": PLAYER.card()}
    nxt = ahead[0]
    spoken = f"Up next is {nxt.get('title') or 'something'}" + (f" by {nxt['artist']}" if nxt.get("artist") else "")
    more = len(PLAYER.queue) - PLAYER.index - 2
    spoken += f", with {more} more after that." if more > 0 else "."
    return {"summary": spoken, "card": PLAYER.card(), "data": PLAYER.snapshot()}


def _set_repeat(mode_arg: str) -> dict[str, Any]:
    mode = _REPEAT_MODES.get(mode_arg.strip().lower())
    if mode is None:
        return {"summary": "Repeat can be on, off, or just this one.", "card": PLAYER.card()}
    if not PLAYER.active:
        return {"summary": "Nothing's playing, so there's nothing to repeat.", "card": PLAYER.card()}
    PLAYER.set_repeat(mode)
    spoken = {"off": "Repeat is off.", "one": "Repeating this one until you say otherwise.", "all": "Repeat is on."}[mode]
    return {"summary": spoken, "card": PLAYER.card(), "data": PLAYER.snapshot()}


async def _queue_request(action: str, query: str, base: str, key: str, mode: str) -> dict[str, Any]:
    """Queue control for the display's player. Adding or shuffling with nothing playing just starts playback."""
    if action == "whats_next":
        return _whats_next()
    if action == "repeat":
        return _set_repeat(mode)
    if action == "shuffle" and PLAYER.active:
        shuffled = PLAYER.shuffle_upcoming()
        if not shuffled:
            return {"summary": "There's nothing after this one to shuffle.", "card": PLAYER.card()}
        return {"summary": "Shuffled the rest of the queue.", "card": PLAYER.card(), "data": PLAYER.snapshot()}
    if action in {"queue_next", "queue_add"} and not query:
        return {"summary": "Which song should I add?", "card": PLAYER.card()}
    if not key:
        return {"summary": "Jellyfin needs an API key in the server settings before I can play anything."}
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            if action == "shuffle" or not PLAYER.active:
                return await _play_on_display(client, base, key, query or "shuffle")
            queue, label = await jellyfin_media.resolve(client, base, _headers(key), query)
    except (httpx.HTTPError, ValueError):
        return {"summary": "Jellyfin didn't answer, so I couldn't change the queue.", "card": PLAYER.card()}
    if not queue and jellyfin_media.parse_request(query).junk:
        return {"summary": _NO_SONG_NAMED, "card": PLAYER.card()}
    if not queue:
        what = f"\u201c{label}\u201d" if label else "that"
        return {"summary": f"I couldn't find {what} in your Jellyfin library.", "card": PLAYER.card()}
    items = [jellyfin_media.playable(i) for i in queue[:_MAX_QUEUE_ADD]]
    added = PLAYER.enqueue(items, play_next=action == "queue_next")
    if not added:
        return {"summary": "The queue is full, so I've left it as it is.", "card": PLAYER.card()}
    first = items[0].get("title") or label
    what = first if added == 1 else f"{label}, {added} tracks"
    where = "next" if action == "queue_next" else "to the end of the queue"
    spoken = f"Playing {what} next." if action == "queue_next" else f"Added {what} {where}."
    return {"summary": spoken, "card": PLAYER.card(), "data": PLAYER.snapshot()}


async def _play_on_display(client: httpx.AsyncClient, base: str, key: str, query: str, position: Any = None) -> dict[str, Any]:
    """Resolve a spoken request in Jellyfin and start it on this display, `position` seconds in when given."""
    if not key:
        return {"summary": "Jellyfin needs an API key in the server settings before I can play anything."}
    if jellyfin_media.junk_request(query):
        return {"summary": _NO_SONG_NAMED, "card": PLAYER.card()}
    queue, label = await jellyfin_media.resolve(client, base, _headers(key), query)
    if not queue and jellyfin_media.parse_request(query).junk:
        return {"summary": _NO_SONG_NAMED, "card": PLAYER.card()}  # only filler heard, and no song is named that
    if not queue:
        what = f"\u201c{label}\u201d" if label else "any music"
        close = await jellyfin_media.suggestions(client, base, _headers(key), query) if label else []
        hint = f" The closest names there are {', '.join(close)}." if close else ""
        return {"summary": f"I couldn't find {what} in your Jellyfin library.{hint}", "card": PLAYER.card()}
    return await _start_on_display(queue, label, position)


async def play_item_on_display(client: httpx.AsyncClient, base: str, key: str, item_id: str) -> dict[str, Any]:
    """Start the Jellyfin item already chosen by id on this display, without searching for its name again."""
    queue, label = await jellyfin_media.expand_id(client, base, _headers(key), item_id)
    if not queue:
        return {"summary": "I found it, but there's nothing in it I can play here.", "card": PLAYER.card()}
    return await _start_on_display(queue, label)


async def _start_on_display(queue: list[dict[str, Any]], label: str, position: Any = None) -> dict[str, Any]:
    """Hand a resolved queue to the display's player and say what is playing."""
    items = [jellyfin_media.playable(i) for i in queue]
    first = items[0]
    try:
        start = max(0.0, float(position or 0))
    except (TypeError, ValueError):
        start = 0.0
    too_late = bool(start and first["duration"] and start >= first["duration"])
    if not await PLAYER.play(items, start=0.0 if too_late else start):
        return {"summary": "The display isn't connected right now, so I can't play that.", "card": PLAYER.card()}
    if first["kind"] == "video":
        spoken = f"Playing {first['title']}."
    elif len(items) > 1:
        spoken = f"Playing {label}, {len(items)} tracks."
    else:
        spoken = f"Playing {first['title']}" + (f" by {first['artist']}." if first["artist"] else ".")
    if too_late:
        spoken = f"{spoken.rstrip('.')} from the start, since it's only {_spoken_time(first['duration'])} long."
    elif start:
        moved = await _reached(start, START_CONFIRM_S) or "data" in await _seek(start, None)
        spoken = f"{spoken.rstrip('.')}, " + (f"from {_spoken_time(start)} in." if moved else f"but I couldn't skip to {_spoken_time(start)}.")
    return {"summary": spoken, "card": PLAYER.card(), "data": PLAYER.snapshot()}


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Pick the music provider (Jellyfin unless asked or already in use), run the action, tag the card."""
    action = str(args.get("action") or "now_playing").lower()
    query = str(args.get("query") or "").strip()
    detected, query = spotify_music.detect_provider(query)
    provider = str(args.get("provider") or detected or "").lower()
    if action in _QUEUE_ACTIONS or action == "time_left":
        provider = "jellyfin"
    if not provider:
        provider = await _current_provider(action)
    call_args = {**args, "query": query}
    if action in {"play", "search"} and provider != "spotify" and query and jellyfin_media.junk_request(query):
        # "that's the", "it", or a complaint that mentions music: ask rather than search for filler.
        return {"summary": _NO_SONG_NAMED, "card": PLAYER.card()}

    if provider != "spotify" and action in {"play", "search"} and (missing := not_set_up("media_jellyfin", settings)):
        return missing
    if provider == "spotify":
        prefer_phone = str(CURRENT_DEVICE.get() or "").startswith("phone-")
        result = await spotify_music.run(action, query, call_args, prefer_phone)
    else:
        result = await _run_jellyfin({**call_args, "action": "now_playing" if action == "lyrics" else action}, settings)
        if isinstance(result.get("card"), dict):
            result["card"].setdefault("provider", "jellyfin")
        if action == "lyrics" and isinstance(result.get("card"), dict) and result["card"].get("playing") and result["card"]["type"] == "music":
            result["card"]["show_lyrics"] = True
    card = result.get("card")
    if action == "lyrics" and isinstance(card, dict):
        if card.get("type") == "sounds":
            result["summary"] = f"{card['title']} has no words."
        elif card.get("playing"):
            result["summary"] = f"Here are the lyrics for {card.get('title', 'this song')}."
        elif card.get("online", True):
            result["summary"] = "Nothing is playing, so there are no lyrics to show."
    return result


async def _current_provider(action: str) -> str:
    """Which service an un-named request means: the configured default, except that controls follow what is playing."""
    default = str((load_runtime_config().get("tools", {}).get("music", {}) or {}).get("provider") or "jellyfin").lower()
    if action in {"play", "search"} or PLAYER.active or not spotify.configured():
        return default
    try:
        state = await spotify.CLIENT.state()
    except spotify.SpotifyError:
        return default
    return "spotify" if (state or {}).get("item") else default


async def _run_jellyfin(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Execute a music action against Jellyfin and return summary + rich card."""
    action = str(args.get("action") or "now_playing").lower()
    query = str(args.get("query") or "").strip()
    count = _skip_count(args.get("count"))
    base, key = _cfg(settings)

    # "Stop" must always reach the display, even if the server has lost track of what is playing (it can after a
    # restart): sending a stop to a display with nothing playing is harmless, being unable to stop is not.
    if action == "stop" and not PLAYER.active:
        await PLAYER.stop()
    if action == "time_left":
        return _time_left()
    if action == "seek":
        return await _seek(args.get("position_seconds"), args.get("offset_seconds"))
    # Whatever is playing on this display takes priority over other Jellyfin clients.
    if PLAYER.active and action in _LOCAL_TRANSPORT:
        return await _local_transport(action, count=count)
    if PLAYER.active and action in {"now_playing", "status"}:
        card = PLAYER.card()
        state = "paused" if card["paused"] else "playing"
        artist = str(card.get("artist") or "")
        by = f" by {artist}" if artist not in {"", "Video"} and artist.lower() not in card["title"].lower() else ""
        return {"summary": f"{card['title']}{by} is {state} on this display.", "card": card, "data": card}
    if action == "play" and not query and PLAYER.active and PLAYER.status == "paused":
        return await _local_transport("unpause")
    if action in _QUEUE_ACTIONS:
        return await _queue_request(action, query, base, key, str(args.get("mode") or "on"))
    if action == "restart":
        # "Play it from the start" never means "pick something at random".
        # Search the library first when nothing is playing, or when the words name a song rather than "this one".
        search_first = _FROM_START_RE.search(query) and key and (
            not PLAYER.active or _NAMED_SONG_RE.search(query) or _TITLE_FROM_START_RE.search(query)
        )
        if search_first:
            try:
                async with httpx.AsyncClient(timeout=5.0) as client:
                    played = await _play_on_display(client, base, key, query)
                if played.get("data"):
                    return played
            except httpx.HTTPError:
                pass
        if PLAYER.active:
            if not await PLAYER.seek(0.0):
                return {"summary": "The display isn't connected, so I can't control playback.", "card": PLAYER.card()}
            if PLAYER.status == "paused":
                await PLAYER.resume()
            return {"summary": "Starting it over.", "card": PLAYER.card(), "data": PLAYER.snapshot()}
        if PLAYER.last_item is not None and await PLAYER.play([PLAYER.last_item]):
            return {"summary": f"Playing {PLAYER.last_item.get('title') or 'that'} again.",
                    "card": PLAYER.card(), "data": PLAYER.snapshot()}
        return {"summary": "Nothing has played yet, so there's nothing to restart. Tell me which song you want.",
                "card": PLAYER.card()}

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            pub = await client.get(f"{base}/System/Info/Public")
            pub.raise_for_status()
            server_name = pub.json().get("ServerName") or "Jellyfin"
            sessions = await _get_sessions(client, base, key)
            card = _card_from_sessions(base, sessions, server_name)

            if action == "search":
                if not query:
                    return {"summary": "What song or album should I search for?", "card": card}
                results = await _search(client, base, key, query)
                card["search_results"] = results
                card["search_query"] = query
                if not results:
                    summary = f"I couldn't find {query} on {server_name}."
                else:
                    titles = ", ".join(r["title"] for r in results[:4])
                    summary = f"I found {titles} on {server_name}."
                return {"summary": summary, "card": card, "data": card}

            if action == "play":
                return await _play_on_display(client, base, key, query, args.get("position_seconds"))

            if action in {"pause", "unpause", "next", "previous", "stop", "toggle"}:
                playing = _playing_session(sessions)
                if not key:
                    return {
                        "summary": "Jellyfin playback control needs an API key.",
                        "card": card,
                        "telemetry": {"title": "Music", "subtitle": "Jellyfin", "status": "warn", "metrics": [{"label": "Config", "value": "Missing API key"}]},
                    }
                if not playing:
                    return {"summary": "Nothing's playing right now.", "card": card}
                sid = playing.get("Id")
                play_state = playing.get("PlayState") or {}
                command = {
                    "pause": "Pause",
                    "unpause": "Unpause",
                    "next": "NextTrack",
                    "previous": "PreviousTrack",
                    "stop": "Stop",
                }.get(action)
                if action == "toggle":
                    command = "Unpause" if play_state.get("IsPaused") else "Pause"
                steps = count if action == "next" else 1
                resp = None
                for _ in range(steps):
                    resp = await client.post(
                        f"{base}/Sessions/{sid}/Playing/{command}",
                        headers=_headers(key),
                    )
                    if resp.status_code >= 300:
                        break
                if resp is None or resp.status_code >= 300:
                    return {"summary": f"Jellyfin did not accept the {action} command.", "card": card}
                sessions = await _get_sessions(client, base, key)
                card = _card_from_sessions(base, sessions, server_name)
                spoken = {
                    "pause": "Paused the music.",
                    "unpause": "Resuming the music.",
                    "next": f"Skipping {steps} tracks." if steps > 1 else "Skipping to the next track.",
                    "previous": "Going back to the previous track.",
                    "stop": "Stopped the music.",
                    "toggle": "Toggled playback.",
                }[action]
                return {"summary": spoken, "card": card, "data": card}

            # now_playing / status
            if not key:
                summary = (
                    f"{server_name} is online, but no Jellyfin API key is configured, so I can't read active music sessions."
                )
            elif card.get("playing"):
                state = "paused" if card.get("paused") else "playing"
                summary = f"{card['title']} by {card['artist']} is {state} on {card.get('device') or server_name}."
            else:
                summary = f"Nothing is playing on {server_name} right now."
            return {
                "summary": summary,
                "card": card,
                "data": card,
                "telemetry": {
                    "title": "Music",
                    "subtitle": server_name,
                    "status": "ok",
                    "metrics": [
                        {"label": "Now Playing", "value": card.get("title", "Idle")},
                        {"label": "Artist", "value": card.get("artist", "")},
                    ],
                },
            }
    except Exception as exc:
        card = {
            "type": "music",
            "source": "Jellyfin",
            "online": False,
            "playing": False,
            "title": "Jellyfin offline",
            "artist": base,
            "album": "",
            "progress": 0.0,
            "art_url": "",
            "queue": [],
            "error": str(exc),
            "updated": time.time(),
        }
        return {
            "summary": "I can't reach the music library right now. Jellyfin isn't answering.",
            "card": card,
            "telemetry": {"title": "Music", "subtitle": base, "status": "offline", "metrics": [{"label": "Status", "value": "Offline"}]},
        }

"""Jellyfin media status, library search, and playback control tool."""

from __future__ import annotations

from typing import Any

import httpx

from server.config import Settings
from server.tools import music

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "media_jellyfin",
        "description": (
            "Inspect and control Jellyfin: server status/sessions, libraries, recently added items, "
            "and search across movies, shows, episodes, music, and books. Use action=play with a query to play "
            "a movie/show/song on an active Jellyfin client session, or pause/unpause/next/previous/stop."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "status",
                        "libraries",
                        "recent",
                        "search",
                        "play",
                        "pause",
                        "unpause",
                        "next",
                        "previous",
                        "stop",
                    ],
                    "description": "Jellyfin query, search, or playback command.",
                    "default": "status",
                },
                "query": {
                    "type": "string",
                    "description": "Movie, show, song, artist, album, or book to search for, or item to play.",
                },
                "library": {
                    "type": "string",
                    "description": "Optional library name filter for search/recent, e.g. Movies, Series, Music, Shows.",
                },
            },
            "additionalProperties": False,
        },
    },
}

_PLAYSTATE_MAP = {
    "pause": "Pause",
    "unpause": "Unpause",
    "next": "NextTrack",
    "previous": "PreviousTrack",
    "stop": "Stop",
}


def _headers(api_key: str) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if api_key:
        headers["X-Emby-Token"] = api_key
        headers["Authorization"] = (
            f'MediaBrowser Token="{api_key}", Client="Torva", Device="Torva", '
            'DeviceId="torva", Version="3.0"'
        )
    return headers


async def _sessions(client: httpx.AsyncClient, base: str, api_key: str) -> list[dict[str, Any]]:
    if not api_key:
        return []
    resp = await client.get(f"{base}/Sessions", headers=_headers(api_key))
    if resp.status_code != 200:
        return []
    data = resp.json()
    return data if isinstance(data, list) else []


def _pick_playback_session(sessions: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Pick the best controllable client session, preferring one already playing."""
    candidates = []
    for sess in sessions:
        if not isinstance(sess, dict):
            continue
        sid = sess.get("Id")
        if not sid:
            continue
        client_name = str(sess.get("Client") or "")
        device_name = str(sess.get("DeviceName") or "")
        if "Jellystat" in client_name or device_name.lower() == "jellyfin server":
            continue
        score = 0
        if sess.get("NowPlayingItem"):
            score += 4
        if sess.get("SupportsMediaControl"):
            score += 3
        if sess.get("PlayableMediaTypes"):
            score += 1
        if sess.get("UserId"):
            score += 1
        if score:
            candidates.append((score, sess))
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return candidates[0][1]


def _item_summary(item: dict[str, Any]) -> dict[str, Any]:
    artists = item.get("Artists") or []
    return {
        "id": item.get("Id"),
        "title": item.get("Name") or "Unknown",
        "type": item.get("Type") or "Movie",
        "year": item.get("ProductionYear"),
        "overview": str(item.get("Overview") or "")[:240],
        "artist": ", ".join(artists) or item.get("AlbumArtist") or "",
        "album": item.get("Album") or "",
        "series": item.get("SeriesName") or "",
        "rating": item.get("CommunityRating"),
    }


async def _search_items(
    client: httpx.AsyncClient,
    base: str,
    api_key: str,
    query: str,
    library: str = "",
) -> list[dict[str, Any]]:
    if not api_key:
        return []
    item_types = "Movie,Series,Episode,Audio,MusicAlbum,MusicArtist,Book"
    resp = await client.get(
        f"{base}/Items",
        headers=_headers(api_key),
        params={
            "searchTerm": query,
            "IncludeItemTypes": item_types,
            "Recursive": "true",
            "Limit": 10,
            "Fields": "Overview,ProductionYear,Genres,Artists,Album,SeriesName,CommunityRating,Path",
        },
    )
    if resp.status_code != 200:
        return []
    items = resp.json().get("Items") or []
    out = [_item_summary(item) for item in items if isinstance(item, dict)]
    lib = library.strip().lower()
    if lib:
        filtered = [
            item
            for item in out
            if lib in str(item.get("type") or "").lower()
            or lib in str(item.get("series") or "").lower()
            or lib in str(item.get("artist") or "").lower()
            or lib in str(item.get("title") or "").lower()
        ]
        if filtered:
            out = filtered
    return out


async def _recent_items(
    client: httpx.AsyncClient,
    base: str,
    api_key: str,
    library: str = "",
) -> list[dict[str, Any]]:
    if not api_key:
        return []
    types = "Movie,Series,Episode,Audio,MusicAlbum,Book"
    resp = await client.get(
        f"{base}/Items",
        headers=_headers(api_key),
        params={
            "Recursive": "true",
            "SortBy": "DateCreated,SortName",
            "SortOrder": "Descending",
            "IncludeItemTypes": types,
            "Limit": 10,
            "Fields": "Overview,ProductionYear,Genres,Artists,Album,SeriesName,CommunityRating,Path",
        },
    )
    if resp.status_code != 200:
        return []
    items = resp.json().get("Items") or []
    out = [_item_summary(item) for item in items if isinstance(item, dict)]
    lib = library.strip().lower()
    if lib:
        filtered = [
            item
            for item in out
            if lib in str(item.get("type") or "").lower()
            or lib in str(item.get("series") or "").lower()
            or lib in str(item.get("album") or "").lower()
        ]
        if filtered:
            out = filtered
    return out


async def _play_item(
    client: httpx.AsyncClient,
    base: str,
    api_key: str,
    item_id: str,
    sessions: list[dict[str, Any]],
) -> tuple[bool, dict[str, Any] | None]:
    target = _pick_playback_session(sessions)
    if target is None:
        return False, None
    sid = target.get("Id")
    resp = await client.post(
        f"{base}/Sessions/{sid}/Playing",
        headers={**_headers(api_key), "Content-Type": "application/json"},
        json={"PlayCommand": "PlayNow", "ItemIds": [item_id], "StartPositionTicks": 0},
    )
    return resp.status_code < 300, target


async def send_playstate_command(command: str, settings: Settings) -> bool:
    """Send a Jellyfin playstate command to the best active client session."""
    if not settings.jellyfin_api_key:
        return False
    base = settings.jellyfin_url.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            sessions = await _sessions(client, base, settings.jellyfin_api_key)
            target = _pick_playback_session(sessions)
            if not target:
                return False
            sid = target.get("Id")
            cmd_resp = await client.post(
                f"{base}/Sessions/{sid}/Playing/{command}",
                headers=_headers(settings.jellyfin_api_key),
            )
            return cmd_resp.status_code < 300
    except httpx.HTTPError:
        return False


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Query Jellyfin status/sessions/libraries/search or send playback control."""
    action = str(args.get("action") or "status").lower()
    query = str(args.get("query") or "").strip()
    library = str(args.get("library") or "").strip()
    base = settings.jellyfin_url.rstrip("/")
    api_key = settings.jellyfin_api_key

    if action in _PLAYSTATE_MAP:
        if not api_key:
            return {
                "summary": "Jellyfin API key is not configured for playback control.",
                "telemetry": {
                    "title": "Jellyfin",
                    "subtitle": base,
                    "status": "warn",
                    "metrics": [{"label": "Config", "value": "Missing JELLYFIN_API_KEY"}],
                },
            }
        ok = await send_playstate_command(_PLAYSTATE_MAP[action], settings)
        if ok:
            return {
                "summary": f"Sent {action} command to Jellyfin.",
                "telemetry": {
                    "title": "Jellyfin",
                    "subtitle": base,
                    "status": "ok",
                    "metrics": [{"label": "Playback", "value": action.title()}],
                },
            }
        return {
            "summary": "No active Jellyfin playback session was found.",
            "telemetry": {
                "title": "Jellyfin",
                "subtitle": base,
                "status": "idle",
                "metrics": [{"label": "Playback", "value": "No active session"}],
            },
        }

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            pub = await client.get(f"{base}/System/Info/Public")
            pub.raise_for_status()
            info = pub.json()
            server_name = info.get("ServerName") or "Jellyfin"
            version = info.get("Version") or "unknown"

            if action == "libraries":
                folders: list[dict[str, Any]] = []
                if api_key:
                    resp = await client.get(f"{base}/Library/VirtualFolders", headers=_headers(api_key))
                    if resp.status_code == 200:
                        raw = resp.json()
                        for folder in raw if isinstance(raw, list) else []:
                            if not isinstance(folder, dict):
                                continue
                            folders.append(
                                {
                                    "name": folder.get("Name") or "Library",
                                    "type": folder.get("CollectionType") or "mixed",
                                    "id": folder.get("ItemId"),
                                }
                            )
                names = ", ".join(f"{f['name']} ({f['type']})" for f in folders[:8])
                summary = (
                    f"{server_name} has libraries: {names}."
                    if names
                    else f"{server_name} is online, but I could not read its libraries."
                )
                return {
                    "summary": summary,
                    "telemetry": {
                        "title": server_name,
                        "subtitle": "Jellyfin Libraries",
                        "status": "ok",
                        "metrics": [{"label": "Libraries", "value": str(len(folders))}]
                        + [{"label": f["name"][:18], "value": f["type"]} for f in folders[:3]],
                    },
                    "data": {"server_name": server_name, "version": version, "libraries": folders},
                }

            if action in {"search", "recent"}:
                if not query and action == "search":
                    return {
                        "summary": "What movie, show, song, or book should I search for on Jellyfin?",
                        "telemetry": {
                            "title": server_name,
                            "subtitle": "Jellyfin search",
                            "status": "warn",
                            "metrics": [{"label": "Query", "value": "Missing"}],
                        },
                    }
                if action == "search":
                    items = await _search_items(client, base, api_key, query, library)
                else:
                    items = await _recent_items(client, base, api_key, library)
                if not items:
                    label = query or (f"recent {library}" if library else "recent items")
                    return {
                        "summary": f"I couldn't find {label} on {server_name}.",
                        "telemetry": {
                            "title": server_name,
                            "subtitle": f"Jellyfin {action}",
                            "status": "idle",
                            "metrics": [{"label": "Results", "value": "0"}],
                        },
                        "data": {"server_name": server_name, "query": query, "library": library, "results": []},
                    }
                titles = ", ".join(
                    f"{x['title']} ({x['type']}{', ' + str(x['year']) if x.get('year') else ''})"
                    for x in items[:4]
                )
                if action == "search":
                    summary = f"On {server_name} I found {titles}."
                else:
                    summary = f"Recently added to {server_name}: {titles}."
                top = items[0]
                return {
                    "summary": summary,
                    "telemetry": {
                        "title": server_name,
                        "subtitle": f"Jellyfin {'Search' if action == 'search' else 'Recent'}",
                        "status": "ok",
                        "metrics": [
                            {"label": "Results", "value": str(len(items))},
                            {"label": "Top Result", "value": str(top.get("title") or "")[:24]},
                            {"label": "Type", "value": str(top.get("type") or "")},
                        ],
                    },
                    "data": {
                        "server_name": server_name,
                        "query": query,
                        "library": library,
                        "results": items,
                    },
                }

            if action == "play":
                if not query:
                    return {
                        "summary": "What would you like me to play on Jellyfin?",
                        "telemetry": {
                            "title": server_name,
                            "subtitle": "Jellyfin play",
                            "status": "warn",
                            "metrics": [{"label": "Query", "value": "Missing"}],
                        },
                    }
                if not api_key:
                    return {
                        "summary": "Jellyfin playback control needs an API key.",
                        "telemetry": {
                            "title": server_name,
                            "subtitle": base,
                            "status": "warn",
                            "metrics": [{"label": "Config", "value": "Missing JELLYFIN_API_KEY"}],
                        },
                    }
                results = await _search_items(client, base, api_key, query, library)
                if not results:
                    return {
                        "summary": f"I couldn't find {query} on {server_name}.",
                        "telemetry": {
                            "title": server_name,
                            "subtitle": "Jellyfin play",
                            "status": "idle",
                            "metrics": [{"label": "Query", "value": query[:24]}],
                        },
                    }
                chosen = results[0]
                sessions = await _sessions(client, base, api_key)
                ok, target = await _play_item(client, base, api_key, str(chosen["id"]), sessions)
                if not ok and target is None:
                    # No other Jellyfin client is open, so it plays here (a phone asking for a film got a refusal).
                    return await music.play_item_on_display(client, base, api_key, str(chosen["id"]))
                if not ok:
                    return {
                        "summary": f"I found {chosen['title']}, but Jellyfin wouldn't start it.",
                        "telemetry": {
                            "title": server_name,
                            "subtitle": "Jellyfin play",
                            "status": "warn",
                            "metrics": [{"label": "Found", "value": chosen["title"][:24]}],
                        },
                        "data": {"item": chosen, "results": results, "played": False},
                    }
                device = str((target or {}).get("DeviceName") or "Jellyfin")
                return {
                    "summary": f"Playing {chosen['title']} on {device}.",
                    "telemetry": {
                        "title": server_name,
                        "subtitle": f"Playing on {device}",
                        "status": "ok",
                        "metrics": [
                            {"label": "Now Playing", "value": chosen["title"][:24]},
                            {"label": "Type", "value": chosen["type"]},
                        ],
                    },
                    "data": {"item": chosen, "results": results, "played": True, "session": target},
                }

            # status (default)
            active_title = "Idle"
            session_count = 0
            sessions = await _sessions(client, base, api_key)
            if sessions:
                session_count = len(sessions)
                playing = next((s for s in sessions if s.get("NowPlayingItem")), None)
                if playing:
                    item = playing["NowPlayingItem"]
                    active_title = str(item.get("Name") or "Playing")

            summary = f"{server_name} version {version} is online"
            if api_key:
                summary += f" with {session_count} active sessions" + (
                    f", currently playing {active_title}." if active_title != "Idle" else "."
                )
            else:
                summary += "."

            return {
                "summary": summary,
                "telemetry": {
                    "title": server_name,
                    "subtitle": f"v{version}",
                    "status": "ok",
                    "metrics": [
                        {"label": "Status", "value": "Online"},
                        {"label": "Now Playing", "value": active_title},
                        {"label": "Sessions", "value": str(session_count) if api_key else "Public check"},
                    ],
                },
                "data": {"server_name": server_name, "version": version, "now_playing": active_title},
            }
    except httpx.HTTPError as exc:
        return {
            "summary": "I can't reach Jellyfin right now. It isn't answering.",
            "telemetry": {
                "title": "Jellyfin",
                "subtitle": base,
                "status": "offline",
                "metrics": [{"label": "Status", "value": "Offline"}, {"label": "Error", "value": str(exc)[:80]}],
            },
        }

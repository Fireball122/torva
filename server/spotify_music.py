"""The music tool's Spotify branch: turns voice/card requests into Spotify Connect calls and music cards."""
from __future__ import annotations

import re
from typing import Any

from server import spotify
from server.spotify import CLIENT, SpotifyError, card_from_state, track_info

_PROVIDER_RE = re.compile(r"\b(?:on|in|from|with|using|through|via|using)\s+(?:my\s+|the\s+)?(spotify|jelly\s?fin)\b", re.I)
_TRANSPORT = {"pause", "unpause", "toggle", "next", "previous"}  # "stop" is handled with them: Spotify only pauses
_KIND_HINTS = (
    ("playlist", re.compile(r"\bplaylist\b", re.I)),
    ("album", re.compile(r"\balbum\b", re.I)),
    ("artist", re.compile(r"\b(?:artist|band|some\s+\w+(?:\s+\w+)?\s+songs?)\b", re.I)),
)
# Only the leading verb and a leading or trailing kind word are filler. A title can contain one ("Love Song",
# "Music" by Madonna), and stripping it anywhere sent Spotify a different search.
_VERB_RE = re.compile(r"^(?:play|put on|queue(?: up)?)\b", re.I)
_KIND_LEAD_RE = re.compile(r"^(?:(?:the|an?|some)\s+)?(?:songs?|tracks?|album|playlist|artist|band|music)\b(?:\s+(?:called|named))?", re.I)
_KIND_TAIL_RE = re.compile(r"(?<!\s)\s+(?:album|playlist|band)$", re.I)  # not "song": "Love Song" is a title
_BY_ARTIST_RE = re.compile(r"^(.*?)(?<!\s)\s+by\s+(?:the\s+)?(?:artist\s+|band\s+)?(.+)$", re.I)


def detect_provider(query: str) -> tuple[str, str]:
    """("spotify"|"jellyfin"|"", query without the provider phrase) for "play X on Spotify"."""
    match = _PROVIDER_RE.search(query or "")
    if not match:
        return "", query
    name = "spotify" if match.group(1).lower() == "spotify" else "jellyfin"
    cleaned = (query[: match.start()] + query[match.end():]).strip(" ,.")
    return name, cleaned


def _error_card(message: str) -> dict[str, Any]:
    card = card_from_state(None)
    card.update({"online": False, "title": "Spotify unavailable", "error": message})
    return card


def _hint_and_term(query: str) -> tuple[str, str]:
    kind = ""
    for name, rx in _KIND_HINTS:
        if rx.search(query):
            kind = name
            break
    term = " ".join(query.split())
    term = re.sub(r"\bplease\b", " ", term, flags=re.I)
    term = _VERB_RE.sub("", " ".join(term.split())).strip()
    term = _KIND_TAIL_RE.sub("", _KIND_LEAD_RE.sub("", term).strip()).strip()
    # "songs by Laufey" leaves "by Laufey"; Spotify searches match "title artist" better than the word "by".
    m = re.match(r"^by\s+(.+)$", term, re.I)
    if m:
        term = m.group(1)
    else:
        m = _BY_ARTIST_RE.match(term)
        if m and m.group(1):
            term = f"{m.group(1)} {m.group(2)}"
    return kind, term or query.strip()


def _pick(results: dict[str, list[dict[str, Any]]], kind: str) -> tuple[str, str, str]:
    """(uri, kind, spoken label) of the best match, honouring an explicit "album"/"playlist"/"artist" hint."""
    order = {"album": ("albums", "tracks", "artists", "playlists"), "playlist": ("playlists", "tracks", "albums", "artists"),
             "artist": ("artists", "tracks", "albums", "playlists")}.get(kind, ("tracks", "albums", "artists", "playlists"))
    for key in order:
        items = results.get(key) or []
        if items:
            item = items[0]
            label = item.get("name") or "that"
            if key == "tracks":
                info = track_info(item)
                label = f"{info['title']} by {info['artist']}" if info["artist"] else info["title"]
            elif key == "albums":
                artist = ", ".join(a.get("name", "") for a in item.get("artists") or [])
                label = f"{label} by {artist}" if artist else label
            return str(item.get("uri") or ""), key, label
    return "", "", ""


def _result_rows(results: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in (results.get("tracks") or [])[:3]:
        info = track_info(item)
        rows.append({"id": info["id"], "uri": info["uri"], "title": info["title"], "artist": info["artist"], "type": "Track"})
    for item in (results.get("albums") or [])[:2]:
        rows.append({"id": item.get("id"), "uri": item.get("uri"), "title": item.get("name") or "Album",
                     "artist": ", ".join(a.get("name", "") for a in item.get("artists") or []), "type": "Album"})
    return rows


async def run(action: str, query: str, args: dict[str, Any], prefer_phone: bool = False) -> dict[str, Any]:
    if not spotify.configured():
        message = "Spotify isn't set up yet. Run the Spotify sign-in on the server, then ask again."
        return {"summary": message, "card": _error_card(message)}
    try:
        if action in {"now_playing", "status", "lyrics"}:
            state = await CLIENT.state()
            card = card_from_state(state, await CLIENT.queue() if state else [])
            if action == "lyrics":
                card["show_lyrics"] = True
            if not card["playing"]:
                return {"summary": "Nothing is playing on Spotify right now.", "card": card, "data": card}
            verb = "paused" if card["paused"] else "playing"
            return {"summary": f"{card['title']} by {card['artist']} is {verb} on Spotify.", "card": card, "data": card}

        if action == "search":
            if not query:
                return {"summary": "What should I search Spotify for?"}
            results = await CLIENT.search(query)
            card = card_from_state(await CLIENT.state())
            card["search_results"] = _result_rows(results)
            card["search_query"] = query
            titles = ", ".join(r["title"] for r in card["search_results"][:4])
            return {"summary": f"On Spotify I found {titles}." if titles else f"I couldn't find {query} on Spotify.",
                    "card": card, "data": card}

        if action == "play":
            uri = str(args.get("uri") or "")
            label = ""
            if not uri:
                kind, term = _hint_and_term(query)
                if not query.strip():
                    if await CLIENT.transport("unpause"):
                        return {"summary": "Resuming Spotify.", "card": card_from_state(await CLIENT.state())}
                    return {"summary": "What should I play on Spotify?"}
                uri, found_kind, label = _pick(await CLIENT.search(term, limit=3), kind)
                if not uri:
                    return {"summary": f"I couldn't find {term} on Spotify."}
                uri_is_track = found_kind == "tracks"
            else:
                uri_is_track = uri.startswith("spotify:track:")
            device = await CLIENT.play(uri=uri if uri_is_track else "", context_uri="" if uri_is_track else uri,
                                       prefer_phone=prefer_phone)
            where = f" on {device}" if device else ""
            spoken = f"Playing {label}{where}." if label else f"Playing that on Spotify{where}."
            # Spotify takes a moment to report the new track, so the card shows the one we just asked for.
            card = card_from_state(await CLIENT.state())
            return {"summary": spoken, "card": card, "data": card}

        if action == "restart":
            state = await CLIENT.state()
            if not (state or {}).get("item"):
                return {"summary": "Nothing is playing on Spotify. Tell me which song to play."}
            await CLIENT.seek(0)
            if not state.get("is_playing"):
                await CLIENT.transport("unpause")
            return {"summary": "Starting it over.", "card": card_from_state(await CLIENT.state()),
                    "data": {"provider": "spotify"}}

        if action in _TRANSPORT or action == "stop":
            state = await CLIENT.state() if action == "toggle" else None
            real = ("pause" if (state or {}).get("is_playing") else "unpause") if action == "toggle" else (
                "pause" if action == "stop" else action
            )
            if not await CLIENT.transport(real):
                return {"summary": "Spotify didn't accept that."}
            spoken = {"pause": "Paused Spotify." if action != "stop" else "Stopped Spotify.", "unpause": "Resuming Spotify.",
                      "next": "Skipping ahead.", "previous": "Going back."}[real]
            return {"summary": spoken, "card": card_from_state(await CLIENT.state()), "data": {"provider": "spotify"}}
    except SpotifyError as exc:
        return {"summary": str(exc), "card": _error_card(str(exc))}
    return {"summary": "I can't do that with Spotify."}

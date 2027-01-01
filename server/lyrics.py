"""Song lyrics for the music card: Jellyfin's own lyrics first, then LRCLIB, cached on disk.

Result shape (also what /api/music/lyrics returns):
  {"found": bool, "source": str, "synced": [{"t": seconds, "text": str}], "plain": str, "instrumental": bool}
`synced` is empty when the source only had plain text.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

logger = logging.getLogger("torva.lyrics")

LRCLIB_URL = "https://lrclib.net"
_USER_AGENT = "TorvaSmartDisplay/2.0 (homelab)"
_LRC_LINE = re.compile(r"^((?:\[\d{1,3}:\d{2}(?:[.:]\d{1,3})?\])+)(.*)$")
_LRC_STAMP = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")
_NOT_FOUND: dict[str, Any] = {"found": False, "source": "", "synced": [], "plain": "", "instrumental": False}

# In-memory layer in front of the disk cache; a track's lyrics do not change while the server runs.
_memory: dict[str, dict[str, Any]] = {}
_MEMORY_MAX = 64


def parse_lrc(text: str) -> list[dict[str, Any]]:
    """Parse LRC text into time-ordered lines. Lines with several stamps repeat; metadata tags are skipped."""
    lines: list[dict[str, Any]] = []
    for raw in (text or "").splitlines():
        match = _LRC_LINE.match(raw.strip())
        if not match:
            continue
        body = match.group(2).strip()
        for stamp in _LRC_STAMP.finditer(match.group(1)):
            frac = stamp.group(3) or "0"
            seconds = int(stamp.group(1)) * 60 + int(stamp.group(2)) + int(frac) / (10 ** len(frac))
            lines.append({"t": round(seconds, 2), "text": body})
    lines.sort(key=lambda line: line["t"])
    return lines


def _clean_title(title: str) -> str:
    """Drop "(feat. X)", "[Remastered]" and similar so the lookup matches LRCLIB's titles."""
    return re.sub(
        r"\s*[\(\[][^\)\]]{0,80}\b(?:feat|ft|remaster(?:ed)?|live|version|edit|mono|stereo)\b[^\)\]]{0,80}[\)\]]", "", title, flags=re.I
    ).strip()


def cache_key(title: str, artist: str, album: str, duration: float) -> str:
    raw = "|".join([title.lower().strip(), artist.lower().strip(), album.lower().strip(), str(int(round(duration)))])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]


async def _from_jellyfin(client: httpx.AsyncClient, base: str, headers: dict[str, str], item_id: str) -> dict[str, Any] | None:
    if not item_id or not base:
        return None
    try:
        # item_id comes from the request query: "../.." must not walk to another Jellyfin endpoint with our API key.
        resp = await client.get(f"{base}/Audio/{quote(str(item_id), safe='')}/Lyrics", headers=headers)
    except httpx.HTTPError:
        return None
    if resp.status_code != 200:
        return None
    try:
        body = resp.json()
    except ValueError:
        return None
    rows = [r for r in ((body.get("Lyrics") if isinstance(body, dict) else None) or []) if isinstance(r, dict)]
    synced = []
    for row in rows:
        try:
            if row.get("Start") is not None:
                synced.append({"t": round(float(row["Start"]) / 10_000_000, 2), "text": str(row.get("Text") or "")})
        except (TypeError, ValueError):
            continue
    plain = "\n".join(str(row.get("Text") or "") for row in rows).strip()
    if not synced and not plain:
        return None
    return {"found": True, "source": "Jellyfin", "synced": synced, "plain": plain, "instrumental": False}


async def _from_lrclib(client: httpx.AsyncClient, base: str, title: str, artist: str, album: str, duration: float) -> dict[str, Any] | None:
    params = {"track_name": _clean_title(title), "artist_name": artist}
    if album:
        params["album_name"] = album
    if duration > 0:
        params["duration"] = str(int(round(duration)))
    record: dict[str, Any] | None = None
    try:
        resp = await client.get(f"{base}/api/get", params=params)
        if resp.status_code == 200:
            record = resp.json()
        elif resp.status_code == 404:
            # Exact match failed (album or duration differ between releases): take the best search hit.
            found = await client.get(f"{base}/api/search", params={"track_name": params["track_name"], "artist_name": artist})
            hits = found.json() if found.status_code == 200 else []
            hits = [h for h in hits if isinstance(h, dict)] if isinstance(hits, list) else []
            if hits:
                record = next((h for h in hits if h.get("syncedLyrics")), hits[0])
    except (httpx.HTTPError, ValueError) as exc:
        logger.info("LRCLIB lookup failed: %r", exc)
        return None
    if not isinstance(record, dict):
        return None
    if record.get("instrumental"):
        return {"found": True, "source": "LRCLIB", "synced": [], "plain": "", "instrumental": True}
    synced = parse_lrc(str(record.get("syncedLyrics") or ""))
    plain = str(record.get("plainLyrics") or "").strip()
    if not synced and not plain:
        return None
    return {"found": True, "source": "LRCLIB", "synced": synced, "plain": plain, "instrumental": False}


def _disk_path(cache_dir: Path | None, key: str) -> Path | None:
    return cache_dir / f"{key}.json" if cache_dir is not None else None


async def get_lyrics(
    title: str,
    artist: str = "",
    album: str = "",
    duration: float = 0.0,
    *,
    item_id: str = "",
    jellyfin_base: str = "",
    jellyfin_headers: dict[str, str] | None = None,
    lrclib_url: str = LRCLIB_URL,
    cache_dir: Path | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Lyrics for one track. Hits are cached; misses are not, so a retry can succeed once the network is back."""
    title = title.strip()
    if not title:
        return dict(_NOT_FOUND)
    key = cache_key(title, artist, album, duration)
    if key in _memory:
        return _memory[key]
    disk = _disk_path(cache_dir, key)
    if disk is not None and disk.is_file():
        try:
            cached = json.loads(disk.read_text(encoding="utf-8"))
            _remember(key, cached)
            return cached
        except (OSError, ValueError):
            pass

    own = client is None
    http = client or httpx.AsyncClient(timeout=6.0, headers={"User-Agent": _USER_AGENT})
    try:
        result = await _from_jellyfin(http, jellyfin_base, jellyfin_headers or {}, item_id)
        if result is None and artist:
            result = await _from_lrclib(http, lrclib_url.rstrip("/"), title, artist, album, duration)
    finally:
        if own:
            await http.aclose()

    if result is None:
        return dict(_NOT_FOUND)  # not remembered: the network may have been down
    _remember(key, result)
    if disk is not None:
        try:
            disk.parent.mkdir(parents=True, exist_ok=True)
            disk.write_text(json.dumps(result), encoding="utf-8")
        except OSError as exc:
            logger.warning("could not cache lyrics: %s", exc)
    return result


def _remember(key: str, value: dict[str, Any]) -> None:
    if len(_memory) >= _MEMORY_MAX:
        _memory.pop(next(iter(_memory)))
    _memory[key] = value

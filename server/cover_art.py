"""Cover art for songs whose files carry none, from Apple's public search. Hits are cached on disk."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from server.jellyfin_media import clean_track_name, normalize

logger = logging.getLogger("torva.cover_art")

SEARCH_URL = "https://itunes.apple.com/search"
_IMAGE_HOST = ".mzstatic.com"
_MAX_BYTES = 2_000_000


def _same(a: str, b: str) -> bool:
    x, y = normalize(a), normalize(b)
    return bool(x and y) and (x == y or f" {x} " in f" {y} " or f" {y} " in f" {x} ")


def pick_cover(results: list[dict[str, Any]], title: str, artist: str) -> str | None:
    """The artwork URL of the first result that is this song by this artist. A wrong cover is worse than none."""
    for row in results:
        url = str(row.get("artworkUrl100") or "")
        parsed = urlparse(url)
        trusted = parsed.scheme == "https" and (parsed.hostname or "").endswith(_IMAGE_HOST)
        if trusted and _same(str(row.get("trackName") or ""), title) and _same(str(row.get("artistName") or ""), artist):
            return url.replace("100x100bb", "600x600bb")
    return None


async def find_cover(client: httpx.AsyncClient, item: dict[str, Any], cache_dir: Path | None) -> bytes | None:
    """JPEG bytes for a Jellyfin audio item, or None when it is not a song or nothing matches."""
    if item.get("Type") != "Audio":
        return None
    disk = cache_dir / f"{item['Id']}.jpg" if cache_dir else None
    if disk is not None and disk.is_file():
        return disk.read_bytes()
    title, artist = clean_track_name(str(item.get("Name") or ""), item.get("Artists") or [])
    artist = artist or str(item.get("AlbumArtist") or "")
    if not title or not artist:
        return None
    found = await client.get(SEARCH_URL, params={"term": f"{artist} {title}", "entity": "song", "limit": 5})
    if found.status_code != 200:
        logger.warning("cover search answered %s", found.status_code)
        return None
    url = pick_cover(found.json().get("results") or [], title, artist)
    if url is None:
        return None
    image = await client.get(url)
    if image.status_code != 200 or not image.content or len(image.content) > _MAX_BYTES:
        return None
    if disk is not None:
        try:
            disk.parent.mkdir(parents=True, exist_ok=True)
            disk.write_bytes(image.content)
        except OSError as exc:
            logger.warning("could not cache cover: %s", exc)
    return image.content

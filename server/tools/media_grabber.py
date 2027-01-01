"""Download YouTube audio as tagged MP3 into Jellyfin, index it, and append to a playlist."""

from __future__ import annotations

import asyncio
import logging
import re
import shlex
import shutil
import socket
import time
from pathlib import Path
from typing import Any

import httpx

from server import jellyfin_media
from server.config import Settings, load_runtime_config

logger = logging.getLogger("torva.media_grabber")

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "media_grabber",
        "description": (
            "Search YouTube and download a song as a tagged MP3 into the local Jellyfin music library, "
            "refresh Jellyfin, wait for the track to index, and append it to a playlist (default Torva Downloads). "
            "A song already in the library is returned without downloading. "
            "Returns item_id, title, artist, playlist_id, and cache_url for alarm media. If the internet is down "
            "it returns offline=true while local Jellyfin playback and alarms continue working."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Song title and artist to search/download, e.g. Come Together Imagine Dragons."},
                "playlist_name": {"type": "string", "description": "Optional Jellyfin playlist name (default Torva Downloads)."},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
}

_DOWNLOAD_DIR = Path("/tmp/torva_dl")
_NET_CACHE: tuple[float, bool] = (0.0, False)
_NET_TTL = 15.0


def _cfg(settings: Settings) -> dict[str, Any]:
    cfg = load_runtime_config().get("tools", {}).get("media_grabber", {}) or {}
    music_cfg = load_runtime_config().get("tools", {}).get("music", {}) or {}
    return {
        "jellyfin_url": str(settings.jellyfin_url or music_cfg.get("jellyfin_url") or "").rstrip("/"),
        "jellyfin_api_key": str(settings.jellyfin_api_key or music_cfg.get("api_key") or ""),
        "library_id": str(cfg.get("library_id") or ""),
        "user_id": str(cfg.get("user_id") or ""),
        "playlist_name": str(cfg.get("default_playlist") or "Torva Downloads"),
        "ssh_target": str(cfg.get("ssh_target") or ""),
        "jellyfin_music_dir": str(cfg.get("jellyfin_music_dir") or ""),
        "local_music_dir": str(cfg.get("local_music_dir") or ""),
        "ffmpeg_location": str(cfg.get("ffmpeg_location") or ""),
        "index_poll_seconds": float(cfg.get("index_poll_seconds", 1.0) or 1.0),
        "index_timeout_seconds": float(cfg.get("index_timeout_seconds", 20.0) or 20.0),
    }


def _jellyfin_headers(api_key: str) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if api_key:
        headers["X-Emby-Token"] = api_key
        headers["Authorization"] = (
            f'MediaBrowser Token="{api_key}", Client="Torva", Device="Torva", '
            'DeviceId="torva", Version="3.0"'
        )
    return headers


def _ffmpeg_path(preferred: str = "") -> str:
    if preferred and Path(preferred).exists():
        return preferred
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).exists():
            return exe
    except Exception:
        pass
    return ""


def _sanitize_name(name: str, fallback: str = "track") -> str:
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", str(name or ""))
    clean = re.sub(r"\s+", " ", clean).strip(" .")
    return (clean[:120] or fallback).strip()


def _check_internet_sync(timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection(("www.youtube.com", 443), timeout=timeout):
            return True
    except OSError:
        return False


async def check_internet(force: bool = False) -> bool:
    """Fast cached internet reachability probe (used as offline guard)."""
    global _NET_CACHE
    now = time.time()
    ts, val = _NET_CACHE
    if not force and now - ts < _NET_TTL:
        return val
    try:
        val = await asyncio.wait_for(asyncio.to_thread(_check_internet_sync), timeout=2.0)
    except Exception:
        val = False
    _NET_CACHE = (now, bool(val))
    return bool(val)


def _download_sync(query: str, ffmpeg_location: str) -> dict[str, Any]:
    import yt_dlp

    _DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    opts: dict[str, Any] = {
        "format": "bestaudio/best",
        "outtmpl": str(_DOWNLOAD_DIR / "%(title)s.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "default_search": "ytsearch1",
        "writethumbnail": True,
        # tv_embedded exposes downloadable audio-only streams without YouTube web 403s.
        "extractor_args": {"youtube": {"player_client": ["tv_embedded"]}},
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "0"},
            {"key": "FFmpegMetadata", "add_metadata": True},
            {"key": "EmbedThumbnail"},
        ],
        "cachedir": False,
    }
    if ffmpeg_location:
        opts["ffmpeg_location"] = ffmpeg_location
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch1:{query}", download=True)
        if not isinstance(info, dict):
            raise RuntimeError("yt-dlp returned no result")
        if info.get("entries"):
            entries = [e for e in info["entries"] if isinstance(e, dict)]
            if not entries:
                raise RuntimeError("YouTube search returned no tracks")
            info = entries[0]
        title = str(info.get("title") or query).strip()
        artist = str(
            info.get("artist")
            or info.get("creator")
            or info.get("album_artist")
            or info.get("uploader")
            or "Unknown Artist"
        ).strip()
        prepared_raw = ydl.prepare_filename(info)
        candidate = Path(prepared_raw).with_suffix(".mp3")
        if not candidate.exists():
            matches = sorted(_DOWNLOAD_DIR.glob("*.mp3"), key=lambda p: p.stat().st_mtime, reverse=True)
            if not matches:
                raise RuntimeError("Downloaded MP3 was not found")
            candidate = matches[0]
        target_name = f"{_sanitize_name(artist, 'Artist')} - {_sanitize_name(title, 'Track')}.mp3"
        target = _DOWNLOAD_DIR / target_name
        if candidate.resolve() != target.resolve():
            try:
                candidate.replace(target)
            except Exception:
                shutil.copy2(candidate, target)
        # Remove yt-dlp thumbnail leftovers; thumbnail is embedded in the MP3.
        for leftover in _DOWNLOAD_DIR.glob(Path(prepared_raw).stem + ".*"):
            if leftover.suffix.lower() not in {".mp3"}:
                try:
                    leftover.unlink()
                except OSError:
                    pass
        return {
            "path": str(target),
            "filename": target.name,
            "title": title,
            "artist": artist,
        }


async def _download_track(query: str, cfg: dict[str, Any]) -> dict[str, Any]:
    """Download with short retries; YouTube media URLs occasionally return transient 403s."""
    ffmpeg_location = _ffmpeg_path(cfg.get("ffmpeg_location", ""))
    last_err: Exception | None = None
    attempts = int(cfg.get("download_attempts", 3) or 3)
    for attempt in range(max(1, attempts)):
        try:
            return await asyncio.to_thread(_download_sync, query, ffmpeg_location)
        except Exception as exc:
            last_err = exc
            logger.warning("media_grabber download attempt %d/%d failed: %r", attempt + 1, attempts, exc)
            if attempt + 1 < attempts:
                await asyncio.sleep(0.8 * (attempt + 1))
    assert last_err is not None
    raise last_err


async def _transfer_to_jellyfin(local_path: Path, filename: str, cfg: dict[str, Any]) -> str:
    """Copy the MP3 to Jellyfin's music folder via local mount or SSH."""

    local_dir = cfg.get("local_music_dir") or ""
    if local_dir:
        dest_dir = Path(local_dir)
        if dest_dir.is_dir():
            dest = dest_dir / filename
            await asyncio.to_thread(shutil.copy2, local_path, dest)
            return str(dest)
    remote_dir, ssh_target = cfg.get("jellyfin_music_dir") or "", cfg.get("ssh_target") or ""
    if not remote_dir or not ssh_target:
        raise RuntimeError("there is no music folder to save songs in yet. Set MUSIC_DOWNLOAD_DIR in Torva's settings file")
    remote_path = f"{remote_dir.rstrip('/')}/{filename}"
    data = await asyncio.to_thread(local_path.read_bytes)
    cmd = f"mkdir -p {shlex.quote(remote_dir)} && cat > {shlex.quote(remote_path)}"
    proc = await asyncio.create_subprocess_exec(
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=8",
        ssh_target,
        cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate(data)
    if proc.returncode != 0:
        raise RuntimeError(f"Could not copy the song to Jellyfin's machine: {stderr.decode('utf-8', errors='replace')[:180]}")
    return remote_path


async def resolve_jellyfin_track(query: str, settings: Settings) -> dict[str, Any] | None:
    """Resolve the best matching Jellyfin Audio item for a query, the same way "play ..." does."""
    cfg = _cfg(settings)
    base = cfg["jellyfin_url"]
    key = cfg["jellyfin_api_key"]
    if not key or not query:
        return None
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            # Jellyfin's own search only matches titles, so "from the start laufey" finds nothing there.
            queue, _label = await jellyfin_media.resolve(client, base, _jellyfin_headers(key), query, music_only=True)
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Jellyfin track resolve failed: %r", exc)
        return None
    item = next((i for i in queue if i.get("Type") == "Audio"), None)
    if item is None:
        return None
    title, artist = jellyfin_media.clean_track_name(str(item.get("Name") or query), item.get("Artists") or [])
    return {
        "item_id": item.get("Id"),
        "title": title,
        "artist": artist or item.get("AlbumArtist") or "",
        "album": item.get("Album") or "",
    }


async def _resolve_library_and_user(client: httpx.AsyncClient, base: str, key: str, cfg: dict[str, Any]) -> tuple[str, str]:
    library_id = cfg.get("library_id") or ""
    user_id = cfg.get("user_id") or ""
    headers = _jellyfin_headers(key)
    if not library_id:
        resp = await client.get(f"{base}/Library/VirtualFolders", headers=headers)
        if resp.status_code == 200:
            for folder in resp.json() or []:
                if str(folder.get("CollectionType") or "").lower() == "music":
                    library_id = str(folder.get("ItemId") or "")
                    break
    if not user_id:
        resp = await client.get(f"{base}/Users", headers=headers)
        if resp.status_code == 200:
            users = resp.json() or []
            if users:
                user_id = str(users[0].get("Id") or "")
    return library_id, user_id


async def _search_audio(
    client: httpx.AsyncClient, base: str, key: str, user_id: str, title: str
) -> list[dict[str, Any]]:
    resp = await client.get(
        f"{base}/Users/{user_id}/Items",
        headers=_jellyfin_headers(key),
        params={
            "SearchTerm": title,
            "IncludeItemTypes": "Audio",
            "Recursive": "true",
            "Limit": 20,
            "Fields": "Path,Artists,Album",
        },
    )
    if resp.status_code != 200:
        return []
    return (resp.json() or {}).get("Items") or []


async def _append_playlist(
    client: httpx.AsyncClient,
    base: str,
    key: str,
    user_id: str,
    playlist_name: str,
    item_id: str,
) -> tuple[str | None, str | None, str | None]:
    headers = _jellyfin_headers(key)
    try:
        resp = await client.get(
            f"{base}/Items",
            headers=headers,
            params={
                "userId": user_id,
                "Recursive": "true",
                "IncludeItemTypes": "Playlist",
                "Limit": 200,
            },
        )
        playlist_id = None
        if resp.status_code == 200:
            for item in (resp.json() or {}).get("Items") or []:
                if str(item.get("Name") or "").strip().lower() == playlist_name.strip().lower():
                    playlist_id = str(item.get("Id") or "")
                    break
        if not playlist_id:
            create = await client.post(
                f"{base}/Playlists",
                headers={**headers, "Content-Type": "application/json"},
                json={"Name": playlist_name, "Ids": [item_id], "UserId": user_id},
            )
            if create.status_code >= 300:
                return None, None, f"Jellyfin playlist create failed ({create.status_code})"
            try:
                playlist_id = str((create.json() or {}).get("Id") or "")
            except Exception:
                playlist_id = ""
            if not playlist_id:
                # Fall back to a lookup after creation.
                again = await client.get(
                    f"{base}/Items",
                    headers=headers,
                    params={"userId": user_id, "Recursive": "true", "IncludeItemTypes": "Playlist", "Limit": 200},
                )
                if again.status_code == 200:
                    for item in (again.json() or {}).get("Items") or []:
                        if str(item.get("Name") or "").strip().lower() == playlist_name.strip().lower():
                            playlist_id = str(item.get("Id") or "")
                            break
            return playlist_id or None, playlist_name, None if playlist_id else "playlist id unavailable"
        append = await client.post(
            f"{base}/Playlists/{playlist_id}/Items",
            headers=headers,
            params={"Ids": item_id, "userId": user_id},
        )
        if append.status_code >= 300:
            return playlist_id, playlist_name, f"Jellyfin playlist append failed ({append.status_code})"
        return playlist_id, playlist_name, None
    except Exception as exc:
        return None, playlist_name, str(exc)


def _same_song(query: str, title: str, artist: str) -> bool:
    """Whether `query` asks for exactly this track: its whole title, plus nothing but its artist."""
    asked = set(jellyfin_media.normalize(query).split()) - {"by", "the", "song"}
    name = set(jellyfin_media.normalize(title).split()) - {"the"}
    return bool(name) and name <= asked and asked - name <= set(jellyfin_media.normalize(artist).split())


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Execute media grabber: library check, offline guard, download, transfer, refresh, index, playlist."""
    query = str(args.get("query") or "").strip()
    if not query:
        return {"ok": False, "error": "What song should I download?", "summary": "What song should I download?"}
    cfg = _cfg(settings)
    owned = None if args.get("playlist_name") else await resolve_jellyfin_track(query, settings)
    if owned and owned.get("item_id") and _same_song(query, owned["title"], owned["artist"]):
        item_id = str(owned["item_id"])
        data = {"item_id": item_id, "title": owned["title"], "artist": owned["artist"],
                "cache_url": f"/api/music/cache/{item_id}"}
        summary = f"{owned['title']} by {owned['artist']} is already in your library."
        return {"ok": True, **data, "summary": summary, "data": data}
    if not await check_internet():
        error = (
            "Internet is currently unavailable for downloading new tracks, "
            "but local Jellyfin library playback still works."
        )
        return {
            "ok": False,
            "offline": True,
            "error": error,
            "summary": error,
            "data": {"offline": True, "error": error, "query": query},
        }

    try:
        dl = await _download_track(query, cfg)
    except Exception as exc:
        logger.warning("media_grabber download failed: %r", exc)
        msg = f"I could not download that track: {exc}"
        return {"ok": False, "error": msg, "summary": msg, "data": {"query": query, "error": str(exc)}}

    try:
        await _transfer_to_jellyfin(Path(dl["path"]), dl["filename"], cfg)
    except Exception as exc:
        logger.warning("media_grabber transfer failed: %r", exc)
        msg = f"I downloaded the track but could not copy it to Jellyfin: {exc}"
        return {
            "ok": False,
            "error": msg,
            "summary": msg,
            "title": dl.get("title"),
            "artist": dl.get("artist"),
            "data": {"query": query, "error": str(exc)},
        }

    base = cfg["jellyfin_url"]
    key = cfg["jellyfin_api_key"]
    if not key:
        msg = "The track was copied, but Jellyfin API key is not configured to refresh and index it."
        return {"ok": False, "error": msg, "summary": msg, "title": dl.get("title"), "artist": dl.get("artist")}

    playlist_name = str(args.get("playlist_name") or cfg["playlist_name"] or "Torva Downloads").strip() or "Torva Downloads"
    title = str(dl.get("title") or query)
    artist = str(dl.get("artist") or "Unknown Artist")
    item_id: str | None = None
    playlist_id: str | None = None
    playlist_error: str | None = None
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            library_id, user_id = await _resolve_library_and_user(client, base, key, cfg)
            before = await _search_audio(client, base, key, user_id, title) if user_id else []
            before_ids = {str(i.get("Id")) for i in before if i.get("Id")}
            if library_id:
                refresh = await client.post(
                    f"{base}/Items/{library_id}/Refresh",
                    headers=_jellyfin_headers(key),
                    params={"Recursive": "true"},
                )
                logger.info("Jellyfin refresh status: %s", refresh.status_code)
            deadline = time.monotonic() + max(0.5, cfg["index_timeout_seconds"])
            poll = max(0.05, cfg["index_poll_seconds"])
            want = title.strip().lower()
            while time.monotonic() < deadline:
                if user_id:
                    items = await _search_audio(client, base, key, user_id, title)
                    new_items = [i for i in items if str(i.get("Id")) not in before_ids]
                    exact = [i for i in items if str(i.get("Name") or "").strip().lower() == want]
                    pick = (new_items or exact or [None])[0]
                    if pick and pick.get("Id"):
                        item_id = str(pick["Id"])
                        break
                await asyncio.sleep(poll)
            if item_id and user_id:
                playlist_id, playlist_name, playlist_error = await _append_playlist(
                    client, base, key, user_id, playlist_name, item_id
                )
    except Exception as exc:
        msg = f"The track was copied, but Jellyfin indexing failed: {exc}"
        logger.warning("media_grabber Jellyfin error: %r", exc)
        return {
            "ok": False,
            "error": msg,
            "summary": msg,
            "title": title,
            "artist": artist,
            "data": {"query": query, "error": str(exc)},
        }

    if not item_id:
        msg = f"I copied {title}, but Jellyfin did not index it within {int(cfg['index_timeout_seconds'])} seconds."
        return {
            "ok": False,
            "error": msg,
            "summary": msg,
            "title": title,
            "artist": artist,
            "data": {"query": query, "indexed": False},
        }

    cache_url = f"/api/music/cache/{item_id}"
    summary = f"Downloaded {title} by {artist} to Jellyfin"
    if playlist_id or playlist_name:
        summary += f" and added it to {playlist_name}"
    summary += "."
    result: dict[str, Any] = {
        "ok": True,
        "item_id": item_id,
        "title": title,
        "artist": artist,
        "playlist_name": playlist_name,
        "playlist_id": playlist_id,
        "cache_url": cache_url,
        "summary": summary,
        "data": {
            "item_id": item_id,
            "title": title,
            "artist": artist,
            "playlist_name": playlist_name,
            "playlist_id": playlist_id,
            "cache_url": cache_url,
        },
    }
    if playlist_error:
        result["playlist_error"] = playlist_error
    return result

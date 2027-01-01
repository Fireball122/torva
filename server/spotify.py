"""Spotify as an optional music provider (Jellyfin stays the default).

Spotify cannot be streamed into the display's WebView, so this is a remote control for Spotify Connect: Torva
searches, starts, pauses and skips on a Spotify device (your phone, a speaker, the desktop app) and shows what is
playing on the music card. Playback control needs Spotify Premium.

Setup, once:  1. create an app at developer.spotify.com and register the redirect URI http://127.0.0.1:8888/callback
              2. put its client id in .env as SPOTIFY_CLIENT_ID
              3. run `python -m server.spotify auth` and follow the prompts
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from server.config import config_data_dir, load_runtime_config

logger = logging.getLogger("torva.spotify")

API = "https://api.spotify.com/v1"
ACCOUNTS = "https://accounts.spotify.com"
REDIRECT_URI = "http://127.0.0.1:8888/callback"
SCOPES = "user-read-playback-state user-modify-playback-state user-read-currently-playing"


class SpotifyError(RuntimeError):
    """Raised with a sentence that is safe to speak."""


def _spotify_cfg() -> dict[str, Any]:
    return dict((load_runtime_config().get("tools", {}).get("music", {}) or {}).get("spotify") or {})


def token_path() -> Path:
    return config_data_dir() / "spotify.json"


def client_id() -> str:
    return str(os.environ.get("SPOTIFY_CLIENT_ID") or _spotify_cfg().get("client_id") or "").strip()


def configured() -> bool:
    """True when a client id is set and the one-time sign-in has produced a refresh token."""
    if not client_id():
        return False
    try:
        return bool(json.loads(token_path().read_text(encoding="utf-8")).get("refresh_token"))
    except (OSError, ValueError):
        return False


def _best_image(images: list[dict[str, Any]] | None) -> str:
    """Smallest image that is at least 200 px, else the largest one."""
    usable = [i for i in (images or []) if i.get("url")]
    if not usable:
        return ""
    big_enough = [i for i in usable if int(i.get("width") or 0) >= 200]
    pick = min(big_enough, key=lambda i: int(i.get("width") or 0)) if big_enough else max(usable, key=lambda i: int(i.get("width") or 0))
    return str(pick["url"])


def track_info(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id") or "",
        "uri": item.get("uri") or "",
        "title": item.get("name") or "Unknown",
        "artist": ", ".join(a.get("name", "") for a in item.get("artists") or []),
        "album": (item.get("album") or {}).get("name") or "",
        "duration": float(item.get("duration_ms") or 0) / 1000.0,
        "art_url": _best_image((item.get("album") or {}).get("images")),
    }


def card_from_state(state: dict[str, Any] | None, queue: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """A `music` card for Spotify's playback state (None or empty state means nothing is playing)."""
    now = time.time()
    item = (state or {}).get("item") or {}
    if not item:
        return {
            "type": "music", "provider": "spotify", "source": "Spotify", "online": True, "playing": False,
            "paused": False, "title": "Nothing playing", "artist": "Spotify", "album": "", "progress": 0.0,
            "position_seconds": 0, "duration_seconds": 0, "art_url": "", "queue": [], "updated": now,
        }
    info = track_info(item)
    duration = info["duration"]
    position = float((state or {}).get("progress_ms") or 0) / 1000.0
    device = ((state or {}).get("device") or {}).get("name") or ""
    return {
        "type": "music",
        "provider": "spotify",
        "source": "Spotify",
        "online": True,
        "playing": True,
        "paused": not bool((state or {}).get("is_playing")),
        "title": info["title"],
        "artist": info["artist"],
        "album": info["album"],
        "item_id": info["id"],
        "uri": info["uri"],
        "device": f"Spotify · {device}" if device else "Spotify",
        "progress": round(position / duration, 3) if duration > 0 else 0.0,
        "position_seconds": round(position, 1),
        "duration_seconds": round(duration, 1),
        "art_url": info["art_url"],
        "queue": [{"id": q.get("id"), "uri": q.get("uri"), "title": q.get("name") or "Unknown",
                   "artist": ", ".join(a.get("name", "") for a in q.get("artists") or [])} for q in (queue or [])[:8]],
        "updated": now,
    }


class SpotifyClient:
    """Thin async client over the Web API. One instance is shared; the access token is refreshed on demand."""

    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client
        self._access = ""
        self._expires = 0.0

    # -- plumbing -------------------------------------------------------------------------------
    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=8.0)
        return self._client

    async def _token(self) -> str:
        if self._access and time.time() < self._expires - 30:
            return self._access
        try:
            refresh = str(json.loads(token_path().read_text(encoding="utf-8")).get("refresh_token") or "")
        except (OSError, ValueError):
            refresh = ""
        if not refresh or not client_id():
            raise SpotifyError("Spotify isn't set up yet. Run the Spotify sign-in on the server first.")
        resp = await self._http().post(
            f"{ACCOUNTS}/api/token",
            data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id()},
        )
        if resp.status_code != 200:
            raise SpotifyError("Spotify rejected the saved sign-in. Run the Spotify sign-in again.")
        body = resp.json()
        self._access = str(body["access_token"])
        self._expires = time.time() + float(body.get("expires_in") or 3600)
        if body.get("refresh_token") and body["refresh_token"] != refresh:
            _save_tokens({"refresh_token": body["refresh_token"]})
        return self._access

    async def _call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {await self._token()}"}
        try:
            resp = await self._http().request(method, f"{API}{path}", headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            raise SpotifyError("I couldn't reach Spotify.") from exc
        if resp.status_code == 429:
            raise SpotifyError("Spotify is rate limiting me, try again in a moment.")
        if resp.status_code == 403 and "PREMIUM" in resp.text.upper():
            raise SpotifyError("Spotify only lets me control playback on a Premium account.")
        return resp

    # -- reads ----------------------------------------------------------------------------------
    async def state(self) -> dict[str, Any] | None:
        resp = await self._call("GET", "/me/player")
        if resp.status_code == 204 or not resp.content:
            return None
        if resp.status_code != 200:
            raise SpotifyError("Spotify wouldn't tell me what's playing.")
        return resp.json()

    async def queue(self) -> list[dict[str, Any]]:
        resp = await self._call("GET", "/me/player/queue")
        return (resp.json().get("queue") or []) if resp.status_code == 200 else []

    async def devices(self) -> list[dict[str, Any]]:
        resp = await self._call("GET", "/me/player/devices")
        return (resp.json().get("devices") or []) if resp.status_code == 200 else []

    async def search(self, query: str, kinds: str = "track,album,artist,playlist", limit: int = 6) -> dict[str, list[dict[str, Any]]]:
        resp = await self._call("GET", "/search", params={"q": query, "type": kinds, "limit": limit})
        if resp.status_code != 200:
            return {}
        body = resp.json()
        return {k: [i for i in (body.get(k) or {}).get("items") or [] if i] for k in ("tracks", "albums", "artists", "playlists")}

    # -- control --------------------------------------------------------------------------------
    async def pick_device(self, prefer_phone: bool) -> dict[str, Any] | None:
        """The device to start playback on: the active one, else a configured/preferred one, else any."""
        devices = await self.devices()
        if not devices:
            return None
        wanted = str(_spotify_cfg().get("device") or "").lower()
        phone = [d for d in devices if str(d.get("type", "")).lower() == "smartphone"]
        named = [d for d in devices if wanted and wanted in str(d.get("name", "")).lower()]
        active = [d for d in devices if d.get("is_active")]
        order = (phone + named + active) if prefer_phone else (named + active + phone)
        return (order or devices)[0]

    async def transport(self, action: str) -> bool:
        path, method = {
            "pause": ("/me/player/pause", "PUT"),
            "unpause": ("/me/player/play", "PUT"),
            "next": ("/me/player/next", "POST"),
            "previous": ("/me/player/previous", "POST"),
        }[action]
        resp = await self._call(method, path)
        if resp.status_code == 404:
            raise SpotifyError("Spotify has no active device. Open Spotify on your phone first.")
        return resp.status_code < 300

    async def seek(self, position_ms: int) -> bool:
        resp = await self._call("PUT", "/me/player/seek", params={"position_ms": max(0, int(position_ms))})
        if resp.status_code == 404:
            raise SpotifyError("Spotify has no active device. Open Spotify on your phone first.")
        return resp.status_code < 300

    async def play(self, *, uri: str = "", context_uri: str = "", prefer_phone: bool = False) -> str:
        """Start a track (`uri`) or an album/artist/playlist (`context_uri`). Returns the device name used."""
        body: dict[str, Any] = {"uris": [uri]} if uri else {"context_uri": context_uri}
        device = await self.pick_device(prefer_phone)
        if device is None:
            raise SpotifyError("I can't see a Spotify device. Open Spotify on your phone or speaker and try again.")
        params = {"device_id": device["id"]} if device.get("id") else None
        resp = await self._call("PUT", "/me/player/play", params=params, json=body)
        if resp.status_code >= 300:
            raise SpotifyError("Spotify wouldn't start that.")
        return str(device.get("name") or "")

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


CLIENT = SpotifyClient()


def _save_tokens(values: dict[str, Any]) -> None:
    path = token_path()
    try:
        current = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        current = {}
    current.update(values)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(current), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


# -- one-time sign-in (PKCE, so no client secret is needed) ------------------------------------------
def make_pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


def authorize_url(cid: str, challenge: str, state: str) -> str:
    query = urlencode({
        "client_id": cid, "response_type": "code", "redirect_uri": REDIRECT_URI, "scope": SCOPES,
        "code_challenge_method": "S256", "code_challenge": challenge, "state": state,
    })
    return f"{ACCOUNTS}/authorize?{query}"


def code_from_redirect(url: str, expected_state: str) -> str:
    query = parse_qs(urlparse(url.strip()).query)
    if query.get("state", [""])[0] != expected_state:
        raise SpotifyError("That redirect URL is from a different sign-in attempt.")
    if "error" in query:
        raise SpotifyError(f"Spotify said: {query['error'][0]}")
    code = query.get("code", [""])[0]
    if not code:
        raise SpotifyError("No code in that URL.")
    return code


def exchange_code(cid: str, code: str, verifier: str) -> dict[str, Any]:
    resp = httpx.post(
        f"{ACCOUNTS}/api/token",
        data={"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT_URI,
              "client_id": cid, "code_verifier": verifier},
        timeout=10.0,
    )
    if resp.status_code != 200:
        raise SpotifyError(f"Spotify refused the code ({resp.status_code}): {resp.text[:200]}")
    return resp.json()


def _auth_cli() -> int:
    cid = client_id()
    if not cid:
        print("Set SPOTIFY_CLIENT_ID in .env first.")
        return 2
    verifier, challenge = make_pkce()
    state = secrets.token_urlsafe(12)
    print(f"1. In the Spotify dashboard, add this redirect URI to your app: {REDIRECT_URI}")
    print("2. Open this link, approve, and the browser will land on a page that fails to load. That is expected:")
    print(f"\n{authorize_url(cid, challenge, state)}\n")
    pasted = input("3. Paste the full address from the browser bar here: ")
    try:
        tokens = exchange_code(cid, code_from_redirect(pasted, state), verifier)
    except SpotifyError as exc:
        print(exc)
        return 1
    _save_tokens({"refresh_token": tokens["refresh_token"]})
    print(f"Saved to {token_path()}. Spotify is ready.")
    return 0


if __name__ == "__main__":
    sys.exit(_auth_cli() if sys.argv[1:] == ["auth"] else print(__doc__) or 0)

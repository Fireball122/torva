"""UI cache-busting hash covers every runtime asset; music art falls back instead of 404."""

from __future__ import annotations

import re

import httpx
import pytest
from fastapi.testclient import TestClient

import server.main as main_mod
from server.config import PROJECT_ROOT


def _index_assets() -> set[str]:
    html = (PROJECT_ROOT / "ui-src" / "index.html").read_text(encoding="utf-8")
    scripts = re.findall(r'<script[^>]+src="([^"?#]+)"', html)
    sheets = re.findall(r'<link[^>]+rel="stylesheet"[^>]+href="([^"?#]+)"', html)
    return {"index.html", *scripts, *sheets}


def test_hash_files_cover_every_asset_index_html_loads() -> None:
    missing = _index_assets() - set(main_mod.UI_HASH_FILES)
    assert not missing, f"served by index.html but not in UI_HASH_FILES: {sorted(missing)}"


@pytest.mark.parametrize("name", list(main_mod.UI_HASH_FILES))
def test_ui_hash_changes_when_any_runtime_asset_changes(
    name: str, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for fname in main_mod.UI_HASH_FILES:
        (tmp_path / fname).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / fname).write_text(f"// {fname}\n", encoding="utf-8")
    monkeypatch.setattr(main_mod, "STATIC_DIR", tmp_path)
    before = main_mod.compute_ui_hash()
    with (tmp_path / name).open("a", encoding="utf-8") as fh:
        fh.write("// changed\n")
    assert main_mod.compute_ui_hash() != before


def test_ui_hash_matches_built_static_dir() -> None:
    """The built static dir must contain every hashed file (build script copies them all)."""
    static = main_mod.STATIC_DIR
    if not static.exists():
        pytest.skip("static dir not built")
    assert [n for n in main_mod.UI_HASH_FILES if not (static / n).exists()] == []


def _client_with_jellyfin(monkeypatch: pytest.MonkeyPatch, handler) -> TestClient:
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(main_mod.httpx, "AsyncClient", factory)
    return TestClient(main_mod.create_app(preload_stt=False))


def test_art_falls_back_to_album_image(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/Items/track1/Images/Primary":
            return httpx.Response(404)
        if path == "/Items":
            return httpx.Response(200, json={"Items": [{"Id": "track1", "AlbumId": "album1"}]})
        if path == "/Items/album1/Images/Primary":
            return httpx.Response(200, content=b"ALBUMJPG", headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    with _client_with_jellyfin(monkeypatch, handler) as client:
        resp = client.get("/api/music/art/track1")
    assert resp.status_code == 200 and resp.content == b"ALBUMJPG"


def test_art_returns_204_when_no_artwork_anywhere(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/Items":
            return httpx.Response(200, json={"Items": [{"Id": "t", "AlbumId": "a", "ParentId": "p"}]})
        return httpx.Response(404)

    with _client_with_jellyfin(monkeypatch, handler) as client:
        resp = client.get("/api/music/art/t")
    assert resp.status_code == 204 and resp.content == b""


@pytest.mark.parametrize("found_artist,status", [("Laufey", 200), ("Some Cover Band", 204)])
def test_a_song_without_art_uses_a_matching_public_cover(monkeypatch: pytest.MonkeyPatch, found_artist: str, status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "itunes.apple.com":
            assert request.url.params["term"] == "Laufey From The Start"
            return httpx.Response(200, json={"results": [
                {"trackName": "From The Start", "artistName": found_artist, "artworkUrl100": "https://is1.mzstatic.com/x/100x100bb.jpg"}
            ]})
        if request.url.host == "is1.mzstatic.com":
            assert request.url.path == "/x/600x600bb.jpg"
            return httpx.Response(200, content=b"COVER")
        if request.url.path == "/Items":
            return httpx.Response(200, json={"Items": [
                {"Id": "t", "Type": "Audio", "Name": "Laufey - From The Start (Official Audio)", "Artists": []}
            ]})
        return httpx.Response(404)

    with _client_with_jellyfin(monkeypatch, handler) as client:
        resp = client.get("/api/music/art/t")
    assert resp.status_code == status and resp.content == (b"COVER" if status == 200 else b"")


def test_art_returns_204_when_jellyfin_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    with _client_with_jellyfin(monkeypatch, handler) as client:
        assert client.get("/api/music/art/t").status_code == 204


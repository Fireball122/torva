"""Ambient nature slideshow: local wallpaper seeding plus optional Immich album bridge."""

from __future__ import annotations

import json
import logging
import os
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger("torva.slideshow")

DEFAULT_NATURE_DIR = Path("data/wallpapers/nature")

SEED_IMAGES: list[tuple[str, str, str]] = [
    (
        "01-alpine-lake-dawn.jpg",
        "https://images.unsplash.com/photo-1506905925346-21bda4d32df4?auto=format&fit=crop&w=1280&h=720&q=80&fm=jpg",
        "Alpine Lake at Dawn",
    ),
    (
        "02-misty-forest.jpg",
        "https://images.unsplash.com/photo-1441974231531-c6227db76b6e?auto=format&fit=crop&w=1280&h=720&q=80&fm=jpg",
        "Misty Forest Light",
    ),
    (
        "03-mountain-ridge.jpg",
        "https://images.unsplash.com/photo-1464822759023-fed622ff2c3b?auto=format&fit=crop&w=1280&h=720&q=80&fm=jpg",
        "Mountain Ridge",
    ),
    (
        "04-desert-canyon.jpg",
        "https://images.unsplash.com/photo-1509316785289-025f5b846b35?auto=format&fit=crop&w=1280&h=720&q=80&fm=jpg",
        "Desert Canyon",
    ),
    (
        "05-foggy-peaks.jpg",
        "https://images.unsplash.com/photo-1470071459604-3b5ec3a7fe05?auto=format&fit=crop&w=1280&h=720&q=80&fm=jpg",
        "Foggy Peaks",
    ),
    (
        "06-mountain-lake.jpg",
        "https://images.unsplash.com/photo-1439853949127-fa647821eba0?auto=format&fit=crop&w=1280&h=720&q=80&fm=jpg",
        "Mountain Lake",
    ),
    (
        "07-canyon-walls.jpg",
        "https://images.unsplash.com/photo-1469474968028-56623f02e42e?auto=format&fit=crop&w=1280&h=720&q=80&fm=jpg",
        "Canyon Walls",
    ),
    (
        "08-waterfall.jpg",
        "https://images.unsplash.com/photo-1432405972618-c60b0225b8f9?auto=format&fit=crop&w=1280&h=720&q=80&fm=jpg",
        "Hidden Waterfall",
    ),
    (
        "09-desert-dunes.jpg",
        "https://images.unsplash.com/photo-1500534314209-a25ddb2bd429?auto=format&fit=crop&w=1280&h=720&q=80&fm=jpg",
        "Desert Dunes",
    ),
    (
        "10-night-stars.jpg",
        "https://images.unsplash.com/photo-1472214103451-9374bd1c798e?auto=format&fit=crop&w=1280&h=720&q=80&fm=jpg",
        "Starry Hills",
    ),
]

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}


def nature_dir_for(cfg: dict[str, Any] | None = None) -> Path:
    """Resolve the configured nature wallpaper directory."""
    raw = str(((cfg or {}).get("slideshow") or {}).get("nature_dir") or DEFAULT_NATURE_DIR)
    p = Path(raw)
    if not p.is_absolute():
        p = Path(__file__).resolve().parent.parent / p
    return p


def _caption_from_name(name: str) -> str:
    stem = Path(name).stem
    if "_" in stem and "-" in stem and stem.split("_")[0].isdigit():
        stem = stem.split("_", 1)[1]
    if "-" in stem and stem.split("-")[0].isdigit():
        stem = stem.split("-", 1)[1]
    words = stem.replace("_", " ").replace("-", " ").split()
    return " ".join(w.capitalize() for w in words) or "Nature"


def _load_manifest(directory: Path) -> dict[str, str]:
    path = directory / "captions.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}
    except Exception:
        logger.debug("Could not read slideshow captions manifest", exc_info=True)
    return {}


def _write_manifest(directory: Path) -> None:
    manifest = _load_manifest(directory)
    changed = False
    for filename, _url, caption in SEED_IMAGES:
        if (directory / filename).exists() and manifest.get(filename) != caption:
            manifest[filename] = caption
            changed = True
    for path in _list_image_files(directory):
        if path.name not in manifest:
            manifest[path.name] = _caption_from_name(path.name)
            changed = True
    if changed:
        try:
            (directory / "captions.json").write_text(
                json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8"
            )
        except OSError as exc:
            logger.warning("Could not write slideshow manifest: %s", exc)


def _list_image_files(directory: Path) -> list[Path]:
    if not directory.exists():
        return []
    return sorted(
        p
        for p in directory.iterdir()
        if p.is_file()
        and p.suffix.lower() in IMAGE_SUFFIXES
        and p.name.lower() != "captions.json"
    )


def _download_image(url: str, dest: Path, timeout: float = 9.0) -> bool:
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "TorvaSmartDisplay/2.0 (homelab slideshow seed)",
                "Accept": "image/jpeg,image/png,image/webp,*/*",
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - curated https seeds
            data = resp.read(8 * 1024 * 1024)
        if len(data) < 4096:
            return False
        is_jpg = data[:2] == b"\xff\xd8"
        is_png = data[:8] == b"\x89PNG\r\n\x1a\n"
        is_webp = data[:4] == b"RIFF" and data[8:12] == b"WEBP"
        if not (is_jpg or is_png or is_webp):
            return False
        dest.write_bytes(data)
        return True
    except Exception as exc:
        logger.info("Slideshow seed download failed for %s: %r", dest.name, exc)
        return False


def _gradient_rgb(top: tuple[int, int, int], bottom: tuple[int, int, int], y: int, h: int) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, y / max(1, h - 1)))
    return tuple(int(top[i] * (1 - t) + bottom[i] * t) for i in range(3))  # type: ignore[return-value]


def _generate_procedural(directory: Path, count: int, existing: set[str]) -> int:
    """Offline fallback: render calm layered landscape JPEGs using Pillow."""
    try:
        from PIL import Image, ImageDraw, ImageFilter  # type: ignore
    except Exception as exc:
        logger.warning("Pillow is unavailable for procedural wallpaper fallback: %s", exc)
        return 0

    themes = [
        ("11-procedural-alpine.jpg", "Alpine Dawn"),
        ("12-procedural-forest.jpg", "Misty Forest"),
        ("13-procedural-canyon.jpg", "Desert Canyon"),
        ("14-procedural-stars.jpg", "Night Stars"),
        ("15-procedural-lake.jpg", "Still Lake"),
        ("16-procedural-dunes.jpg", "Desert Dunes"),
    ]
    width, height = 1280, 720
    made = 0
    for idx, (filename, caption) in enumerate(themes):
        if made >= count:
            break
        if filename in existing:
            continue
        top, bottom, ridge, water = [
            ((18, 36, 66), (244, 166, 112), (33, 48, 74), (96, 132, 164)),
            ((98, 128, 118), (198, 214, 192), (28, 58, 46), (63, 94, 78)),
            ((126, 72, 52), (236, 172, 108), (93, 46, 35), (154, 88, 56)),
            ((3, 7, 22), (18, 32, 62), (8, 13, 28), (10, 18, 38)),
            ((56, 104, 152), (214, 170, 154), (40, 62, 88), (79, 126, 168)),
            ((206, 156, 92), (248, 214, 154), (146, 100, 58), (198, 150, 88)),
        ][idx % 6]
        img = Image.new("RGB", (width, height))
        draw = ImageDraw.Draw(img)
        for y in range(height):
            draw.line([(0, y), (width, y)], fill=_gradient_rgb(top, bottom, y, height))
        # Horizon glow
        hz = int(height * (0.55 if idx != 3 else 0.42))
        for i in range(90):
            a = (1 - i / 90) * 0.35
            color = tuple(int(top[c] * (1 - a) + 255 * a) for c in range(3))
            draw.line([(0, hz - 45 + i), (width, hz - 45 + i)], fill=color)
        # Stars for night scene
        if idx % 6 == 3:
            import random

            rng = random.Random(7)
            for _ in range(280):
                sx = rng.randrange(0, width)
                sy = rng.randrange(0, int(height * 0.62))
                r = rng.choice([1, 1, 1, 2])
                draw.ellipse((sx, sy, sx + r, sy + r), fill=(230, 238, 255))
        # Distant mountains
        far = []
        for x in range(0, width + 80, 80):
            import math

            y = hz - 80 - int(math.sin(x / 190 + idx) * 55) - int(math.sin(x / 73 + idx * 2) * 24)
            far.append((x, y))
        draw.polygon([(0, height), (0, hz)] + far + [(width, hz), (width, height)], fill=ridge)
        # Water band and reflection
        water_top = int(height * (0.66 if idx != 3 else 0.58))
        draw.rectangle((0, water_top, width, height), fill=water)
        for i in range(12):
            yy = water_top + 10 + i * 10
            shade = tuple(max(0, water[c] - 8 + (i % 3) * 5) for c in range(3))
            draw.line([(0, yy), (width, yy)], fill=shade)
        # Foreground silhouette
        fg = [(0, height), (0, int(height * 0.82))]
        for x in range(0, width + 60, 60):
            import math

            fg.append((x, int(height * 0.82) + int(math.sin(x / 120 + idx * 1.7) * 20)))
        fg += [(width, height)]
        draw.polygon(fg, fill=tuple(max(0, ridge[c] - 12) for c in range(3)))
        img = img.filter(ImageFilter.GaussianBlur(radius=0.4))
        dest = directory / filename
        img.save(dest, "JPEG", quality=88, optimize=True)
        made += 1
    return made


def ensure_nature_wallpapers(cfg: dict[str, Any] | None = None) -> list[Path]:
    """Ensure the nature wallpaper directory exists and seed it when empty."""
    directory = nature_dir_for(cfg)
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("Could not create slideshow directory %s: %s", directory, exc)
        return []
    existing = _list_image_files(directory)
    if existing:
        _write_manifest(directory)
        return existing

    downloaded = 0
    for filename, url, _caption in SEED_IMAGES:
        if _download_image(url, directory / filename):
            downloaded += 1
    existing_names = {p.name for p in _list_image_files(directory)}
    if downloaded < 8:
        _generate_procedural(directory, 8 - downloaded, existing_names)
    _write_manifest(directory)
    files = _list_image_files(directory)
    logger.info("Seeded nature slideshow directory %s with %d images", directory, len(files))
    return files


def list_nature_images(cfg: dict[str, Any] | None = None) -> list[dict[str, str]]:
    directory = nature_dir_for(cfg)
    manifest = _load_manifest(directory)
    items: list[dict[str, str]] = []
    for path in _list_image_files(directory):
        caption = manifest.get(path.name) or _caption_from_name(path.name)
        items.append(
            {
                "url": f"/wallpapers/nature/{urllib.parse.quote(path.name)}",
                "caption": caption,
            }
        )
    return items


def immich_root(url: str) -> str:
    base = str(url or "").strip().rstrip("/")
    if base.endswith("/api"):
        base = base[:-4]
    return base.rstrip("/")


def immich_api_base(url: str) -> str:
    root = immich_root(url)
    return f"{root}/api" if root else ""


def _extract_assets(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    assets = payload.get("assets")
    if isinstance(assets, dict):
        items = assets.get("items") or []
    elif isinstance(assets, list):
        items = assets
    else:
        items = payload.get("items") or []
    return [a for a in items if isinstance(a, dict)]


async def fetch_immich_assets(
    url: str,
    api_key: str,
    album: str = "Nature",
    limit: int = 60,
) -> list[dict[str, str]]:
    """Fetch image asset thumbnails from an Immich album."""
    if not api_key or not url:
        return []
    api = immich_api_base(url)
    headers = {"x-api-key": api_key, "Accept": "application/json"}
    album_id: str | None = None
    try:
        async with httpx.AsyncClient(timeout=7.0) as client:
            resp = await client.get(f"{api}/albums", headers=headers)
            if resp.status_code == 200:
                payload = resp.json()
                albums = payload if isinstance(payload, list) else (payload.get("albums") or [])
                target = str(album or "").strip().lower()
                for item in albums:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("albumName") or item.get("name") or "").strip()
                    if target and name.lower() == target:
                        album_id = str(item.get("id") or "") or None
                        break
                if album_id is None and albums and not target:
                    first = albums[0]
                    if isinstance(first, dict):
                        album_id = str(first.get("id") or "") or None
            search_body: dict[str, Any] = {"type": "IMAGE", "size": limit, "page": 1}
            if album_id:
                search_body["albumIds"] = [album_id]
            resp = await client.post(
                f"{api}/search/metadata",
                headers={**headers, "Content-Type": "application/json"},
                json=search_body,
            )
            if resp.status_code != 200:
                logger.warning("Immich search failed: HTTP %s", resp.status_code)
                return []
            assets = _extract_assets(resp.json())
            out: list[dict[str, str]] = []
            for asset in assets:
                aid = str(asset.get("id") or "")
                if not aid:
                    continue
                filename = str(asset.get("originalFileName") or asset.get("originalPath") or "").split("/")[-1]
                caption = Path(filename).stem.replace("_", " ").replace("-", " ").strip()
                out.append(
                    {
                        "url": f"/api/immich/asset/{aid}",
                        "caption": caption.title() if caption else str(album or "Immich"),
                    }
                )
            return out
    except Exception as exc:
        logger.warning("Immich slideshow lookup failed: %r", exc)
        return []


def _interleave(primary: list[dict[str, str]], secondary: list[dict[str, str]]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    i = 0
    j = 0
    while i < len(primary) or j < len(secondary):
        if i < len(primary):
            out.append(primary[i])
            i += 1
        if j < len(secondary):
            out.append(secondary[j])
            j += 1
    return out


async def build_slideshow_payload(
    cfg: dict[str, Any] | None = None,
    source_override: str | None = None,
) -> dict[str, Any]:
    """Build the /api/slideshow/images response for the configured source."""
    cfg = cfg or {}
    ss = cfg.get("slideshow") or {}
    source = str(source_override or ss.get("source") or "nature").strip().lower()
    if source not in {"nature", "immich", "mixed"}:
        source = "nature"
    try:
        interval_ms = int(float(ss.get("interval_seconds") or 20) * 1000)
    except (TypeError, ValueError):
        interval_ms = 20000
    interval_ms = max(3000, interval_ms)

    local = list_nature_images(cfg)
    images: list[dict[str, str]] = list(local)

    if source in {"immich", "mixed"}:
        api_key = str(
            ss.get("immich_api_key")
            or ((cfg.get("tools") or {}).get("immich") or {}).get("api_key")
            or os.environ.get("IMMICH_API_KEY")
            or ""
        ).strip()
        immich_url = str(
            ss.get("immich_url")
            or os.environ.get("IMMICH_URL")
            or ""
        ).strip()
        album = str(ss.get("immich_album") or "Nature")
        remote = await fetch_immich_assets(immich_url, api_key, album) if api_key else []
        if source == "immich":
            images = remote or local
        else:
            images = _interleave(remote, local) if remote else local

    return {
        "images": images,
        "interval_ms": interval_ms,
        "source": source,
    }

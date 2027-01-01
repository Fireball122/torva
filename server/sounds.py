"""Sleep sounds, made here instead of streamed: no account, no adverts, and nothing that ends at 3 AM.

Each sound is one minute of audio whose end runs into its beginning, served as a WAV file ten hours long that repeats it.
The display plays that like any other track, so pause, volume and the sleep timer work unchanged and there is no gap.
"""
from __future__ import annotations

import re
import struct
import time
from collections.abc import AsyncIterator, Callable
from functools import lru_cache
from typing import Any

import numpy as np

RATE = 24_000
LOOP_SECONDS = 60
SAMPLES = RATE * LOOP_SECONDS
HEADER_BYTES = 44
TOTAL_BYTES = HEADER_BYTES + RATE * 2 * 3600 * 10
_CHUNK = 64 * 1024

SOUNDS: dict[str, str] = {
    "rain": "Rain", "storm": "Thunder", "ocean": "Ocean", "stream": "Stream", "wind": "Wind",
    "fire": "Fireplace", "fan": "Fan", "white": "White noise", "pink": "Pink noise", "brown": "Brown noise",
}
_WORDS = {
    "rain": r"rain|raining|rainfall|rainy", "storm": r"thunder ?storms?|thunder|storms?|lightning", "ocean": r"ocean|sea|waves?|beach|surf",
    "stream": r"streams?|creek|river|brook|water|waterfall", "wind": r"wind|windy", "fire": r"fire ?place|fire|camp ?fire|crackling",
    "fan": r"fan", "white": r"white noise|static", "pink": r"pink noise", "brown": r"brown noise|noise",
}


def find(spoken: str) -> str | None:
    """The sound a few words name ("the sound of heavy rain"), else None. Storms come before the rain in them."""
    text = str(spoken or "").lower()
    for key in ("storm", "white", "pink", *(k for k in _WORDS if k not in {"storm", "white", "pink"})):
        if key == text or re.search(rf"\b(?:{_WORDS[key]})\b", text):
            return key
    return None


# --------------------------------------------------------------------------------------------- making the sounds
Curve = Callable[[np.ndarray], np.ndarray]


def _noise(rng: np.random.Generator, curve: Curve) -> np.ndarray:
    """Noise with the given loudness per frequency. Built from whole cycles of the loop, so it repeats without a seam."""
    freqs = np.fft.rfftfreq(SAMPLES, 1 / RATE)
    shape = np.zeros_like(freqs)
    shape[1:] = curve(freqs[1:])
    out = np.fft.irfft(shape * np.exp(2j * np.pi * rng.random(len(freqs))), SAMPLES)
    return out / np.sqrt(np.mean(out**2))


def _band(low: float, high: float, tilt: float = 0.0) -> Curve:
    """Frequencies from low to high with soft edges, falling by `tilt` powers of the frequency."""
    return lambda f: f**-tilt / np.sqrt((1 + (low / f) ** 4) * (1 + (f / high) ** 4))


def _swell(rng: np.random.Generator, slowest: float) -> np.ndarray:
    """A loudness between 0 and 1 that wanders, changing over about `slowest` seconds."""
    wave = _noise(rng, lambda f: (f < 1 / slowest).astype(float))
    return np.clip(0.5 + wave / 4, 0, 1)


def _add(track: np.ndarray, at: int, piece: np.ndarray) -> None:
    """Mix a short piece in; what runs past the end lands at the beginning."""
    at %= SAMPLES
    head = min(len(piece), SAMPLES - at)
    track[at : at + head] += piece[:head]
    track[: len(piece) - head] += piece[head:]


def _drops(rng: np.random.Generator, count: int, low: float, high: float, length: float) -> np.ndarray:
    """Many tiny knocks at random moments: rain on leaves, or a crackling log."""
    track = np.zeros(SAMPLES)
    for at in rng.integers(0, SAMPLES, count):
        n = int(RATE * length * rng.uniform(0.5, 1.5))
        t = np.arange(n) / RATE
        _add(track, int(at), rng.lognormal(0, 0.7) * np.exp(-t * 5 / (n / RATE)) * np.sin(2 * np.pi * rng.uniform(low, high) * t))
    return track


def _rain(rng: np.random.Generator) -> np.ndarray:
    return _noise(rng, _band(350, 7500, 0.35)) * (0.85 + 0.15 * _swell(rng, 8)) + 0.22 * _drops(rng, 5000, 1400, 5200, 0.006)


def _storm(rng: np.random.Generator) -> np.ndarray:
    track = _rain(rng)
    rumble = _noise(rng, _band(30, 130, 0.5))
    t = np.arange(RATE * 9) / RATE
    roll = (1 - np.exp(-t * 4)) * np.exp(-t / 2.6)
    for at, loud in ((6, 2.6), (27, 1.7), (43, 2.2)):
        start = at * RATE
        _add(track, start, loud * roll * np.take(rumble, range(start, start + len(t)), mode="wrap"))
    return track


def _ocean(rng: np.random.Generator) -> np.ndarray:
    swell = np.zeros(SAMPLES)
    t = np.arange(RATE * 11) / RATE
    wave = np.where(t < 4, (t / 4) ** 2, np.exp(-(t - 4) / 2.2))
    for i in range(6):
        _add(swell, int((i * 10 + rng.uniform(-1.2, 1.2)) * RATE), rng.uniform(0.7, 1.0) * wave)
    return _noise(rng, _band(45, 350, 0.6)) * (0.35 + 0.5 * swell) + _noise(rng, _band(450, 5500, 0.5)) * (0.08 + swell**1.6)


def _stream(rng: np.random.Generator) -> np.ndarray:
    track = 0.8 * _noise(rng, _band(350, 4200, 0.5))
    for at in rng.integers(0, SAMPLES, 2600):  # bubbles: short notes that rise
        n = int(RATE * rng.uniform(0.015, 0.05))
        t = np.arange(n) / n
        start = rng.uniform(380, 1300)
        _add(track, int(at), 0.5 * rng.lognormal(0, 0.5) * np.sin(np.pi * t) * np.sin(2 * np.pi * start * (t + 0.25 * t * t) * n / RATE))
    return track


def _wind(rng: np.random.Generator) -> np.ndarray:
    return _noise(rng, _band(70, 600, 0.6)) * (0.3 + _swell(rng, 6)) + 0.45 * _noise(rng, _band(500, 1100)) * _swell(rng, 4) ** 2


def _fire(rng: np.random.Generator) -> np.ndarray:
    bed = _noise(rng, _band(45, 420, 0.7)) * (0.6 + 0.5 * _swell(rng, 2))
    return bed + 7 * _drops(rng, 420, 900, 4200, 0.007) * _swell(rng, 1.5) + 2.5 * _drops(rng, 1500, 1500, 5000, 0.003)


def _fan(rng: np.random.Generator) -> np.ndarray:
    t = np.arange(SAMPLES) / RATE
    hum = sum(level * np.sin(2 * np.pi * freq * t) for freq, level in ((118, 0.16), (236, 0.07), (354, 0.03)))
    return _noise(rng, _band(60, 1700, 0.7)) + hum


_MAKERS: dict[str, Callable[[np.random.Generator], np.ndarray]] = {
    "rain": _rain, "storm": _storm, "ocean": _ocean, "stream": _stream, "wind": _wind, "fire": _fire, "fan": _fan,
    "white": lambda rng: _noise(rng, _band(20, 10_000)),
    "pink": lambda rng: _noise(rng, _band(25, 10_000, 0.5)),
    "brown": lambda rng: _noise(rng, _band(35, 9_000, 1.0)),
}


@lru_cache(maxsize=3)
def loop_pcm(name: str) -> bytes:
    """One minute of 16-bit mono audio that repeats without a seam. Takes about a second to make the first time."""
    track = _MAKERS[name](np.random.default_rng(sorted(_MAKERS).index(name) + 7))
    track = track / np.sqrt(np.mean(track**2)) * 0.12  # every sound equally loud
    return (np.tanh(track) * 32_000).astype("<i2").tobytes()


# ---------------------------------------------------------------------------------------------- serving and playing
def _header() -> bytes:
    data = TOTAL_BYTES - HEADER_BYTES
    return b"RIFF" + struct.pack("<I", data + 36) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, RATE, RATE * 2, 2, 16) + b"data" + struct.pack("<I", data)


def parse_range(header: str | None) -> tuple[int, int] | None:
    """First and last byte asked for; None when the request makes no sense for this file. No header means all of it."""
    if not header:
        return 0, TOTAL_BYTES - 1
    m = re.fullmatch(r"bytes=(\d{0,15})-(\d{0,15})", header.strip())
    if m is None or not (m.group(1) or m.group(2)):
        return None
    if not m.group(1):
        return max(0, TOTAL_BYTES - int(m.group(2))), TOTAL_BYTES - 1
    first, last = int(m.group(1)), min(int(m.group(2) or TOTAL_BYTES - 1), TOTAL_BYTES - 1)
    return (first, last) if first <= last else None


async def stream(pcm: bytes, first: int, last: int) -> AsyncIterator[bytes]:
    at = first
    if at < HEADER_BYTES:
        piece = _header()[at : last + 1]
        at += len(piece)
        yield piece
    while at <= last:
        offset = (at - HEADER_BYTES) % len(pcm)
        piece = pcm[offset : offset + min(_CHUNK, last + 1 - at)]
        at += len(piece)
        yield piece


def item(name: str) -> dict[str, Any]:
    return {"id": f"sound-{name}", "title": SOUNDS[name], "artist": "Sleep sounds", "kind": "sound", "url": f"/api/sounds/{name}", "duration": 0}


def stops_at() -> float | None:
    """When the sleep timer will stop what is playing."""
    from server.later import LATER

    times = [w["fire_at"] for w in LATER.waiting() if w["label"] == "stop the music"]
    return min(times) if times else None


def card() -> dict[str, Any]:
    from server.local_player import PLAYER

    playing = PLAYER.current if PLAYER.active and (PLAYER.current or {}).get("kind") == "sound" else None
    return {
        "type": "sounds",
        "sounds": [{"id": key, "name": name} for key, name in SOUNDS.items()],
        "current": str(playing["id"]).removeprefix("sound-") if playing else "",
        "title": playing["title"] if playing else "",
        "playing": bool(playing),
        "paused": bool(playing) and PLAYER.status == "paused",
        "stops_at": stops_at() if playing else None,
        "updated": time.time(),
    }

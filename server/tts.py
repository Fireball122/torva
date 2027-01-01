"""Sentence-chunked CPU text-to-speech with Kokoro warm-up, cache, and whisper mode."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
import shutil
import threading
import wave
from dataclasses import dataclass
from typing import Any

import httpx
import numpy as np

from server.config import Settings
from server.personas import PERSONA, parse_voice_spec
from server.speakable import speakable

logger = logging.getLogger("torva.tts")

# Whisper mode plays the normal voice at this fraction of the volume. A synthesized whisper is not legible.
WHISPER_VOLUME = 0.45

_CACHE_MAX = 64
_DISK_CACHE_MAX_FILES = 400
_DISK_CACHE_MAX_BYTES = 64 * 1024 * 1024
_DISK_PRUNE_EVERY = 25  # puts between prune passes
_WARM_PHRASES = (
    "On it.",
    "Timer set.",
    "Alarm dismissed.",
    "Cancelled.",
    "On it. Working through that now.",
    "On it. Downloading that track and setting everything up now.",
    "Done.",
    "Right.",
    "Sure.",
    "Of course.",
    "One moment.",
    "Hello.",
    "Good morning.",
    "Good evening.",
    "Good night.",
    "I'm here.",
    "Yes?",
    "Alright.",
    "Stopped.",
    "Paused.",
    "Volume up.",
    "Volume down.",
    "Lights on.",
    "Lights off.",
    "Sorry, I didn't catch that.",
    "I couldn't find that.",
)
# name -> StreamingTTS method. Order of attempts comes from Settings.tts_backend_order.
_BACKEND_METHODS = {
    "kokoro-onnx": "_try_kokoro_onnx",
    "kokoro": "_try_kokoro",
    "piper": "_try_local_piper",
    "wyoming-piper": "_try_wyoming_piper",
}
# TTSResult.backend label for each backend name (cache entries are stored per result label).
_BACKEND_LABELS = {
    "kokoro-onnx": "kokoro-onnx",
    "kokoro": "kokoro",
    "piper": "piper-local",
    "wyoming-piper": "wyoming-piper",
}
_DEFAULT_ORDER = ("kokoro-onnx", "kokoro", "piper", "wyoming-piper")
_VOICE_NAME_RE = re.compile(r"^[ab][fm]_")


def http_voice(spec: str) -> str:
    """The same spec in Kokoro-FastAPI's blend syntax ("a(0.35)+b(0.65)"); a single voice is unchanged."""
    parts = parse_voice_spec(spec)
    return parts[0][0] if len(parts) == 1 else "+".join(f"{n}({w:g})" for n, w in parts)


def kokoro_voice_arg(kokoro: Any, spec: str) -> Any:
    """What `Kokoro.create(voice=...)` takes for a spec: the name, or the weighted average of the voice styles."""
    parts = parse_voice_spec(spec)
    known = set(kokoro.get_voices())
    for name, _w in parts:
        if name not in known:
            raise ValueError(f"unknown voice {name}")
    if len(parts) == 1:
        return parts[0][0]
    total = sum(w for _n, w in parts)
    return (sum(w * kokoro.get_voice_style(n) for n, w in parts) / total).astype(np.float32)


def parse_backend_order(raw: str) -> tuple[str, ...]:
    """Parse 'a,b,c' into known backend names, dropping unknown/duplicate entries; empty -> default order."""
    seen: list[str] = []
    for part in str(raw or "").split(","):
        name = part.strip().lower()
        if name in _BACKEND_METHODS and name not in seen:
            seen.append(name)
    return tuple(seen) or _DEFAULT_ORDER


def wrap_pcm_as_wav(pcm_bytes: bytes, sample_rate: int = 22050, channels: int = 1, width: int = 2) -> bytes:
    """Wrap raw PCM frames into a standard RIFF WAVE container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(width)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def _wav_bytes_to_float(wav_bytes: bytes) -> tuple[np.ndarray, int]:
    """Decode a mono 16-bit WAV to float32 samples and sample rate."""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        channels = wf.getnchannels()
        width = wf.getsampwidth()
        rate = wf.getframerate()
        frames = wf.readframes(wf.getnframes())
    if width != 2:
        raise ValueError(f"unsupported WAV sample width {width}")
    data = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
    if channels > 1:
        data = data.reshape(-1, channels).mean(axis=1).astype(np.float32)
    return data, int(rate)


def _float_to_wav_bytes(samples: np.ndarray, sample_rate: int) -> bytes:
    pcm = (np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
    return wrap_pcm_as_wav(pcm, sample_rate=int(sample_rate), channels=1, width=2)


@dataclass
class TTSResult:
    """Synthesized audio chunk payload."""

    wav_bytes: bytes
    backend: str
    sample_rate: int
    whisper: bool = False
    volume_scale: float = 1.0


class StreamingTTS:
    """Synthesizes short sentences on CPU via local Kokoro ONNX, Kokoro-FastAPI, or Piper."""

    def __init__(self, settings: Settings, cache_dir: Path | None = None) -> None:
        self._settings = settings
        self._order = parse_backend_order(getattr(settings, "tts_backend_order", ""))
        # Persistent SHA-256 keyed cache; opt-in so tools like the wake-word trainer never pollute it.
        self._cache_dir = Path(cache_dir) if cache_dir else None
        self._disk_puts = 0
        self._disk_hits = 0
        self._client = httpx.AsyncClient(timeout=15.0)
        self._last_backend: str = "uninitialized"
        self._kokoro = None
        self._kokoro_error: str | None = None
        self._kokoro_lock = threading.Lock()
        self._cache: OrderedDict[tuple[str, bool, str, float], TTSResult] = OrderedDict()
        self._preview_cache: OrderedDict[tuple[str, str, float], bytes] = OrderedDict()
        self._warm: bool = False
        self._warm_error: str | None = None

    async def close(self) -> None:
        """Close underlying HTTP client."""
        await self._client.aclose()

    @property
    def warm(self) -> bool:
        return self._warm

    @property
    def status(self) -> dict[str, Any]:
        """Return TTS configuration, warm-up state, and last active backend."""
        return {
            "kokoro_url": self._settings.kokoro_base_url,
            "wyoming_piper": f"{self._settings.wyoming_piper_host}:{self._settings.wyoming_piper_port}",
            "last_backend": self._last_backend,
            "warm": self._warm,
            "warm_error": self._warm_error,
            "cache_entries": len(self._cache),
            "disk_cache_entries": self._disk_count(),
            "disk_cache_hits": self._disk_hits,
            "backend_order": list(self._order),
            "kokoro_error": self._kokoro_error,
        }

    def _kokoro_paths(self) -> tuple[str, str]:
        model = self._settings.kokoro_onnx_model.strip()
        voices = self._settings.kokoro_onnx_voices.strip()
        if not model or not voices:
            from server.fetch_models import kokoro_dir

            base = kokoro_dir()
            model = model or str(base / "kokoro-v1.0.onnx")
            voices = voices or str(base / "voices-v1.0.bin")
        return model, voices

    def _load_kokoro_locked(self) -> Any | None:
        model, voices = self._kokoro_paths()
        try:
            from kokoro_onnx import Kokoro
        except Exception as exc:
            self._kokoro_error = f"kokoro-onnx unavailable: {exc}"
            return None
        if not Path(model).exists() or not Path(voices).exists():
            self._kokoro_error = f"Kokoro model files missing: {model}"
            return None
        try:
            if self._kokoro is None:
                self._kokoro = Kokoro(model, voices)
            self._kokoro_error = None
            return self._kokoro
        except Exception as exc:
            self._kokoro_error = str(exc)
            logger.warning("Kokoro model load failed: %s", exc)
            return None

    def _kokoro_sync(
        self, text: str, speed: float | None = None, whisper_mode: bool = False, voice: str | None = None
    ) -> TTSResult | None:
        try:
            with self._kokoro_lock:
                kokoro = self._load_kokoro_locked()
                if kokoro is None:
                    return None
                samples, sample_rate = kokoro.create(
                    text,
                    voice=kokoro_voice_arg(kokoro, voice or self._settings.kokoro_voice or "bm_george"),
                    speed=float(speed if speed is not None else (self._settings.kokoro_speed or 0.96)),
                    lang="en-us",
                )
            arr = np.asarray(samples, dtype=np.float32).reshape(-1)
            if not arr.size:
                return None
            sr = int(sample_rate)
            self._kokoro_error = None
            return TTSResult(
                wav_bytes=_float_to_wav_bytes(arr, sr),
                backend="kokoro-onnx",
                sample_rate=sr,
                whisper=whisper_mode,
                volume_scale=WHISPER_VOLUME if whisper_mode else 1.0,
            )
        except Exception as exc:
            self._kokoro_error = str(exc)
            logger.warning("Kokoro ONNX synthesis failed: %s", exc)
            return None

    # -- voice audition (dev page) -----------------------------------------------------------------------
    def voice_list(self) -> list[dict[str, str]]:
        with self._kokoro_lock:
            kokoro = self._load_kokoro_locked()
            if kokoro is None:
                return []
            names = sorted(kokoro.get_voices())
        out: list[dict[str, str]] = []
        for name in names:
            if not _VOICE_NAME_RE.match(name):
                continue
            out.append(
                {
                    "id": name,
                    "accent": "british" if name[0] == "b" else "american",
                    "gender": "female" if name[1] == "f" else "male",
                }
            )
        return out

    def _preview_sync(self, text: str, spec: str, speed: float) -> bytes | None:
        with self._kokoro_lock:
            kokoro = self._load_kokoro_locked()
            if kokoro is None:
                return None
            samples, sr = kokoro.create(text, voice=kokoro_voice_arg(kokoro, spec), speed=float(speed), lang="en-us")
        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        if not arr.size:
            return None
        return _float_to_wav_bytes(arr, int(sr))

    async def preview(self, text: str, spec: str, speed: float) -> bytes | None:
        key = (text, spec, round(float(speed), 2))
        cached = self._preview_cache.get(key)
        if cached is not None:
            self._preview_cache.move_to_end(key)
            return cached
        wav = await asyncio.wait_for(asyncio.to_thread(self._preview_sync, text, spec, speed), 25)
        if wav is not None:
            self._preview_cache[key] = wav
            while len(self._preview_cache) > 64:
                self._preview_cache.popitem(last=False)
        return wav

    def _warm_kokoro_sync(self) -> bool:
        try:
            with self._kokoro_lock:
                kokoro = self._load_kokoro_locked()
                if kokoro is None:
                    return False
                # Force ONNX runtime graph initialization with a tiny utterance.
                kokoro.create(
                    "Ready.",
                    voice=self._settings.kokoro_voice or "bm_george",
                    speed=float(self._settings.kokoro_speed or 0.96),
                    lang="en-us",
                )
            return True
        except Exception as exc:
            self._warm_error = str(exc)
            self._kokoro_error = str(exc)
            logger.warning("Kokoro warm-up failed: %s", exc)
            return False

    async def warmup(self) -> bool:
        """Pre-load Kokoro ONNX at startup and pre-cache recurring acks."""
        if self._warm:
            return True
        loaded = await asyncio.to_thread(self._warm_kokoro_sync)
        self._warm = bool(loaded)
        if not loaded:
            self._warm_error = self._warm_error or self._kokoro_error or "Kokoro unavailable"
            return False
        self._warm_error = None
        for phrase in _WARM_PHRASES:
            try:
                res = await self.synthesize(phrase, whisper_mode=False)
                if res is None:
                    break
            except Exception:
                logger.debug("Warm phrase synthesis failed: %s", phrase, exc_info=True)
        for persona in PERSONA.all():
            for line in (*persona.filler_lines, *persona.ack_lines):
                try:
                    if await self.synthesize(line, voice=persona.voice, speed=persona.speed) is None:
                        break
                except Exception:
                    logger.debug("Warm persona line failed: %s", line, exc_info=True)
        return True

    async def _try_kokoro_onnx(
        self, text: str, whisper_mode: bool = False, voice: str | None = None, speed: float | None = None
    ) -> TTSResult | None:
        speed = float(speed or self._settings.kokoro_speed or 0.96)
        result = await asyncio.to_thread(self._kokoro_sync, text, speed, whisper_mode, voice)
        if result is not None:
            self._last_backend = "kokoro-onnx"
        return result

    async def _try_kokoro(
        self, text: str, whisper_mode: bool = False, voice: str | None = None, speed: float | None = None
    ) -> TTSResult | None:
        base = self._settings.kokoro_base_url.rstrip("/")
        if not base:
            return None
        try:
            resp = await self._client.post(
                f"{base}/audio/speech",
                json={
                    "model": "kokoro",
                    "input": text,
                    "voice": http_voice(voice or self._settings.kokoro_voice),
                    "response_format": "wav",
                    "speed": float(speed or self._settings.kokoro_speed or 0.96),
                },
                timeout=8.0,
            )
            if resp.status_code == 200 and resp.content[:4] == b"RIFF":
                self._last_backend = "kokoro"
                return self._maybe_whisper_result(
                    TTSResult(wav_bytes=resp.content, backend="kokoro", sample_rate=24000),
                    whisper_mode,
                )
        except Exception:
            return None
        return None

    async def _try_local_piper(
        self, text: str, whisper_mode: bool = False, voice: str | None = None, speed: float | None = None
    ) -> TTSResult | None:
        model_path = self._settings.piper_model_path.strip()
        piper_bin = shutil.which(self._settings.piper_bin)
        if not model_path or not piper_bin:
            return None
        try:
            proc = await asyncio.create_subprocess_exec(
                piper_bin,
                "--model",
                model_path,
                "--output-raw",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(text.encode("utf-8")), timeout=10.0)
            if proc.returncode == 0 and stdout:
                self._last_backend = "piper-local"
                result = TTSResult(
                    wav_bytes=wrap_pcm_as_wav(stdout, sample_rate=22050),
                    backend="piper-local",
                    sample_rate=22050,
                )
                return self._maybe_whisper_result(result, whisper_mode)
        except Exception:
            return None
        return None

    async def _try_wyoming_piper(
        self, text: str, whisper_mode: bool = False, voice: str | None = None, speed: float | None = None
    ) -> TTSResult | None:
        host = self._settings.wyoming_piper_host.strip()
        port = int(self._settings.wyoming_piper_port)
        if not host or port <= 0:
            return None

        writer: asyncio.StreamWriter | None = None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=2.5
            )
            req = {
                "type": "synthesize",
                "data": {
                    "text": text,
                    "voice": {"name": self._settings.wyoming_piper_voice},
                },
            }
            writer.write((json.dumps(req) + "\n").encode("utf-8"))
            await writer.drain()

            pcm = bytearray()
            rate = 22050
            channels = 1
            width = 2

            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=10.0)
                if not line:
                    break
                hdr = json.loads(line.decode("utf-8"))
                dlen = int(hdr.get("data_length") or 0)
                plen = int(hdr.get("payload_length") or 0)
                data_bytes = await reader.readexactly(dlen) if dlen else b""
                payload_bytes = await reader.readexactly(plen) if plen else b""

                evt_type = hdr.get("type")
                if evt_type == "audio-start" and data_bytes:
                    meta = json.loads(data_bytes.decode("utf-8"))
                    rate = int(meta.get("rate") or 22050)
                    channels = int(meta.get("channels") or 1)
                    width = int(meta.get("width") or 2)
                elif evt_type == "audio-chunk":
                    pcm.extend(payload_bytes)
                elif evt_type == "audio-stop":
                    break
                elif evt_type == "error":
                    return None

            if pcm:
                self._last_backend = "wyoming-piper"
                result = TTSResult(
                    wav_bytes=wrap_pcm_as_wav(bytes(pcm), sample_rate=rate, channels=channels, width=width),
                    backend="wyoming-piper",
                    sample_rate=rate,
                )
                return self._maybe_whisper_result(result, whisper_mode)
        except Exception:
            return None
        finally:
            if writer is not None:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
        return None

    def _maybe_whisper_result(self, result: TTSResult, whisper_mode: bool) -> TTSResult:
        """Whisper mode is the normal voice at a lower volume: a synthesized whisper is not legible."""
        if not whisper_mode:
            return result
        return TTSResult(
            wav_bytes=result.wav_bytes,
            backend=result.backend,
            sample_rate=result.sample_rate,
            whisper=True,
            volume_scale=WHISPER_VOLUME,
        )

    def _cache_get(self, key: tuple[str, bool, str, float]) -> TTSResult | None:
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
        return cached

    def _cache_put(self, key: tuple[str, bool, str, float], result: TTSResult) -> None:
        self._cache[key] = result
        self._cache.move_to_end(key)
        while len(self._cache) > _CACHE_MAX:
            self._cache.popitem(last=False)

    # -- persistent cache ---------------------------------------------------------------------------------
    def _voice_tag(
        self, backend_label: str, whisper: bool, voice: str | None = None, speed: float | None = None
    ) -> str:
        """Everything that changes how a phrase sounds; a change here makes old entries unreachable."""
        s = self._settings
        if backend_label.startswith("kokoro"):
            use_speed = float(speed or s.kokoro_speed or 0.96)
            return f"{backend_label}|{voice or s.kokoro_voice}|{use_speed:.3f}"
        if backend_label == "wyoming-piper":
            return f"{backend_label}|{s.wyoming_piper_voice}"
        return f"{backend_label}|{s.piper_model_path}"

    def _disk_path(
        self, text: str, backend_label: str, whisper: bool, voice: str | None = None, speed: float | None = None
    ) -> Path | None:
        if self._cache_dir is None:
            return None
        material = "\x1f".join(
            (self._voice_tag(backend_label, whisper, voice, speed), "quiet" if whisper else "normal", text.lower())
        )
        return self._cache_dir / f"{hashlib.sha256(material.encode('utf-8')).hexdigest()}.wav"

    def _disk_count(self) -> int:
        if self._cache_dir is None or not self._cache_dir.is_dir():
            return 0
        return sum(1 for _ in self._cache_dir.glob("*.wav"))

    def _disk_get_sync(
        self, text: str, backend_label: str, whisper: bool, voice: str | None = None, speed: float | None = None
    ) -> TTSResult | None:
        path = self._disk_path(text, backend_label, whisper, voice, speed)
        if path is None:
            return None
        try:
            data = path.read_bytes()
            with wave.open(io.BytesIO(data)) as w:
                rate = w.getframerate()
                if w.getnframes() <= 0:
                    raise ValueError("empty wav")
            os.utime(path)  # LRU: a hit refreshes the entry
        except FileNotFoundError:
            return None
        except Exception:
            logger.debug("Discarding unreadable TTS cache entry %s", path.name, exc_info=True)
            path.unlink(missing_ok=True)
            return None
        return TTSResult(
            wav_bytes=data,
            backend=backend_label,
            sample_rate=rate,
            whisper=whisper,
            volume_scale=WHISPER_VOLUME if whisper else 1.0,
        )

    def _disk_put_sync(
        self,
        text: str,
        result: TTSResult,
        whisper: bool,
        voice: str | None = None,
        speed: float | None = None,
    ) -> None:
        path = self._disk_path(text, result.backend, whisper, voice, speed)
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(result.wav_bytes)
            os.replace(tmp, path)
            self._disk_puts += 1
            if self._disk_puts % _DISK_PRUNE_EVERY == 0:
                self._disk_prune_sync()
        except OSError:
            logger.warning("TTS disk cache write failed", exc_info=True)

    def _disk_prune_sync(self) -> None:
        """Drop least-recently-used entries beyond the file/byte caps."""
        if self._cache_dir is None or not self._cache_dir.is_dir():
            return
        entries = []
        for p in self._cache_dir.glob("*.wav"):
            try:
                st = p.stat()
            except OSError:
                continue
            entries.append((st.st_mtime, st.st_size, p))
        entries.sort()  # oldest first
        total = sum(e[1] for e in entries)
        count = len(entries)
        for _mtime, size, p in entries:
            if count <= _DISK_CACHE_MAX_FILES and total <= _DISK_CACHE_MAX_BYTES:
                break
            p.unlink(missing_ok=True)
            count -= 1
            total -= size

    async def synthesize(
        self,
        text: str,
        whisper_mode: bool = False,
        use_cache: bool = True,
        voice: str | None = None,
        speed: float | None = None,
    ) -> TTSResult | None:
        """Synthesize a single sentence using the configured backend order (Kokoro, Piper, Wyoming-Piper)."""
        clean = speakable(" ".join(text.strip().split()))
        if not clean:
            return None
        whisper = bool(whisper_mode)
        cache_key = (clean.lower(), whisper, voice or "", round(float(speed or 0.0), 3))
        cached = self._cache_get(cache_key) if use_cache else None
        if cached is not None:
            self._last_backend = cached.backend
            return cached

        # Disk cache is consulted for the preferred backend only, so a fallback voice never shadows the real one.
        if use_cache and self._cache_dir is not None and len(clean) <= 120:
            primary_label = _BACKEND_LABELS[self._order[0]]
            on_disk = await asyncio.to_thread(self._disk_get_sync, clean, primary_label, whisper, voice, speed)
            if on_disk is not None:
                self._disk_hits += 1
                self._last_backend = on_disk.backend
                self._cache_put(cache_key, on_disk)
                return on_disk

        result: TTSResult | None = None
        for name in self._order:
            result = await getattr(self, _BACKEND_METHODS[name])(clean, whisper, voice=voice, speed=speed)
            if result is not None:
                if whisper and not result.whisper:
                    result = self._maybe_whisper_result(result, True)
                break

        if result is None:
            self._last_backend = "none"
            logger.warning("No TTS backend succeeded for sentence: %s", clean[:60])
            return None
        if whisper:
            result.whisper = True
            result.volume_scale = WHISPER_VOLUME
        # Cache short phrases and recurring acks; long cards stay uncached.
        if use_cache and (len(clean) <= 120 or clean in _WARM_PHRASES):
            self._cache_put(cache_key, result)
            if self._cache_dir is not None:
                await asyncio.to_thread(self._disk_put_sync, clean, result, whisper, voice, speed)
        return result

"""Persistent SHA-256 TTS cache and configurable backend order (fake backends, no audio engines)."""

from __future__ import annotations

import io
import os
import wave

import pytest

import server.tts as tts_mod
from server.config import Settings
from server.tts import StreamingTTS, TTSResult, parse_backend_order


def _wav(seconds: float = 0.2, rate: int = 22050) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x01\x00" * int(rate * seconds))
    return buf.getvalue()


def _engine(tmp_path, order: str = "kokoro-onnx,wyoming-piper", **kw) -> tuple[StreamingTTS, dict[str, int]]:
    settings = Settings(tts_backend_order=order, **kw)
    engine = StreamingTTS(settings, cache_dir=tmp_path / "tts_cache")
    calls = {"kokoro-onnx": 0, "wyoming-piper": 0}

    async def fake_kokoro(text: str, whisper: bool = False, voice=None, speed=None) -> TTSResult | None:
        calls["kokoro-onnx"] += 1
        return TTSResult(wav_bytes=_wav(), backend="kokoro-onnx", sample_rate=22050)

    async def fake_piper(text: str, whisper: bool = False, voice=None, speed=None) -> TTSResult | None:
        calls["wyoming-piper"] += 1
        return TTSResult(wav_bytes=_wav(0.3), backend="wyoming-piper", sample_rate=22050)

    engine._try_kokoro_onnx = fake_kokoro  # type: ignore[method-assign]
    engine._try_wyoming_piper = fake_piper  # type: ignore[method-assign]
    return engine, calls


def test_parse_backend_order_ignores_unknown_and_defaults_when_empty() -> None:
    assert parse_backend_order("wyoming-piper, kokoro-onnx, bogus, wyoming-piper") == ("wyoming-piper", "kokoro-onnx")
    assert parse_backend_order("") == ("kokoro-onnx", "kokoro", "piper", "wyoming-piper")
    assert parse_backend_order("nope") == ("kokoro-onnx", "kokoro", "piper", "wyoming-piper")


@pytest.mark.asyncio
async def test_second_process_hits_disk_cache_without_synthesizing(tmp_path) -> None:
    first, calls1 = _engine(tmp_path)
    await first.synthesize("Timer set.")
    assert calls1["kokoro-onnx"] == 1
    files = list((tmp_path / "tts_cache").glob("*.wav"))
    assert len(files) == 1 and len(files[0].stem) == 64  # SHA-256 hex

    second, calls2 = _engine(tmp_path)  # fresh instance = empty memory cache, like a server restart
    res = await second.synthesize("timer set.")  # case-insensitive
    assert res is not None and res.backend == "kokoro-onnx"
    assert calls2["kokoro-onnx"] == 0
    assert second.status["disk_cache_hits"] == 1


@pytest.mark.asyncio
async def test_changing_voice_invalidates_entries(tmp_path) -> None:
    a, _ = _engine(tmp_path, kokoro_voice="bm_george")
    await a.synthesize("Done.")
    b, calls_b = _engine(tmp_path, kokoro_voice="bf_emma")
    await b.synthesize("Done.")
    assert calls_b["kokoro-onnx"] == 1
    assert len(list((tmp_path / "tts_cache").glob("*.wav"))) == 2


@pytest.mark.asyncio
async def test_whisper_and_normal_are_cached_separately(tmp_path) -> None:
    eng, _ = _engine(tmp_path)
    await eng.synthesize("Done.", whisper_mode=False)
    await eng.synthesize("Done.", whisper_mode=True)
    assert len(list((tmp_path / "tts_cache").glob("*.wav"))) == 2


@pytest.mark.asyncio
async def test_fallback_voice_never_shadows_preferred_backend(tmp_path) -> None:
    eng, calls = _engine(tmp_path)

    async def kokoro_down(text: str, whisper: bool = False, voice=None, speed=None) -> TTSResult | None:
        return None

    eng._try_kokoro_onnx = kokoro_down  # type: ignore[method-assign]
    res = await eng.synthesize("Done.")
    assert res is not None and res.backend == "wyoming-piper"  # fell through and cached under piper's own key

    fresh, calls2 = _engine(tmp_path)  # kokoro healthy again
    res2 = await fresh.synthesize("Done.")
    assert res2 is not None and res2.backend == "kokoro-onnx"
    assert calls2["kokoro-onnx"] == 1


@pytest.mark.asyncio
async def test_piper_first_order_uses_piper(tmp_path) -> None:
    eng, calls = _engine(tmp_path, order="wyoming-piper,kokoro-onnx")
    res = await eng.synthesize("Hello.")
    assert res is not None and res.backend == "wyoming-piper"
    assert calls == {"kokoro-onnx": 0, "wyoming-piper": 1}


@pytest.mark.asyncio
async def test_corrupt_cache_entry_is_discarded(tmp_path) -> None:
    eng, calls = _engine(tmp_path)
    await eng.synthesize("Done.")
    (path,) = (tmp_path / "tts_cache").glob("*.wav")
    path.write_bytes(b"not a wav")
    fresh, calls2 = _engine(tmp_path)
    res = await fresh.synthesize("Done.")
    assert res is not None and calls2["kokoro-onnx"] == 1


def test_prune_evicts_least_recently_used(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tts_mod, "_DISK_CACHE_MAX_FILES", 3)
    eng, _ = _engine(tmp_path)
    cache = tmp_path / "tts_cache"
    cache.mkdir()
    for i in range(5):
        p = cache / f"{i:064x}.wav"
        p.write_bytes(_wav())
        os.utime(p, (1000 + i, 1000 + i))
    eng._disk_prune_sync()
    left = sorted(p.name for p in cache.glob("*.wav"))
    assert left == [f"{i:064x}.wav" for i in (2, 3, 4)]


@pytest.mark.asyncio
async def test_no_cache_dir_means_no_disk_io(tmp_path) -> None:
    eng = StreamingTTS(Settings(tts_backend_order="kokoro-onnx"))

    async def fake(text: str, whisper: bool = False, voice=None, speed=None) -> TTSResult | None:
        return TTSResult(wav_bytes=_wav(), backend="kokoro-onnx", sample_rate=22050)

    eng._try_kokoro_onnx = fake  # type: ignore[method-assign]
    assert await eng.synthesize("Done.") is not None
    assert eng.status["disk_cache_entries"] == 0

"""Whisper mode is the ordinary voice at a lower volume, not a processed (breathy) whisper."""
import asyncio
import io
import wave

from server.config import Settings
from server.tts import WHISPER_VOLUME, StreamingTTS, TTSResult


def _wav(rate: int = 22050) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x40\x1f" * int(rate * 0.2))
    return buf.getvalue()


def _engine(tmp_path) -> StreamingTTS:
    eng = StreamingTTS(Settings(tts_backend_order="kokoro-onnx"), cache_dir=tmp_path / "tts_cache")

    async def fake(text: str, whisper: bool = False, voice=None, speed=None) -> TTSResult:  # noqa: ANN001
        return TTSResult(wav_bytes=_wav(), backend="kokoro-onnx", sample_rate=22050)

    eng._try_kokoro_onnx = fake  # type: ignore[method-assign]
    return eng


def test_whisper_mode_keeps_the_audio_untouched_and_only_lowers_volume(tmp_path) -> None:
    eng = _engine(tmp_path)
    normal = asyncio.run(eng.synthesize("Hello there", whisper_mode=False))
    quiet = asyncio.run(eng.synthesize("Hello there", whisper_mode=True))
    assert quiet.wav_bytes == normal.wav_bytes  # no spectral processing, so it stays intelligible
    assert normal.volume_scale == 1.0 and not normal.whisper
    assert quiet.whisper is True and quiet.volume_scale == WHISPER_VOLUME
    assert 0.3 <= WHISPER_VOLUME <= 0.6

"""Input conditioning for the Echo's very quiet far-field mic."""

from __future__ import annotations

import io
import time
import wave

import numpy as np
import pytest

from server.audio_dsp import (
    MAX_GAIN_DB,
    SILENCE_RMS,
    condition,
    condition_pcm16,
    condition_wav,
    condition_with_info,
)

SR = 16000


def _speechlike(rms: float, sec: float = 3.0, seed: int = 0) -> np.ndarray:
    """Harmonic syllables with pauses between, so there are quiet frames as in a real utterance."""
    n = int(SR * sec)
    t = np.arange(n) / SR
    carrier = sum(np.sin(2 * np.pi * 140 * k * t) / k for k in range(1, 20))
    gate = (np.sin(2 * np.pi * 1.7 * t) > -0.2).astype(np.float64)
    x = carrier * gate * (0.6 + 0.4 * np.sin(2 * np.pi * 4 * t) ** 2)
    x = x / np.sqrt(np.mean(x[gate > 0] ** 2)) * rms
    return (x + np.random.default_rng(seed).normal(0, rms * 0.02, n)).astype(np.float32)


def _speech_level(x: np.ndarray) -> float:
    """RMS of the loud half of the 20 ms frames."""
    frames = x[: x.size // 320 * 320].reshape(-1, 320)
    energy = np.mean(frames**2, axis=1)
    return float(np.sqrt(np.mean(energy[energy >= np.median(energy)])))


def _tone(freq: float, amp: float, sec: float = 1.0) -> np.ndarray:
    t = np.arange(int(SR * sec)) / SR
    return (amp * np.sin(2 * np.pi * freq * t)).astype(np.float32)


@pytest.mark.parametrize("rms", [0.004, 0.006, 0.01, 0.03])
def test_echo_level_speech_is_brought_to_minus_20_dbfs(rms: float) -> None:
    out, info = condition_with_info(_speechlike(rms), SR)
    assert info.applied
    assert 20 * np.log10(_speech_level(out)) == pytest.approx(-20.0, abs=1.5)
    assert info.gain_db > 5


def test_very_quiet_speech_gets_the_capped_gain_and_lands_short_of_target() -> None:
    out, info = condition_with_info(_speechlike(0.002), SR)  # -54 dBFS: 34 dB would be needed
    assert info.gain_db == pytest.approx(MAX_GAIN_DB, abs=0.01)
    assert 20 * np.log10(_speech_level(out)) == pytest.approx(-24.0, abs=1.5)


def test_gain_is_capped() -> None:
    quiet = _speechlike(0.0006)  # needs about 44 dB to reach -20 dBFS
    out, info = condition_with_info(quiet, SR)
    assert info.applied
    assert info.gain_db <= MAX_GAIN_DB + 1e-6
    assert _speech_level(out) < 0.05


def test_silence_and_dead_mic_are_untouched() -> None:
    zeros = np.zeros(SR, dtype=np.float32)
    out, info = condition_with_info(zeros, SR)
    assert not info.applied
    assert np.array_equal(out, zeros)
    hiss = np.random.default_rng(1).normal(0, SILENCE_RMS / 4, SR).astype(np.float32)
    out, info = condition_with_info(hiss, SR)
    assert not info.applied
    assert np.array_equal(out, hiss)


def test_pure_room_noise_is_not_blown_up_past_the_gain_cap() -> None:
    noise = np.random.default_rng(2).normal(0, 0.0015, SR * 2).astype(np.float32)
    out, info = condition_with_info(noise, SR)
    assert info.gain_db <= MAX_GAIN_DB + 1e-6
    assert float(np.sqrt(np.mean(out**2))) <= 0.0015 * 10 ** (MAX_GAIN_DB / 20) * 1.05


def test_output_never_clips() -> None:
    x = _speechlike(0.004)
    x[1000] = 0.9  # a spike on a quiet clip: the gain is about 30 dB
    x[5000] = -0.9
    out = condition(x, SR)
    assert float(np.max(np.abs(out))) < 1.0
    assert np.isfinite(out).all()


def test_loud_input_is_not_attenuated_and_stays_in_range() -> None:
    loud = _speechlike(0.3)
    out, info = condition_with_info(loud, SR)
    assert info.gain_db == pytest.approx(0.0, abs=1e-6)
    assert float(np.max(np.abs(out))) < 1.0


def test_dc_offset_is_removed() -> None:
    x = _speechlike(0.004) + 0.1
    out = condition(x, SR)
    assert abs(float(np.mean(out))) < 1e-3


def test_highpass_cuts_rumble_and_keeps_speech_band() -> None:
    from server.audio_dsp import _highpass

    rumble = _highpass(_tone(30, 0.1), SR, 80.0)
    speech = _highpass(_tone(1000, 0.1), SR, 80.0)
    mid = slice(SR // 4, 3 * SR // 4)
    assert float(np.max(np.abs(rumble[mid]))) < 0.1 * 0.2  # at least 14 dB down at 30 Hz
    assert float(np.max(np.abs(speech[mid]))) == pytest.approx(0.1, rel=0.02)
    corner = _highpass(_tone(80, 0.1), SR, 80.0)
    assert float(np.max(np.abs(corner[mid]))) == pytest.approx(0.1 * 0.7071, rel=0.03)


def test_leading_silence_does_not_set_the_gain() -> None:
    speech = _speechlike(0.004, sec=1.0)
    padded = np.concatenate([np.zeros(SR * 2, dtype=np.float32) + 1e-5, speech])
    _, a = condition_with_info(speech, SR)
    _, b = condition_with_info(padded, SR)
    assert b.gain_db == pytest.approx(a.gain_db, abs=2.0)


def test_non_finite_and_empty_input_pass_through() -> None:
    bad = np.array([0.1, np.nan, 0.2], dtype=np.float32)
    out, info = condition_with_info(bad, SR)
    assert not info.applied
    assert np.isnan(out[1])
    out, info = condition_with_info(np.zeros(0, dtype=np.float32), SR)
    assert out.size == 0 and not info.applied


def test_tiny_clips_do_not_crash() -> None:
    assert condition(np.array([0.01, -0.01, 0.02], dtype=np.float32), SR).size == 3


def test_it_is_fast_enough_to_run_on_every_utterance() -> None:
    x = _speechlike(0.005, sec=3.0)
    condition(x, SR)
    started = time.perf_counter()
    for _ in range(10):
        condition(x, SR)
    per_call_ms = (time.perf_counter() - started) * 100
    assert per_call_ms < 25


def test_pcm16_bytes_round_trip_keeps_length_and_raises_level() -> None:
    pcm = (_speechlike(0.004) * 32768).astype(np.int16).tobytes()
    out = condition_pcm16(pcm, SR)
    assert len(out) == len(pcm)
    before = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768
    after = np.frombuffer(out, dtype=np.int16).astype(np.float32) / 32768
    assert _speech_level(after) > 8 * _speech_level(before)


def test_pcm16_silence_and_odd_length_are_returned_unchanged() -> None:
    zeros = bytes(3200)
    assert condition_pcm16(zeros, SR) == zeros
    assert condition_pcm16(b"", SR) == b""
    odd = (_speechlike(0.004, sec=0.5) * 32768).astype(np.int16).tobytes() + b"\x01"
    out = condition_pcm16(odd, SR)
    assert len(out) == len(odd) and out[-1:] == b"\x01"


def test_wav_in_wav_out() -> None:
    pcm = (_speechlike(0.004, sec=1.0) * 32768).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes(pcm.tobytes())
    out = condition_wav(buf.getvalue())
    with wave.open(io.BytesIO(out), "rb") as wf:
        assert wf.getframerate() == SR and wf.getnchannels() == 1
        louder = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16)
    assert louder.size == pcm.size
    assert _speech_level(louder.astype(np.float32) / 32768) > 8 * _speech_level(pcm.astype(np.float32) / 32768)

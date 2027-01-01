"""Whisper-mode detection relative to a per-device baseline, with playback and evidence guards (numpy only)."""

from __future__ import annotations

import numpy as np
import pytest

from server.whisper_detect import COLD_START_RMS, AdaptiveBaseline, detect_whisper

SR = 16000


def _envelope(n: int) -> np.ndarray:
    t = np.arange(n) / SR
    return 0.55 + 0.45 * np.sin(2 * np.pi * 3.5 * t) ** 2


def _scaled(x: np.ndarray, rms: float) -> np.ndarray:
    return (x / np.sqrt(np.mean(x**2)) * rms).astype(np.float32)


def voiced(rms: float, sec: float = 1.5, f0: float = 120.0, seed: int = 1) -> np.ndarray:
    """Harmonic, syllable-modulated signal: strong pitch in every frame, like ordinary speech."""
    n = int(SR * sec)
    t = np.arange(n) / SR
    x = sum(np.sin(2 * np.pi * f0 * k * t + k) / k for k in range(1, 30) if f0 * k < 3800) * _envelope(n)
    return _scaled(x, rms) + np.random.default_rng(seed).normal(0, rms * 0.05, n).astype(np.float32)


def breathy(rms: float, sec: float = 1.5, seed: int = 2) -> np.ndarray:
    """Unvoiced, noise-like, tilted toward high frequencies: what a whisper looks like to the detector."""
    n = int(SR * sec)
    f = np.fft.rfftfreq(n, 1 / SR)
    spec = np.fft.rfft(np.random.default_rng(seed).normal(0, 1, n))
    spec *= np.where((f > 200) & (f < 5000), 1.0, 0.05) * (1 + f / 2000)
    return _scaled(np.fft.irfft(spec, n=n) * _envelope(n), rms)


def band_noise(lo: float, hi: float, rms: float, sec: float = 1.5, seed: int = 3) -> np.ndarray:
    n = int(SR * sec)
    f = np.fft.rfftfreq(n, 1 / SR)
    spec = np.fft.rfft(np.random.default_rng(seed).normal(0, 1, n)) * np.where((f > lo) & (f < hi), 1.0, 0.003)
    return _scaled(np.fft.irfft(spec, n=n) * _envelope(n), rms)


def test_cold_start_is_near_the_echos_real_speaking_level() -> None:
    assert 0.008 <= COLD_START_RMS <= 0.02
    assert AdaptiveBaseline().value == COLD_START_RMS


@pytest.mark.parametrize("night", [False, True])
def test_normal_speech_at_the_echos_level_is_not_a_whisper(night: bool) -> None:
    # The production bug: speech at rms 0.006 looked "quiet" against a fixed 0.05 baseline.
    res = detect_whisper(voiced(0.006), SR, room_rms=0.005, night_hint=night)
    assert res["is_whisper"] is False
    assert res["voicing_ratio"] > 0.5
    assert abs(res["rms_db"]) < 10  # about the baseline, not 18 dB under it


def test_default_room_estimate_does_not_hide_quiet_speech() -> None:
    res = detect_whisper(voiced(0.006), SR)  # room_rms defaults to 0.01, above the clip's own level
    assert res["active_frames"] >= 5
    assert res["is_whisper"] is False


def test_breathy_unvoiced_speech_is_a_whisper() -> None:
    res = detect_whisper(breathy(0.003), SR, room_rms=0.005)
    assert res["is_whisper"] is True
    assert res["evidence"] == 3


def test_loudness_is_relative_to_the_given_baseline() -> None:
    x = voiced(0.006)
    quiet_ref = detect_whisper(x, SR, room_rms=0.005, baseline_rms=0.05)
    loud_ref = detect_whisper(x, SR, room_rms=0.005, baseline_rms=0.006)
    assert loud_ref["baseline_rms"] == pytest.approx(0.006)
    assert quiet_ref["rms_db"] - loud_ref["rms_db"] == pytest.approx(20 * np.log10(0.006 / 0.05), abs=0.1)


def test_fixed_close_talk_baseline_inflates_confidence_for_echo_level_speech() -> None:
    # The old constant (0.05) gave every Echo utterance the full "quiet" bonus; the right baseline does not.
    borderline = _breathy_with_voiced_burst(0.45)
    old_style = detect_whisper(borderline, SR, room_rms=0.005, baseline_rms=0.05)
    echo_level = detect_whisper(borderline, SR, room_rms=0.005, baseline_rms=0.012)
    assert old_style["confidence"] > echo_level["confidence"]
    assert old_style["is_whisper"] is True
    assert echo_level["is_whisper"] is False


def test_loud_noise_burst_is_not_a_whisper_against_a_known_baseline() -> None:
    res = detect_whisper(breathy(0.15), SR, room_rms=0.005, baseline_rms=0.012)
    assert res["is_whisper"] is False
    assert res["rms_db"] > 6


def test_two_independent_cues_are_required_beyond_loudness() -> None:
    # Band-limited rumble is unvoiced and quiet, so the old score crossed the threshold on voicing + loudness alone.
    res = detect_whisper(band_noise(300, 1200, 0.003), SR, room_rms=0.005, night_hint=True, baseline_rms=0.012)
    assert res["confidence"] >= res["threshold"]
    assert res["evidence"] < 2
    assert res["is_whisper"] is False


def _breathy_with_voiced_burst(burst_s: float) -> np.ndarray:
    y = breathy(0.004)
    k = int(SR * burst_s)
    y[:k] = voiced(0.004, sec=burst_s) + y[:k] * 0.1
    return y


def test_playback_demands_unmistakably_unvoiced_audio() -> None:
    mixed = _breathy_with_voiced_burst(0.2)
    free = detect_whisper(mixed, SR, room_rms=0.005, baseline_rms=0.012)
    playing = detect_whisper(mixed, SR, room_rms=0.005, baseline_rms=0.012, playback_active=True)
    assert free["is_whisper"] is True
    assert playing["is_whisper"] is False
    assert playing["playback_active"] is True
    assert playing["voicing_ratio"] > 0.08


def test_playback_vetoes_whisper_even_for_breathy_noise() -> None:
    # Without playback this is a whisper; with music playing breathy noise is indistinguishable from the music.
    quiet = breathy(0.003)
    assert detect_whisper(quiet, SR, room_rms=0.005, baseline_rms=0.012)["is_whisper"] is True
    res = detect_whisper(quiet, SR, room_rms=0.005, baseline_rms=0.012, playback_active=True)
    assert res["voicing_ratio"] <= 0.08
    assert res["is_whisper"] is False


def test_music_like_harmonic_audio_never_whispers_under_playback() -> None:
    music = voiced(0.004, f0=220.0) + breathy(0.002, seed=5)
    res = detect_whisper(music, SR, room_rms=0.005, baseline_rms=0.012, playback_active=True)
    assert res["is_whisper"] is False


def test_signature_is_backward_compatible() -> None:
    x = (voiced(0.1) * 32767).astype(np.int16)
    res = detect_whisper(x, SR, 0.005, False, None)  # positional, as older callers pass them
    assert {"is_whisper", "confidence", "voicing_ratio", "spectral_flatness", "hf_lf_ratio", "rms_db",
            "active_frames", "threshold", "night_hint"} <= set(res)
    empty = detect_whisper(np.zeros(0, dtype=np.int16), SR)
    assert empty["is_whisper"] is False


# -- AdaptiveBaseline -----------------------------------------------------------------------------------------------


def test_baseline_blends_from_cold_start_to_the_median() -> None:
    b = AdaptiveBaseline(cold_start=0.012, min_samples=5)
    b.update(0.004)
    assert 0.004 < b.value < 0.012
    for _ in range(4):
        b.update(0.004)
    assert b.value == pytest.approx(0.004)
    for level in (0.05, 0.05, 0.05):
        b.update(level)
    assert b.value == pytest.approx(0.004)  # median ignores a few loud outliers


def test_baseline_ignores_silence_and_garbage() -> None:
    b = AdaptiveBaseline()
    for bad in (0.0, 1e-5, float("nan"), float("inf")):
        b.update(bad)
    assert b.count == 0
    assert b.value == COLD_START_RMS


def test_baseline_window_is_bounded_and_forgets() -> None:
    b = AdaptiveBaseline(window=10, min_samples=3)
    for _ in range(10):
        b.update(0.004)
    for _ in range(10):
        b.update(0.02)
    assert b.count == 10
    assert b.value == pytest.approx(0.02)


def test_baseline_value_is_clamped() -> None:
    b = AdaptiveBaseline(min_samples=1)
    b.update(0.0003)
    assert b.value >= 0.002
    b2 = AdaptiveBaseline(min_samples=1)
    b2.update(0.9)
    assert b2.value <= 0.1


def test_detect_learns_from_ordinary_speech_only() -> None:
    b = AdaptiveBaseline()
    for seed in range(6):
        res = b.detect(voiced(0.006, seed=seed), SR, room_rms=0.005)
        assert res["is_whisper"] is False
    learned = b.value
    assert learned == pytest.approx(0.006, rel=0.35)
    count = b.count
    # A whisper and a clip captured during playback must not move the baseline.
    assert b.detect(breathy(0.003), SR, room_rms=0.005)["is_whisper"] is True
    b.detect(voiced(0.05), SR, room_rms=0.005, playback_active=True)
    assert b.count == count
    assert b.value == learned


def test_adaptive_baseline_makes_a_quiet_speaker_not_a_whisperer() -> None:
    # Someone who always speaks at 0.002 would sit permanently under the cold-start level.
    b = AdaptiveBaseline()
    for seed in range(8):
        b.detect(voiced(0.002, seed=seed), SR, room_rms=0.005)
    res = b.detect(voiced(0.002, seed=99), SR, room_rms=0.005)
    assert res["is_whisper"] is False
    assert abs(res["rms_db"]) < 6

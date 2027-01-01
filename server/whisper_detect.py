"""Fast acoustic whisper detection and LPC noise-excited whisperized speech synthesis."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from datetime import datetime
from typing import Any

import numpy as np

try:  # SciPy is installed in the runtime venv; keep a NumPy fallback for tests.
    from scipy.signal import butter, lfilter, sosfilt
except Exception:  # pragma: no cover - fallback path
    butter = None  # type: ignore[assignment]
    lfilter = None  # type: ignore[assignment]
    sosfilt = None  # type: ignore[assignment]

# Active-frame RMS of a normally spoken utterance at the Echo mic (about -38 dBFS; wake clips measured 0.002-0.01
# overall in production). The old fixed 0.05 was a close-talk level, so every Echo utterance looked "quiet".
COLD_START_RMS = 0.012
_BASELINE_RMS = COLD_START_RMS
# Whisper evidence flags: each of voicing, flatness and high-frequency tilt scores 0..1, and counts at this level.
_EVIDENCE_LEVEL = 0.5
# A whisper is never louder than the device's usual speaking level (a clap or door slam is flat and unvoiced too).
_MAX_WHISPER_DB = 0.0


def is_night_hint(now: datetime | None = None) -> bool:
    """Return True during quiet hours (21:30-06:30 local time)."""
    dt = now or datetime.now()
    minutes = dt.hour * 60 + dt.minute
    return minutes >= 21 * 60 + 30 or minutes < 6 * 60 + 30


def _as_float_signal(pcm16: np.ndarray) -> tuple[np.ndarray, bool, np.dtype]:
    arr = np.asarray(pcm16)
    orig_dtype = arr.dtype
    original_integer = arr.dtype.kind in {"i", "u"}
    if arr.ndim > 1:
        arr = arr.reshape(-1)
    if original_integer:
        scale = 32768.0 if arr.dtype.itemsize <= 2 else float(np.iinfo(arr.dtype).max)
        return arr.astype(np.float32) / scale, True, orig_dtype
    x = arr.astype(np.float32, copy=False)
    if x.size and float(np.max(np.abs(x))) > 1.5:
        x = x / 32768.0
    return x, False, orig_dtype


def detect_whisper(
    pcm16: np.ndarray,
    sample_rate: int = 16000,
    room_rms: float = 0.01,
    night_hint: bool = False,
    lux: float | None = None,
    *,
    baseline_rms: float | None = None,
    playback_active: bool = False,
) -> dict[str, Any]:
    """Detect whispered speech from a PCM16 utterance in a few milliseconds on CPU.

    Whispered speech has no glottal pitch period (low autocorrelation voicing),
    a noise-like spectrum (higher spectral flatness), stronger high-frequency
    energy relative to low frequencies, and lower RMS than conversational speech.
    The night/lux context lowers the confidence threshold slightly.

    Loudness is relative to `baseline_rms`, the device's usual speaking level (see `AdaptiveBaseline`).
    It only adds to the confidence: at least two of the three spectral cues (low voicing, flat spectrum,
    high-frequency tilt) must also be present before a clip can be called a whisper. While `playback_active`
    (music, TV or TTS in the room) nothing is reported as a whisper: the cues cannot tell it from the playback.
    """
    sr = int(sample_rate or 16000)
    x, _, _ = _as_float_signal(pcm16)
    frame_len = int(sr * 0.025)
    hop = int(sr * 0.010)
    nfft = 512
    night = bool(night_hint or (lux is not None and float(lux) < 5.0))
    threshold = 0.45 if night else 0.55
    empty = {
        "is_whisper": False,
        "confidence": 0.0,
        "voicing_ratio": 0.0,
        "spectral_flatness": 0.0,
        "hf_lf_ratio": 0.0,
        "rms_db": -60.0,
        "active_frames": 0,
        "threshold": threshold,
        "night_hint": night,
        "active_rms": 0.0,
        "baseline_rms": float(baseline_rms or COLD_START_RMS),
        "evidence": 0,
        "playback_active": bool(playback_active),
    }
    if x.size < frame_len or not np.isfinite(x).all():
        return empty

    frames = np.lib.stride_tricks.sliding_window_view(x, frame_len)[::hop]
    if frames.shape[0] == 0:
        return empty
    rms_per_frame = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
    # A caller's room estimate can sit above the Echo's real speech level; never ask for more than a third of
    # the clip's own 90th-percentile frame level.
    active_thresh = max(min(1.5 * float(room_rms or 0.01), 0.35 * float(np.percentile(rms_per_frame, 90))), 1e-4)
    active_mask = rms_per_frame > active_thresh
    if int(np.count_nonzero(active_mask)) < 3:
        # Quiet whispers can sit below the room RMS estimate; fall back to the
        # loudest quarter of frames rather than declaring silence unwhispered.
        peak = float(np.max(rms_per_frame))
        if peak <= 1e-4:
            return empty
        active_mask = rms_per_frame >= max(peak * 0.45, 1e-4)
    active = frames[active_mask]
    n_active = int(active.shape[0])
    if n_active < 2:
        return empty

    window = np.hamming(frame_len).astype(np.float32)
    windowed = active * window
    power = np.abs(np.fft.rfft(windowed, n=nfft, axis=1)) ** 2
    freqs = np.fft.rfftfreq(nfft, d=1.0 / sr)

    # Spectral flatness across 300-4000 Hz (geometric / arithmetic mean).
    flat_mask = (freqs >= 300.0) & (freqs <= 4000.0)
    p_flat = power[:, flat_mask] + 1e-12
    geomean = np.exp(np.mean(np.log(p_flat), axis=1))
    arithmean = np.mean(p_flat, axis=1) + 1e-12
    flatness = float(np.mean(np.clip(geomean / arithmean, 0.0, 1.0)))

    # High/low energy ratio: 1200-4000 Hz vs 120-700 Hz.
    hf_mask = (freqs >= 1200.0) & (freqs <= 4000.0)
    lf_mask = (freqs >= 120.0) & (freqs <= 700.0)
    hf_energy = np.sum(power[:, hf_mask], axis=1)
    lf_energy = np.sum(power[:, lf_mask], axis=1)
    hf_lf_ratio = float(np.mean(hf_energy / (lf_energy + 1e-12)))

    # Voicing: normalized autocorrelation peak in the 85-300 Hz pitch lag range.
    ac = np.fft.irfft(power, n=nfft, axis=1)
    lag_min = max(1, int(sr / 300.0))
    lag_max = min(frame_len - 1, int(sr / 85.0))
    if lag_max > lag_min:
        norm_ac = ac[:, lag_min : lag_max + 1] / (ac[:, :1] + 1e-12)
        peaks = np.max(norm_ac, axis=1)
        voicing_ratio = float(np.mean(peaks > 0.42))
    else:
        voicing_ratio = 0.0

    active_rms = float(np.sqrt(np.mean(active * active) + 1e-12))
    baseline = float(baseline_rms) if baseline_rms and baseline_rms > 0 else COLD_START_RMS
    rms_db = float(20.0 * np.log10(max(active_rms, 1e-6) / baseline))

    # Evidence scores in [0, 1].
    voicing_score = float(np.clip((0.30 - voicing_ratio) / 0.18, 0.0, 1.0))
    flatness_score = float(np.clip((flatness - 0.08) / 0.22, 0.0, 1.0))
    hf_score = float(np.clip((hf_lf_ratio - 0.35) / 0.65, 0.0, 1.0))
    quiet_score = float(np.clip((-rms_db - 1.0) / 12.0, 0.0, 1.0))
    confidence = (
        0.42 * voicing_score
        + 0.23 * flatness_score
        + 0.20 * hf_score
        + 0.15 * quiet_score
    )
    # Clearly voiced speech should never be misclassified from spectral tilt alone.
    if voicing_ratio > 0.35:
        confidence *= 0.72
    confidence = float(np.clip(confidence, 0.0, 1.0))
    evidence = sum(score >= _EVIDENCE_LEVEL for score in (voicing_score, flatness_score, hf_score))
    is_whisper = confidence >= threshold and evidence >= 2
    # Only a caller-supplied baseline is trusted enough to veto on loudness; the cold-start guess is a soft cue.
    if baseline_rms and rms_db > _MAX_WHISPER_DB:
        is_whisper = False
    # Music, a TV or Torva's own reply look exactly like breathy noise to these cues, and a whisper reply is spoken
    # at a fifth of the volume, so a false positive is inaudible over the music. A missed whisper costs far less.
    if playback_active:
        is_whisper = False

    return {
        "is_whisper": bool(is_whisper),
        "confidence": round(confidence, 4),
        "voicing_ratio": round(voicing_ratio, 4),
        "spectral_flatness": round(flatness, 4),
        "hf_lf_ratio": round(hf_lf_ratio, 4),
        "rms_db": round(rms_db, 2),
        "active_frames": n_active,
        "threshold": threshold,
        "night_hint": night,
        "active_rms": round(active_rms, 6),
        "baseline_rms": round(baseline, 6),
        "evidence": evidence,
        "playback_active": bool(playback_active),
    }


class AdaptiveBaseline:
    """A device's usual speaking level: the running median of recent utterance levels.

    Start from `COLD_START_RMS` and blend toward the observed median over the first few utterances. Whispers and
    utterances captured during playback are not fed back in, so a quiet room or loud music cannot drag the
    baseline into a place where normal speech looks loud (or whispers look normal).
    """

    def __init__(
        self, cold_start: float = COLD_START_RMS, window: int = 40, min_samples: int = 5, levels: Iterable[float] = ()
    ) -> None:
        self._cold = float(cold_start)
        self._levels: deque[float] = deque((float(v) for v in levels), maxlen=int(window))
        self._min = int(min_samples)

    @property
    def count(self) -> int:
        return len(self._levels)

    @property
    def levels(self) -> list[float]:
        return list(self._levels)

    @property
    def value(self) -> float:
        if not self._levels:
            return self._cold
        median = float(np.median(np.fromiter(self._levels, dtype=np.float64)))
        weight = min(1.0, len(self._levels) / self._min)
        return float(np.clip(weight * median + (1.0 - weight) * self._cold, 0.002, 0.1))

    def update(self, level: float) -> None:
        """Record one utterance's active-frame RMS; silence and non-finite values are ignored."""
        if np.isfinite(level) and level > 2e-4:
            self._levels.append(float(level))

    def detect(self, pcm16: np.ndarray, sample_rate: int = 16000, *, playback_active: bool = False, **kwargs: Any) -> dict[str, Any]:
        """`detect_whisper` against this baseline, then learn from the utterance when it was ordinary speech."""
        result = detect_whisper(pcm16, sample_rate, baseline_rms=self.value, playback_active=playback_active, **kwargs)
        if not playback_active and not result["is_whisper"] and result["active_frames"] >= 5:
            self.update(result["active_rms"])
        return result


def _levinson_durbin(r: np.ndarray, order: int) -> tuple[np.ndarray, float]:
    """Fit order-p LPC coefficients by Levinson-Durbin recursion."""
    p = int(order)
    a = np.zeros(p + 1, dtype=np.float64)
    a[0] = 1.0
    if r.size < p + 1 or r[0] <= 1e-12:
        return a.astype(np.float32), 0.0
    e = float(r[0])
    for i in range(1, p + 1):
        acc = float(r[i])
        for j in range(1, i):
            acc += float(a[j]) * float(r[i - j])
        k = -acc / max(e, 1e-12)
        if not np.isfinite(k):
            break
        k = float(np.clip(k, -0.999, 0.999))
        prev = a.copy()
        a[i] = k
        for j in range(1, i):
            a[j] = prev[j] + k * prev[i - j]
        e *= max(1e-9, 1.0 - k * k)
    return a.astype(np.float32), float(max(e, 0.0))


def _synthesize_whisper_frames(frames: np.ndarray, frame_len: int, hop: int) -> np.ndarray:
    """Excite per-frame all-pole LPC filters with white noise (no pitch pulses)."""
    rng = np.random.default_rng(20261217)
    out_len = frames.shape[0] * hop + frame_len
    raw = np.zeros(out_len, dtype=np.float32)
    norm = np.zeros(out_len, dtype=np.float32)
    syn_win = np.hamming(frame_len).astype(np.float32)
    order = 16
    for i in range(frames.shape[0]):
        frame = frames[i].astype(np.float64)
        frame = frame - float(np.mean(frame))
        r = np.correlate(frame, frame, mode="full")[frame_len - 1 : frame_len + order]
        a, err = _levinson_durbin(r, order)
        residual_rms = float(np.sqrt(max(err / max(frame_len, 1), 1e-12)))
        noise = rng.normal(0.0, 1.0, frame_len)
        if lfilter is not None:
            excited = lfilter([1.0], a.astype(np.float64), noise)
        else:  # pragma: no cover - fallback path
            excited = noise
        if not np.isfinite(excited).all():
            excited = noise
        # Preserve frame energy while avoiding boundary clicks.
        cur_rms = float(np.sqrt(np.mean(excited * excited) + 1e-12))
        target_rms = max(residual_rms, float(np.sqrt(np.mean(frame * frame) + 1e-12)) * 0.15, 1e-4)
        excited = excited * (target_rms / max(cur_rms, 1e-9))
        excited = np.clip(excited, -4.0, 4.0).astype(np.float32)
        start = i * hop
        raw[start : start + frame_len] += excited * syn_win
        norm[start : start + frame_len] += syn_win * syn_win
    norm = np.maximum(norm, 1e-3)
    return raw / norm


def _highpass_300(audio: np.ndarray, sr: int) -> np.ndarray:
    if butter is not None and sosfilt is not None:
        cutoff = min(300.0, (sr * 0.45))
        try:
            sos = butter(4, cutoff, btype="highpass", fs=sr, output="sos")
            return sosfilt(sos, audio).astype(np.float32)
        except Exception:
            pass
    spec = np.fft.rfft(audio)
    freqs = np.fft.rfftfreq(audio.size, d=1.0 / sr)
    spec[freqs < 300.0] *= 0.0
    return np.fft.irfft(spec, n=audio.size).astype(np.float32)


def _soft_compress(x: np.ndarray, sr: int) -> np.ndarray:
    """Gentle RMS envelope compression to keep whisper levels even and clear."""
    env_len = max(1, int(sr * 0.02))
    kernel = np.ones(env_len, dtype=np.float32) / float(env_len)
    env = np.sqrt(np.convolve(x * x, kernel, mode="same") + 1e-12)
    knee = 0.16
    gain = np.ones_like(env)
    over = env > knee
    gain[over] = (knee + (env[over] - knee) * 0.55) / env[over]
    return (x * gain).astype(np.float32)


def whisperize_wav(audio: np.ndarray, sr: int = 24000) -> np.ndarray:
    """Convert normally voiced speech into an LPC noise-excited whisper signal.

    Fits order-16 LPC coefficients per 25 ms Hamming frame (10 ms hop), re-excites
    the all-pole filter with white noise, blends 75% whisper excitation with 25%
    300 Hz high-passed original speech for intelligibility, applies gentle
    compression, and scales the result by -10 dB. Preserves length and dtype.
    """
    x, original_integer, orig_dtype = _as_float_signal(audio)
    n = int(x.size)
    if n == 0:
        return np.asarray(audio).copy()
    rate = int(sr or 24000)
    frame_len = max(32, int(rate * 0.025))
    hop = max(16, int(rate * 0.010))
    pad = frame_len + hop
    padded = np.pad(x, (0, pad), mode="constant")
    n_frames = max(1, 1 + (padded.size - frame_len) // hop)
    # Build 25 ms frames on a 10 ms hop (explicit hop slicing).
    idx = np.arange(0, min(padded.size - frame_len + 1, n_frames * hop), hop)
    frames = padded[idx[:, None] + np.arange(frame_len)[None, :]]

    whisper = _synthesize_whisper_frames(frames, frame_len, hop)[:n]
    hp = _highpass_300(x, rate)
    if hp.size < n:
        hp = np.pad(hp, (0, n - hp.size))
    hp = hp[:n]

    # Match whisper energy to the original so the blend stays consistent.
    orig_rms = float(np.sqrt(np.mean(x * x) + 1e-12))
    wh_rms = float(np.sqrt(np.mean(whisper * whisper) + 1e-12))
    whisper = whisper * (orig_rms / max(wh_rms, 1e-6))
    y = 0.75 * whisper + 0.25 * hp
    y = _soft_compress(y, rate)
    y = y * (10.0 ** (-10.0 / 20.0))  # -10 dB
    y = np.nan_to_num(y, nan=0.0, posinf=0.0, neginf=0.0)
    peak = float(np.max(np.abs(y))) if y.size else 0.0
    if peak > 0.98:
        y = y * (0.98 / peak)
    if original_integer:
        return np.clip(y * 32767.0, -32768, 32767).astype(orig_dtype if orig_dtype.kind in {"i", "u"} else np.int16)
    return y.astype(np.float32)

"""Input conditioning for speech recognition: make a quiet far-field mic clip look like normal speech.

The Echo Show 5 mic delivers speech at about -40 to -50 dBFS RMS (0.002 to 0.01). Whisper was trained on
speech near -20 dBFS and drops words on very quiet input, so every clip goes through the same chain before
transcription: DC removal, a gentle 80 Hz high-pass (rumble, fan, desk thud), one static gain that brings
the speech frames to a target RMS (capped, so a clip of pure room noise is not blown up), and a soft limiter
so the gain can never clip. Pure numpy; about 2 ms for a 3 s clip.
"""

from __future__ import annotations

import io
import wave
from dataclasses import dataclass

import numpy as np

TARGET_RMS_DBFS = -20.0
MAX_GAIN_DB = 30.0
HIGHPASS_HZ = 80.0
# Below this speech-frame RMS (about -68 dBFS, a few LSBs of PCM16) there is nothing to recover: it is a
# silent or dead-mic clip, and amplifying it only manufactures noise for Whisper to hallucinate on.
SILENCE_RMS = 4e-4
# Output never exceeds this; the limiter eases into it instead of hard clipping.
_LIMIT = 0.97
_KNEE = 0.80
_FRAME_S = 0.020


@dataclass(frozen=True)
class ConditionInfo:
    applied: bool
    in_rms: float
    out_rms: float
    gain_db: float


def _highpass(x: np.ndarray, sample_rate: int, cutoff_hz: float) -> np.ndarray:
    """Zero-phase 2nd-order Butterworth high-pass applied in the frequency domain."""
    n = x.size
    # Zero padding keeps the circular FFT convolution from wrapping the tail onto the head.
    nfft = 1 << int(np.ceil(np.log2(n + 4096)))
    spec = np.fft.rfft(x, n=nfft)
    freqs = np.fft.rfftfreq(nfft, d=1.0 / sample_rate)
    ratio = np.maximum(freqs, 1e-3) / cutoff_hz
    # |H| of a 2nd-order Butterworth high-pass: r^2 / sqrt(1 + r^4). DC bin becomes exactly zero.
    gain = ratio**2 / np.sqrt(1.0 + ratio**4)
    return np.fft.irfft(spec * gain, n=nfft)[:n].astype(np.float32)


def _speech_rms(x: np.ndarray, sample_rate: int) -> float:
    """RMS over the louder frames only, so leading and trailing silence does not drag the gain up."""
    frame = max(1, int(sample_rate * _FRAME_S))
    usable = (x.size // frame) * frame
    if usable < frame:
        return float(np.sqrt(np.mean(np.square(x)))) if x.size else 0.0
    frames = x[:usable].reshape(-1, frame)
    energy = np.mean(np.square(frames), axis=1)
    # Frames within 12 dB of the loud end (90th percentile) count as speech.
    cutoff = float(np.percentile(energy, 90)) * 0.063
    loud = energy[energy >= cutoff]
    return float(np.sqrt(np.mean(loud))) if loud.size else 0.0


def _soft_limit(x: np.ndarray) -> np.ndarray:
    """Identity below the knee, tanh shoulder above it; |y| stays below _LIMIT."""
    ax = np.abs(x)
    over = ax > _KNEE
    if not np.any(over):
        return x
    y = x.copy()
    room = _LIMIT - _KNEE
    y[over] = np.sign(x[over]) * (_KNEE + room * np.tanh((ax[over] - _KNEE) / room))
    return y


def condition_with_info(
    samples: np.ndarray,
    sample_rate: int = 16000,
    *,
    target_rms_dbfs: float = TARGET_RMS_DBFS,
    max_gain_db: float = MAX_GAIN_DB,
    highpass_hz: float = HIGHPASS_HZ,
) -> tuple[np.ndarray, ConditionInfo]:
    """Condition float samples in [-1, 1]. Silence and non-finite input come back unchanged."""
    x = np.asarray(samples, dtype=np.float32).reshape(-1)
    if x.size == 0 or not np.isfinite(x).all():
        return x, ConditionInfo(False, 0.0, 0.0, 0.0)
    y = x - float(np.mean(x))
    if highpass_hz > 0 and y.size >= 64:
        y = _highpass(y, int(sample_rate), float(highpass_hz))
    rms = _speech_rms(y, int(sample_rate))
    if rms < SILENCE_RMS:
        return x, ConditionInfo(False, rms, rms, 0.0)
    target = 10.0 ** (target_rms_dbfs / 20.0)
    # Louder-than-target input is left at its level; only the limiter may touch its peaks.
    gain = float(np.clip(target / rms, 1.0, 10.0 ** (max_gain_db / 20.0)))
    y = _soft_limit(y * gain).astype(np.float32)
    out_rms = _speech_rms(y, int(sample_rate))
    return y, ConditionInfo(True, rms, out_rms, 20.0 * float(np.log10(gain)))


def condition(samples: np.ndarray, sample_rate: int = 16000, **kwargs: float) -> np.ndarray:
    """Float samples in, conditioned float32 samples out (see `condition_with_info`)."""
    return condition_with_info(samples, sample_rate, **kwargs)[0]


def condition_pcm16(pcm: bytes, sample_rate: int = 16000) -> bytes:
    """Raw little-endian PCM16 bytes in, conditioned PCM16 bytes out (same length)."""
    usable = len(pcm) - (len(pcm) % 2)
    if usable <= 0:
        return pcm
    x = np.frombuffer(pcm[:usable], dtype=np.int16).astype(np.float32) / 32768.0
    y, info = condition_with_info(x, sample_rate)
    if not info.applied:
        return pcm
    return (np.clip(y, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes() + pcm[usable:]


def condition_wav(wav_bytes: bytes) -> bytes:
    """WAV bytes (mono or stereo PCM16) in, mono PCM16 WAV bytes out."""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        channels, rate, width, frames = wf.getnchannels(), wf.getframerate(), wf.getsampwidth(), wf.readframes(wf.getnframes())
    if width != 2:
        raise ValueError(f"Unsupported WAV sample width: {width}")
    pcm = np.frombuffer(frames, dtype=np.int16)
    if channels > 1:
        pcm = pcm.reshape(-1, channels).mean(axis=1).astype(np.int16)
    out = condition_pcm16(pcm.tobytes(), rate)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(out)
    return buf.getvalue()

"""Acoustic echo cancellation for the Echo Show mic stream.

The Echo ROM exposes no platform echo canceller, so while music or Torva's own voice plays from its
speaker the mic hears it and both the wake word and speech recognition suffer. The server, however,
knows what the speaker is playing: TTS chunks are synthesised here, and music is a server-queued track
whose position the display reports. This module turns that knowledge into a reference signal and runs a
classic adaptive echo canceller on the mic stream before it reaches the wake detector and the collector.

Pieces (numpy only, no extra dependencies):

- `EchoFilter`: two-path partitioned-block frequency-domain NLMS (20 ms blocks, 20 partitions = 400 ms
  tail), double-talk freeze, and a hard fail-safe (output falls back to the raw mic block).
- `gcc_phat`: delay estimate between mic and reference over a window, lag range 0 to 1.5 s.
- `MusicSource` / `TtsSource` / `EchoReference`: render what the speaker is (intended to be) playing on the
  mic's clock, from player_state reports and from the WAV chunks the server sends.
- `EchoStream`: per-device glue: clocks, delay compensation, ERLE statistics, session log line.
- `AecManager`: per-pipeline registry, fed by the websocket send path and the local player.

Nothing here sees the room: all performance claims need measuring on the real device.
"""
from __future__ import annotations

import asyncio
import io
import logging
import math
import os
import time
import wave
from collections import deque
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import numpy as np

logger = logging.getLogger("torva.aec")

SR = 16000
BLOCK = 320  # 20 ms, the frame size the Echo sends
_EPS = 1e-12
_S16 = 32768.0


# ---------------------------------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------------------------------
def _env_bool(name: str) -> bool | None:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return None
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class AecConfig:
    enabled: bool = True
    tail_ms: int = 400  # adaptive filter span, multiple of 20 ms
    margin_ms: int = 60  # filter starts this long before the estimated bulk delay
    mu: float = 0.8  # NLMS step size
    max_delay_ms: int = 1500
    delay_window_s: float = 1.6
    delay_interval_s: float = 0.5
    min_confidence: float = 6.0  # GCC-PHAT peak over noise floor
    default_music_delay_ms: int = 250
    default_tts_delay_ms: int = 200
    duck_level: float = 0.2  # ui-src/player.js DUCK_LEVEL
    unduck_delay_s: float = 0.7  # ui-src/player.js UNDUCK_DELAY_MS
    early_duck: bool = False  # send a `duck` frame at wake-candidate time; off by default
    music_reference: bool = True
    max_track_minutes: float = 15.0
    track_cache: int = 3
    log_sessions: bool = True

    @classmethod
    def from_config(cls, cfg: dict[str, Any] | None, env: bool = True) -> "AecConfig":
        raw = ((cfg or {}).get("audio") or {}).get("aec") or {}
        defaults = cls()
        values: dict[str, Any] = {}
        for name in cls.__dataclass_fields__:
            if name in raw and raw[name] is not None:
                values[name] = type(getattr(defaults, name))(raw[name])
        override = _env_bool("TORVA_AEC_ENABLED") if env else None
        if override is not None:
            values["enabled"] = override
        out = cls(**values)
        if out.tail_ms < 250:
            raise ValueError("audio.aec.tail_ms must be at least 250")
        return out

    @property
    def partitions(self) -> int:
        return max(1, int(round(self.tail_ms / 20.0)))


# ---------------------------------------------------------------------------------------------------
# helpers: rings, resampling, decoding
# ---------------------------------------------------------------------------------------------------
class SampleRing:
    """Append-only float32 ring with O(1) amortised append and zero-padded tail reads."""

    def __init__(self, capacity: int) -> None:
        self.cap = int(capacity)
        self.buf = np.zeros(self.cap * 2, dtype=np.float32)
        self.pos = 0
        self.total = 0

    def clear(self) -> None:
        self.pos = 0
        self.total = 0

    def append(self, a: np.ndarray) -> None:
        k = len(a)
        if k >= self.cap:
            a = a[-self.cap :]
            k = self.cap
        if self.pos + k > len(self.buf):
            self.buf[: self.cap] = self.buf[self.pos - self.cap : self.pos]
            self.pos = self.cap
        self.buf[self.pos : self.pos + k] = a
        self.pos += k
        self.total += k

    def tail(self, n: int, offset: int = 0) -> np.ndarray:
        """Samples [total-offset-n, total-offset); anything older than the ring (or the start) reads as zeros."""
        out = np.zeros(n, dtype=np.float32)
        end = self.pos - offset
        start = end - n
        lo = max(start, self.pos - min(self.total, self.cap))
        if end > lo:
            out[lo - start : lo - start + (end - lo)] = self.buf[lo:end]
        return out


def resample_to_16k(x: np.ndarray, rate: int) -> np.ndarray:
    """Mono float32 at `rate` to 16 kHz. scipy polyphase when present, otherwise FFT resampling."""
    if rate == SR or len(x) == 0:
        return x.astype(np.float32, copy=False)
    try:
        from scipy.signal import resample_poly

        g = math.gcd(SR, rate)
        return resample_poly(x, SR // g, rate // g).astype(np.float32)
    except ImportError:
        n_out = int(round(len(x) * SR / rate))
        spec = np.fft.rfft(x.astype(np.float64))
        keep = n_out // 2 + 1
        spec = spec[:keep] if keep <= len(spec) else np.concatenate((spec, np.zeros(keep - len(spec), spec.dtype)))
        return (np.fft.irfft(spec, n=n_out) * (n_out / len(x))).astype(np.float32)


def decode_wav_16k(wav_bytes: bytes) -> np.ndarray | None:
    """Decode a PCM16 WAV chunk (any rate, mono or stereo) to 16 kHz mono float32 in [-1, 1]."""
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            if wf.getsampwidth() != 2:
                return None
            rate, ch = wf.getframerate(), wf.getnchannels()
            raw = wf.readframes(wf.getnframes())
    except (wave.Error, EOFError):
        return None
    arr = np.frombuffer(raw[: len(raw) - len(raw) % (2 * ch)], dtype=np.int16).astype(np.float32) / _S16
    if ch > 1:
        arr = arr.reshape(-1, ch).mean(axis=1)
    return resample_to_16k(arr, rate)


def decode_track_16k(data: bytes, max_seconds: float) -> np.ndarray | None:
    """Decode a whole music file to 16 kHz mono int16, or None when no available decoder understands it.

    PCM16 WAV needs nothing; otherwise soundfile (libsndfile: MP3, FLAC, OGG) first, then PyAV for containers
    libsndfile lacks (AAC, M4A, Opus).
    """
    if data[:4] == b"RIFF":
        mono = decode_wav_16k(data)
        if mono is not None:
            return np.clip(mono[: int(max_seconds * SR)] * _S16, -32768, 32767).astype(np.int16)
    try:
        import soundfile as sf

        with sf.SoundFile(io.BytesIO(data)) as f:
            frames = min(len(f), int(max_seconds * f.samplerate))
            audio = f.read(frames, dtype="float32", always_2d=True)
            rate = int(f.samplerate)
        mono = audio.mean(axis=1) if audio.shape[1] > 1 else audio[:, 0]
        del audio
        out = resample_to_16k(mono, rate)
        return np.clip(out * _S16, -32768, 32767).astype(np.int16)
    except Exception as exc:  # RuntimeError for unknown formats, ImportError when absent
        logger.info("aec: soundfile could not decode track (%s); trying PyAV", exc)
    try:
        import av

        container = av.open(io.BytesIO(data))
        stream = container.streams.audio[0]
        resampler = av.AudioResampler(format="s16", layout="mono", rate=SR)
        parts: list[np.ndarray] = []
        have = 0
        limit = int(max_seconds * SR)
        for frame in container.decode(stream):
            out = resampler.resample(frame)
            for fr in out if isinstance(out, list) else [out]:
                if fr is None:
                    continue
                a = fr.to_ndarray().reshape(-1).astype(np.int16)
                parts.append(a)
                have += len(a)
            if have >= limit:
                break
        container.close()
        if not parts:
            return None
        return np.concatenate(parts)[:limit]
    except Exception as exc:
        logger.warning("aec: no decoder for this track (%s); echo cancellation of music disabled for it", exc)
        return None


# ---------------------------------------------------------------------------------------------------
# adaptive filter
# ---------------------------------------------------------------------------------------------------
class EchoFilter:
    """Two-path partitioned-block frequency-domain NLMS echo canceller.

    A background filter adapts aggressively; a foreground filter produces the output and only takes the
    background weights when they measurably do better. Adaptation freezes on double talk (the residual
    suddenly rises relative to its long-run level) and, before the filter has converged, is scaled by how
    much of the mic the delay estimator says is explained by the reference.
    """

    def __init__(self, partitions: int = 24, block: int = BLOCK, mu: float = 0.7) -> None:
        self.P = int(partitions)
        self.B = int(block)
        self.K = self.B + 1
        self.mu = float(mu)
        self.dt_enabled = True
        self.pn_alpha = 0.8  # weight of the previous blocks' power in the NLMS normaliser (tames percussive bursts)
        self.leak = 0.0  # per-block weight leakage while adapting (cost ERLE in tests, so off)
        self.resets = 0
        self.reset()

    def reset(self, count: bool = False) -> None:
        P, K, B = self.P, self.K, self.B
        self.x_prev = np.zeros(B, dtype=np.float32)
        self.X = np.zeros((P, K), dtype=np.complex64)
        self.Wf = np.zeros((P, K), dtype=np.complex64)
        self.Wb = np.zeros((P, K), dtype=np.complex64)
        self.s_d = self.s_ef = self.s_eb = 0.0
        self.pn_s = np.zeros(self.K, dtype=np.float32)
        self.r_slow = 1.0
        self.dt_hold = 0
        self.dt_run = 0
        self.div_run = 0
        self.copies = 0
        if count:
            self.resets += 1

    def restart(self) -> None:
        """A new playback session: forget signal history but keep the learned echo path (it is the same speaker)."""
        self.x_prev = np.zeros(self.B, dtype=np.float32)
        self.X[:] = 0
        self.s_d = self.s_ef = self.s_eb = 0.0
        self.r_slow = max(self.r_slow, 0.5)  # not trusted until it has been seen to work again
        self.dt_hold = self.dt_run = self.div_run = 0

    def set_history(self, blocks: list[np.ndarray]) -> None:
        """Replace the reference history. `blocks[j]` is the aligned reference block j+1 blocks before the next one
        (P+1 blocks); used after the alignment moved, so old and new alignment are not mixed in the filter."""
        if len(blocks) < self.P + 1:
            raise ValueError("set_history needs P+1 blocks")
        self.x_prev = blocks[0].astype(np.float32)
        for p in range(self.P):
            self.X[p] = np.fft.rfft(np.concatenate((blocks[p + 1], blocks[p])).astype(np.float32))

    def seed(self, tap: int, gain: float) -> None:
        """Start from a single-tap path (direct echo at `tap` samples into the filter) instead of silence."""
        self.Wf[:] = 0
        self.Wb[:] = 0
        tap = int(min(max(tap, 0), self.B * self.P - 1))
        w = np.zeros((self.P, 2 * self.B), dtype=np.float32)
        w[tap // self.B, tap % self.B] = float(np.clip(gain, -4.0, 4.0))
        self.Wf = np.fft.rfft(w, axis=1).astype(np.complex64)
        self.Wb = self.Wf.copy()

    def scale(self, factor: float) -> None:
        """The reference now reaches the mic at a different level (another source): rescale the learned path."""
        factor = float(np.clip(factor, 0.05, 20.0))
        self.Wf *= factor
        self.Wb *= factor

    def process(
        self, d: np.ndarray, x: np.ndarray, echo_frac: float = 1.0, bypass: bool = False, freeze: bool = False
    ) -> tuple[np.ndarray, dict[str, Any]]:
        """One block. `d` mic, `x` aligned reference (float32, BLOCK samples). Returns (output, info).

        `bypass` keeps the reference history current but returns the mic untouched and learns nothing (used while
        the reference timing is not known well enough to trust). `freeze` cancels with the current weights but does
        not adapt (the mic holds a sound the reference does not describe).
        """
        B = self.B
        info: dict[str, Any] = {"dt": False, "adapted": False, "failsafe": False, "diverged": False}
        xx = np.concatenate((self.x_prev, x))
        self.x_prev = x.copy()
        self.X[1:] = self.X[:-1]
        self.X[0] = np.fft.rfft(xx)
        if bypass:
            return d, info

        yf = np.fft.irfft((self.Wf * self.X).sum(axis=0), 2 * B)[B:]
        yb = np.fft.irfft((self.Wb * self.X).sum(axis=0), 2 * B)[B:]
        ef = d - yf
        eb = d - yb
        if not (np.isfinite(ef).all() and np.isfinite(eb).all()):
            self.reset(count=True)
            info.update(failsafe=True, diverged=True)
            return d, info

        pd = float(d @ d) / B
        pef = float(ef @ ef) / B
        peb = float(eb @ eb) / B
        info.update(pd=pd, pe=pef)
        a = 0.8
        self.s_d = a * self.s_d + (1 - a) * pd
        self.s_ef = a * self.s_ef + (1 - a) * pef
        self.s_eb = a * self.s_eb + (1 - a) * peb

        Pn = (self.X.real**2 + self.X.imag**2).sum(axis=0)
        pn_mean = float(Pn.mean())
        ref_live = pn_mean / (2.0 * B * self.P) > 1e-8  # tail energy above about -80 dBFS
        mic_live = self.s_d > 1e-9
        if not ref_live or not mic_live:
            return d, info  # nothing to cancel (or to learn from)

        # Residual-to-mic ratios only mean something while the mic carries real signal (above about -60 dBFS);
        # in the gaps of speech or music they compare noise with noise.
        echo_present = self.s_d > 1e-6
        ratio_b = min(2.0, self.s_eb / (self.s_d + _EPS))
        converged = self.r_slow < 0.35
        if converged and echo_present:
            thr = min(0.6, max(0.06, 3.5 * self.r_slow))
            dt = self.dt_enabled and ratio_b > thr
        else:
            dt = False
        if dt and self.dt_run > 75 and echo_frac > 0.3:
            # Long "double talk" that the reference still explains: the echo path moved, it is not speech.
            dt = False
            self.r_slow = 0.5
            self.dt_hold = 0
        if dt:
            self.dt_hold = 8
            self.dt_run += 1
        else:
            self.dt_run = 0
            if echo_present:
                self.r_slow += 0.02 * (ratio_b - self.r_slow)
        frozen = self.dt_hold > 0 or freeze
        if self.dt_hold > 0 and not dt:
            self.dt_hold -= 1
        info["dt"] = self.dt_hold > 0 or dt
        info["frozen"] = freeze

        mu = self.mu
        if frozen:
            mu = 0.0
            if self.dt_run > 75:  # 1.5 s of "double talk": the echo path probably changed, creep along
                mu = 0.1 * self.mu
        elif not converged:
            mu *= min(1.0, max(0.1, echo_frac / 0.25))
        if mu > 0.0:
            E = np.fft.rfft(np.concatenate((np.zeros(B, dtype=np.float32), eb)))
            self.pn_s = self.pn_alpha * self.pn_s + (1.0 - self.pn_alpha) * Pn
            # Never below the instantaneous power (a loud onset must not get an oversized step), but decaying
            # slowly so quiet valleys in the music do not turn the step size up.
            Pn_reg = np.maximum(self.pn_s, Pn) + (0.002 * pn_mean + 2.0 * B * self.P * 1e-9)
            # Leakage: bins the current reference barely excites decay to zero instead of drifting to noise, so a
            # different source (speech after music) cannot meet wildly wrong gains there.
            self.Wb *= np.float32(1.0 - self.leak)
            self.Wb += (mu * np.conj(self.X) * (E / Pn_reg)).astype(np.complex64)
            w = np.fft.irfft(self.Wb, 2 * B, axis=1)
            w[:, B:] = 0.0
            self.Wb = np.fft.rfft(w, axis=1).astype(np.complex64)
            info["adapted"] = True

        if not frozen:
            if self.s_eb < 0.7 * self.s_ef:
                self.Wf = self.Wb.copy()
                self.copies += 1
            elif self.s_eb > 4.0 * self.s_ef:
                self.Wb = self.Wf.copy()  # the fast filter wandered off; start over from the safe one

        # Fail-safe: never hand downstream something louder than what came in, and give up on divergence.
        if echo_present and not freeze and self.s_ef > 2.0 * self.s_d:
            self.div_run += 1
        else:
            self.div_run = 0
        if self.div_run >= 15:
            self.reset(count=True)
            info.update(failsafe=True, diverged=True)
            return d, info
        if pef > 1.25 * pd + 1e-10:
            info["failsafe"] = True
            return d, info
        return ef, info

    def shift(self, delta: int) -> None:
        """The reference delay grew by `delta` samples (negative: shrank): move the learned taps with it."""
        B, P = self.B, self.P
        length = B * P
        delta = int(delta)
        if delta == 0 or abs(delta) >= length:
            self.Wf[:] = 0
            self.Wb[:] = 0
            return
        for name in ("Wf", "Wb"):
            W = getattr(self, name)
            taps = np.fft.irfft(W, 2 * B, axis=1)[:, :B].reshape(-1)
            moved = np.zeros_like(taps)
            if delta > 0:
                moved[: length - delta] = taps[delta:]
            else:
                moved[-delta:] = taps[: length + delta]
            w = np.zeros((P, 2 * B), dtype=np.float32)
            w[:, :B] = moved.reshape(P, B)
            setattr(self, name, np.fft.rfft(w, axis=1).astype(np.complex64))


# ---------------------------------------------------------------------------------------------------
# delay estimation
# ---------------------------------------------------------------------------------------------------
def gcc_phat(mic: np.ndarray, ref: np.ndarray, max_lag: int) -> tuple[int, float, float, float]:
    """Delay of the echo of `ref` inside `mic`, in samples at 16 kHz.

    `ref` must be `max_lag` samples longer than `mic` at the front: ref[n + max_lag - lag] lines up with mic[n].
    Returns (lag, confidence, rho2, gain): peak over the correlation noise floor, the squared normalised
    correlation at the lag (how much of the mic the reference explains) and the least-squares gain. PHAT
    weighting makes the peak independent of reference level and robust to spectral colouring.
    """
    m = 0.5 * (mic[0::2] + mic[1::2])
    r = 0.5 * (ref[0::2] + ref[1::2])
    ml = max_lag // 2
    n = len(m)
    r = r[len(r) - (n + ml) :] if len(r) >= n + ml else np.concatenate((np.zeros(n + ml - len(r), np.float32), r))
    nfft = 1 << int(math.ceil(math.log2(len(r) + n)))
    M = np.fft.rfft(m, nfft)
    R = np.fft.rfft(r, nfft)
    C = M * np.conj(R)
    mag = np.abs(C)
    freqs = np.fft.rfftfreq(nfft, 1.0 / (SR / 2))
    band = (freqs >= 200.0) & (freqs <= 3600.0)
    W = np.where(band, 1.0 / (mag + 1e-3 * float(mag[band].mean() + _EPS)), 0.0)
    cc = np.fft.irfft(C * W, nfft)
    seg = np.concatenate((cc[nfft - ml :], cc[:1]))  # index i is lag i (at 8 kHz)
    seg = seg[: ml + 1]
    k = int(np.argmax(seg))
    peak = float(seg[k])
    mask = np.ones(len(seg), dtype=bool)
    mask[max(0, k - 24) : k + 25] = False
    floor = float(np.sqrt(np.mean(seg[mask] ** 2))) if mask.any() else float(np.std(seg))

    nn = len(mic)
    em = float(mic @ mic)

    def at_lag(lag: int) -> tuple[float, float]:
        """(squared normalised correlation, least-squares gain) of mic against the reference delayed by `lag`."""
        if lag < 0 or len(ref) < nn + lag:
            return 0.0, 1.0
        s = ref[len(ref) - nn - lag : len(ref) - lag]
        er, cross = float(s @ s), float(mic @ s)
        if em <= _EPS or er <= _EPS:
            return 0.0, 1.0
        return cross * cross / (em * er), cross / er

    # Voiced speech makes the PHAT surface a comb with a tooth per pitch period; the true tooth is the one whose
    # delayed reference explains the mic best, so judge the strongest few by the time-domain fit.
    best = (-1.0, 0, 1.0)
    maxima = np.nonzero((seg[1:-1] >= seg[:-2]) & (seg[1:-1] >= seg[2:]))[0] + 1
    for idx in maxima[np.argsort(seg[maxima])[::-1][:6]]:
        idx = int(idx)
        if seg[idx] < 0.4 * peak:
            continue
        y0, y1, y2 = float(seg[idx - 1]), float(seg[idx]), float(seg[idx + 1])  # parabolic refinement
        den = y0 - 2 * y1 + y2
        frac = float(np.clip(0.5 * (y0 - y2) / den, -0.5, 0.5)) if abs(den) > _EPS else 0.0
        guess = int(round((idx + frac) * 2))
        for lag in range(max(0, guess - 3), min(max_lag, guess + 3) + 1):  # sample-accurate at the full rate
            rho2, gain = at_lag(lag)
            if rho2 > best[0]:
                best = (rho2, lag, gain)
    rho2, lag, gain = best
    if rho2 < 0.0:
        return 0, 0.0, 0.0, 1.0
    chosen = int(np.clip(lag // 2, 0, len(seg) - 1))
    conf = float(seg[max(0, chosen - 1) : chosen + 2].max()) / (floor + _EPS)
    return lag, conf, rho2, gain


# ---------------------------------------------------------------------------------------------------
# reference sources
# ---------------------------------------------------------------------------------------------------
class MusicSource:
    """What the display's <audio> element is playing, rebuilt from player_state reports.

    The track samples come from the server's own copy of the file. The play position is anchored to the most
    reliable (lowest-latency) report and then free-runs at exactly the mic's block rate; the delay estimator
    absorbs the constant offsets (report latency, output buffer, room).
    """

    name = "music"
    _RESYNC_S = 0.04
    _CREEP = 2e-4  # seconds of clock drift allowance per second

    def __init__(self, duck_level: float = 0.2, unduck_delay_s: float = 0.7) -> None:
        self.duck_level = duck_level
        self.unduck_delay_s = unduck_delay_s
        self.item_id: str | None = None
        self.track: np.ndarray | None = None
        self.playing = False
        self.volume = 1.0
        self.offset: float | None = None  # wall time minus position: pos(t) = t - offset
        self._offset_at = 0.0
        self._cursor: int | None = None  # next track sample to render
        self._gain_from = 1.0
        self._gain_to = 1.0
        self._gain_t = 0.0

    # -- events -----------------------------------------------------------------------------------
    def on_load(self, item_id: str | None) -> None:
        self.item_id = str(item_id) if item_id else None
        self.track = None
        self.playing = False
        self.offset = None
        self._cursor = None

    def set_track(self, item_id: str, samples: np.ndarray | None) -> None:
        if self.item_id == str(item_id):
            self.track = samples

    def on_stop(self) -> None:
        self.playing = False
        self.item_id = None
        self.track = None
        self.offset = None
        self._cursor = None

    def on_seek(self, position: float, now: float) -> None:
        if self.playing:
            self.offset = now - position
            self._offset_at = now
            self._cursor = None

    def set_volume(self, level: float) -> None:
        self.volume = float(min(1.0, max(0.0, level)))

    def on_state(self, msg: dict[str, Any], now: float) -> None:
        """A `player_state` report: status, position (s) and item id as the display sees them."""
        item = msg.get("item_id")
        if self.item_id is None or (item is not None and str(item) != self.item_id):
            return  # nothing loaded, or a late report about a previous track
        status = str(msg.get("status") or "")
        if status != "playing":
            if status in {"paused", "idle", "loading"}:
                self.playing = False
            return
        try:
            pos = float(msg.get("position") or 0.0)
        except (TypeError, ValueError):
            return
        cand = now - pos
        if self.offset is None or abs(cand - self.offset) > 0.35:
            self.offset = cand  # first report, or a seek / track change
            self._cursor = None
        else:
            # The least-delayed report is the truest; creep up so real clock drift is followed.
            self.offset = min(self.offset + self._CREEP * max(0.0, now - self._offset_at), cand)
        self._offset_at = now
        self.playing = True

    def set_duck(self, on: bool, now: float) -> None:
        """Mirror ui-src/player.js: duck to min(volume, DUCK_LEVEL) at once, restore after UNDUCK_DELAY_MS."""
        target = min(1.0, self.duck_level / max(self.volume, 1e-3)) if on else 1.0
        when = now if on else now + self.unduck_delay_s
        self._gain_from = self._gain_at(when)
        self._gain_to = target
        self._gain_t = when

    def _gain_at(self, t: float) -> float:
        k = min(1.0, max(0.0, (t - self._gain_t) / 0.04))
        return self._gain_from + (self._gain_to - self._gain_from) * k

    # -- rendering --------------------------------------------------------------------------------
    @property
    def ready(self) -> bool:
        return self.playing and self.track is not None and self.offset is not None

    def active(self, t: float) -> bool:
        return self.ready

    def render(self, t0: float, n: int) -> np.ndarray:
        if not self.ready:
            self._cursor = None
            return np.zeros(n, dtype=np.float32)
        assert self.track is not None and self.offset is not None
        desired = int(round((t0 - self.offset) * SR))
        if self._cursor is None or abs(self._cursor - desired) > self._RESYNC_S * SR:
            self._cursor = desired
        start = self._cursor
        self._cursor += n
        out = np.zeros(n, dtype=np.float32)
        lo, hi = max(start, 0), min(start + n, len(self.track))
        if hi > lo:
            out[lo - start : hi - start] = self.track[lo:hi].astype(np.float32) / _S16
        g0, g1 = self._gain_at(t0), self._gain_at(t0 + n / SR)
        if g0 != 1.0 or g1 != 1.0 or self._gain_to != 1.0:
            out *= np.linspace(g0, g1, n, dtype=np.float32)
        return out


@dataclass
class _Clip:
    start: float
    end: float
    samples: np.ndarray
    id: int = 0


class TtsSource:
    """TTS and chime audio the server sent to the device, played back to back like the device does.

    Until the device says when a clip really started (`started`), it is taken to follow the previous one at once.
    """

    name = "tts"
    _MAX_AGE_S = 4.0

    def __init__(self) -> None:
        self.clips: list[_Clip] = []
        self._cursor_t: float | None = None

    def add(self, samples: np.ndarray, sent_at: float, gain: float = 1.0, clip_id: int = 0) -> None:
        if len(samples) == 0:
            return
        self._prune(sent_at)
        start = max(sent_at, self.end)
        self.clips.append(_Clip(start, start + len(samples) / SR, (samples * float(gain)).astype(np.float32), clip_id))

    @property
    def end(self) -> float:
        return self.clips[-1].end if self.clips else 0.0

    def cancel(self, now: float) -> None:
        """The device was told to stop talking: nothing more is rendered, clips that already ended stay."""
        kept = []
        for c in self.clips:
            if c.start >= now:
                continue
            if c.end > now:
                c = _Clip(c.start, now, c.samples[: max(0, int((now - c.start) * SR))], c.id)
            kept.append(c)
        self.clips = kept

    def started(self, clip_id: int, at: float | None, gap: float | None) -> float | None:
        """Move a clip to when the device played it: `gap` seconds after the previous one, or else at `at`.

        The clips after it move along. Returns how far it moved, or None for a clip that is not known.
        """
        i = next((i for i, c in enumerate(self.clips) if c.id == clip_id), None)
        if i is None:
            return None
        if gap is not None and i > 0:
            start = self.clips[i - 1].end + gap
        elif at is not None:
            start = at
        else:
            return None
        moved = start - self.clips[i].start
        for c in self.clips[i:]:
            c.start, c.end = c.start + moved, c.end + moved
        return moved

    def _prune(self, t: float) -> None:
        self.clips = [c for c in self.clips if c.end > t - self._MAX_AGE_S]

    def active(self, t: float) -> bool:
        return any(c.start <= t < c.end for c in self.clips)

    def pending(self, t: float) -> bool:
        return any(c.end > t for c in self.clips)

    def at(self, t: float, n: int) -> np.ndarray:
        """`n` samples of what the speaker plays from time `t` on."""
        out = np.zeros(n, dtype=np.float32)
        for c in self.clips:
            if c.end <= t or c.start >= t + n / SR:
                continue
            i0 = int(round((t - c.start) * SR))
            lo, hi = max(i0, 0), min(i0 + n, len(c.samples))
            if hi > lo:
                out[lo - i0 : hi - i0] += c.samples[lo:hi]
        return out

    def render(self, t0: float, n: int) -> np.ndarray:
        if not self.clips:
            self._cursor_t = None
            return np.zeros(n, dtype=np.float32)
        if self._cursor_t is None or abs(self._cursor_t - t0) > 0.04:
            self._cursor_t = t0
        t = self._cursor_t
        self._cursor_t = t + n / SR
        out = self.at(t, n)
        self._prune(t)
        return out

    def rendered(self, n: int) -> np.ndarray:
        """The last `n` samples given out by `render`, as they should have been with what is known now."""
        return np.zeros(n, dtype=np.float32) if self._cursor_t is None else self.at(self._cursor_t - n / SR, n)


class EchoReference:
    """The sources one device's speaker is playing. `music` may be shared between devices (see AecManager)."""

    def __init__(self, music: MusicSource | None = None, tts: TtsSource | None = None) -> None:
        self.music = music
        self.tts = tts or TtsSource()

    def sources(self) -> dict[str, Any]:
        out: dict[str, Any] = {"tts": self.tts}
        if self.music is not None:
            out["music"] = self.music
        return out

    def any_active(self, t: float) -> bool:
        return any(s.active(t) for s in self.sources().values())


# ---------------------------------------------------------------------------------------------------
# per-device stream
# ---------------------------------------------------------------------------------------------------
CLOCK_JUMP_S = 1.0  # audio this late means the mic was off for a while, not a network hiccup
CLOCK_DRIFT_S = 0.03  # a shorter gap has to show for a whole window of audio before the clock follows it
CLOCK_WINDOW_S = 1.0


class EchoStream:
    """Echo canceller for one device's mic stream. Idle (no reference) costs nothing and adds no latency."""

    def __init__(self, device_id: str, reference: EchoReference, cfg: AecConfig) -> None:
        self.device_id = device_id
        self.ref = reference
        self.cfg = cfg
        self.filter = EchoFilter(cfg.partitions, BLOCK, cfg.mu)
        self.margin = int(cfg.margin_ms * SR / 1000)
        self.max_lag = int(cfg.max_delay_ms * SR / 1000)
        self.win = int(cfg.delay_window_s * SR)
        cap = self.max_lag + self.win + 4 * BLOCK
        self.mic_ring = SampleRing(cap)
        self.src_rings = {"music": SampleRing(cap), "tts": SampleRing(cap)}
        self.delay: dict[str, int | None] = {"music": None, "tts": None}
        self._cand: dict[str, int | None] = {"music": None, "tts": None}
        self._fresh = {"music": False, "tts": False}  # delay confirmed during the current playback session
        self._default_delay = {
            "music": int(cfg.default_music_delay_ms * SR / 1000),
            "tts": int(cfg.default_tts_delay_ms * SR / 1000),
        }
        self.echo_frac = 1.0
        self.gain: dict[str, float | None] = {"music": None, "tts": None}  # least-squares path gain per source
        self._w_src: str | None = None  # the source the filter weights are currently scaled for
        self._trained = False  # the filter has reached a usable ERLE at least once since the stream began
        self.n_total = 0
        self.t0: float | None = None
        self._recent: deque[tuple[int, float]] = deque()  # (samples so far, clock origin) over CLOCK_WINDOW_S
        self._pend = np.zeros(0, dtype=np.int16)
        self._engaged = False
        self._engaged_until = 0.0
        self._blocks_since_est = 0
        self._block_t: float | None = None
        self.disabled_until = 0.0
        self.errors = 0
        self._active_srcs: set[str] = set()
        self._reset_session()
        self.last_session: dict[str, Any] | None = None

    # -- session accounting -----------------------------------------------------------------------
    def _reset_session(self) -> None:
        self._s_start = 0.0
        self._s_blocks = 0
        self._s_valid = 0
        self._s_dt = 0
        self._s_failsafe = 0
        self._s_sum_d = 0.0
        self._s_sum_e = 0.0
        self._s_srcs: set[str] = set()
        self._s_first_conv: float | None = None
        self._s_last_log = 0.0
        self._erle_d = 0.0
        self._erle_e = 0.0
        self.erle_db = 0.0
        self.converged = False
        self._conv_run = 0

    def _session_summary(self, now: float, partial: bool) -> dict[str, Any]:
        erle = 10 * math.log10((self._s_sum_d + _EPS) / (self._s_sum_e + _EPS)) if self._s_valid else 0.0
        dur = max(0.0, now - self._s_start)
        blocks = max(1, self._s_blocks)
        delays = [d for d in self.delay.values() if d is not None]
        return {
            "device": self.device_id,
            "sources": "+".join(sorted(self._s_srcs)) or "none",
            "duration_s": round(dur, 1),
            "valid_pct": round(100.0 * self._s_valid / blocks),
            "erle_avg_db": round(erle, 1),
            "erle_end_db": round(self.erle_db, 1),
            "delay_ms": int(round(1000.0 * max(delays) / SR)) if delays else -1,
            "converge_s": round(self._s_first_conv, 1) if self._s_first_conv is not None else -1.0,
            "double_talk_pct": round(100.0 * self._s_dt / blocks),
            "failsafe_blocks": self._s_failsafe,
            # Why ERLE stays at 0: a mic this quiet never heard the speaker, a low match means the reference is not in it.
            "mic_dbfs": round(10 * math.log10(self._s_sum_d / self._s_valid + _EPS)) if self._s_valid else -120,
            "match": round(self.echo_frac, 2),
            "partial": partial,
        }

    def _log_session(self, now: float, partial: bool = False) -> None:
        summary = self._session_summary(now, partial)
        self.last_session = summary
        if not self.cfg.log_sessions:
            return
        logger.info(
            "aec session device=%(device)s sources=%(sources)s duration=%(duration_s).1fs engaged_valid=%(valid_pct)d%% "
            "erle_avg=%(erle_avg_db).1fdB erle_end=%(erle_end_db).1fdB delay_ms=%(delay_ms)d "
            "converge_s=%(converge_s).1f double_talk=%(double_talk_pct)d%% failsafe_blocks=%(failsafe_blocks)d "
            "mic_dbfs=%(mic_dbfs)d match=%(match).2f partial=%(partial)s",
            summary,
        )

    # -- public -----------------------------------------------------------------------------------
    @property
    def engaged(self) -> bool:
        return self._engaged

    def status(self) -> dict[str, Any]:
        delays = {k: (None if v is None else round(1000.0 * v / SR)) for k, v in self.delay.items()}
        known = [v for v in self.delay.values() if v is not None]
        return {
            "enabled": self.cfg.enabled,
            "active": self._engaged,
            "erle_db": round(self.erle_db, 1),
            "converged": bool(self.converged and self._engaged),
            "delay_ms": round(1000.0 * max(known) / SR) if known else None,
            "delays_ms": delays,
            "sources": sorted(self._active_srcs),
            "echo_frac": round(self.echo_frac, 2),
            "resets": self.filter.resets,
            "errors": self.errors,
            "last_session": self.last_session,
        }

    def process(self, pcm: bytes, now: float | None = None) -> bytes:
        """Clean one chunk of 16 kHz mono PCM16. Returns the same bytes object when there is nothing to cancel.

        Any chunk size works; whole 20 ms blocks are processed and a remainder (never produced by the Echo's
        320- or 1280-sample frames) waits for the next call, so output can lag by under one block.
        """
        if not pcm:
            return pcm
        if now is None:
            now = time.time()
        usable = len(pcm) - (len(pcm) % 2)
        n_new = usable // 2
        t_start = self._advance_clock(now, n_new) + self.n_total / SR
        self.n_total += n_new
        if not self.cfg.enabled or now < self.disabled_until:
            self._engaged = False
            return pcm
        t_end = t_start + n_new / SR
        active_now = self.ref.any_active(t_start) or self.ref.any_active(t_end)
        if active_now:
            delays = [d if d is not None else self._default_delay[k] for k, d in self.delay.items()]
            self._engaged_until = t_end + max(delays) / SR + self.cfg.tail_ms / 1000.0 + 0.2
        engaged = active_now or t_start < self._engaged_until
        if not engaged:
            if self._engaged:
                self._end_engagement(now)
            if len(self._pend):
                out = self._pend.tobytes() + pcm
                self._pend = np.zeros(0, dtype=np.int16)
                return out
            return pcm
        if not self._engaged:
            self._begin_engagement(now, t_start)
        arr = np.frombuffer(pcm[:usable], dtype=np.int16)
        if len(self._pend):
            arr = np.concatenate((self._pend, arr))
            t_start -= len(self._pend) / SR
        nblk = len(arr) // BLOCK
        self._pend = arr[nblk * BLOCK :].copy()
        if nblk == 0:
            return b""
        out = np.empty(nblk * BLOCK, dtype=np.int16)
        try:
            for i in range(nblk):
                blk = arr[i * BLOCK : (i + 1) * BLOCK]
                out[i * BLOCK : (i + 1) * BLOCK] = self._process_block(blk, t_start + i * BLOCK / SR, now)
        except Exception as exc:
            # A bug here must never take the mic offline: pass audio through and stay out for 30 s.
            self.errors += 1
            self.disabled_until = now + 30.0
            self._engaged = False
            self.filter.reset()
            logger.exception("aec failed on %s (%s); passing mic through for 30 s", self.device_id, exc)
            return arr.tobytes()
        return out.tobytes()

    def _advance_clock(self, now: float, n_new: int) -> float:
        """Wall time of the stream's first sample, had the mic never paused.

        Audio only ever arrives late, so the earliest arrival is the best estimate and the origin otherwise just creeps
        up with crystal drift. When no audio came for a while (muted, reconnected, a phone between wakes) every later
        arrival looks late by the length of the gap; the origin has to follow, or replies are cancelled that much late.
        """
        end = self.n_total + n_new
        cand = now - end / SR
        if self.t0 is None:
            self.t0 = cand
            return cand
        origin = min(self.t0 + 1e-4 * (n_new / SR), cand)
        self._recent.append((end, cand))
        full = end - self._recent[0][0] >= CLOCK_WINDOW_S * SR
        while end - self._recent[0][0] > CLOCK_WINDOW_S * SR:
            self._recent.popleft()
        earliest = min(c for _, c in self._recent)
        if cand - origin > CLOCK_JUMP_S:
            # If this is a stall after all, its backlog arrives in a burst and pulls the origin straight back down.
            origin = cand
        elif full and earliest - origin > CLOCK_DRIFT_S:
            origin = earliest
        else:
            self.t0 = origin
            return origin
        self._recent.clear()
        self._fresh = {"music": False, "tts": False}  # confirm the delay again before learning from it
        self.t0 = origin
        return origin

    # -- engagement -------------------------------------------------------------------------------
    def _begin_engagement(self, now: float, t: float) -> None:
        self._engaged = True
        self.mic_ring.clear()
        for ring in self.src_rings.values():
            ring.clear()
        self.filter.restart()
        self.echo_frac = 1.0
        self._blocks_since_est = 0
        self._cand = {"music": None, "tts": None}
        self._fresh = {"music": False, "tts": False}
        self._reset_session()
        self._s_start = now
        self._s_last_log = now

    def _end_engagement(self, now: float) -> None:
        self._engaged = False
        self._active_srcs = set()
        self._log_session(now)

    # -- per block --------------------------------------------------------------------------------
    def _process_block(self, blk: np.ndarray, t_blk: float, now: float) -> np.ndarray:
        d = blk.astype(np.float32) / _S16
        sources = self.ref.sources()
        active: set[str] = set()
        for name, src in sources.items():
            r = src.render(t_blk, BLOCK)
            self.src_rings[name].append(r)
            if src.active(t_blk):
                active.add(name)
        for name in ("music", "tts"):
            if name not in sources:
                self.src_rings[name].append(np.zeros(BLOCK, dtype=np.float32))
        self.mic_ring.append(d)
        self._active_srcs = active
        self._s_srcs |= active

        # A source whose delay is still unknown stays out of the reference: a wrong alignment would only add
        # noise, and its echo is then just uncorrelated interference to the filter (double-talk handling).
        known = [name for name in ("music", "tts") if self.delay[name] is not None]
        x = np.zeros(BLOCK, dtype=np.float32)
        for name in known:
            x += self.src_rings[name].tail(BLOCK, max(0, self.delay[name] - self.margin))

        self._blocks_since_est += 1
        interval = self.cfg.delay_interval_s * (SR / BLOCK)
        unconfirmed = any(not self._fresh[name] for name in active)
        if self._blocks_since_est >= (8 if unconfirmed else (interval if self.converged else interval / 2)):
            self._blocks_since_est = 0
            self._estimate_delays(active)

        self._sync_weights(active)
        bypass = not any(name in known for name in active)
        # Frozen (cancel with what is known, learn nothing) while something playing is not described by x: a source
        # with no delay yet, or one whose alignment for this session has not been confirmed.
        freeze = any(name not in known or not self._fresh[name] for name in active)
        out, info = self.filter.process(d, x, self.echo_frac, bypass, freeze)
        self._account(info, d, out, active)
        if now - self._s_last_log > 900.0:
            self._s_last_log = now
            self._log_session(now, partial=True)
        return np.clip(np.rint(out * _S16), -32768, 32767).astype(np.int16)

    def _account(self, info: dict[str, Any], d: np.ndarray, out: np.ndarray, active: set[str]) -> None:
        self._s_blocks += 1
        if info.get("failsafe"):
            self._s_failsafe += 1
        if info.get("dt"):
            self._s_dt += 1
        pd = info.get("pd")
        if pd is None or info.get("dt") or info.get("frozen") or info.get("failsafe") or not active or pd < 1e-8:
            return
        pe = info["pe"]
        self._s_valid += 1
        self._s_sum_d += pd
        self._s_sum_e += pe
        a = 0.97
        self._erle_d = a * self._erle_d + (1 - a) * pd
        self._erle_e = a * self._erle_e + (1 - a) * pe
        self.erle_db = 10 * math.log10((self._erle_d + _EPS) / (self._erle_e + _EPS))
        if self.erle_db >= 6.0:
            self._conv_run += 1
        else:
            self._conv_run = 0
        self.converged = self._conv_run >= 25
        if self.converged:
            self._trained = True
            if self._s_first_conv is None:
                self._s_first_conv = self._s_blocks * BLOCK / SR

    def _sync_weights(self, active: set[str]) -> None:
        """When the sole playing source changes, rescale the learned path by the ratio of the two path gains."""
        if len(active) != 1:
            return
        (name,) = active
        if self._w_src is not None and name != self._w_src:
            old, new = self.gain[self._w_src], self.gain[name]
            if old and new:
                self.filter.scale(new / old)
        self._w_src = name

    # -- delay estimation -------------------------------------------------------------------------
    def _estimate_delays(self, active: set[str]) -> None:
        mic = self.mic_ring.tail(self.win)
        e_mic = float(mic @ mic)
        if e_mic < 1e-6:
            return
        energies: dict[str, float] = {}
        windows: dict[str, np.ndarray] = {}
        for name in ("music", "tts"):
            seg = self.src_rings[name].tail(self.win + self.max_lag)
            windows[name] = seg
            energies[name] = float(seg[self.max_lag :] @ seg[self.max_lag :])
        best_rho = 0.0
        for name in ("music", "tts"):
            e = energies[name]
            other = energies["tts" if name == "music" else "music"]
            if e < 1e-5 * self.win or e < 4.0 * other:  # needs real signal (above about -50 dBFS), and to dominate
                continue
            active_frac = float(np.mean(np.abs(windows[name][self.max_lag :]) > 1e-4))
            # A known prior delay only needs confirming against this session's timing: less audio will do.
            need_s = 0.3 if self.delay[name] is not None and not self._fresh[name] else 0.6
            if active_frac * self.cfg.delay_window_s < need_s:
                continue
            lag, conf, rho2, gain = gcc_phat(mic, windows[name], self.max_lag)
            if conf < self.cfg.min_confidence:
                continue
            best_rho = max(best_rho, rho2)
            if active == {name} and gain > 0.01:
                old = self.gain[name]
                self.gain[name] = gain if old is None else 0.5 * old + 0.5 * gain
            self._apply_delay(name, lag, gain, active)
        if best_rho > 0.0:
            self.echo_frac = 0.5 * self.echo_frac + 0.5 * best_rho

    def _apply_delay(self, name: str, lag: int, gain: float, active: set[str]) -> None:
        cur = self.delay[name]
        if cur is None:
            self.delay[name] = lag
            self._fresh[name] = True
            if not self._trained:
                # Nothing learned yet: start from the direct path (one tap at the estimated delay) rather than zero.
                self.filter.reset()
                if gain > 0.0:
                    self.filter.seed(min(lag, self.margin), gain)
            return
        # Alignment must be right to the sample: a learned path is only valid for the alignment it was learned at.
        if not self._fresh[name]:
            # First estimate of this playback session. The device starts a reply a few milliseconds earlier or later
            # each time (network and player start-up jitter), so the lag differs from last session's; the speaker to
            # microphone path itself has not changed, so re-anchor the delay and keep the taps.
            self.delay[name] = lag
            self._fresh[name] = True
            self._cand[name] = None
            if abs(lag - cur) > 2:
                self._rebuild_history()
            return
        # Later in the session a changed estimate means the earlier one was off: the taps move with it.
        if abs(lag - cur) <= 2:
            self._cand[name] = None
            self._fresh[name] = True
            return
        prev = self._cand[name]
        if prev is None or abs(prev - lag) > 3:
            self._cand[name] = lag
            return
        old_off = max(0, cur - self.margin)
        new_off = max(0, lag - self.margin)
        self.delay[name] = lag
        self._cand[name] = None
        if active <= {name}:
            self.filter.shift(new_off - old_off)
        elif abs(lag - cur) > self.margin // 2:
            self.filter.reset()
        self._rebuild_history()

    def speech_moved(self, moved: float, new_reply: bool) -> None:
        """The device reported when a reply really started, `moved` seconds after it was assumed to."""
        if not self._engaged or abs(moved) < 1.0 / SR:
            return
        ring = self.src_rings["tts"]
        self.src_rings["tts"] = fresh = SampleRing(ring.cap)
        fresh.append(self.ref.tts.rendered(ring.cap))
        cur = self.delay["tts"]
        if new_reply and self._fresh["tts"] and cur is not None:
            # Measured against the assumed start; the echo itself has not moved.
            self.delay["tts"] = max(0, cur - int(round(moved * SR)))
        if new_reply:
            self._fresh["tts"] = False
            self._cand["tts"] = None
        self._rebuild_history()

    def _rebuild_history(self) -> None:
        """Recompute the filter's reference history from the rings with the current delays."""
        known = [n for n in ("music", "tts") if self.delay[n] is not None]
        blocks = []
        for j in range(1, self.filter.P + 2):
            x = np.zeros(BLOCK, dtype=np.float32)
            for n in known:
                x += self.src_rings[n].tail(BLOCK, max(0, self.delay[n] - self.margin) + j * BLOCK)
            blocks.append(x)
        self.filter.set_history(blocks)


# ---------------------------------------------------------------------------------------------------
# manager
# ---------------------------------------------------------------------------------------------------
TrackFetcher = Callable[[str], Awaitable[bytes | None]]


REPORT_LEAD_S = 0.05  # place a clip a little early: an echo that came before its reference cannot be cancelled
REPORT_LOST_S = 5.0  # silent this long after its speech should have ended, a device's report is not coming any more


class _Speech:
    """What one device was sent to say, and how far it has got."""

    def __init__(self) -> None:
        self.source = TtsSource()
        self.reports = False  # the app tells us what its speaker does; older ones do not
        self.last = 0  # newest clip sent
        self.done = 0  # everything up to this clip was heard or dropped


class AecManager:
    """Owns one EchoStream per device and feeds it what the server plays.

    `fetch_track(item_id)` returns the raw bytes of a music file (the server's own copy of what the display
    plays) or None; it is injected so this module needs no Jellyfin knowledge.
    """

    def __init__(self, cfg: AecConfig, fetch_track: TrackFetcher | None = None) -> None:
        self.cfg = cfg
        self.fetch_track = fetch_track
        self.music = MusicSource(cfg.duck_level, cfg.unduck_delay_s)
        self.music_target: str | None = None  # device the queue was sent to; None = any
        self._streams: dict[str, EchoStream] = {}
        self._refs: dict[str, EchoReference] = {}
        self._tracks: dict[str, np.ndarray] = {}
        self._track_order: list[str] = []
        self._load_task: asyncio.Task[None] | None = None
        self._stopped_at = 0.0
        # The speech and chimes sent to each device and when they play. Kept whether or not echo cancellation is on:
        # the follow-up listening window waits for the end of it.
        self._speech: dict[str, _Speech] = {}
        # An app keeps running through a server restart and ignores numbers at or below the last one it finished.
        self._last_clip = int(time.time())

    def _speech_of(self, device_id: str) -> "_Speech":
        return self._speech.setdefault(device_id, _Speech())

    def playback_remaining(self, device_id: str, now: float | None = None) -> float:
        """Seconds of already-sent speech the device still has to play (0 when it is silent)."""
        speech = self._speech.get(device_id)
        if speech is None:
            return 0.0
        now = time.time() if now is None else now
        left = speech.source.end - now
        if speech.reports:
            if speech.done >= speech.last:
                return 0.0
            if left > -REPORT_LOST_S:  # the device will say when it is done; until then it is still talking
                return max(left, 0.2)
        return max(0.0, left)

    def reports_playback(self, device_id: str) -> bool:
        """Whether this device says when it starts and stops talking (older apps leave it to an estimate)."""
        speech = self._speech.get(device_id)
        return speech is not None and speech.reports

    def on_playback(self, device_id: str, msg: dict[str, Any], now: float | None = None) -> None:
        """The device's own account of its speaker: `playback_start` and `playback_done`, by clip number."""
        now = time.time() if now is None else now
        try:
            clip = int(msg.get("clip") or 0)
            gap = None if msg.get("gap_ms") is None else float(msg["gap_ms"]) / 1000.0
            ago = None if msg.get("ago_ms") is None else float(msg["ago_ms"]) / 1000.0
        except (TypeError, ValueError):
            logger.warning("ignoring a malformed playback report from %s: %r", device_id, msg)
            return
        if clip <= 0:
            return
        speech = self._speech_of(device_id)
        speech.reports = True
        if msg.get("type") == "playback_done":
            speech.done = max(speech.done, min(clip, speech.last))
            return
        if any(v is not None and not 0.0 <= v <= 60.0 for v in (gap, ago)):
            logger.warning("ignoring an impossible playback report from %s: %r", device_id, msg)
            return
        at = None if ago is None else now - ago - REPORT_LEAD_S
        moved = speech.source.started(clip, at, gap)
        if moved is not None and device_id in self._streams:
            self._streams[device_id].speech_moved(moved, new_reply=gap is None)

    @property
    def enabled(self) -> bool:
        return self.cfg.enabled

    def stream(self, device_id: str) -> EchoStream:
        stream = self._streams.get(device_id)
        if stream is None:
            ref = EchoReference(self.music if self.cfg.music_reference else None, self._speech_of(device_id).source)
            self._refs[device_id] = ref
            stream = EchoStream(device_id, ref, self.cfg)
            self._streams[device_id] = stream
        return stream

    def _music_for(self, device_id: str) -> MusicSource | None:
        if not self.cfg.music_reference:
            return None
        if self.music_target is None or self.music_target == device_id:
            return self.music
        return None

    def process(self, device_id: str, pcm: bytes, now: float | None = None) -> bytes:
        if not self.cfg.enabled or not pcm:
            return pcm
        stream = self.stream(device_id)
        stream.ref.music = self._music_for(device_id)
        return stream.process(pcm, now)

    def music_playing(self, device_id: str) -> bool:
        return self._music_for(device_id) is not None and self.music.playing

    # -- what the speaker plays -------------------------------------------------------------------
    def on_outgoing(self, device_id: str, payload: dict[str, Any], now: float | None = None) -> None:
        """Observe a frame sent to a device socket: TTS/chime audio, cancels, and phase changes (ducking)."""
        now = time.time() if now is None else now
        kind = payload.get("type")
        if kind in {"wake", "cancelled"}:  # the display drops queued speech, also before it plays the chime
            speech = self._speech_of(device_id)
            speech.source.cancel(now)
            speech.done = speech.last
        if kind in {"tts_chunk", "wake"} and payload.get("audio_b64"):
            self._on_audio(device_id, payload, now)
        if not self.cfg.enabled:
            return
        if kind == "state":
            phase = str(payload.get("phase") or "")
            if self._music_for(device_id) is not None:
                self.music.set_duck(phase in {"listening", "thinking", "speaking"}, now)
        elif kind == "tts_done" and self._music_for(device_id) is not None:
            # No idle state follows a reply; the display brings the music back up when the last word has played.
            self.music.set_duck(False, now + self.playback_remaining(device_id, now))
        elif kind == "duck" and self.cfg.early_duck and self._music_for(device_id) is not None:
            self.music.set_duck(bool(payload.get("on")), now)

    def _on_audio(self, device_id: str, payload: dict[str, Any], now: float) -> None:
        import base64

        try:
            wav = base64.b64decode(payload["audio_b64"])
        except ValueError:
            return
        samples = decode_wav_16k(wav)
        if samples is None:
            logger.warning("could not decode %s audio for %s; its playback is not tracked", payload.get("type"), device_id)
            return
        if "clip" not in payload:  # numbered across devices: one frame may go to several of them
            self._last_clip += 1
            payload["clip"] = self._last_clip
        speech = self._speech_of(device_id)
        speech.last = max(speech.last, int(payload["clip"]))
        if self.cfg.enabled:
            self.stream(device_id)
        speech.source.add(samples, now, float(payload.get("volume_scale", 1.0) or 1.0), int(payload["clip"]))

    # -- music ------------------------------------------------------------------------------------
    def on_player_event(self, event: str, data: dict[str, Any], device_id: Any = None, now: float | None = None) -> None:
        """Observer for server.local_player.PLAYER: `event` is a player op ("load", "stop", ...) or "state"."""
        if not self.cfg.enabled or not self.cfg.music_reference:
            return
        now = time.time() if now is None else now
        target = device_id if isinstance(device_id, str) and device_id else None
        if event == "load":
            item = data.get("item") or {}
            if item.get("kind") == "video":
                self.music.on_load(None)
                return
            self.music_target = target
            item_id = str(item.get("id") or "")
            self.music.on_load(item_id or None)
            if item_id:
                self._start_track_load(item_id)
        elif event == "stop":
            self.music.on_stop()
            self._stopped_at = now
        elif event == "pause":
            self.music.playing = False
        elif event == "seek":
            try:
                self.music.on_seek(float(data.get("position", 0.0)), now)
            except (TypeError, ValueError):
                logger.warning("aec: ignoring seek with bad position %r", data.get("position"))
        elif event == "volume":
            self.music.set_volume(float(data.get("level", 1.0)))
        elif event == "state":
            item_id = str(data.get("item_id") or "")
            if (
                item_id
                and self.music.item_id is None
                and data.get("status") == "playing"
                and data.get("kind") != "video"
                and now - self._stopped_at > 4.0  # late timeupdates after a stop must not resurrect it
            ):
                # Playing something the server has forgotten (restart): adopt it and fetch the track.
                self.music_target = target
                self.music.on_load(item_id)
                self._start_track_load(item_id)
            self.music.on_state(data, now)

    def _start_track_load(self, item_id: str) -> None:
        cached = self._tracks.get(item_id)
        if cached is not None:
            self.music.set_track(item_id, cached)
            return
        if self.fetch_track is None:
            return
        if self._load_task is not None and not self._load_task.done():
            self._load_task.cancel()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.warning("aec: no event loop to load track %s", item_id)
            return
        self._load_task = loop.create_task(self._load_track(item_id))

    async def _load_track(self, item_id: str) -> None:
        fetch = self.fetch_track
        if fetch is None:
            return
        started = time.time()
        try:
            data = await fetch(item_id)
            if not data:
                logger.info("aec: no audio available for track %s; music reference off", item_id)
                return
            samples = await asyncio.to_thread(decode_track_16k, data, self.cfg.max_track_minutes * 60.0)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("aec: loading track %s failed (%s); music reference off", item_id, exc)
            return
        if samples is None:
            return
        self._tracks[item_id] = samples
        self._track_order.append(item_id)
        while len(self._track_order) > self.cfg.track_cache:
            self._tracks.pop(self._track_order.pop(0), None)
        self.music.set_track(item_id, samples)
        logger.info(
            "aec: music reference ready for %s (%.0f s decoded in %.1f s)", item_id, len(samples) / SR, time.time() - started
        )

    # -- status -----------------------------------------------------------------------------------
    def status(self, device_id: str | None = None) -> dict[str, Any]:
        if device_id is not None:
            stream = self._streams.get(device_id)
            return stream.status() if stream else {"enabled": self.cfg.enabled, "active": False}
        return {
            "enabled": self.cfg.enabled,
            "music_track_loaded": self.music.track is not None,
            "devices": {did: s.status() for did, s in self._streams.items()},
        }

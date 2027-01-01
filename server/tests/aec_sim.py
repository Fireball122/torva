"""Synthetic room for the echo canceller tests: music-like reference, room impulse response, near-end speech."""
from __future__ import annotations

import numpy as np

from server.aec import BLOCK, SR, AecConfig, EchoReference, EchoStream, MusicSource


def music_like(seconds: float, seed: int = 1, broadband: float = 0.1) -> np.ndarray:
    """Chords with harmonics, noise-burst percussion and a slowly pulsing pink-noise bed (cymbals, breath, reverb).

    `broadband=0` gives the hard case: purely tonal music, which every NLMS-family canceller converges on slowly.
    """
    rng = np.random.default_rng(seed)
    n = int(seconds * SR)
    t = np.arange(n) / SR
    out = np.zeros(n)
    roots = [110.0, 123.47, 98.0, 130.81]
    for i, start in enumerate(np.arange(0.0, seconds, 0.5)):
        a, b = int(start * SR), min(n, int((start + 0.5) * SR))
        seg_t = t[a:b] - start
        env = np.minimum(1.0, seg_t / 0.01) * np.exp(-seg_t * 3.0)
        root = roots[i % 4] * (2 ** (rng.integers(0, 3) / 12.0))
        tone = np.zeros(b - a)
        for h, amp in ((1, 1.0), (2, 0.6), (3, 0.4), (5, 0.25), (8, 0.12), (13, 0.06)):
            tone += amp * np.sin(2 * np.pi * root * 2 * h * seg_t + rng.uniform(0, 6.28))
        out[a:b] += 0.5 * tone * env
        if i % 2 == 0:  # percussion
            burst = rng.standard_normal(b - a) * np.exp(-seg_t * 25.0)
            out[a:b] += 0.6 * burst
    out += 0.02 * rng.standard_normal(n)
    if broadband > 0.0:
        spec = np.fft.rfft(rng.standard_normal(n))
        f = np.fft.rfftfreq(n, 1 / SR)
        f[0] = 1.0
        pink = np.fft.irfft(spec / np.sqrt(f / 100.0 + 1.0), n=n)
        pink /= np.std(pink)
        out += broadband * pink * (0.5 + 0.5 * np.sin(2 * np.pi * 0.3 * t))
    return (0.25 * out / np.max(np.abs(out))).astype(np.float32)


def speech_like(seconds: float, seed: int = 2, f0: float = 125.0) -> np.ndarray:
    """Voiced harmonics under a 3 to 5 Hz syllable envelope with formant-ish colouring, plus a fricative hiss."""
    rng = np.random.default_rng(seed)
    n = int(seconds * SR)
    t = np.arange(n) / SR
    env = np.clip(np.sin(2 * np.pi * 3.7 * t) * 1.5, 0.0, 1.0) ** 1.5
    f = f0 * (1.0 + 0.2 * np.sin(2 * np.pi * 0.9 * t) + 0.1 * np.sin(2 * np.pi * 2.3 * t + 1.0))
    phase = 2 * np.pi * np.cumsum(f) / SR
    out = np.zeros(n)
    formants = ((700.0, 120.0), (1200.0, 150.0), (2600.0, 200.0))
    for h in range(1, 28):
        freq = f0 * h
        amp = sum(np.exp(-0.5 * ((freq - c) / bw) ** 2) for c, bw in formants) + 0.03
        out += amp * np.sin(h * phase + rng.uniform(0, 6.28)) / h**0.3
    hiss = rng.standard_normal(n) * 0.05 * (np.sin(2 * np.pi * 1.9 * t) > 0.6)
    sig = (out * env + hiss) * 1.0
    return (0.3 * sig / np.max(np.abs(sig))).astype(np.float32)


def room_ir(rng: np.random.Generator, tail_ms: float = 250.0, bulk_ms: float = 80.0) -> np.ndarray:
    """Direct path after a bulk delay, then an exponentially decaying noise tail (about -50 dB at the end)."""
    n_tail = int(tail_ms * SR / 1000)
    t = np.arange(n_tail) / SR
    tail = rng.standard_normal(n_tail) * np.exp(-t / (tail_ms / 1000.0 / 6.0))
    tail[0] = 0.0
    tail *= 0.15 / np.sqrt(np.sum(tail**2) + 1e-9) * 3.0
    ir = np.zeros(int(bulk_ms * SR / 1000) + n_tail + 8)
    bulk = int(bulk_ms * SR / 1000)
    ir[bulk] = 1.0
    ir[bulk + 1 : bulk + 1 + n_tail] += tail
    return ir


def make_scene(
    seconds: float = 14.0,
    bulk_ms: float = 80.0,
    tail_ms: float = 250.0,
    echo_gain: float = 0.5,
    near: tuple[float, float] | None = None,
    near_level: float = 1.0,
    noise: float = 0.001,
    seed: int = 3,
    ref: np.ndarray | None = None,
) -> dict[str, np.ndarray]:
    rng = np.random.default_rng(seed)
    ref = music_like(seconds, seed) if ref is None else ref
    n = len(ref)
    echo = np.convolve(ref, room_ir(rng, tail_ms, bulk_ms))[:n] * echo_gain
    speech = np.zeros(n, dtype=np.float32)
    if near is not None:
        a, b = int(near[0] * SR), min(n, int(near[1] * SR))
        speech[a:b] = speech_like((b - a) / SR, seed + 10)[: b - a] * near_level
    mic = echo + speech + noise * rng.standard_normal(n)
    return {"ref": ref, "echo": echo.astype(np.float32), "speech": speech, "mic": mic.astype(np.float32)}


def to_pcm(x: np.ndarray) -> np.ndarray:
    return np.clip(np.rint(x * 32768.0), -32768, 32767).astype(np.int16)


def run_music_stream(
    scene: dict[str, np.ndarray],
    chunk: int = BLOCK,
    cfg: AecConfig | None = None,
    start_wall: float = 1000.0,
    net_latency: float = 0.02,
    jitter: float = 0.004,
    report_offset: float = 0.0,
    stream: EchoStream | None = None,
) -> tuple[np.ndarray, EchoStream]:
    """Feed a scene through an EchoStream the way the server would: the display reports `playing` at position 0
    at `start_wall`, the mic stream (which includes the echo) arrives in `chunk`-sample frames with jittery latency."""
    cfg = cfg or AecConfig()
    music = MusicSource(cfg.duck_level, cfg.unduck_delay_s)
    music.on_load("track-1")
    music.set_track("track-1", to_pcm(scene["ref"]))
    ref = EchoReference(music)
    stream = stream or EchoStream("sim", ref, cfg)
    music.on_state({"status": "playing", "position": 0.0, "item_id": "track-1"}, start_wall + report_offset)
    mic = to_pcm(scene["mic"])
    rng = np.random.default_rng(7)
    out = []
    for i in range(0, len(mic) - chunk + 1, chunk):
        now = start_wall + (i + chunk) / SR + net_latency + abs(rng.normal(0, jitter))
        out.append(np.frombuffer(stream.process(mic[i : i + chunk].tobytes(), now), dtype=np.int16))
    return np.concatenate(out).astype(np.float32) / 32768.0, stream


def erle_db(mic: np.ndarray, out: np.ndarray, echo: np.ndarray, a: float, b: float) -> float:
    """ERLE of the echo component alone over [a, b) s: residual = out - near-end part; here near-end is absent."""
    i, j = int(a * SR), int(b * SR)
    return 10 * np.log10((np.sum(mic[i:j] ** 2) + 1e-12) / (np.sum(out[i:j] ** 2) + 1e-12))

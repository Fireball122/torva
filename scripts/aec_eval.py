"""Measure the echo canceller on real audio: real music, real Kokoro TTS and real wake-phrase takes.

Not part of the test suite (needs openwakeword, Kokoro and recordings). Run on a machine with the Torva venv:

    nice -n 10 python scripts/aec_eval.py --music 'music/*.bin' --wake-dir <dir of wav takes> \
        --model data/wakeword/models/torva.onnx --threshold 0.78 --kokoro-dir data/models/kokoro

The room is simulated (decaying-noise impulse response with a bulk delay), so this shows what the canceller and
the wake model do with real signals, not what the Echo Show 5's speaker and microphone will do.
"""
from __future__ import annotations

import argparse
import glob
import time
import wave
from pathlib import Path

import numpy as np

from server.aec import BLOCK, SR, AecConfig, EchoReference, EchoStream, MusicSource, decode_track_16k, resample_to_16k
from server.tests.aec_sim import room_ir, to_pcm


def read_wav16k(path: str) -> np.ndarray:
    with wave.open(path, "rb") as wf:
        rate, ch = wf.getframerate(), wf.getnchannels()
        raw = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        raw = raw.reshape(-1, ch).mean(axis=1)
    return resample_to_16k(raw, rate)


def rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(x)) + 1e-18))


class WakeScorer:
    def __init__(self, model_path: str) -> None:
        from openwakeword.model import Model

        self.model = Model(wakeword_model_paths=[model_path])

    def max_score(self, x: np.ndarray, a: float, b: float) -> float:
        """Stream `x` (float32 16 kHz) in 1280 sample frames; the largest score in the frames ending in [a, b) s."""
        self.model.reset()
        pcm = to_pcm(x)
        best = 0.0
        for i in range(0, len(pcm) - 1280 + 1, 1280):
            out = self.model.predict(pcm[i : i + 1280])
            if a <= (i + 1280) / SR < b:
                best = max(best, max(float(v) for v in out.values()))
        return best


def clean_stream(mic: np.ndarray, ref_kind: str, ref: np.ndarray, stream: EchoStream | None, start_wall: float,
                 reply_at: float = 0.0, chunk: int = 1280) -> tuple[np.ndarray, EchoStream, float]:
    """Run `mic` through an EchoStream. ref_kind 'music': `ref` is the track playing from t=0; 'tts': `ref` is a reply
    sent to the device at `reply_at`. Returns (cleaned, stream, seconds per 20 ms frame)."""
    cfg = AecConfig()
    music = MusicSource(cfg.duck_level, cfg.unduck_delay_s) if ref_kind == "music" else None
    if stream is None:
        stream = EchoStream("eval", EchoReference(music), cfg)
    else:
        stream.ref.music = music
        # The mic stream is continuous in real life: the next sample is due one frame after the last.
        start_wall = stream.t0 + stream.n_total / SR - 0.02
    if music is not None:
        music.on_load("t")
        music.set_track("t", to_pcm(ref))
        music.on_state({"status": "playing", "position": 0.0, "item_id": "t"}, start_wall)
    else:
        for j in range(0, len(ref), int(1.7 * SR)):  # the server sends a reply as sentence-sized chunks, all at once
            stream.ref.tts.add(ref[j : j + int(1.7 * SR)], start_wall + reply_at)
    pcm = to_pcm(mic)
    rng = np.random.default_rng(3)
    out, spent = [], 0.0
    for i in range(0, len(pcm) - chunk + 1, chunk):
        now = start_wall + (i + chunk) / SR + 0.02 + abs(rng.normal(0, 0.004))
        t = time.perf_counter()
        out.append(np.frombuffer(stream.process(pcm[i : i + chunk].tobytes(), now), dtype=np.int16))
        spent += time.perf_counter() - t
    frames = len(pcm) // BLOCK
    return np.concatenate(out).astype(np.float32) / 32768.0, stream, spent / max(1, frames)


def echo_of(ref: np.ndarray, ir: np.ndarray, target_rms: float) -> np.ndarray:
    e = np.convolve(ref, ir)[: len(ref)]
    active = np.abs(e) > 0.05 * np.max(np.abs(e))
    return (e * (target_rms / rms(e[active]))).astype(np.float32)


def late(x: np.ndarray, samples: int) -> np.ndarray:
    return np.concatenate((np.zeros(samples, np.float32), x))[: len(x)]


def erle(mic: np.ndarray, out: np.ndarray, a: float, b: float) -> float:
    i, j = int(a * SR), int(b * SR)
    return 10 * np.log10((np.sum(mic[i:j] ** 2) + 1e-12) / (np.sum(out[i:j] ** 2) + 1e-12))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--music", required=True, help="glob of music files (mp3/flac/wav)")
    ap.add_argument("--wake-dir", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--threshold", type=float, default=0.78)
    ap.add_argument("--kokoro-dir", default="")
    ap.add_argument("--levels", default="0.01,0.03,0.08", help="rms of the music echo at the mic")
    ap.add_argument("--bulk-ms", type=float, default=100.0)
    ap.add_argument("--tail-ms", type=float, default=200.0)
    ap.add_argument("--max-clips", type=int, default=17)
    args = ap.parse_args()

    rng = np.random.default_rng(11)
    ir = room_ir(rng, args.tail_ms, args.bulk_ms)
    scorer = WakeScorer(args.model)
    clips = [read_wav16k(p) for p in sorted(glob.glob(f"{args.wake_dir}/*.wav"))[: args.max_clips]]
    print(f"wake takes: {len(clips)}  mean rms {np.mean([rms(c) for c in clips]):.4f}  threshold {args.threshold}")
    tracks = []
    for p in sorted(glob.glob(args.music)):
        pcm = decode_track_16k(Path(p).read_bytes(), 600.0)
        if pcm is not None and len(pcm) > 60 * SR:
            tracks.append(pcm.astype(np.float32) / 32768.0)
    print(f"tracks decoded: {len(tracks)}")
    levels = [float(x) for x in args.levels.split(",")]
    noise = 0.0003
    seconds, clip_at = 12.0, 7.0

    # -- 1. wake word over music ----------------------------------------------------------------
    for level in levels:
        raw_hits = aec_hits = trials = 0
        raw_scores, aec_scores, erles, costs = [], [], [], []
        raw_fp = aec_fp = 0
        for ti, track in enumerate(tracks):
            ref = track[30 * SR : 30 * SR + int(seconds * SR)]
            echo = echo_of(ref, ir, level)
            for ci, clip in enumerate(clips):
                mic = echo.copy()
                a = int(clip_at * SR)
                mic[a : a + len(clip)] += clip[: len(mic) - a]
                mic += noise * np.random.default_rng(ci).standard_normal(len(mic)).astype(np.float32)
                cleaned, stream, cost = clean_stream(mic, "music", ref, None, 1000.0)
                costs.append(cost)
                s_raw = scorer.max_score(mic, clip_at, clip_at + 2.5)
                s_aec = scorer.max_score(cleaned, clip_at, clip_at + 2.5)
                raw_scores.append(s_raw)
                aec_scores.append(s_aec)
                raw_hits += s_raw >= args.threshold
                aec_hits += s_aec >= args.threshold
                trials += 1
                if ci == 0:  # music-only stretch: does the music alone trigger the wake word?
                    raw_fp += scorer.max_score(mic, 2.0, 6.5) >= args.threshold
                    aec_fp += scorer.max_score(cleaned, 2.0, 6.5) >= args.threshold
                    erles.append(erle(echo + noise * 0, cleaned, 5.0, 6.8))
        print(
            f"[wake over music] echo rms {level:.3f} (speech/echo {np.mean([rms(c) for c in clips]) / level:.2f}x): "
            f"detections raw {raw_hits}/{trials}  aec {aec_hits}/{trials}  "
            f"mean max score raw {np.mean(raw_scores):.3f} aec {np.mean(aec_scores):.3f}  "
            f"music-only false triggers raw {raw_fp}/{len(tracks)} aec {aec_fp}/{len(tracks)}  "
            f"ERLE@5-6.8s {np.mean(erles):.1f} dB  cpu/frame {np.mean(costs) * 1000:.2f} ms"
        )

    # -- 2. barge-in during a spoken reply -----------------------------------------------------------
    if args.kokoro_dir:
        from kokoro_onnx import Kokoro

        kd = Path(args.kokoro_dir)
        kokoro = Kokoro(str(kd / "kokoro-v1.0.onnx"), str(kd / "voices-v1.0.bin"))
        texts = [
            "It is twenty degrees and overcast in Denver today. You will want a coat if you head out this evening.",
            "Right, that is sorted. I have set the timer for ten minutes and turned the kitchen lights down a little.",
            "The next train leaves at five forty two from the Union Station platform and should arrive in about twenty minutes.",
        ]
        replies = []
        for t in texts:
            samples, sr = kokoro.create(t, voice="bm_george", speed=1.0, lang="en-us")
            replies.append(resample_to_16k(np.asarray(samples, dtype=np.float32).reshape(-1), int(sr)))
        print(f"kokoro replies: {[round(len(r) / SR, 1) for r in replies]} s")
        for level in levels:
            for warm in (False, True):
                raw_hits = aec_hits = trials = 0
                raw_scores, aec_scores, erle_vals = [], [], []
                for ci, clip in enumerate(clips):
                    stream = None
                    jit = np.random.default_rng(1000 + ci)  # the device starts each reply 0 to 30 ms after it was sent
                    if warm:  # an earlier reply has already trained the filter and the delay
                        w_echo = late(echo_of(np.concatenate((replies[1], np.zeros(SR, np.float32))), ir, level), int(jit.integers(0, 480)))
                        w_mic = (w_echo + noise * np.random.default_rng(99).standard_normal(len(w_echo))).astype(np.float32)
                        _, stream, _ = clean_stream(w_mic, "tts", replies[1], None, 900.0, 0.0)
                        # five quiet seconds between the replies, fed through the same stream
                        quiet = (noise * np.random.default_rng(98).standard_normal(5 * SR)).astype(np.float32)
                        clean_stream(quiet, "tts", np.zeros(0, np.float32), stream, 0.0, 0.0)
                    reply = replies[ci % 3 if not warm else 0]
                    n = len(reply) + int(1.0 * SR)
                    echo = late(echo_of(np.concatenate((reply, np.zeros(n - len(reply), np.float32))), ir, level), int(jit.integers(0, 480)))
                    mic = echo.copy()
                    at = 2.5  # the user starts "Torva" 2.5 s into the reply
                    a = int(at * SR)
                    mic[a : a + len(clip)] += clip[: len(mic) - a]
                    mic += noise * np.random.default_rng(ci).standard_normal(len(mic)).astype(np.float32)
                    cleaned, _, _ = clean_stream(mic, "tts", reply, stream, 1000.0, 0.0)
                    raw_scores.append(scorer.max_score(mic, at, at + 2.5))
                    aec_scores.append(scorer.max_score(cleaned, at, at + 2.5))
                    raw_hits += raw_scores[-1] >= args.threshold
                    aec_hits += aec_scores[-1] >= args.threshold
                    erle_vals.append(erle(echo, cleaned, 1.0, 2.4))
                    trials += 1
                print(
                    f"[barge-in over TTS] echo rms {level:.3f} {'warm' if warm else 'cold'} filter: "
                    f"detections raw {raw_hits}/{trials}  aec {aec_hits}/{trials}  "
                    f"mean max score raw {np.mean(raw_scores):.3f} aec {np.mean(aec_scores):.3f}  "
                    f"ERLE@1-2.4s {np.mean(erle_vals):.1f} dB"
                )


if __name__ == "__main__":
    main()

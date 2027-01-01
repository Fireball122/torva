"""Hybrid wake-word trainer: Piper TTS + augmented real Echo Show 5 clips -> openWakeWord ONNX."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import math
import shutil
import time
from pathlib import Path
from typing import Any, Callable

import numpy as np

from server.config import config_wakeword_dir, get_settings, read_wake_state, wake_feedback_dir, write_wake_state
from server.wake_background import (
    Background,
    false_accepts_per_hour,
    fit,
    load_background,
    patient_peak,
    pick_threshold,
    score_windows,
)
import os
from server.wakeword_enroller import normalize_phrase, pcm16_to_wav, slugify_phrase, wav_to_pcm16

logger = logging.getLogger("torva.trainer")

SAMPLE_RATE = 16000
CLIP_SAMPLES = 32000  # 2.0 s training window
FEATURE_FRAMES = 16
FEATURE_DIM = 96

# Overfitting guards (see _train). Holdout is split by SOURCE clip before augmentation so augmented copies of one
# recording can never sit on both sides of the split.
HOLDOUT_REAL_FRAC = 0.20
HOLDOUT_FP_FRAC = 0.25
HOLDOUT_NOISE_FRAC = 0.20
MIN_SPLIT_REAL = 6  # fewer real positives than this and nothing is held out
MIN_SPLIT_FP = 8
MIN_SPLIT_NOISE = 5
MIN_HOLDOUT_POS = 2
MIN_HOLDOUT_NEG = 3
MAX_NEG_PER_POS = 3.0  # negatives never exceed 3x positives
MAX_FP_SHARE = 0.5  # false-alarm clips are at most half the negatives, or the model forgets real speech
# A weekly candidate replaces the live model only if it is not worse on the same held-out clips (absolute rate
# tolerances). False accepts get no slack: one more false trigger on the holdout is a regression, and a looser
# tolerance would let the model drift worse a little each week. The absolute floors apply when there is no live
# model to compare against.
GATE_MISS_TOLERANCE = 0.05
GATE_FALSE_ACCEPT_TOLERANCE = 0.0
GATE_MISS_FLOOR = 0.35
GATE_FALSE_ACCEPT_FLOOR = 0.15
MAX_CANDIDATES_KEPT = 5
# With background audio to measure on, a candidate this many times quieter may miss a little more than the live model:
# the holdout is a dozen clips, and one of them is worth more than 5%.
GATE_QUIETER_FACTOR = 5.0
GATE_QUIETER_MISS_TOLERANCE = 0.15
# Enough augmented positives to stand against hours of background speech.
BACKGROUND_POSITIVES = 1500


def split_holdout(
    clips: list[Any], frac: float, min_count: int, min_total: int, rng: np.random.Generator
) -> tuple[list[Any], list[Any]]:
    """Split source clips into (train, holdout). Too few clips -> nothing held out. Train always keeps >= 1."""
    n = len(clips)
    if n < min_total:
        return list(clips), []
    k = min(n - 1, max(min_count, int(round(n * frac))))
    order = rng.permutation(n)
    held = {int(i) for i in order[:k]}
    train = [c for i, c in enumerate(clips) if i not in held]
    hold = [c for i, c in enumerate(clips) if i in held]
    return train, hold


def holdout_rates(pos_scores: list[float], neg_scores: list[float], threshold: float) -> dict[str, float]:
    """Miss rate (positives below threshold) and false-accept rate (negatives at/above it)."""
    miss = sum(1 for s in pos_scores if s < threshold) / len(pos_scores) if pos_scores else 0.0
    far = sum(1 for s in neg_scores if s >= threshold) / len(neg_scores) if neg_scores else 0.0
    return {"miss_rate": round(miss, 4), "false_accept_rate": round(far, 4), "threshold": round(float(threshold), 3)}


def gate_candidate(
    candidate: dict[str, float], incumbent: dict[str, float] | None
) -> tuple[bool, list[str]]:
    """Decide whether a retrained model may replace the live one. Returns (passed, reasons it failed)."""
    reasons: list[str] = []
    if incumbent is not None:
        miss_tolerance = GATE_MISS_TOLERANCE
        quiet, live = candidate.get("false_per_hour"), incumbent.get("false_per_hour")
        if quiet is not None and live is not None:
            if live > 0 and quiet * GATE_QUIETER_FACTOR <= live:
                miss_tolerance = GATE_QUIETER_MISS_TOLERANCE
            elif quiet > live + 0.1:
                reasons.append(f"false accepts per hour {quiet:.2f} is worse than the live model {live:.2f}")
        if candidate["miss_rate"] > incumbent["miss_rate"] + miss_tolerance:
            reasons.append(
                f"miss rate regressed {incumbent['miss_rate']:.2f} -> {candidate['miss_rate']:.2f}"
            )
        if candidate["false_accept_rate"] > incumbent["false_accept_rate"] + GATE_FALSE_ACCEPT_TOLERANCE:
            reasons.append(
                f"false-accept rate regressed {incumbent['false_accept_rate']:.2f} -> {candidate['false_accept_rate']:.2f}"
            )
    if incumbent is None:
        if candidate["miss_rate"] > GATE_MISS_FLOOR:
            reasons.append(f"miss rate {candidate['miss_rate']:.2f} above floor {GATE_MISS_FLOOR:.2f}")
        if candidate["false_accept_rate"] > GATE_FALSE_ACCEPT_FLOOR:
            reasons.append(
                f"false-accept rate {candidate['false_accept_rate']:.2f} above floor {GATE_FALSE_ACCEPT_FLOOR:.2f}"
            )
    return (not reasons), reasons

# Generic negative utterances (no wake phrase, no baked-in assistant name).
_NEGATIVE_PHRASES = [
    "what's the weather today",
    "set a timer for five minutes",
    "remind me to buy milk",
    "play some music",
    "turn off the lights",
    "what time is it",
    "how far is the airport",
    "add eggs to my grocery list",
    "what's happening in the news",
    "stop",
    "never mind",
    "thank you",
    "good morning",
    "volume up",
    "pause the music",
    "next track",
    "start a recipe",
    "next step",
    "how much time is left",
    "cancel my timer",
    "tornado",
    "vector",
    "turn over",
    "for the",
    "hey",
    "okay",
    "computer",
    "alexa",
]

# Keep synthetic positives focused on the wake phrase itself. Carrier sentences
# with other content words can teach the classifier to fire on those words.
_CARRIER_TEMPLATES = [
    "{phrase}",
    "{phrase}.",
    "{phrase}?",
    "{phrase}!",
]


def _call_progress(cb: Callable[[dict[str, Any]], Any] | None, info: dict[str, Any]) -> None:
    if cb is None:
        return
    try:
        res = cb(info)
        if inspect.isawaitable(res):
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(res)  # type: ignore[arg-type]
            except RuntimeError:
                pass
    except Exception:
        logger.debug("progress callback failed", exc_info=True)


class WakeWordTrainer:
    """Trains a custom openWakeWord-compatible ONNX classifier from enrolled audio."""

    def __init__(
        self,
        on_model_ready: Callable[[str, str, dict[str, Any]], Any] | None = None,
        tts: Any | None = None,
    ) -> None:
        self.on_model_ready = on_model_ready
        self._tts = tts
        self._lock = asyncio.Lock()
        self._last_progress: dict[str, Any] = {}

    # ------------------------------------------------------------------ public
    async def train_from_enrollment(
        self,
        meta: dict[str, Any],
        progress_cb: Callable[[dict[str, Any]], Any] | None = None,
        use_tts: bool = True,
    ) -> dict[str, Any]:
        """Train from an enrollment session's real clips + TTS + room noise."""
        async with self._lock:
            phrase = str(meta.get("phrase") or meta.get("phrase_hint") or "").strip()
            if not phrase:
                raise ValueError("Enrollment has no recognized wake phrase")
            slug = str(meta.get("slug") or slugify_phrase(phrase))
            final_dir = Path(meta.get("final_dir") or (config_wakeword_dir() / "enrollment" / slug))
            work_dir = Path(meta.get("work_dir") or final_dir)
            real_positive = self._load_wavs(
                [final_dir / "positive", work_dir / "positive"], recursive=True
            )
            noise = self._load_wavs([final_dir / "noise", work_dir / "noise"])
            feedback = config_wakeword_dir() / "feedback" / slug
            global_feedback = wake_feedback_dir()
            fp_clips = self._load_wavs(
                [feedback / "false_positive", global_feedback / "false_positives"]
            )
            fn_clips = self._load_wavs(
                [feedback / "false_negative", global_feedback / "false_negatives"]
            )
            if fn_clips:
                real_positive.extend(fn_clips)
            return await self._train(
                phrase=phrase,
                slug=slug,
                real_positive=real_positive,
                noise_clips=noise,
                false_positives=fp_clips,
                progress_cb=progress_cb,
                use_tts=use_tts,
                mode="enrollment",
            )

    async def retrain_weekly(
        self,
        progress_cb: Callable[[dict[str, Any]], Any] | None = None,
        use_tts: bool = True,
    ) -> dict[str, Any]:
        """Weekly retrain using enrolled data, false positives, and missed detections."""
        async with self._lock:
            state = read_wake_state()
            phrase = str(state.get("phrase") or "").strip()
            if not phrase:
                raise RuntimeError("No wake word is enrolled yet")
            slug = str(state.get("slug") or slugify_phrase(phrase))
            enr_dir = config_wakeword_dir() / "enrollment" / slug
            real_positive = self._load_wavs([enr_dir / "positive"], recursive=True)
            noise = self._load_wavs([enr_dir / "noise"])
            feedback = config_wakeword_dir() / "feedback" / slug
            global_feedback = wake_feedback_dir()
            fp_clips = self._load_wavs(
                [feedback / "false_positive", global_feedback / "false_positives"]
            )
            fn_clips = self._load_wavs(
                [feedback / "false_negative", global_feedback / "false_negatives"]
            )
            real_positive.extend(fn_clips)
            if not real_positive:
                raise RuntimeError(f"No enrolled audio found for {phrase!r}")
            # Keep previously generated TTS clips when present.
            cached_tts = self._load_wavs([enr_dir / "positive" / "tts"])
            return await self._train(
                phrase=phrase,
                slug=slug,
                real_positive=real_positive,
                noise_clips=noise,
                false_positives=fp_clips,
                progress_cb=progress_cb,
                use_tts=use_tts and not cached_tts,
                cached_tts=cached_tts,
                mode="weekly_retrain",
            )

    # ----------------------------------------------------------------- helpers
    @staticmethod
    def _load_wavs(dirs: list[Path], recursive: bool = False) -> list[np.ndarray]:
        clips: list[np.ndarray] = []
        for d in dirs:
            if not d.exists():
                continue
            files = sorted(d.rglob("*.wav")) if recursive else sorted(d.glob("*.wav"))
            for f in files:
                try:
                    pcm, _ = wav_to_pcm16(f.read_bytes())
                    if len(pcm) >= 1600:
                        arr = np.frombuffer(pcm, dtype=np.int16)
                        clips.append(arr.copy())
                except Exception as exc:
                    logger.debug("Skipping unreadable clip %s: %s", f, exc)
        return clips

    def _get_tts(self) -> Any:
        if self._tts is None:
            from server.tts import StreamingTTS

            self._tts = StreamingTTS(get_settings())
        return self._tts

    async def _synthesize(self, text: str) -> np.ndarray | None:
        try:
            tts = self._get_tts()
            # Training phrases are bulk and one-off; keep them out of the persistent reply cache.
            res = await tts.synthesize(text, use_cache=False)
            if res is None or not res.wav_bytes:
                return None
            pcm, _ = wav_to_pcm16(res.wav_bytes)
            if len(pcm) < 800:
                return None
            return np.frombuffer(pcm, dtype=np.int16).copy()
        except Exception as exc:
            logger.warning("TTS synthesis failed for %r: %s", text, exc)
            return None

    # ------------------------------------------------------------ augmentation
    @staticmethod
    def _fit_clip(
        clip: np.ndarray,
        rng: np.random.Generator,
        noise_pool: list[np.ndarray],
        *,
        offset: int | None = None,
    ) -> np.ndarray:
        """Pad/trim a clip to exactly 2 s, optionally adding background noise."""
        n = CLIP_SAMPLES
        if clip.size > n:
            # Take a 2 s window containing the loudest region.
            if clip.size > n + 4800:
                energy = np.convolve(clip.astype(np.float32) ** 2, np.ones(4800), mode="same")
                center = int(np.argmax(energy))
                start = max(0, min(clip.size - n, center - n // 2))
            else:
                start = int(rng.integers(0, clip.size - n + 1))
            clip = clip[start : start + n]
        out = np.zeros(n, dtype=np.float32)
        if offset is None:
            offset = int(rng.integers(0, max(1, n - clip.size + 1))) if clip.size < n else 0
        offset = max(0, min(n - clip.size, offset))
        out[offset : offset + clip.size] = clip.astype(np.float32) / 32768.0

        if noise_pool:
            bg = noise_pool[int(rng.integers(0, len(noise_pool)))].astype(np.float32) / 32768.0
            while bg.size < n:
                bg = np.concatenate([bg, np.roll(bg, int(rng.integers(1, max(2, bg.size)))), bg])
            bg_start = int(rng.integers(0, max(1, bg.size - n + 1))) if bg.size > n else 0
            bg = bg[bg_start : bg_start + n]
            if bg.size < n:
                bg = np.pad(bg, (0, n - bg.size))
            speech_rms = float(np.sqrt(np.mean(out**2)))
            bg_rms = float(np.sqrt(np.mean(bg**2))) + 1e-9
            if speech_rms > 1e-4:
                snr_db = float(rng.uniform(6.0, 22.0))
                target_bg_rms = speech_rms / (10 ** (snr_db / 20.0))
                gain = min(4.0, target_bg_rms / bg_rms) if bg_rms > 1e-6 else 0.0
                out = out + bg * gain
            else:
                out = out + bg * float(rng.uniform(0.2, 1.0))
        else:
            out = out + rng.normal(0.0, 0.003, n).astype(np.float32)
        out = np.clip(out, -0.98, 0.98)
        return (out * 32768.0).astype(np.int16)

    @staticmethod
    def _pitch_speed(clip: np.ndarray, rate: float) -> np.ndarray:
        if clip.size < 16 or abs(rate - 1.0) < 0.01:
            return clip
        new_len = max(16, int(round(clip.size / rate)))
        x_old = np.linspace(0.0, 1.0, num=clip.size, endpoint=False)
        x_new = np.linspace(0.0, 1.0, num=new_len, endpoint=False)
        resampled = np.interp(x_new, x_old, clip.astype(np.float32))
        return np.clip(resampled, -32768, 32767).astype(np.int16)

    def _augment_source(
        self,
        clip: np.ndarray,
        rng: np.random.Generator,
        noise_pool: list[np.ndarray],
        count: int,
    ) -> list[np.ndarray]:
        """Generate `count` augmented 2s copies of a source clip."""
        out: list[np.ndarray] = []
        for i in range(count):
            c = clip.astype(np.float32)
            if i > 0:
                # random gain
                c = c * float(rng.uniform(0.55, 1.35))
                # speed / pitch perturbation
                rate = float(rng.uniform(0.88, 1.12))
                c = self._pitch_speed(np.clip(c, -32768, 32767).astype(np.int16), rate)
                # simple room reverb (two attenuated echoes)
                if rng.random() < 0.5:
                    delay1 = int(rng.integers(120, 420))
                    delay2 = int(rng.integers(500, 1100))
                    wet = c.astype(np.float32)
                    if delay1 < wet.size:
                        wet[delay1:] += c[:-delay1].astype(np.float32) * float(rng.uniform(0.08, 0.22))
                    if delay2 < wet.size:
                        wet[delay2:] += c[:-delay2].astype(np.float32) * float(rng.uniform(0.03, 0.1))
                    c = wet
            fitted = self._fit_clip(np.clip(c, -32768, 32767).astype(np.int16), rng, noise_pool)
            out.append(fitted)
        return out

    def _make_noise_examples(
        self, noise_pool: list[np.ndarray], rng: np.random.Generator, count: int
    ) -> list[np.ndarray]:
        examples: list[np.ndarray] = []
        sources = noise_pool or [np.zeros(16000, dtype=np.int16)]
        for i in range(count):
            src = sources[int(rng.integers(0, len(sources)))].astype(np.float32) / 32768.0
            if i % 4 == 3:
                # synthetic colored noise
                white = rng.normal(0.0, 0.01, CLIP_SAMPLES).astype(np.float32)
                x = np.cumsum(white)
                x = x - np.mean(x)
                x = x / (np.max(np.abs(x)) + 1e-6) * float(rng.uniform(0.005, 0.04))
                examples.append((np.clip(x, -0.5, 0.5) * 32768).astype(np.int16))
                continue
            while src.size < CLIP_SAMPLES:
                src = np.concatenate([src, np.roll(src, int(rng.integers(1, max(2, src.size))))])
            start = int(rng.integers(0, src.size - CLIP_SAMPLES + 1)) if src.size > CLIP_SAMPLES else 0
            seg = src[start : start + CLIP_SAMPLES]
            gain = float(rng.uniform(0.5, 1.5))
            examples.append(np.clip(seg * gain * 32768, -32768, 32767).astype(np.int16))
        return examples

    # --------------------------------------------------------------- the train
    async def _train(
        self,
        *,
        phrase: str,
        slug: str,
        real_positive: list[np.ndarray],
        noise_clips: list[np.ndarray],
        false_positives: list[np.ndarray],
        progress_cb: Callable[[dict[str, Any]], Any] | None = None,
        use_tts: bool = True,
        cached_tts: list[np.ndarray] | None = None,
        mode: str = "enrollment",
    ) -> dict[str, Any]:
        started = time.time()
        rng = np.random.default_rng(int(time.time()) % 2**31)
        data_root = config_wakeword_dir()
        models_dir = data_root / "models"
        models_dir.mkdir(parents=True, exist_ok=True)
        log_dir = data_root / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        enr_dir = data_root / "enrollment" / slug
        tts_dir = enr_dir / "positive" / "tts"
        tts_dir.mkdir(parents=True, exist_ok=True)

        total_steps = 7
        self._last_progress = {"state": "preparing", "step": 1, "total_steps": total_steps, "phrase": phrase, "mode": mode}
        _call_progress(progress_cb, self._last_progress)

        # 1. Build TTS positives + negatives via Piper (Wyoming) if available.
        tts_pos: list[np.ndarray] = list(cached_tts or [])
        if use_tts and not tts_pos:
            templates = _CARRIER_TEMPLATES
            unique_texts: list[str] = []
            for tmpl in templates:
                text = tmpl.format(phrase=phrase)
                if text not in unique_texts:
                    unique_texts.append(text)
            for i, text in enumerate(unique_texts):
                self._last_progress = {
                    "state": "synthesizing",
                    "step": 2,
                    "total_steps": total_steps,
                    "detail": f"Piper TTS {i + 1}/{len(unique_texts)}",
                    "phrase": phrase,
                }
                _call_progress(progress_cb, self._last_progress)
                clip = await self._synthesize(text)
                if clip is not None:
                    tts_pos.append(clip)
                    tts_dir.joinpath(f"tts_{i:02d}.wav").write_bytes(pcm16_to_wav(clip.tobytes()))
        elif cached_tts:
            self._last_progress = {"state": "synthesizing", "step": 2, "total_steps": total_steps, "detail": f"Reusing {len(cached_tts)} Piper TTS clips", "phrase": phrase}
            _call_progress(progress_cb, self._last_progress)

        # TTS negatives (exclude anything containing the wake phrase).
        tts_neg: list[np.ndarray] = []
        phrase_tokens = set(normalize_phrase(phrase).split())
        neg_texts = [p for p in _NEGATIVE_PHRASES if not (phrase_tokens & set(normalize_phrase(p).split()))]
        # Derived near-miss partial phrases (e.g. phrase minus first/last word).
        tokens = normalize_phrase(phrase).split()
        if len(tokens) >= 2:
            neg_texts.extend([" ".join(tokens[:-1]), " ".join(tokens[1:])])
        if len(tokens) == 1:
            neg_texts.extend(["hey", "okay", "computer", "hello"])
        for i, text in enumerate(neg_texts[:16]):
            if use_tts:
                clip = await self._synthesize(text)
                if clip is not None:
                    tts_neg.append(clip)
            else:
                break

        if not real_positive and not tts_pos:
            raise RuntimeError("No positive audio available to train the wake word model")

        # Hold out whole source clips before any augmentation (real positives, false alarms, room noise).
        hold_rng = np.random.default_rng(1234)
        real_positive, hold_real = split_holdout(real_positive, HOLDOUT_REAL_FRAC, MIN_HOLDOUT_POS, MIN_SPLIT_REAL, hold_rng)
        false_positives, hold_fp = split_holdout(false_positives, HOLDOUT_FP_FRAC, MIN_HOLDOUT_NEG, MIN_SPLIT_FP, hold_rng)
        noise_clips, hold_noise = split_holdout(noise_clips, HOLDOUT_NOISE_FRAC, 1, MIN_SPLIT_NOISE, hold_rng)

        def _centered(clip: np.ndarray) -> np.ndarray:
            off = max(0, (CLIP_SAMPLES - clip.size) // 2)
            return self._fit_clip(clip, hold_rng, [], offset=off)

        hold_pos_examples = [_centered(c) for c in hold_real]
        hold_neg_examples = [_centered(c) for c in hold_fp]
        if hold_noise:
            hold_neg_examples.extend(self._make_noise_examples(hold_noise, hold_rng, max(2, len(hold_fp))))

        # 2. Build positive dataset (hybrid real + TTS, augmented).
        self._last_progress = {
            "state": "augmenting",
            "step": 3,
            "total_steps": total_steps,
            "detail": f"{len(real_positive)} real + {len(tts_pos)} TTS sources",
            "phrase": phrase,
        }
        _call_progress(progress_cb, self._last_progress)

        background = load_background(data_root)
        positive_cap = BACKGROUND_POSITIVES if background else 260
        pos_sources: list[tuple[np.ndarray, int]] = []
        if real_positive:
            per_real = max(2, min(6, math.ceil(120 / len(real_positive))))
            if background:
                per_real = max(2, min(30, math.ceil(1000 / len(real_positive))))
            pos_sources.extend((c, per_real) for c in real_positive)
        if tts_pos:
            per_tts = max(4, min(18, math.ceil(90 / len(tts_pos))))
            pos_sources.extend((c, per_tts) for c in tts_pos)
        pos_examples: list[np.ndarray] = []
        for clip, repeats in pos_sources:
            pos_examples.extend(self._augment_source(clip, rng, noise_clips, repeats))
        # Balance: cap extreme imbalance.
        if len(pos_examples) > positive_cap:
            idx = rng.choice(len(pos_examples), size=positive_cap, replace=False)
            pos_examples = [pos_examples[int(i)] for i in idx]

        # 3. Negative dataset (noise, TTS negatives, false positives, partial phrases).
        neg_examples: list[np.ndarray] = []
        neg_noise_count = min(90, max(30, int(len(pos_examples) * 0.45)))
        neg_examples.extend(self._make_noise_examples(noise_clips, rng, neg_noise_count))
        if tts_neg:
            per_neg = max(4, min(14, math.ceil(90 / len(tts_neg))))
            for clip in tts_neg:
                neg_examples.extend(self._augment_source(clip, rng, noise_clips, per_neg))
        fp_examples: list[np.ndarray] = []
        for fp in false_positives:
            fp_examples.extend(self._augment_source(fp, rng, noise_clips, 4))
        # False alarms may be at most MAX_FP_SHARE of the negatives, so retraining on them cannot erase real speech.
        fp_cap = int(len(neg_examples) * MAX_FP_SHARE / (1.0 - MAX_FP_SHARE))
        if background is None and len(fp_examples) > fp_cap:
            idx = rng.choice(len(fp_examples), size=fp_cap, replace=False)
            fp_examples = [fp_examples[int(i)] for i in idx]
        neg_examples.extend(fp_examples)
        neg_cap = max(30, int(len(pos_examples) * MAX_NEG_PER_POS))
        if background is None and len(neg_examples) > neg_cap:
            idx = rng.choice(len(neg_examples), size=neg_cap, replace=False)
            neg_examples = [neg_examples[int(i)] for i in idx]
        # Ensure at least as many negatives as positives.
        if background is None and len(neg_examples) < len(pos_examples):
            extra = len(pos_examples) - len(neg_examples)
            neg_examples.extend(self._make_noise_examples(noise_clips, rng, extra))
        logger.info(
            "Wake-word dataset: %d positive (%d real, %d tts) / %d negative (%d noise, %d tts, %d fp)",
            len(pos_examples), len(real_positive), len(tts_pos), len(neg_examples),
            neg_noise_count, len(tts_neg), len(false_positives),
        )

        # 4. Featurize with openWakeWord mel + speech embedding ONNX models.
        self._last_progress = {
            "state": "featurizing",
            "step": 4,
            "total_steps": total_steps,
            "detail": f"{len(pos_examples)} pos / {len(neg_examples)} neg clips",
            "phrase": phrase,
        }
        _call_progress(progress_cb, self._last_progress)
        pos_features, neg_features = await asyncio.to_thread(
            self._extract_features, pos_examples, neg_examples
        )

        # 5. Train the small neural classifier (GPU when free, else CPU).
        self._last_progress = {
            "state": "training",
            "step": 5,
            "total_steps": total_steps,
            "detail": "training classifier",
            "phrase": phrase,
        }
        _call_progress(progress_cb, self._last_progress)
        model, metrics, device = await asyncio.to_thread(
            self._fit_model, pos_features, neg_features, phrase, progress_cb, total_steps, background
        )
        metrics.update(
            {
                "positive_examples": len(pos_examples),
                "negative_examples": len(neg_examples),
                "real_positive_sources": len(real_positive),
                "tts_positive_sources": len(tts_pos),
                "false_positive_sources": len(false_positives),
                "noise_sources": len(noise_clips),
            }
        )

        # 6. Export ONNX + verify with openWakeWord / onnxruntime.
        self._last_progress = {
            "state": "exporting",
            "step": 6,
            "total_steps": total_steps,
            "detail": "exporting ONNX model",
            "phrase": phrase,
        }
        _call_progress(progress_cb, self._last_progress)
        ts = int(time.time())
        model_path = models_dir / f"{slug}.onnx"
        backups_dir = models_dir / "backups"
        backups_dir.mkdir(parents=True, exist_ok=True)
        # The candidate is exported beside the live model, never over it; it is promoted only if the gate passes.
        cand_dir = models_dir / "candidates"
        cand_dir.mkdir(parents=True, exist_ok=True)
        cand_path = cand_dir / f"{slug}-{ts}.onnx"
        await asyncio.to_thread(self._export_onnx, model, cand_path)
        verify = await asyncio.to_thread(
            self._verify_model, cand_path, pos_examples[:12], neg_examples[:12]
        )

        incumbent_state = read_wake_state()
        incumbent_live = (
            str(incumbent_state.get("slug") or "") == slug and model_path.exists()
        )
        new_threshold = float(metrics.get("threshold") or verify.get("suggested_threshold") or 0.5)
        gate = await asyncio.to_thread(
            self._evaluate_gate,
            cand_path,
            new_threshold,
            model_path if incumbent_live else None,
            float(incumbent_state.get("threshold") or 0.5),
            hold_pos_examples,
            hold_neg_examples,
            background,
        )
        # First enrollment of a phrase has nothing to protect and must always produce a usable model; weekly
        # retrains of a live model are enforced.
        enforce = mode != "enrollment" and incumbent_live
        gate["enforced"] = enforce
        if enforce and not gate["passed"]:
            self._prune_candidates(cand_dir)
            elapsed = round(time.time() - started, 1)
            rejected: dict[str, Any] = {
                "state": "rejected",
                "activated": False,
                "phrase": phrase,
                "slug": slug,
                "candidate_file": f"models/candidates/{cand_path.name}",
                "reasons": gate["reasons"],
                "gate": gate,
                "metrics": metrics,
                "mode": mode,
                "trained_at": ts,
                "duration_seconds": elapsed,
            }
            (log_dir / f"train_{slug}_{ts}.json").write_text(json.dumps(rejected, indent=2), encoding="utf-8")
            logger.warning("Wake-word candidate rejected, keeping live model: %s", "; ".join(gate["reasons"]))
            _call_progress(progress_cb, {"total_steps": total_steps, "step": total_steps, **rejected})
            self._last_progress = rejected
            return rejected

        if model_path.exists():
            shutil.copy2(model_path, backups_dir / f"{slug}-{ts}.onnx")
        tmp_live = model_path.with_suffix(".onnx.tmp")
        shutil.copy2(cand_path, tmp_live)
        os.replace(tmp_live, model_path)
        self._prune_candidates(cand_dir)

        # 7. Compute threshold, persist active state, hot-swap.
        self._last_progress = {
            "state": "activating",
            "step": 7,
            "total_steps": total_steps,
            "detail": "hot-swapping active model",
            "phrase": phrase,
        }
        _call_progress(progress_cb, self._last_progress)
        threshold = new_threshold
        elapsed = round(time.time() - started, 1)
        result: dict[str, Any] = {
            "state": "done",
            "phrase": phrase,
            "slug": slug,
            "model_path": str(model_path),
            "model_file": f"models/{model_path.name}",
            "threshold": round(threshold, 3),
            "device": device,
            "metrics": metrics,
            "verification": verify,
            "gate": gate,
            "activated": True,
            "mode": mode,
            "trained_at": ts,
            "duration_seconds": elapsed,
        }
        state_doc = {
            "phrase": phrase,
            "slug": slug,
            "active_model": f"models/{model_path.name}",
            "threshold": round(threshold, 3),
            "trained_at": ts,
            "device": device,
            "metrics": metrics,
            "verification": verify,
        }
        write_wake_state(state_doc)
        (log_dir / f"train_{slug}_{ts}.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        (enr_dir / "latest_training.json").write_text(json.dumps(result, indent=2), encoding="utf-8")

        if self.on_model_ready is not None:
            try:
                res = self.on_model_ready(str(model_path), phrase, state_doc)
                if inspect.isawaitable(res):
                    await res
            except Exception:
                logger.exception("on_model_ready hot-swap callback failed")
        _call_progress(progress_cb, {"state": "done", "step": total_steps, "total_steps": total_steps, **result})
        self._last_progress = result
        return result

    @staticmethod
    def _extract_features(
        pos_examples: list[np.ndarray], neg_examples: list[np.ndarray]
    ) -> tuple[np.ndarray, np.ndarray]:
        from openwakeword.utils import AudioFeatures

        af = AudioFeatures(ncpu=4)

        def run(clips: list[np.ndarray]) -> np.ndarray:
            if not clips:
                return np.zeros((0, FEATURE_FRAMES, FEATURE_DIM), dtype=np.float32)
            arr = np.stack([np.asarray(c, dtype=np.int16)[:CLIP_SAMPLES] for c in clips], axis=0)
            # Pad any short clip to exactly 2 s (should already be padded).
            if arr.shape[1] < CLIP_SAMPLES:
                arr = np.pad(arr, ((0, 0), (0, CLIP_SAMPLES - arr.shape[1])))
            feats = af.embed_clips(arr, batch_size=32, ncpu=4)
            return np.asarray(feats, dtype=np.float32)

        pos = run(pos_examples)
        neg = run(neg_examples)
        return pos, neg

    @staticmethod
    def _select_device() -> str:
        try:
            import torch

            if torch.cuda.is_available():
                free_bytes, _total = torch.cuda.mem_get_info()
                # Keep plenty of headroom for a language model on the same GPU.
                if free_bytes >= 1200 * 1024 * 1024:
                    return "cuda"
        except Exception:
            pass
        return "cpu"

    def _fit_model(
        self,
        pos_features: np.ndarray,
        neg_features: np.ndarray,
        phrase: str,
        progress_cb: Callable[[dict[str, Any]], Any] | None,
        total_steps: int,
        background: Background | None = None,
    ) -> tuple[Any, dict[str, Any], str]:
        import torch
        import torch.nn as nn

        torch.manual_seed(42)
        rng = np.random.default_rng(42)
        device_name = self._select_device()
        device = torch.device(device_name)

        n_pos = pos_features.shape[0]
        n_neg = neg_features.shape[0]
        if n_pos == 0 or n_neg == 0:
            raise RuntimeError("Training requires both positive and negative examples")

        x = np.concatenate([pos_features, neg_features], axis=0)
        y = np.concatenate([np.ones(n_pos, dtype=np.float32), np.zeros(n_neg, dtype=np.float32)])

        # Stratified 85/15 split.
        pos_idx = rng.permutation(n_pos)
        neg_idx = rng.permutation(n_neg) + n_pos
        n_pos_val = max(1, int(n_pos * 0.15)) if n_pos >= 4 else 0
        n_neg_val = max(1, int(n_neg * 0.15)) if n_neg >= 4 else 0
        val_idx = np.concatenate([pos_idx[:n_pos_val], neg_idx[:n_neg_val]])
        train_mask = np.ones(len(y), dtype=bool)
        train_mask[val_idx] = False
        train_idx = np.nonzero(train_mask)[0]

        xt = torch.tensor(x[train_idx], dtype=torch.float32, device=device)
        yt = torch.tensor(y[train_idx], dtype=torch.float32, device=device).unsqueeze(1)
        xv = torch.tensor(x[val_idx], dtype=torch.float32, device=device) if len(val_idx) else None
        yv = torch.tensor(y[val_idx], dtype=torch.float32, device=device).unsqueeze(1) if len(val_idx) else None

        class WakeWordNet(nn.Module):
            def __init__(self, hidden: int = 96) -> None:
                super().__init__()
                self.net = nn.Sequential(
                    nn.Flatten(),
                    nn.Linear(FEATURE_FRAMES * FEATURE_DIM, hidden),
                    nn.LayerNorm(hidden) if background else nn.Identity(),
                    nn.ReLU(),
                    nn.Dropout(0.15),
                    nn.Linear(hidden, 48),
                    nn.ReLU(),
                    nn.Linear(48, 1),
                    nn.Sigmoid(),
                )

            def forward(self, inputs: torch.Tensor) -> torch.Tensor:
                return self.net(inputs)

        if background is not None:
            model = WakeWordNet(hidden=128).to(device)
            fit(model, pos_features[pos_idx[n_pos_val:]], neg_features[neg_idx[n_neg_val:] - n_pos], background, device)
            validation = score_windows(model, background.windows, device)
            threshold, rate = pick_threshold(validation, background.hours)
            vp = score_windows(model, x[val_idx], device) if len(val_idx) else score_windows(model, x, device)
            vy = y[val_idx] if len(val_idx) else y
            metrics = self._binary_metrics(vy, vp, threshold=threshold)
            metrics.update(
                threshold=threshold,
                false_per_hour=round(rate, 3),
                background_windows=int(len(background.negatives)),
                validation_hours=round(background.hours, 1),
                train_samples=int(len(train_idx)),
                val_samples=int(len(val_idx)),
                device=device_name,
            )
            return model.cpu().eval(), metrics, device_name

        model = WakeWordNet().to(device)
        optimizer = torch.optim.Adam(model.parameters(), lr=2e-3, weight_decay=1e-4)
        loss_fn = nn.BCELoss()
        epochs = 70
        best_state = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}
        best_score = -1.0
        best_metrics: dict[str, Any] = {}
        patience = 18
        stale = 0

        for epoch in range(epochs):
            model.train()
            perm = torch.randperm(xt.shape[0], device=device)
            # Feature-space jitter regularization.
            noise = torch.randn_like(xt) * 0.015
            xt_epoch = xt[perm] + noise[perm]
            yt_epoch = yt[perm]
            optimizer.zero_grad()
            pred = model(xt_epoch)
            loss = loss_fn(pred, yt_epoch)
            loss.backward()
            optimizer.step()

            model.eval()
            with torch.no_grad():
                if xv is not None and yv is not None and xv.shape[0] > 0:
                    vp = model(xv).cpu().numpy().ravel()
                    vy = yv.cpu().numpy().ravel()
                else:
                    vp = model(xt).cpu().numpy().ravel()
                    vy = yt.cpu().numpy().ravel()
            score = self._binary_metrics(vy, vp, threshold=0.5)
            # Prefer balanced accuracy with some weight on separation.
            objective = score["balanced_accuracy"] + 0.25 * (score["mean_pos"] - score["mean_neg"])
            if objective > best_score:
                best_score = objective
                best_state = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}
                best_metrics = score
                stale = 0
            else:
                stale += 1
                if stale >= patience:
                    break
            if epoch % 10 == 0:
                logger.info(
                    "Wake-word epoch %d loss=%.4f val_acc=%.2f pos=%.2f neg=%.2f",
                    epoch, float(loss.item()), score["accuracy"], score["mean_pos"], score["mean_neg"],
                )

        model.load_state_dict({k: v.to(device) for k, v in best_state.items()})
        model.eval()
        # Final metrics on full validation set.
        with torch.no_grad():
            if xv is not None and yv is not None and xv.shape[0] > 0:
                vp = model(xv).cpu().numpy().ravel()
                vy = yv.cpu().numpy().ravel()
                best_metrics = self._binary_metrics(vy, vp, threshold=0.5)
            all_p = model(torch.tensor(x, dtype=torch.float32, device=device)).cpu().numpy().ravel()
        best_metrics["train_samples"] = int(len(train_idx))
        best_metrics["val_samples"] = int(len(val_idx))
        best_metrics["all_mean_pos"] = round(float(np.mean(all_p[:n_pos])), 4)
        best_metrics["all_mean_neg"] = round(float(np.mean(all_p[n_pos:])), 4)
        best_metrics["device"] = device_name
        # Keep model on CPU for export.
        model = model.cpu()
        model.eval()
        return model, best_metrics, device_name

    @staticmethod
    def _binary_metrics(y_true: np.ndarray, y_score: np.ndarray, threshold: float = 0.5) -> dict[str, float]:
        pred = (y_score >= threshold).astype(np.float32)
        tp = float(np.sum((pred == 1) & (y_true == 1)))
        tn = float(np.sum((pred == 0) & (y_true == 0)))
        fp = float(np.sum((pred == 1) & (y_true == 0)))
        fn = float(np.sum((pred == 0) & (y_true == 1)))
        accuracy = (tp + tn) / max(1.0, tp + tn + fp + fn)
        precision = tp / max(1.0, tp + fp)
        recall = tp / max(1.0, tp + fn)
        specificity = tn / max(1.0, tn + fp)
        balanced = 0.5 * (recall + specificity)
        pos = y_score[y_true == 1]
        neg = y_score[y_true == 0]
        return {
            "accuracy": round(accuracy, 4),
            "precision": round(precision, 4),
            "recall": round(recall, 4),
            "specificity": round(specificity, 4),
            "balanced_accuracy": round(balanced, 4),
            "f1": round(2 * precision * recall / max(1e-9, precision + recall), 4),
            "mean_pos": round(float(np.mean(pos)) if pos.size else 0.0, 4),
            "mean_neg": round(float(np.mean(neg)) if neg.size else 0.0, 4),
            "tp": int(tp), "tn": int(tn), "fp": int(fp), "fn": int(fn),
        }

    @staticmethod
    def _export_onnx(model: Any, path: Path) -> None:
        import torch

        model.eval()
        dummy = torch.randn(1, FEATURE_FRAMES, FEATURE_DIM, dtype=torch.float32)
        path.parent.mkdir(parents=True, exist_ok=True)
        torch.onnx.export(
            model,
            dummy,
            str(path),
            input_names=["input"],
            output_names=["output"],
            opset_version=13,
            dynamic_axes={"input": {0: "batch"}, "output": {0: "batch"}},
            dynamo=False,
        )

    @staticmethod
    def _prune_candidates(cand_dir: Path) -> None:
        files = sorted(cand_dir.glob("*.onnx"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[MAX_CANDIDATES_KEPT:]:
            with contextlib.suppress(OSError):
                old.unlink()

    @staticmethod
    def _make_scorer(model_path: Path) -> Callable[[np.ndarray], float]:
        """Return fn(clip)->the score the live runner would act on, through the same openWakeWord path."""
        from openwakeword.model import Model

        m = Model(wakeword_model_paths=[str(model_path)])

        def score(clip: np.ndarray) -> float:
            arr = np.asarray(clip, dtype=np.int16)
            if arr.size < 32000:
                arr = np.pad(arr, (0, 32000 - arr.size))
            arr = arr[:32000]
            try:
                m.reset()
            except Exception:
                pass
            scores = []
            for start in range(0, len(arr) - 1280 + 1, 1280):
                out = m.predict(arr[start : start + 1280])
                if out:
                    scores.append(float(max(out.values())))
            return patient_peak(scores)

        return score

    @staticmethod
    def _false_per_hour(model_path: Path, threshold: float, background: Background) -> float:
        import onnxruntime as ort

        session = ort.InferenceSession(str(model_path), providers=["CPUExecutionProvider"])
        name = session.get_inputs()[0].name
        windows = background.windows
        scores = np.concatenate(
            [
                session.run(None, {name: np.array(windows[i : i + 4096], dtype=np.float32)})[0].ravel()
                for i in range(0, len(windows), 4096)
            ]
        )
        return round(false_accepts_per_hour(scores, threshold, background.hours), 3)

    def _evaluate_gate(
        self,
        candidate_path: Path,
        candidate_threshold: float,
        incumbent_path: Path | None,
        incumbent_threshold: float,
        hold_pos: list[np.ndarray],
        hold_neg: list[np.ndarray],
        background: Background | None = None,
    ) -> dict[str, Any]:
        """Score candidate (and the live model) on the held-out clips and apply gate_candidate()."""
        info: dict[str, Any] = {
            "holdout_positives": len(hold_pos),
            "holdout_negatives": len(hold_neg),
            "passed": False,
            "reasons": [],
            "candidate": None,
            "incumbent": None,
        }
        if len(hold_pos) < MIN_HOLDOUT_POS or len(hold_neg) < MIN_HOLDOUT_NEG:
            info["reasons"] = [
                f"holdout too small to verify ({len(hold_pos)} positives, {len(hold_neg)} negatives; "
                f"need {MIN_HOLDOUT_POS} and {MIN_HOLDOUT_NEG}): collect more real clips"
            ]
            return info
        try:
            cand_score = self._make_scorer(candidate_path)
            cand = holdout_rates([cand_score(c) for c in hold_pos], [cand_score(c) for c in hold_neg], candidate_threshold)
            inc = None
            if incumbent_path is not None:
                inc_score = self._make_scorer(incumbent_path)
                inc = holdout_rates([inc_score(c) for c in hold_pos], [inc_score(c) for c in hold_neg], incumbent_threshold)
        except Exception as exc:
            logger.exception("Holdout evaluation failed")
            info["reasons"] = [f"holdout evaluation failed: {exc}"]
            return info
        if background is not None:
            cand["false_per_hour"] = self._false_per_hour(candidate_path, candidate_threshold, background)
            if inc is not None and incumbent_path is not None:
                inc["false_per_hour"] = self._false_per_hour(incumbent_path, incumbent_threshold, background)
        passed, reasons = gate_candidate(cand, inc)
        info.update({"passed": passed, "reasons": reasons, "candidate": cand, "incumbent": inc})
        return info

    @staticmethod
    def _verify_model(model_path: Path, pos_clips: list[np.ndarray], neg_clips: list[np.ndarray]) -> dict[str, Any]:
        """Verify the exported ONNX with openWakeWord streaming inference."""
        from openwakeword.model import Model

        try:
            m = Model(wakeword_model_paths=[str(model_path)])
        except Exception as exc:
            return {"error": f"openWakeWord could not load model: {exc}", "suggested_threshold": 0.5}

        def score(clip: np.ndarray) -> float:
            arr = np.asarray(clip, dtype=np.int16)
            if arr.size < 32000:
                arr = np.pad(arr, (0, 32000 - arr.size))
            arr = arr[:32000]
            # Reset streaming feature buffers so each clip is scored independently.
            try:
                m.reset()
            except Exception:
                pass
            scores = []
            # Stream with 1280-sample (80 ms) frames.
            for start in range(0, len(arr) - 1280 + 1, 1280):
                out = m.predict(arr[start : start + 1280])
                if out:
                    scores.append(float(max(out.values())))
            return patient_peak(scores)

        pos_scores = [score(c) for c in pos_clips]
        neg_scores = [score(c) for c in neg_clips]
        mean_pos = float(np.mean(pos_scores)) if pos_scores else 0.0
        mean_neg = float(np.mean(neg_scores)) if neg_scores else 0.0
        max_pos = float(np.max(pos_scores)) if pos_scores else 0.0
        max_neg = float(np.max(neg_scores)) if neg_scores else 0.0
        if max_pos >= 0.7 and max_neg <= 0.05:
            suggested = 0.5
        elif max_neg > 0.05 and max_pos > max_neg:
            suggested = round(min(0.85, max(0.25, (max_neg + max_pos) / 2.0)), 3)
        else:
            suggested = round(min(0.85, max(0.3, mean_neg + 0.35)), 3)
        if max_pos and max_pos < suggested:
            suggested = round(max(0.2, max_pos * 0.7), 3)
        return {
            "pos_scores": [round(s, 4) for s in pos_scores],
            "neg_scores": [round(s, 4) for s in neg_scores],
            "mean_pos": round(mean_pos, 4),
            "mean_neg": round(mean_neg, 4),
            "max_pos": round(max_pos, 4),
            "max_neg": round(max_neg, 4),
            "suggested_threshold": suggested,
        }


async def run_cli_retrain() -> dict[str, Any]:
    """Entry point used by scripts/retrain_wakeword.sh."""
    trainer = WakeWordTrainer()
    result = await trainer.retrain_weekly()
    if trainer._tts is not None:
        with contextlib.suppress(Exception):
            await trainer._tts.close()
    return result


if __name__ == "__main__":
    import sys

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    mode = sys.argv[1] if len(sys.argv) > 1 else "weekly"
    if mode == "weekly":
        print(json.dumps(asyncio.run(run_cli_retrain()), indent=2))
    else:
        print("Usage: python -m server.wakeword_trainer weekly")

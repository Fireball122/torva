"""Background speech for wake-word training, and the false-accept rate measured on it.

A classifier whose negatives are only household clips fires on ordinary speech (48 times an hour on 11 hours of
continuous audio). openWakeWord publishes precomputed features of hours of unrelated
speech, music and TV; `scripts/fetch_wake_background.py` puts them in `<wakeword dir>/background/`. With them
there, they are the bulk of the negatives and the threshold is chosen from false accepts per hour.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

BACKGROUND_DIR = "background"
NEGATIVES_FILE = "negatives.npy"  # (n, 16, 96) windows to train on
VALIDATION_FILE = "validation.npy"  # (frames, 96) continuous audio, never trained on

FRAME_SECONDS = 0.08
WINDOW_FRAMES = 16
# The live detector ignores new hits for wake_cooldown_ms, so a burst of hot frames is one false accept.
COOLDOWN_FRAMES = 18
# Consecutive hot frames the live detector needs (the default of audio.wake_patience).
PATIENCE = 2
TARGET_FALSE_ACCEPTS_PER_HOUR = 0.3
THRESHOLDS = (0.5, 0.6, 0.7, 0.8, 0.85, 0.9, 0.93, 0.95, 0.97, 0.98, 0.99)

_STEPS = 4000
_SCORE_BATCH = 4096


@dataclass
class Background:
    negatives: np.ndarray
    validation: np.ndarray

    @property
    def windows(self) -> np.ndarray:
        """Every 16-frame window of the validation audio, as the streaming detector sees it."""
        return np.lib.stride_tricks.sliding_window_view(self.validation, (WINDOW_FRAMES, self.validation.shape[1]))[:, 0]

    @property
    def hours(self) -> float:
        return len(self.validation) * FRAME_SECONDS / 3600.0


def load_background(wakeword_dir: Path) -> Background | None:
    """The feature files, memory-mapped, or None when they were never fetched."""
    root = wakeword_dir / BACKGROUND_DIR
    negatives, validation = root / NEGATIVES_FILE, root / VALIDATION_FILE
    if not (negatives.is_file() and validation.is_file()):
        return None
    return Background(np.load(negatives, mmap_mode="r"), np.load(validation, mmap_mode="r"))


def patient_peak(scores: list[float]) -> float:
    """The highest score the live detector would act on: it must hold for PATIENCE consecutive frames."""
    return max((min(scores[i : i + PATIENCE]) for i in range(len(scores) - PATIENCE + 1)), default=0.0)


def false_accepts_per_hour(scores: np.ndarray, threshold: float, hours: float) -> float:
    """Activations the live detector would have made over `scores`, one per window in time order."""
    hot = scores >= threshold
    for _ in range(PATIENCE - 1):
        hot = hot & np.concatenate(([False], hot[:-1]))
    count, blocked_until = 0, 0
    for i in np.flatnonzero(hot):
        if i >= blocked_until:
            count, blocked_until = count + 1, i + COOLDOWN_FRAMES
    return count / hours if hours > 0 else 0.0


def pick_threshold(validation_scores: np.ndarray, hours: float) -> tuple[float, float]:
    """(lowest threshold within the false-accept target, its false accepts per hour); the highest if none is."""
    rate = 0.0
    for threshold in THRESHOLDS:
        rate = false_accepts_per_hour(validation_scores, threshold, hours)
        if rate <= TARGET_FALSE_ACCEPTS_PER_HOUR:
            return threshold, rate
    return THRESHOLDS[-1], rate


def score_windows(model: Any, windows: np.ndarray, device: Any) -> np.ndarray:
    import torch

    model.eval()
    out = []
    with torch.no_grad():
        for start in range(0, len(windows), _SCORE_BATCH):
            batch = np.array(windows[start : start + _SCORE_BATCH], dtype=np.float32)
            out.append(model(torch.from_numpy(batch).to(device)).cpu().numpy().ravel())
    return np.concatenate(out) if out else np.zeros(0, dtype=np.float32)


def fit(
    model: Any,
    positives: np.ndarray,
    clip_negatives: np.ndarray,
    background: Background,
    device: Any,
    *,
    steps: int = _STEPS,
    seed: int = 42,
) -> None:
    """Mini-batch training: positives against household clips, random background and the background it still fires on."""
    import torch

    rng = np.random.default_rng(seed)
    torch.manual_seed(seed)
    optimizer = torch.optim.AdamW(model.parameters(), lr=1e-3, weight_decay=1e-2)
    schedule = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, steps)
    loss_fn = torch.nn.BCELoss(reduction="none")
    pool = background.negatives
    hard = np.zeros(0, dtype=np.int64)

    def rows(source: np.ndarray, index: np.ndarray) -> np.ndarray:
        return np.asarray(source[index], dtype=np.float32)

    for step in range(steps):
        if step >= steps // 8 and step % (steps // 16) == 0:
            sample = np.sort(rng.choice(len(pool), size=min(40000, len(pool)), replace=False))
            hard = np.concatenate([hard, sample[score_windows(model, pool[sample], device) > 0.2]])[-20000:]
        model.train()
        parts = [
            rows(positives, rng.integers(0, len(positives), 128)),
            rows(clip_negatives, rng.integers(0, len(clip_negatives), 64)),
            rows(pool, np.sort(rng.integers(0, len(pool), 384))),
        ]
        if hard.size:
            parts.append(rows(pool, np.sort(rng.choice(hard, 192))))
        x = torch.from_numpy(np.concatenate(parts)).to(device)
        # Feature-space jitter regularization.
        x = x + torch.randn_like(x) * 0.015
        y = torch.zeros((len(x), 1), device=device)
        y[: len(parts[0])] = 1.0
        # A missed wake costs a repeat; a false one opens a microphone on the room. Negatives weigh more over time.
        weight = torch.where(y > 0.5, 1.0, 1.0 + 3.0 * step / steps)
        optimizer.zero_grad()
        (loss_fn(model(x), y) * weight).mean().backward()
        optimizer.step()
        schedule.step()
    model.eval()

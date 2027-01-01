"""Train the wake model that ships with Torva, from synthetic voices only (nobody's recordings).

    python scripts/fetch_wake_background.py          # once, about 1.2 GB
    python scripts/train_default_wakeword.py         # writes server/assets/wakeword/torva.onnx and torva.json

Kokoro speaks the name in all its voices and in blends of them; every sixth voice is kept back to measure misses on.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kokoro_onnx import Kokoro  # noqa: E402
from scipy.signal import resample_poly  # noqa: E402

from server.config import DEFAULT_WAKE_MODEL, config_wakeword_dir  # noqa: E402
from server.fetch_models import KOKORO_FILES, kokoro_dir  # noqa: E402
from server.speech_models import fetch  # noqa: E402
from server.wake_background import load_background  # noqa: E402
from server.wakeword_trainer import _NEGATIVE_PHRASES, WakeWordTrainer  # noqa: E402

PHRASE = "torva"
SPOKEN = ("Torva.", "Torva?", "Torva!", "Hey Torva.", "Okay, Torva.")
SOUNDS_ALIKE = (
    "Torah", "Tora", "Tova", "Trevor", "Dora", "Laura", "Norma", "Tara", "Tour", "Turbo", "Torque", "Torso", "Tortoise",
    "Toyota", "Tomorrow", "Corvette", "Order", "Over", "Forever", "Formula", "Florida", "Victoria", "Orbit", "Tornado",
    "Terror", "Harbor", "Storm", "Tore a hole", "For a while", "Door of the car", "More of a", "Your van", "Tour of a city",
    "To review it", "Tall vase", "Store the bags", "Four of us", "Nova", "Arriva", "Sofa", "Java", "Lava",
)


def say(kokoro: Kokoro, text: str, voice: str | np.ndarray, speed: float) -> np.ndarray:
    samples, rate = kokoro.create(text, voice=voice, speed=speed, lang="en-us")
    if int(rate) != 24000:
        raise RuntimeError(f"Kokoro answered at {rate} Hz")
    x = resample_poly(np.asarray(samples, dtype=np.float32).reshape(-1), 2, 3)
    loud = np.flatnonzero(np.abs(x) > 0.01)  # the training window is two seconds: no silence around the word
    x = x[max(0, loud[0] - 800) : loud[-1] + 1600] if loud.size else x
    return (np.clip(x, -1.0, 1.0) * 32767.0).astype(np.int16)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--blends", type=int, default=250, help="how many mixed voices to add")
    args = parser.parse_args()

    background = load_background(config_wakeword_dir())
    if background is None:
        print("No background audio. Run scripts/fetch_wake_background.py first.", file=sys.stderr)
        return 1
    kokoro = Kokoro(*(str(fetch(f, kokoro_dir())) for f in KOKORO_FILES))
    rng = np.random.default_rng(7)
    voices = sorted(kokoro.get_voices())
    held = voices[::6]
    train = [v for v in voices if v not in held]

    speakers: list[str | np.ndarray] = list(train)
    for _ in range(args.blends):
        a, b = rng.choice(train, 2, replace=False)
        share = float(rng.uniform(0.25, 0.75))
        speakers.append(kokoro.get_voice_style(a) * share + kokoro.get_voice_style(b) * (1 - share))
    print(f"{len(voices)} voices, {len(held)} kept back, {args.blends} blends", flush=True)

    trainer = WakeWordTrainer()
    pos, neg = [], []
    for i, speaker in enumerate(speakers):
        for text in (SPOKEN[0], SPOKEN[1 + i % (len(SPOKEN) - 1)]):
            pos += trainer._augment_source(say(kokoro, text, speaker, float(rng.uniform(0.8, 1.25))), rng, [], 6)
    others = [*_NEGATIVE_PHRASES, *SOUNDS_ALIKE]
    for text in others:
        for pick in rng.choice(len(speakers), 14, replace=False):
            clip = say(kokoro, text, speakers[int(pick)], float(rng.uniform(0.8, 1.25)))
            neg += trainer._augment_source(clip, rng, [], 3)
    print(f"{len(pos)} positives, {len(neg)} negatives", flush=True)

    model, metrics, device = trainer._fit_model(*trainer._extract_features(pos, neg), PHRASE, None, 0, background)
    DEFAULT_WAKE_MODEL.parent.mkdir(parents=True, exist_ok=True)
    trainer._export_onnx(model, DEFAULT_WAKE_MODEL)

    # Voices the model never heard, through the same streaming path the server uses.
    score = trainer._make_scorer(DEFAULT_WAKE_MODEL)
    threshold = metrics["threshold"]
    hits = [score(c) >= threshold for v in held for t in SPOKEN for c in trainer._augment_source(say(kokoro, t, v, 1.0), rng, [], 2)]
    wrong = [score(trainer._fit_clip(say(kokoro, t, v, 1.0), rng, [])) >= threshold for v in held for t in SOUNDS_ALIKE]
    info = {
        "phrase": PHRASE,
        "threshold": threshold,
        "source": "synthetic voices only (Kokoro-82M)",
        "missed_on_unheard_voices": round(1 - float(np.mean(hits)), 3),
        "false_on_similar_words": round(float(np.mean(wrong)), 3),
        "false_per_hour": metrics["false_per_hour"],
        "validation_hours": metrics["validation_hours"],
    }
    DEFAULT_WAKE_MODEL.with_suffix(".json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(info, indent=2), f"trained on {device}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

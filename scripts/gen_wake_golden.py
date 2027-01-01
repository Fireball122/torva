#!/usr/bin/env python3
"""Generate the fixtures for the phone's wake-word parity test (run on the server host).

Writes into android-launcher/phone/src/test/resources/:
  wake_sample.wav     "Torva. What time is it?" spoken by Kokoro, 16 kHz mono, followed by one second of silence
  wake_golden.json    per-frame scores from openWakeWord for 1280-sample chunks of that clip
  torva.onnx, melspectrogram.onnx, embedding_model.onnx   the wake word that ships with Torva and its two feature models
"""
from __future__ import annotations

import json
import shutil
import sys
import wave
from pathlib import Path

import numpy as np
import openwakeword
from kokoro_onnx import Kokoro
from scipy.signal import resample_poly

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from server.config import DEFAULT_WAKE_MODEL  # noqa: E402

OUT = ROOT / "android-launcher" / "phone" / "src" / "test" / "resources"
KOKORO = ROOT / "data" / "models" / "kokoro"
FRAME = 1280


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    kokoro = Kokoro(str(KOKORO / "kokoro-v1.0.onnx"), str(KOKORO / "voices-v1.0.bin"))
    samples, rate = kokoro.create("Torva. What time is it?", voice="bm_george", speed=1.0, lang="en-us")
    assert int(rate) == 24000, rate
    x16 = resample_poly(np.asarray(samples, dtype=np.float32).reshape(-1), 2, 3)
    pcm = (np.clip(x16, -1.0, 1.0) * 32767.0).astype("<i2")
    pcm = np.concatenate([pcm, np.zeros(16000, dtype="<i2")])
    pcm = pcm[: (len(pcm) // FRAME) * FRAME]
    with wave.open(str(OUT / "wake_sample.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm.tobytes())

    model_path = DEFAULT_WAKE_MODEL
    oww = openwakeword.Model(wakeword_model_paths=[str(model_path)])
    scores: list[float] = []
    for i in range(0, len(pcm), FRAME):
        result = oww.predict(pcm[i : i + FRAME])
        scores.append(float(next(iter(result.values()))))
    (OUT / "wake_golden.json").write_text(json.dumps({"scores": scores}), encoding="utf-8")

    models_dir = Path(openwakeword.__path__[0]) / "resources" / "models"
    shutil.copy(model_path, OUT / "torva.onnx")
    for name in ("melspectrogram.onnx", "embedding_model.onnx"):
        shutil.copy(models_dir / name, OUT / name)
    print(f"{len(scores)} frames, max score {max(scores):.3f}, model {model_path.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

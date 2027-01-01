"""Wake-word lab: record the wake phrase (and things that must NOT wake it) through the Echo's own microphone.

While a lab recording is running for a device, that device's microphone audio is cut into utterances and filed
for the wake-word trainer instead of being fed to the wake detector:

  wake      -> feedback/<slug>/false_negative/lab_*.wav   (the trainer treats these as extra real positives)
  not wake  -> feedback/<slug>/false_positive/lab_*.wav   (the trainer treats these as hard negatives)

Training itself is the existing gated retrain: a candidate model replaces the live one only if it is no worse on
held-out clips. Only `lab_*` files are listed and deletable here; the clips the live detector files on its own are
never touched.
"""

from __future__ import annotations

import logging
import re
import time
from pathlib import Path
from typing import Any

import numpy as np

from server.config import config_wakeword_dir, read_wake_state
from server.wakeword_enroller import SAMPLE_RATE, VadSlicer, pcm16_to_wav, slugify_phrase

logger = logging.getLogger("torva.wake_lab")

KINDS = {"wake": "false_negative", "notwake": "false_positive"}
_NAME = re.compile(r"^lab_\d{13}(?:_\d+)?\.wav$")
# Quieter than this is the room, not a voice (the Echo's mic is quiet: normal speech across a room is ~0.005 to 0.03).
_MIN_CLIP_RMS = 0.0012
_MAX_CLIPS_PER_KIND = 400
# Recording replaces the wake detector for that device, so a forgotten session must end by itself.
MAX_RECORDING_SECONDS = 300.0


def _rms(pcm: bytes) -> float:
    arr = np.frombuffer(pcm[: len(pcm) - (len(pcm) % 2)], dtype=np.int16).astype(np.float32) / 32768.0
    return float(np.sqrt(np.mean(arr * arr))) if arr.size else 0.0


class WakeLab:
    def __init__(self) -> None:
        self.device_id: str | None = None
        self.mode: str | None = None  # "wake" | "notwake" | None (idle)
        self._slicer: VadSlicer | None = None
        self.level = 0.0
        self.last_clip: dict[str, Any] | None = None
        self.started_at = 0.0
        self._seq = 0

    # ------------------------------------------------------------------ paths
    @staticmethod
    def slug() -> str:
        state = read_wake_state()
        phrase = str(state.get("phrase") or "torva")
        return str(state.get("slug") or slugify_phrase(phrase) or "torva")

    def folder(self, mode: str) -> Path:
        return config_wakeword_dir() / "feedback" / self.slug() / KINDS[mode]

    # ---------------------------------------------------------------- control
    def start(self, device_id: str, mode: str) -> dict[str, Any]:
        if mode not in KINDS:
            raise ValueError("mode must be 'wake' or 'notwake'")
        if not device_id:
            raise ValueError("a device is required: the clips come from that device's microphone")
        self.device_id, self.mode = device_id, mode
        self._slicer = VadSlicer(
            aggressiveness=2, min_speech_ms=300, max_speech_ms=2500, trailing_silence_ms=450
        )
        self.level = 0.0
        self.started_at = time.time()
        return self.status()

    def stop(self) -> dict[str, Any]:
        slicer, mode = self._slicer, self.mode
        if slicer is not None and mode:
            tail = slicer.flush()
            if tail:
                self._save(tail, mode)
        self.device_id = self.mode = None
        self._slicer = None
        self.level = 0.0
        return self.status()

    def feeding(self, device_id: str) -> bool:
        return self.mode is not None and self.device_id == device_id

    # ------------------------------------------------------------------ audio
    def feed(self, device_id: str, pcm: bytes) -> dict[str, Any] | None:
        """Feed device microphone audio. Returns the saved clip's record when an utterance just finished."""
        if not self.feeding(device_id) or self._slicer is None or self.mode is None or not pcm:
            return None
        if time.time() - self.started_at > MAX_RECORDING_SECONDS:
            logger.info("wake lab: recording hit the %.0fs limit and stopped", MAX_RECORDING_SECONDS)
            self.stop()
            return None
        self.level = max(_rms(pcm), self.level * 0.85)
        saved = None
        for clip in self._slicer.process(pcm):
            saved = self._save(clip, self.mode) or saved
        return saved

    def _save(self, clip: bytes, mode: str) -> dict[str, Any] | None:
        rms = _rms(clip)
        if rms < _MIN_CLIP_RMS:
            return None
        folder = self.folder(mode)
        folder.mkdir(parents=True, exist_ok=True)
        existing = sorted(folder.glob("lab_*.wav"))
        if len(existing) >= _MAX_CLIPS_PER_KIND:
            existing[0].unlink(missing_ok=True)  # keep the newest
        self._seq += 1
        stamp = int(time.time() * 1000)
        path = folder / f"lab_{stamp}.wav"
        while path.exists():
            self._seq += 1
            path = folder / f"lab_{stamp}_{self._seq}.wav"
        path.write_bytes(pcm16_to_wav(clip))
        self.last_clip = {
            "mode": mode,
            "name": path.name,
            "seconds": round(len(clip) / (SAMPLE_RATE * 2), 2),
            "rms": round(rms, 4),
            "at": time.time(),
        }
        logger.info("wake lab: saved %s clip %s (%.2fs rms=%.4f)", mode, path.name, self.last_clip["seconds"], rms)
        return self.last_clip

    # -------------------------------------------------------------- inventory
    def clips(self, mode: str) -> list[dict[str, Any]]:
        folder = self.folder(mode)
        out = []
        for f in sorted(folder.glob("lab_*.wav"), reverse=True) if folder.exists() else []:
            try:
                size = f.stat().st_size
            except OSError:
                continue
            out.append({"name": f.name, "seconds": round(max(0, size - 44) / (SAMPLE_RATE * 2), 2), "at": f.stat().st_mtime})
        return out

    def clip_path(self, mode: str, name: str) -> Path:
        if mode not in KINDS or not _NAME.match(name):
            raise FileNotFoundError(name)
        path = self.folder(mode) / name
        if not path.is_file():
            raise FileNotFoundError(name)
        return path

    def delete(self, mode: str, name: str) -> bool:
        path = self.clip_path(mode, name)
        path.unlink()
        return True

    def clear(self, mode: str) -> int:
        n = 0
        for f in list(self.folder(mode).glob("lab_*.wav")) if self.folder(mode).exists() else []:
            f.unlink(missing_ok=True)
            n += 1
        return n

    def status(self) -> dict[str, Any]:
        wake, notwake = self.clips("wake"), self.clips("notwake")
        return {
            "recording": self.mode is not None,
            "mode": self.mode,
            "device_id": self.device_id,
            "level": round(self.level, 4),
            "slug": self.slug(),
            "counts": {"wake": len(wake), "notwake": len(notwake)},
            "last_clip": self.last_clip,
            "seconds_left": max(0, round(MAX_RECORDING_SECONDS - (time.time() - self.started_at))) if self.mode else 0,
            "wake": wake[:60],
            "notwake": notwake[:60],
            # Training needs enough of both kinds to judge a new model fairly.
            "min_wake": 15,
            "min_notwake": 15,
        }

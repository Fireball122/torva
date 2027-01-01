"""Household voices: who is talking, from a voice print of the request.

People teach Torva their voice by asking ("remember my voice, I'm Alex"). Only the averaged prints of people who asked
are stored, in data/speakers.json. This makes replies personal; it is not a lock. A recording, or somebody who sounds
alike, can pass, so nothing may be allowed because of it.
"""
from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from server.config import config_data_dir
from server.speech_models import MODELS

logger = logging.getLogger("torva.speakers")

SAME_VOICE = 0.5  # below this a voice is a stranger's
CLEAR_LEAD = 0.08  # over the second best known voice
SAME_SITTING = 0.3  # samples of one enrollment have to agree at least this much
MIN_SECONDS = 1.2  # shorter clips do not hold enough of a voice
SAMPLES = 3
MAX_TRIES = 6
LESSON_S = 60.0  # without an answer for this long, a lesson is over

_ASKS_WHO = re.compile(
    r"^(?:(?:do|can) you (?:know|tell|recogni[sz]e) )?(?:who (?:am i|i am|is (?:talking|speaking))|(?:recogni[sz]e )?my voice)(?: now| right now)?$"
)
_LEARN = re.compile(r"\b(?:learn|remember|recogni[sz]e|save|memori[sz]e|enroll) my voice\b")
_FORGET = re.compile(r"\b(?:forget|delete|remove) (?:(?P<my>my)|(?P<name>[a-z]+)(?:'s|s)) voice(?: please| now)?$")
_NOT = re.compile(r"\b(?:don't|do not|never|didn't)\b")
_CALLED = re.compile(r"\b(?:i'?m|i am|my name is|my name's|name is|this is|it'?s|as|call me)\s+(?P<name>[a-z][a-z'-]+)")
_NOT_A_NAME = {
    "a", "an", "the", "my", "your", "not", "so", "me", "well", "sure", "going", "trying", "here", "talking", "speaking",
    "just", "okay", "ok", "yes", "no", "please", "called",
}
GIVE_UP = re.compile(r"^(?:(?:ok|okay|no|please),? )*(?:stop|cancel|never ?mind|forget it|no thanks?|quit)\b")


def _clean(text: str) -> str:
    return " ".join(re.sub(r"[^a-z' -]", " ", (text or "").lower().replace("\u2019", "'")).split())


def spoken_name(text: str, alone: bool = False) -> str | None:
    """The name somebody introduces themselves with. `alone`: they were just asked for it, so it may be all they say."""
    s = _clean(text)
    for match in _CALLED.finditer(s):
        if match["name"] not in _NOT_A_NAME:
            return match["name"].strip("'-").capitalize()
    words = s.split()
    if alone and 1 <= len(words) <= 2 and words[0] not in _NOT_A_NAME:
        return words[0].strip("'-").capitalize()
    return None


def voice_request(text: str) -> tuple[str, str | None] | None:
    """("learn" | "who" | "forget", name or None) when this is about recognizing voices."""
    s = _clean(text)
    if _ASKS_WHO.match(s):
        return "who", None
    if _NOT.search(s):
        return None
    forget = _FORGET.search(s)
    if forget:
        return "forget", None if forget["my"] else forget["name"].capitalize()
    if _LEARN.search(s):
        return "learn", spoken_name(s)
    return None


@dataclass
class Lesson:
    """One person teaching their voice."""

    name: str | None
    prints: list[np.ndarray]
    tries: int = 0
    asked_at: float = 0.0


def voice_print(pcm: bytes) -> np.ndarray | None:
    """Voice print of a 16 kHz PCM16 clip; None when it is too short or the model is not loaded. Slow: run in a thread."""
    net = MODELS.speaker()
    if net is None or len(pcm) < MIN_SECONDS * 32000:
        return None
    return net.embed(np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype=np.int16).astype(np.float32) / 32768.0)


class SpeakerBook:
    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._voices: dict[str, np.ndarray] | None = None
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path or config_data_dir() / "speakers.json"

    def _load(self) -> dict[str, np.ndarray]:
        if self._voices is None:
            self._voices = {}
            if self.path.is_file():
                try:
                    stored = json.loads(self.path.read_text(encoding="utf-8"))
                    self._voices = {str(n): np.asarray(v, dtype=np.float32) for n, v in stored.items()}
                except (OSError, ValueError, AttributeError) as exc:
                    logger.warning("could not read %s, starting without known voices: %s", self.path, exc)
        return self._voices

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        part = self.path.with_suffix(".part")
        voices = {n: [round(float(x), 5) for x in v] for n, v in (self._voices or {}).items()}
        part.write_text(json.dumps(voices), encoding="utf-8")
        part.replace(self.path)

    @property
    def names(self) -> list[str]:
        with self._lock:
            return sorted(self._load())

    def learn(self, name: str, prints: list[np.ndarray]) -> None:
        mean = np.mean(np.stack(prints), axis=0)
        with self._lock:
            self._load()[name] = (mean / max(float(np.linalg.norm(mean)), 1e-9)).astype(np.float32)
            self._save()

    def forget(self, name: str) -> bool:
        with self._lock:
            if self._load().pop(name, None) is None:
                return False
            self._save()
            return True

    def who(self, vec: np.ndarray) -> str | None:
        """The household member this voice print belongs to, when that is clear."""
        with self._lock:
            ranked = sorted(((float(v @ vec), n) for n, v in self._load().items() if v.shape == vec.shape), reverse=True)
        if not ranked or ranked[0][0] < SAME_VOICE:
            return None
        if len(ranked) > 1 and ranked[0][0] - ranked[1][0] < CLEAR_LEAD:
            return None
        return ranked[0][1]


SPEAKERS = SpeakerBook()

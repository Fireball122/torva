"""Small speech models that run on the CPU next to the recognizer.

- Silero VAD: is somebody talking in this 32 ms frame?
- Smart Turn v3: does the audio so far sound like a finished request?
- WeSpeaker ResNet34: a voice print, to tell household members apart.

Every model is optional. A missing or broken file makes `MODELS.<name>()` return None and the caller keeps its older
behavior. Files are fetched once into data/models/speech and checked against a pinned SHA-256; nothing is downloaded
while a request is being handled.
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
import urllib.request
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

import numpy as np

from server.config import config_data_dir

logger = logging.getLogger("torva.speech_models")

SR = 16000
_SHERPA = "https://github.com/k2-fsa/sherpa-onnx/releases/download"


@dataclass(frozen=True)
class ModelFile:
    name: str
    url: str
    sha256: str


FILES: dict[str, ModelFile] = {
    "vad": ModelFile(
        "silero_vad_v6.2.3.onnx",
        "https://raw.githubusercontent.com/snakers4/silero-vad/v6.2.3/src/silero_vad/data/silero_vad.onnx",
        "1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3",
    ),
    "turn": ModelFile(
        "smart-turn-v3.2-cpu.onnx",
        "https://huggingface.co/pipecat-ai/smart-turn-v3/resolve/main/smart-turn-v3.2-cpu.onnx",
        "2bb026316b14a660486a75b1733cd3fbab8c2fd0314dc9af7be49f8cca967e4f",
    ),
    "speaker": ModelFile(
        "wespeaker_en_voxceleb_resnet34_LM.onnx",
        f"{_SHERPA}/speaker-recongition-models/wespeaker_en_voxceleb_resnet34_LM.onnx",
        "ce2c5db3fb2c438f1d58de35577c951bc27ea0d41ef74968de4a480a1a59e39b",
    ),
}


def _session(path: Path) -> Any:
    import onnxruntime as ort

    options = ort.SessionOptions()
    # One thread each: these are tiny, and the recognizer needs the other cores.
    options.intra_op_num_threads = options.inter_op_num_threads = 1
    return ort.InferenceSession(str(path), sess_options=options, providers=["CPUExecutionProvider"])


# ---------------------------------------------------------------------------------------------------------------
# features
# ---------------------------------------------------------------------------------------------------------------
@lru_cache(maxsize=1)
def _whisper_mel() -> np.ndarray:
    """Whisper's 80 Slaney mel filters for a 400 point FFT, shape (80, 201)."""

    def to_mel(hz: np.ndarray) -> np.ndarray:
        return np.where(hz < 1000.0, 3.0 * hz / 200.0, 15.0 + np.log(np.maximum(hz, 1e-9) / 1000.0) * 27.0 / np.log(6.4))

    def to_hz(mel: np.ndarray) -> np.ndarray:
        return np.where(mel < 15.0, 200.0 * mel / 3.0, 1000.0 * np.exp(np.log(6.4) / 27.0 * (mel - 15.0)))

    edges = to_hz(np.linspace(0.0, float(to_mel(np.array(8000.0))), 82))
    bins = np.linspace(0.0, 8000.0, 201)
    width = np.diff(edges)
    slopes = edges[None, :] - bins[:, None]
    filters = np.maximum(0.0, np.minimum(-slopes[:, :-2] / width[:-1], slopes[:, 2:] / width[1:]))
    return (filters * (2.0 / (edges[2:] - edges[:-2]))).T


def whisper_log_mel(audio: np.ndarray, seconds: int = 8) -> np.ndarray:
    """(80, 100 * seconds) features as transformers' WhisperFeatureExtractor makes them with do_normalize=True.

    Keeps the end of longer audio and pads shorter audio at the front, which is what Smart Turn was trained on.
    """
    size = SR * seconds
    x = np.asarray(audio, dtype=np.float32)[-size:]
    x = np.pad(x, (size - len(x), 0))
    x = (x - x.mean()) / np.sqrt(x.var() + 1e-7)
    padded = np.pad(x.astype(np.float64), 200, mode="reflect")
    frames = np.lib.stride_tricks.sliding_window_view(padded, 400)[::160]
    power = np.abs(np.fft.rfft(frames * np.hanning(401)[:-1], axis=1)) ** 2
    log = np.log10(np.maximum(1e-10, _whisper_mel() @ power.T))[:, :-1]
    return ((np.maximum(log, log.max() - 8.0) + 4.0) / 4.0).astype(np.float32)


@lru_cache(maxsize=1)
def _kaldi_mel() -> np.ndarray:
    """Kaldi's 80 mel filters from 20 Hz to 8 kHz for a 512 point FFT, shape (80, 256)."""

    def mel(hz: np.ndarray | float) -> np.ndarray:
        return 1127.0 * np.log(1.0 + np.asarray(hz) / 700.0)

    low, high = float(mel(20.0)), float(mel(8000.0))
    step = (high - low) / 81
    points = mel(np.arange(256) * SR / 512)
    left = low + np.arange(80)[:, None] * step
    return np.maximum(0.0, np.minimum((points - left) / step, (left + 2 * step - points) / step))


def kaldi_fbank(audio: np.ndarray) -> np.ndarray:
    """(frames, 80) log mel energies like Kaldi's (25 ms Hamming window, 10 ms hop, no dither), mean removed."""
    x = np.asarray(audio, dtype=np.float64) * 32768.0
    if len(x) < 400:
        return np.zeros((0, 80), dtype=np.float32)
    frames = np.lib.stride_tricks.sliding_window_view(x, 400)[::160]
    frames = frames - frames.mean(axis=1, keepdims=True)
    emphasized = frames - 0.97 * np.concatenate((frames[:, :1], frames[:, :-1]), axis=1)
    power = np.abs(np.fft.rfft(emphasized * np.hamming(400), 512, axis=1))[:, :256] ** 2
    feats = np.log(np.maximum(power @ _kaldi_mel().T, np.finfo(np.float32).eps))
    return (feats - feats.mean(axis=0)).astype(np.float32)


# ---------------------------------------------------------------------------------------------------------------
# models
# ---------------------------------------------------------------------------------------------------------------
class SileroVad:
    """The shared network; each microphone stream keeps its own `VadState`."""

    FRAME = 512
    _CONTEXT = 64

    def __init__(self, path: Path) -> None:
        self._net = _session(path)
        self._rate = np.array(SR, dtype=np.int64)

    def new_state(self) -> "VadState":
        return VadState(np.zeros((2, 1, 128), dtype=np.float32), np.zeros(self._CONTEXT, dtype=np.float32))

    def probability(self, frame: np.ndarray, state: "VadState") -> float:
        """Chance that this 512 sample frame (float, -1 to 1) holds speech; updates `state`."""
        x = np.concatenate((state.context, frame)).astype(np.float32)
        out, state.memory = self._net.run(None, {"input": x[None], "state": state.memory, "sr": self._rate})
        state.context = x[-self._CONTEXT :]
        return float(out[0, 0])


@dataclass
class VadState:
    memory: np.ndarray
    context: np.ndarray


class SmartTurn:
    def __init__(self, path: Path) -> None:
        self._net = _session(path)

    def finished(self, audio: np.ndarray) -> float:
        """Chance that the speaker is done, judged from how the last 8 s sound."""
        out = self._net.run(None, {"input_features": whisper_log_mel(audio)[None]})[0]
        return float(np.reshape(out, -1)[0])


class SpeakerNet:
    def __init__(self, path: Path) -> None:
        self._net = _session(path)
        self._input = self._net.get_inputs()[0].name

    def embed(self, audio: np.ndarray) -> np.ndarray | None:
        """Unit-length voice print, or None for less than half a second of audio."""
        feats = kaldi_fbank(audio)
        if len(feats) < 48:
            return None
        vec = np.reshape(self._net.run(None, {self._input: feats[None]})[0], -1).astype(np.float32)
        norm = float(np.linalg.norm(vec))
        return vec / norm if norm > 0 else None


# ---------------------------------------------------------------------------------------------------------------
# files and lazy loading
# ---------------------------------------------------------------------------------------------------------------
def fetch(spec: ModelFile, folder: Path, timeout: float = 60.0) -> Path:
    """The verified file, downloading it when it is not there yet. Raises when it cannot be had intact."""
    path = folder / spec.name
    if path.is_file():
        with path.open("rb") as existing:
            if hashlib.file_digest(existing, "sha256").hexdigest() == spec.sha256:
                return path
        logger.warning("%s is damaged, downloading it again", path)
    folder.mkdir(parents=True, exist_ok=True)
    part = path.with_name(f"{path.name}.{os.getpid()}.part")
    digest = hashlib.sha256()
    try:
        with urllib.request.urlopen(spec.url, timeout=timeout) as resp, part.open("wb") as out:
            while chunk := resp.read(1 << 20):
                digest.update(chunk)
                out.write(chunk)
        if digest.hexdigest() != spec.sha256:
            raise ValueError(f"{spec.name}: expected sha256 {spec.sha256[:12]}, got {digest.hexdigest()[:12]}")
        part.replace(path)
    finally:
        part.unlink(missing_ok=True)
    return path


class SpeechModels:
    """Hands out the models that are ready. `preload` does the slow part (download, load) off the request path."""

    _BUILD: dict[str, Callable[[Path], Any]] = {
        "vad": SileroVad,
        "turn": SmartTurn,
        "speaker": SpeakerNet,
    }

    def __init__(self, folder: Path | None = None) -> None:
        self._folder = folder
        self._ready: dict[str, Any] = {}
        self._errors: dict[str, str] = {}
        self._lock = threading.Lock()

    def preload(self, wanted: tuple[str, ...] = ("vad", "turn", "speaker")) -> bool:
        """Fetch and load `wanted`; blocking, so run it in a thread. One failing model does not stop the others.

        True when all of them are ready. Safe to call again for the rest.
        """
        folder = self._folder or config_data_dir() / "models" / "speech"
        for key in wanted:
            with self._lock:
                if key in self._ready:
                    continue
                try:
                    self._ready[key] = self._BUILD[key](fetch(FILES[key], folder))
                    self._errors.pop(key, None)
                except Exception as exc:
                    self._errors[key] = f"{type(exc).__name__}: {exc}"[:200]
                    logger.warning("speech model %r unavailable, using the older method: %s", key, self._errors[key])
        return all(key in self._ready for key in wanted)

    def vad(self) -> SileroVad | None:
        return self._ready.get("vad")

    def turn(self) -> SmartTurn | None:
        return self._ready.get("turn")

    def speaker(self) -> SpeakerNet | None:
        return self._ready.get("speaker")

    @property
    def status(self) -> dict[str, str]:
        return {key: "ready" if key in self._ready else self._errors.get(key, "not loaded") for key in FILES}


MODELS = SpeechModels()

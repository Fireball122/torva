"""Speech-to-text: Parakeet on the CPU when configured, Faster-Whisper otherwise."""

from __future__ import annotations

import asyncio
import io
import logging
import threading
import time
import wave
from dataclasses import dataclass
from typing import Any

import numpy as np

from server.audio_dsp import condition_with_info
from server.config import Settings, load_runtime_config
from server.phrases import nearest_command, right_artist
from server.vocab import VOCAB, Correction

logger = logging.getLogger("torva.stt")

_ENGINES = ("parakeet", "whisper")
_PARAKEET_MODEL = "nemo-parakeet-tdt-0.6b-v2"
_PROMPT_MODES = ("prompt", "hotwords", "off")
# distil-small.en regurgitates a long glossary: a 300 character prompt gave 119% word error rate and 17 s
# worst-case latency in the offline eval, while 120 characters improved it. Longer prompts are refused.
MAX_PROMPT_CHARS = 200
# More words than anyone speaks per second means the decoder looped (usually on the prompt); see _runaway.
_MAX_WORDS_PER_SECOND = 5.0
GPU_RETRY_SECONDS = 600.0
TRANSCRIBE_LIMIT_S = 20.0  # a stuck GPU call would otherwise hold a device's audio loop, and its microphone, forever
# audio.stt keys in config.yaml -> Settings field names. main.py only maps the model keys into Settings, so the
# recognition options are read from the yaml here.
_YAML_KEYS = {
    "engine": "stt_engine",
    "beam_size": "whisper_beam_size",
    "condition_audio": "whisper_condition_audio",
    "prompt_mode": "whisper_prompt_mode",
    "prompt_chars": "whisper_prompt_chars",
    "correct_vocab": "whisper_correct_vocab",
    "no_speech_threshold": "whisper_no_speech_threshold",
    "log_prob_threshold": "whisper_log_prob_threshold",
}


@dataclass(frozen=True)
class SttOptions:
    engine: str
    beam_size: int
    condition: bool
    prompt_mode: str
    prompt_chars: int
    correct: bool
    no_speech_threshold: float
    log_prob_threshold: float


@dataclass(frozen=True)
class Transcript:
    """One recognition: the text handed to the router, the raw Whisper text, and what was changed on the way."""

    text: str
    raw: str
    corrections: tuple[Correction, ...] = ()
    input_rms: float = 0.0
    gain_db: float = 0.0
    ms: float = 0.0


def resolve_options(settings: Settings, yaml_stt: dict[str, Any] | None = None) -> SttOptions:
    """Settings (env) defaults, overridden by audio.stt in config.yaml. Invalid values raise."""
    values = {name: getattr(settings, name) for name in _YAML_KEYS.values()}
    for yaml_key, field in _YAML_KEYS.items():
        if yaml_stt and yaml_key in yaml_stt:
            values[field] = yaml_stt[yaml_key]
    beam = int(values["whisper_beam_size"])
    if not 1 <= beam <= 10:
        raise ValueError(f"whisper beam_size must be 1-10, got {beam}")
    engine = str(values["stt_engine"])
    if engine not in _ENGINES:
        raise ValueError(f"stt engine must be one of {_ENGINES}, got {engine!r}")
    mode = str(values["whisper_prompt_mode"])
    if mode not in _PROMPT_MODES:
        raise ValueError(f"whisper prompt_mode must be one of {_PROMPT_MODES}, got {mode!r}")
    if not 0 <= int(values["whisper_prompt_chars"]) <= MAX_PROMPT_CHARS:
        raise ValueError(f"whisper prompt_chars must be 0-{MAX_PROMPT_CHARS}, got {values['whisper_prompt_chars']}")
    return SttOptions(
        engine=engine,
        beam_size=beam,
        condition=bool(values["whisper_condition_audio"]),
        prompt_mode=mode,
        prompt_chars=int(values["whisper_prompt_chars"]),
        correct=bool(values["whisper_correct_vocab"]),
        no_speech_threshold=float(values["whisper_no_speech_threshold"]),
        log_prob_threshold=float(values["whisper_log_prob_threshold"]),
    )


def _runaway(text: str, seconds: float) -> bool:
    """True when a transcript has far more words than the audio could hold: a decoder loop, not speech."""
    return len(text.split()) > _MAX_WORDS_PER_SECOND * seconds + 4


def pcm_or_wav_to_float32(audio_bytes: bytes) -> tuple[np.ndarray, int]:
    """Decode WAV or raw 16 kHz mono PCM16 bytes to normalized float32 numpy array."""
    if len(audio_bytes) >= 12 and audio_bytes[:4] == b"RIFF" and audio_bytes[8:12] == b"WAVE":
        with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
            channels = wf.getnchannels()
            sample_rate = wf.getframerate()
            sampwidth = wf.getsampwidth()
            frames = wf.readframes(wf.getnframes())
        if sampwidth != 2:
            raise ValueError(f"Unsupported WAV sample width: {sampwidth}")
        pcm = np.frombuffer(frames, dtype=np.int16)
        if channels > 1:
            pcm = pcm.reshape(-1, channels).mean(axis=1).astype(np.int16)
        return pcm.astype(np.float32) / 32768.0, sample_rate

    # Raw 16-bit little-endian mono PCM at 16 kHz
    usable = len(audio_bytes) - (len(audio_bytes) % 2)
    if usable <= 0:
        return np.zeros(0, dtype=np.float32), 16000
    pcm = np.frombuffer(audio_bytes[:usable], dtype=np.int16)
    return pcm.astype(np.float32) / 32768.0, 16000


def compute_rms(audio_bytes: bytes) -> float:
    """Compute normalized RMS level [0.0, 1.0] for raw PCM16 bytes."""
    usable = len(audio_bytes) - (len(audio_bytes) % 2)
    if usable <= 0:
        return 0.0
    pcm = np.frombuffer(audio_bytes[:usable], dtype=np.int16).astype(np.float32) / 32768.0
    if pcm.size == 0:
        return 0.0
    rms = float(np.sqrt(np.mean(np.square(pcm))))
    return min(1.0, max(0.0, rms))


class WhisperSTT:
    """Thread-safe recognizer: Parakeet (CPU) or Faster-Whisper."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._model: Any = None
        self._parakeet: Any = None
        self._parakeet_error: str | None = None
        self._lock = threading.Lock()
        self._load_error: str | None = None
        # The GPU is much faster (about 70 ms vs 900 ms) but must never be the reason voice input dies.
        self._device = settings.whisper_device
        self._compute_type = settings.whisper_compute_type
        self._fallback_reason: str | None = None
        self._fallback_at = 0.0
        self._gpu_retry: threading.Thread | None = None
        self.options = resolve_options(settings, load_runtime_config().get("audio", {}).get("stt", {}))
        self.vocab = VOCAB

    @property
    def is_loaded(self) -> bool:
        """Return True when a speech model is initialized."""
        return self._model is not None or self._parakeet is not None

    @property
    def status(self) -> dict[str, Any]:
        """Return health metadata for STT."""
        parakeet = self.options.engine == "parakeet" and self._parakeet_error is None
        return {
            "model": _PARAKEET_MODEL if parakeet else self._settings.whisper_model,
            "device": "cpu" if parakeet else self._device,
            "compute_type": "int8" if parakeet else self._compute_type,
            "parakeet_error": self._parakeet_error,
            "fallback_reason": self._fallback_reason,
            "loaded": self.is_loaded,
            "error": self._load_error,
            "beam_size": self.options.beam_size,
            "condition_audio": self.options.condition,
            "prompt_mode": self.options.prompt_mode,
        }

    def _ensure_parakeet(self) -> Any:
        """The Parakeet model, or None when it is not configured or cannot run (then Whisper answers instead)."""
        if self.options.engine != "parakeet" or self._parakeet_error is not None:
            return None
        if self._parakeet is not None:
            return self._parakeet
        with self._lock:
            if self._parakeet is None and self._parakeet_error is None:
                try:
                    import onnx_asr
                    import onnxruntime

                    options = onnxruntime.SessionOptions()
                    options.intra_op_num_threads = self._settings.whisper_cpu_threads
                    self._parakeet = onnx_asr.load_model(
                        _PARAKEET_MODEL, quantization="int8", sess_options=options, providers=["CPUExecutionProvider"]
                    )
                except Exception as exc:
                    self._parakeet_error = f"{type(exc).__name__}: {exc}"[:200]
                    logger.warning("Parakeet unavailable, using Whisper: %s", self._parakeet_error)
        return self._parakeet

    def _ensure_model(self) -> Any:
        if self._model is not None:
            return self._model
        with self._lock:
            if self._model is not None:
                return self._model
            from faster_whisper import WhisperModel

            logger.info(
                "Loading Faster-Whisper model=%s device=%s compute=%s",
                self._settings.whisper_model,
                self._settings.whisper_device,
                self._settings.whisper_compute_type,
            )
            try:
                self._model = WhisperModel(
                    self._settings.whisper_model,
                    device=self._device,
                    compute_type=self._compute_type,
                    cpu_threads=self._settings.whisper_cpu_threads,
                )
            except Exception as exc:
                if self._device == "cpu":
                    raise
                self._use_cpu_locked(f"load failed on {self._device}: {exc}")
            self._load_error = None
            return self._model

    def _use_cpu_locked(self, reason: str) -> None:
        """Fall back to the CPU model. Caller holds self._lock."""
        from faster_whisper import WhisperModel

        logger.warning("Whisper falling back to CPU: %s", reason)
        self._device, self._compute_type, self._fallback_reason = "cpu", "int8", reason[:200]
        self._fallback_at = time.monotonic()
        self._model = WhisperModel(
            self._settings.whisper_model, device="cpu", compute_type="int8", cpu_threads=self._settings.whisper_cpu_threads
        )

    def _leave_gpu(self, reason: str) -> None:
        with self._lock:
            if self._device != "cpu":
                self._use_cpu_locked(reason)

    def _maybe_retry_gpu(self) -> None:
        """After a while on the CPU, try the GPU again in the background: one memory hiccup must not leave speech
        recognition about ten times slower until the next restart."""
        if self._fallback_reason is None or time.monotonic() - self._fallback_at < GPU_RETRY_SECONDS:
            return
        if self._gpu_retry is not None and self._gpu_retry.is_alive():
            return
        self._fallback_at = time.monotonic()
        self._gpu_retry = threading.Thread(target=self._retry_gpu, name="whisper-gpu-retry", daemon=True)
        self._gpu_retry.start()

    def _retry_gpu(self) -> None:
        from faster_whisper import WhisperModel

        s = self._settings
        try:
            model = WhisperModel(
                s.whisper_model, device=s.whisper_device, compute_type=s.whisper_compute_type, cpu_threads=s.whisper_cpu_threads
            )
            list(model.transcribe(np.zeros(16000, dtype=np.float32), language="en")[0])  # memory errors only show up here
        except Exception as exc:
            logger.warning("Whisper is staying on the CPU, the GPU is still unavailable: %s", exc)
            return
        with self._lock:
            self._model = model
            self._device, self._compute_type, self._fallback_reason = s.whisper_device, s.whisper_compute_type, None
        logger.info("Whisper is back on %s", s.whisper_device)

    def _run_model(self, samples: np.ndarray, *, prompt: bool = True) -> str:
        parakeet = self._ensure_parakeet()
        if parakeet is not None:
            try:
                return str(parakeet.recognize(samples, sample_rate=16000)).strip()
            except Exception:
                logger.exception("Parakeet failed on this clip; using Whisper")
        model = self._ensure_model()
        opts = self.options
        extra: dict[str, Any] = {}
        if prompt and opts.prompt_mode != "off":
            text = self.vocab.hotwords(opts.prompt_chars) if opts.prompt_mode == "hotwords" else self.vocab.current_prompt(opts.prompt_chars)
            if text:
                extra["hotwords" if opts.prompt_mode == "hotwords" else "initial_prompt"] = text
        segments, _ = model.transcribe(
            samples,
            language="en",
            beam_size=opts.beam_size,
            vad_filter=True,
            condition_on_previous_text=False,
            no_speech_threshold=opts.no_speech_threshold,
            log_prob_threshold=opts.log_prob_threshold,
            **extra,
        )
        # Segments are lazy: CUDA errors (OOM, missing libs) surface while iterating, not on the call above.
        return " ".join(seg.text.strip() for seg in segments if seg.text.strip()).strip()

    def _transcribe_sync(self, audio_bytes: bytes, wake: bool = False) -> Transcript:
        started = time.perf_counter()
        self._maybe_retry_gpu()
        samples, sample_rate = pcm_or_wav_to_float32(audio_bytes)
        if samples.size < int(sample_rate * 0.15):
            return Transcript("", "")
        if sample_rate != 16000 and samples.size > 0:
            # Linear resample to 16 kHz if browser/device sent non-16k WAV
            target_len = max(1, int(round(samples.size * 16000 / sample_rate)))
            x_old = np.linspace(0.0, 1.0, num=samples.size, endpoint=False)
            x_new = np.linspace(0.0, 1.0, num=target_len, endpoint=False)
            samples = np.interp(x_new, x_old, samples).astype(np.float32)

        # Conditioning runs on every path (utterances, wake verification, enrollment) because it lives here.
        input_rms = gain_db = 0.0
        if self.options.condition:
            samples, info = condition_with_info(samples, 16000)
            input_rms, gain_db = info.in_rms, info.gain_db
        # The wake clip must be judged on what was said, not on what the household usually asks for.
        use_prompt = not wake
        try:
            raw = self._run_model(samples, prompt=use_prompt)
        except Exception as exc:
            if self._device == "cpu":
                raise
            self._leave_gpu(f"transcribe failed on {self._device}: {exc}")
            raw = self._run_model(samples, prompt=use_prompt)
        if use_prompt and self.options.prompt_mode != "off" and _runaway(raw, samples.size / 16000):
            logger.warning("Whisper looped with the vocabulary prompt (%d words); retrying without it", len(raw.split()))
            raw = self._run_model(samples, prompt=False)
        text, fixes = raw, []
        if self.options.correct and not wake:
            text, fixes = self.vocab.correct_detailed(raw)
            singer = right_artist(text, self.vocab.names("track"))
            if singer is not None:
                text, heard, artist, score = singer
                fixes = [*fixes, Correction(heard, artist, "singer", round(score, 3))]
            snapped = nearest_command(text)
            if snapped is not None:
                fixes = [*fixes, Correction(text, snapped[0], "phrase", round(snapped[1], 3))]
                text = snapped[0]
        return Transcript(text, raw, tuple(fixes), input_rms, gain_db, (time.perf_counter() - started) * 1000.0)

    async def preload(self) -> None:
        """Warm up the speech model in a worker thread without blocking startup."""
        try:
            if await asyncio.to_thread(self._ensure_parakeet) is None:
                await asyncio.to_thread(self._ensure_model)
        except Exception as exc:
            self._load_error = str(exc)
            logger.warning("Whisper preload failed: %s", exc)

    async def transcribe_detailed(self, audio_bytes: bytes, *, wake: bool = False) -> Transcript:
        """Like `transcribe`, with the raw Whisper text, vocabulary corrections and input level.

        `wake=True` is for second-stage wake verification: conditioned audio, but no vocabulary prompt and no
        corrections, so the clip is judged on what was actually said.
        """
        # Loading the model the first time may take minutes; a loaded one that takes this long is stuck.
        limit = TRANSCRIBE_LIMIT_S if self.is_loaded else None
        try:
            try:
                return await asyncio.wait_for(asyncio.to_thread(self._transcribe_sync, audio_bytes, wake), limit)
            except asyncio.TimeoutError:
                if self._device == "cpu" or self._parakeet is not None:
                    raise
                await asyncio.to_thread(self._leave_gpu, f"no answer from {self._device} in {limit:.0f} s")
                return await asyncio.wait_for(asyncio.to_thread(self._transcribe_sync, audio_bytes, wake), limit)
        except Exception as exc:
            self._load_error = str(exc)
            logger.exception("Whisper transcription failed")
            raise

    async def transcribe(self, audio_bytes: bytes, *, wake: bool = False) -> str:
        """Transcribe PCM16 or WAV audio bytes asynchronously; conditioning and vocabulary help are built in."""
        return (await self.transcribe_detailed(audio_bytes, wake=wake)).text

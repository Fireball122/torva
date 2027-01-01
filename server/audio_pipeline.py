"""16 kHz PCM audio pipeline: ring buffer, openWakeWord runner, VAD capture, chimes."""

from __future__ import annotations

import io
import json
import logging
import sys
import threading
import time
import wave
from pathlib import Path
from typing import Any

import numpy as np

from server.aec import AecConfig, AecManager
from server.config import Settings, config_data_dir, config_wakeword_dir, load_runtime_config, read_wake_state
from server.local_player import PLAYER
from server.speech_models import MODELS
from server.stt import WhisperSTT
from server.tts import StreamingTTS
from server.wake_background import PATIENCE
from server.wakeword_enroller import SAMPLE_RATE, VadSlicer
from server.whisper_detect import AdaptiveBaseline, detect_whisper, is_night_hint

logger = logging.getLogger("torva.audio")

FRAME_SAMPLES = 1280  # openWakeWord streaming frame = 80 ms @ 16 kHz
FRAME_BYTES = FRAME_SAMPLES * 2


class PcmRingBuffer:
    """Fixed-duration ring of raw 16 kHz mono PCM16 bytes."""

    def __init__(self, seconds: float = 3.0) -> None:
        self.max_bytes = int(seconds * SAMPLE_RATE) * 2
        self._buf = bytearray()

    def append(self, pcm: bytes) -> None:
        if not pcm:
            return
        self._buf.extend(pcm)
        if len(self._buf) > self.max_bytes:
            del self._buf[: len(self._buf) - self.max_bytes]

    def snapshot(self, seconds: float | None = None) -> bytes:
        if seconds is None:
            return bytes(self._buf)
        n = int(seconds * SAMPLE_RATE) * 2
        return bytes(self._buf[-n:]) if n < len(self._buf) else bytes(self._buf)

    def clear(self) -> None:
        self._buf.clear()


class WakeWordRuntime:
    """Thin wrapper around an openWakeWord ONNX model (one streaming state per device)."""

    def __init__(
        self,
        model_path: str | Path | None,
        phrase: str = "",
        threshold: float = 0.5,
    ) -> None:
        self.phrase = phrase
        self.threshold = threshold
        self.model_path: str | None = None
        self.model: Any = None
        self.error: str | None = None
        self.last_score = 0.0
        self.last_detect_at = 0.0
        if model_path:
            self.load(model_path, phrase, threshold)

    @staticmethod
    def resolve_model_path(model_path: str | Path) -> Path:
        p = Path(model_path)
        if p.is_absolute():
            return p
        base = config_wakeword_dir()
        candidate = base / p
        if candidate.exists():
            return candidate
        return p

    @property
    def loaded(self) -> bool:
        return self.model is not None

    def load(self, model_path: str | Path, phrase: str = "", threshold: float = 0.5) -> bool:
        """Load or hot-swap the ONNX wake model. Returns True when active."""
        path = self.resolve_model_path(model_path)
        self.phrase = phrase or self.phrase
        self.threshold = float(threshold or 0.5)
        if not path.exists():
            self.model = None
            self.model_path = str(path)
            self.error = f"Model file not found: {path}"
            return False
        try:
            from openwakeword.model import Model

            model = Model(wakeword_model_paths=[str(path)])
            self.model = model
            self.model_path = str(path)
            self.error = None
            logger.info("Loaded wake-word model %s for phrase %r", path, self.phrase)
            self.reset()
            return True
        except Exception as exc:
            logger.exception("Failed to load wake-word model %s", path)
            self.model = None
            self.model_path = str(path)
            self.error = str(exc)
            return False

    def unload(self) -> None:
        self.model = None
        self.model_path = None

    def reset(self) -> None:
        """Reset streaming feature buffers after a detection or barge-in."""
        model = self.model
        if model is None:
            return
        try:
            if hasattr(model, "reset"):
                model.reset()
                return
            if hasattr(model, "preprocessor") and hasattr(model.preprocessor, "feature_buffer"):
                from openwakeword.utils import AudioFeatures

                fresh = AudioFeatures()
                model.preprocessor.feature_buffer = fresh.feature_buffer
                # Reset mel buffers as well.
                model.preprocessor.melspectrogram_buffer = fresh.melspectrogram_buffer
                model.preprocessor.raw_data_buffer.clear()
                model.preprocessor.accumulated_samples = 0
        except Exception:
            pass

    def predict(self, pcm_frame: bytes) -> float:
        """Score a 1280-sample (80 ms) PCM16 frame; returns score in [0, 1]."""
        if self.model is None:
            return 0.0
        usable = len(pcm_frame) - (len(pcm_frame) % 2)
        if usable <= 0:
            return 0.0
        arr = np.frombuffer(pcm_frame[:usable], dtype=np.int16)
        try:
            out = self.model.predict(arr)
        except Exception as exc:
            logger.debug("wakeword predict failed: %s", exc)
            return 0.0
        if not out:
            return 0.0
        score = max(float(v) for v in out.values())
        self.last_score = score
        return score

    def status(self) -> dict[str, Any]:
        return {
            "phrase": self.phrase,
            "model_path": self.model_path,
            "threshold": self.threshold,
            "loaded": self.loaded,
            "error": self.error,
            "last_score": round(self.last_score, 4),
        }


class DeviceWakeRunner:
    """Per-device streaming wake detector + ring buffer + cooldown."""

    def __init__(self, pipeline: "AudioPipeline", device_id: str, ring_seconds: float = 3.0) -> None:
        self.pipeline = pipeline
        self.device_id = device_id
        self.ring = PcmRingBuffer(ring_seconds)
        self.wake = WakeWordRuntime(
            pipeline.wake_model_path, pipeline.wake_phrase, pipeline.wake_threshold
        )
        self._pending = bytearray()
        self._lock = threading.RLock()
        self.cooldown_until = 0.0
        self.enabled = True
        self._hot_frames = 0

    def reload_wake_model(self) -> bool:
        """Reload model from the pipeline's current active config (hot swap)."""
        with self._lock:
            return self.wake.load(
                self.pipeline.wake_model_path or "",
                self.pipeline.wake_phrase,
                self.pipeline.wake_threshold,
            )

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            self.enabled = enabled
            if not enabled:
                self._pending.clear()

    def feed(self, pcm: bytes) -> dict[str, Any] | None:
        """Feed PCM; return {'score', 'pre_roll'} when the wake phrase is detected."""
        self.ring.append(pcm)
        if not self.enabled or not self.wake.loaded:
            return None
        with self._lock:
            self._pending.extend(pcm)
            best = 0.0
            while len(self._pending) >= FRAME_BYTES:
                frame = bytes(self._pending[:FRAME_BYTES])
                del self._pending[:FRAME_BYTES]
                score = self.wake.predict(frame)
                if score > best:
                    best = score
                now = time.time()
                # One hot frame is usually a sound-alike; the name stays hot for several.
                self._hot_frames = self._hot_frames + 1 if score >= self.wake.threshold else 0
                if self._hot_frames >= self.pipeline.wake_patience and now >= self.cooldown_until:
                    self.cooldown_until = now + self.pipeline.wake_cooldown_ms / 1000.0
                    # Keep the last ~1.5 s preceding the detection for STT/capture.
                    pre_roll = self.ring.snapshot(1.5)
                    self.reset_stream()
                    self.wake.last_detect_at = now
                    return {"score": round(score, 4), "pre_roll": pre_roll}
        return None

    def reset_stream(self) -> None:
        with self._lock:
            self._pending.clear()
            self._hot_frames = 0
            self.wake.reset()


# Smart Turn is asked once per pause whether the speaker sounds done.
TURN_ASK_MS = 320  # into the pause
TURN_OPEN = 0.3  # mid-thought: give more time ...
TURN_OPEN_SILENCE_MS = 1300
TURN_OPEN_SPEECH_MS = 1500  # ... except for short orders, which it often takes for unfinished ("Stop the alarm.")


class UtteranceCollector:
    """Collects a single spoken utterance after wake or during push-to-talk."""

    def __init__(
        self,
        *,
        pre_roll: bytes = b"",
        silence_ms: int = 700,
        max_seconds: float = 12.0,
        min_speech_ms: int = 250,
        start_wait_seconds: float = 0.0,
    ) -> None:
        self.slicer = VadSlicer(
            frame_ms=30,
            aggressiveness=2,
            min_speech_ms=min_speech_ms,
            max_speech_ms=int(max_seconds * 1000),
            trailing_silence_ms=silence_ms,
            vad=MODELS.vad(),
        )
        self.silence_ms = silence_ms
        self._asked_at = -1  # speech heard when Smart Turn was last asked: more speech means a new pause
        self.pre_roll = pre_roll
        # The byte budget covers the wait for the user to start plus the utterance itself; otherwise a late
        # start eats into (and truncates) what they say.
        self.max_bytes = int((max_seconds + start_wait_seconds) * SAMPLE_RATE) * 2
        self.raw = bytearray()
        self.started_at = time.time()
        self.done = False
        self.clip: bytes | None = None
        self._primed = False

    def feed(self, pcm: bytes) -> bytes | None:
        """Feed streaming PCM; returns a completed utterance clip when silence is detected."""
        if self.done:
            return None
        if not self._primed:
            self._primed = True
            if self.pre_roll:
                self.raw.extend(self.pre_roll)
                clips = self.slicer.process(self.pre_roll)
                if clips:
                    self.done = True
                    self.clip = clips[0]
                    return self.clip
        if self._asked_at >= 0 and self.slicer.speech_ms != self._asked_at:
            self._asked_at = -1
            self.slicer.trailing_silence_ms = self.silence_ms  # they went on talking
        self.raw.extend(pcm)
        clips = self.slicer.process(pcm)
        if clips:
            self.done = True
            # Prefer the first VAD-sliced clip; fall back to accumulated audio.
            self.clip = clips[0]
            return self.clip
        if len(self.raw) >= self.max_bytes:
            self.done = True
            clip = self.slicer.flush()
            self.clip = clip or bytes(self.raw[: self.max_bytes])
            return self.clip
        return None

    @property
    def in_speech(self) -> bool:
        return self.slicer.in_speech

    def pause_to_judge(self) -> tuple[bytes, int] | None:
        """(the audio so far, a ticket for `judged`) once per pause, when it is worth asking whether they are done."""
        ear = self.slicer
        if self.done or not ear.in_speech or ear.silence_ms < TURN_ASK_MS or self._asked_at == ear.speech_ms:
            return None
        if ear.speech_ms < TURN_OPEN_SPEECH_MS:
            return None
        self._asked_at = ear.speech_ms
        return ear.open_clip, ear.speech_ms

    def judged(self, ticket: int, finished: float) -> None:
        """Smart Turn's answer for a pause; ignored when the speaker has gone on since.

        It only ever buys time. Finishing early on a confident "done" saved 0.3 s, but on saved requests it cut "Set an
        alarm ... for 9:12" after three words: that is a whole sentence too.
        """
        if self.done or not self.slicer.in_speech or self.slicer.speech_ms != ticket:
            return
        if finished <= TURN_OPEN:
            self.slicer.trailing_silence_ms = max(self.silence_ms, TURN_OPEN_SILENCE_MS)

    def finish(self) -> bytes:
        """Force-finish capture (push-to-talk release)."""
        self.done = True
        if self.clip is None:
            tail = self.slicer.flush()
            self.clip = tail or bytes(self.raw)
        return self.clip or b""


def make_chime(kind: str = "wake", sample_rate: int = 24000) -> bytes:
    """Synthesize a short pleasant PCM16 WAV chime for wake/thinking/done/error."""
    patterns: dict[str, list[tuple[float, float]]] = {
        "wake": [(880.0, 0.09), (1174.66, 0.13)],
        "listening": [(987.77, 0.07), (1318.51, 0.09)],
        "thinking": [(659.25, 0.06), (0.0, 0.03), (783.99, 0.06)],
        "done": [(1174.66, 0.09), (880.0, 0.16)],
        "error": [(329.63, 0.12), (246.94, 0.18)],
    }
    notes = patterns.get(kind, patterns["wake"])
    chunks: list[np.ndarray] = []
    for freq, dur in notes:
        n = int(sample_rate * dur)
        if freq <= 0:
            chunks.append(np.zeros(n, dtype=np.float32))
            continue
        t = np.arange(n, dtype=np.float32) / sample_rate
        env = np.minimum(1.0, t / 0.012) * np.exp(-t * (4.0 / max(dur, 0.05)))
        wave_arr = np.sin(2 * np.pi * freq * t) * env * 0.32
        chunks.append(wave_arr.astype(np.float32))
    if not chunks:
        return b""
    audio = np.concatenate(chunks)
    pcm = np.clip(audio * 32767.0, -32768, 32767).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


class AudioPipeline:
    """Shared audio services and per-device wake runners."""

    _levels_path: Path | None = None  # where the usual speaking levels are kept between restarts
    _speak_up_until: dict[str, float] = {}  # device id -> no whispered replies before this time

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        cfg = load_runtime_config()
        audio_cfg = cfg.get("audio", {})
        self.sample_rate = int(audio_cfg.get("sample_rate", 16000))
        self.wake_cooldown_ms = int(audio_cfg.get("wake_cooldown_ms", 1400))
        self.wake_patience = max(1, int(audio_cfg.get("wake_patience", PATIENCE)))
        self.ring_seconds = float(audio_cfg.get("ring_seconds", 3.0))
        self.stt = WhisperSTT(settings)
        self.tts = StreamingTTS(settings, cache_dir=config_data_dir(cfg) / "tts_cache")
        if "pytest" not in sys.modules:
            self._levels_path = config_data_dir(cfg) / "speaking_levels.json"
        # per-device usual speaking level, for whisper detection
        self._baselines: dict[str, AdaptiveBaseline] = self._load_levels()
        self._speak_up_until = {}
        # Echo cancellation: what the speaker plays (TTS chunks, the display's music) is subtracted from the mic.
        self.aec = AecManager(AecConfig.from_config(cfg), fetch_track=self._fetch_music_track)
        PLAYER.observers["aec"] = self.aec.on_player_event
        self.wake_phrase = ""
        self.wake_model_path: str | None = None
        self.wake_threshold = 0.5
        self._runners: dict[str, DeviceWakeRunner] = {}
        self._runners_lock = threading.Lock()
        self._chimes: dict[str, bytes] = {}
        self._on_model_swap: list[Any] = []
        self.reload_wakeword_config()
        for kind in ("wake", "listening", "thinking", "done", "error"):
            self._chimes[kind] = make_chime(kind)

    def reload_wakeword_config(self) -> dict[str, Any]:
        """Load active wake-word model path/phrase from active.json + config.yaml."""
        cfg = load_runtime_config()
        ww = cfg.get("wakeword", {})
        state = read_wake_state()
        phrase = str(state.get("phrase") or ww.get("phrase") or "")
        model = str(state.get("active_model") or ww.get("active_model") or "")
        threshold = float(state.get("threshold") or ww.get("threshold") or 0.5)
        self.wake_phrase = phrase
        self.wake_threshold = threshold
        verify_cfg = ww.get("verify") or {}
        self.wake_verify_enabled = bool(verify_cfg.get("enabled", True))
        self.wake_verify_delay_ms = int(verify_cfg.get("delay_ms", 250))
        self.wake_verify_timeout_s = float(verify_cfg.get("timeout_seconds", 4.0))
        self.wake_verify_skip_above = float(verify_cfg.get("skip_above", 0.0))
        self.wake_verify_lenient = bool(verify_cfg.get("lenient", False))
        if model:
            resolved = WakeWordRuntime.resolve_model_path(model)
            self.wake_model_path = str(resolved) if resolved.exists() else str(resolved)
        else:
            self.wake_model_path = None
        return self.wake_status()

    def wake_needs_verify(self, score: float) -> bool:
        """Whisper verification applies unless the acoustic score is already above the configured skip level."""
        return (
            self.wake_verify_enabled
            and bool(self.wake_phrase)
            and (self.wake_verify_skip_above <= 0.0 or score < self.wake_verify_skip_above)
        )

    def configure_wakeword(self, model_path: str, phrase: str, threshold: float = 0.5) -> dict[str, Any]:
        """Hot-swap the active wake model for all device runners."""
        self.wake_phrase = phrase
        self.wake_threshold = float(threshold or 0.5)
        resolved = WakeWordRuntime.resolve_model_path(model_path)
        self.wake_model_path = str(resolved)
        for runner in self._runners.values():
            runner.reload_wake_model()
        return self.wake_status()

    def wake_status(self) -> dict[str, Any]:
        loaded = bool(self.wake_model_path and Path(self.wake_model_path).exists())
        return {
            "phrase": self.wake_phrase,
            "model_path": self.wake_model_path,
            "threshold": self.wake_threshold,
            "loaded": loaded,
            "enabled": bool(self.wake_phrase and loaded),
        }

    async def _fetch_music_track(self, item_id: str) -> bytes | None:
        """The server's own copy of a Jellyfin track, for use as the echo reference (not played from here)."""
        import httpx
        from urllib.parse import quote

        music_cfg = (load_runtime_config().get("tools") or {}).get("music") or {}
        base = str(self.settings.jellyfin_url or music_cfg.get("jellyfin_url") or "").rstrip("/")
        key = str(self.settings.jellyfin_api_key or music_cfg.get("api_key") or "")
        headers = {"Accept": "audio/*"}
        if key:
            headers["X-Emby-Token"] = key
            headers["Authorization"] = f'MediaBrowser Token="{key}", Client="Torva", Device="Torva", DeviceId="torva", Version="3.0"'
        limit = 120 * 1024 * 1024
        tid = quote(item_id, safe="")
        # The original file first (no transcode, so fast); the display gets a normalised MP3 of the same audio.
        attempts = (
            (f"{base}/Audio/{tid}/stream", {"static": "true"}),
            (f"{base}/Audio/{tid}/universal", {"Container": "mp3", "AudioCodec": "mp3"}),
        )
        async with httpx.AsyncClient(timeout=30.0) as client:
            for url, params in attempts:
                async with client.stream("GET", url, headers=headers, params=params) as resp:
                    if resp.status_code != 200:
                        continue
                    buf = bytearray()
                    async for chunk in resp.aiter_bytes(64 * 1024):
                        buf.extend(chunk)
                        if len(buf) > limit:
                            logger.warning("aec: track %s is over %d MB; no music reference for it", item_id, limit >> 20)
                            return None
                    return bytes(buf)
        return None

    def aec_status(self, device_id: str | None = None) -> dict[str, Any]:
        """Echo canceller state: active, erle_db, converged, delay_ms (per device, or all devices)."""
        return self.aec.status(device_id)

    def get_runner(self, device_id: str) -> DeviceWakeRunner:
        with self._runners_lock:
            runner = self._runners.get(device_id)
            if runner is None:
                runner = DeviceWakeRunner(self, device_id, self.ring_seconds)
                self._runners[device_id] = runner
            return runner

    def runner_status(self, device_id: str | None = None) -> dict[str, Any]:
        with self._runners_lock:
            if device_id:
                runner = self._runners.get(device_id)
                status = runner.wake.status() if runner else self.wake_status()
                return {**status, "aec": self.aec.status(device_id)}
            return {
                "devices": {did: {**r.wake.status(), "aec": self.aec.status(did)} for did, r in self._runners.items()},
                **self.wake_status(),
            }

    def chime(self, kind: str = "wake") -> bytes:
        return self._chimes.get(kind) or self._chimes["wake"]

    def _load_levels(self) -> dict[str, AdaptiveBaseline]:
        path = self._levels_path
        if path is None or not path.is_file():
            return {}
        try:
            stored = json.loads(path.read_text(encoding="utf-8"))
            return {str(device): AdaptiveBaseline(levels=levels) for device, levels in stored.items()}
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            logger.warning("could not read %s, learning the usual speaking level again: %s", path, exc)
            return {}

    def _save_levels(self) -> None:
        if self._levels_path is None:
            return
        part = self._levels_path.with_suffix(".part")
        levels = {device: [round(v, 5) for v in b.levels] for device, b in self._baselines.items()}
        try:
            part.write_text(json.dumps(levels), encoding="utf-8")
            part.replace(self._levels_path)
        except OSError as exc:
            logger.warning("could not keep the usual speaking levels: %s", exc)

    def speak_up(self, device_id: str, hours: float = 12.0) -> None:
        """Someone could not hear a whispered reply: answer this device out loud for the rest of the day."""
        self._speak_up_until[device_id] = time.time() + hours * 3600

    def detect_whisper(
        self, pcm: bytes, *, room_rms: float = 0.01, lux: float | None = None, device_id: str = "", playback_active: bool = False
    ) -> dict[str, Any]:
        """Analyze a captured PCM16 utterance for whispered speech.

        Loudness is judged against this device's own usual speaking level, and music or Torva's own voice playing
        from the device (`playback_active`) means "not a whisper" unless the voicing evidence is strong.
        """
        usable = len(pcm) - (len(pcm) % 2)
        if usable <= 0:
            return detect_whisper(np.zeros(0, dtype=np.int16), sample_rate=self.sample_rate, room_rms=room_rms, lux=lux)
        arr = np.frombuffer(pcm[:usable], dtype=np.int16)
        baseline = self._baselines.setdefault(device_id or "-", AdaptiveBaseline())
        before = baseline.levels
        result = baseline.detect(
            arr,
            sample_rate=self.sample_rate,
            playback_active=playback_active,
            room_rms=room_rms,
            night_hint=is_night_hint(),
            lux=lux,
        )
        if baseline.levels != before:
            self._save_levels()
        if self._speak_up_until.get(device_id, 0.0) > time.time():
            result["is_whisper"] = False
        return result

    def playback_active(self, device_id: str) -> bool:
        """True while music or a spoken reply is coming out of this device's speaker."""
        return bool(PLAYER.active or self.aec.status(device_id).get("active"))

    async def synthesize(
        self, text: str, whisper_mode: bool = False, voice: str | None = None, speed: float | None = None
    ) -> Any:
        return await self.tts.synthesize(text, whisper_mode=whisper_mode, voice=voice, speed=speed)

    async def warmup_tts(self) -> bool:
        return await self.tts.warmup()

    async def close(self) -> None:
        await self.tts.close()

    def status(self) -> dict[str, Any]:
        return {
            "stt": self.stt.status,
            "tts": self.tts.status,
            "wakeword": self.wake_status(),
            "aec": self.aec.status(),
            "devices": len(self._runners),
        }

"""Walk-around custom wake-word enrollment: VAD slicing, room noise, Whisper majority vote."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import re
import shutil
import time
import uuid
import wave
from collections import Counter, deque
from pathlib import Path
from typing import Any, Awaitable, Callable

import numpy as np

from server.config import config_wakeword_dir, load_runtime_config
from server.speech_models import SileroVad

logger = logging.getLogger("torva.enroller")

SAMPLE_RATE = 16000
SAMPLE_WIDTH = 2
CHANNELS = 1


def pcm16_to_wav(pcm: bytes, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Wrap raw mono PCM16 bytes in a RIFF WAVE container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(SAMPLE_WIDTH)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def wav_to_pcm16(audio_bytes: bytes) -> tuple[bytes, int]:
    """Decode WAV bytes to mono PCM16 at 16 kHz (or return raw PCM as-is)."""
    if len(audio_bytes) >= 12 and audio_bytes[:4] == b"RIFF" and audio_bytes[8:12] == b"WAVE":
        with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
            channels = wf.getnchannels()
            rate = wf.getframerate()
            width = wf.getsampwidth()
            frames = wf.readframes(wf.getnframes())
        if width != 2:
            raise ValueError(f"Unsupported WAV sample width: {width}")
        pcm = np.frombuffer(frames, dtype=np.int16)
        if channels > 1:
            pcm = pcm.reshape(-1, channels).mean(axis=1).astype(np.int16)
        if rate != SAMPLE_RATE:
            x_old = np.linspace(0.0, 1.0, num=pcm.size, endpoint=False)
            target = max(1, int(round(pcm.size * SAMPLE_RATE / rate)))
            x_new = np.linspace(0.0, 1.0, num=target, endpoint=False)
            pcm = np.interp(x_new, x_old, pcm).astype(np.float32).astype(np.int16)
        return pcm.tobytes(), SAMPLE_RATE
    return audio_bytes, SAMPLE_RATE


def normalize_phrase(text: str) -> str:
    """Normalize a transcript for majority-vote comparison."""
    cleaned = re.sub(r"[^a-z0-9' ]+", " ", (text or "").lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def slugify_phrase(phrase: str) -> str:
    """Convert a wake phrase into a safe filesystem/model slug."""
    slug = re.sub(r"[^a-z0-9]+", "_", normalize_phrase(phrase)).strip("_")
    return slug or "custom_wake"


def phrase_similarity(a: str, b: str) -> float:
    """Simple token Jaccard + character ratio similarity between two transcripts."""
    na, nb = normalize_phrase(a), normalize_phrase(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    ta, tb = set(na.split()), set(nb.split())
    union = ta | tb
    jaccard = len(ta & tb) / len(union) if union else 0.0
    # Longest common substring ratio for near-miss STT spellings.
    import difflib

    ratio = difflib.SequenceMatcher(None, na, nb).ratio()
    return max(jaccard, ratio * 0.85)


# Silero's chance of speech that opens a clip, and the lower one that keeps it open through soft syllables.
SPEECH_CLEAR = 0.5  # Silero, 0..1
SPEECH_GOES_ON = 0.35
CLEARLY_HEARD_MS = 300  # after this much speech Silero is trusted with this voice: far-off ones it may not hear at all
NOISE_COUNTS = 0.4  # of a pause, while webrtcvad still takes the room for speech


class VadSlicer:
    """Streaming slicer that yields speech clips from 16 kHz PCM16 audio.

    webrtcvad hears quiet, far-off speech but takes a television or a fan for speech too, so a clip may never end. It
    starts every clip; with `vad` (a loaded `SileroVad`), once Silero clearly hears the voice, it says when that is gone.
    """

    def __init__(
        self,
        frame_ms: int = 30,
        aggressiveness: int = 2,
        min_speech_ms: int = 350,
        max_speech_ms: int = 2500,
        trailing_silence_ms: int = 450,
        pre_roll_ms: int = 210,
        vad: SileroVad | None = None,
    ) -> None:
        self._silero = vad
        self._silero_state = vad.new_state() if vad is not None else None
        self._silero_buf = bytearray()  # it works in frames of its own length
        self._voice = 0.0  # its latest answer
        self.frame_ms = frame_ms
        self.frame_bytes = int(SAMPLE_RATE * frame_ms / 1000) * SAMPLE_WIDTH
        self.min_speech_ms = min_speech_ms
        self.max_speech_ms = max_speech_ms
        self.trailing_silence_ms = trailing_silence_ms
        self._vad: Any = None
        try:
            import webrtcvad

            self._vad = webrtcvad.Vad(int(max(0, min(3, aggressiveness))))
        except Exception as exc:  # pragma: no cover - fallback path
            logger.warning("webrtcvad unavailable, using energy gate: %s", exc)
        self._buf = bytearray()
        self._pre_roll: deque[bytes] = deque(maxlen=max(1, pre_roll_ms // frame_ms))
        self._clip = bytearray()
        self._in_speech = False
        self._speech_ms = 0
        self._silence_ms = 0
        self._waited_ms = 0.0  # like _silence_ms, but a noisy pause counts for less
        self._clear_ms = 0  # speech Silero was sure of
        self._total_ms = 0
        self._quiet_segments: list[bytes] = []
        self._quiet_acc = bytearray()

    def _judge(self, frame: bytes) -> tuple[bool, float]:
        """(whether somebody is talking, how much this frame counts towards the pause if not)."""
        heard = self._is_speech(frame)
        if self._silero is None or self._silero_state is None:
            return heard, 1.0
        self._silero_buf.extend(frame)
        size = self._silero.FRAME * SAMPLE_WIDTH
        while len(self._silero_buf) >= size:
            samples = np.frombuffer(bytes(self._silero_buf[:size]), dtype=np.int16).astype(np.float32) / 32768.0
            del self._silero_buf[:size]
            self._voice = self._silero.probability(samples, self._silero_state)
        voice = self._voice
        if voice >= SPEECH_CLEAR:
            self._clear_ms += self.frame_ms
        if not self._in_speech:
            return heard, 1.0
        if self._clear_ms < CLEARLY_HEARD_MS:
            return heard or voice >= SPEECH_GOES_ON, 1.0
        return voice >= SPEECH_GOES_ON, NOISE_COUNTS if heard else 1.0

    def _is_speech(self, frame: bytes) -> bool:
        if self._vad is not None:
            try:
                return bool(self._vad.is_speech(frame, SAMPLE_RATE))
            except Exception:
                pass
        # Energy fallback
        arr = np.frombuffer(frame[: len(frame) - (len(frame) % 2)], dtype=np.int16).astype(np.float32) / 32768.0
        return bool(arr.size and float(np.sqrt(np.mean(arr * arr))) > 0.02)

    def reset(self) -> None:
        self._buf.clear()
        self._pre_roll.clear()
        self._clip.clear()
        self._in_speech = False
        self._speech_ms = 0
        self._silence_ms = 0
        self._waited_ms = 0.0
        self._clear_ms = 0
        self._total_ms = 0

    def process(self, pcm: bytes) -> list[bytes]:
        """Feed PCM bytes; return zero or more completed speech clips."""
        clips: list[bytes] = []
        self._buf.extend(pcm)
        while len(self._buf) >= self.frame_bytes:
            frame = bytes(self._buf[: self.frame_bytes])
            del self._buf[: self.frame_bytes]
            is_speech, counts = self._judge(frame)
            if not self._in_speech:
                self._pre_roll.append(frame)
                self._quiet_acc.extend(frame)
                if is_speech:
                    self._in_speech = True
                    self._clip = bytearray()
                    for pre in self._pre_roll:
                        self._clip.extend(pre)
                    self._speech_ms = self.frame_ms * 2  # pre-roll + current
                    self._silence_ms = 0
                    self._waited_ms = 0.0
                    self._total_ms = len(self._clip) // (SAMPLE_RATE * SAMPLE_WIDTH // 1000)
                    self._pre_roll.clear()
                    self._quiet_acc.clear()
                else:
                    # Keep quiet audio in ~1 second blocks for room-noise training data.
                    if len(self._quiet_acc) >= SAMPLE_RATE * SAMPLE_WIDTH:
                        self._quiet_segments.append(bytes(self._quiet_acc[: SAMPLE_RATE * SAMPLE_WIDTH]))
                        del self._quiet_acc[: SAMPLE_RATE * SAMPLE_WIDTH]
            else:
                self._clip.extend(frame)
                self._total_ms = len(self._clip) // (SAMPLE_RATE * SAMPLE_WIDTH // 1000)
                if is_speech:
                    self._speech_ms += self.frame_ms
                    self._silence_ms = 0
                    self._waited_ms = 0.0
                else:
                    self._silence_ms += self.frame_ms
                    self._waited_ms += self.frame_ms * counts
                if self._waited_ms >= self.trailing_silence_ms or self._total_ms >= self.max_speech_ms + 600:
                    clip = self._finalize()
                    if clip is not None:
                        clips.append(clip)
        return clips

    @property
    def in_speech(self) -> bool:
        """True while a speech segment is open (the speaker has started and not yet paused long enough)."""
        return self._in_speech

    @property
    def speech_ms(self) -> int:
        """Speech in the open segment, pauses not counted."""
        return self._speech_ms

    @property
    def silence_ms(self) -> int:
        """How long the current pause in the open segment has lasted."""
        return self._silence_ms

    @property
    def open_clip(self) -> bytes:
        return bytes(self._clip)

    def flush(self) -> bytes | None:
        """Finalize any in-progress speech clip (call when the stream ends)."""
        if self._in_speech:
            return self._finalize()
        return None

    def _finalize(self) -> bytes | None:
        clip = bytes(self._clip)
        speech_ms, silence_ms = self._speech_ms, self._silence_ms
        self._clip.clear()
        self._in_speech = False
        self._speech_ms = 0
        self._silence_ms = 0
        self._waited_ms = 0.0
        self._clear_ms = 0
        self._total_ms = 0
        self._pre_roll.clear()
        if speech_ms < self.min_speech_ms:
            return None
        # Drop the silence that was really there (keep ~150 ms tail for natural cutoff). A clip ended by a tap or the
        # length limit stops mid-word and has none.
        keep_tail = int(150 * SAMPLE_RATE / 1000) * SAMPLE_WIDTH
        trim = int((silence_ms - 150) * SAMPLE_RATE / 1000) * SAMPLE_WIDTH
        if 0 < trim < len(clip):
            clip = clip[:-trim] + clip[-keep_tail:]
        max_bytes = int(self.max_speech_ms * SAMPLE_RATE / 1000) * SAMPLE_WIDTH
        return clip[:max_bytes]

    def pop_quiet_segments(self) -> list[bytes]:
        """Return any accumulated ~1s quiet-room segments."""
        segs = list(self._quiet_segments)
        self._quiet_segments.clear()
        if len(self._quiet_acc) >= SAMPLE_RATE * SAMPLE_WIDTH // 2:
            segs.append(bytes(self._quiet_acc))
        self._quiet_acc.clear()
        return segs


class EnrollmentSession:
    """One walk-around enrollment session."""

    def __init__(
        self,
        manager: "EnrollmentManager",
        session_id: str,
        phrase_hint: str,
        target_samples: int,
        cfg: dict[str, Any],
    ) -> None:
        self.manager = manager
        self.id = session_id
        self.phrase_hint = phrase_hint.strip()
        self.target_samples = max(1, int(target_samples))
        self.cfg = cfg
        ww = cfg.get("wakeword", {})
        self.min_samples = int(ww.get("enrollment_min_samples", 5))
        self.noise_seconds = float(ww.get("noise_seconds", 3.0))
        self.slicer = VadSlicer(
            frame_ms=int(ww.get("frame_ms", 30)),
            aggressiveness=int(ww.get("vad_aggressiveness", 2)),
            min_speech_ms=int(ww.get("min_speech_ms", 350)),
            max_speech_ms=int(ww.get("max_speech_ms", 2500)),
            trailing_silence_ms=int(ww.get("trailing_silence_ms", 450)),
        )
        self.state = "noise" if self.noise_seconds > 0 else "collecting"
        self.started_at = time.time()
        self.noise_buf = bytearray()
        self.noise_target_bytes = int(self.noise_seconds * SAMPLE_RATE * SAMPLE_WIDTH)
        self.work_dir = manager.session_dir(self.id)
        self.noise_dir = self.work_dir / "noise"
        self.pos_dir = self.work_dir / "positive"
        self.rej_dir = self.work_dir / "rejected"
        for d in (self.noise_dir, self.pos_dir, self.rej_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.clips: list[dict[str, Any]] = []
        self.transcripts: list[str] = []
        self.accepted = 0
        self.attempts = 0
        self.last_transcript = ""
        self.error: str | None = None
        self.canonical_phrase = ""
        self.model_path: str | None = None
        self.training: dict[str, Any] = {}
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._consumer: asyncio.Task[None] | None = None
        self._finalized = False
        self._finish_started = False
        self._finish_event = asyncio.Event()
        self._idle = asyncio.Event()
        self._idle.set()
        self._lock = asyncio.Lock()

    def _start_consumer(self) -> None:
        if self._consumer is None or self._consumer.done():
            self._consumer = asyncio.create_task(self._consume_clips())

    def feed_audio(self, pcm: bytes) -> None:
        """Feed 16 kHz mono PCM16 bytes into the slicer."""
        if self.state in {"labeling", "training", "done", "error"}:
            return
        if not pcm:
            return
        if self.state == "noise":
            self.noise_buf.extend(pcm)
            self.slicer.process(pcm)  # gather quiet segments alongside raw noise
            if len(self.noise_buf) >= self.noise_target_bytes:
                self._finish_noise()
            return
        clips = self.slicer.process(pcm)
        for clip in clips:
            self.attempts += 1
            self._idle.clear()
            self._queue.put_nowait(clip)

    def skip_noise(self) -> None:
        """Skip the remaining room-noise collection phase."""
        if self.state == "noise":
            self._finish_noise()

    def _finish_noise(self) -> None:
        if self.state != "noise":
            return
        noise = bytes(self.noise_buf[: self.noise_target_bytes]) if self.noise_buf else b""
        self.noise_buf.clear()
        if noise:
            chunk_bytes = SAMPLE_RATE * SAMPLE_WIDTH
            idx = 0
            for start in range(0, len(noise), chunk_bytes):
                piece = noise[start : start + chunk_bytes]
                if len(piece) >= chunk_bytes // 2:
                    self._save_wav(self.noise_dir / f"noise_{idx:03d}.wav", piece)
                    idx += 1
        # Also keep any quiet gaps captured during noise phase.
        for i, seg in enumerate(self.slicer.pop_quiet_segments()):
            if i < 2:
                self._save_wav(self.noise_dir / f"silence_{i:03d}.wav", seg)
        self.slicer.reset()
        self.state = "collecting"
        self._start_consumer()
        self.manager.emit_progress(self)

    @staticmethod
    def _save_wav(path: Path, pcm: bytes) -> None:
        path.write_bytes(pcm16_to_wav(pcm))

    async def _consume_clips(self) -> None:
        while True:
            clip = await self._queue.get()
            if clip is None:
                self._queue.task_done()
                break
            try:
                await self._process_clip(clip)
            except Exception as exc:  # keep stream alive
                logger.exception("Enrollment clip processing failed")
                self.error = str(exc)
            finally:
                self._queue.task_done()
                if self._queue.empty():
                    self._idle.set()

    async def _process_clip(self, clip: bytes) -> None:
        idx = len(self.clips)
        raw_path = self.pos_dir / f"clip_{idx:03d}.wav"
        self._save_wav(raw_path, clip)
        try:
            transcript = await self.manager.stt.transcribe(clip)
        except Exception as exc:
            transcript = ""
            logger.warning("Enrollment STT failed: %r", exc)
        text = normalize_phrase(transcript)
        self.last_transcript = transcript.strip()
        similarity = phrase_similarity(text, self.phrase_hint) if self.phrase_hint else (1.0 if text else 0.0)
        # If a hint was supplied, reject clear background chatter that isn't the phrase.
        accepted = bool(text) and (not self.phrase_hint or similarity >= 0.45)
        entry = {
            "path": str(raw_path),
            "transcript": transcript.strip(),
            "normalized": text,
            "duration_s": round(len(clip) / (SAMPLE_RATE * SAMPLE_WIDTH), 2),
            "similarity": round(similarity, 3),
            "accepted": accepted,
            "created_at": time.time(),
        }
        if not accepted:
            dest = self.rej_dir / raw_path.name
            with contextlib.suppress(OSError):
                shutil.move(str(raw_path), str(dest))
            entry["path"] = str(dest)
        else:
            self.accepted += 1
            self.transcripts.append(text)
        self.clips.append(entry)
        self.manager.emit_progress(self)
        if self.accepted >= self.target_samples and not self._finalized:
            self._finalized = True
            asyncio.create_task(self.manager.finalize(self.id, auto=True))

    async def finish(self) -> dict[str, Any]:
        """Finish collecting, flush pending clips, and compute the majority-vote phrase."""
        if self._finalized and self.state in {"labeling", "training", "done"}:
            return self.metadata()
        if self._finish_started:
            # Another finalize call is in flight (auto-complete vs. manual finish).
            for _ in range(120):
                if self.state in {"labeling", "training", "done", "error"}:
                    return self.metadata()
                await asyncio.sleep(0.25)
            return self.metadata()
        self._finish_started = True
        self._finalized = True
        if self.state == "noise":
            self._finish_noise()
        self._start_consumer()
        tail = self.slicer.flush()
        if tail:
            self._queue.put_nowait(tail)
        self._queue.put_nowait(None)
        if self._consumer is not None:
            with contextlib.suppress(Exception):
                await self._consumer
        self._idle.set()
        # Save room noise for the trainer even if the noise phase was skipped early.
        if not any(self.noise_dir.glob("*.wav")):
            self._save_wav(self.noise_dir / "noise_000.wav", np.random.default_rng(0).normal(0, 60, 16000).astype(np.int16).tobytes())
        if self.accepted < self.min_samples:
            self.state = "error"
            self.error = (
                f"Only {self.accepted} usable sample(s) captured; need at least {self.min_samples}. "
                "Move closer to the Echo Show and say the phrase again."
            )
            self.manager.emit_progress(self)
            return self.metadata()
        self.state = "labeling"
        self.manager.emit_progress(self)
        # Whisper majority-vote labeler.
        counts = Counter(t for t in self.transcripts if t)
        majority, count = (counts.most_common(1)[0] if counts else ("", 0))
        hint_norm = normalize_phrase(self.phrase_hint)
        if hint_norm and (not majority or phrase_similarity(majority, hint_norm) < 0.6):
            # Hint and raw majority disagree: pick the most common transcript that matches the hint.
            matching = [(t, c) for t, c in counts.items() if phrase_similarity(t, hint_norm) >= 0.6]
            if matching:
                majority, _ = max(matching, key=lambda p: p[1])
            else:
                majority = hint_norm
        if not majority:
            majority = hint_norm
        if not majority:
            self.state = "error"
            self.error = "Whisper could not recognize a consistent wake phrase. Please try again."
            self.manager.emit_progress(self)
            return self.metadata()
        self.canonical_phrase = majority
        self.metadata()  # persist meta early
        return self.metadata()

    def metadata(self) -> dict[str, Any]:
        """Return serializable session status/metadata."""
        counts = Counter(t for t in self.transcripts if t)
        return {
            "session_id": self.id,
            "state": self.state,
            "phrase_hint": self.phrase_hint,
            "phrase": self.canonical_phrase,
            "slug": slugify_phrase(self.canonical_phrase) if self.canonical_phrase else "",
            "target": self.target_samples,
            "collected": self.accepted,
            "attempts": len(self.clips),
            "min_samples": self.min_samples,
            "noise_seconds": round(len(self.noise_buf) / (SAMPLE_RATE * SAMPLE_WIDTH), 2),
            "noise_ready": self.state != "noise",
            "last_transcript": self.last_transcript,
            "transcript_votes": dict(counts.most_common(8)),
            "similarity": round(phrase_similarity(self.last_transcript, self.phrase_hint), 3) if self.phrase_hint else None,
            "error": self.error,
            "model_path": self.model_path,
            "training": self.training,
            "work_dir": str(self.work_dir),
            "started_at": self.started_at,
            "clips": self.clips,
        }

    def persist_meta(self, extra: dict[str, Any] | None = None) -> Path:
        """Write meta.json into the session folder."""
        meta = self.metadata()
        if extra:
            meta.update(extra)
        path = self.work_dir / "meta.json"
        path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        return path


class EnrollmentManager:
    """Coordinates active enrollment sessions, feedback capture, and training trigger."""

    def __init__(
        self,
        stt: Any,
        trainer: Any | None = None,
        notify: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        self.stt = stt
        self.trainer = trainer
        self.notify = notify
        self.sessions: dict[str, EnrollmentSession] = {}
        self.active_id: str | None = None
        self.last_status: dict[str, Any] = {}

    def session_dir(self, session_id: str) -> Path:
        base = config_wakeword_dir() / "enrollment" / "sessions" / session_id
        base.mkdir(parents=True, exist_ok=True)
        return base

    async def _emit(self, payload: dict[str, Any]) -> None:
        if self.notify is not None:
            with contextlib.suppress(Exception):
                await self.notify(payload)

    def emit_progress(self, session: EnrollmentSession) -> None:
        status = session.metadata()
        self.last_status = status
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._emit({"type": "enrollment_progress", **status}))
        except RuntimeError:
            pass

    def start(self, phrase_hint: str = "", target_samples: int | None = None) -> EnrollmentSession:
        """Create a new walk-around enrollment session."""
        cfg = load_runtime_config()
        ww = cfg.get("wakeword", {})
        target = int(target_samples or ww.get("enrollment_samples", 30))
        session_id = uuid.uuid4().hex[:10]
        session = EnrollmentSession(self, session_id, phrase_hint, target, cfg)
        session._start_consumer() if session.state == "collecting" else None
        self.sessions[session_id] = session
        self.active_id = session_id
        self.last_status = session.metadata()
        self.emit_progress(session)
        return session

    def get(self, session_id: str | None = None) -> EnrollmentSession:
        sid = session_id or self.active_id
        if not sid or sid not in self.sessions:
            raise KeyError("No active enrollment session")
        return self.sessions[sid]

    def feed(self, session_id: str, pcm: bytes) -> None:
        """Feed audio bytes into a session."""
        self.get(session_id).feed_audio(pcm)

    def skip_noise(self, session_id: str | None = None) -> None:
        self.get(session_id).skip_noise()

    async def finalize(self, session_id: str | None = None, auto: bool = False) -> dict[str, Any]:
        """Finish enrollment, run majority-vote labeling, and kick off training."""
        session = self.get(session_id)
        if session.state in {"training", "done"}:
            return session.metadata()
        if session.state == "labeling":
            return session.metadata()
        meta = await session.finish()
        self.last_status = meta
        await self._emit({"type": "enrollment_progress", **meta})
        if session.state == "error":
            return meta

        # Move session artifacts into the final phrase-named folder.
        slug = slugify_phrase(session.canonical_phrase)
        final_dir = config_wakeword_dir() / "enrollment" / slug
        final_dir.mkdir(parents=True, exist_ok=True)
        for sub in ("positive", "noise", "rejected"):
            src = session.work_dir / sub
            dst = final_dir / sub
            if src.exists():
                dst.mkdir(parents=True, exist_ok=True)
                for f in src.glob("*.wav"):
                    dest_file = dst / f.name
                    if not dest_file.exists():
                        shutil.copy2(f, dest_file)
        session.persist_meta({"final_dir": str(final_dir)})
        meta["final_dir"] = str(final_dir)
        meta["phrase"] = session.canonical_phrase
        meta["slug"] = slug
        self.last_status = meta
        await self._emit({"type": "enrollment_progress", **meta})

        if self.trainer is not None:
            session.state = "training"
            self.emit_progress(session)
            asyncio.create_task(self._train(session, meta))
        else:
            session.state = "done"
            self.emit_progress(session)
        return meta

    async def _train(self, session: EnrollmentSession, meta: dict[str, Any]) -> None:
        assert self.trainer is not None
        try:
            result = await self.trainer.train_from_enrollment(
                meta, progress_cb=lambda info: self._on_training_progress(session, info)
            )
            session.model_path = result.get("model_path")
            session.training = result
            session.state = "done"
            self.last_status = session.metadata()
            self.emit_progress(session)
        except Exception as exc:
            logger.exception("Wake-word training failed")
            session.state = "error"
            session.error = str(exc)
            session.training = {"state": "error", "error": str(exc)}
            self.last_status = session.metadata()
            self.emit_progress(session)

    def _on_training_progress(self, session: EnrollmentSession, info: dict[str, Any]) -> None:
        session.training = info
        self.emit_progress(session)

    def status(self, session_id: str | None = None) -> dict[str, Any]:
        """Return status for a specific or latest session."""
        sid = session_id or self.active_id
        if sid and sid in self.sessions:
            meta = self.sessions[sid].metadata()
            self.last_status = meta
            return meta
        return self.last_status or {"state": "idle", "collected": 0, "target": 0}

    def record_feedback(self, kind: str, audio_bytes: bytes) -> Path:
        """Save a false-positive or false-negative clip for weekly retraining."""
        from server.config import read_wake_state

        kind_norm = "false_positive" if "pos" in kind.lower() else "false_negative"
        pcm, _ = wav_to_pcm16(audio_bytes)
        state = read_wake_state()
        slug = str(state.get("slug") or slugify_phrase(str(state.get("phrase") or "")))
        base = config_wakeword_dir() / "feedback" / (slug or "default") / kind_norm
        base.mkdir(parents=True, exist_ok=True)
        path = base / f"{kind_norm}_{int(time.time() * 1000)}.wav"
        path.write_bytes(pcm16_to_wav(pcm))
        return path

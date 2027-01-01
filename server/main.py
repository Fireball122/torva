"""Torva Smart Display Server: FastAPI app, static UI, REST endpoints, /ws and /ws/device hubs."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import sys
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Callable

import httpx
import numpy as np
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from server import capabilities as capability_harness
from server import cover_art, self_improve
from server.agent_jobs import AgentJobManager
from server.audio_pipeline import AudioPipeline, PcmRingBuffer, UtteranceCollector
from server.tts import WHISPER_VOLUME
from server.wake_lab import WakeLab
from server.wakeword_enroller import VadSlicer
from server.compound import CompoundRunner
from server.barge_in import is_own_name, is_own_voice, wants_quiet
from server.device_control import DEVICES, RELEASE_DIR, published_app
from server.dialogue import DIALOGUE
from server.endpointing import looks_unfinished
from server.interaction_log import CURRENT_TURN, LOG, prune_dir
from server.link_log import LINKS
from server import lyrics as lyrics_mod
from server import sounds, speakers, stall_guard
from server import vocab as vocab_mod
from server.tools.music import _cfg as jellyfin_cfg, _headers as jellyfin_headers
from server import jellyfin_media
from server.jellyfin_media import rewrite_playlist
from server.llm import _NO_REPLAN_TOOLS, tool_result_failed
from server.local_player import PLAYER
from server.personas import PERSONA, PERSONA_IDS, KOKORO_VOICES, Persona, validate_fields
from server.routines import ROUTINES, RoutineRunner, RoutineStore
from server import backup as backup_mod
from server.auth import DeviceTokens, PairingCodes, RateLimited, is_trusted, set_trusted_peers
from server.diagnostics import DependencyMonitor, find_config_problems, redact, targets_from
from server.web_guard import PIN_HEADER, AdminPin, host_allowed, needs_origin_check, origin_allowed
from server.speech_models import MODELS
from server.ui_bus import ALL_DEVICES, CURRENT_DEVICE, CURRENT_LOCATION, CURRENT_SPEAKER, UI_BUS
from server.ui_theme import THEME
from server.addressed import JUDGE_PROMPT, is_false_wake_complaint, judge, judged_for_assistant
from server.wake_verify import TENTATIVE_REASONS, decide_wake, is_near_miss, without_name
from server.config import (
    wake_feedback_dir,
    STATIC_DIR,
    Settings,
    config_data_dir,
    config_wakeword_dir,
    get_settings,
    load_runtime_config,
    read_wake_state,
)
from server.llm import LEAK_FALLBACK, LLMBrain, extract_follow_up, sanitize_spoken_text, split_for_speech
from server.router import (
    ToolOrchestrator,
    estimate_steps,
    fast_ack_for,
    asks_about_downloads,
    is_multi_step_request,
    join_clock_times,
    recipes_active,
    try_route,
)
from server.stt import compute_rms
from server.later import LATER, is_music
from server.timers import TimerEntry, TimerManager, ringable, timer_speech
from server.slideshow import (
    build_slideshow_payload,
    ensure_nature_wallpapers,
    immich_api_base,
    nature_dir_for,
)
from server.tool_loader import ToolRegistry
from server.tools import timers as timers_tool
from server.tools.weather import fetch_weather
from server.wakeword_enroller import EnrollmentManager, pcm16_to_wav, wav_to_pcm16
from server.wakeword_trainer import WakeWordTrainer

logger = logging.getLogger("torva.main")
# uvicorn only configures its own loggers; without this every INFO line from torva.* is dropped.
_torva_log = logging.getLogger("torva")
if not _torva_log.handlers:
    _torva_handler = logging.StreamHandler()
    _torva_handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    _torva_log.addHandler(_torva_handler)
    _torva_log.setLevel(logging.INFO)
    _torva_log.propagate = False

WALLPAPERS_DIR = STATIC_DIR / "wallpapers"
WAKE_FEEDBACK_DIR = wake_feedback_dir()
# Every asset the kiosk WebView loads at runtime (see the tags in ui-src/index.html).
# Keep in sync with that file; test_ui_hash.py enforces it.
UI_HASH_FILES = (
    "index.html",
    "styles.css",
    "views.css",
    "shell.css",
    "fonts/figtree.woff2",
    "compat.js",
    "theme.js",
    "eyes.js",
    "cards.js",
    "player.js",
    "app.js",
)


def _openwakeword_models_dir() -> Path | None:
    """Folder holding openWakeWord's shared melspectrogram and embedding models, if the package is installed."""
    try:
        import importlib.util

        spec = importlib.util.find_spec("openwakeword")
    except (ImportError, ValueError):
        return None
    if spec is None or not spec.submodule_search_locations:
        return None
    return Path(list(spec.submodule_search_locations)[0]) / "resources" / "models"


def compute_ui_hash() -> str:
    """Short SHA-256 across the live UI assets for automatic kiosk reloads."""
    digest = hashlib.sha256()
    for name in UI_HASH_FILES:
        path = STATIC_DIR / name
        digest.update(name.encode("utf-8"))
        try:
            digest.update(path.read_bytes())
        except OSError:
            digest.update(b"<missing>")
    return digest.hexdigest()[:16]


# Tools that can change the machine itself. Voice reaches them through the model's tool loop. Calling them directly
# over HTTP needs the admin PIN, and the display WebSocket refuses them outright (it has no PIN to check).
ADMIN_TOOLS = frozenset({"self_improve", "desktop_pc"})

_REJECTED_HOSTS_LOGGED: set[str] = set()


class UiHashCache:
    """`compute_ui_hash()` result that refreshes itself when a served UI file changes on disk.

    The hash used to be computed once at startup, so a UI deploy never reached the Echo until the server restarted.
    A stat of about a dozen files is cheap enough to do on every WebSocket hello.
    """

    def __init__(self) -> None:
        self._signature: tuple[Any, ...] | None = None
        self._value = ""

    @staticmethod
    def _stamp(path: Path) -> tuple[int, int] | None:
        try:
            st = path.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def get(self) -> str:
        signature = tuple(self._stamp(STATIC_DIR / name) for name in UI_HASH_FILES)
        if signature != self._signature or not self._value:
            # Hash first, then remember the signature: a file written mid-read is picked up on the next call.
            self._value = compute_ui_hash()
            self._signature = signature
        return self._value


def save_wake_feedback(cfg: dict[str, Any] | None, kind: str, pcm: bytes) -> Path:
    """Write a bounded feedback clip to the global folder consumed by weekly retraining."""
    norm = "false_positives" if "pos" in str(kind).lower() else "false_negatives"
    prefix = "fp" if norm == "false_positives" else "fn"
    directory = WAKE_FEEDBACK_DIR / norm
    directory.mkdir(parents=True, exist_ok=True)
    clip = pcm[-64000:] if pcm else b""
    path = directory / f"{prefix}_{int(time.time() * 1000)}.wav"
    path.write_bytes(pcm16_to_wav(clip))
    return path

# Default tool calls for the seven rich interactive cards.
_CARD_DEFAULTS: dict[str, tuple[str, dict[str, Any]]] = {
    "weather": ("weather", {"action": "current"}),
    "timer": ("timers", {"action": "list"}),
    "timers": ("timers", {"action": "list"}),
    "directions": ("directions", {"destination": ""}),
    "recipe": ("recipes", {"action": "current"}),
    "recipes": ("recipes", {"action": "current"}),
    "music": ("music", {"action": "now_playing"}),
    "lists": ("lists", {"action": "list"}),
    "sounds": ("sounds", {"action": "list"}),
    "news": ("news", {"action": "headlines"}),
    "stopwatch": ("stopwatch", {"action": "show"}),
    "chance": ("chance", {"action": "coin"}),
    "home": ("home", {"action": "discover"}),
    "homelab": ("home", {"action": "status"}),
    "servers": ("home", {"action": "servers"}),
    "gpu": ("gpu_status", {}),
    "calendar": ("calendar", {"action": "today"}),
    "briefing": ("briefing", {"action": "get"}),
    "search": ("search", {"query": ""}),
    "sports": ("sports", {"league": "nfl"}),
    "sport": ("sports", {"league": "nfl"}),
}

_NOISE_TRANSCRIPTS = {
    "",
    "you",
    "thank you",
    "thanks",
    "oh",
    "um",
    "uh",
    "hmm",
    "the",
    "and",
    "a",
    "i",
    "bye",
}
# What the end of the wake word itself is transcribed as. On their own these are answers, not requests.
_WAKE_LEFTOVERS = _NOISE_TRANSCRIPTS | {"yeah", "yes", "yep", "okay", "ok", "mm-hmm", "mm", "mhm", "uh-huh", "huh", "ah", "so"}


from server.dev_console import DEV_MODE, record_frame, register_dev_routes  # noqa: E402

# Seconds of silence from the model before a short persona line ("One sec.") is spoken.
FILLER_AFTER_S = 1.5  # at 0.9 nearly every answer opened with "Hang on, let me have a look", even small talk
# How often a reply that merely ends in "?" may reopen the mic before the wake word is needed again. Without a limit,
# background talk was answered with "what do you mean?", which opened the mic to more background talk, forever.
MAX_AUTO_FOLLOW_UPS = 2
_CONFUSED_RE = re.compile(
    r"\b(?:not (?:quite |entirely )?sure what|what do you mean|(?:could|can) you (?:please )?(?:clarify|rephrase|say|tell me more)"
    r"|didn'?t (?:quite )?(?:catch|get|understand)|(?:say|repeat) (?:that|it) again|slip of the tongue|typo)\b",
    re.IGNORECASE,
)
# "What did you say?" The last reply again, word for word; the model would make up a new one.
_SAY_AGAIN_RE = re.compile(
    r"(?:(?:sorry|okay|ok|torva|hey|please|wait|um) )*"
    r"(?:what did you (?:just )?say|what was that(?: again)?|(?:can|could) you (?:please )?(?:repeat|say) that(?: again)?"
    r"|(?:please )?(?:say|repeat) (?:that|it)(?: again)?|repeat (?:that|yourself)|come again|say again|i didn't (?:hear|catch|get) (?:that|you)"
    r"|i missed that|one more time)(?: please)?"
)
# Said on its own these answer a question. With none asked, they are talk in the room that woke Torva.
_MORE_RE = re.compile(r"(?:(?:ok|okay|no|and|just) )?(?:(?:a )?(?:little|bit|little bit|lot|tiny bit) |even |some )?(?:more|further)(?: please)?|(?:do (?:it|that) |once )?again|keep going")
_VOLUME_SAID = {"Turning volume up.": "turn it up", "Turning volume down.": "turn it down"}
_BARE_REMARK_RE = re.compile(
    r"(?:(?:ok|okay|yeah|yep|yes|no|nope|right|that's right|alright|all right|cool|nice|hm+|huh|uh|um+|oh|wow|sure|great|perfect|torva) ?)+"
)
# Torva asked something, or offered to do something ("I can show you the server stats"): "yes" is then an answer.
_OFFERED_RE = re.compile(r"\?|\b(?:i can|i could|i'll|let me|want me|if you|tell me|just say)\b", re.IGNORECASE)
_FORGET_CHAT_RE = re.compile(
    r"(?:(?:please|torva|can you|could you) )*(?:(?:clear|erase|delete|reset|wipe) (?:the |my |our |your |this )?(?:recent )?(?:chat|conversation)(?: history| log)?"
    r"|forget (?:this|our|the) (?:chat|conversation)|start (?:a )?(?:new|fresh) (?:chat|conversation))(?: please)?"
)
# "You're still whispering", "I couldn't hear you, stop whispering": said when a normal voice was taken for a whisper.
_SPEAK_UP_RE = re.compile(
    r"(?:(?:please|torva|hey|and|but|i (?:couldn't|can't|could not|cannot) hear you|(?:stop|quit|no more|don't keep) whispering(?: at me| to me)?"
    r"|why (?:are|were) you (?:still )?whispering(?: at me| to me)?|you(?:'re| are| were) (?:still )?whispering(?: again)?) ?)+"
)
_RING_NOUN = r"(?:(?P<mod{n}>\w+) )?(?P<noun{n}>alarm|timer|reminder|ringing|beeping|noise|sound)"
_RING_RE = re.compile(
    r"(?:(?:okay|ok|no|please|torva|hey) |(?:can|could|would|will) you (?:please )?)*"
    # "Cancer" is how Whisper writes a sleepy "cancel".
    r"(?:(?:(?P<hush>stop|silence|mute|quiet|enough|shut up)|(?P<off>cancel|cancer|remove|dismiss|end|kill|turn off|shut off|switch off))"
    rf"(?: (?:it|that|this))?(?: (?:the |my |that |this )?{_RING_NOUN.format(n=1)})?"
    rf"|(?:turn|shut|switch) (?:it|that|(?:the |my |that )?{_RING_NOUN.format(n=2)}) off|i'?m (?:up|awake))"
    r"(?: now)?(?: please)?"
)
SNOOZE_S = 300


# Words before "alarm" that do not pick out a particular one.
_RING_FILLER = {"damn", "darn", "bloody", "stupid", "annoying", "loud", "ringing", "beeping", "wake"}


def _ring_command(text: str) -> tuple[bool, str | None, str | None] | None:
    """(turn it off rather than snooze, the kind named or None, the name given or None) when `text` answers something
    ringing. Digits stay in the text so "cancel the 8 alarm" is never read as the one ringing now."""
    match = _RING_RE.fullmatch(" ".join(re.sub(r"[^a-z0-9' ]", " ", text.lower()).split()))
    if match is None:
        return None
    noun = match["noun1"] or match["noun2"]
    mod = match["mod1"] or match["mod2"]
    return not match["hush"], noun if noun in ("alarm", "timer", "reminder") else None, None if mod in _RING_FILLER else mod


def _names_other(mod: str | None, entry: Any) -> bool:
    """True when the name in the command ("work alarm", "rain sound") is not the ringing entry's."""
    return mod is not None and (entry is None or mod not in entry.label.lower().split())
TENTATIVE_WAIT_S = 5.0  # how long a doubtful wake listens for a request before it is forgotten
PHONE_VERIFY_MIN_BYTES = 16000 * 2 * 3 // 2  # 1.5 s of pre-roll: less may not hold the whole wake word
PHONE_VERIFY_DEADLINE_S = 2.0  # a phone that stops streaming after its wake is judged on what arrived
JUDGE_TIMEOUT_S = 2.5
# After "I wasn't talking to you", only a clearly heard name wakes Torva for this long.
STRICT_AFTER_COMPLAINT_S = 1800.0
COMPLAINT_BLAMES_S = 180.0  # how far back that complaint can reach for the wake it is about
# A connected Echo streams all the time, so this long without audio, or with nothing but zeros, is a dead microphone.
# (The longest run of zeros in 600 real clips was 0.4 s.)
MIC_GONE_S = 45.0
MIC_FLAT_S = 120.0
MIC_RESTART_EVERY_S = 300.0
LINK_WINDOW_S = 600
LINK_DROPS_WARN = 4  # connections inside that window that mean a poor link; a server restart accounts for one
TURN_FAILED_LINE = "Sorry, something went wrong on my end. Try that again."
STT_FAILED_LINE = "Sorry, I couldn't make that out just now. Please try again."
UTTERANCE_MAX_FILES = 600  # recordings of what was said, kept for the report's playback buttons
FOLLOW_UP_LISTEN_S = 6.0  # how long the mic stays open after a question, without the wake word
VOICE_PROMPTS = (  # each gets a sentence or two out of somebody teaching us their voice
    "Tell me what you did today, so I can learn how you sound.",
    "Now tell me what you'd like for dinner, and why.",
    "One more. What's a movie you like, and what is it about?",
)
FOLLOW_UP_TAIL_S = 0.35  # quiet gap after the last word before the follow-up mic opens
FOLLOW_UP_MAX_WAIT_S = 45.0  # a stuck clock must not hold the follow-up window forever


class SocketHandle:
    """Serialized JSON send wrapper for one WebSocket."""

    def __init__(self, ws: WebSocket, kind: str, device_id: str | None = None) -> None:
        self.ws = ws
        self.kind = kind
        self.device_id = device_id
        self._lock = asyncio.Lock()
        # Called with every outgoing frame just before it is sent (the echo canceller learns what the speaker plays).
        self.observer: Callable[[dict[str, Any]], None] | None = None

    async def send(self, payload: dict[str, Any]) -> None:
        if DEV_MODE:
            record_frame("out", self.device_id, payload)
        if self.observer is not None:
            try:
                self.observer(payload)
            except Exception:
                logger.exception("outgoing-frame observer failed on %s", payload.get("type"))
        async with self._lock:
            await asyncio.wait_for(self.ws.send_json(payload), timeout=3.0)


class ConnectionHub:
    """Tracks active UI, device, and enrollment WebSockets and broadcasts JSON frames."""

    def __init__(self) -> None:
        self._handles: dict[WebSocket, SocketHandle] = {}

    def add(self, ws: WebSocket, kind: str = "ui", device_id: str | None = None) -> SocketHandle:
        handle = SocketHandle(ws, kind, device_id)
        self._handles[ws] = handle
        return handle

    def remove(self, ws: WebSocket) -> None:
        self._handles.pop(ws, None)

    def kinds(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for h in self._handles.values():
            counts[h.kind] = counts.get(h.kind, 0) + 1
        return counts

    def devices(self) -> list[str]:
        return [h.device_id or "device" for h in self._handles.values() if h.kind == "device"]

    def ui_devices(self) -> list[str]:
        """Device ids that display sockets have identified themselves as (untagged browser tabs are not listed)."""
        return sorted({h.device_id for h in self._handles.values() if h.kind == "ui" and h.device_id})

    def _has_tagged_ui(self, device_id: str | None = None) -> bool:
        return any(
            h.kind == "ui" and h.device_id and (device_id is None or h.device_id == device_id)
            for h in self._handles.values()
        )

    def _matches(self, handle: SocketHandle, target: Any) -> bool:
        """Should this socket get a frame aimed at `target` (ALL_DEVICES, a device id, or None for untagged origin)?"""
        if target is ALL_DEVICES:
            return True
        if target is None:
            # A browser preview / log page asked. Keep it off the Echo once the Echo identifies itself; until any
            # display is tagged (old APK or single untagged setup) nothing is scoped and everyone gets it.
            return handle.device_id is None or not self._has_tagged_ui()
        if handle.device_id == target:
            return True
        # Legacy: a display whose UI never sent a device_id stands in for it until a tagged UI for it connects.
        return handle.device_id is None and handle.kind == "ui" and not self._has_tagged_ui(str(target))

    async def broadcast(
        self,
        payload: dict[str, Any],
        kinds: tuple[str, ...] | None = None,
        exclude: WebSocket | None = None,
        device_id: Any = CURRENT_DEVICE,
    ) -> None:
        """Send to matching sockets. `device_id` defaults to the current turn's origin (see ui_bus.CURRENT_DEVICE);
        pass ALL_DEVICES for genuinely global frames such as theme changes."""
        target = CURRENT_DEVICE.get() if device_id is CURRENT_DEVICE else device_id
        dead: list[WebSocket] = []
        for ws, handle in list(self._handles.items()):
            if ws is exclude or (kinds is not None and handle.kind not in kinds):
                continue
            if not self._matches(handle, target):
                continue
            try:
                await handle.send(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._handles.pop(ws, None)
            # Dropping it silently left the display connected but deaf: pings still worked, yet it got no more
            # listening states, cards or timers. Closing makes it reconnect.
            asyncio.create_task(_close_quietly(ws))


async def _close_quietly(ws: WebSocket) -> None:
    with contextlib.suppress(Exception):
        await asyncio.wait_for(ws.close(code=1011), timeout=3.0)


def _base64_audio(wav_bytes: bytes | None) -> str | None:
    if not wav_bytes:
        return None
    return base64.b64encode(wav_bytes).decode("ascii")


def _strip_wake_phrase(transcript: str, phrase: str) -> tuple[str, bool]:
    """Remove a leading wake phrase from a transcript; returns (text, had_phrase)."""
    text = " ".join((transcript or "").strip().split())
    if not text or not phrase:
        return text, False
    norm_text = text.lower().replace(",", " ").replace(".", " ")
    norm_text = " ".join(norm_text.split())
    norm_phrase = " ".join(phrase.lower().replace(",", " ").replace(".", " ").split())
    if norm_phrase and norm_text.startswith(norm_phrase):
        # Remove the phrase while preserving the remainder casing heuristically.
        remainder = norm_text[len(norm_phrase) :].strip(" ,.!?-")
        return remainder.strip(), True
    return without_name(text, phrase)


class BaseClientSession:
    """Shared turn state machine for UI and device WebSocket sessions."""

    def __init__(self, handle: SocketHandle, runtime: "ServerRuntime") -> None:
        self.handle = handle
        self.runtime = runtime
        self.generation_id = 0
        self.history: list[dict[str, Any]] = []
        self.active_task: asyncio.Task[None] | None = None
        self.cancel_event = asyncio.Event()
        self.audio_buf = bytearray()
        self.feedback_ring = PcmRingBuffer(3.0)
        self.listening = False
        self.closing = False
        self._turn: Any = None  # interaction-log handle for the most recent turn
        self._next_turn_meta: dict[str, Any] | None = None  # voice details (raw transcript, STT time) for the next turn
        self._phase = "idle"
        self._phase_at_turn_start = "idle"
        self._phase_at_capture: str | None = None  # what Torva was doing when the mic opened for the next turn
        self._turn_mode = ""  # how the current turn was heard: wake, followup, ptt or "" (typed)
        self._auto_follow_ups = 0  # mic reopenings since the last wake word or tap
        self._last_wake_reject_at = 0.0  # when a wake was last turned down (a quick retry is let through)
        self._strict_until = 0.0  # until then only a clearly heard name wakes Torva (see blame_last_wake)

    log_source = "ui"

    @property
    def scope_device_id(self) -> str | None:
        """Display this session speaks for; None for an untagged browser tab (preview, log page)."""
        return getattr(self, "device_id", None) or self.handle.device_id

    def persona(self) -> Persona:
        """Personality (voice, speed, lines) this session speaks with."""
        return PERSONA.for_device(self.scope_device_id)

    def _note_route(self, route: str) -> None:
        if self._turn is not None:
            self._turn.route(route)

    async def send(self, payload: dict[str, Any]) -> None:
        if self.closing:
            return
        kind = payload.get("type")
        if kind == "state":
            self._phase = str(payload.get("phase") or self._phase)
        elif self._turn is not None:
            if kind == "tts_chunk" and payload.get("text"):
                self._turn.reply(str(payload["text"]))
            elif kind == "error":
                self._turn.error(str(payload.get("message") or "error"))
        await self.handle.send(payload)

    async def cancel_inflight(self, next_phase: str = "idle", send_state: bool = True) -> None:
        """Abort active LLM/TTS turn immediately and bump generation_id."""
        self.cancel_event.set()
        task = self.active_task
        self.active_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self.generation_id += 1
        await self.send({"type": "cancelled", "generation_id": self.generation_id})
        if send_state:
            mode = "awake" if next_phase == "listening" else "home"
            await self.send(
                {
                    "type": "state",
                    "mode": mode,
                    "phase": next_phase,
                    "generation_id": self.generation_id,
                }
            )

    def start_turn(self, text: str, whisper_mode: bool = False) -> None:
        """Launch a background turn task for a transcribed or typed query."""
        self.cancel_event = asyncio.Event()
        self.generation_id += 1
        gen_id = self.generation_id
        # Was Torva mid-reply when this arrived? A bare "stop" then means "stop talking", not "stop the music".
        # A spoken turn passes through listening and thinking first, so it is noted when the mic opens.
        self._phase_at_turn_start, self._phase_at_capture = self._phase_at_capture or self._phase, None
        self.active_task = asyncio.create_task(self._run_turn(text, gen_id, bool(whisper_mode)))

    async def _run_turn(self, text: str, gen_id: int, whisper_mode: bool = False) -> None:
        meta, self._next_turn_meta = self._next_turn_meta or {}, None
        turn = LOG.begin(
            text,
            source=str(meta.get("source") or self.log_source),
            device=str(getattr(self, "device_id", "") or ""),
            raw=meta.get("raw"),
            stt_ms=meta.get("stt_ms"),
            whisper=whisper_mode,
            audio=meta.get("audio"),
        )
        self._turn = turn
        token = CURRENT_TURN.set(turn)
        scope_token = CURRENT_DEVICE.set(self.scope_device_id)
        location_token = CURRENT_LOCATION.set(getattr(self, "location", None))
        speaker_token = CURRENT_SPEAKER.set(meta.get("speaker"))
        cancelled = False
        try:
            await self._run_turn_impl(text, gen_id, whisper_mode)
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception as exc:
            logger.exception("Turn processing failed")
            turn.error(f"Turn failed: {exc}")
            # A crash must not look like being ignored: say so. What broke is in the log, not on the screen.
            try:
                await self._speak_single(TURN_FAILED_LINE, gen_id, whisper_mode)
            except Exception:
                logger.exception("Could not say that the turn failed")
                with contextlib.suppress(Exception):
                    await self.send({"type": "error", "message": TURN_FAILED_LINE, "generation_id": gen_id})
                with contextlib.suppress(Exception):
                    await self.send({"type": "state", "mode": "home", "phase": "idle", "generation_id": gen_id})
        finally:
            turn.end(cancelled)
            CURRENT_TURN.reset(token)
            CURRENT_DEVICE.reset(scope_token)
            CURRENT_LOCATION.reset(location_token)
            CURRENT_SPEAKER.reset(speaker_token)

    async def _run_turn_impl(self, text: str, gen_id: int, whisper_mode: bool = False) -> None:
        clean_text = join_clock_times(" ".join((text or "").strip().split()))
        if not clean_text:
            self._note_route("noop")
            await self.send({"type": "state", "mode": "home", "phase": "idle", "generation_id": gen_id})
            return

        await self.send(
            {
                "type": "state",
                "mode": "awake",
                "phase": "thinking",
                "generation_id": gen_id,
                "whisper": bool(whisper_mode),
            }
        )

        if await self._maybe_stop_ringing(clean_text, gen_id, whisper_mode):
            return
        if await self._maybe_learn_voice(clean_text, gen_id, whisper_mode):
            self._note_route("voice_profile")
            return
        bare = " ".join(re.sub(r"[^a-z' ]", "", clean_text.lower()).split())
        if _FORGET_CHAT_RE.fullmatch(bare):
            self._note_route("forget_chat")
            self.history.clear()
            await self._speak_single("Okay, starting fresh. I still remember what you asked me to remember.", gen_id, whisper_mode)
            return
        if "whispering" in bare and _SPEAK_UP_RE.fullmatch(bare):
            self._note_route("speak_up")
            self.runtime.audio.speak_up(str(self.scope_device_id or "browser"))
            await self._speak_single("Sorry. I'll use my normal voice.", gen_id, False)
            return
        if _SAY_AGAIN_RE.fullmatch(bare) and not recipes_active():
            last = next((str(h["content"]) for h in reversed(self.history) if h["role"] == "assistant" and h["content"]), "")
            self._note_route("repeat")
            await self._speak_single(last or "I haven't said anything yet.", gen_id, whisper_mode)
            return

        if is_false_wake_complaint(clean_text):
            self._note_route("false_wake")
            voice = self.runtime.voice_sessions.get(str(self.scope_device_id or ""))
            if voice is not None:
                await voice.blame_last_wake()
            if re.search(r"\bshut up\b", clean_text, re.IGNORECASE):  # the last thing wanted is a reply
                await self.send({"type": "cancelled", "generation_id": gen_id})
                await self.send({"type": "state", "mode": "home", "phase": "idle", "generation_id": gen_id})
            else:
                await self._speak_single("Sorry. I'll be stricter about my name for a while.", gen_id, whisper_mode)
            return

        # Dialogue: answer a held clarifying question, or rewrite a follow-up ("turn it up", "and in the kitchen?")
        # into the explicit sentence the router understands. Unrelated sentences pass through untouched.
        DIALOGUE.attach(self.runtime.registry)
        dlg = await DIALOGUE.before_turn(clean_text, self.scope_device_id, self.runtime.registry)
        clean_text = dlg.text
        if dlg.reply is not None:
            self._note_route("dialogue")
            spoken, follow_up = extract_follow_up(dlg.reply)
            if isinstance(dlg.card, dict):
                await self.send({"type": "card", "card": dlg.card, "intent": "dialogue", "generation_id": gen_id})
            self._record_history(clean_text, spoken)
            await self._speak_single(spoken, gen_id, whisper_mode)
            if follow_up:
                await self._begin_follow_up_listen(gen_id, whisper_mode)
            return

        # Capability harness: confirm pending builds, open installed app views, or propose
        # a new one when a recognized app/open request is not installed yet.
        if await self._maybe_handle_capability_turn(clean_text, gen_id, whisper_mode):
            self._note_route("capability")
            return

        if asks_about_downloads(clean_text):
            self._note_route("downloads")
            spoken = self.runtime.agent_jobs.download_status()
            self._record_history(clean_text, spoken)
            await self._speak_single(spoken, gen_id, whisper_mode)
            return

        # Path C: compound requests run clause by clause on the fast path; slow-I/O ones fast-ack as a background job.
        if is_multi_step_request(clean_text):
            if await self._run_compound(clean_text, gen_id, bool(whisper_mode)):
                return
            self._note_route("agent_job")
            await self._start_agent_job(clean_text, gen_id, bool(whisper_mode))
            return

        # A spoken routine phrase ("good morning") runs its steps, then a short persona acknowledgement.
        routine_match = self.runtime.routines.match_voice(clean_text)
        if routine_match is not None:
            self._note_route("routine")
            await self.runtime.routine_runner.run(routine_match, self.scope_device_id)
            ack = PERSONA.pick_ack(self.scope_device_id)
            self._record_history(clean_text, ack)
            await self._speak_single(ack, gen_id, whisper_mode)
            return

        # Tier 1: deterministic fast router (<15 ms) + local tool execution.
        try:
            before = next((str(h["content"]) for h in reversed(self.history) if h["role"] == "assistant"), "")
            again = _VOLUME_SAID.get(before) if _MORE_RE.fullmatch(bare) else None  # "turn it down", then "a little more"
            routed = await try_route(again or clean_text, self.runtime.timers)
        except Exception as exc:
            logger.exception("Fast router failed")
            routed = None
            await self.send({"type": "error", "message": f"Router error: {exc}"})
        if routed is not None:
            # A held yes/no question belongs to the conversation that asked it; the user has moved on.
            self.runtime.llm.clear_pending()

        # A fast-router tool call that comes back as a failure is handed to the planner instead of being read out:
        # the router only guessed the intent from patterns, and the planner can re-read the request properly.
        replan_note: str | None = None
        prefetched: dict[str, Any] | None = None
        if routed is not None and not routed.abort and routed.tool_call:
            pre_name = str(routed.tool_call.get("name") or "")
            if pre_name not in _NO_REPLAN_TOOLS:
                try:
                    prefetched = await self.runtime.registry.execute(pre_name, routed.tool_call.get("args") or {})
                except Exception as exc:
                    logger.exception("Tool %s failed", pre_name)
                    prefetched = {"summary": f"Sorry, {pre_name} failed: {exc}"}
                if tool_result_failed(pre_name, prefetched):
                    replan_note = f"the quick route tried {pre_name} and got \"{str(prefetched.get('summary') or '')[:240]}\""
                    self._note_route(f"router:{routed.intent}")
                    routed = None

        if self._turn is not None:
            self._turn.stage("routed")
        if routed is not None:
            self._note_route(f"router:{routed.intent}")
            if routed.abort:
                self._note_route("abort")
                # "stop" / "quiet": silence Torva. If it was not mid-reply, the user means the media too.
                if PLAYER.active and self._phase_at_turn_start not in ("speaking", "thinking"):
                    with contextlib.suppress(Exception):
                        await PLAYER.stop()
                await self.send({"type": "cancelled", "generation_id": gen_id})
                await self.send({"type": "state", "mode": "home", "phase": "idle", "generation_id": gen_id})
                return

            reply = routed.reply
            if routed.tool_call:
                tool_name = str(routed.tool_call.get("name") or "")
                tool_args = routed.tool_call.get("args") or {}
                if prefetched is not None:
                    result = prefetched
                else:
                    try:
                        result = await self.runtime.registry.execute(tool_name, tool_args)
                    except Exception as exc:
                        logger.exception("Tool %s failed", tool_name)
                        result = {"summary": f"Sorry, {tool_name} failed: {exc}"}
                card = result.get("card") or result.get("telemetry")
                if isinstance(card, dict):
                    await self.send({"type": "card", "card": card, "intent": routed.intent, "generation_id": gen_id})
                if isinstance(result.get("telemetry"), dict) and result.get("telemetry") is not card:
                    await self.send({"type": "telemetry", "card": result["telemetry"], "generation_id": gen_id})
                elif tool_name == "timers" and isinstance(result.get("telemetry"), dict):
                    await self.send({"type": "telemetry", "card": result["telemetry"], "generation_id": gen_id})
                reply = str(result.get("summary") or reply or "")
                if routed.device_action:
                    await self.send({"type": "device_action", "action": routed.device_action, "generation_id": gen_id})
                if routed.media_command and tool_name != "music":
                    asyncio.create_task(self._legacy_media_command(routed.media_command))
            else:
                if routed.device_action:
                    await self.send({"type": "device_action", "action": routed.device_action, "generation_id": gen_id})
                if routed.media_command:
                    asyncio.create_task(self._legacy_media_command(routed.media_command))
                if routed.telemetry:
                    await self.send({"type": "telemetry", "card": routed.telemetry, "generation_id": gen_id})
                    await self.send({"type": "card", "card": routed.telemetry, "intent": routed.intent, "generation_id": gen_id})
            if routed.extra.get("open") == "enrollment":
                await self.send({"type": "open_enrollment", "generation_id": gen_id})
            if routed.extra.get("slideshow"):
                await self.runtime.hub.broadcast(
                    {
                        "type": "slideshow",
                        "action": "start",
                        "source": routed.extra.get("slideshow_source"),
                        "generation_id": gen_id,
                    },
                    kinds=("ui",),
                )
            if routed.extra.get("app_view"):
                await self._broadcast_app_view(routed.extra["app_view"])
            if routed.extra.get("sleep"):
                await self.runtime.hub.broadcast({"type": "sleep", "generation_id": gen_id}, kinds=("ui",))
            if routed.extra.get("routine"):
                await self.runtime.hub.broadcast(
                    {
                        "type": "routine",
                        "action": str(routed.extra.get("routine")),
                        "generation_id": gen_id,
                    },
                    kinds=("ui",),
                )
            if routed.extra.get("open_card"):
                await self.runtime.hub.broadcast(
                    {
                        "type": "open_card",
                        "card_type": str(routed.extra.get("open_card")),
                        "generation_id": gen_id,
                    },
                    kinds=("ui",),
                )

            if reply:
                self._record_history(clean_text, reply)
                await self._speak_single(reply, gen_id, whisper_mode)
                asked = reply.rstrip().endswith("?") and not routed.tool_call  # "How long should the pasta timer be?"
                if DIALOGUE.has_held(self.scope_device_id) or (asked and self._may_reopen_mic(reply)):
                    await self._begin_follow_up_listen(gen_id, whisper_mode)
            else:
                await self.send({"type": "state", "mode": "home", "phase": "idle", "generation_id": gen_id})
            return

        last_reply = next((str(h["content"]) for h in reversed(self.history) if h["role"] == "assistant"), "")
        said_nothing = _BARE_REMARK_RE.fullmatch(bare) and not re.search(r"\d|\?$", clean_text.strip())  # "Yes, 20." and "Huh?" say something
        if replan_note is None and said_nothing and not _OFFERED_RE.search(last_reply):
            self._note_route("bare_remark")
            await self.send({"type": "state", "mode": "home", "phase": "idle", "generation_id": gen_id})
            return

        # Tier 2: streaming Qwen4-35B-A3B tool loop + sentence-chunked async TTS.
        self._note_route("llm:replan" if replan_note else "llm")
        sentence_queue: asyncio.Queue[str | None] = asyncio.Queue()
        seq_counter = 0
        speaking_started = False
        first_sentence = asyncio.Event()
        tts_ready_noted = False

        async def tts_worker() -> None:
            nonlocal seq_counter, speaking_started, tts_ready_noted
            while True:
                sentence = await sentence_queue.get()
                if sentence is None or self.cancel_event.is_set() or gen_id != self.generation_id:
                    sentence_queue.task_done()
                    break
                try:
                    persona = self.persona()
                    tts_res = await self.runtime.audio.synthesize(
                        sentence, whisper_mode=whisper_mode, voice=persona.voice, speed=persona.speed
                    )
                except Exception:
                    tts_res = None
                if self.cancel_event.is_set() or gen_id != self.generation_id:
                    sentence_queue.task_done()
                    break
                if not tts_ready_noted:
                    tts_ready_noted = True
                    if self._turn is not None:
                        self._turn.stage("tts_ready")
                if not speaking_started:
                    speaking_started = True
                    await self.send(
                        {
                            "type": "state",
                            "mode": "awake",
                            "phase": "speaking",
                            "generation_id": gen_id,
                            "whisper": bool(whisper_mode),
                        }
                    )
                seq_counter += 1
                await self.send(
                    {
                        "type": "tts_chunk",
                        "seq": seq_counter,
                        "text": sentence,
                        "audio_b64": _base64_audio(tts_res.wav_bytes if tts_res else None),
                        "mime": "audio/wav",
                        "backend": tts_res.backend if tts_res else "text-only",
                        "generation_id": gen_id,
                        "whisper": bool(getattr(tts_res, "whisper", whisper_mode)),
                        "volume_scale": float(getattr(tts_res, "volume_scale", WHISPER_VOLUME if whisper_mode else 1.0)),
                    }
                )
                sentence_queue.task_done()

        tts_task = asyncio.create_task(tts_worker())
        pending_before = capability_harness.get_pending()

        async def on_sentence(sentence: str) -> None:
            if not self.cancel_event.is_set():
                if not first_sentence.is_set():
                    first_sentence.set()
                    if self._turn is not None:
                        self._turn.stage("first_sentence")
                await sentence_queue.put(sentence)

        async def filler() -> None:
            """If the model is slow to speak, say a short persona line so the room is never silent."""
            try:
                await asyncio.wait_for(first_sentence.wait(), FILLER_AFTER_S)
                return
            except asyncio.TimeoutError:
                pass
            if whisper_mode or self.cancel_event.is_set() or gen_id != self.generation_id:
                return
            line = PERSONA.pick_filler(self.scope_device_id)
            if not line:
                return
            persona = self.persona()
            try:
                res = await self.runtime.audio.synthesize(line, voice=persona.voice, speed=persona.speed)
            except Exception:
                return
            if res is None or first_sentence.is_set() or self.cancel_event.is_set() or gen_id != self.generation_id:
                return
            await self.send(
                {
                    "type": "tts_chunk",
                    "seq": 0,
                    "text": line,
                    "filler": True,
                    "audio_b64": _base64_audio(res.wav_bytes),
                    "mime": "audio/wav",
                    "backend": res.backend,
                    "generation_id": gen_id,
                    "whisper": False,
                    "volume_scale": float(getattr(res, "volume_scale", 1.0)),
                }
            )

        filler_task = asyncio.create_task(filler())

        async def on_escalate(reason: str) -> None:
            # Keeps the "thinking" look going while the planner works, and records that it happened.
            self._note_route("llm:replan")
            if self._turn is not None:
                self._turn.note(f"planner: {reason}")

        async def on_card(card: dict[str, Any]) -> None:
            if self.cancel_event.is_set():
                return
            await self.send({"type": "card", "card": card, "generation_id": gen_id})
            if "metrics" in card or card.get("type") is None:
                await self.send({"type": "telemetry", "card": card, "generation_id": gen_id})

        try:
            full_reply = await self.runtime.llm.run_turn(
                clean_text,
                self.history,
                on_sentence=on_sentence,
                on_telemetry=on_card,
                cancel_event=self.cancel_event,
                escalate_note=replan_note,
                on_escalate=on_escalate,
                # "I can't reach Home Assistant" beats "my brain's off, but lights still work".
                if_unavailable=str((prefetched or {}).get("summary") or "") if replan_note else "",
            )
            await sentence_queue.put(None)
            await tts_task
        finally:
            if not filler_task.done():
                filler_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await filler_task
            if not tts_task.done():
                tts_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await tts_task

        if self.cancel_event.is_set() or gen_id != self.generation_id:
            return

        final_text, follow_up = extract_follow_up(full_reply)
        pending_after = capability_harness.get_pending()
        await self._open_queued_app_views()
        if pending_after and pending_after != pending_before:
            follow_up = True
        # A reply that ends in a question keeps the mic open for the answer without the wake word.
        if not follow_up and final_text.rstrip().endswith("?") and self._may_reopen_mic(final_text):
            follow_up = True
        if final_text or follow_up:
            self._record_history(clean_text, final_text or "[follow_up requested]")
        await self.send(
            {
                "type": "tts_done",
                "text": final_text,
                "generation_id": gen_id,
                "whisper": bool(whisper_mode),
                "follow_up": bool(follow_up),
            }
        )
        if follow_up:
            await self._begin_follow_up_listen(gen_id, whisper_mode)

    def _may_reopen_mic(self, reply: str) -> bool:
        """Is this question worth listening for without the wake word? Counts each yes against the limit."""
        if self._auto_follow_ups >= MAX_AUTO_FOLLOW_UPS or reply == LEAK_FALLBACK:
            return False
        if self._strict_until > time.time():
            return False
        if self._turn_mode == "followup" and _CONFUSED_RE.search(reply):
            return False  # it was heard without the wake word and made no sense: most likely not meant for Torva
        self._auto_follow_ups += 1
        return True

    async def _maybe_learn_voice(self, text: str, gen_id: int, whisper_mode: bool) -> bool:
        """Hook overridden by DeviceSession: only a microphone session has a voice to learn."""
        return False

    async def _maybe_stop_ringing(self, text: str, gen_id: int, whisper_mode: bool) -> bool:
        """While something is ringing, act on that and not on the next scheduled alarm. For an alarm "stop" snoozes and
        "cancel" or "turn it off" ends it; a timer or reminder is dismissed by either."""
        command = _ring_command(text)
        if command is None:
            return False
        off, kind, mod = command
        timers = self.runtime.timers
        entry = timers.ringing(kind)
        if entry is not None and kind is None and entry.kind != "alarm" and time.time() - entry.fire_at > 60:
            entry = timers.ringing("alarm")  # a timer beeps briefly; a bare "stop" a while later is about something else
        if _names_other(mod, entry):
            return False
        if entry is None:
            if kind in (None, "alarm"):
                # A display can still be ringing after a server restart, when nothing is left to answer here.
                await self.send({"type": "alarm_stop"})
            return False
        self._note_route("alarm_stop")
        reply = ""
        if entry.kind != "alarm":
            await timers.dismiss_ringing(entry_id=entry.id)
        elif off:
            await timers.dismiss_ringing(entry_id=entry.id)
            reply = "Alarm off."
        else:
            await timers.snooze_ringing(SNOOZE_S, entry.id)
            reply = f"Snoozed for {SNOOZE_S // 60} minutes. Say cancel the alarm to turn it off."
        self._record_history(text, reply or "Stopped.")
        if reply:
            await self._speak_single(reply, gen_id, whisper_mode)
        else:
            await self.send({"type": "state", "mode": "home", "phase": "idle", "generation_id": gen_id})
        return True

    async def _answer_ringing_alarm(self, heard: str, score: float, started: float) -> bool:
        """ "Turn it off" said over a ringing alarm is often all Whisper gets; act on it without the wake name."""
        entry = self.runtime.timers.ringing("alarm")
        command = _ring_command(heard)
        if entry is None or command is None or _names_other(command[2], entry):
            return False
        LOG.wake(True, heard, score, (time.time() - started) * 1000, "alarm ringing")
        self.runner.reset_stream()
        await self.cancel_inflight(send_state=False)
        await self._early_duck(False)
        self._turn_mode = "wake"
        self.start_turn(heard)  # the turn answers it first thing (_maybe_stop_ringing)
        return True

    async def _open_queued_app_views(self) -> None:
        for cap in capability_harness.pop_queued_open():
            await self._broadcast_app_view({"action": "open", "capability": cap})

    async def _broadcast_app_view(self, view: dict[str, Any]) -> None:
        """Send an open/close command for an embedded app view to the UI WebView."""
        payload: dict[str, Any] = {"type": "app_view"}
        if view.get("action") or view.get("capability"):
            cap = view.get("capability") if isinstance(view.get("capability"), dict) else None
            if cap is not None:
                payload.update(
                    {
                        "action": str(view.get("action") or "open"),
                        "id": cap.get("id"),
                        "name": cap.get("name"),
                        "url": cap.get("url"),
                        "kind": cap.get("kind"),
                        "description": cap.get("description"),
                        "voice_home": bool(cap.get("voice_home", True)),
                    }
                )
            else:
                payload.update({k: v for k, v in view.items() if k != "capability"})
        await self.runtime.hub.broadcast(payload, kinds=("ui",))

    async def _maybe_handle_capability_turn(
        self, text: str, gen_id: int, whisper_mode: bool
    ) -> bool:
        """Handle self-extension confirmations and open app-view requests immediately."""

        def _start_build(request: str, what_is_missing: str) -> Any:
            return self_improve.start_build_job(
                request,
                what_is_missing,
                broadcast=lambda payload: self.runtime.hub.broadcast(payload, kinds=("ui", "device")),
                speak=self._speak_callback,
                wait_ready=self.wait_until_quiet,
                whisper_mode=whisper_mode,
                generation_id=gen_id,
                manager=self.runtime.agent_jobs,
            )

        # Self-improvement: confirm/decline a pending build offer, or undo the last build ("undo that").
        improve = await self_improve.handle_turn(text, _start_build, history=self.history)
        if improve is not None:
            self._record_history(text, improve.text)
            await self._speak_single(improve.text, gen_id, whisper_mode, job_id=improve.job_id, callback=False)
            return True

        pending = capability_harness.get_pending()
        if pending:
            if capability_harness.is_affirmative(text):
                capability_harness.clear_pending()
                try:
                    installed = capability_harness.install_capability(pending)
                except Exception as exc:
                    reply = f"I couldn't save that capability yet: {exc}"
                    self._record_history(text, reply)
                    await self._speak_single(reply, gen_id, whisper_mode)
                    return True
                if installed.get("kind") == "web_app" and installed.get("url"):
                    await self._broadcast_app_view({"action": "open", "capability": installed})
                reply = f"Done. I built that out and opening {installed['name']} now."
                self._record_history(text, reply)
                await self._speak_single(reply, gen_id, whisper_mode)
                return True
            if capability_harness.is_negative(text):
                capability_harness.clear_pending()
                reply = "No problem. I'll leave that one alone for now."
                self._record_history(text, reply)
                await self._speak_single(reply, gen_id, whisper_mode)
                return True
            # Not a yes/no answer: drop the stale proposal and process normally.
            capability_harness.clear_pending()

        match = capability_harness.match_open_request(text, self.runtime.settings)
        if not match:
            return False
        if match.get("kind") == "installed":
            cap = match["capability"]
            await self._broadcast_app_view({"action": "open", "capability": cap})
            reply = f"Opening {cap.get('name') or 'that'}."
            self._record_history(text, reply)
            await self._speak_single(reply, gen_id, whisper_mode)
            return True
        proposal = match.get("proposal")
        if proposal:
            capability_harness.set_pending(proposal)
            reply = (
                f"I can't open {proposal['name']} inside the display yet. "
                "Want me to build that out?"
            )
            self._record_history(text, reply)
            await self._speak_single(reply, gen_id, whisper_mode)
            await self._begin_follow_up_listen(gen_id, whisper_mode)
            return True
        return False

    # ------------------------------------------------------- compound fast path
    async def _run_compound(self, text: str, gen_id: int, whisper_mode: bool) -> bool:
        """Each clause through the router and tools (planner for the ones it cannot read), one merged reply."""
        rt = self.runtime

        async def ignore(_item: Any) -> None:
            return None

        async def plan(clause: str) -> str:
            return await rt.llm.run_turn(clause, list(self.history[-6:]), ignore, ignore, self.cancel_event)

        rt.llm.clear_pending()  # the user moved on from any held question
        out = await CompoundRunner(rt.registry, rt.timers, plan, device=self.scope_device_id).run(text, self.cancel_event)
        if out is None:
            return False
        self._note_route("compound")
        await self._open_queued_app_views()
        if out.card:
            await self.send({"type": "card", "card": out.card, "intent": out.card_intent, "generation_id": gen_id})
        for tele in out.telemetry:
            await self.send({"type": "telemetry", "card": tele, "generation_id": gen_id})
        for action in out.device_actions:
            await self.send({"type": "device_action", "action": action, "generation_id": gen_id})
        if out.hold is not None:
            rt.llm._pending_confirm = out.hold  # a protected step waits for a spoken yes (see action_safety)
        self._record_history(text, out.reply)
        await self._speak_single(out.reply, gen_id, whisper_mode)
        if out.follow_up:
            await self._begin_follow_up_listen(gen_id, whisper_mode)
        return True

    # ------------------------------------------------------- async agent path
    async def _start_agent_job(self, text: str, gen_id: int, whisper_mode: bool) -> None:
        """Fast-ack immediately, then run the compound request in a background job."""
        job_id = uuid.uuid4().hex[:8]
        est = estimate_steps(text)
        await self.runtime.hub.broadcast(
            {
                "type": "agent_job",
                "job_id": job_id,
                "status": "started",
                "prompt": text,
                "estimated_total": est,
                "whisper": bool(whisper_mode),
                "generation_id": gen_id,
            },
            kinds=("ui", "device"),
        )
        ack = fast_ack_for(text)
        await self._speak_single(ack, gen_id, whisper_mode, job_id=job_id, callback=False)

        async def on_step(payload: dict[str, Any]) -> None:
            await self.runtime.hub.broadcast(payload, kinds=("ui", "device"))

        async def on_card(card: dict[str, Any]) -> None:
            await self.runtime.hub.broadcast(
                {"type": "card", "card": card, "job_id": job_id, "generation_id": self.generation_id},
                kinds=("ui",),
            )

        async def on_done(payload: dict[str, Any]) -> None:
            if payload.get("status") == "done" and payload.get("summary"):
                self._record_history(text, str(payload.get("summary") or ""))
            await self.runtime.hub.broadcast(payload, kinds=("ui", "device"))

        async def on_speak(summary: str, whisper: bool, follow_up: bool) -> None:
            await self._speak_callback(summary, whisper, follow_up, job_id)

        async def wait_ready() -> None:
            await self.wait_until_quiet()

        self.runtime.agent_jobs.start_job(
            text,
            whisper_mode,
            job_id=job_id,
            history=list(self.history[-6:]),
            estimated_steps=est,
            on_step=on_step,
            on_card=on_card,
            on_done=on_done,
            on_speak=on_speak,
            wait_ready=wait_ready,
        )

    def _is_mid_utterance(self) -> bool:
        """Hook overridden by DeviceSession while the mic is collecting speech."""
        return False

    async def wait_until_quiet(self, timeout: float = 25.0) -> None:
        """Wait until the user is not mid-utterance or in another active turn."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        current = asyncio.current_task()
        while loop.time() < deadline:
            if self.closing:
                return
            active_running = (
                self.active_task is not None
                and not self.active_task.done()
                and self.active_task is not current
            )
            if not active_running and not self._is_mid_utterance():
                return
            await asyncio.sleep(0.15)

    def _playback_remaining(self) -> float:
        """Seconds of already-sent speech this session's speaker still has to play. Overridden where it is known."""
        return 0.0

    async def _wait_for_playback_end(self, gen_id: int) -> bool:
        """Hold until the display has finished speaking. False if the turn was cancelled or superseded meanwhile.

        The reply's audio is sent as fast as it is synthesised, well ahead of playback. Opening the listening window
        at that point put the mic (and the "listening" look) on top of the end of the reply, so a user answering
        talked over Torva and the two overlapped.
        """
        waited = False
        deadline = time.time() + FOLLOW_UP_MAX_WAIT_S
        while True:
            # A cancel bumps generation_id, so that is the signal (cancel_event can be a stale leftover for callbacks).
            if self.closing or gen_id != self.generation_id:
                return False
            remaining = self._playback_remaining()
            if remaining <= 0 or time.time() > deadline:
                break
            waited = True
            await asyncio.sleep(min(remaining, 0.25))
        if waited:
            await asyncio.sleep(FOLLOW_UP_TAIL_S)  # let the room's echo of the last word die away
            if self.closing or gen_id != self.generation_id:
                return False
        return True

    async def _begin_follow_up_listen(self, gen_id: int, whisper_mode: bool) -> None:
        """Offer a 6 second no-wake-word follow-up listening window, once Torva has finished speaking."""
        if not await self._wait_for_playback_end(gen_id):
            return
        await self.send(
            {
                "type": "follow_up_listen",
                "duration_ms": 6000,
                "whisper": bool(whisper_mode),
                "generation_id": gen_id,
            }
        )
        await self.on_follow_up_listen(6000, bool(whisper_mode), gen_id)

    async def on_follow_up_listen(self, duration_ms: int, whisper_mode: bool, gen_id: int) -> None:
        """Hook overridden by DeviceSession to capture speech without requiring a wake word."""
        return None

    async def _speak_callback(self, text: str, whisper_mode: bool, follow_up: bool, job_id: str) -> None:
        """Speak a completed background job's summary without cancelling another turn."""
        if self.closing:
            return
        clean = sanitize_spoken_text(text)
        if not clean:
            return
        try:
            persona = self.persona()
            tts_res = await self.runtime.audio.synthesize(
                clean, whisper_mode=whisper_mode, voice=persona.voice, speed=persona.speed
            )
        except Exception:
            tts_res = None
        if self.closing:
            return
        await self.send(
            {
                "type": "state",
                "mode": "awake",
                "phase": "speaking",
                "generation_id": self.generation_id,
                "job_id": job_id,
                "callback": True,
                "whisper": bool(whisper_mode),
            }
        )
        await self.send(
            {
                "type": "tts_chunk",
                "seq": 1,
                "text": clean,
                "audio_b64": _base64_audio(tts_res.wav_bytes if tts_res else None),
                "mime": "audio/wav",
                "backend": tts_res.backend if tts_res else "text-only",
                "generation_id": self.generation_id,
                "job_id": job_id,
                "callback": True,
                "whisper": bool(getattr(tts_res, "whisper", whisper_mode)),
                "volume_scale": float(getattr(tts_res, "volume_scale", WHISPER_VOLUME if whisper_mode else 1.0)),
            }
        )
        await self.send(
            {
                "type": "tts_done",
                "text": clean,
                "generation_id": self.generation_id,
                "job_id": job_id,
                "callback": True,
                "whisper": bool(whisper_mode),
                "follow_up": bool(follow_up),
            }
        )
        if follow_up:
            await self._begin_follow_up_listen(self.generation_id, whisper_mode)

    def _record_history(self, user_text: str, reply: str) -> None:
        self.history.append({"role": "user", "content": user_text})
        self.history.append({"role": "assistant", "content": reply})
        if len(self.history) > 12:
            self.history = self.history[-12:]

    async def _set_mic_muted(self, muted: bool) -> None:
        """Software mute for this display's device: its microphone path is dropped until unmuted."""
        device = self.scope_device_id
        if not device:
            return  # an untagged browser tab has no device to silence; its own screen still honours the button
        if muted:
            self.runtime.muted_devices.add(device)
            self.listening = False
            self.audio_buf.clear()
            voice = self.runtime.voice_sessions.get(device)
            if voice is not None and voice.collecting:
                await voice.handle_json({"type": "cancel"})  # muted mid-sentence: do not act on half of it
        else:
            self.runtime.muted_devices.discard(device)
            self.runtime.audio.get_runner(device).reset_stream()
        logger.info("microphone %s for %s", "muted" if muted else "unmuted", device)
        await self.runtime.hub.broadcast({"type": "mute", "value": muted}, kinds=("ui", "device"), device_id=device)

    async def handle_wakeword_feedback(self, data: dict[str, Any]) -> None:
        """Save the active 2-second PCM ring buffer for weekly false-positive retraining."""
        kind = str(data.get("kind") or "false_positive")
        if kind == "false_positive":
            self._strict_until = time.time() + STRICT_AFTER_COMPLAINT_S
            if (getattr(self, "capture_mode", None) or self._turn_mode) == "followup":
                # The microphone had been left open after a real wake: that clip is a good "Torva", not a mistake.
                await self.send({"type": "feedback_saved", "kind": kind, "path": ""})
                return
        # The clip that triggered the wake, when there was one: by the time someone taps, the ring has moved on.
        pcm = getattr(self, "wake_candidate", b"") or self.feedback_ring.snapshot(2.0)
        try:
            path = await asyncio.to_thread(save_wake_feedback, self.runtime.cfg, kind, pcm)
            await self.send({"type": "feedback_saved", "kind": kind, "path": str(path)})
        except Exception as exc:
            logger.warning("Wake-word feedback save failed: %s", exc)
            await self.send({"type": "error", "message": f"Feedback failed: {exc}"})

    async def _legacy_media_command(self, command: str) -> None:
        try:
            from server.tools.media_jellyfin import send_playstate_command

            await send_playstate_command(command, self.runtime.settings)
        except Exception:
            pass

    async def _speak_single(
        self,
        text: str,
        gen_id: int,
        whisper_mode: bool = False,
        *,
        job_id: str | None = None,
        callback: bool = False,
    ) -> None:
        clean = sanitize_spoken_text(text)
        payload_meta: dict[str, Any] = {}
        if job_id:
            payload_meta["job_id"] = job_id
        if callback:
            payload_meta["callback"] = True

        async def synth(chunk: str) -> Any:
            try:
                persona = self.persona()
                return await self.runtime.audio.synthesize(
                    chunk, whisper_mode=whisper_mode, voice=persona.voice, speed=persona.speed
                )
            except Exception:
                return None

        # Kokoro costs ~0.4 s of CPU per second of speech. Synthesizing the whole reply first meant a long answer
        # was silent for seconds; instead send phrase by phrase, synthesizing the next while the display plays this.
        chunks = split_for_speech(clean) or [clean]
        pending = asyncio.create_task(synth(chunks[0]))
        try:
            for i, chunk in enumerate(chunks):
                tts_res = await pending
                pending = asyncio.create_task(synth(chunks[i + 1])) if i + 1 < len(chunks) else None
                if self.cancel_event.is_set() or gen_id != self.generation_id:
                    return
                if i == 0:
                    await self.send(
                        {
                            "type": "state",
                            "mode": "awake",
                            "phase": "speaking",
                            "generation_id": gen_id,
                            "whisper": bool(whisper_mode),
                            **payload_meta,
                        }
                    )
                await self.send(
                    {
                        "type": "tts_chunk",
                        "seq": i + 1,
                        "text": chunk,
                        "audio_b64": _base64_audio(tts_res.wav_bytes if tts_res else None),
                        "mime": "audio/wav",
                        "backend": tts_res.backend if tts_res else "text-only",
                        "generation_id": gen_id,
                        "whisper": bool(getattr(tts_res, "whisper", whisper_mode)),
                        "volume_scale": float(getattr(tts_res, "volume_scale", WHISPER_VOLUME if whisper_mode else 1.0)),
                        **payload_meta,
                    }
                )
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
        await self.send(
            {
                "type": "tts_done",
                "text": clean,
                "generation_id": gen_id,
                "whisper": bool(whisper_mode),
                **payload_meta,
            }
        )


class UiSession(BaseClientSession):
    """Browser / WebView session on /ws (PTT, text queries, cards, enrollment)."""

    # Touch controls about the voice belong to the session that owns this display's mic and speaker. Handled here they
    # only changed the picture: the Echo kept talking, and "wrong wake" saved an empty clip.
    _VOICE_EVENTS = frozenset({"cancel", "talk", "wakeword_feedback"})

    async def handle_binary(self, pcm_bytes: bytes) -> None:
        if self.scope_device_id in self.runtime.muted_devices:
            return
        self.feedback_ring.append(pcm_bytes)
        if self.listening:
            self.audio_buf.extend(pcm_bytes)
        rms = compute_rms(pcm_bytes)
        await self.send({"type": "mic_rms", "rms": round(rms, 4)})

    async def handle_json(self, data: dict[str, Any]) -> None:
        evt = data.get("type")
        if evt == "ping":
            await self.send({"type": "pong", "server_time": time.time()})
            return
        voice = self.runtime.voice_sessions.get(str(self.scope_device_id or ""))
        if voice is not None and evt in self._VOICE_EVENTS:
            if evt == "cancel" and self.active_task and not self.active_task.done():
                await self.cancel_inflight(next_phase="idle")  # a typed question runs in this session
            await voice.handle_json(data)
            if evt == "wakeword_feedback":
                await voice.handle_json({"type": "cancel"})  # nobody was talking to Torva, so drop the turn
            return
        if evt == "player_state":
            PLAYER.on_ui_state(data, self.scope_device_id)
            return
        if evt == "set_theme":
            await THEME.set(str(data.get("name") or ""))
            return
        if evt == "mute":
            await self._set_mic_muted(bool(data.get("value")))
            return
        if evt == "cancel":
            next_phase = "listening" if data.get("resume_listening") else "idle"
            await self.cancel_inflight(next_phase=next_phase)
            return
        if evt == "audio_start":
            if self.scope_device_id in self.runtime.muted_devices:
                return
            if self.active_task and not self.active_task.done():
                await self.cancel_inflight(next_phase="listening")
            else:
                await self.send(
                    {
                        "type": "state",
                        "mode": "awake",
                        "phase": "listening",
                        "generation_id": self.generation_id,
                    }
                )
            self.audio_buf.clear()
            self.listening = True
            return
        if evt == "audio_chunk":
            b64 = data.get("pcm_b64")
            if isinstance(b64, str) and b64:
                try:
                    pcm_bytes = base64.b64decode(b64)
                except Exception:
                    await self.send({"type": "error", "message": "Invalid audio base64"})
                    return
                self.feedback_ring.append(pcm_bytes)
                if self.listening:
                    self.audio_buf.extend(pcm_bytes)
                rms = float(data.get("rms") if data.get("rms") is not None else compute_rms(pcm_bytes))
                await self.send({"type": "mic_rms", "rms": round(rms, 4)})
            return
        if evt == "audio_end":
            self.listening = False
            audio_bytes = bytes(self.audio_buf)
            self.audio_buf.clear()
            if not audio_bytes:
                await self.send({"type": "state", "mode": "home", "phase": "idle", "generation_id": self.generation_id})
                return
            await self._transcribe_and_turn(audio_bytes)
            return
        if evt == "text_query":
            query_text = str(data.get("text") or "").strip()
            if self.active_task and not self.active_task.done():
                await self.cancel_inflight(next_phase="thinking")
            await self.send({"type": "transcript", "text": query_text, "generation_id": self.generation_id})
            self.start_turn(query_text)
            return
        if evt == "cancel_timer":
            tid = str(data.get("id") or "")
            if tid:
                await self.runtime.timers.cancel_by_id(tid)
            return
        if evt in {"card_request", "get_card"}:
            card_type = str(data.get("card_type") or data.get("card") or "weather").lower()
            await self._send_card(card_type, data.get("args") or {})
            return
        if evt in {"tool_action", "card_action"}:
            tool_name = str(data.get("tool") or "")
            args = data.get("args") or {}
            if not tool_name and data.get("card_type"):
                mapped = _CARD_DEFAULTS.get(str(data["card_type"]).lower())
                if mapped:
                    tool_name = mapped[0]
            if not tool_name:
                await self.send({"type": "error", "message": "Missing tool name"})
                return
            if tool_name in ADMIN_TOOLS:
                await self.send({"type": "error", "message": f"{tool_name} is voice-only"})
                return
            result = await self.runtime.registry.execute(tool_name, args)
            card = result.get("card") or result.get("telemetry")
            if isinstance(card, dict):
                await self.runtime.hub.broadcast({"type": "card", "card": card}, exclude=self.handle.ws)
            await self.send({"type": "tool_result", "tool": tool_name, "result": result})
            return
        if evt == "wakeword_feedback":
            await self.handle_wakeword_feedback(data)
            return
        if evt == "feedback":
            kind = str(data.get("kind") or "false_positive")
            b64 = str(data.get("audio_b64") or data.get("pcm_b64") or "")
            if b64:
                try:
                    audio = base64.b64decode(b64)
                    if not (audio[:4] == b"RIFF"):
                        audio = pcm16_to_wav(audio)
                    path = self.runtime.enroller.record_feedback(kind, audio)
                    await self.send({"type": "feedback_saved", "kind": kind, "path": str(path)})
                except Exception as exc:
                    await self.send({"type": "error", "message": f"Feedback failed: {exc}"})
            else:
                await self.send({"type": "error", "message": "No audio supplied for feedback"})
            return
        if evt == "wakeword_status":
            await self.send({"type": "wakeword_status", **self.runtime.wakeword_status()})
            return
        if evt == "retrain_wakeword":
            started = self.runtime.start_weekly_retrain()
            await self.send({"type": "retrain_started", "started": started})
            return
        if evt == "start_enrollment":
            session = self.runtime.enroller.start(
                phrase_hint=str(data.get("phrase") or ""),
                target_samples=data.get("samples"),
            )
            await self.send({"type": "enrollment_progress", **session.metadata()})
            return
        if evt == "skip_noise":
            with contextlib.suppress(KeyError):
                self.runtime.enroller.skip_noise()
            return
        if evt == "finish_enrollment":
            with contextlib.suppress(KeyError):
                meta = await self.runtime.enroller.finalize()
                await self.send({"type": "enrollment_finalized", **meta})
            return
        if evt == "device_action":
            # Volume only. Restarting or unlocking a display goes through the device tool, which looks at alarms first.
            wanted = data.get("action")
            if not isinstance(wanted, dict) or not str(wanted.get("action") or "").startswith("volume_"):
                await self.send({"type": "error", "message": "Unknown device action"})
                return
            await self.runtime.hub.broadcast(
                {"type": "device_action", "action": wanted},
                kinds=("device",),
                device_id=self.scope_device_id,
            )
            return
        await self.send({"type": "error", "message": f"Unknown event type: {evt}"})

    async def _transcribe_and_turn(self, audio_bytes: bytes) -> None:
        whisper_info = self.runtime.audio.detect_whisper(audio_bytes, device_id="browser", playback_active=bool(PLAYER.active))
        whisper_mode = bool(whisper_info.get("is_whisper"))
        try:
            transcript = await self.runtime.stt.transcribe(audio_bytes)
        except Exception as exc:
            await self.send({"type": "error", "message": f"STT error: {exc}"})
            await self.send({"type": "state", "mode": "home", "phase": "idle", "generation_id": self.generation_id})
            return
        await self.send(
            {
                "type": "transcript",
                "text": transcript,
                "generation_id": self.generation_id,
                "whisper": whisper_mode,
                "whisper_confidence": whisper_info.get("confidence", 0.0),
            }
        )
        if transcript.strip():
            self.start_turn(transcript, whisper_mode=whisper_mode)
        else:
            await self.send({"type": "state", "mode": "home", "phase": "idle", "generation_id": self.generation_id})

    async def _send_card(self, card_type: str, extra_args: dict[str, Any]) -> None:
        mapped = _CARD_DEFAULTS.get(card_type)
        if mapped is None:
            await self.send({"type": "error", "message": f"Unknown card type: {card_type}"})
            return
        tool_name, args = mapped
        merged = dict(args)
        for key in ("destination", "query", "action", "command", "value"):
            if key in extra_args and extra_args[key] not in (None, ""):
                merged[key] = extra_args[key]
        result = await self.runtime.registry.execute(tool_name, merged)
        card = result.get("card") or result.get("telemetry")
        if not (isinstance(card, dict) and card.get("type")) and result.get("summary"):
            # The display cannot draw a card without a type, and the button would seem dead: show the answer in words.
            card = {"type": "notice", "title": card_type.capitalize(), "message": str(result["summary"])}
        if isinstance(card, dict):
            await self.send({"type": "card", "card": card})
            await self.runtime.hub.broadcast({"type": "card", "card": card}, exclude=self.handle.ws)
        if result.get("telemetry"):
            await self.send({"type": "telemetry", "card": result["telemetry"]})


class DeviceSession(BaseClientSession):
    """Echo Show 5 kiosk session on /ws/device: continuous 16 kHz PCM + wake word."""

    log_source = "voice"

    def __init__(self, handle: SocketHandle, runtime: "ServerRuntime", device_id: str) -> None:
        super().__init__(handle, runtime)
        self.device_id = device_id
        self.runner = runtime.audio.get_runner(device_id)
        # Echo cancellation: the canceller learns what this device's speaker plays from the frames we send it.
        self.aec = runtime.audio.aec
        self._early_ducked = False
        handle.observer = self._observe_outgoing
        self.collecting = False
        self.collector: UtteranceCollector | None = None
        self.capture_mode: str | None = None
        self.capture_started = 0.0
        self.capture_timeout = 8.5
        self.wake_candidate = b""
        self.ptt_pre_ring = b""
        self._carry = b""  # audio already captured when we keep listening after a trailing-off clip
        self._extensions = 0
        self._resumes = 0
        self._capture_t0 = 0.0
        self._verifying = False
        self._verify_started = False
        self._verify_score = 0.0
        self._verify_pre = b""
        self._verify_buf = bytearray()
        self._verify_phone = False  # the clip being checked is from a phone that is already streaming
        # Set while listening after a doubtful wake: (what Whisper heard, score, why, the clip). Nothing is shown,
        # played or ducked until the words turn out to be a request.
        self._tentative: tuple[str, float, str, bytes] | None = None
        self._recent_wakes: deque[tuple[float, str, bytes]] = deque(maxlen=4)  # (when, why, clip), newest last
        self._last_rms_sent = 0.0
        self._loudest = (0.0, 0.0)  # (level, when): the loudest sound of about the last minute
        self._verify_task: asyncio.Task[None] | None = None
        self._ring_ear: VadSlicer | None = None  # listens for a bare "stop" while an alarm rings
        self._ring_task: asyncio.Task[None] | None = None
        self._ring_clip: bytes | None = None  # the latest thing said while the previous one was being transcribed
        self._ring_ear_for = ""  # "alarm" or "speech": what the ear above was set up for
        self._spoken: deque[str] = deque(maxlen=6)  # the last sentences of the reply sent to the speaker
        self._spoken_gen: Any = None  # ... and which reply that is
        self._turn_judge: asyncio.Task[None] | None = None  # Smart Turn, looking at the current pause
        self._last_clip = b""  # what the current turn was heard from
        self._lesson: speakers.Lesson | None = None  # somebody is teaching us their voice
        self._mic_restart_at = float("-inf")
        self.link_busy_s = 0.0  # the longest wait this socket caused since the last heartbeat
        self.mic_seen()
        self.mode = "home"  # "car" while a phone is on Android Auto: replies get shorter
        self.caps: list[str] = []
        self.location: tuple[float, float, str] | None = None

    async def send(self, payload: dict[str, Any]) -> None:
        await super().send(payload)
        if self.closing:
            return
        typ = str(payload.get("type") or "")
        if typ in {"init", "hello_ack", "pong", "link_pong", "link_ack", "timers", "device_action", "feedback_saved", "timer_fired"}:
            return
        if typ == "mic_rms" and (not self.collecting or self._tentative is not None):
            return
        if typ in {
            "state",
            "transcript",
            "card",
            "telemetry",
            "cancelled",
            "tts_done",
            "tts_chunk",
            "wake",
            "open_enrollment",
            "error",
            "mic_rms",
            "follow_up_listen",
            "agent_step",
            "agent_done",
            "agent_job",
            "ha_alert",
        }:
            mirror = payload
            if typ in {"tts_chunk", "wake"} and "audio_b64" in payload:
                mirror = dict(payload)
                mirror.pop("audio_b64", None)
            # Mirror this device's state to its own display, not to every browser tab that happens to be open.
            await self.runtime.hub.broadcast(mirror, kinds=("ui",), device_id=self.scope_device_id)

    def _observe_outgoing(self, payload: dict[str, Any]) -> None:
        self.aec.on_outgoing(self.device_id, payload)
        if payload.get("type") == "tts_chunk" and payload.get("text"):
            if payload.get("generation_id") != self._spoken_gen:
                self._spoken_gen = payload.get("generation_id")
                self._spoken.clear()
            self._spoken.append(str(payload["text"]))

    async def _early_duck(self, on: bool) -> None:
        """Quiet the music as soon as a wake candidate fires, before Whisper has verified it (needs the UI `duck` frame)."""
        if on == self._early_ducked or not self.aec.cfg.early_duck or not self.aec.music_playing(self.device_id):
            return
        self._early_ducked = on
        frame = {"type": "duck", "on": on}
        await self.runtime.hub.broadcast(frame, kinds=("ui",), device_id=self.scope_device_id)
        self.aec.on_outgoing(self.device_id, frame)

    def _is_mid_utterance(self) -> bool:
        return bool((self.collecting and self._tentative is None) or self.listening)

    def _playback_remaining(self) -> float:
        return self.aec.playback_remaining(self.device_id)

    async def on_follow_up_listen(self, duration_ms: int, whisper_mode: bool, gen_id: int) -> None:
        """Capture a follow-up utterance for six seconds without requiring the wake word."""
        if self.closing:
            return
        await self._begin_capture(mode="followup")

    def mic_seen(self) -> None:
        """Start judging the microphone afresh: just connected, or allowed to be quiet until now."""
        self._last_pcm_at = self._last_sound_at = time.monotonic()

    def mic_problem(self) -> str | None:
        """Why this device cannot hear anybody, or None."""
        if self.caps:  # phones only stream after their own wake word
            return None
        if self.device_id in self.runtime.muted_devices:
            self.mic_seen()
            return None
        now = time.monotonic()
        if now - self._last_pcm_at > MIC_GONE_S:
            return "no audio"
        if now - self._last_sound_at > MIC_FLAT_S:
            return "only silence"
        return None

    @property
    def mic_level(self) -> float:
        """How loud the room got lately: tells a quiet room (about 0.001) from a covered or dead microphone (0)."""
        return round(self._loudest[0], 4)

    async def ask_mic_restart(self) -> None:
        """Have the app open its microphone again; not more often than makes sense."""
        now = time.monotonic()
        if now - self._mic_restart_at >= MIC_RESTART_EVERY_S:
            self._mic_restart_at = now
            await self.send({"type": "restart_mic"})

    async def on_pcm(self, pcm: bytes) -> None:
        if not pcm or self.device_id in self.runtime.muted_devices:
            return
        raw = pcm
        self._last_pcm_at = time.monotonic()
        if any(raw):
            self._last_sound_at = self._last_pcm_at
        # Subtract what the speaker is playing (music, Torva's own voice); a no-op, with no added latency, when idle.
        pcm = self.aec.process(self.device_id, raw)
        if not pcm:  # only a partial block so far (the Echo's 320 and 1280 sample frames never produce this)
            return
        self.feedback_ring.append(pcm)
        rms = compute_rms(raw)
        now = time.time()
        if rms >= self._loudest[0] or now - self._loudest[1] > 60:
            self._loudest = (rms, now)
        if now - self._last_rms_sent > 0.12:
            self._last_rms_sent = now
            with contextlib.suppress(Exception):
                await self.send({"type": "mic_rms", "rms": round(rms, 4)})

        # Wake lab: while recording for this device, the microphone fills the lab instead of the wake detector.
        lab = self.runtime.wake_lab
        if lab.feeding(self.device_id):
            saved = lab.feed(self.device_id, pcm)
            if saved is not None:
                await self.runtime.hub.broadcast({"type": "wake_lab", **lab.status()}, kinds=("ui",))
            return

        # Always keep the ring buffer / wake detector fed.
        detected = self.runner.feed(pcm)

        if self._verifying:
            self._verify_buf.extend(pcm)
            # Post-roll is counted in audio actually received: a stalled socket delivers backlog in a
            # burst, and wall-clock waiting would let that burst push the wake word out of the ring.
            if not self._verify_started and len(self._verify_buf) >= self.runtime.audio.wake_verify_delay_ms * 32:
                self._verify_started = True
                self._verify_task = asyncio.create_task(self._verify_then_capture(self._verify_score))
            return

        if self.collecting and self._tentative is not None and detected is not None:
            # The name again while quietly listening: judge this one on its own merits.
            self._drop_tentative("nothing was asked")

        if self.collecting and self.collector is not None:
            clip = self.collector.feed(pcm)
            if clip is not None:
                await self._finish_capture(clip)
            elif now - self.capture_started > self.capture_timeout and not self.collector.in_speech:
                # The start window only applies while the user has not begun; mid-sentence is never cut off.
                if self._carry:
                    carry, self._carry = self._carry, b""
                    await self._finish_capture(carry, final=True)
                elif self._tentative is not None:
                    self._drop_tentative("nothing was asked")
                else:
                    self.collecting = False
                    self.collector = None
                    await self.send({"type": "state", "mode": "home", "phase": "idle", "generation_id": self.generation_id})
            else:
                self._judge_pause()
            return

        if detected is None and not self.collecting:
            self._hear_bare_command(pcm)

        if detected is not None:
            self._ring_ear = self._ring_clip = None
            audio = self.runtime.audio
            if audio.wake_needs_verify(float(detected.get("score") or 0.0)):
                self._verifying = True
                self._verify_started = False
                self._verify_score = float(detected.get("score") or 0.0)
                self._verify_pre = bytes(detected.get("pre_roll") or b"")
                self._verify_buf = bytearray()
                await self._early_duck(True)
            else:
                await self._begin_capture(
                    mode="wake",
                    score=float(detected.get("score") or 0.0),
                )

    def _judge_pause(self) -> None:
        """Ask Smart Turn, off the event loop, whether the current pause is the end of the request."""
        collector, model = self.collector, MODELS.turn()
        if collector is None or model is None or not self._audio_cfg().get("adaptive_endpointing", True):
            return
        if self._turn_judge is not None and not self._turn_judge.done():
            return
        pause = collector.pause_to_judge()
        if pause is None:
            return
        audio, ticket = pause
        samples = np.frombuffer(self._carry + audio, dtype=np.int16).astype(np.float32) / 32768.0

        async def judge_it() -> None:
            try:
                collector.judged(ticket, await asyncio.to_thread(model.finished, samples))
            except Exception as exc:
                logger.warning("could not judge a pause, waiting the usual time: %r", exc)

        self._turn_judge = asyncio.create_task(judge_it())

    def _hear_bare_command(self, pcm: bytes) -> None:
        """While an alarm rings or Torva talks, "stop" needs no wake word.

        The server has no echo reference for the alarm (the display plays it itself), so over a song the words may be
        lost in it; over the chime, a pause or the dip the display makes for this they are heard.
        """
        if self.runtime.timers.ringing("alarm") is not None:
            wanted = "alarm"
        elif self._talking():
            wanted = "speech"
        else:
            self._ring_ear = self._ring_clip = None
            return
        if self._ring_ear is None or self._ring_ear_for != wanted:
            self._ring_ear_for = wanted
            limit, pause = (3000, 500) if wanted == "alarm" else (1800, 300)
            self._ring_ear = VadSlicer(min_speech_ms=200, max_speech_ms=limit, trailing_silence_ms=pause, vad=MODELS.vad())
        clips = self._ring_ear.process(pcm)
        self._ring_ear.pop_quiet_segments()  # training data for enrollment; here it would only pile up
        if clips:
            self._ring_clip = clips[-1]
        if self._ring_clip is not None and (self._ring_task is None or self._ring_task.done()):
            clip, self._ring_clip = self._ring_clip, None
            self._ring_task = asyncio.create_task(self._answer_bare_command(clip))

    def _talking(self) -> bool:
        running = self.active_task is not None and not self.active_task.done()
        return self._playback_remaining() > 0 or (running and self._phase == "speaking")

    async def _answer_bare_command(self, clip: bytes) -> None:
        started = time.time()
        try:
            heard = await asyncio.wait_for(
                self.runtime.stt.transcribe(clip, wake=True), self.runtime.audio.wake_verify_timeout_s
            )
        except Exception as exc:
            logger.warning("could not listen for a bare stop: %s", exc)
            return
        if self._verifying or self.collecting:  # a wake that fired meanwhile answers for itself
            return
        if await self._answer_ringing_alarm(heard, 0.0, started):
            return
        if self._talking() and wants_quiet(heard, " ".join(self._spoken)):
            LOG.wake(True, heard, 0.0, (time.time() - started) * 1000, "told to stop talking")
            await self.cancel_inflight(next_phase="idle")

    def _drop_tentative(self, outcome: str) -> None:
        """Forget a doubtful wake without a trace on the screen; the log and the clip keep it for review."""
        held, self._tentative = self._tentative, None
        self.collecting = False
        self.collector = None
        self.capture_mode = None
        self._carry = b""
        if held is None:
            return
        heard, score, why, clip = held
        LOG.wake(False, heard, score, 0.0, f"{why}, but {outcome}")
        logger.info("tentative wake dropped (%s, %s) heard=%r", why, outcome, heard)
        self._keep_unverified(clip)

    @staticmethod
    def _keep_unverified(clip: bytes) -> None:
        """Could be noise or a garbled real wake: keep the clip for review, not for training."""
        with contextlib.suppress(OSError):
            unverified = config_wakeword_dir() / "feedback" / "unverified"
            unverified.mkdir(parents=True, exist_ok=True)
            (unverified / f"unverified_{int(time.time() * 1000)}.wav").write_bytes(pcm16_to_wav(clip))

    async def _meant_for_torva(self, text: str) -> bool:
        """After a doubtful wake: is this a request? The model is asked only when the words leave it open."""
        verdict = judge(text)
        if verdict != "maybe":
            return verdict == "yes"
        try:
            answer, _tools = await asyncio.wait_for(
                self.runtime.llm.chat_once(
                    [{"role": "system", "content": JUDGE_PROMPT}, {"role": "user", "content": text[:300]}],
                    max_tokens=4,
                    use_tools=False,
                ),
                JUDGE_TIMEOUT_S,
            )
        except Exception as exc:
            logger.warning("could not judge a doubtful wake (%s); staying quiet", exc)
            return False
        return judged_for_assistant(answer)

    async def blame_last_wake(self) -> None:
        """"I wasn't talking to you": learn from the wake that was a mistake and be stricter for a while.

        The complaint often needs a wake of its own, so a clearly heard name that opened this very turn is not the
        one being complained about.
        """
        self._strict_until = time.time() + STRICT_AFTER_COMPLAINT_S
        wakes = list(self._recent_wakes)
        if wakes and wakes[-1][1] == "phrase heard" and self._turn_mode == "wake":
            wakes.pop()
        if wakes and time.time() - wakes[-1][0] <= COMPLAINT_BLAMES_S and wakes[-1][1] != "phrase heard":
            try:
                await asyncio.to_thread(save_wake_feedback, self.runtime.cfg, "false_positive", wakes[-1][2])
            except Exception as exc:
                logger.warning("Wake-word feedback save failed: %s", exc)

    def _verify_overdue(self, buf: bytearray) -> None:
        """Check a phone wake whose audio never reached the usual length, so it cannot block the next one."""
        if self._verifying and not self._verify_started and self._verify_buf is buf and not self.closing:
            self._verify_started = True
            self._verify_task = asyncio.create_task(self._verify_then_capture(self._verify_score))

    async def _verify_then_capture(self, score: float) -> None:
        """Second stage: only chime and listen if Whisper hears the wake phrase in the flagged clip."""
        audio = self.runtime.audio
        phrase = audio.wake_phrase
        started = time.time()
        held: tuple[str, float, str, bytes] | None = None
        accepted = False
        try:
            # Audio up to detection (the word so far) plus the post-roll collected since.
            clip = self._verify_pre + bytes(self._verify_buf)
            resume_from = len(self._verify_buf)
            try:
                heard = await asyncio.wait_for(self.runtime.stt.transcribe(clip, wake=True), audio.wake_verify_timeout_s)
            except Exception as exc:
                # STT trouble must not brick voice control: accept the acoustic wake and say so.
                logger.warning("wake verify unavailable (%r); accepting acoustic wake", exc)
                heard = None
            if heard is not None and await self._answer_ringing_alarm(heard, score, started):
                return
            if heard is not None:
                since_reject = (time.time() - self._last_wake_reject_at) if self._last_wake_reject_at else None
                ok, why = decide_wake(
                    heard, phrase, score, seconds_since_reject=since_reject, lenient=audio.wake_verify_lenient
                )
                if ok and self._talking() and is_own_name(heard, " ".join(self._spoken), phrase):
                    ok, why = False, "Torva said its own name"
                tentative = ok and why in TENTATIVE_REASONS
                if tentative:
                    busy = self.active_task is not None and not self.active_task.done()
                    if self._strict_until > time.time():
                        ok, tentative, why = False, False, f"{why}, but asked to be strict"
                    elif busy or self._playback_remaining() > 0:
                        # Cutting off a reply, or taking Torva's own voice for a request, is worse than a repeat.
                        ok, tentative, why = False, False, f"{why}, but Torva was talking"
                if not tentative:  # a doubtful wake is logged once it is known whether anything was asked
                    LOG.wake(ok, heard, score, (time.time() - started) * 1000, why)
                logger.info(
                    "wake verify %s (%s) score=%.3f heard=%r rms=%.4f in %.0f ms",
                    "PASS" if ok else "REJECT", why, score, heard, compute_rms(clip), (time.time() - started) * 1000,
                )
                if ok:
                    self._last_wake_reject_at = 0.0
                    self._recent_wakes.append((time.time(), why, clip))
                    if tentative:
                        held = (heard, score, why, clip)
                else:
                    self._last_wake_reject_at = time.time()
                    if heard.strip() and not is_near_miss(heard, phrase):
                        # Clearly other speech: a hard negative for the next retrain.
                        with contextlib.suppress(Exception):
                            self.runtime.enroller.record_feedback("false_positive", pcm16_to_wav(clip))
                    else:
                        self._keep_unverified(clip)  # nothing intelligible, or close to the phrase
                    self.runner.reset_stream()
                    await self._early_duck(False)
                    return
            # Audio the user spoke while we were checking becomes the start of the command. A phone keeps everything
            # it sent: the command often starts before there is enough audio to check.
            if self._verify_phone:
                pre_roll = self._verify_pre + bytes(self._verify_buf)
            else:
                pre_roll = bytes(self._verify_buf[resume_from:])
            accepted = True
        finally:
            self._verifying = False
            phone, self._verify_phone = self._verify_phone, False
            if phone and not accepted and not self.closing:
                # The phone has been streaming and showing "Listening" since it heard the word: tell it to stop.
                await self.send({"type": "state", "mode": "home", "phase": "idle", "generation_id": self.generation_id})
        if not self.closing:
            await self._begin_capture(mode="wake", score=score, pre_roll=pre_roll, tentative=held)

    async def _begin_capture(
        self,
        mode: str = "wake",
        score: float = 0.0,
        pre_roll: bytes = b"",
        tentative: tuple[str, float, str, bytes] | None = None,
    ) -> None:
        self._tentative = tentative
        current = asyncio.current_task()
        running = self.active_task is not None and not self.active_task.done() and self.active_task is not current
        talking = self._playback_remaining() > 0
        self._phase_at_capture = "speaking" if running or talking else "idle"
        if mode != "followup":
            self._auto_follow_ups = 0
        # A finished reply can still be playing. The `wake` frame silences it; a tap needs an explicit cancel.
        if running or (talking and mode == "ptt"):
            await self.cancel_inflight(next_phase="listening", send_state=False)
        cfg = self._audio_cfg()
        self._early_ducked = False  # the state frames sent below take over ducking from here
        self.collecting = True
        self.capture_mode = mode
        self.capture_started = time.time()
        self._capture_t0 = self.capture_started
        self._carry = b""
        self._extensions = 0
        self._resumes = 0
        start_wait = float(cfg.get("start_timeout_seconds", 10.0))
        if mode == "followup":
            start_wait = min(start_wait, FOLLOW_UP_LISTEN_S)
        if tentative is not None:
            start_wait = min(start_wait, TENTATIVE_WAIT_S)
        self.capture_timeout = start_wait
        self.collector = UtteranceCollector(
            pre_roll=pre_roll,
            silence_ms=int(cfg.get("silence_ms", 900)),
            max_seconds=float(cfg.get("max_utterance_seconds", 12.0)),
            min_speech_ms=250,
            start_wait_seconds=start_wait,
        )
        if tentative is not None:
            self.wake_candidate = tentative[3]
            await self._early_duck(False)
            return
        if mode == "wake":
            self.wake_candidate = self.runner.ring.snapshot(2.0)
            chime_b64 = _base64_audio(self.runtime.audio.chime("wake"))
            await self.send(
                {
                    "type": "wake",
                    "score": round(score, 4),
                    "phrase": self.runtime.audio.wake_phrase,
                    "audio_b64": chime_b64,
                    "generation_id": self.generation_id,
                }
            )
        await self.send(
            {
                "type": "state",
                "mode": "awake",
                "phase": "listening",
                "generation_id": self.generation_id,
            }
        )

    def _audio_cfg(self) -> dict[str, Any]:
        return self.runtime.cfg.get("audio") or {}

    async def _rearm_capture(self, mode: str, wait_s: float) -> None:
        """Keep listening: the user has not started yet, or trailed off mid-clause."""
        cfg = self._audio_cfg()
        self.collecting = True
        self.capture_mode = mode
        self.capture_started = time.time()
        self.capture_timeout = wait_s
        self.collector = UtteranceCollector(
            silence_ms=int(cfg.get("silence_ms", 900)),
            max_seconds=float(cfg.get("max_utterance_seconds", 12.0)),
            min_speech_ms=250,
            start_wait_seconds=wait_s,
        )
        if self._tentative is None:
            await self.send({"type": "state", "mode": "awake", "phase": "listening", "generation_id": self.generation_id})

    async def _whose_voice(self, clip: bytes) -> str | None:
        """The household member talking in `clip`, if somebody taught us their voice and it is clearly them."""
        if not speakers.SPEAKERS.names:
            return None
        try:
            vec = await asyncio.to_thread(speakers.voice_print, clip)
        except Exception as exc:
            logger.warning("could not compare voices: %r", exc)
            return None
        return None if vec is None else speakers.SPEAKERS.who(vec)

    async def _maybe_learn_voice(self, text: str, gen_id: int, whisper_mode: bool) -> bool:
        """"Remember my voice, I'm Alex", the sentences after it, "who am I" and "forget my voice"."""
        answer = await self._voice_lesson(text)
        if answer is None:
            return False
        line, listen = answer
        self._record_history(text, line)
        await self._speak_single(line, gen_id, whisper_mode)
        if listen:
            await self._begin_follow_up_listen(gen_id, whisper_mode)
        return True

    async def _voice_lesson(self, text: str) -> tuple[str, bool] | None:
        """(what to say, whether to listen for more) for a turn about recognizing voices, else None."""
        lesson, self._lesson = self._lesson, None
        if lesson is not None and time.time() - lesson.asked_at > speakers.LESSON_S:
            lesson = None
        named = lesson is not None and lesson.name is not None
        if self._turn_mode == "":  # typed
            return None
        request = speakers.voice_request(text)
        if request is None:
            if lesson is None or self._turn_mode != "followup":
                return None  # a lesson ends when somebody asks for something else
            if speakers.GIVE_UP.match(text.lower()):
                return "Okay, I won't.", False
            if lesson.name is None:
                lesson.name = speakers.spoken_name(text, alone=True)
        else:
            kind, name = request
            if kind == "who":
                speaker = CURRENT_SPEAKER.get()
                if speaker:
                    return f"You sound like {speaker}.", False
                return "I don't recognize your voice. Say remember my voice, and I'll learn it.", False
            if kind == "forget":
                name = name or CURRENT_SPEAKER.get()
                if name is None:
                    return "I'm not sure whose voice that is. Say the name, like: forget Sam's voice.", False
                known = await asyncio.to_thread(speakers.SPEAKERS.forget, name)
                return (f"Okay, I forgot {name}'s voice." if known else f"I don't know a voice called {name}."), False
            if MODELS.speaker() is None:
                return "I can't learn voices right now. The voice model isn't loaded.", False
            lesson = speakers.Lesson(name, [])
        lesson.tries += 1
        vec = await asyncio.to_thread(speakers.voice_print, self._last_clip)
        if vec is not None and all(float(vec @ p) >= speakers.SAME_SITTING for p in lesson.prints):
            lesson.prints.append(vec)
        lesson.asked_at = time.time()
        if lesson.name is None and lesson.tries < speakers.MAX_TRIES:
            self._lesson = lesson
            return "Sure. What's your name?", True
        if lesson.name is not None and len(lesson.prints) >= speakers.SAMPLES:
            await asyncio.to_thread(speakers.SPEAKERS.learn, lesson.name, lesson.prints)
            return f"Thanks, {lesson.name}. I'll know your voice from now on.", False
        if lesson.tries >= speakers.MAX_TRIES:
            return "I couldn't hear you well enough to learn your voice. Try again somewhere quieter.", False
        self._lesson = lesson
        prompt = VOICE_PROMPTS[lesson.tries % len(VOICE_PROMPTS)]
        return (prompt if named else f"Nice to meet you, {lesson.name}. {prompt}"), True

    async def _finish_capture(self, clip: bytes, final: bool = False) -> None:
        mode = self.capture_mode or "wake"
        self.collecting = False
        self.collector = None
        self.capture_mode = None
        if self._carry and not final:
            # Continuation of a clip that trailed off: join with a short gap so Whisper sees one sentence.
            clip = self._carry + b"\x00" * (16000 * 2 * 12 // 100) + clip
            self._carry = b""
        if len(clip) < 16000 * 2 * 0.2:  # < 0.2 s
            if self._tentative is not None:
                self._drop_tentative("nothing was asked")
                return
            await self.send({"type": "state", "mode": "home", "phase": "idle", "generation_id": self.generation_id})
            return
        whisper_info = self.runtime.audio.detect_whisper(
            clip, device_id=self.device_id, playback_active=self.runtime.audio.playback_active(self.device_id)
        )
        whisper_mode = bool(whisper_info.get("is_whisper"))
        if self._tentative is None:
            await self.send(
                {
                    "type": "state",
                    "mode": "awake",
                    "phase": "thinking",
                    "generation_id": self.generation_id,
                    "whisper": whisper_mode,
                }
            )
        stt_started = time.time()
        try:
            transcript, speaker = await asyncio.gather(self.runtime.stt.transcribe(clip), self._whose_voice(clip))
        except Exception as exc:
            if self._tentative is not None:
                self._drop_tentative(f"speech recognition failed ({exc})")
                return
            logger.warning("speech recognition failed for %s: %r", self.device_id, exc)
            # Said out loud: nobody across the room sees a message on the screen.
            await self.runtime.say(STT_FAILED_LINE, self.device_id)
            await self.send({"type": "state", "mode": "home", "phase": "idle", "generation_id": self.generation_id})
            return

        phrase = self.runtime.audio.wake_phrase
        text, had_phrase = _strip_wake_phrase(transcript, phrase)
        if mode == "ptt" and had_phrase and self.ptt_pre_ring:
            # User said the wake phrase but the local detector missed it -> false negative.
            with contextlib.suppress(Exception):
                self.runtime.enroller.record_feedback("false_negative", pcm16_to_wav(self.ptt_pre_ring))
        cfg = self._audio_cfg()
        # With a device that reports the end of its speech the microphone opens after it, and an answer that repeats the
        # question ("Add milk to the list") is just that.
        overlaps = mode == "followup" and not had_phrase and not self.aec.reports_playback(self.device_id)
        if overlaps and is_own_voice(text, " ".join(self._spoken)):
            logger.info("heard Torva's own voice, still listening: %r", text)
            remaining = FOLLOW_UP_LISTEN_S - (time.time() - self._capture_t0)
            if not final and remaining > 1.0:
                await self._rearm_capture(mode, remaining)
            else:
                await self.send({"type": "state", "mode": "home", "phase": "idle", "generation_id": self.generation_id})
            return
        if self._tentative is not None and had_phrase:
            # The name after all: from here on this is an ordinary wake.
            heard, score, why, _clip = self._tentative
            self._tentative = None
            LOG.wake(True, heard, score, 0.0, f"{why}, then the name")
            if not text.strip():
                await self._begin_capture(mode="wake", score=score)
                return
        if mode == "followup" and had_phrase and not text.strip():
            # Just "Torva" while the mic was already open: a fresh wake, so keep listening for the request.
            await self._begin_capture(mode="wake")
            return
        if mode == "wake" and text.strip(" .,!?").lower() in _WAKE_LEFTOVERS:
            # A speech fragment with no words (wake-word tail, breath, cough): the user may simply not have
            # started yet, so keep listening until the start window closes instead of dropping the turn.
            remaining = float(cfg.get("start_timeout_seconds", 10.0)) - (time.time() - self._capture_t0)
            if not final and self._resumes < 3 and remaining > 1.0:
                self._resumes += 1
                await self._rearm_capture(mode, min(remaining, TENTATIVE_WAIT_S) if self._tentative is not None else remaining)
                return
            if self._tentative is not None:
                self._drop_tentative("nothing was asked")
                return
            # Only an unverified wake can be blamed on the detector; a Whisper-verified wake was real.
            if not self.runtime.audio.wake_verify_enabled:
                with contextlib.suppress(Exception):
                    self.runtime.enroller.record_feedback("false_positive", pcm16_to_wav(self.wake_candidate))
            await self.send({"type": "state", "mode": "home", "phase": "idle", "generation_id": self.generation_id})
            return
        if (
            mode in ("wake", "followup")
            and not final
            and cfg.get("adaptive_endpointing", True)
            and self._extensions < 2
            and looks_unfinished(text)
        ):
            # Trailed off ("turn on the ..."): hold the audio and wait a little longer for the rest.
            self._extensions += 1
            self._carry = clip
            await self._rearm_capture(mode, float(cfg.get("extend_wait_seconds", 2.5)))
            return
        if self._tentative is not None:
            held = self._tentative
            meant = await self._meant_for_torva(text)
            if self._tentative is not held:
                return  # a tap or a clear wake took over while the model was deciding
            if not meant:
                self._drop_tentative(f"\u201c{text[:80]}\u201d was not a request")
                return
            self._tentative = None
            LOG.wake(True, held[0], held[1], 0.0, f"{held[2]}, then a request")
            await self.send({"type": "state", "mode": "awake", "phase": "thinking", "generation_id": self.generation_id})
        await self.send(
            {
                "type": "transcript",
                "text": text,
                "raw_text": transcript,
                "generation_id": self.generation_id,
                "whisper": whisper_mode,
                "whisper_confidence": whisper_info.get("confidence", 0.0),
            }
        )
        if text.strip():
            self._next_turn_meta = {
                "source": "voice",
                "raw": transcript,
                "stt_ms": (time.time() - stt_started) * 1000,
                "audio": await self.runtime.save_utterance(clip),
                "speaker": speaker,
            }
            self._last_clip = clip
            self._turn_mode = mode
            self.start_turn(text, whisper_mode=whisper_mode)
        else:
            await self.send({"type": "state", "mode": "home", "phase": "idle", "generation_id": self.generation_id})

    async def handle_json(self, data: dict[str, Any]) -> None:
        evt = data.get("type")
        if evt == "hello":
            if data.get("device_id"):
                if self.runtime.voice_sessions.get(self.device_id) is self:
                    del self.runtime.voice_sessions[self.device_id]
                self.device_id = str(data["device_id"])
                self.runtime.voice_sessions[self.device_id] = self  # touch controls find the speaker by this name
                self.runner = self.runtime.audio.get_runner(self.device_id)
            self.mode = "car" if str(data.get("mode") or "home") == "car" else "home"
            self.caps = [str(c) for c in (data.get("caps") or [])][:32]
            PERSONA.set_mode(self.device_id, self.mode)
            await self.send({"type": "hello_ack", "device_id": self.device_id, "server_time": time.time()})
            return
        if evt == "location":
            try:
                lat, lon = float(data["lat"]), float(data["lon"])
            except (KeyError, TypeError, ValueError):
                return
            if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
                self.location = (lat, lon, str(data.get("label") or "here")[:60])
            return
        if evt == "wake_local":
            # A phone detected the wake word itself. With enough pre-roll to hold the word, it is checked like a
            # display's; an older app sends too little for that and is taken at its word.
            if self.collecting or self._verifying:
                return
            pre = b""
            b64 = data.get("pre_roll_b64")
            if isinstance(b64, str) and b64:
                with contextlib.suppress(Exception):
                    pre = base64.b64decode(b64)
            score = float(data.get("score") or 0.0)
            if len(pre) >= PHONE_VERIFY_MIN_BYTES and self.runtime.audio.wake_needs_verify(score):
                self._verifying = self._verify_phone = True
                self._verify_started = False
                self._verify_score = score
                self._verify_pre = pre
                self._verify_buf = bytearray()
                asyncio.get_running_loop().call_later(PHONE_VERIFY_DEADLINE_S, self._verify_overdue, self._verify_buf)
                return
            await self._begin_capture(mode="wake", score=score, pre_roll=pre)
            return
        if evt == "ping":
            await self.send({"type": "pong", "server_time": time.time()})
            return
        if evt == "cancel":
            self.collecting = False
            self.collector = None
            self._tentative = None
            await self.cancel_inflight(next_phase="idle")
            return
        if evt == "mute":  # the Mute button on the device itself
            await self._set_mic_muted(bool(data.get("value")))
            return
        if evt == "talk":
            # One button on the display: start listening, or finish the sentence when already listening.
            if self.device_id in self.runtime.muted_devices:
                return
            if self.collecting and self.collector is not None and self._tentative is None:
                await self._finish_capture(self.collector.finish())
                return
            self.ptt_pre_ring = self.runner.ring.snapshot(1.5)
            await self._begin_capture(mode="ptt")
            return
        if evt == "ptt_start":
            self.ptt_pre_ring = self.runner.ring.snapshot(1.5)
            await self._begin_capture(mode="ptt")
            return
        if evt == "ptt_end":
            if self.collecting and self.collector is not None:
                clip = self.collector.finish()
                await self._finish_capture(clip)
            return
        if evt == "audio_chunk":
            b64 = data.get("pcm_b64") or data.get("audio_b64")
            if isinstance(b64, str) and b64:
                try:
                    pcm = base64.b64decode(b64)
                except Exception:
                    return
                if pcm[:4] == b"RIFF":
                    pcm, _ = wav_to_pcm16(pcm)
                await self.on_pcm(pcm)
            return
        if evt == "text_query":
            text = str(data.get("text") or "").strip()
            if self.active_task and not self.active_task.done():
                await self.cancel_inflight(next_phase="thinking")
            await self.send({"type": "transcript", "text": text, "generation_id": self.generation_id})
            if text:
                self.start_turn(text)
            return
        if evt == "cancel_timer":
            tid = str(data.get("id") or "")
            if tid:
                await self.runtime.timers.cancel_by_id(tid)
            return
        if evt == "local_timer_fired":
            timer = data.get("timer") or {}
            label = str(timer.get("label") or "Timer")
            speech = f"Your {label} {timer.get('kind', 'timer')} is done."
            await self.runtime.hub.broadcast(
                {"type": "timer_fired", "timer": timer, "speech": speech, "source": "device"},
                kinds=("ui", "device"),
            )
            return
        if evt == "wakeword_feedback":
            await self.handle_wakeword_feedback(data)
            return
        if evt == "feedback":
            kind = str(data.get("kind") or "false_positive")
            b64 = str(data.get("audio_b64") or data.get("pcm_b64") or "")
            if b64:
                try:
                    audio = base64.b64decode(b64)
                    if audio[:4] != b"RIFF":
                        audio = pcm16_to_wav(audio)
                    path = self.runtime.enroller.record_feedback(kind, audio)
                    await self.send({"type": "feedback_saved", "kind": kind, "path": str(path)})
                except Exception as exc:
                    await self.send({"type": "error", "message": f"Feedback failed: {exc}"})
            return
        if evt == "set_wake_enabled":
            self.runner.set_enabled(bool(data.get("enabled", True)))
            return
        if evt in {"playback_start", "playback_done"}:
            self.aec.on_playback(self.device_id, data)
            return
        if evt == "device_status":
            DEVICES.report(self.device_id, data.get("info"))
            return
        if evt == "link_ping":
            LINKS.ping(self.device_id)
            # How long this socket was busy with something else: that part of the wait is not the network's fault.
            await self.send({"type": "link_pong", "id": data.get("id"), "busy_s": round(self.link_busy_s, 3)})
            self.link_busy_s = 0.0
            return
        if evt == "link_log":
            seen = LINKS.merge(self.device_id, data.get("now"), data.get("events"))
            await self.send({"type": "link_ack", "id": seen})
            return
        if evt == "device_problem":
            await self.runtime.on_device_problem(self.device_id, data)
            return
        await self.send({"type": "error", "message": f"Unknown device event type: {evt}"})


class EnrollmentSocketSession:
    """WebSocket bridge for walk-around enrollment streaming audio."""

    def __init__(self, handle: SocketHandle, runtime: "ServerRuntime") -> None:
        self.handle = handle
        self.runtime = runtime
        self.session_id: str | None = None

    async def send(self, payload: dict[str, Any]) -> None:
        await self.handle.send(payload)

    async def handle_json(self, data: dict[str, Any]) -> None:
        evt = data.get("type")
        if evt == "start":
            session = self.runtime.enroller.start(
                phrase_hint=str(data.get("phrase") or ""),
                target_samples=data.get("samples"),
            )
            self.session_id = session.id
            await self.send({"type": "enrollment_progress", **session.metadata()})
            return
        if evt == "skip_noise" and self.session_id:
            self.runtime.enroller.skip_noise(self.session_id)
            return
        if evt == "finish":
            meta = await self.runtime.enroller.finalize(self.session_id)
            await self.send({"type": "enrollment_finalized", **meta})
            return
        if evt == "cancel" and self.session_id:
            session = self.runtime.enroller.sessions.get(self.session_id)
            if session is not None:
                session.state = "error"
                session.error = "Enrollment cancelled"
                self.runtime.enroller.emit_progress(session)
            return
        if evt == "ping":
            await self.send({"type": "pong"})
            return
        await self.send({"type": "error", "message": f"Unknown enrollment event: {evt}"})

    async def on_pcm(self, pcm: bytes) -> None:
        if self.session_id:
            with contextlib.suppress(KeyError):
                self.runtime.enroller.feed(self.session_id, pcm)


class ServerRuntime:
    """Shared server singletons wired to FastAPI lifespan."""

    def _wrap_registry_for_log(self) -> None:
        """Record each tool call (args, result summary, time) against the turn that made it."""
        original = self.registry.execute

        async def logged(name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
            turn = CURRENT_TURN.get()
            started = time.time()
            try:
                result = await original(name, args)
            except Exception as exc:
                if turn is not None:
                    turn.tool(name, args, (time.time() - started) * 1000, False, str(exc))
                raise
            if turn is not None:
                telemetry = result.get("telemetry") if isinstance(result, dict) else None
                errored = isinstance(telemetry, dict) and telemetry.get("subtitle") in {"Tool Error", "Execution Error"}
                summary = str(result.get("summary") or "") if isinstance(result, dict) else str(result)
                turn.tool(name, args, (time.time() - started) * 1000, not (errored or tool_result_failed(name, result)), summary)
            action = result.get("device_action") if isinstance(result, dict) else None
            if isinstance(action, dict):
                # Only the display that asked receives it (the default target is the current turn's origin).
                await self.hub.broadcast({"type": "device_action", "action": action}, kinds=("device",))
            return result

        self.registry.execute = logged  # type: ignore[method-assign]

    @property
    def ui_hash(self) -> str:
        """Current UI hash; follows the files on disk so a UI deploy reaches displays without a restart."""
        return self._ui_hash_cache.get()

    async def ui_watch_step(self) -> bool:
        """One poll of the UI files. A changed hash is pushed to displays once it has held for two polls.

        The wait lets a deploy that is still being extracted finish, so displays reload once, onto a complete build.
        """
        current = self.ui_hash
        if current == self._ui_announced:
            self._ui_pending = None
            return False
        if self._ui_pending != current:
            self._ui_pending = current
            return False
        self._ui_announced, self._ui_pending = current, None
        await self.hub.broadcast({"type": "ui_hash", "ui_hash": current}, kinds=("ui",))
        return True

    def utterance_dir(self) -> Path:
        return config_data_dir(self.cfg) / "utterances"

    async def save_utterance(self, clip: bytes) -> str | None:
        """Keep what was said for a while so the report can play it back (off unless logging.keep_audio: true)."""
        if not bool(((self.cfg.get("logging") or {}).get("keep_audio", False))) or LOG.path is None:
            return None
        name = f"u_{int(time.time() * 1000)}.wav"

        def write() -> None:
            folder = self.utterance_dir()
            folder.mkdir(parents=True, exist_ok=True)
            (folder / name).write_bytes(pcm16_to_wav(clip))
            files = sorted(folder.glob("u_*.wav"))
            for old in files[: max(0, len(files) - UTTERANCE_MAX_FILES)]:
                old.unlink(missing_ok=True)

        try:
            await asyncio.to_thread(write)
        except OSError as exc:
            logger.warning("could not keep utterance audio: %s", exc)
            return None
        return name

    async def maintenance_loop(self, every_s: float = 24 * 3600.0, keep_days: float = 30.0) -> None:
        """Daily housekeeping: drop interaction-log archives older than `keep_days`."""
        audio_days = float(((self.cfg.get("logging") or {}).get("audio_days", 14)))
        while True:
            try:
                removed = await asyncio.to_thread(LOG.prune_old, keep_days)
                if removed:
                    logger.info("pruned %s old interaction log file(s)", len(removed))
                aged = await asyncio.to_thread(prune_dir, self.utterance_dir(), audio_days, ("u_*.wav",))
                if aged:
                    logger.info("pruned %s old utterance recording(s)", len(aged))
            except Exception:
                logger.exception("log pruning failed; will retry tomorrow")
            await asyncio.sleep(every_s)

    async def mic_watch_loop(self, interval: float = 10.0) -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                await self.mic_watch_step()
            except Exception:
                logger.exception("microphone watcher failed; will retry")

    async def mic_watch_step(self) -> None:
        """Notice a device that is connected but deaf, show it on its own screen and ask its app to start over."""
        for device_id in [d for d in self.mic_problems if d not in self.voice_sessions]:
            del self.mic_problems[device_id]
        for device_id, session in list(self.voice_sessions.items()):
            problem = session.mic_problem()
            if problem != self.mic_problems.get(device_id):
                if problem:
                    self.mic_problems[device_id] = problem
                    logger.warning("microphone of %s is not working: %s", device_id, problem)
                else:
                    del self.mic_problems[device_id]
                    logger.info("microphone of %s works again", device_id)
                await self.hub.broadcast({"type": "mic_health", "problem": problem}, kinds=("ui",), device_id=device_id)
            if problem:
                await session.ask_mic_restart()

    def note_connect(self, device_id: str) -> None:
        """Remember a device's connection: one that keeps coming back is on a poor Wi-Fi link, and misses requests."""
        now = time.time()
        times = self._connects.setdefault(device_id, deque(maxlen=200))
        times.append(now)
        self._first_connect.setdefault(device_id, now)
        recent = sum(now - t <= LINK_WINDOW_S for t in times)
        if recent and recent % LINK_DROPS_WARN == 0:
            logger.warning("%s connected %d times in %d minutes: its Wi-Fi link is dropping", device_id, recent, LINK_WINDOW_S // 60)

    def connects_last_hour(self) -> dict[str, int]:
        now = time.time()
        return {d: n for d, times in self._connects.items() if (n := sum(now - t <= 3600 for t in times))}

    def drops_last_hour(self, device_id: str) -> int:
        """How often it came back in the last hour. Its first connection since the server started is not a drop."""
        first_counts = time.time() - self._first_connect.get(device_id, 0.0) <= 3600
        return max(0, self.connects_last_hour().get(device_id, 0) - int(first_counts))

    async def ui_watch_loop(self, interval: float = 5.0) -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                await self.ui_watch_step()
            except Exception:
                logger.exception("ui hash watcher failed; will retry")

    def __init__(self, settings: Settings | None = None, preload_stt: bool = True) -> None:
        self.cfg = load_runtime_config()
        self.settings = settings or self._build_settings(self.cfg)
        self.preload_stt = preload_stt
        self.hub = ConnectionHub()
        # The display's WebView is a "ui" socket; it is the thing that actually plays media.
        # PLAYER and UI_BUS frames follow the turn that caused them (CURRENT_DEVICE); outside a turn they go to all.
        PLAYER.attach(lambda frame: self.hub.broadcast(frame, kinds=("ui",)))
        UI_BUS.attach(lambda frame: self.hub.broadcast(frame, kinds=("ui",)))
        # Theme is remembered across restarts (in memory under pytest, like the timers DB).
        theme_path = None if "pytest" in sys.modules else config_data_dir(self.cfg) / "ui_theme.json"
        # The palette is persisted and shared: every display follows it, whoever asked.
        THEME.attach(lambda frame: self.hub.broadcast(frame, kinds=("ui",), device_id=ALL_DEVICES), theme_path)
        # Choice and edits live in the data dir; under pytest nothing is read from or written to the real one.
        _persona_live = "pytest" not in sys.modules
        PERSONA.attach(
            config_data_dir(self.cfg) / "persona.json" if _persona_live else None,
            config_data_dir(self.cfg) if _persona_live else None,
        )
        live = "pytest" not in sys.modules
        self.device_tokens = DeviceTokens(config_data_dir(self.cfg) / "device_tokens.json" if live else None)
        set_trusted_peers((self.cfg.get("auth") or {}).get("trusted_peers"))
        self.pairing = PairingCodes()
        self.admin_pin = AdminPin()
        # Probes only run on a live server; tests and the dev console must not reach out to the home network.
        self.deps = DependencyMonitor(
            (lambda: targets_from(self.settings, self.cfg)) if live and not DEV_MODE else list
        )
        routines_path = config_data_dir(self.cfg) / "routines.db" if live else None
        self.routines = RoutineStore(routines_path)
        self._weather_cache: tuple[float, dict[str, Any] | None] = (0.0, None)
        self._retrain_task: asyncio.Task[None] | None = None
        self.wake_lab = WakeLab()
        self.last_retrain: dict[str, Any] = {}
        self._ui_hash_cache = UiHashCache()
        self._ui_announced = self._ui_hash_cache.get()
        self._ui_pending: str | None = None
        # Displays whose software mute is on. In memory on purpose: a restart unmutes, and the display re-sends its
        # own (persisted) mute choice when it reconnects.
        self.muted_devices: set[str] = set()
        self.mic_problems: dict[str, str] = {}  # device id -> why its microphone is not being heard
        self._connects: dict[str, deque[float]] = {}  # device id -> when it connected, for the last hour
        self._first_connect: dict[str, float] = {}
        self.voice_sessions: dict[str, "DeviceSession"] = {}  # device id -> the session owning its mic and speaker

        # Persistent timers (in-memory under pytest or when disabled).
        db_path: Path | None = None
        if "pytest" not in sys.modules and os.environ.get("TORVA_NO_PERSIST") != "1":
            db_path = config_data_dir(self.cfg) / "timers.db"
        self.timers = TimerManager(
            on_fire=self._on_timer_fire,
            on_change=self._on_timers_change,
            db_path=db_path,
        )
        self.timers.on_dismiss = self._on_timer_dismiss
        timers_tool.register_manager(self.timers)
        self.later = TimerManager(on_fire=self._on_later_due, db_path=db_path.with_name("later.db") if db_path else None)
        LATER.attach(self.later)
        DEVICES.attach(
            lambda frame, device_id: self.hub.broadcast(frame, kinds=("device",), device_id=device_id),
            lambda: list(self.voice_sessions),
            self.drops_last_hour,
            self.timers,
        )

        self.registry = ToolRegistry(self.settings)
        # Every request, tool call and reply is recorded (data/interactions.jsonl); not under pytest.
        if "pytest" not in sys.modules:
            LOG.path = config_data_dir(self.cfg) / "interactions.jsonl"
        self._wrap_registry_for_log()
        self.llm = LLMBrain(self.settings, self.registry)
        self.audio = AudioPipeline(self.settings)
        self.stt = self.audio.stt
        self.tts = self.audio.tts
        self.trainer = WakeWordTrainer(on_model_ready=self._on_model_ready, tts=self.audio.tts)
        self.enroller = EnrollmentManager(
            stt=self.audio.stt,
            trainer=self.trainer,
            notify=self._broadcast_enrollment,
        )
        self.orchestrator = ToolOrchestrator(self.settings, self.registry, self.llm)
        self.agent_jobs = AgentJobManager(self.settings, self.registry, self.llm, self.timers)
        self.self_improver = self_improve.configure(self.registry, self.llm)
        self.routine_runner = RoutineRunner(
            self.routines,
            lambda name, args: self.registry.execute(name, args),
            self.say,
            str((self.cfg.get("location") or {}).get("timezone") or ""),
        )
        ROUTINES.attach(self.routines, self.routine_runner, self.registry.names)
        from server.tools.home_assistant import HomeAssistantAlertBridge

        self.ha_bridge = HomeAssistantAlertBridge(self.settings)
        self._ha_tasks: list[asyncio.Task[None]] = []
        self._warm_task: asyncio.Task[Any] | None = None
        self._llm_warm_task: asyncio.Task[None] | None = None
        self._speech_models_task: asyncio.Task[None] | None = None

    @staticmethod
    def _build_settings(cfg: dict[str, Any]) -> Settings:
        """Merge config.yaml runtime settings with .env secrets."""
        base = get_settings()
        updates: dict[str, Any] = {}
        llm_cfg = cfg.get("llm", {})
        endpoints = llm_cfg.get("endpoints") or []
        if endpoints:
            first = endpoints[0]
            updates["llm_base_url"] = str(first.get("base_url") or base.llm_base_url)
            updates["llm_model"] = str(first.get("model") or base.llm_model)
            if len(endpoints) > 1:
                second = endpoints[1]
                updates["llm_fallback_url"] = str(second.get("base_url") or base.llm_fallback_url)
                updates["llm_fallback_model"] = str(second.get("model") or base.llm_fallback_model)
            updates["llm_endpoints_json"] = json.dumps(endpoints)
        if llm_cfg.get("api_key") and not base.llm_api_key:
            updates["llm_api_key"] = str(llm_cfg["api_key"])
        for key, field in (
            ("timeout_seconds", "llm_timeout_seconds"),
            ("max_tokens", "llm_max_tokens"),
            ("temperature", "llm_temperature"),
        ):
            if key in llm_cfg:
                updates[field] = llm_cfg[key]
        audio_cfg = cfg.get("audio", {})
        stt_cfg = audio_cfg.get("stt", {})
        tts_cfg = audio_cfg.get("tts", {})
        if stt_cfg:
            updates["whisper_model"] = stt_cfg.get("model", base.whisper_model)
            updates["whisper_device"] = stt_cfg.get("device", base.whisper_device)
            updates["whisper_compute_type"] = stt_cfg.get("compute_type", base.whisper_compute_type)
            updates["whisper_cpu_threads"] = int(stt_cfg.get("cpu_threads", base.whisper_cpu_threads))
        if tts_cfg:
            updates["kokoro_base_url"] = tts_cfg.get("kokoro_base_url", base.kokoro_base_url)
            updates["kokoro_voice"] = tts_cfg.get("kokoro_voice", base.kokoro_voice)
            updates["kokoro_speed"] = float(tts_cfg.get("kokoro_speed", base.kokoro_speed))
            updates["kokoro_onnx_model"] = str(tts_cfg.get("kokoro_onnx_model", base.kokoro_onnx_model) or "")
            updates["kokoro_onnx_voices"] = str(tts_cfg.get("kokoro_onnx_voices", base.kokoro_onnx_voices) or "")
            updates["wyoming_piper_host"] = tts_cfg.get("wyoming_piper_host", base.wyoming_piper_host)
            updates["wyoming_piper_port"] = int(tts_cfg.get("wyoming_piper_port", base.wyoming_piper_port))
            updates["wyoming_piper_voice"] = tts_cfg.get("wyoming_piper_voice", base.wyoming_piper_voice)
        tools_cfg = cfg.get("tools", {})
        home_cfg = tools_cfg.get("homelab", {})
        if home_cfg.get("ha_url"):
            updates["ha_url"] = home_cfg["ha_url"]
        if home_cfg.get("ha_token") and not base.ha_token:
            updates["ha_token"] = str(home_cfg["ha_token"])
        music_cfg = tools_cfg.get("music", {})
        if music_cfg.get("jellyfin_url"):
            updates["jellyfin_url"] = music_cfg["jellyfin_url"]
        if music_cfg.get("api_key") and not base.jellyfin_api_key:
            updates["jellyfin_api_key"] = str(music_cfg["api_key"])
        if tools_cfg.get("directions", {}).get("osrm_url"):
            updates["osrm_url"] = tools_cfg["directions"]["osrm_url"]
        if tools_cfg.get("directions", {}).get("nominatim_url"):
            updates["nominatim_url"] = tools_cfg["directions"]["nominatim_url"]
        display_cfg = cfg.get("display", {})
        if "idle_wallpaper_seconds" in display_cfg:
            updates["idle_wallpaper_seconds"] = int(display_cfg["idle_wallpaper_seconds"])
        if "wallpaper_rotate_seconds" in display_cfg:
            updates["wallpaper_rotate_seconds"] = int(display_cfg["wallpaper_rotate_seconds"])
        if cfg.get("data", {}).get("data_dir"):
            updates["data_dir"] = str(cfg["data"]["data_dir"])
        return base.model_copy(update=updates)

    # ------------------------------------------------------------- callbacks
    async def _on_timer_fire(self, entry: TimerEntry) -> None:
        speech = timer_speech(entry)
        if entry.kind == "reminder":
            try:
                from server.tools.lists import mark_reminder_complete_by_timer, run as lists_run

                await asyncio.to_thread(mark_reminder_complete_by_timer, entry.id)
                res = await lists_run({"action": "list"}, self.settings)
                if isinstance(res.get("card"), dict):
                    await self.hub.broadcast({"type": "card", "card": res["card"]}, kinds=("ui",))
            except Exception:
                logger.debug("Reminder completion update failed", exc_info=True)
        if entry.kind == "alarm" and PLAYER.active:
            try:
                await PLAYER.stop()  # the display plays the alarm itself; other music must not run over it
            except Exception:
                logger.warning("could not stop the player for an alarm", exc_info=True)
        await self.hub.broadcast(
            {"type": "timer_fired", "timer": entry.to_dict(), "speech": speech},
            kinds=("ui", "device"),
            device_id=ALL_DEVICES,
        )

    async def _on_later_due(self, entry: TimerEntry) -> None:
        """Run a command that was put off ("turn off the lights in ten minutes"). Silent unless it fails."""
        device = (entry.media or {}).get("device")
        token = CURRENT_DEVICE.set(device or ALL_DEVICES)
        try:
            routed = await try_route(entry.label, self.timers)
            if routed is None:
                raise RuntimeError("it no longer reads as a command")
            result: dict[str, Any] = {}
            if routed.tool_call:
                result = await self.registry.execute(str(routed.tool_call["name"]), dict(routed.tool_call.get("args") or {}))
            if routed.device_action:
                await self.hub.broadcast({"type": "device_action", "action": routed.device_action}, kinds=("device",))
            if result.get("needs_clarification") or tool_result_failed("home", result):
                raise RuntimeError(str(result.get("summary") or "it failed"))
        except Exception as exc:
            logger.warning("scheduled command %r failed: %r", entry.label, exc)
            if is_music(entry.label):
                return  # "stop the music" with nothing playing is no reason to speak up at midnight
            await self.say(f"I was supposed to {entry.label}, but it didn't work.", device)
        finally:
            CURRENT_DEVICE.reset(token)

    async def _on_timer_dismiss(self, entry: TimerEntry) -> None:
        """Every display rings, so every display is told to stop."""
        # "cancelled" also ends every ordinary turn, so the app only silences an alarm on "alarm_stop".
        stop = ["cancelled", "alarm_stop"] if entry.kind == "alarm" else ["cancelled"]
        for kind in stop:
            await self.hub.broadcast({"type": kind}, kinds=("device",), device_id=ALL_DEVICES)
        await self.hub.broadcast({"type": "timer_dismissed", "id": entry.id}, kinds=("ui",), device_id=ALL_DEVICES)

    async def on_device_problem(self, device_id: str, data: dict[str, Any]) -> None:
        """A display could not do what it was told: whoever asked is still in the room, so say so."""
        action, problem = str(data.get("action") or "")[:40], str(data.get("problem") or "")[:120]
        logger.warning("%s could not %s: %s", device_id, action, problem)
        what = {"reboot": "restart the device", "update_app": "update the app", "kiosk_unlock": "open the settings"}.get(action)
        if what:
            await self.say(f"I couldn't {what}: {problem or 'something went wrong'}.", device_id)

    async def say(self, text: str, device_id: Any = None) -> None:
        """Speak a sentence outside a turn (routine steps). `device_id` None means the whole house."""
        clean = sanitize_spoken_text(text)
        if not clean:
            return
        persona = PERSONA.for_device(device_id)
        try:
            res = await self.audio.synthesize(clean, voice=persona.voice, speed=persona.speed)
        except Exception:
            res = None
        target = ALL_DEVICES if device_id is None else device_id
        await self.hub.broadcast(
            {
                "type": "tts_chunk",
                "seq": 1,
                "text": clean,
                "audio_b64": _base64_audio(res.wav_bytes if res else None),
                "mime": "audio/wav",
                "backend": res.backend if res else "text-only",
                "volume_scale": float(getattr(res, "volume_scale", 1.0)),
            },
            kinds=("device", "ui"),
            device_id=target,
        )
        await self.hub.broadcast({"type": "tts_done", "text": clean}, kinds=("device", "ui"), device_id=target)

    async def _on_timers_change(self, active: list[dict[str, Any]]) -> None:
        # Alarms are house-wide: the Echo must get one set from a phone, to download its song and ring offline.
        await self.hub.broadcast({"type": "timers", "timers": active}, kinds=("ui",), device_id=ALL_DEVICES)
        await self.hub.broadcast({"type": "timers", "timers": ringable(active)}, kinds=("device",), device_id=ALL_DEVICES)

    async def _on_ha_alert(self, payload: dict[str, Any]) -> None:
        await self.hub.broadcast(payload, kinds=("ui", "device"))

    async def _ha_registry_loop(self) -> None:
        from server.tools.home_assistant import sync_registry

        while True:
            try:
                await sync_registry(self.settings, force=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("Home Assistant registry sync loop failed", exc_info=True)
            await asyncio.sleep(60)

    async def _ha_events_loop(self) -> None:
        try:
            await self.ha_bridge.run(self._on_ha_alert)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Home Assistant alert listener stopped")

    async def vocab_refresh_loop(self) -> None:
        """Teach the speech recogniser the library's artist and album names (daily; a day-old disk cache avoids refetching)."""
        music_cfg = (self.cfg.get("tools") or {}).get("music") or {}
        base = str(self.settings.jellyfin_url or music_cfg.get("jellyfin_url") or "").rstrip("/")
        key = str(self.settings.jellyfin_api_key or music_cfg.get("api_key") or "")
        if not base or not key:
            return
        cache = config_data_dir(self.cfg) / "vocab_jellyfin.json"
        while True:
            try:
                info = await vocab_mod.refresh_from_jellyfin(base, jellyfin_headers(key), cache_path=cache)
                logger.info("speech vocabulary from Jellyfin: %s", info)
            except Exception as exc:
                logger.warning("speech vocabulary refresh failed: %s", exc)
            await asyncio.sleep(6 * 3600)

    def start_ha_background_tasks(self) -> None:
        if not getattr(self.settings, "ha_token", ""):
            return
        if not self._ha_tasks:
            self._ha_tasks = [
                asyncio.create_task(self._ha_registry_loop()),
                asyncio.create_task(self._ha_events_loop()),
            ]

    async def _broadcast_enrollment(self, payload: dict[str, Any]) -> None:
        await self.hub.broadcast(payload, kinds=("ui", "enroll"))

    async def _on_model_ready(self, model_path: str, phrase: str, state: dict[str, Any]) -> None:
        """Hot-swap the active openWakeWord ONNX model on all streaming device runners."""
        threshold = float(state.get("threshold") or 0.5)
        self.audio.configure_wakeword(model_path, phrase, threshold)
        self.cfg = load_runtime_config()
        await self.hub.broadcast(
            {"type": "wakeword_status", **self.wakeword_status()},
            kinds=("ui", "device", "enroll"),
        )

    def wakeword_status(self) -> dict[str, Any]:
        state = read_wake_state()
        return {
            **self.audio.wake_status(),
            "slug": state.get("slug"),
            "trained_at": state.get("trained_at"),
            "threshold": state.get("threshold", self.audio.wake_threshold),
            "enrollment": self.enroller.status(),
            "training": self.enroller.status().get("training") or {},
            "retraining": bool(self._retrain_task and not self._retrain_task.done()),
            "runners": self.audio.runner_status(),
        }

    def start_weekly_retrain(self) -> bool:
        if self._retrain_task and not self._retrain_task.done():
            return False
        self._retrain_task = asyncio.create_task(self._weekly_retrain_task())
        return True

    async def _weekly_retrain_task(self) -> None:
        try:
            await self.hub.broadcast({"type": "training_progress", "state": "starting", "mode": "weekly"}, kinds=("ui", "enroll"))

            def progress(info: dict[str, Any]) -> None:
                loop = asyncio.get_running_loop()
                loop.create_task(self.hub.broadcast({"type": "training_progress", **info}, kinds=("ui", "enroll")))

            result = await self.trainer.retrain_weekly(progress_cb=progress)
            # A candidate that failed the holdout gate was NOT activated; say so instead of claiming a hot-swap.
            final_state = "rejected" if result.get("state") == "rejected" else "done"
            self.last_retrain = {"state": final_state, "at": time.time(), "result": result}
            await self.hub.broadcast(
                {"type": "training_progress", "state": final_state, "result": result},
                kinds=("ui", "enroll"),
            )
            await self.hub.broadcast({"type": "wakeword_status", **self.wakeword_status()}, kinds=("ui", "device", "enroll"))
        except Exception as exc:
            logger.exception("Weekly wake-word retrain failed")
            self.last_retrain = {"state": "error", "at": time.time(), "error": str(exc)}
            await self.hub.broadcast(
                {"type": "training_progress", "state": "error", "error": str(exc)},
                kinds=("ui", "enroll"),
            )

    async def get_weather_cached(self) -> dict[str, Any] | None:
        """Return cached Open-Meteo weather card (refreshed every 5 minutes)."""
        now = time.time()
        ts, cached = self._weather_cache
        if now - ts < 300.0 and cached is not None:
            return cached
        try:
            card = await fetch_weather("", self.cfg)
        except Exception as exc:
            logger.warning("Weather fetch failed: %r", exc)
            return cached
        self._weather_cache = (now, card)
        return card

    async def close(self) -> None:
        if self._speech_models_task and not self._speech_models_task.done():
            self._speech_models_task.cancel()
        for warm in (self._warm_task, self._llm_warm_task):
            if warm and not warm.done():
                warm.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await warm
        for task in self._ha_tasks:
            if not task.done():
                task.cancel()
        if self._ha_tasks:
            await asyncio.gather(*self._ha_tasks, return_exceptions=True)
            self._ha_tasks = []
        await self.agent_jobs.close()
        if self._retrain_task and not self._retrain_task.done():
            self._retrain_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._retrain_task
        await self.timers.stop()
        await self.later.stop()
        await self.audio.close()
        await self.llm.close()
        trainer_tts = getattr(self.trainer, "_tts", None)
        if trainer_tts is not None and trainer_tts is not self.audio.tts:
            with contextlib.suppress(Exception):
                await trainer_tts.close()


async def _load_speech_models() -> None:
    """The small speech models; after a failure (no internet yet after a power cut) try again a few times."""
    for wait_s in (60, 600, 3600, None):
        if await asyncio.to_thread(MODELS.preload) or wait_s is None:
            return
        await asyncio.sleep(wait_s)


def create_app(settings: Settings | None = None, preload_stt: bool = True) -> FastAPI:
    """Create and configure the Torva FastAPI application."""
    runtime = ServerRuntime(settings=settings, preload_stt=preload_stt)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):
        runtime.timers.start()
        runtime.later.start()
        if "pytest" not in sys.modules:
            LINKS.open(config_data_dir(runtime.cfg) / "link_log.jsonl")
        for problem in find_config_problems(runtime.settings, runtime.cfg):
            logger.warning("config problem: %s", problem)
        routine_task: asyncio.Task[None] | None = None
        backup_task: asyncio.Task[None] | None = None
        vocab_task: asyncio.Task[None] | None = None
        ui_watch_task: asyncio.Task[None] | None = None
        maintenance_task: asyncio.Task[None] | None = None
        watch_tasks: list[asyncio.Task[None]] = []
        if "pytest" not in sys.modules and not DEV_MODE:
            ui_watch_task = asyncio.create_task(runtime.ui_watch_loop())
            maintenance_task = asyncio.create_task(runtime.maintenance_loop())
            watch_tasks = [asyncio.create_task(runtime.mic_watch_loop()), asyncio.create_task(stall_guard.guard())]
            routine_task = asyncio.create_task(runtime.routine_runner.loop())
            vocab_task = asyncio.create_task(runtime.vocab_refresh_loop())
            if (runtime.cfg.get("backup") or {}).get("enabled"):
                backup_task = asyncio.create_task(backup_mod.daily_loop(runtime.cfg))
        with contextlib.suppress(Exception):
            await asyncio.to_thread(ensure_nature_wallpapers, runtime.cfg)
        preload_task = asyncio.create_task(runtime.stt.preload()) if preload_stt else None
        if preload_stt:
            runtime._speech_models_task = asyncio.create_task(_load_speech_models())
        if "pytest" not in sys.modules and not DEV_MODE:
            runtime._warm_task = asyncio.create_task(runtime.audio.warmup_tts())
            if runtime.settings.llm_compact:
                runtime._llm_warm_task = asyncio.create_task(runtime.llm.warm_up())
            runtime.start_ha_background_tasks()
        try:
            yield
        finally:
            for bg in (routine_task, backup_task, vocab_task, ui_watch_task, maintenance_task, *watch_tasks):
                if bg is not None:
                    bg.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await bg
            if preload_task is not None:
                preload_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await preload_task
            await runtime.close()

    app = FastAPI(title="Torva Smart Display Server", version="3.0.0", lifespan=lifespan)
    app.state.runtime = runtime

    # ------------------------------------------------------------------ access control
    # Home-network and loopback peers need nothing. Everything else (the tailnet included) needs a device token.
    _OPEN_FOR_STRANGERS = {("POST", "/api/devices/redeem"), ("GET", "/health")}
    _TOKEN_COOKIE = "torva_token"

    def _bearer(header: str | None) -> str | None:
        if header and header.lower().startswith("bearer "):
            return header[7:].strip() or None
        return None

    def _peer_host(client: Any) -> str | None:
        return client.host if client else None

    def _ws_allowed(ws: WebSocket) -> bool:
        # A page in a browser can open a WebSocket to a LAN address; only this server's own pages may.
        if not host_allowed(ws.headers.get("host")) or not origin_allowed(ws.headers.get("origin"), ws.headers.get("host")):
            return False
        if is_trusted(_peer_host(ws.client)):
            return True
        token = (
            ws.query_params.get("token")
            or ws.cookies.get(_TOKEN_COOKIE)
            or _bearer(ws.headers.get("authorization"))
        )
        return runtime.device_tokens.verify(token) is not None

    def _require_trusted(request: Request) -> None:
        if not is_trusted(_peer_host(request.client)):
            raise HTTPException(status_code=403, detail="only available on the home network")

    def _require_admin(request: Request, *, required: bool = False) -> None:
        """Enforce the optional admin PIN. `required` makes the route unusable until a PIN has been configured."""
        pin = runtime.admin_pin
        if not pin.configured:
            if required:
                raise HTTPException(status_code=403, detail="set TORVA_ADMIN_PIN to use this over the API")
            return
        client = _peer_host(request.client) or "unknown"
        if pin.check(request.headers.get(PIN_HEADER), client):
            return
        if pin.locked_out(client):
            raise HTTPException(status_code=429, detail="too many wrong PINs, wait a minute")
        raise HTTPException(status_code=401, detail="admin PIN required")

    _ADMIN_TOOLS = ADMIN_TOOLS

    @app.middleware("http")
    async def _auth_gate(request: Request, call_next):  # type: ignore[no-untyped-def]
        if is_trusted(_peer_host(request.client)):
            return await call_next(request)
        if (request.method, request.url.path) in _OPEN_FOR_STRANGERS:
            return await call_next(request)
        query_token = request.query_params.get("token")
        token = query_token or request.cookies.get(_TOKEN_COOKIE) or _bearer(request.headers.get("authorization"))
        if runtime.device_tokens.verify(token) is None:
            return JSONResponse({"detail": "token required"}, status_code=401)
        response = await call_next(request)
        if query_token and query_token == token:
            response.set_cookie(
                _TOKEN_COOKIE, query_token, max_age=31536000, httponly=True, samesite="strict", path="/"
            )
        return response

    @app.middleware("http")
    async def _no_cache_ui(request: Request, call_next):  # type: ignore[no-untyped-def]
        response = await call_next(request)
        path = request.url.path
        if path == "/" or path.startswith("/static"):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response

    # Added last so it runs first, ahead of the auth gate: DNS-rebinding and cross-site requests never get that far.
    @app.middleware("http")
    async def _web_guard(request: Request, call_next):  # type: ignore[no-untyped-def]
        host = request.headers.get("host")
        if not host_allowed(host):
            if len(_REJECTED_HOSTS_LOGGED) < 50 and str(host) not in _REJECTED_HOSTS_LOGGED:
                _REJECTED_HOSTS_LOGGED.add(str(host))
                logger.warning(
                    "refused Host %r from %s; if it is yours, add it to TORVA_ALLOWED_HOSTS", host, _peer_host(request.client)
                )
            return JSONResponse({"detail": "unrecognised host name"}, status_code=403)
        if needs_origin_check(request.method) and not origin_allowed(request.headers.get("origin"), host):
            return JSONResponse({"detail": "cross-site request refused"}, status_code=403)
        return await call_next(request)

    # ------------------------------------------------------------------ pages
    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    # ----------------------------------------------------------------- health
    @app.get("/health")
    async def health() -> dict[str, Any]:
        from server.tools.home_assistant import alert_status

        return {
            "status": "ok",
            "stt": runtime.stt.status,
            "tts": runtime.tts.status,
            "tts_warm": bool(runtime.tts.warm),
            "tools": runtime.registry.names(),
            "active_timers": len(runtime.timers.list_active()),
            "active_agent_jobs": len(runtime.agent_jobs.active_jobs()),
            "wakeword": runtime.audio.wake_status(),
            "aec": runtime.audio.aec_status(),
            "enrollment": runtime.enroller.status().get("state", "idle"),
            "device_count": len(runtime.hub.devices()),
            "microphone_problems": dict(runtime.mic_problems),
            "microphone_levels": {did: s.mic_level for did, s in runtime.voice_sessions.items() if not s.caps},
            "connects_last_hour": runtime.connects_last_hour(),
            "displays": DEVICES.public(),
            "ui_devices": runtime.hub.ui_devices(),
            "llm": {
                "primary": runtime.settings.llm_base_url,
                "model": runtime.settings.llm_model,
                "fallback": runtime.settings.llm_fallback_url,
                "cloud_fallback_enabled": bool(getattr(runtime.settings, "cloud_fallback_enabled", False)),
                "endpoints": runtime.llm.endpoint_status(),
            },
            "home_assistant": alert_status(),
            "backup": {"last": backup_mod.STATUS["last"], "ok": backup_mod.STATUS["ok"]},
            "dependencies": runtime.deps.snapshot(),
            "version": "3.0.0",
        }

    @app.get("/api/device/app")
    async def device_app() -> dict[str, Any]:
        """The newest display app, for the displays to update themselves (published by scripts/build_apk.sh --publish)."""
        release = await asyncio.to_thread(published_app)
        if release is None:
            raise HTTPException(status_code=404, detail="No app published")
        return release

    @app.get("/api/device/app/torva.apk")
    async def device_app_file() -> FileResponse:
        if await asyncio.to_thread(published_app) is None:
            raise HTTPException(status_code=404, detail="No app published")
        return FileResponse(RELEASE_DIR / "torva.apk", media_type="application/vnd.android.package-archive")

    @app.get("/app")
    async def app_download() -> RedirectResponse:
        """Short enough to type on a display's own browser."""
        return RedirectResponse("/api/device/app/torva.apk")

    @app.get("/api/link")
    async def link(device_id: str = "") -> dict[str, Any]:
        """The last 24 hours of a display's connection, as the display and the server noted it."""
        device = device_id or DEVICES.target()
        summary = LINKS.summary(device) if device else None
        return {"device_id": device, "connected": device in DEVICES.online(), "recorded": summary is not None, **(summary or {})}

    @app.get("/api/config/effective")
    async def effective_config(request: Request) -> dict[str, Any]:
        """The configuration the server is actually running with, secrets masked, plus anything that looks wrong."""
        _require_trusted(request)
        settings = runtime.settings.model_dump() if hasattr(runtime.settings, "model_dump") else {}
        return {
            "settings": redact(settings),
            "config": redact(runtime.cfg),
            "problems": find_config_problems(runtime.settings, runtime.cfg),
        }

    @app.get("/api/state")
    async def api_state() -> dict[str, Any]:
        weather_card = await runtime.get_weather_cached()
        legacy_weather = None
        if weather_card:
            legacy_weather = {
                "condition": weather_card.get("condition"),
                "temperature": weather_card.get("temperature"),
                "unit": weather_card.get("unit", "F"),
                "humidity": weather_card.get("humidity"),
                "card": weather_card,
            }
        cfg = runtime.cfg
        return {
            "timers": runtime.timers.list_active(),
            "weather": legacy_weather,
            "tools": runtime.registry.names(),
            "wakeword": runtime.wakeword_status(),
            "enrollment": runtime.enroller.status(),
            "devices": runtime.hub.devices(),
            "config": {
                "idle_wallpaper_seconds": runtime.settings.idle_wallpaper_seconds,
                "wallpaper_rotate_seconds": runtime.settings.wallpaper_rotate_seconds,
                "screen": cfg.get("display", {}).get("width", 960),
                "height": cfg.get("display", {}).get("height", 480),
                "location": cfg.get("location", {}).get("name", "Home"),
            },
        }

    # ----------------------------------------------------------------- timers
    @app.get("/api/timers")
    async def list_timers() -> dict[str, Any]:
        return {"timers": runtime.timers.list_active()}

    @app.post("/api/timers")
    async def create_timer(payload: dict[str, Any]) -> dict[str, Any]:
        kind = str(payload.get("kind") or "timer").lower()
        if kind == "alarm":
            hour = int(payload.get("hour") if payload.get("hour") is not None else -1)
            minute = int(payload.get("minute") or 0)
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                raise HTTPException(status_code=422, detail="Invalid alarm hour/minute")
            media = payload.get("media") if isinstance(payload.get("media"), dict) else None
            if media is None and any(k in payload for k in ("media_query", "media_item_id", "media_type")):
                media = await timers_tool._build_media(payload, runtime.settings)
            vol = payload.get("volume_level")
            try:
                vol = max(1, min(10, int(vol))) if vol is not None else None
            except (TypeError, ValueError):
                vol = None
            entry = await runtime.timers.add_alarm(
                hour,
                minute,
                label=str(payload.get("label") or ""),
                repeat_daily=bool(payload.get("repeat_daily")),
                volume_level=vol,
                ascending=bool(payload.get("ascending")),
                ascending_start=int(payload.get("ascending_start") or 2),
                ascending_max=int(payload.get("ascending_max") or 9),
                ascending_step_sec=int(payload.get("ascending_step_sec") or 60),
                media=media,
            )
        else:
            seconds = int(payload.get("seconds") or payload.get("duration_seconds") or 0)
            if seconds <= 0:
                raise HTTPException(status_code=422, detail="Timer seconds must be positive")
            entry = await runtime.timers.add_timer(seconds, label=str(payload.get("label") or "Timer"))
        return {"timer": entry.to_dict(), "timers": runtime.timers.list_active()}

    @app.delete("/api/timers/{timer_id}")
    async def delete_timer(timer_id: str) -> dict[str, Any]:
        removed = await runtime.timers.cancel_by_id(timer_id)
        if removed is None:
            raise HTTPException(status_code=404, detail="Timer not found")
        return {"cancelled": removed.id, "timers": runtime.timers.list_active()}

    # ------------------------------------------------------------- wallpapers
    @app.get("/api/slideshow/images")
    async def slideshow_images(source: str | None = Query(default=None)) -> dict[str, Any]:
        return await build_slideshow_payload(runtime.cfg, source)

    @app.get("/wallpapers/nature/{filename}")
    async def nature_wallpaper(filename: str) -> FileResponse:
        if Path(filename).name != filename:
            raise HTTPException(status_code=404, detail="Not found")
        path = nature_dir_for(runtime.cfg) / filename
        if not path.is_file() or path.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}:
            raise HTTPException(status_code=404, detail="Wallpaper not found")
        media = "image/png" if path.suffix.lower() == ".png" else "image/webp" if path.suffix.lower() == ".webp" else "image/jpeg"
        return FileResponse(path, media_type=media)

    @app.get("/api/wallpapers")
    async def list_wallpapers() -> dict[str, Any]:
        items: list[dict[str, str]] = []
        if runtime.settings.immich_api_key:
            base = runtime.settings.immich_url.rstrip("/")
            try:
                async with httpx.AsyncClient(timeout=4.0) as client:
                    resp = await client.post(
                        f"{base}/search/metadata",
                        headers={"x-api-key": runtime.settings.immich_api_key},
                        json={"isFavorite": True, "type": "IMAGE", "size": 24},
                    )
                    if resp.status_code == 200:
                        assets = ((resp.json().get("assets") or {}).get("items")) or []
                        for asset in assets:
                            aid = asset.get("id")
                            if aid:
                                items.append({"source": "immich", "url": f"/api/immich/asset/{aid}"})
            except Exception as exc:
                logger.warning("Immich favorites lookup failed: %r", exc)
        if WALLPAPERS_DIR.exists():
            for path in sorted(WALLPAPERS_DIR.iterdir()):
                if path.suffix.lower() in {".svg", ".png", ".jpg", ".jpeg", ".webp"}:
                    items.append({"source": "local", "url": f"/static/wallpapers/{path.name}"})
        return {"wallpapers": items}

    @app.get("/api/immich/asset/{asset_id}")
    async def immich_asset(asset_id: str) -> Response:
        api_key = (
            runtime.settings.immich_api_key
            or str((runtime.cfg.get("slideshow") or {}).get("immich_api_key") or "")
            or os.environ.get("IMMICH_API_KEY", "")
        )
        if not api_key:
            raise HTTPException(status_code=404, detail="Immich not configured")
        immich_url = (
            str((runtime.cfg.get("slideshow") or {}).get("immich_url") or "")
            or runtime.settings.immich_url
        )
        base = immich_api_base(immich_url)
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.get(
                    f"{base}/assets/{asset_id}/thumbnail?size=preview",
                    headers={"x-api-key": api_key},
                )
                if resp.status_code != 200:
                    raise HTTPException(status_code=resp.status_code, detail="Immich asset error")
                return Response(
                    content=resp.content,
                    media_type=resp.headers.get("content-type", "image/jpeg"),
                )
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    # ------------------------------------------------------------ cards/tools
    @app.get("/api/cards/{card_type}")
    async def get_card(card_type: str, request: Request) -> dict[str, Any]:
        mapped = _CARD_DEFAULTS.get(card_type.lower())
        if mapped is None:
            raise HTTPException(status_code=404, detail=f"Unknown card type: {card_type}")
        tool_name, args = mapped
        merged = dict(args)
        for key in ("destination", "query", "action", "command", "item", "title"):
            val = request.query_params.get(key)
            if val not in (None, ""):
                merged[key] = val
        result = await runtime.registry.execute(tool_name, merged)
        card = result.get("card") or result.get("telemetry")
        return {"card": card, "summary": result.get("summary"), "data": result.get("data")}

    @app.get("/api/tools")
    async def list_tools() -> dict[str, Any]:
        return {
            "tools": [
                {
                    "name": tool.get("function", {}).get("name"),
                    "description": tool.get("function", {}).get("description"),
                }
                for tool in runtime.registry.openai_tools()
            ]
        }

    @app.post("/api/tools/{tool_name}")
    async def run_tool(tool_name: str, request: Request, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        if tool_name in _ADMIN_TOOLS:
            _require_admin(request, required=True)
        args = payload or {}
        result = await runtime.registry.execute(tool_name, args)
        card = result.get("card") or result.get("telemetry")
        if isinstance(card, dict):
            await runtime.hub.broadcast({"type": "card", "card": card}, kinds=("ui",))
        return result

    @app.post("/api/query")
    async def api_query(payload: dict[str, Any]) -> dict[str, Any]:
        text = str(payload.get("text") or "").strip()
        if not text:
            raise HTTPException(status_code=422, detail="text is required")
        outcome = await runtime.orchestrator.run_query(text, runtime.timers, payload.get("history") or [])
        return {
            "intent": outcome.intent,
            "reply": outcome.reply,
            "card": outcome.card,
            "source": outcome.source,
            "device_action": outcome.device_action,
            "extra": outcome.extra,
        }

    def _require_jellyfin_id(item_id: str) -> None:
        """Ids go into a URL that carries the API key: no slashes, dots or query characters ("../Users/...")."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", item_id):
            raise HTTPException(status_code=400, detail="invalid item id")

    @app.get("/api/sounds/{name}")
    async def sleep_sound(name: str, request: Request) -> Response:
        """A sleep sound as a WAV file ten hours long. Any part of it can be asked for, so a dropped connection resumes."""
        if name not in sounds.SOUNDS:
            raise HTTPException(status_code=404, detail="No such sound")
        part = sounds.parse_range(request.headers.get("range"))
        if part is None:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{sounds.TOTAL_BYTES}"})
        first, last = part
        headers = {"Accept-Ranges": "bytes", "Cache-Control": "no-store", "Content-Length": str(last - first + 1)}
        if "range" in request.headers:
            headers["Content-Range"] = f"bytes {first}-{last}/{sounds.TOTAL_BYTES}"
        pcm = await asyncio.to_thread(sounds.loop_pcm, name)
        return StreamingResponse(
            sounds.stream(pcm, first, last), status_code=206 if "range" in request.headers else 200, media_type="audio/wav", headers=headers
        )

    @app.get("/api/alarms/mix/{item_id}")
    async def alarm_mix(item_id: str) -> dict[str, list[str]]:
        """What the display plays after an alarm's own song, until the alarm is turned off."""
        _require_jellyfin_id(item_id)
        base, key = jellyfin_cfg(runtime.settings)
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                items = await jellyfin_media.similar_tracks(client, base, jellyfin_headers(key), item_id)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"Jellyfin mix unavailable: {exc}") from exc
        return {"tracks": [jellyfin_media.playable(i)["url"] for i in items]}

    @app.get("/api/music/cache/{item_id}")
    async def music_cache(item_id: str) -> StreamingResponse:
        """Stream a normalized MP3 from Jellyfin for offline alarm track caching."""
        _require_jellyfin_id(item_id)
        cfg = runtime.cfg
        base = str(runtime.settings.jellyfin_url or cfg.get("tools", {}).get("music", {}).get("jellyfin_url") or "").rstrip("/")
        key = str(runtime.settings.jellyfin_api_key or cfg.get("tools", {}).get("music", {}).get("api_key") or "")
        headers: dict[str, str] = {"Accept": "audio/mpeg"}
        if key:
            headers["X-Emby-Token"] = key
            headers["Authorization"] = (
                f'MediaBrowser Token="{key}", Client="Torva", Device="Torva", '
                'DeviceId="torva", Version="3.0"'
            )
        client = httpx.AsyncClient(timeout=30.0)
        resp = None
        try:
            # Preferred normalized universal endpoint; some Jellyfin builds reject it for audio-only,
            # so fall back to the MP3 stream endpoint which always returns audio/mpeg.
            for path, params in (
                (f"{base}/Audio/{item_id}/universal", {"Container": "mp3", "AudioCodec": "mp3"}),
                (f"{base}/Audio/{item_id}/stream.mp3", {"static": "true"}),
            ):
                req = client.build_request("GET", path, headers=headers, params=params)
                candidate = await client.send(req, stream=True)
                if candidate.status_code == 200:
                    resp = candidate
                    break
                await candidate.aclose()
                resp = candidate
            if resp is None or resp.status_code != 200:
                status = resp.status_code if resp is not None else 502
                if resp is not None:
                    await resp.aclose()
                await client.aclose()
                raise HTTPException(status_code=502 if status >= 500 else status, detail="Jellyfin audio stream unavailable")
        except HTTPException:
            raise
        except Exception as exc:
            await client.aclose()
            raise HTTPException(status_code=502, detail=f"Jellyfin audio cache unavailable: {exc}") from exc

        async def _stream():
            try:
                async for chunk in resp.aiter_bytes(64 * 1024):
                    if chunk:
                        yield chunk
            finally:
                await resp.aclose()
                await client.aclose()

        return StreamingResponse(
            _stream(),
            media_type=resp.headers.get("content-type", "audio/mpeg"),
            headers={
                "Content-Disposition": f'inline; filename="{item_id}.mp3"',
                "Cache-Control": "private, max-age=3600",
            },
        )

    _JF_ALLOWED = re.compile(r"^(?:videos|audio)/[0-9a-f-]{32,36}/", re.I)

    @app.get("/api/jf/{path:path}")
    async def jellyfin_media_proxy(path: str, request: Request) -> Response:
        """Read-only media proxy so the display never holds Jellyfin credentials."""
        if not _JF_ALLOWED.match(path):
            raise HTTPException(status_code=404, detail="Not a proxied media path")
        cfg = runtime.cfg
        music_cfg = cfg.get("tools", {}).get("music", {})
        base = str(runtime.settings.jellyfin_url or music_cfg.get("jellyfin_url") or "").rstrip("/")
        key = str(runtime.settings.jellyfin_api_key or music_cfg.get("api_key") or "")
        headers = {
            "Authorization": f'MediaBrowser Token="{key}", Client="Torva", Device="Torva", DeviceId="torva", Version="2.0"',
        }
        if request.headers.get("range"):
            headers["Range"] = request.headers["range"]
        params = [(k, v) for k, v in request.query_params.multi_items() if k.lower() not in {"apikey", "api_key"}]
        client = httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=120.0))
        try:
            upstream = await client.send(
                client.build_request("GET", f"{base}/{path}", headers=headers, params=params), stream=True
            )
        except Exception as exc:
            await client.aclose()
            raise HTTPException(status_code=502, detail=f"Jellyfin unreachable: {exc}") from exc
        if upstream.status_code >= 400:
            status = upstream.status_code
            await upstream.aclose()
            await client.aclose()
            raise HTTPException(status_code=status, detail="Jellyfin refused the media request")
        ctype = upstream.headers.get("content-type", "application/octet-stream")
        if path.lower().endswith(".m3u8") or "mpegurl" in ctype.lower():
            body = (await upstream.aread()).decode("utf-8", errors="replace")
            await upstream.aclose()
            await client.aclose()
            return Response(
                rewrite_playlist(body),
                media_type="application/vnd.apple.mpegurl",
                headers={"Cache-Control": "no-cache"},
            )

        async def _body():
            try:
                async for chunk in upstream.aiter_bytes(64 * 1024):
                    yield chunk
            finally:
                await upstream.aclose()
                await client.aclose()

        passthrough = {
            h: upstream.headers[h]
            for h in ("content-range", "accept-ranges", "content-length")
            if h in upstream.headers
        }
        return StreamingResponse(_body(), status_code=upstream.status_code, media_type=ctype, headers=passthrough)

    # ------------------------------------------------------- activity log
    @app.get("/log")
    async def activity_page() -> FileResponse:
        return FileResponse(STATIC_DIR / "log.html")

    @app.get("/api/interactions")
    async def interactions(
        limit: int = Query(default=100, ge=1, le=1000),
        filter: str = Query(default="all"),
        q: str = Query(default=""),
        hours: float = Query(default=0.0, ge=0.0),
    ) -> dict[str, Any]:
        """What was asked, how it was routed, which tools ran, what came back, and what failed."""
        from server.interaction_log import fold, query_turns, summarize

        since = time.time() - hours * 3600 if hours else 0.0
        events = LOG.read_events()
        turns = fold(events)
        wakes = [e for e in events if e.get("ev") == "wake"]
        return {
            "turns": query_turns(turns, limit=limit, flt=filter, query=q, since=since),
            "summary": summarize(turns, wakes, since=since),
            "wakes": wakes[-40:][::-1],
            "now": time.time(),
        }

    @app.get("/report")
    async def report_page() -> FileResponse:
        return FileResponse(Path(__file__).resolve().parent / "pages" / "report.html")

    @app.get("/api/report")
    async def activity_report(
        hours: float = Query(default=24.0 * 7, ge=0.0),
        source: str = Query(default=""),
    ) -> dict[str, Any]:
        """Success rate, what Torva could not do, and what it got wrong, over a time window (0 = everything kept)."""
        from server.interaction_log import fold, report as build_report

        events = await asyncio.to_thread(LOG.read_events, 16 * 1024 * 1024)
        since = time.time() - hours * 3600 if hours else 0.0
        turns = fold(events)
        return build_report(turns, [e for e in events if e.get("ev") == "wake"], since=since, source=source)

    @app.get("/api/report/turns")
    async def report_turns(
        hours: float = Query(default=24.0 * 7, ge=0.0),
        source: str = Query(default=""),
        outcome: str = Query(default=""),
        limit: int = Query(default=60, ge=1, le=500),
    ) -> dict[str, Any]:
        from server.interaction_log import fold

        events = await asyncio.to_thread(LOG.read_events, 16 * 1024 * 1024)
        since = time.time() - hours * 3600 if hours else 0.0
        rows = [
            t for t in reversed(fold(events))
            if (not since or t["t"] >= since) and (not source or t["source"] == source) and (not outcome or t["outcome"] == outcome)
        ][:limit]
        keep = ("id", "t", "source", "device", "text", "raw", "route", "reply", "outcome", "retried", "failure_reasons", "audio", "first_audio_ms", "whisper")
        return {"turns": [{k: t.get(k) for k in keep} for t in rows]}

    @app.get("/api/utterance/{name}")
    async def utterance_audio(name: str) -> FileResponse:
        if not re.fullmatch(r"u_\d{13}\.wav", name):
            raise HTTPException(status_code=404, detail="No such recording")
        path = runtime.utterance_dir() / name
        if not path.is_file():
            raise HTTPException(status_code=404, detail="No such recording")
        return FileResponse(path, media_type="audio/wav")

    @app.get("/api/interactions/export")
    async def interactions_export() -> Response:
        path = LOG.path
        if path is None or not path.exists():
            raise HTTPException(status_code=404, detail="No interactions recorded yet")
        return FileResponse(path, media_type="application/x-ndjson", filename="torva-interactions.jsonl")

    @app.get("/api/toolcatalog")
    async def tool_catalog() -> dict[str, Any]:
        """Everything Torva can do right now: each tool, what it is for, and how often it has been used."""
        from server.interaction_log import fold, summarize

        usage = {s["tool"]: s for s in summarize(fold(LOG.read_events()), [])["tools"]}
        tools = []
        for spec in runtime.registry.openai_tools():
            fn = spec.get("function", {})
            name = str(fn.get("name"))
            props = (fn.get("parameters") or {}).get("properties") or {}
            tools.append(
                {
                    "name": name,
                    "description": fn.get("description", ""),
                    "args": sorted(props.keys()),
                    "calls": usage.get(name, {}).get("calls", 0),
                    "failed": usage.get(name, {}).get("failed", 0),
                }
            )
        return {"tools": sorted(tools, key=lambda t: t["name"])}

    @app.get("/api/agent/jobs")
    async def agent_jobs() -> dict[str, Any]:
        return {"jobs": runtime.agent_jobs.active_jobs()}

    @app.get("/api/agent/jobs/{job_id}")
    async def agent_job(job_id: str) -> dict[str, Any]:
        job = runtime.agent_jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Agent job not found")
        return {"job": job.to_dict()}

    @app.get("/api/music/lyrics")
    async def music_lyrics(
        title: str = Query(default=""),
        artist: str = Query(default=""),
        album: str = Query(default=""),
        duration: float = Query(default=0.0),
        item_id: str = Query(default=""),
    ) -> dict[str, Any]:
        music_cfg = runtime.cfg.get("tools", {}).get("music", {})
        lyrics_cfg = music_cfg.get("lyrics") or {}
        if not lyrics_cfg.get("enabled", True):
            return {"found": False, "source": "", "synced": [], "plain": "", "instrumental": False, "disabled": True}
        base = str(runtime.settings.jellyfin_url or music_cfg.get("jellyfin_url") or "").rstrip("/")
        key = str(runtime.settings.jellyfin_api_key or music_cfg.get("api_key") or "")
        headers = jellyfin_headers(key)
        return await lyrics_mod.get_lyrics(
            title, artist, album, duration,
            item_id=item_id, jellyfin_base=base, jellyfin_headers=headers,
            lrclib_url=str(lyrics_cfg.get("lrclib_url") or lyrics_mod.LRCLIB_URL),
            cache_dir=config_data_dir(runtime.cfg) / "lyrics" if "pytest" not in sys.modules else None,
        )

    @app.get("/api/music/art/{item_id}")
    async def music_art(item_id: str, tag: str = Query(default="")) -> Response:
        _require_jellyfin_id(item_id)
        cfg = runtime.cfg
        base = str(runtime.settings.jellyfin_url or cfg.get("tools", {}).get("music", {}).get("jellyfin_url") or "").rstrip("/")
        key = str(runtime.settings.jellyfin_api_key or cfg.get("tools", {}).get("music", {}).get("api_key") or "")
        headers: dict[str, str] = {}
        if key:
            headers["X-Emby-Token"] = key
            headers["Authorization"] = (
                f'MediaBrowser Token="{key}", Client="Torva", Device="Torva", '
                'DeviceId="torva", Version="2.0"'
            )
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(
                    f"{base}/Items/{item_id}/Images/Primary",
                    headers=headers,
                    params={"fillHeight": 240, "quality": 90, **({"tag": tag} if tag else {})},
                )
                if resp.status_code == 200 and resp.content:
                    return Response(content=resp.content, media_type=resp.headers.get("content-type", "image/jpeg"))
                # Track has no art of its own: fall back to its album, then its parent.
                parents: list[str] = []
                items: list[dict[str, Any]] = []
                meta = await client.get(
                    f"{base}/Items", headers=headers,
                    params={"Ids": item_id, "Fields": "ParentId,AlbumId"},
                )
                if meta.status_code == 200:
                    items = (meta.json() or {}).get("Items") or []
                    if items:
                        for field in ("AlbumId", "ParentId"):
                            pid = str(items[0].get(field) or "")
                            if pid and pid != item_id and pid not in parents:
                                parents.append(pid)
                for pid in parents:
                    resp = await client.get(
                        f"{base}/Items/{pid}/Images/Primary",
                        headers=headers,
                        params={"fillHeight": 240, "quality": 90},
                    )
                    if resp.status_code == 200 and resp.content:
                        return Response(content=resp.content, media_type=resp.headers.get("content-type", "image/jpeg"))
                if items:
                    covers = config_data_dir(cfg) / "covers" if "pytest" not in sys.modules else None
                    if cover := await cover_art.find_cover(client, {**items[0], "Id": item_id}, covers):
                        return Response(content=cover, media_type="image/jpeg")
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("no artwork for %s: %r", item_id, exc)
        # No artwork anywhere: 204 keeps the browser console clean; the card hides the img.
        return Response(status_code=204)

    # --------------------------------------------------------------- backup
    @app.post("/api/backup/run")
    async def backup_run(request: Request) -> Any:
        _require_trusted(request)
        _require_admin(request)
        try:
            enc = await asyncio.to_thread(backup_mod.run_backup, runtime.cfg)
        except Exception as exc:
            return JSONResponse({"detail": str(exc)}, status_code=409)
        asyncio.create_task(backup_mod.upload(enc, list((runtime.cfg.get("backup") or {}).get("upload_command") or [])))
        return {"file": enc.name, "size": enc.stat().st_size}

    # --------------------------------------------------------------- pairing and phone sync
    _NAME_RE = re.compile(r"^[a-z0-9-]{3,32}$")

    @app.post("/api/devices/pair-code")
    async def devices_pair_code(request: Request) -> dict[str, Any]:
        _require_trusted(request)
        return {"code": runtime.pairing.new_code(), "expires_in": 300}

    @app.post("/api/devices/redeem")
    async def devices_redeem(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        name = str(payload.get("name") or "")
        if not _NAME_RE.match(name):
            raise HTTPException(status_code=422, detail="name must be 3 to 32 characters of a-z, 0-9 and -")
        try:
            ok = runtime.pairing.redeem(str(payload.get("code") or ""), _peer_host(request.client) or "unknown")
        except RateLimited:
            raise HTTPException(status_code=429, detail="too many attempts, wait a minute") from None
        if not ok:
            raise HTTPException(status_code=403, detail="wrong or expired code")
        device_id = f"phone-{name}"
        return {"token": runtime.device_tokens.issue(device_id), "device_id": device_id}

    @app.get("/api/devices")
    async def devices_list(request: Request) -> dict[str, Any]:
        _require_trusted(request)
        return {"devices": runtime.device_tokens.names()}

    @app.delete("/api/devices/{name}")
    async def devices_revoke(name: str, request: Request) -> dict[str, Any]:
        _require_trusted(request)
        _require_admin(request)
        if not runtime.device_tokens.revoke(name):
            raise HTTPException(status_code=404, detail="no such device")
        return {"revoked": name}

    @app.get("/pair")
    async def pair_page(request: Request) -> HTMLResponse:
        _require_trusted(request)
        code = runtime.pairing.new_code()
        return HTMLResponse(
            "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            "<title>Pair a phone</title><link rel=stylesheet href='/static/pages.css'>"
            f"<body class=pair-code><strong>{code}</strong>"
            "<p>Enter this in the Torva phone app. It works for five minutes.</p></body>"
        )

    def _wake_files() -> dict[str, Path]:
        """The three ONNX files a phone needs to run the wake word locally, by the names the phone uses."""
        files: dict[str, Path] = {}
        model = runtime.audio.wake_model_path
        if model and Path(model).exists():
            files["torva.onnx"] = Path(model)
        resources = _openwakeword_models_dir()
        if resources is not None:
            for name in ("melspectrogram.onnx", "embedding_model.onnx"):
                if (resources / name).exists():
                    files[name] = resources / name
        return files

    @app.get("/api/wakeword/manifest")
    async def wakeword_manifest() -> dict[str, Any]:
        files = _wake_files()
        listing = []
        for name, path in files.items():
            data = await asyncio.to_thread(path.read_bytes)
            listing.append({"name": name, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)})
        return {
            "phrase": runtime.audio.wake_phrase,
            "threshold": runtime.audio.wake_threshold,
            "cooldown_ms": runtime.audio.wake_cooldown_ms,
            "files": listing,
        }

    @app.get("/api/wakeword/file/{name}")
    async def wakeword_file(name: str) -> Response:
        path = _wake_files().get(name)
        if path is None:
            raise HTTPException(status_code=404, detail="no such file")
        return Response(content=path.read_bytes(), media_type="application/octet-stream")

    # --------------------------------------------------------------- personalities
    def _persona_summary(p: Persona) -> dict[str, Any]:
        return {
            "id": p.id,
            "name": p.name,
            "voice": p.voice,
            "speed": p.speed,
            "max_sentences": p.max_sentences,
            "profanity": p.profanity,
        }

    def _persona_state(device_id: str = "") -> dict[str, Any]:
        return {
            "active": PERSONA.active_id(device_id or ALL_DEVICES),
            "default": PERSONA.default,
            "devices": dict(PERSONA.devices),
            "personas": [_persona_summary(p) for p in PERSONA.all()],
        }

    @app.get("/api/persona")
    async def persona_get(device_id: str = Query(default="")) -> dict[str, Any]:
        return _persona_state(device_id)

    @app.post("/api/persona")
    async def persona_set(payload: dict[str, Any]) -> dict[str, Any]:
        pid = str(payload.get("persona") or "")
        if pid not in PERSONA_IDS:
            raise HTTPException(status_code=422, detail="persona must be one of " + ", ".join(PERSONA_IDS))
        device_id = str(payload.get("device_id") or "")
        if str(payload.get("scope") or "device") == "default" or not device_id:
            PERSONA.set_default(pid)
        else:
            PERSONA.set_device(device_id, pid)
        return _persona_state(device_id)

    @app.get("/api/personas")
    async def personas_list() -> dict[str, Any]:
        return {"personas": [p.to_dict() for p in PERSONA.all()], "voices": list(KOKORO_VOICES)}

    @app.put("/api/personas/{persona_id}")
    async def personas_put(persona_id: str, payload: dict[str, Any]) -> Any:
        if persona_id not in PERSONA_IDS:
            raise HTTPException(status_code=404, detail="unknown persona")
        errors = validate_fields(payload)
        if errors:
            return Response(content=json.dumps({"errors": errors}), status_code=422, media_type="application/json")
        try:
            return PERSONA.save_override(persona_id, payload).to_dict()
        except ValueError as exc:
            return Response(content=json.dumps({"errors": [str(exc)]}), status_code=422, media_type="application/json")

    @app.post("/api/personas/{persona_id}/reset")
    async def personas_reset(persona_id: str) -> dict[str, Any]:
        if persona_id not in PERSONA_IDS:
            raise HTTPException(status_code=404, detail="unknown persona")
        return PERSONA.reset_override(persona_id).to_dict()

    @app.get("/personas")
    async def personas_page() -> FileResponse:
        return FileResponse(Path(__file__).resolve().parent / "pages" / "personas.html")

    # --------------------------------------------------------------- voice audition
    @app.get("/api/tts/voices")
    async def tts_voices() -> Any:
        voices = await asyncio.to_thread(runtime.audio.tts.voice_list)
        if not voices:
            return Response(
                content=json.dumps({"detail": "Kokoro unavailable"}),
                status_code=503,
                media_type="application/json",
            )
        return {"voices": voices, "default": runtime.settings.kokoro_voice}

    @app.post("/api/tts/preview")
    async def tts_preview(payload: dict[str, Any]) -> Response:
        text = str(payload.get("text") or "").strip()
        if not text or len(text) > 300:
            raise HTTPException(status_code=422, detail="text must be 1 to 300 characters")
        try:
            speed = float(payload.get("speed", 1.0))
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="speed must be a number") from None
        if not 0.7 <= speed <= 1.3:
            raise HTTPException(status_code=422, detail="speed must be between 0.7 and 1.3")
        spec = str(payload.get("voice") or runtime.settings.kokoro_voice or "bm_george")
        try:
            wav = await runtime.audio.tts.preview(text, spec, speed)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except asyncio.TimeoutError:
            raise HTTPException(status_code=503, detail="preview timed out") from None
        if wav is None:
            raise HTTPException(status_code=503, detail="Kokoro unavailable")
        return Response(content=wav, media_type="audio/wav")

    # --------------------------------------------------------------- wake word
    @app.get("/api/wakeword/status")
    async def wakeword_status() -> dict[str, Any]:
        return runtime.wakeword_status()

    @app.post("/api/wakeword/feedback")
    async def wakeword_feedback(payload: dict[str, Any]) -> dict[str, Any]:
        kind = str(payload.get("kind") or "false_positive")
        b64 = str(payload.get("audio_b64") or payload.get("pcm_b64") or "")
        if not b64:
            raise HTTPException(status_code=422, detail="audio_b64 is required")
        try:
            audio = base64.b64decode(b64)
            if audio[:4] != b"RIFF":
                audio = pcm16_to_wav(audio)
            path = runtime.enroller.record_feedback(kind, audio)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"saved": True, "kind": kind, "path": str(path)}

    # ---- wake lab: record the wake phrase / not-wake sounds through the Echo's microphone, then retrain -------
    @app.get("/wakelab")
    async def wakelab_page() -> FileResponse:
        return FileResponse(Path(__file__).resolve().parent / "pages" / "wakelab.html")

    def _lab_state() -> dict[str, Any]:
        return {
            **runtime.wake_lab.status(),
            "devices": sorted(set(runtime.hub.devices())),
            "training": bool(runtime._retrain_task and not runtime._retrain_task.done()),
            "last_retrain": runtime.last_retrain,
            "phrase": str(read_wake_state().get("phrase") or ""),
        }

    @app.get("/api/wakelab")
    async def wakelab_status() -> dict[str, Any]:
        return _lab_state()

    @app.post("/api/wakelab/start")
    async def wakelab_start(payload: dict[str, Any]) -> dict[str, Any]:
        device = str(payload.get("device_id") or "").strip()
        mode = str(payload.get("mode") or "")
        if device not in runtime.hub.devices():
            raise HTTPException(status_code=409, detail=f"{device or 'That device'} is not connected")
        if runtime._retrain_task and not runtime._retrain_task.done():
            raise HTTPException(status_code=409, detail="Training is running; wait for it to finish")
        try:
            runtime.wake_lab.start(device, mode)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return _lab_state()

    @app.post("/api/wakelab/stop")
    async def wakelab_stop() -> dict[str, Any]:
        runtime.wake_lab.stop()
        return _lab_state()

    @app.get("/api/wakelab/clip/{mode}/{name}")
    async def wakelab_clip(mode: str, name: str) -> FileResponse:
        try:
            return FileResponse(runtime.wake_lab.clip_path(mode, name), media_type="audio/wav")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="No such clip") from exc

    @app.delete("/api/wakelab/clip/{mode}/{name}")
    async def wakelab_delete(mode: str, name: str) -> dict[str, Any]:
        try:
            runtime.wake_lab.delete(mode, name)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="No such clip") from exc
        return _lab_state()

    @app.post("/api/wakelab/clear")
    async def wakelab_clear(payload: dict[str, Any]) -> dict[str, Any]:
        mode = str(payload.get("mode") or "")
        if mode not in ("wake", "notwake"):
            raise HTTPException(status_code=422, detail="mode must be 'wake' or 'notwake'")
        runtime.wake_lab.clear(mode)
        return _lab_state()

    @app.post("/api/wakelab/train")
    async def wakelab_train() -> dict[str, Any]:
        lab = runtime.wake_lab
        lab.stop()
        counts = lab.status()["counts"]
        if counts["wake"] < lab.status()["min_wake"] or counts["notwake"] < lab.status()["min_notwake"]:
            raise HTTPException(
                status_code=409,
                detail=f"Record at least {lab.status()['min_wake']} wake and {lab.status()['min_notwake']} not-wake clips first "
                f"(you have {counts['wake']} and {counts['notwake']}).",
            )
        started = runtime.start_weekly_retrain()
        return {"started": started, **_lab_state()}

    @app.post("/api/wakeword/retrain")
    async def wakeword_retrain(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        started = runtime.start_weekly_retrain()
        return {"started": started, "status": runtime.wakeword_status()}

    @app.get("/api/enrollment/status")
    async def enrollment_status(session_id: str | None = None) -> dict[str, Any]:
        return runtime.enroller.status(session_id)

    @app.post("/api/enrollment/start")
    async def enrollment_start(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        session = runtime.enroller.start(
            phrase_hint=str(payload.get("phrase") or ""),
            target_samples=payload.get("samples"),
        )
        return session.metadata()

    @app.post("/api/enrollment/samples")
    async def enrollment_samples(payload: dict[str, Any]) -> dict[str, Any]:
        session_id = payload.get("session_id")
        b64 = str(payload.get("audio_b64") or payload.get("pcm_b64") or "")
        if not b64:
            raise HTTPException(status_code=422, detail="audio_b64 is required")
        try:
            audio = base64.b64decode(b64)
            if audio[:4] == b"RIFF":
                pcm, _ = wav_to_pcm16(audio)
            else:
                pcm = audio
            runtime.enroller.feed(str(session_id) if session_id else "", pcm)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="No active enrollment session") from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return runtime.enroller.status(str(session_id) if session_id else None)

    @app.post("/api/enrollment/skip_noise")
    async def enrollment_skip_noise(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        session_id = (payload or {}).get("session_id")
        try:
            runtime.enroller.skip_noise(session_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="No active enrollment session") from exc
        return runtime.enroller.status(session_id)

    @app.post("/api/enrollment/finish")
    async def enrollment_finish(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        session_id = (payload or {}).get("session_id")
        try:
            meta = await runtime.enroller.finalize(session_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="No active enrollment session") from exc
        return meta

    # -------------------------------------------------------------- websockets
    @app.websocket("/ws")
    async def websocket_ui(ws: WebSocket) -> None:
        if not _ws_allowed(ws):
            await ws.close(code=1008)
            return
        await ws.accept()
        ui_device = (ws.query_params.get("device_id") or ws.query_params.get("room") or "").strip()[:64] or None
        handle = runtime.hub.add(ws, kind="ui", device_id=ui_device)
        # Everything this socket's handler (and tasks it spawns) broadcasts follows its display, not every socket.
        CURRENT_DEVICE.set(ui_device)
        session = UiSession(handle, runtime)
        weather_card = await runtime.get_weather_cached()
        await session.send(
            {
                "type": "init",
                "theme": THEME.name,
                "timers": runtime.timers.list_active(),
                "weather": weather_card,
                "tools": runtime.registry.names(),
                "wakeword": runtime.wakeword_status(),
                "mic_muted": bool(ui_device and ui_device in runtime.muted_devices),
                "mic_problem": runtime.mic_problems.get(ui_device or ""),
                "enrollment": runtime.enroller.status(),
                # The dev instance re-hashes per connection so a rebuilt UI reaches the preview with no restart.
                "ui_hash": compute_ui_hash() if DEV_MODE else runtime.ui_hash,
                "config": {
                    "idle_wallpaper_seconds": runtime.settings.idle_wallpaper_seconds,
                    "wallpaper_rotate_seconds": runtime.settings.wallpaper_rotate_seconds,
                    "screen_width": 960,
                    "screen_height": 480,
                    "location": runtime.cfg.get("location", {}).get("name", "Home"),
                    "wakeword": {"enrollment_samples": int(runtime.cfg.get("wakeword", {}).get("enrollment_samples", 15))},
                },
            }
        )
        if not DEV_MODE and ui_device:
            # Alarms that came due while the server was down are shown once, on the first tagged display (the Echo
            # or a phone) to connect, so a stray browser tab cannot swallow the notice.
            try:
                waiting = runtime.timers.peek_missed()
                if waiting:
                    missed_text = runtime.timers.describe_missed(waiting)
                    await session.send(
                        {"type": "card", "card": {"type": "notice", "title": "While I was away", "subtitle": missed_text, "status": "warn"}}
                    )
                    # Marked as announced only after the card has gone out, so a failed send is retried next time.
                    runtime.timers.pop_missed()
            except Exception:
                logger.exception("could not show missed alarms")
        try:
            while True:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if msg.get("bytes") is not None:
                    await session.handle_binary(msg["bytes"])
                    continue
                raw_text = msg.get("text")
                if not raw_text:
                    continue
                try:
                    data = json.loads(raw_text)
                except json.JSONDecodeError:
                    await session.send({"type": "error", "message": "Invalid JSON frame"})
                    continue
                if DEV_MODE:
                    record_frame("in", ui_device, data)
                try:
                    await session.handle_json(data)
                except Exception as exc:
                    logger.exception("UI event handling failed")
                    with contextlib.suppress(Exception):
                        await session.send({"type": "error", "message": str(exc)})
        except WebSocketDisconnect:
            pass
        finally:
            session.closing = True
            runtime.hub.remove(ws)
            with contextlib.suppress(Exception):
                await session.cancel_inflight(next_phase="idle", send_state=False)

    @app.websocket("/ws/device")
    async def websocket_device(ws: WebSocket) -> None:
        if not _ws_allowed(ws):
            await ws.close(code=1008)
            return
        await ws.accept()
        device_id = ws.query_params.get("device_id") or "echo-show-5"
        handle = runtime.hub.add(ws, kind="device", device_id=device_id)
        runtime.note_connect(device_id)
        LINKS.connected(device_id)
        CURRENT_DEVICE.set(device_id)
        session = DeviceSession(handle, runtime, device_id)
        runtime.voice_sessions[device_id] = session
        weather_card = await runtime.get_weather_cached()
        await session.send(
            {
                "type": "init",
                "device_id": device_id,
                "timers": ringable(runtime.timers.list_active()),
                "weather": weather_card,
                "wakeword": runtime.wakeword_status(),
                "ui_hash": runtime.ui_hash,
                "link_seen": LINKS.seen(device_id),
                "config": {
                    "sample_rate": 16000,
                    "frame_ms": 20,
                    "screen_width": 960,
                    "screen_height": 480,
                    "location": runtime.cfg.get("location", {}).get("name", "Home"),
                },
            }
        )
        received = time.monotonic()
        try:
            while True:
                session.link_busy_s = max(session.link_busy_s, time.monotonic() - received)
                msg = await ws.receive()
                received = time.monotonic()
                if msg["type"] == "websocket.disconnect":
                    break
                if msg.get("bytes") is not None:
                    await session.on_pcm(msg["bytes"])
                    continue
                raw_text = msg.get("text")
                if not raw_text:
                    continue
                try:
                    data = json.loads(raw_text)
                except json.JSONDecodeError:
                    await session.send({"type": "error", "message": "Invalid JSON frame"})
                    continue
                try:
                    await session.handle_json(data)
                except Exception as exc:
                    logger.exception("Device event handling failed")
                    with contextlib.suppress(Exception):
                        await session.send({"type": "error", "message": str(exc)})
        except WebSocketDisconnect:
            pass
        finally:
            session.closing = True
            session.collecting = False
            if runtime.voice_sessions.get(session.device_id) is session:  # a reconnect may already have replaced it
                del runtime.voice_sessions[session.device_id]
                DEVICES.forget(session.device_id)
            runtime.hub.remove(ws)
            if runtime.wake_lab.feeding(session.device_id):
                runtime.wake_lab.stop()  # the lab replaces the wake detector; never leave it armed for a gone device
            with contextlib.suppress(Exception):
                await session.cancel_inflight(next_phase="idle", send_state=False)

    @app.websocket("/ws/enrollment")
    async def websocket_enrollment(ws: WebSocket) -> None:
        if not _ws_allowed(ws):
            await ws.close(code=1008)
            return
        await ws.accept()
        handle = runtime.hub.add(ws, kind="enroll")
        session = EnrollmentSocketSession(handle, runtime)
        await session.send({"type": "enrollment_ready", "wakeword": runtime.audio.wake_status()})
        try:
            while True:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if msg.get("bytes") is not None:
                    await session.on_pcm(msg["bytes"])
                    continue
                raw_text = msg.get("text")
                if not raw_text:
                    continue
                try:
                    data = json.loads(raw_text)
                except json.JSONDecodeError:
                    await session.send({"type": "error", "message": "Invalid JSON frame"})
                    continue
                await session.handle_json(data)
        except WebSocketDisconnect:
            pass
        finally:
            runtime.hub.remove(ws)

    if DEV_MODE:
        runtime.llm.blocked = "AI is switched off on this dev instance."
        register_dev_routes(app, runtime, _CARD_DEFAULTS)

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    return app


app = create_app(preload_stt=not DEV_MODE)

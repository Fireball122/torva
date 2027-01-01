"""Fluid pipeline: stage timings, spoken filler, question follow-up, wake-verify skip and graceful degradation."""
from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastapi.testclient import TestClient

import server.main as main_mod
from server.audio_pipeline import AudioPipeline
from server.config import Settings
from server.interaction_log import CURRENT_TURN, fold, summarize
from server.llm import LLMBrain
from server.personas import PERSONA
from server.tool_loader import ToolRegistry
from server.tts import wrap_pcm_as_wav
from server.ui_bus import CURRENT_DEVICE


class _Log:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def write(self, event: dict[str, Any]) -> None:
        self.events.append(event)


def test_stage_events_fold_into_turn_and_summary() -> None:
    from server.interaction_log import Turn

    log = _Log()
    turn = Turn(log, "t1", 0.0)  # type: ignore[arg-type]
    turn.stage("routed")
    turn.stage("first_token")
    assert [e["name"] for e in log.events] == ["routed", "first_token"]
    events = [{"ev": "start", "turn": "t1", "t": 1.0, "text": "hi"}] + [dict(e, t=1.0) for e in log.events]
    turns = fold(events)
    assert set(turns[0]["stages"]) == {"routed", "first_token"}
    summary = summarize(turns, [])
    assert set(summary["stage_p50"]) == {"routed", "first_token"} and set(summary["stage_p90"]) == {"routed", "first_token"}


@pytest.mark.parametrize(
    "skip,score,enabled,expected",
    [(0.0, 0.99, True, True), (0.9, 0.8, True, True), (0.9, 0.95, True, False), (0.0, 0.5, False, False)],
)
def test_wake_needs_verify(skip: float, score: float, enabled: bool, expected: bool) -> None:
    pipe = AudioPipeline.__new__(AudioPipeline)
    pipe.wake_verify_enabled = enabled
    pipe.wake_phrase = "torva"
    pipe.wake_verify_skip_above = skip
    assert pipe.wake_needs_verify(score) is expected


def test_wake_needs_verify_requires_phrase() -> None:
    pipe = AudioPipeline.__new__(AudioPipeline)
    pipe.wake_verify_enabled, pipe.wake_phrase, pipe.wake_verify_skip_above = True, "", 0.0
    assert pipe.wake_needs_verify(0.1) is False


class _Audio:
    wav_bytes = wrap_pcm_as_wav(b"\x00\x00" * 240, sample_rate=24000)
    backend = "stub"
    sample_rate = 24000
    whisper = False
    volume_scale = 1.0


def _install(runtime: Any, delay: float, reply: str) -> None:
    async def synth(text: str, whisper_mode: bool = False, voice: Any = None, speed: Any = None) -> Any:
        return _Audio()

    async def run_turn(text, history, on_sentence, on_telemetry, cancel_event, escalate_note=None, on_escalate=None, if_unavailable=""):
        await asyncio.sleep(delay)
        await on_sentence(reply)
        return reply

    runtime.audio.synthesize = synth
    runtime.llm.run_turn = run_turn


def _collect(ws: Any, until: str = "tts_done") -> list[dict[str, Any]]:
    frames = []
    for _ in range(40):
        msg = ws.receive_json()
        frames.append(msg)
        if msg["type"] == until:
            break
    return frames


def test_filler_spoken_when_model_is_slow(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main_mod, "FILLER_AFTER_S", 0.1)
    with TestClient(main_mod.create_app(preload_stt=False)) as client:
        _install(client.app.state.runtime, 0.5, "Hello there.")
        with client.websocket_connect("/ws/device?device_id=t1") as ws:
            assert ws.receive_json()["type"] == "init"
            ws.send_json({"type": "text_query", "text": "tell me something"})
            chunks = [f for f in _collect(ws) if f["type"] == "tts_chunk"]
    assert chunks[0].get("filler") is True and chunks[0]["audio_b64"]
    assert chunks[0]["text"] in PERSONA.get("relaxed").filler_lines
    assert any(not c.get("filler") and c["text"] == "Hello there." for c in chunks[1:])


def test_no_filler_when_model_is_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main_mod, "FILLER_AFTER_S", 0.3)
    with TestClient(main_mod.create_app(preload_stt=False)) as client:
        _install(client.app.state.runtime, 0.0, "Hello there.")
        with client.websocket_connect("/ws/device?device_id=t1") as ws:
            ws.receive_json()
            ws.send_json({"type": "text_query", "text": "tell me something"})
            chunks = [f for f in _collect(ws) if f["type"] == "tts_chunk"]
    assert chunks and not any(c.get("filler") for c in chunks)


def test_question_reply_keeps_the_mic_open() -> None:
    with TestClient(main_mod.create_app(preload_stt=False)) as client:
        _install(client.app.state.runtime, 0.0, "Want a hand with that?")
        with client.websocket_connect("/ws/device?device_id=t1") as ws:
            ws.receive_json()
            ws.send_json({"type": "text_query", "text": "tell me something"})
            done = [f for f in _collect(ws) if f["type"] == "tts_done"][0]
    assert done["follow_up"] is True


def _brain(endpoints: list[dict[str, Any]], available: bool = True) -> LLMBrain:
    brain = LLMBrain(Settings(), ToolRegistry(Settings()))

    async def ok(self: Any, ep: Any) -> bool:
        return available

    async def prompt(self: Any) -> str:
        return "SYSTEM"

    brain._endpoint_available = ok.__get__(brain)  # type: ignore[method-assign]
    brain._system_prompt = prompt.__get__(brain)  # type: ignore[method-assign]
    brain._endpoint_specs = lambda: endpoints  # type: ignore[method-assign]
    return brain


async def _noop(*_a: Any, **_k: Any) -> None:
    return None


@pytest.mark.asyncio
async def test_degraded_line_when_every_endpoint_is_down() -> None:
    brain = _brain([{"base_url": "http://x", "model": "m"}], available=False)
    spoken: list[str] = []

    async def on_sentence(s: str) -> None:
        spoken.append(s)

    token = CURRENT_DEVICE.set("echo-show-5")
    try:
        out = await brain.run_turn("hi", [], on_sentence, _noop, asyncio.Event())
    finally:
        CURRENT_DEVICE.reset(token)
    assert out == spoken[0] and out in PERSONA.get(PERSONA.active_id("echo-show-5")).degraded_lines


@pytest.mark.asyncio
async def test_cloud_fallback_is_noted_on_the_turn() -> None:
    brain = _brain([{"base_url": "http://cloud", "model": "m", "cloud": True, "name": "gemini"}])

    async def fake_stream(self: Any, endpoint, messages, on_token, cancel_event, max_tokens=None, think=False):
        return "Fine.", []

    brain._stream_once = fake_stream.__get__(brain)  # type: ignore[method-assign]
    log = _Log()
    from server.interaction_log import Turn

    token = CURRENT_TURN.set(Turn(log, "t9", 0.0))  # type: ignore[arg-type]
    try:
        await brain.run_turn("hi", [], _noop, _noop, asyncio.Event())
    finally:
        CURRENT_TURN.reset(token)
    assert any(e["ev"] == "note" and "cloud fallback used: gemini" in e["text"] for e in log.events)

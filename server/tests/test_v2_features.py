"""Tests for Alexa-parity features: briefing, search, reminders firing, VAD, device WS."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from server.audio_pipeline import FRAME_BYTES, DeviceWakeRunner
from server.config import Settings
from server.router import try_route
from server.timers import TimerManager
from server.tools import briefing as briefing_tool
from server.tools import lists as lists_tool
from server.tools import search as search_tool
from server.tools import timers as timers_tool
from server.wakeword_enroller import VadSlicer, normalize_phrase, phrase_similarity, slugify_phrase


@pytest.mark.asyncio
async def test_router_briefing_search_snooze_alarm_repeat_and_sleep() -> None:
    """New deterministic intents route locally under 15 ms without any sports tool."""
    mgr = TimerManager()
    t0 = time.perf_counter()
    brief = await try_route("good morning", mgr)
    assert brief is not None and brief.tool_call == {"name": "briefing", "args": {"action": "get"}}
    assert (time.perf_counter() - t0) * 1000 < 15

    snooze = await try_route("snooze 5 minutes", mgr)
    assert snooze is not None and snooze.tool_call["name"] == "timers"
    assert snooze.tool_call["args"]["seconds"] == 300

    daily = await try_route("set an alarm for 7:30 am every day", mgr)
    assert daily is not None and daily.intent == "set_alarm" and "every day" in daily.reply
    alarms = mgr.list_active(kind="alarm")
    assert len(alarms) == 1 and alarms[0]["repeat_daily"] is True

    lookup = await try_route("search for the tallest mountain in Colorado", mgr)
    assert lookup is not None and lookup.tool_call == {"name": "search", "args": {"query": "the tallest mountain in Colorado"}}

    night = await try_route("good night", mgr)
    assert night is not None and night.extra.get("sleep") is True

    # No baked-in sports routing: open-ended sports questions go to the LLM tier.
    assert await try_route("who won the basketball game last night", mgr) is None
    assert await try_route("what is the GPU temperature on homeserver right now?", mgr) is None


@pytest.mark.asyncio
async def test_reminders_create_and_cancel_timers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Adding a timed reminder schedules a firing entry; completing it cancels the entry."""
    monkeypatch.setenv("TORVA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TORVA_WAKEWORD_DIR", str(tmp_path / "wakeword"))
    fired: list = []

    async def on_fire(entry) -> None:
        fired.append(entry)

    mgr = TimerManager(on_fire=on_fire)
    timers_tool.register_manager(mgr)

    res = await lists_tool.run({"action": "add_reminder", "title": "take out trash", "due": "in 2 hours"}, Settings())
    assert res["card"]["type"] == "lists"
    entries = mgr.list_active(kind="reminder")
    assert len(entries) == 1 and entries[0]["label"] == "take out trash"
    buckets = res["card"]["reminders"]["today"] + res["card"]["reminders"]["upcoming"]
    reminder = next(r for r in buckets if r["title"] == "take out trash")

    # Simulate the scheduled time arriving.
    timer_id = entries[0]["id"]
    mgr._entries[timer_id].fire_at = time.time() - 1.0
    expired = await mgr.check_expired()
    assert len(expired) == 1 and expired[0].kind == "reminder"
    assert len(fired) == 1

    completed_id = lists_tool.mark_reminder_complete_by_timer(timer_id)
    assert completed_id == reminder["id"]
    state = await lists_tool.run({"action": "list"}, Settings())
    assert state["card"]["reminders"]["today"] == []
    assert any(r["title"] == "take out trash" for r in state["card"]["reminders"]["completed"])

    # Completing a still-scheduled reminder cancels its timer entry.
    res2 = await lists_tool.run({"action": "add_reminder", "title": "call dentist", "due": "in 1 hour"}, Settings())
    assert len(mgr.list_active(kind="reminder")) == 1
    buckets2 = res2["card"]["reminders"]["today"] + res2["card"]["reminders"]["upcoming"]
    item = next(r for r in buckets2 if r["title"] == "call dentist")
    await lists_tool.run({"action": "complete_reminder", "item_id": item["id"]}, Settings())
    assert mgr.list_active(kind="reminder") == []


@pytest.mark.asyncio
async def test_search_tool_with_mock_http(monkeypatch: pytest.MonkeyPatch) -> None:
    """Wikipedia + DuckDuckGo responses compose into a rich search card."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/search/page"):
            return httpx.Response(
                200,
                json={
                    "pages": [
                        {
                            "key": "Mount_Elbert",
                            "title": "Mount Elbert",
                            "description": "Mountain in Colorado",
                            "excerpt": "Mount Elbert is a mountain in Colorado.",
                        }
                    ]
                },
            )
        if request.url.path.endswith("/page/Mount_Elbert"):
            return httpx.Response(
                200,
                json={
                    "key": "Mount_Elbert",
                    "title": "Mount Elbert",
                    "source": (
                        "{{Short description|Mountain in Colorado}}\n{{Infobox mountain\n| name = Elbert\n}}\n"
                        "'''Mount Elbert''' is the highest mountain in Colorado's Sawatch Range. "
                        "It rises to an elevation of 14,440 feet and is a popular hike in the area."
                    ),
                },
            )
        if "duckduckgo" in str(request.url):
            return httpx.Response(200, json={"AbstractText": "", "RelatedTopics": []})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    orig = httpx.AsyncClient

    def mock_client(*args, **kwargs):
        kwargs["transport"] = transport
        return orig(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_client)
    res = await search_tool.run({"query": "Mount Elbert"}, Settings())
    card = res["card"]
    assert card["type"] == "search" and card["found"] is True
    assert "highest mountain" in res["summary"]
    assert card["sources"][0]["name"] == "Wikipedia"


@pytest.mark.asyncio
async def test_briefing_tool_composes_weather_lists_timers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Briefing combines live weather summary, today's reminders, and active timers."""
    monkeypatch.setenv("TORVA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TORVA_WAKEWORD_DIR", str(tmp_path / "wakeword"))
    timers_tool.register_manager(TimerManager())

    async def fake_weather(args, settings):
        return {
            "summary": "Sunny",
            "card": {
                "type": "weather",
                "temperature": 34,
                "unit": "F",
                "condition": "Clear sky",
                "location": "Denver, CO",
                "high": 41,
                "low": 22,
                "precip_chance": 5,
                "daily": [{"day": "Today"}, {"day": "Tue", "precip": 10}],
            },
        }

    monkeypatch.setattr(briefing_tool.weather_tool, "run", fake_weather)
    await lists_tool.run({"action": "add_reminder", "title": "water plants", "due": "today"}, Settings())
    res = await briefing_tool.run({}, Settings())
    card = res["card"]
    assert card["type"] == "briefing"
    assert card["weather"]["temperature"] == 34
    assert any(r["title"] == "water plants" for r in card["lists"]["reminders"]["today"])
    assert "34 degrees" in res["summary"] and "water plants" in res["summary"]


def test_device_wake_runner_detects_without_deadlock() -> None:
    """Wake detection resets the streaming buffer under the lock without self-deadlocking."""

    class FakeWake:
        loaded = True
        threshold = 0.5
        phrase = "hey torva"
        last_detect_at = 0.0

        def __init__(self) -> None:
            self.resets = 0

        def predict(self, frame: bytes) -> float:
            return 0.99

        def reset(self) -> None:
            self.resets += 1

    pipeline = SimpleNamespace(wake_model_path=None, wake_phrase="", wake_threshold=0.5, wake_cooldown_ms=100, wake_patience=1)
    runner = DeviceWakeRunner(pipeline, "test-device")  # type: ignore[arg-type]
    fake = FakeWake()
    runner.wake = fake  # type: ignore[assignment]
    result: list[object] = []

    def detect() -> None:
        result.append(runner.feed(b"\x00\x00" * (FRAME_BYTES // 2)))

    thread = threading.Thread(target=detect, daemon=True)
    thread.start()
    thread.join(timeout=1.5)
    assert not thread.is_alive(), "wake detection deadlocked while resetting the stream"
    assert result and isinstance(result[0], dict) and result[0]["score"] == 0.99
    assert fake.resets >= 1


@pytest.mark.asyncio
async def test_timer_monitor_survives_failing_callback() -> None:
    """A failing timer callback must not kill the background timer monitor."""
    calls: list[str] = []

    async def on_fire(entry) -> None:
        calls.append(entry.id)
        if len(calls) == 1:
            raise RuntimeError("boom")

    mgr = TimerManager(on_fire=on_fire)
    mgr.start()
    try:
        first = await mgr.add_timer(60, "first")
        mgr._entries[first.id].fire_at = time.time() - 1.0
        await asyncio.sleep(0.75)
        second = await mgr.add_timer(60, "second")
        mgr._entries[second.id].fire_at = time.time() - 1.0
        await asyncio.sleep(0.75)
        assert len(calls) >= 2
    finally:
        await mgr.stop()


def test_vad_slicer_and_phrase_helpers() -> None:
    """VAD/energy fallback slicer emits a clip; phrase normalization is stable."""
    slicer = VadSlicer(frame_ms=30, aggressiveness=0, min_speech_ms=90, max_speech_ms=1000, trailing_silence_ms=90)
    slicer._vad = None  # use deterministic energy gate in unit tests
    t = np.arange(int(16000 * 0.45)) / 16000.0
    speech = (np.sin(2 * np.pi * 300 * t) * 9000).astype(np.int16).tobytes()
    silence = np.zeros(int(16000 * 0.4), dtype=np.int16).tobytes()
    clips = slicer.process(speech + silence)
    assert len(clips) >= 1
    assert len(clips[0]) >= int(16000 * 0.2) * 2

    assert normalize_phrase("  Okay, Sunshine! ") == "okay sunshine"
    assert slugify_phrase("Okay, Sunshine!") == "okay_sunshine"
    assert phrase_similarity("okay sunshine", "Okay sunshine!") == 1.0


def test_device_websocket_timer_turn(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The Echo Show device socket streams init, runs a fast timer turn, and emits TTS chunks."""
    monkeypatch.setenv("TORVA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TORVA_WAKEWORD_DIR", str(tmp_path / "wakeword"))
    from server.app import create_app

    settings = Settings(wyoming_piper_host="", kokoro_base_url="")
    app = create_app(settings=settings, preload_stt=False)
    with TestClient(app) as client:
        status = client.get("/api/wakeword/status")
        assert status.status_code == 200 and status.json()["enabled"] is True  # the wake word that ships with Torva
        with client.websocket_connect("/ws/device?device_id=test-echo") as ws:
            init = ws.receive_json()
            assert init["type"] == "init"
            assert init["config"]["sample_rate"] == 16000
            assert "wakeword" in init
            # Silence frames should be accepted without crashing.
            ws.send_bytes(b"\x00" * 640)
            ws.send_json({"type": "text_query", "text": "set a 30 second timer for tea"})
            seen = []
            for _ in range(12):
                msg = ws.receive_json()
                seen.append(msg["type"])
                if msg["type"] == "tts_done":
                    break
            assert "transcript" in seen
            assert "telemetry" in seen
            assert "tts_chunk" in seen
            assert "tts_done" in seen
        card = client.get("/api/cards/timer")
        assert card.status_code == 200
        assert card.json()["card"]["type"] == "timer"
        res = client.post("/api/tools/timers", json={"action": "cancel", "label": "Tea"})
        assert res.status_code == 200

"""Tests for Torva v3.0: whisper DSP, fast-ack agent jobs, offline degradation, DB migration."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path

import httpx
import numpy as np
import pytest
from scipy.signal import butter, sosfilt

from server.agent_jobs import AgentJobManager
from server.config import Settings
from server.router import estimate_steps, fast_ack_for, is_multi_step_request
from server.timers import TimerManager
from server.tools import home_assistant as ha_tool
from server.tools import media_grabber
from server.tools import timers as timers_tool
from server.whisper_detect import detect_whisper, whisperize_wav


def _synthetic_voiced(seconds: float = 1.5, sr: int = 16000) -> np.ndarray:
    """Formant-shaped glottal pulse train (voiced, pitched synthetic speech)."""
    t = np.arange(int(sr * seconds)) / sr
    src = np.zeros_like(t)
    src[::88] = 1.0
    src = sosfilt(butter(2, [220, 2800], btype="band", fs=sr, output="sos"), src)
    src = sosfilt(butter(2, [300, 3500], btype="band", fs=sr, output="sos"), src)
    rng = np.random.default_rng(2)
    voiced = src / max(1e-6, float(np.max(np.abs(src)))) * 0.8 + rng.normal(0, 0.003, len(t))
    return voiced.astype(np.float32)


def test_detect_whisper_voiced_vs_whispered_and_whisperize_integrity() -> None:
    """Voiced speech is not whispered; LPC noise-excited output is detected and intact."""
    sr = 16000
    voiced = _synthetic_voiced(1.5, sr)
    voiced_pcm = (np.clip(voiced, -1, 1) * 32767).astype(np.int16)
    t0 = time.perf_counter()
    voiced_res = detect_whisper(voiced_pcm, sample_rate=sr, room_rms=0.005)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 10.0
    assert voiced_res["is_whisper"] is False
    assert voiced_res["voicing_ratio"] > 0.35
    assert voiced_res["confidence"] < 0.55

    # Resample the synthetic utterance to Kokoro's 24 kHz output rate and whisperize.
    t24 = np.arange(int(24000 * 1.5)) / 24000
    v24 = np.interp(t24, np.arange(len(voiced)) / sr, voiced).astype(np.float32)
    whispered = whisperize_wav(v24, sr=24000)
    assert whispered.dtype == np.float32
    assert whispered.shape == v24.shape
    assert np.isfinite(whispered).all()
    assert float(np.max(np.abs(whispered))) <= 0.98
    assert float(np.sqrt(np.mean(whispered * whispered))) < float(np.sqrt(np.mean(v24 * v24)))

    # Detect the whisperized output as a whisper at 16 kHz.
    whisper_16k = np.interp(
        np.arange(int(sr * 1.5)) / sr,
        np.arange(len(whispered)) / 24000,
        whispered,
    ).astype(np.float32)
    whisper_res = detect_whisper((np.clip(whisper_16k, -1, 1) * 32767).astype(np.int16), sample_rate=sr, room_rms=0.005)
    assert whisper_res["is_whisper"] is True
    assert whisper_res["confidence"] >= whisper_res["threshold"]
    assert whisper_res["voicing_ratio"] < 0.24

    # Night context lowers the decision threshold slightly.
    night_res = detect_whisper(voiced_pcm, sample_rate=sr, room_rms=0.005, night_hint=True, lux=2.0)
    assert night_res["threshold"] < voiced_res["threshold"]


def test_timers_db_migration_volume_ascending_media(tmp_path: Path) -> None:
    """Old timers.db schema auto-migrates and persists volume/ascending/media_json."""
    db_path = tmp_path / "timers.db"
    future = time.time() + 3600
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE timers (
                id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                label TEXT NOT NULL,
                total_seconds INTEGER NOT NULL,
                fire_at REAL NOT NULL,
                created_at REAL NOT NULL,
                repeat_daily INTEGER NOT NULL DEFAULT 0,
                reminder_id INTEGER
            )
            """
        )
        conn.execute(
            "INSERT INTO timers (id, kind, label, total_seconds, fire_at, created_at, repeat_daily) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("old1", "timer", "Legacy", 3600, future, time.time(), 0),
        )
        conn.commit()

    mgr = TimerManager(db_path=db_path)
    with sqlite3.connect(db_path) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(timers)").fetchall()}
    for expected in ("volume_level", "ascending", "ascending_start", "ascending_max", "ascending_step_sec", "media_json"):
        assert expected in cols
    assert any(t["id"] == "old1" for t in mgr.list_active())

    media = {"type": "jellyfin_item", "item_id": "abc123", "title": "Come Together", "cache_url": "/api/music/cache/abc123"}
    entry = asyncio.run(
        mgr.add_alarm(
            6,
            30,
            label="Wake",
            volume_level=5,
            ascending=True,
            ascending_start=2,
            ascending_max=9,
            ascending_step_sec=60,
            media=media,
        )
    )
    assert entry.volume_level == 5 and entry.ascending is True
    assert entry.media and entry.media["cache_url"] == "/api/music/cache/abc123"

    reloaded = TimerManager(db_path=db_path)
    alarms = reloaded.list_active(kind="alarm")
    assert len(alarms) == 1
    alarm = alarms[0]
    assert alarm["volume_level"] == 5
    assert alarm["ascending"] is True
    assert alarm["ascending_start"] == 2 and alarm["ascending_max"] == 9
    assert alarm["ascending_step_sec"] == 60
    assert alarm["media"]["item_id"] == "abc123"
    assert "Come Together" in (alarm["media_json"] or "")


class _FakeRegistry:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def execute(self, name: str, args: dict | None = None) -> dict:
        self.calls.append((name, dict(args or {})))
        if name == "media_grabber":
            return {
                "ok": True,
                "item_id": "jf-abc",
                "title": "Come Together",
                "artist": "Imagine Dragons",
                "playlist_name": "Torva Downloads",
                "playlist_id": "pl-1",
                "cache_url": "/api/music/cache/jf-abc",
                "summary": "Downloaded Come Together to Jellyfin.",
                "data": {"item_id": "jf-abc", "cache_url": "/api/music/cache/jf-abc"},
            }
        if name == "timers":
            return {
                "ok": True,
                "summary": "Alarm set.",
                "data": {"alarm": dict(args or {})},
                "card": {"type": "timer", "alarms": [dict(args or {})]},
            }
        if name == "home_assistant":
            return {
                "ok": True,
                "summary": "Turned off 1 light in bedroom.",
                "data": {"area": "bedroom", "operation": "turn_off", "count": 1},
                "telemetry": {"title": "Home Assistant", "subtitle": "bedroom", "status": "ok", "metrics": []},
            }
        return {"ok": True, "summary": f"{name} done."}


class _ScriptedLLM:
    """LLM stub that inspects structured tool results and issues a dependency chain."""

    def __init__(self) -> None:
        self.round = 0
        self.tool_contents: list[str] = []

    async def _system_prompt(self) -> str:
        return "You are Torva."

    async def chat_once(self, messages: list[dict], *, max_tokens: int = 320, cancel_event=None):
        self.round += 1
        tool_msgs = [m.get("content", "") for m in messages if m.get("role") == "tool"]
        self.tool_contents = tool_msgs
        if self.round == 1:
            return "", [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "media_grabber", "arguments": json.dumps({"query": "Come Together Imagine Dragons"})},
                }
            ]
        if self.round == 2:
            assert "jf-abc" in (tool_msgs[-1] if tool_msgs else "")
            return "", [
                {
                    "id": "c2",
                    "type": "function",
                    "function": {
                        "name": "timers",
                        "arguments": json.dumps(
                            {
                                "action": "set_alarm",
                                "hour": 6,
                                "minute": 30,
                                "volume_level": 5,
                                "media_type": "jellyfin_item",
                                "media_item_id": "jf-abc",
                            }
                        ),
                    },
                }
            ]
        if self.round == 3:
            assert "jf-abc" in (tool_msgs[-1] if tool_msgs else "")
            return "", [
                {
                    "id": "c3",
                    "type": "function",
                    "function": {
                        "name": "timers",
                        "arguments": json.dumps(
                            {
                                "action": "set_alarm",
                                "hour": 6,
                                "minute": 45,
                                "ascending": True,
                                "ascending_start": 2,
                                "ascending_max": 9,
                                "ascending_step_sec": 60,
                                "media_type": "jellyfin_playlist",
                                "media_query": "Come Together Imagine Dragons",
                            }
                        ),
                    },
                }
            ]
        if self.round == 4:
            return "", [
                {
                    "id": "c4",
                    "type": "function",
                    "function": {
                        "name": "home_assistant",
                        "arguments": json.dumps(
                            {"action": "area_action", "area": "bedroom", "domain": "light", "operation": "turn_off"}
                        ),
                    },
                }
            ]
        return "Done. The track is in Jellyfin, both alarms are set, and the bedroom lights are off.", []


@pytest.mark.asyncio
async def test_fast_ack_agent_job_dependency_chain() -> None:
    """Compound prompt triages to async job; structured item_id flows into both alarms."""
    prompt = (
        "download come together by imagine dragons and set an alarm for 6:30 with volume 5 "
        "and another alarm at 6:45 with ascending volume and turn off the bedroom lights"
    )
    assert is_multi_step_request(prompt) is True
    assert estimate_steps(prompt) >= 4
    assert fast_ack_for(prompt).startswith("On it.")

    registry = _FakeRegistry()
    llm = _ScriptedLLM()
    manager = AgentJobManager(Settings(), registry, llm, max_tool_calls=8)
    steps: list[dict] = []
    cards: list[dict] = []
    done_events: list[dict] = []
    spoken: list[tuple[str, bool, bool]] = []

    async def on_step(payload: dict) -> None:
        steps.append(payload)

    async def on_card(card: dict) -> None:
        cards.append(card)

    async def on_done(payload: dict) -> None:
        done_events.append(payload)

    async def on_speak(text: str, whisper: bool, follow_up: bool) -> None:
        spoken.append((text, whisper, follow_up))

    job = manager.start_job(
        prompt,
        whisper_mode=False,
        estimated_steps=estimate_steps(prompt),
        on_step=on_step,
        on_card=on_card,
        on_done=on_done,
        on_speak=on_speak,
    )
    assert job.task is not None
    await job.task

    assert job.status == "done"
    names = [name for name, _ in registry.calls]
    assert names == ["media_grabber", "timers", "timers", "home_assistant"]
    assert registry.calls[1][1]["media_item_id"] == "jf-abc"
    assert registry.calls[1][1]["volume_level"] == 5
    assert registry.calls[2][1]["ascending"] is True
    assert registry.calls[2][1]["ascending_start"] == 2 and registry.calls[2][1]["ascending_max"] == 9
    assert registry.calls[2][1]["ascending_step_sec"] == 60
    assert registry.calls[3][1] == {
        "action": "area_action",
        "area": "bedroom",
        "domain": "light",
        "operation": "turn_off",
    }
    assert len(steps) == 4
    assert [s["step"] for s in steps] == [1, 2, 3, 4]
    assert steps[0]["label"].startswith("Downloading")
    assert steps[1]["label"].startswith("Setting alarm")
    assert steps[2]["label"].startswith("Setting ascending alarm")
    assert cards and cards[0]["type"] == "timer"
    assert done_events and done_events[-1]["type"] == "agent_done" and done_events[-1]["status"] == "done"
    assert spoken and spoken[0][0].startswith("Done.") and spoken[0][1] is False


@pytest.mark.asyncio
async def test_offline_degradation_media_grabber_while_alarms_and_ha_succeed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Offline download returns offline=true while local timers and HA area lights still work."""
    async def _offline(force: bool = False) -> bool:
        return False

    monkeypatch.setattr(media_grabber, "check_internet", _offline)
    grab = await media_grabber.run({"query": "Come Together"}, Settings())
    assert grab["ok"] is False
    assert grab["offline"] is True
    assert "Internet is currently unavailable" in grab["error"]
    assert "local Jellyfin library playback still works" in grab["error"]

    mgr = TimerManager()
    timers_tool.register_manager(mgr)
    alarm_res = await timers_tool.run(
        {"action": "set_alarm", "hour": 6, "minute": 30, "volume_level": 5},
        Settings(),
    )
    alarm = alarm_res["data"]["alarm"]
    assert alarm["volume_level"] == 5
    assert len(mgr.list_active(kind="alarm")) == 1

    # Local Home Assistant area batch still succeeds (mock transport, no cloud).
    fake_registry = {
        "updated_at": time.time(),
        "areas": [{"area_id": "bedroom", "name": "Bedroom"}],
        "devices": [],
        "entities": {
            "light.bedroom": {
                "entity_id": "light.bedroom",
                "domain": "light",
                "name": "Bedroom Light",
                "state": "on",
                "unit": "",
                "area_id": "bedroom",
                "area_name": "Bedroom",
                "device_id": None,
                "platform": None,
                "disabled": False,
            }
        },
        "area_entities": {"bedroom": ["light.bedroom"]},
        "scenes": [],
        "scripts": [],
        "error": None,
    }
    monkeypatch.setattr(ha_tool, "_REGISTRY", fake_registry)
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=[])

    transport = httpx.MockTransport(handler)
    orig = httpx.AsyncClient

    def mock_client(*args, **kwargs):
        kwargs["transport"] = transport
        return orig(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_client)
    ha_res = await ha_tool.run(
        {"action": "area_action", "area": "bedroom", "domain": "light", "operation": "turn_off"},
        Settings(ha_url="http://mock-ha/api", ha_token="token"),
    )
    assert ha_res["telemetry"]["status"] == "ok"
    assert "1 light" in ha_res["summary"] and "Bedroom" in ha_res["summary"]
    assert captured and captured[-1].url.path == "/api/services/light/turn_off"
    assert json.loads(captured[-1].content.decode("utf-8")) == {"entity_id": ["light.bedroom"]}


@pytest.mark.asyncio
async def test_offline_agent_job_still_completes_local_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Agent loop continues after offline media_grabber and completes local alarm + HA steps."""
    async def _offline(force: bool = False) -> bool:
        return False

    monkeypatch.setattr(media_grabber, "check_internet", _offline)
    mgr = TimerManager()
    timers_tool.register_manager(mgr)

    class MixedRegistry:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def execute(self, name: str, args: dict | None = None) -> dict:
            args = args or {}
            self.calls.append(name)
            if name == "media_grabber":
                return await media_grabber.run(args, Settings())
            if name == "timers":
                return await timers_tool.run(args, Settings())
            if name == "home_assistant":
                return {"ok": True, "summary": "Turned off 1 light in bedroom.", "data": {"operation": "turn_off"}}
            return {"ok": True, "summary": "ok"}

    class OfflineLLM:
        def __init__(self) -> None:
            self.round = 0

        async def _system_prompt(self) -> str:
            return "You are Torva."

        async def chat_once(self, messages, *, max_tokens: int = 320, cancel_event=None):
            self.round += 1
            if self.round == 1:
                return "", [{"id": "o1", "type": "function", "function": {"name": "media_grabber", "arguments": json.dumps({"query": "Come Together"})}}]
            if self.round == 2:
                assert '"offline": true' in (messages[-1].get("content", ""))
                return "", [{"id": "o2", "type": "function", "function": {"name": "timers", "arguments": json.dumps({"action": "set_alarm", "hour": 6, "minute": 30, "volume_level": 5})}}]
            if self.round == 3:
                return "", [{"id": "o3", "type": "function", "function": {"name": "home_assistant", "arguments": json.dumps({"action": "area_action", "area": "bedroom", "domain": "light", "operation": "turn_off"})}}]
            return "Internet was unavailable so the download was skipped, but your alarm is set and the bedroom lights are off.", []

    registry = MixedRegistry()
    manager = AgentJobManager(Settings(), registry, OfflineLLM(), max_tool_calls=8)
    job = manager.start_job("download a track and set an alarm and turn off bedroom lights", estimated_steps=3)
    await job.task
    assert job.status == "done"
    assert registry.calls == ["media_grabber", "timers", "home_assistant"]
    assert len(mgr.list_active(kind="alarm")) == 1
    assert mgr.list_active(kind="alarm")[0]["volume_level"] == 5
    assert "Internet was unavailable" in job.summary

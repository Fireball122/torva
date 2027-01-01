"""Unit tests for fast deterministic (<5 ms) intent router and TimerManager."""

from __future__ import annotations

import time
import pytest

from server.router import try_route
from server.timers import TimerManager


@pytest.mark.asyncio
async def test_timer_set_check_cancel_and_latency() -> None:
    """Deterministic router creates, checks, and cancels timers under 5 ms."""
    mgr = TimerManager()

    t0 = time.perf_counter()
    res = await try_route("set a 5 minute timer for pasta", mgr)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert res is not None
    assert elapsed_ms < 5.0
    assert res.intent == "set_timer"
    assert "Pasta" in res.reply
    assert len(mgr.list_active(kind="timer")) == 1
    assert 295 <= mgr.list_active(kind="timer")[0]["remaining_seconds"] <= 300

    chk = await try_route("how much time is left", mgr)
    assert chk is not None
    assert chk.intent == "check_timers"
    assert "Pasta" in chk.reply

    cancel = await try_route("cancel the pasta timer", mgr)
    assert cancel is not None
    assert cancel.intent == "cancel_timer"
    assert len(mgr.list_active(kind="timer")) == 0


@pytest.mark.asyncio
async def test_alarm_volume_media_and_stop() -> None:
    """Router handles alarms, volume, media controls, and immediate stop."""
    mgr = TimerManager()

    alarm = await try_route("set an alarm for 7:30 am", mgr)
    assert alarm is not None and alarm.intent == "set_alarm"
    assert "7:30 AM" in alarm.reply
    assert len(mgr.list_active(kind="alarm")) == 1

    vol = await try_route("set volume to 65 percent", mgr)
    assert vol is not None and vol.device_action == {"action": "volume_set", "level": 65}

    up = await try_route("volume up", mgr)
    assert up is not None and up.device_action == {"action": "volume_delta", "delta": 15}

    pause = await try_route("pause music", mgr)
    assert pause is not None and pause.media_command == "Pause"

    skip = await try_route("skip", mgr)
    assert skip is not None and skip.media_command == "NextTrack"

    stop = await try_route("nevermind", mgr)
    assert stop is not None and stop.abort is True


@pytest.mark.asyncio
async def test_llm_fallthrough_under_5ms() -> None:
    """Open-ended questions fall through (return None) quickly."""
    mgr = TimerManager()
    t0 = time.perf_counter()
    res = await try_route("what is the GPU temperature on homeserver right now?", mgr)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert res is None
    assert elapsed_ms < 5.0

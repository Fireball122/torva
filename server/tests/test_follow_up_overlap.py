"""The follow-up listening window must open only after the display has finished speaking (no talking over Torva)."""
import asyncio
import base64
import io
import time
import wave
from types import SimpleNamespace

import pytest

import server.main as main_mod
from server.aec import AecConfig, AecManager


def _wav_b64(seconds: float, rate: int = 24000) -> str:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(rate * seconds))
    return base64.b64encode(buf.getvalue()).decode()


@pytest.mark.parametrize("enabled", [True, False])
def test_playback_clock_tracks_queued_speech_with_or_without_echo_cancellation(enabled: bool) -> None:
    aec = AecManager(AecConfig(enabled=enabled))
    t0 = 1000.0
    assert aec.playback_remaining("echo", t0) == 0.0
    # The server sends a long reply as several chunks, all at once, far ahead of playback.
    for _ in range(3):
        aec.on_outgoing("echo", {"type": "tts_chunk", "audio_b64": _wav_b64(2.0)}, t0)
    assert aec.playback_remaining("echo", t0) == pytest.approx(6.0, abs=0.05)
    assert aec.playback_remaining("echo", t0 + 4.5) == pytest.approx(1.5, abs=0.05)
    assert aec.playback_remaining("echo", t0 + 7.0) == 0.0
    assert aec.playback_remaining("kitchen", t0) == 0.0  # per device
    aec.on_outgoing("echo", {"type": "cancelled"}, t0 + 1.0)
    assert aec.playback_remaining("echo", t0 + 1.0) == 0.0


def _stub(remaining_seq: list[float], generation: int = 1):
    calls = {"n": 0}

    def remaining() -> float:
        calls["n"] += 1
        return remaining_seq[min(calls["n"] - 1, len(remaining_seq) - 1)]

    return SimpleNamespace(closing=False, generation_id=generation, _playback_remaining=remaining), calls


def test_follow_up_waits_for_the_speech_to_end(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main_mod, "FOLLOW_UP_TAIL_S", 0.05)
    stub, calls = _stub([0.3, 0.2, 0.1, 0.0])
    started = time.time()
    ok = asyncio.run(main_mod.UiSession._wait_for_playback_end(stub, 1))
    assert ok is True
    assert calls["n"] >= 4, "must keep checking until playback is really over"
    assert time.time() - started >= 0.2


def test_follow_up_opens_at_once_when_nothing_is_playing() -> None:
    stub, _ = _stub([0.0])
    started = time.time()
    assert asyncio.run(main_mod.UiSession._wait_for_playback_end(stub, 1)) is True
    assert time.time() - started < 0.1


def test_follow_up_is_dropped_when_the_turn_is_cancelled_while_waiting() -> None:
    stub, _ = _stub([5.0])

    async def run() -> bool:
        task = asyncio.create_task(main_mod.UiSession._wait_for_playback_end(stub, 1))
        await asyncio.sleep(0.3)
        stub.generation_id = 2  # the user said the wake word: cancel_inflight bumped the generation
        return await asyncio.wait_for(task, 2.0)

    assert asyncio.run(run()) is False


def test_a_stuck_clock_cannot_hold_the_window_forever(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main_mod, "FOLLOW_UP_MAX_WAIT_S", 0.3)
    monkeypatch.setattr(main_mod, "FOLLOW_UP_TAIL_S", 0.0)
    stub, _ = _stub([99.0])
    assert asyncio.run(asyncio.wait_for(main_mod.UiSession._wait_for_playback_end(stub, 1), 3.0)) is True

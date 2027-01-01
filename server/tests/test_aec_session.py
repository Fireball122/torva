"""Echo cancellation wired into the device websocket: mic path, outgoing audio, player reports, status, ducking."""
from __future__ import annotations

import base64
import io
import time
import wave
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient

import server.main as main_mod
from server.aec import AecConfig
from server.local_player import PLAYER

DEVICE = "t-aec"


def _wav(seconds: float = 1.0, rate: int = 24000, level: float = 0.3) -> bytes:
    t = np.arange(int(seconds * rate)) / rate
    pcm = (np.sin(2 * np.pi * 330 * t) * level * 32767).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


def _tts_frame(**extra: Any) -> dict[str, Any]:
    return {"type": "tts_chunk", "text": "hello", "seq": 1, "audio_b64": base64.b64encode(_wav()).decode(), **extra}


def _drain(ws: Any, until: str, limit: int = 40) -> list[dict[str, Any]]:
    frames = []
    for _ in range(limit):
        frame = ws.receive_json()
        frames.append(frame)
        if frame.get("type") == until:
            break
    return frames


@pytest.fixture()
def client():
    PLAYER.observers.clear()
    with TestClient(main_mod.create_app(preload_stt=False)) as c:
        c.app.state.runtime.audio.aec.fetch_track = None  # no Jellyfin in tests
        yield c
    PLAYER.observers.clear()


def test_player_observer_is_registered_by_the_pipeline(client: TestClient) -> None:
    aec = client.app.state.runtime.audio.aec
    assert PLAYER.observers["aec"] == aec.on_player_event


def test_mic_audio_goes_through_the_canceller_before_the_wake_detector(client: TestClient) -> None:
    runtime = client.app.state.runtime
    fed: list[bytes] = []
    runner = runtime.audio.get_runner(DEVICE)
    runner.feed = lambda pcm: fed.append(pcm) or None  # type: ignore[method-assign]
    seen: list[tuple[str, int]] = []

    def fake_process(device_id: str, pcm: bytes, now: float | None = None) -> bytes:
        seen.append((device_id, len(pcm)))
        return b"\x00\x00" * (len(pcm) // 2)  # silence: the mic was all echo

    runtime.audio.aec.process = fake_process  # type: ignore[method-assign]
    loud = (np.full(640, 8000, dtype=np.int16)).tobytes()
    with client.websocket_connect(f"/ws/device?device_id={DEVICE}") as ws:
        ws.receive_json()  # init
        ws.send_bytes(loud)
        frames = _drain(ws, "mic_rms")
    assert seen == [(DEVICE, len(loud))]
    assert fed == [b"\x00\x00" * 640]  # the detector saw the cleaned audio
    assert [f for f in frames if f["type"] == "mic_rms"][0]["rms"] > 0.2  # the level meter still reflects the raw mic


def test_a_partial_block_from_the_canceller_is_not_fed_downstream(client: TestClient) -> None:
    runtime = client.app.state.runtime
    fed: list[bytes] = []
    runtime.audio.get_runner(DEVICE).feed = lambda pcm: fed.append(pcm) or None  # type: ignore[method-assign]
    runtime.audio.aec.process = lambda *_a, **_k: b""  # type: ignore[method-assign]
    with client.websocket_connect(f"/ws/device?device_id={DEVICE}") as ws:
        ws.receive_json()
        ws.send_bytes(b"\x01\x00" * 100)
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] in {"mic_rms", "pong"}
    assert fed == []


def test_audio_sent_to_the_device_becomes_the_reference(client: TestClient) -> None:
    runtime = client.app.state.runtime
    aec = runtime.audio.aec
    with client.websocket_connect(f"/ws/device?device_id={DEVICE}") as ws:
        ws.receive_json()
        client.portal.call(runtime.hub.broadcast, _tts_frame(volume_scale=0.5), ("device",), None, DEVICE)
        assert ws.receive_json()["type"] == "tts_chunk"
        ref = aec._refs[DEVICE]
        now = time.time()
        assert ref.tts.active(now + 0.3)
        assert float(np.max(np.abs(ref.tts.render(now + 0.1, 3200)))) == pytest.approx(0.15, abs=0.02)
        client.portal.call(runtime.hub.broadcast, {"type": "cancelled", "generation_id": 1}, ("device",), None, DEVICE)
        assert ws.receive_json()["type"] == "cancelled"
        assert not ref.tts.active(time.time() + 0.3)


def test_the_wake_chime_is_part_of_the_reference_too(client: TestClient) -> None:
    runtime = client.app.state.runtime
    with client.websocket_connect(f"/ws/device?device_id={DEVICE}") as ws:
        ws.receive_json()
        client.portal.call(runtime.hub.broadcast, {"type": "wake", "audio_b64": base64.b64encode(_wav(0.3)).decode()}, ("device",), None, DEVICE)
        ws.receive_json()
        assert runtime.audio.aec._refs[DEVICE].tts.active(time.time() + 0.1)


def test_ui_player_reports_reach_the_canceller_with_the_device_id(client: TestClient) -> None:
    aec = client.app.state.runtime.audio.aec
    with client.websocket_connect("/ws?device_id=echo-show-5") as ui:
        ui.receive_json()
        ui.send_json({"type": "player_state", "item_id": "track-9", "title": "T", "kind": "audio", "status": "playing", "position": 12.5, "duration": 200})
        ui.send_json({"type": "ping"})
        assert ui.receive_json()["type"] == "pong"
    assert aec.music.item_id == "track-9"  # adopted: playing something the server had forgotten
    assert aec.music_target == "echo-show-5"
    assert aec.music.playing
    assert aec.music_playing("echo-show-5") and not aec.music_playing("phone-x")


def test_phase_frames_duck_the_music_reference_like_the_display(client: TestClient) -> None:
    runtime = client.app.state.runtime
    aec = runtime.audio.aec
    aec.music.on_load("t")
    aec.music.on_state({"status": "playing", "position": 0.0, "item_id": "t"}, time.time())
    with client.websocket_connect(f"/ws/device?device_id={DEVICE}") as ws:
        ws.receive_json()
        client.portal.call(runtime.hub.broadcast, {"type": "state", "mode": "awake", "phase": "listening"}, ("device",), None, DEVICE)
        ws.receive_json()
        assert aec.music._gain_to == pytest.approx(0.2)
        client.portal.call(runtime.hub.broadcast, {"type": "state", "mode": "home", "phase": "idle"}, ("device",), None, DEVICE)
        ws.receive_json()
        assert aec.music._gain_to == pytest.approx(1.0)


def test_status_is_exposed_in_health_and_wakeword_status(client: TestClient) -> None:
    runtime = client.app.state.runtime
    with client.websocket_connect(f"/ws/device?device_id={DEVICE}") as ws:
        ws.receive_json()
        ws.send_bytes(b"\x00\x00" * 640)
        _drain(ws, "mic_rms")
        health = client.get("/health").json()
        assert health["aec"]["enabled"] is True
        entry = health["aec"]["devices"][DEVICE]
        assert set(entry) >= {"active", "erle_db", "converged", "delay_ms"}
        status = client.get("/api/wakeword/status").json()
        assert status["runners"]["devices"][DEVICE]["aec"]["active"] is False
    assert runtime.audio.aec_status(DEVICE)["enabled"] is True


def test_aec_can_be_switched_off_by_config(client: TestClient) -> None:
    runtime = client.app.state.runtime
    runtime.audio.aec.cfg = AecConfig(enabled=False)
    pcm = b"\x07\x00" * 640
    assert runtime.audio.aec.process(DEVICE, pcm) is pcm


def test_wake_candidate_ducks_early_and_unducks_when_whisper_rejects_it(client: TestClient) -> None:
    """With early_duck on and music playing, a wake candidate ducks the display at once; a rejection restores it."""
    runtime = client.app.state.runtime
    aec = runtime.audio.aec
    aec.cfg = AecConfig(early_duck=True)
    aec.music.on_load("t")
    aec.music.on_state({"status": "playing", "position": 0.0, "item_id": "t"}, time.time())
    runtime.audio.wake_phrase, runtime.audio.wake_verify_enabled, runtime.audio.wake_verify_skip_above = "torva", True, 0.0

    async def banana(_clip: bytes, **_kw: Any) -> str:
        return "Banana."

    runtime.stt.transcribe = banana  # type: ignore[method-assign]
    runner = runtime.audio.get_runner(DEVICE)
    calls = {"n": 0}

    def detect(pcm: bytes) -> dict[str, Any] | None:
        calls["n"] += 1
        return {"score": 0.9, "pre_roll": b"\x00\x00" * 800} if calls["n"] == 1 else None

    runner.feed = detect  # type: ignore[method-assign]
    runtime.audio.aec.process = lambda _d, pcm, now=None: pcm  # type: ignore[method-assign]
    with client.websocket_connect("/ws?device_id=" + DEVICE) as ui, client.websocket_connect(f"/ws/device?device_id={DEVICE}") as dev:
        ui.receive_json()
        dev.receive_json()
        frame = (np.zeros(1280, dtype=np.int16)).tobytes()
        for _ in range(8):  # enough post-roll for the verification to start
            dev.send_bytes(frame)
        seen = []
        for _ in range(30):
            msg = ui.receive_json()
            seen.append(msg)
            if msg.get("type") == "duck" and msg.get("on") is False:
                break
    ducks = [m["on"] for m in seen if m.get("type") == "duck"]
    assert ducks == [True, False]

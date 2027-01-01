"""Software mute: the display's mute button silences that device's microphone path on the server too."""
from __future__ import annotations

import time

import numpy as np
import pytest
from fastapi.testclient import TestClient

import server.main as main_mod
from server.local_player import PLAYER

DEVICE = "t-mute"
LOUD = np.full(640, 8000, dtype=np.int16).tobytes()


@pytest.fixture()
def client():
    PLAYER.observers.clear()
    with TestClient(main_mod.create_app(preload_stt=False)) as c:
        c.app.state.runtime.audio.aec.fetch_track = None
        yield c
    PLAYER.observers.clear()


def _spy_runner(client: TestClient) -> list[bytes]:
    fed: list[bytes] = []
    runner = client.app.state.runtime.audio.get_runner(DEVICE)
    runner.feed = lambda pcm: fed.append(pcm) or None  # type: ignore[method-assign]
    return fed


def _next_of(ws, kind: str, limit: int = 12) -> dict:
    for _ in range(limit):
        frame = ws.receive_json()
        if frame.get("type") == kind:
            return frame
    raise AssertionError(f"no {kind} frame")


def test_muted_device_audio_never_reaches_the_wake_detector(client: TestClient) -> None:
    fed = _spy_runner(client)
    with client.websocket_connect(f"/ws?device_id={DEVICE}") as ui, client.websocket_connect(f"/ws/device?device_id={DEVICE}") as dev:
        ui.receive_json()  # init
        dev.receive_json()  # init

        dev.send_bytes(LOUD)
        _next_of(dev, "mic_rms")
        assert len(fed) == 1  # unmuted: audio flows

        ui.send_json({"type": "mute", "value": True})
        assert _next_of(ui, "mute")["value"] is True
        assert _next_of(dev, "mute")["value"] is True  # the device is told as well

        dev.send_bytes(LOUD)
        dev.send_json({"type": "ping"})
        _next_of(dev, "pong")
        assert len(fed) == 1  # muted: not fed

        ui.send_json({"type": "mute", "value": False})
        assert _next_of(ui, "mute")["value"] is False
        time.sleep(0.2)  # the device throttles mic_rms frames to one per 0.12 s
        dev.send_bytes(LOUD)
        _next_of(dev, "mic_rms")
        assert len(fed) == 2  # unmuted again


def test_mute_is_per_device(client: TestClient) -> None:
    fed = _spy_runner(client)
    with client.websocket_connect("/ws?device_id=other-display") as ui, client.websocket_connect(f"/ws/device?device_id={DEVICE}") as dev:
        ui.receive_json()
        dev.receive_json()
        ui.send_json({"type": "mute", "value": True})
        _next_of(ui, "mute")
        dev.send_bytes(LOUD)
        _next_of(dev, "mic_rms")
        assert len(fed) == 1  # a different display's mute does not silence this device


def test_new_connection_learns_the_current_mute_state(client: TestClient) -> None:
    with client.websocket_connect(f"/ws?device_id={DEVICE}") as ui:
        ui.receive_json()
        ui.send_json({"type": "mute", "value": True})
        _next_of(ui, "mute")
    with client.websocket_connect(f"/ws?device_id={DEVICE}") as ui2:
        init = ui2.receive_json()
        assert init["type"] == "init" and init.get("mic_muted") is True


def test_display_without_a_device_tag_cannot_mute_the_server(client: TestClient) -> None:
    with client.websocket_connect("/ws") as ui:
        ui.receive_json()
        ui.send_json({"type": "mute", "value": True})
        ui.send_json({"type": "ping"})
        assert _next_of(ui, "pong")
    assert client.app.state.runtime.muted_devices == set()

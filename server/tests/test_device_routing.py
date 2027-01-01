"""Device/room-scoped websocket routing: a browser preview must not steer the Echo, legacy setups unchanged."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from server.main import ConnectionHub, create_app
from server.ui_bus import ALL_DEVICES, CURRENT_DEVICE


class FakeWS:
    def __init__(self) -> None:
        self.frames: list[dict[str, Any]] = []

    async def send_json(self, payload: dict[str, Any]) -> None:
        self.frames.append(payload)


def _hub(**sockets: tuple[str, str | None]) -> tuple[ConnectionHub, dict[str, FakeWS]]:
    hub = ConnectionHub()
    fakes: dict[str, FakeWS] = {}
    for name, (kind, device_id) in sockets.items():
        fakes[name] = FakeWS()
        hub.add(fakes[name], kind=kind, device_id=device_id)  # type: ignore[arg-type]
    return hub, fakes


def _got(fakes: dict[str, FakeWS]) -> set[str]:
    return {n for n, f in fakes.items() if f.frames}


@pytest.mark.asyncio
async def test_default_is_everyone_when_nothing_is_scoped() -> None:
    hub, f = _hub(echo_ui=("ui", "echo-show-5"), tab=("ui", None), dev=("device", "echo-show-5"))
    await hub.broadcast({"type": "theme"}, kinds=("ui", "device"))
    assert _got(f) == {"echo_ui", "tab", "dev"}


@pytest.mark.asyncio
async def test_preview_tab_frames_stay_off_the_tagged_echo() -> None:
    hub, f = _hub(echo_ui=("ui", "echo-show-5"), tab=("ui", None), dev=("device", "echo-show-5"))
    await hub.broadcast({"type": "PLAYER"}, kinds=("ui", "device"), device_id=None)
    assert _got(f) == {"tab"}


@pytest.mark.asyncio
async def test_echo_frames_reach_echo_ui_and_device_not_the_preview_tab() -> None:
    hub, f = _hub(echo_ui=("ui", "echo-show-5"), tab=("ui", None), dev=("device", "echo-show-5"))
    await hub.broadcast({"type": "state"}, kinds=("ui", "device"), device_id="echo-show-5")
    assert _got(f) == {"echo_ui", "dev"}


@pytest.mark.asyncio
async def test_second_room_is_isolated_from_first() -> None:
    hub, f = _hub(
        echo_ui=("ui", "echo-show-5"),
        kitchen_ui=("ui", "kitchen"),
        echo_dev=("device", "echo-show-5"),
        kitchen_dev=("device", "kitchen"),
    )
    await hub.broadcast({"type": "open_card"}, kinds=("ui", "device"), device_id="kitchen")
    assert _got(f) == {"kitchen_ui", "kitchen_dev"}


@pytest.mark.asyncio
async def test_legacy_untagged_ui_stands_in_until_the_real_one_connects() -> None:
    # Old APK: the Echo's UI never sends device_id, only the device socket is tagged.
    hub, f = _hub(old_ui=("ui", None), dev=("device", "echo-show-5"))
    await hub.broadcast({"type": "card"}, kinds=("ui", "device"), device_id="echo-show-5")
    assert _got(f) == {"old_ui", "dev"}
    # An untagged origin with nothing tagged reaches everyone (no scoping to enforce).
    for fake in f.values():
        fake.frames.clear()
    await hub.broadcast({"type": "card"}, kinds=("ui", "device"), device_id=None)
    assert _got(f) == {"old_ui", "dev"}


@pytest.mark.asyncio
async def test_untagged_ui_stops_standing_in_once_a_tagged_ui_exists() -> None:
    hub, f = _hub(tab=("ui", None), echo_ui=("ui", "echo-show-5"), dev=("device", "echo-show-5"))
    await hub.broadcast({"type": "card"}, kinds=("ui", "device"), device_id="echo-show-5")
    assert "tab" not in _got(f)


@pytest.mark.asyncio
async def test_explicit_all_devices_overrides_turn_scope() -> None:
    hub, f = _hub(echo_ui=("ui", "echo-show-5"), tab=("ui", None))
    token = CURRENT_DEVICE.set(None)  # inside a preview turn...
    try:
        await hub.broadcast({"type": "theme"}, kinds=("ui",), device_id=ALL_DEVICES)  # ...theme is still global
        assert _got(f) == {"echo_ui", "tab"}
        for fake in f.values():
            fake.frames.clear()
        await hub.broadcast({"type": "PLAYER"}, kinds=("ui",))  # default follows the turn context
        assert _got(f) == {"tab"}
    finally:
        CURRENT_DEVICE.reset(token)


def test_ui_socket_device_id_query_is_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    with TestClient(create_app(preload_stt=False)) as client:
        runtime = client.app.state.runtime if hasattr(client.app.state, "runtime") else None
        with client.websocket_connect("/ws?device_id=echo-show-5") as tagged, client.websocket_connect("/ws") as plain:
            assert tagged.receive_json()["type"] == "init"
            assert plain.receive_json()["type"] == "init"
            if runtime is not None:
                assert runtime.hub.ui_devices() == ["echo-show-5"]

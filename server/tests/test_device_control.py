"""The display as a device: what it reports, what it may be told, and how it gets its updates."""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from server import main as main_module
from server.action_safety import assess_action
from server.config import Settings
from server.device_control import Devices, published_app
from server.main import create_app
from server.router import try_route
from server.timers import TimerManager
from server.tools import device as device_tool
from server.ui_bus import CURRENT_DEVICE

ECHO = "echo-show-5"
INFO = {"app_version": "1.8", "app_code": 9, "owner": True, "wifi_rssi": -55, "wifi_mhz": 5180, "wifi_ssid": "Home"}


def _publish(directory: Path, code: int = 10, name: str = "1.9") -> bytes:
    apk = b"PK fake apk"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "torva.apk").write_bytes(apk)
    meta = {"version_code": code, "version_name": name, "sha256": hashlib.sha256(apk).hexdigest(), "size": len(apk)}
    (directory / "torva.json").write_text(json.dumps(meta))
    return apk


class Rig:
    def __init__(self) -> None:
        self.online = [ECHO]
        self.drops = {ECHO: 0}
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.timers = TimerManager()
        self.devices = Devices()
        self.devices.attach(self._send, lambda: self.online, self.drops.__getitem__, self.timers)

    async def _send(self, frame: dict[str, Any], device_id: str) -> None:
        assert frame["type"] == "device_action"
        self.sent.append((device_id, frame["action"]))

    async def ask(self, action: str, **args: Any) -> str:
        return (await device_tool.run({"action": action, **args}, Settings()))["summary"]


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Rig:
    r = Rig()
    monkeypatch.setattr(device_tool, "DEVICES", r.devices)
    monkeypatch.setattr("server.device_control.RELEASE_DIR", tmp_path)
    return r


@pytest.mark.asyncio
async def test_never_claims_what_did_not_happen(rig: Rig, tmp_path: Path) -> None:
    assert "too old" in await rig.ask("restart_app")  # an app before 1.8 ignores the command
    rig.devices.report(ECHO, {**INFO, "owner": False})
    assert "only restart the app" in await rig.ask("restart_device")
    assert "No app update" in await rig.ask("update_app")
    _publish(tmp_path, code=9, name="1.8")
    assert "already runs the newest" in await rig.ask("update_app")
    rig.online = []
    assert "isn't connected" in await rig.ask("restart_app")
    assert rig.sent == []


@pytest.mark.asyncio
async def test_commands_reach_the_display(rig: Rig, tmp_path: Path) -> None:
    rig.devices.report(ECHO, INFO)
    _publish(tmp_path)
    assert "restarts by itself" in await rig.ask("update_app")
    for action in ("restart_device", "restart_app", "unlock", "lock"):
        await rig.ask(action)
    assert rig.sent == [
        (ECHO, {"action": a}) for a in ("update_app", "reboot", "restart_app", "kiosk_unlock", "kiosk_lock")
    ]
    rig.devices.report(ECHO, {**INFO, "owner": False})
    assert "tap install" in await rig.ask("update_app")


@pytest.mark.asyncio
async def test_an_alarm_is_never_lost_to_a_restart(rig: Rig, tmp_path: Path) -> None:
    rig.devices.report(ECHO, INFO)
    _publish(tmp_path)
    await rig.timers.add_timer(120, "eggs")
    assert "about to go off" in await rig.ask("restart_device")
    assert "about to go off" in await rig.ask("update_app")
    assert rig.sent == []


@pytest.mark.asyncio
async def test_a_timer_that_already_went_off_does_not_block_a_restart(rig: Rig) -> None:
    rig.devices.report(ECHO, INFO)
    entry = await rig.timers.add_timer(400, "eggs")
    await rig.timers.check_expired(entry.fire_at + 1)
    assert rig.timers.ringing() is not None
    assert "Restarting" in await rig.ask("restart_device")


def test_drops_are_counted_from_the_first_connection_on() -> None:
    runtime = create_app().state.runtime
    runtime.note_connect(ECHO)
    assert runtime.drops_last_hour(ECHO) == 0
    runtime.note_connect(ECHO)
    assert runtime.drops_last_hour(ECHO) == 1
    runtime._first_connect[ECHO] = time.time() - 7200  # the first one was long ago: both of these were drops
    assert runtime.drops_last_hour(ECHO) == 2


@pytest.mark.asyncio
async def test_the_screen_that_was_asked_is_the_one_that_acts(rig: Rig) -> None:
    rig.online = [ECHO, "kitchen", "phone-sam"]
    for d in rig.online:
        rig.devices.report(d, INFO)
    assert "More than one" in await rig.ask("restart_app")
    token = CURRENT_DEVICE.set("kitchen")
    try:
        await rig.ask("restart_app")
    finally:
        CURRENT_DEVICE.reset(token)
    rig.online = [ECHO, "phone-sam"]
    token = CURRENT_DEVICE.set("phone-sam")  # from a phone, the only screen is meant
    try:
        await rig.ask("restart_app")
    finally:
        CURRENT_DEVICE.reset(token)
    assert [d for d, _ in rig.sent] == ["kitchen", ECHO]


@pytest.mark.asyncio
async def test_status_in_words(rig: Rig, tmp_path: Path) -> None:
    rig.devices.report(ECHO, INFO)
    said = await rig.ask("status", about="wifi")
    assert "strong" in said and "5 gigahertz" in said and "held" in said and "version" not in said
    rig.drops[ECHO] = 3
    rig.devices.report(ECHO, {**INFO, "wifi_rssi": -84, "wifi_mhz": 2437})
    said = await rig.ask("status", about="wifi")
    assert "very weak" in said and "2.4" in said and "3 times" in said
    rig.devices.report(ECHO, {**INFO, "wifi_rssi": -127})
    assert "can't read" in await rig.ask("status", about="wifi")
    assert "no newer" in await rig.ask("status", about="version")
    _publish(tmp_path)
    assert "1.9 is ready" in await rig.ask("status", about="version")


def test_reports_are_cleaned_and_trouble_is_logged(rig: Rig, caplog: pytest.LogCaptureFixture) -> None:
    rig.devices.report(ECHO, "nonsense")
    assert rig.devices.info(ECHO) is None
    rig.devices.report(
        ECHO, {**INFO, "model": "x" * 500, "evil": {"a": 1}, "clock": time.time() + 300, "last_crash": "boom at line 3"}
    )
    info = rig.devices.info(ECHO)
    assert info is not None and len(info["model"]) == 80 and "evil" not in info and 299 <= info["clock_skew_s"] <= 301
    assert "boom at line 3" in caplog.text and "300 seconds off" in caplog.text
    public = rig.devices.public()[ECHO]
    assert public["app_version"] == "1.8" and "wifi_ssid" not in public and "ip" not in public


def test_a_half_published_app_is_not_offered(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    assert published_app(tmp_path) is None and not caplog.records
    _publish(tmp_path)
    offered = published_app(tmp_path)
    assert offered is not None and offered["version_code"] == 10
    (tmp_path / "torva.apk").write_bytes(b"short")
    assert published_app(tmp_path) is None
    (tmp_path / "torva.json").write_text("{")
    assert published_app(tmp_path) is None


def test_download_status_and_health_over_the_wire(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("server.device_control.RELEASE_DIR", tmp_path)
    monkeypatch.setattr(main_module, "RELEASE_DIR", tmp_path)
    with TestClient(create_app()) as client:
        assert client.get("/api/device/app").status_code == 404
        assert client.get("/api/device/app/torva.apk").status_code == 404
        apk = _publish(tmp_path)
        offer = client.get("/api/device/app").json()
        body = client.get(offer["url"]).content
        assert body == apk and hashlib.sha256(body).hexdigest() == offer["sha256"]

        said: list[tuple[str, Any]] = []

        async def say(text: str, device_id: Any = None) -> None:
            said.append((text, device_id))

        monkeypatch.setattr(client.app.state.runtime, "say", say)  # type: ignore[attr-defined]
        with client.websocket_connect(f"/ws/device?device_id={ECHO}") as ws:
            assert ws.receive_json()["type"] == "init"
            ws.send_json({"type": "device_status", "info": INFO})
            ws.send_json({"type": "device_problem", "action": "update_app", "problem": "the download was damaged"})
            ws.send_json({"type": "ping_unknown"})
            while ws.receive_json()["type"] != "error":  # everything before it has been handled
                pass
            assert client.get("/health").json()["displays"][ECHO]["app_version"] == "1.8"
            assert said == [("I couldn't update the app: the download was damaged.", ECHO)]
        assert client.get("/health").json()["displays"] == {}


def test_a_browser_cannot_restart_the_display() -> None:
    with TestClient(create_app()) as client:
        with client.websocket_connect(f"/ws/device?device_id={ECHO}") as dev, client.websocket_connect(f"/ws?device_id={ECHO}") as ui:
            assert dev.receive_json()["type"] == "init"
            ui.send_json({"type": "device_action", "action": {"action": "reboot"}})
            ui.send_json({"type": "device_action", "action": {"action": "volume_set", "level": 20}})
            while (frame := dev.receive_json())["type"] != "device_action":
                pass
            assert frame["action"] == {"action": "volume_set", "level": 20}


@pytest.mark.parametrize(
    ("said", "args"),
    [
        ("restart the echo", {"action": "restart_device"}),
        ("Can you reboot yourself?", {"action": "restart_device"}),
        ("please restart the device now", {"action": "restart_device"}),
        ("restart yourself", {"action": "restart_app"}),
        ("restart Torva", {"action": "restart_app"}),
        ("Torva, reboot Torva.", {"action": "restart_device"}),
        ("refresh the screen", {"action": "restart_app"}),
        ("reload the page", {"action": "restart_app"}),
        ("update the app", {"action": "update_app"}),
        ("update yourself", {"action": "update_app"}),
        ("install the update", {"action": "update_app"}),
        ("how's the wifi?", {"action": "status", "about": "wifi"}),
        ("how strong is your Wi-Fi signal", {"action": "status", "about": "wifi"}),
        ("check the wifi", {"action": "status", "about": "wifi"}),
        ("how has the wifi been?", {"action": "status", "about": "wifi"}),
        ("how's your connection been today", {"action": "status", "about": "wifi"}),
        ("did the wifi drop last night", {"action": "status", "about": "wifi"}),
        ("has your wi-fi been dropping out", {"action": "status", "about": "wifi"}),
        ("how many times did the wifi drop in the last 24 hours", {"action": "status", "about": "wifi"}),
        ("what version are you running?", {"action": "status", "about": "version"}),
        ("are you up to date", {"action": "status", "about": "version"}),
        ("is there an update", {"action": "status", "about": "version"}),
        ("open the android settings", {"action": "unlock"}),
        ("unlock the kiosk", {"action": "unlock"}),
        ("lock the kiosk", {"action": "lock"}),
    ],
)
@pytest.mark.asyncio
async def test_phrases(said: str, args: dict[str, str]) -> None:
    routed = await try_route(said, TimerManager())
    assert routed is not None and routed.tool_call == {"name": "device", "args": args}


@pytest.mark.parametrize(
    "said",
    [
        "restart the song", "restart the stopwatch", "remember my wifi password is blue", "what's the wifi password",
        "don't restart the echo", "unlock the front door", "lock the door", "open settings", "update the shopping list",
        "is there an update on the game", "restart the server", "how's the weather", "turn off the wifi lamp",
        "how has the weather been", "did the temperature drop last night", "how has your day been", "did the stock market drop today",
    ],
)
@pytest.mark.asyncio
async def test_other_requests_are_left_alone(said: str) -> None:
    routed = await try_route(said, TimerManager())
    assert routed is None or routed.tool_call is None or routed.tool_call["name"] != "device"


def test_the_model_asks_before_taking_the_display_away() -> None:
    held = assess_action("device", {"action": "restart_device"}, "start it from the beginning")
    assert held is not None and held.question == "Do you want me to restart the whole device?"
    assert assess_action("device", {"action": "unlock"}, "open it") is not None
    assert assess_action("device", {"action": "restart_device"}, "could you do a restart of this device") is None
    for other in ("restart my pc", "reboot the router", "restart jellyfin", "reboot the kitchen screen", "unlock the front door"):
        assert assess_action("device", {"action": "unlock" if "unlock" in other else "restart_device"}, other) is not None
    assert assess_action("device", {"action": "status"}, "how are you") is None

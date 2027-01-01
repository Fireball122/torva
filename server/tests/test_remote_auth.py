"""Remote access: only the home network is open; everything else needs a paired device token."""
from __future__ import annotations

import hashlib
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import server.main as main_mod
from server.auth import is_trusted
from server.personas import PERSONA
from server.router import try_route
from server.timers import TimerManager
from server.tools import directions as directions_tool
from server.ui_bus import CURRENT_LOCATION

TAILNET = ("100.64.0.10", 50000)


@pytest.mark.parametrize(
    "host,expected",
    [
        ("192.168.50.5", True), ("10.1.2.3", True), ("172.16.0.9", True), ("127.0.0.1", True), ("::1", True),
        ("169.254.1.1", True), ("testclient", True), ("::ffff:192.168.50.5", True),
        ("100.64.0.10", False), ("8.8.8.8", False), ("172.32.0.1", False), ("", False), (None, False),
        ("not-an-ip", False),
    ],
)
def test_is_trusted(host: str | None, expected: bool) -> None:
    assert is_trusted(host) is expected


@pytest.fixture
def app_and_runtime():
    app = main_mod.create_app(preload_stt=False)
    with TestClient(app) as local:
        yield app, app.state.runtime, local


def _remote(app: Any) -> TestClient:
    return TestClient(app, client=TAILNET)


def test_http_gate(app_and_runtime) -> None:
    app, runtime, _local = app_and_runtime
    token = runtime.device_tokens.issue("phone-tess")
    remote = _remote(app)
    assert remote.get("/health").status_code == 200
    denied = remote.get("/api/state")
    assert denied.status_code == 401 and denied.json() == {"detail": "token required"}
    assert remote.get("/api/state", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert remote.get("/api/state", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    remote.cookies.set("torva_token", token)
    assert remote.get("/api/state").status_code == 200
    fresh = _remote(app)
    first = fresh.get(f"/api/state?token={token}")
    assert first.status_code == 200 and "torva_token" in first.headers.get("set-cookie", "")
    assert "httponly" in first.headers["set-cookie"].lower()
    assert fresh.get("/api/state").status_code == 200  # cookie now carries the session


def test_env_tokens_and_revoke(app_and_runtime, monkeypatch: pytest.MonkeyPatch) -> None:
    app, runtime, _local = app_and_runtime
    monkeypatch.setenv("TORVA_API_TOKENS", "bootstrap:sekrit")
    runtime.device_tokens.reload_env()
    assert runtime.device_tokens.verify("sekrit") == "bootstrap"
    tok = runtime.device_tokens.issue("phone-x")
    assert runtime.device_tokens.verify(tok) == "phone-x"
    assert runtime.device_tokens.revoke("phone-x") is True
    assert runtime.device_tokens.verify(tok) is None


def test_websocket_gate(app_and_runtime) -> None:
    app, runtime, _local = app_and_runtime
    token = runtime.device_tokens.issue("phone-tess")
    remote = _remote(app)
    with pytest.raises(WebSocketDisconnect) as exc:
        with remote.websocket_connect("/ws/device?device_id=phone-tess"):
            pass
    assert exc.value.code == 1008
    with remote.websocket_connect(f"/ws/device?device_id=phone-tess&token={token}") as ws:
        assert ws.receive_json()["type"] == "init"
    with pytest.raises(WebSocketDisconnect):
        with remote.websocket_connect("/ws"):
            pass


def test_pairing_flow(app_and_runtime) -> None:
    app, runtime, local = app_and_runtime
    remote = _remote(app)
    assert remote.post("/api/devices/pair-code").status_code == 401  # no token
    paired = runtime.device_tokens.issue("phone-existing")
    bearer = {"Authorization": f"Bearer {paired}"}
    assert remote.post("/api/devices/pair-code", headers=bearer).status_code == 403  # a paired phone cannot mint codes
    assert remote.get("/pair", headers=bearer).status_code == 403
    runtime.device_tokens.revoke("phone-existing")
    code = local.post("/api/devices/pair-code").json()["code"]
    assert len(code) == 6 and code.isdigit()
    ok = remote.post("/api/devices/redeem", json={"code": code, "name": "pixel"})
    assert ok.status_code == 200 and ok.json()["device_id"] == "phone-pixel"
    token = ok.json()["token"]
    assert remote.get("/api/state", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    assert remote.post("/api/devices/redeem", json={"code": code, "name": "pixel"}).status_code == 403  # single use
    assert local.get("/api/devices").json() == {"devices": ["phone-pixel"]}
    assert local.delete("/api/devices/phone-pixel").status_code == 200
    assert remote.get("/api/state", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    assert "Enter this in the Torva phone app" in local.get("/pair").text


def test_pairing_validation_and_rate_limit(app_and_runtime) -> None:
    app, _runtime, local = app_and_runtime
    remote = _remote(app)
    assert remote.post("/api/devices/redeem", json={"code": "000000", "name": "Bad Name"}).status_code == 422
    statuses = [remote.post("/api/devices/redeem", json={"code": "000000", "name": "pixel"}).status_code for _ in range(6)]
    assert statuses[:5] == [403] * 5 and statuses[5] == 429
    # the limit is per address: the home network is unaffected
    code = local.post("/api/devices/pair-code").json()["code"]
    assert local.post("/api/devices/redeem", json={"code": code, "name": "pixel"}).status_code == 200


def test_wake_manifest_and_files(app_and_runtime, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    _app, runtime, local = app_and_runtime
    res = tmp_path / "res"
    res.mkdir()
    blobs = {"melspectrogram.onnx": b"mel-bytes", "embedding_model.onnx": b"emb-bytes"}
    for name, data in blobs.items():
        (res / name).write_bytes(data)
    model = tmp_path / "wake.onnx"
    model.write_bytes(b"wake-bytes")
    blobs["torva.onnx"] = b"wake-bytes"
    monkeypatch.setattr(main_mod, "_openwakeword_models_dir", lambda: res)
    monkeypatch.setattr(runtime.audio, "wake_model_path", str(model))
    manifest = local.get("/api/wakeword/manifest").json()
    assert {f["name"] for f in manifest["files"]} == set(blobs)
    for entry in manifest["files"]:
        assert entry["sha256"] == hashlib.sha256(blobs[entry["name"]]).hexdigest() and entry["size"] == len(blobs[entry["name"]])
    assert {"phrase", "threshold", "cooldown_ms"} <= set(manifest)
    assert local.get("/api/wakeword/file/torva.onnx").content == b"wake-bytes"
    assert local.get("/api/wakeword/file/passwd").status_code == 404
    assert local.get("/api/wakeword/file/..%2F..%2F.env").status_code == 404


def test_hello_mode_location_and_wake_local(app_and_runtime) -> None:
    _app, _runtime, local = app_and_runtime
    with local.websocket_connect("/ws/device?device_id=phone-test") as ws:
        assert ws.receive_json()["type"] == "init"
        ws.send_json({"type": "hello", "device_id": "phone-test", "mode": "car", "caps": ["nav"]})
        assert ws.receive_json()["type"] == "hello_ack"
        assert PERSONA.mode_of("phone-test") == "car"
        ws.send_json({"type": "location", "lat": 39.74, "lon": -104.99, "label": "here"})
        ws.send_json({"type": "wake_local", "score": 0.91})
        assert ws.receive_json()["type"] == "wake"
        state = ws.receive_json()
        assert state["type"] == "state" and state["phase"] == "listening"
        ws.send_json({"type": "hello", "device_id": "phone-test", "mode": "home"})
    assert PERSONA.mode_of("phone-test") == "home"


@pytest.mark.asyncio
async def test_geocode_here_uses_phone_location() -> None:
    token = CURRENT_LOCATION.set((41.0, -112.0, "here"))
    try:
        assert await directions_tool.geocode("here", {}) == (41.0, -112.0, "here")
    finally:
        CURRENT_LOCATION.reset(token)
    lat, lon, _ = await directions_tool.geocode("here", {"location": {"latitude": 1.0, "longitude": 2.0, "name": "Home"}})
    assert (lat, lon) == (1.0, 2.0)


def test_device_action_goes_only_to_the_asking_phone(app_and_runtime, monkeypatch: pytest.MonkeyPatch) -> None:
    _app, _runtime, local = app_and_runtime

    async def fake_fetch(destination: str, origin: str = "", mode: str = "driving", cfg: Any = None) -> dict[str, Any]:
        return {
            "type": "directions", "origin": "here", "destination": "Union Station", "dest_lat": 39.75, "dest_lon": -104.98,
            "mode": mode, "distance_miles": 3.0, "distance": "3.0 mi", "duration_minutes": 8, "duration": "8 min",
            "eta": "5:00 PM", "steps": [], "map_svg": "",
        }

    monkeypatch.setattr(directions_tool, "fetch_directions", fake_fetch)
    with local.websocket_connect("/ws/device?device_id=phone-test") as phone, local.websocket_connect(
        "/ws/device?device_id=phone-other"
    ) as other:
        phone.receive_json()
        other.receive_json()
        phone.send_json({"type": "text_query", "text": "drive to Union Station"})
        action = None
        for _ in range(30):
            msg = phone.receive_json()
            if msg["type"] == "device_action":
                action = msg["action"]
            if msg["type"] == "tts_done":
                break
        other.send_json({"type": "ping"})
        seen = []
        while True:
            msg = other.receive_json()
            seen.append(msg["type"])
            if msg["type"] == "pong":
                break
    assert action == {"action": "navigate", "query": "Union Station", "lat": 39.75, "lon": -104.98, "mode": "d"}
    assert "device_action" not in seen


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text,dest",
    [("take me to the airport", "the airport"), ("take me home", "home"), ("drive me to union station", "union station")],
)
async def test_router_take_me(text: str, dest: str) -> None:
    routed = await try_route(text, TimerManager())
    assert routed is not None and routed.intent == "directions"
    assert routed.tool_call["args"]["destination"] == dest


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["take me to my homepage", "get me a coffee", "bring me the remote"])
async def test_router_take_me_negatives(text: str) -> None:
    routed = await try_route(text, TimerManager())
    assert routed is None or routed.intent != "directions"


def test_trusted_peer_needs_no_token(app_and_runtime) -> None:
    app, _runtime, _local = app_and_runtime
    phone, other = "100.64.0.7", "100.64.0.99"
    assert TestClient(app, client=(phone, 50000)).get("/api/devices").status_code == 200
    assert TestClient(app, client=(other, 50000)).get("/api/devices").status_code == 401

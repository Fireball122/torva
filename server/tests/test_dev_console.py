"""The dev console must be invisible in production and safe in development."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import server.main as main_mod
from server import dev_console
from server.dev_console import AI_OFF_MESSAGE, mask_secrets


@pytest.fixture
def dev_client(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(main_mod, "DEV_MODE", True)
    dev_console._FRAMES.clear()
    with TestClient(main_mod.create_app(preload_stt=False)) as client:
        yield client


def test_dev_routes_do_not_exist_in_production() -> None:
    assert main_mod.DEV_MODE is False
    with TestClient(main_mod.create_app(preload_stt=False)) as client:
        assert client.get("/dev").status_code in (404, 405)
        assert client.get("/api/dev/info").status_code == 404
        assert client.post("/api/dev/push", json={"frame": {"type": "state"}}).status_code == 404


def test_dev_page_and_info_are_served(dev_client: TestClient) -> None:
    page = dev_client.get("/dev")
    assert page.status_code == 200 and "Torva Dev Console" in page.text
    info = dev_client.get("/api/dev/info").json()
    assert info["preview_device"] == "dev-preview"
    assert info["ai"]["enabled"] is False
    assert "weather" in info["cards"] and info["themes"]
    assert len(info["ui_hash"]) == 16


def test_push_reaches_only_the_target_display(dev_client: TestClient) -> None:
    with dev_client.websocket_connect("/ws?device_id=dev-preview") as preview, dev_client.websocket_connect(
        "/ws?device_id=echo-show-5"
    ) as other:
        assert preview.receive_json()["type"] == "init"
        assert other.receive_json()["type"] == "init"
        frame = {"type": "state", "mode": "awake", "phase": "listening"}
        result = dev_client.post("/api/dev/push", json={"frame": frame}).json()
        assert result == {"sent": True, "target": "dev-preview", "reached": True}
        assert preview.receive_json() == frame
    rows = [f for f in dev_client.get("/api/dev/frames").json()["frames"] if f["type"] == "state"]
    assert [r["device"] for r in rows] == ["dev-preview"]
    assert rows[0]["dir"] == "out"


@pytest.mark.parametrize(
    "payload",
    [
        {"frame": "not an object"},
        {"frame": {"type": "Not Snake Case"}},
        {"frame": {"no_type": 1}},
        {"frame": {"type": "state"}, "device_id": "bad id with spaces"},
    ],
)
def test_push_rejects_bad_input(dev_client: TestClient, payload: dict) -> None:
    assert dev_client.post("/api/dev/push", json=payload).status_code == 422


def test_ai_is_off_until_switched_on(dev_client: TestClient) -> None:
    reply = dev_client.post("/api/query", json={"text": "write me a long poem about dragons"}).json()["reply"]
    assert AI_OFF_MESSAGE in reply
    assert dev_client.post("/api/dev/ai", json={"enabled": True}).json() == {"enabled": True}
    assert dev_client.get("/api/dev/info").json()["ai"]["enabled"] is True
    assert dev_client.post("/api/dev/ai", json={"enabled": False}).json() == {"enabled": False}
    assert dev_client.get("/api/dev/info").json()["ai"]["enabled"] is False


def test_unknown_tool_is_a_404(dev_client: TestClient) -> None:
    assert dev_client.post("/api/dev/tool", json={"tool": "definitely_not_a_tool"}).status_code == 404


def test_config_view_masks_credentials(dev_client: TestClient) -> None:
    masked = mask_secrets({"ha": {"token": "abc", "url": "http://x"}, "list": [{"api_key": "k"}], "empty_token": ""})
    assert masked == {"ha": {"token": "***", "url": "http://x"}, "list": [{"api_key": "***"}], "empty_token": ""}
    body = dev_client.get("/api/dev/config").text
    assert "***" in body or "token" not in body.lower()


def test_dev_instance_recomputes_ui_hash_per_connection(dev_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main_mod, "compute_ui_hash", lambda: "feedfacefeedface")
    with dev_client.websocket_connect("/ws?device_id=dev-preview") as ws:
        assert ws.receive_json()["ui_hash"] == "feedfacefeedface"

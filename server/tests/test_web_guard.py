"""Cross-site and DNS-rebinding guards, the optional admin PIN, and the live UI hash watcher."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import server.main as main_mod
from server.web_guard import AdminPin, host_allowed, needs_origin_check, origin_allowed, split_host


@pytest.mark.parametrize(
    "header,expected",
    [
        ("192.168.50.10:8765", True), ("127.0.0.1:8765", True), ("[::1]:8765", True), ("localhost:8765", True),
        ("homeserver:8765", True), ("homeserver", True), ("homeserver.local:8765", True), ("devbox.tail1a2b3.ts.net", True),
        ("testserver", True), ("100.64.0.52:8765", True),
        ("evil.example.com", False), ("evil.example.com:8765", False), ("192.168.50.10.evil.com", False),
        ("", False), (None, False), ("[::1", False),
    ],
)
def test_host_allowed(header: str | None, expected: bool) -> None:
    assert host_allowed(header) is expected


def test_host_check_can_be_disabled_and_extended(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TORVA_ALLOWED_HOSTS", "torva.example.org")
    assert host_allowed("torva.example.org:8765") is True
    monkeypatch.delenv("TORVA_ALLOWED_HOSTS")
    assert host_allowed("torva.example.org") is False
    monkeypatch.setenv("TORVA_HOST_CHECK", "0")
    assert host_allowed("torva.example.org") is True


@pytest.mark.parametrize(
    "origin,host,expected",
    [
        (None, "192.168.50.10:8765", True),  # not a browser page
        ("http://192.168.50.10:8765", "192.168.50.10:8765", True),
        ("http://homeserver:8765", "homeserver:8765", True),
        ("http://192.168.50.10:8765", "192.168.50.10:9999", False),
        ("http://evil.example.com", "192.168.50.10:8765", False),
        ("http://192.168.50.10:8765.evil.com", "192.168.50.10:8765", False),
        ("null", "192.168.50.10:8765", False),
        ("", "192.168.50.10:8765", False),
        ("file://", "192.168.50.10:8765", False),
        ("not a url", "192.168.50.10:8765", False),
        ("http://[::1]:8765", "[::1]:8765", True),
        ("http://localhost", "localhost:80", True),
    ],
)
def test_origin_allowed(origin: str | None, host: str, expected: bool) -> None:
    assert origin_allowed(origin, host) is expected


def test_origin_allowlist_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TORVA_ALLOWED_ORIGINS", "https://dash.example.org")
    assert origin_allowed("https://dash.example.org/", "192.168.50.10:8765") is True
    assert origin_allowed("https://other.example.org", "192.168.50.10:8765") is False


def test_needs_origin_check_only_for_unsafe_methods() -> None:
    assert [needs_origin_check(m) for m in ("GET", "HEAD", "OPTIONS", "POST", "put", "DELETE")] == [
        False, False, False, True, True, True,
    ]


def test_split_host() -> None:
    assert split_host("Homeserver:8765") == ("homeserver", "8765")
    assert split_host("[::1]:80") == ("::1", "80")
    assert split_host("::1") == ("::1", "")
    assert split_host(None) == ("", "")


def test_admin_pin_check_and_lockout() -> None:
    pin = AdminPin("2468")
    assert pin.configured
    assert pin.check("2468", "a", now=0.0) is True
    for i in range(5):
        assert pin.check("0000", "b", now=float(i)) is False
    assert pin.locked_out("b", now=10.0) is True
    assert pin.check("2468", "b", now=10.0) is False  # locked out even with the right PIN
    assert pin.check("2468", "a", now=10.0) is True  # other clients are unaffected
    assert pin.locked_out("b", now=100.0) is False  # window expired
    assert pin.check("2468", "b", now=100.0) is True


def test_admin_pin_unset_never_passes() -> None:
    pin = AdminPin("")
    assert not pin.configured
    assert pin.check("", "a") is False and pin.check("anything", "a") is False


@pytest.fixture
def client():
    app = main_mod.create_app(preload_stt=False)
    with TestClient(app) as local:
        yield app, app.state.runtime, local


def test_http_blocks_foreign_origin_and_rebound_host(client) -> None:
    _app, _runtime, local = client
    assert local.post("/api/query", json={"text": ""}, headers={"Origin": "http://evil.example.com"}).status_code == 403
    assert local.get("/health", headers={"Host": "evil.example.com"}).status_code == 403
    # Same-origin browser post and a plain script (no Origin) both reach the route (422 = empty text, not blocked).
    assert local.post("/api/query", json={"text": ""}, headers={"Origin": "http://testserver"}).status_code == 422
    assert local.post("/api/query", json={"text": ""}).status_code == 422
    assert local.get("/health", headers={"Origin": "http://evil.example.com"}).status_code == 200  # reads stay open


def test_websocket_refuses_foreign_origin(client) -> None:
    _app, _runtime, local = client
    with pytest.raises(WebSocketDisconnect):
        with local.websocket_connect("/ws", headers={"Origin": "http://evil.example.com"}) as ws:
            ws.receive_json()
    with local.websocket_connect("/ws", headers={"Origin": "http://testserver"}) as ws:
        assert ws.receive_json()["type"] == "init"


def test_admin_tools_need_a_pin_even_on_the_lan(client, monkeypatch: pytest.MonkeyPatch) -> None:
    _app, runtime, local = client
    denied = local.post("/api/tools/self_improve", json={})
    assert denied.status_code == 403 and "TORVA_ADMIN_PIN" in denied.json()["detail"]
    runtime.admin_pin = AdminPin("2468")
    assert local.post("/api/tools/self_improve", json={}).status_code == 401
    ok = local.post("/api/tools/self_improve", json={}, headers={"X-Torva-Pin": "2468"})
    assert ok.status_code not in (401, 403, 429)
    # Ordinary tools never need the PIN: the UI calls them.
    assert local.post("/api/tools/timers", json={"action": "list"}).status_code == 200


def test_pin_guards_backup_and_device_revoke_only_when_configured(client) -> None:
    _app, runtime, local = client
    assert local.delete("/api/devices/nobody").status_code == 404  # no PIN set: behaves as before
    runtime.admin_pin = AdminPin("1357")
    assert local.delete("/api/devices/nobody").status_code == 401
    assert local.delete("/api/devices/nobody", headers={"X-Torva-Pin": "1357"}).status_code == 404
    assert local.post("/api/backup/run").status_code == 401


def test_display_websocket_refuses_admin_tools(client) -> None:
    _app, _runtime, local = client
    with local.websocket_connect("/ws") as ws:
        assert ws.receive_json()["type"] == "init"
        ws.send_json({"type": "tool_action", "tool": "self_improve", "args": {}})
        reply = ws.receive_json()
        assert reply["type"] == "error" and "voice-only" in reply["message"]


def test_refused_host_is_logged_once(client, caplog: pytest.LogCaptureFixture) -> None:
    _app, _runtime, local = client
    main_mod._REJECTED_HOSTS_LOGGED.discard("router.fritz.box")
    with caplog.at_level("WARNING", logger="torva.main"):
        for _ in range(3):
            assert local.get("/health", headers={"Host": "router.fritz.box"}).status_code == 403
    assert sum("router.fritz.box" in r.getMessage() for r in caplog.records) == 1


def test_pin_lockout_returns_429(client) -> None:
    _app, runtime, local = client
    runtime.admin_pin = AdminPin("1357")
    codes = [local.delete("/api/devices/x", headers={"X-Torva-Pin": "bad"}).status_code for _ in range(7)]
    # The fifth wrong PIN is the one that trips the lockout, so it already answers 429.
    assert codes[:4] == [401] * 4 and codes[4:] == [429] * 3


@pytest.mark.asyncio
async def test_ui_watch_pushes_after_the_hash_settles(monkeypatch: pytest.MonkeyPatch) -> None:
    app = main_mod.create_app(preload_stt=False)
    runtime = app.state.runtime
    sent: list[dict] = []

    async def fake_broadcast(msg, kinds=None):  # type: ignore[no-untyped-def]
        sent.append((msg, kinds))

    monkeypatch.setattr(runtime.hub, "broadcast", fake_broadcast)
    current = {"v": runtime._ui_announced}
    monkeypatch.setattr(runtime._ui_hash_cache, "get", lambda: current["v"])

    assert await runtime.ui_watch_step() is False and sent == []  # nothing changed
    current["v"] = "aaaa"
    assert await runtime.ui_watch_step() is False  # first sighting: wait, the deploy may still be extracting
    current["v"] = "bbbb"
    assert await runtime.ui_watch_step() is False  # changed again, still settling
    assert await runtime.ui_watch_step() is True  # held for two polls
    assert sent == [({"type": "ui_hash", "ui_hash": "bbbb"}, ("ui",))]
    assert await runtime.ui_watch_step() is False  # announced once only
    await runtime.close()


def test_ui_hash_cache_follows_files(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main_mod, "STATIC_DIR", tmp_path)
    monkeypatch.setattr(main_mod, "UI_HASH_FILES", ("a.js", "b.css"))
    (tmp_path / "a.js").write_text("one", encoding="utf-8")
    (tmp_path / "b.css").write_text("x", encoding="utf-8")
    cache = main_mod.UiHashCache()
    first = cache.get()
    assert cache.get() == first
    (tmp_path / "a.js").write_text("two!", encoding="utf-8")  # different size, so the stamp changes
    assert cache.get() != first
    (tmp_path / "a.js").unlink()  # a missing file is a change, not a crash
    assert len(cache.get()) == 16

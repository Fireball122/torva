"""Dependency probes, redaction and config sanity checks."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import server.main as main_mod
from server.diagnostics import (
    DependencyMonitor,
    Target,
    find_config_problems,
    probe,
    redact,
    targets_from,
)

SETTINGS = SimpleNamespace(
    jellyfin_url="http://192.168.50.20:8096",
    ha_url="http://192.168.50.30:8123/api",
    server_ssh_target="user@server",
    immich_url="http://192.168.50.30:2283/api",
)
CFG = {
    "tools": {
        "media_grabber": {"ssh_target": "user@192.168.50.20"},
        "homelab": {
            "nodes": [
                {"name": "homeserver", "host": "192.168.50.10", "ports": [8765, 22]},
                {"name": "mediaserver", "host": "192.168.50.20", "ports": [8096, 10200]},
                {"name": "bad", "ports": [22]},
            ]
        },
    }
}


def test_targets_from_reads_settings_and_nodes_and_dedupes() -> None:
    found = {(t.host, t.port) for t in targets_from(SETTINGS, CFG)}
    assert ("server", 22) in found
    assert ("192.168.50.20", 8096) in found and ("192.168.50.20", 22) in found
    assert ("192.168.50.30", 8123) in found
    assert len(targets_from(SETTINGS, CFG)) == len(found)  # jellyfin:8096 and mediaserver:8096 collapsed to one
    assert targets_from(SimpleNamespace(), None) == []


@pytest.mark.asyncio
async def test_probe_open_and_closed_port() -> None:
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        up = await probe(Target("local", "127.0.0.1", port))
        assert up["ok"] is True and "error" not in up
    finally:
        server.close()
        await server.wait_closed()
    down = await probe(Target("gone", "127.0.0.1", port))
    assert down["ok"] is False and down["error"]


@pytest.mark.asyncio
async def test_probe_times_out_instead_of_hanging() -> None:
    # 192.0.2.0/24 is reserved for documentation and is never routed.
    result = await asyncio.wait_for(probe(Target("blackhole", "192.0.2.1", 22), timeout=0.2), 3)
    assert result["ok"] is False and result["error"]


@pytest.mark.asyncio
async def test_monitor_snapshot_is_instant_then_fills_in() -> None:
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monitor = DependencyMonitor(lambda: [Target("up", "127.0.0.1", port), Target("down", "127.0.0.1", 1)], ttl=60)
    try:
        first = monitor.snapshot()
        assert first["items"] == [] and first["ok"] is None and first["checked_at"] is None
        await monitor._task
        second = monitor.snapshot()
        assert second["down"] == ["down"] and second["ok"] is False
        assert [i["ok"] for i in second["items"]] == [True, False]
        assert second["checked_at"] is not None
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_monitor_survives_a_broken_target_function() -> None:
    def boom() -> list[Target]:
        raise RuntimeError("config vanished")

    monitor = DependencyMonitor(boom, ttl=60)
    monitor.snapshot()
    await monitor._task  # must not raise
    assert monitor.snapshot()["ok"] is None


def test_redact_masks_secrets_and_drops_private_keys() -> None:
    cfg = {
        "llm": {"api_key": "sk-123", "model": "q"},
        "tools": {"home": {"ha_token": "abc", "url": "http://x", "empty_token": ""}},
        "backup": {"upload_command": ["rsync", "-q"]},
        "_project_root": "C:/secret/path",
        "admin_pin": 1234,
    }
    out = redact(cfg)
    assert out["llm"] == {"api_key": "<set>", "model": "q"}
    assert out["tools"]["home"] == {"ha_token": "<set>", "url": "http://x", "empty_token": ""}
    assert out["backup"]["upload_command"] == ["rsync", "-q"]
    assert "_project_root" not in out and out["admin_pin"] == "<set>"


def test_redact_covers_nested_secrets_urls_and_endpoint_json() -> None:
    import json

    endpoints = json.dumps([{"base_url": "http://x:8097/v1", "model": "m", "api_key": "SECRET123"}])
    out = redact(
        {
            "llm_endpoints_json": endpoints,
            "secrets": {"a": "S2", "nested": {"b": ["S3"]}},
            "ha_url": "http://user:pw@192.168.50.30:8123/api?token=TOK",
            "jellyfin_url": "http://192.168.50.20:8096",
            "authorization": "Bearer abc",
            "mapping": "keep me",
            "spinner": "keep me too",
            "bad_json_endpoints": "x",
        }
    )
    flat = json.dumps(out)
    for leaked in ("SECRET123", "S2", "S3", "user:pw", "TOK", "Bearer abc"):
        assert leaked not in flat
    assert out["llm_endpoints_json"][0]["base_url"] == "http://x:8097/v1"
    assert out["llm_endpoints_json"][0]["api_key"] == "<set>"
    assert out["jellyfin_url"] == "http://192.168.50.20:8096"  # plain URLs are left alone
    assert out["mapping"] == "keep me" and out["spinner"] == "keep me too"  # "pin" only matches as a whole word
    assert redact({"llm_endpoints_json": "not json at all"})["llm_endpoints_json"] == "<set>"
    assert redact({"llm_endpoints_json": ""})["llm_endpoints_json"] == ""


def test_own_hostname_is_probed_over_loopback(monkeypatch) -> None:
    import server.diagnostics as diag

    monkeypatch.setattr(diag, "_own_addresses", lambda: {"homeserver", "192.168.50.10"})
    cfg = {"tools": {"homelab": {"nodes": [
        {"name": "homeserver", "host": "homeserver", "ports": [4005]},
        {"name": "homeserver-ip", "host": "192.168.50.10", "ports": [4006]},
        {"name": "nas", "host": "nas", "ports": [22]},
    ]}}}
    hosts = {t.name: t.host for t in targets_from(None, cfg)}
    assert hosts["homeserver:4005"] == "127.0.0.1" and hosts["homeserver-ip:4006"] == "127.0.0.1"
    assert hosts["nas:22"] == "nas"  # other machines are untouched


def test_find_config_problems() -> None:
    assert find_config_problems(SETTINGS, CFG) == []
    bad = SimpleNamespace(jellyfin_url="not a url", ha_url="http://ok:1", server_ssh_target="devbox", immich_url="")
    dup = {"tools": {"homelab": {"nodes": [{"name": "a", "host": "1.2.3.4"}, {"name": "b", "host": "1.2.3.4"}]}}}
    problems = find_config_problems(bad, dup)
    assert any("JELLYFIN_URL" in p for p in problems)
    assert any("SERVER_SSH_TARGET" in p for p in problems)
    assert any("share host 1.2.3.4" in p for p in problems)


def test_health_and_effective_config_routes() -> None:
    app = main_mod.create_app(preload_stt=False)
    with TestClient(app) as client:
        health = client.get("/health").json()
        assert set(health["dependencies"]) == {"checked_at", "ok", "down", "items"}
        eff = client.get("/api/config/effective")
        assert eff.status_code == 200
        body = eff.json()
        assert set(body) == {"settings", "config", "problems"}
        assert "<set>" in str(body) or "api_key" not in str(body)
        assert all(
            v in ("", "<set>", None, False) for k, v in body["settings"].items() if k.endswith(("api_key", "token"))
        )

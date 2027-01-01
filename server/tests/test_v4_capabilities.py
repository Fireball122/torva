"""Tests for Torva's self-extension capability harness."""

from __future__ import annotations

import asyncio

import pytest

from server import capabilities as caps
from server.config import Settings
from server.router import try_route
from server.timers import TimerManager
from server.tools import capabilities as caps_tool


@pytest.fixture(autouse=True)
def isolated_caps(tmp_path, monkeypatch):
    monkeypatch.setenv("TORVA_CAPABILITIES_DIR", str(tmp_path / "capabilities"))
    caps.clear_pending()
    caps.pop_queued_open()
    yield
    caps.clear_pending()
    caps.pop_queued_open()


def _settings() -> Settings:
    return Settings(
        jellyfin_url="http://192.168.50.20:8096",
        ha_url="http://192.168.50.30:8123/api",
        immich_url="http://192.168.50.30:2283/api",
    )


def test_watch_jellyfin_proposes_web_app_without_installing() -> None:
    match = caps.match_open_request("I want to watch Jellyfin", _settings())
    assert match is not None and match["kind"] == "proposal"
    proposal = match["proposal"]
    assert proposal["name"] == "Jellyfin"
    assert proposal["id"] == "jellyfin_app"
    assert proposal["kind"] == "web_app"
    assert proposal["url"] == "http://192.168.50.20:8096"
    assert proposal["voice_home"] is True
    # Nothing is installed until the user confirms.
    assert caps.list_capabilities() == []


def test_confirmation_installs_and_then_open_matches_installed_capability() -> None:
    settings = _settings()
    match = caps.match_open_request("open jellyfin", settings)
    assert match and match["kind"] == "proposal"
    caps.set_pending(match["proposal"])
    assert caps.get_pending() is not None
    assert caps.is_affirmative("yes please")
    assert caps.is_negative("no thanks")

    installed = caps.install_capability(caps.get_pending())
    caps.clear_pending()
    assert installed["id"] == "jellyfin_app"
    assert (caps.capabilities_dir() / "jellyfin_app.json").is_file()
    assert caps.get_pending() is None

    open_match = caps.match_open_request("take me to Jellyfin", settings)
    assert open_match is not None and open_match["kind"] == "installed"
    assert open_match["capability"]["url"] == "http://192.168.50.20:8096"
    assert caps.remove_capability("jellyfin") is True
    assert caps.match_open_request("open jellyfin", settings)["kind"] == "proposal"


def test_known_non_app_home_control_is_not_hijacked() -> None:
    assert caps.match_open_request("open the garage", _settings()) is None
    assert caps.match_open_request("turn on the kitchen lights", _settings()) is None
    assert caps.match_open_request("show me the weather", _settings()) is None


def test_capabilities_tool_propose_install_and_open_queue() -> None:
    settings = _settings()
    proposed = asyncio.run(caps_tool.run({"action": "propose", "name": "Jellyfin"}, settings))
    assert "build that out" in proposed["summary"]
    assert caps.get_pending()["id"] == "jellyfin_app"

    installed = asyncio.run(caps_tool.run({"action": "install"}, settings))
    assert "Built and saved Jellyfin" in installed["summary"]
    assert caps.get_pending() is None

    opened = asyncio.run(caps_tool.run({"action": "open", "name": "Jellyfin"}, settings))
    assert "Opening Jellyfin" in opened["summary"]
    queued = caps.pop_queued_open()
    assert len(queued) == 1 and queued[0]["url"] == "http://192.168.50.20:8096"

    removed = asyncio.run(caps_tool.run({"action": "remove", "name": "Jellyfin"}, settings))
    assert "Removed" in removed["summary"]


def test_voice_take_me_to_my_homepage_routes_to_app_view_close() -> None:
    mgr = TimerManager()
    routed = asyncio.run(try_route("take me to my homepage", mgr))
    assert routed is not None
    assert routed.intent == "app_view"
    assert routed.extra.get("app_view") == {"action": "close"}
    assert "homepage" in routed.reply.lower()

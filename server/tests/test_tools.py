"""Tests for auto-loaded tool plugins and parsers."""

from __future__ import annotations

import sys

import httpx
import pytest

from server.config import Settings
from server.tool_loader import ToolRegistry
from server.tools.desktop_pc import build_magic_packet
from server.tools.server_disk import parse_disk_output
from server.tools.gpu_status import parse_nvidia_smi
from server.tools.recipes import parse_durations
from server.tools.weather import describe_code

EXPECTED_TOOLS = [
    "announce",
    "briefing",
    "calendar",
    "camera",
    "capabilities",
    "chance",
    "desktop_pc",
    "device",
    "directions",
    "display",
    "gpu_status",
    "home",
    "home_assistant",
    "later",
    "lists",
    "media_grabber",
    "media_jellyfin",
    "memory",
    "music",
    "news",
    "persona",
    "recipes",
    "routines",
    "search",
    "self_improve",
    "server_disk",
    "sounds",
    "sports",
    "stopwatch",
    "theme",
    "timers",
    "units",
    "weather",
]


def test_tool_registry_discovers_all_plugins() -> None:
    """ToolRegistry auto-loads all local assistant tools including sports and memory."""
    reg = ToolRegistry(Settings())
    # Tools Torva wrote itself (SELF_BUILT = True, committed by the self_improve feature) are extras.
    builtin = [
        n for n in reg.names() if not getattr(sys.modules.get(f"server.tools.{n}"), "SELF_BUILT", False)
    ]
    assert builtin == EXPECTED_TOOLS
    assert "sports" in reg.names()
    assert "media_grabber" in reg.names()
    assert "memory" in reg.names()
    assert "capabilities" in reg.names()
    specs = reg.openai_tools()
    assert len(specs) == len(reg.names())


def test_parse_nvidia_smi_and_magic_packet_and_disk() -> None:
    """Verify parsers and 102-byte WoL magic packet construction."""
    gpu = parse_nvidia_smi("11466, 12288, 12, 44\n")
    assert gpu == {
        "memory_used_mib": 11466,
        "memory_total_mib": 12288,
        "utilization_pct": 12,
        "temperature_c": 44,
    }

    pkt = build_magic_packet("00-00-5E-00-53-01")
    assert len(pkt) == 102
    assert pkt[:6] == b"\xff" * 6
    assert pkt[6:12] == bytes.fromhex("00005e005301")

    disk = parse_disk_output(
        "Filesystem      Size  Used Avail Use% Mounted on\n"
        "/dev/sda2       110G   42G   63G  40% /\n"
        "18G\t/var/lib\n"
        "9.2G\t/home/user\n"
    )
    assert disk["root"]["use_pct"] == "40%"
    assert disk["top_dirs"][0] == {"size": "18G", "path": "/var/lib"}


def test_recipe_duration_extraction_and_weather_codes() -> None:
    """Duration regex extracts inline timers from step text."""
    durs = parse_durations("Cook for 9 minutes, then simmer 30 seconds and rest 1 hour.")
    assert [d["seconds"] for d in durs] == [540, 30, 3600]
    assert parse_durations("Bake for 10 to 12 minutes.")[0]["seconds"] == 720
    cond, icon = describe_code(95)
    assert cond == "Thunderstorm"
    assert icon == "storm"


@pytest.mark.asyncio
async def test_home_assistant_and_jellyfin_with_mock_http(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify HA and Jellyfin tools parse API payloads cleanly."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/states":
            return httpx.Response(
                200,
                json=[
                    {
                        "entity_id": "weather.home",
                        "state": "partlycloudy",
                        "attributes": {"temperature": 64, "temperature_unit": "F", "humidity": 48},
                    }
                ],
            )
        if request.url.path == "/System/Info/Public":
            return httpx.Response(200, json={"ServerName": "mediaserver", "Version": "10.10.3"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    orig_client = httpx.AsyncClient

    def mock_client(*args, **kwargs):
        kwargs["transport"] = transport
        return orig_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_client)

    settings = Settings(ha_url="http://mock-ha:8123/api", ha_token="test-token", jellyfin_url="http://mock-jf:8096", jellyfin_api_key="k")
    reg = ToolRegistry(settings)

    ha_res = await reg.execute("home_assistant", {"action": "get_weather"})
    assert "64 F" in ha_res["summary"]
    assert ha_res["telemetry"]["title"] == "Weather"

    jf_res = await reg.execute("media_jellyfin", {"action": "status"})
    assert "mediaserver" in jf_res["summary"]
    assert jf_res["telemetry"]["title"] == "mediaserver"


@pytest.mark.asyncio
async def test_server_disk_ssh_failure_is_spoken_plainly(monkeypatch):
    import asyncio

    from server.tools import server_disk

    class FakeProc:
        returncode = 255

        async def communicate(self):
            return b"", b"user@server: Permission denied (publickey,password)."

    async def fake_exec(*_a, **_k):
        return FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    result = await server_disk.run({}, Settings(server_ssh_target="user@server"))
    assert "won't let me in" in result["summary"]
    assert "Permission denied" not in result["summary"]
    assert "Permission denied" in result["telemetry"]["metrics"][0]["value"]

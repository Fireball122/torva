"""The connection record of the last 24 hours: what the display and the server each noted, and what is said about it."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from server import main as main_module
from server.link_log import KEEP_S, LinkLog
from server.main import create_app
from server.tools import device as device_tool

ECHO = "echo-show-5"
NOW = 1_800_000_000.0


def _notes(*rows: tuple[float, str, dict[str, Any]], first: int = 1) -> list[dict[str, Any]]:
    """(seconds before NOW, kind, more) as the app sends them."""
    return [{"id": first + i, "t": NOW - ago, "kind": kind, **more} for i, (ago, kind, more) in enumerate(rows)]


def _merge(log: LinkLog, *rows: tuple[float, str, dict[str, Any]], first: int = 1) -> int:
    return log.merge(ECHO, NOW, _notes(*rows, first=first), now=NOW)


def test_drops_stalls_and_their_cause() -> None:
    log = LinkLog()
    assert log.summary(ECHO, now=NOW) is None  # an app that keeps no record is not "never dropped"
    seen = _merge(
        log,
        (7200, "start", {}), (7195, "up", {}),
        (3600, "down", {"s": 10.0}), (3590, "up", {}),  # silent for ten seconds before it was noticed
        (1800, "wifi_off", {}), (1799, "down", {"wifi": False}), (1794, "up", {}),
        (600, "slow", {"s": 4.0}),
    )
    assert seen == 8 == log.seen(ECHO)
    s = log.summary(ECHO, now=NOW)
    assert s is not None
    assert [(d["seconds"], d["cause"]) for d in s["drops"]] == [(20.0, "no answer"), (5.0, "wifi")]
    assert s["drops"][0]["at"] == NOW - 3610 and s["stalls"] == [{"at": NOW - 604, "seconds": 4.0}]
    assert s["short"] == "2 drops, 1 stall in the last 2 hours, 25 seconds offline"
    assert "dropped twice, 25 seconds in all. The longest was 20 seconds, " in s["spoken"] and "stalled once" in s["spoken"]


def test_a_quiet_day_says_how_long_it_was_watched() -> None:
    log = LinkLog()
    _merge(log, (1200, "start", {}), (1199, "up", {}))
    s = log.summary(ECHO, now=NOW)
    assert s is not None and s["spoken"] == "In the last 20 minutes the connection never dropped."
    assert s["short"] == "No drops in the last 20 minutes"


def test_a_restart_of_the_server_or_the_display_is_not_a_drop(tmp_path: Path) -> None:
    log = LinkLog()
    log.open(tmp_path / "link.jsonl", now=NOW - 5000)
    log.connected(ECHO, now=NOW - 4990)
    _merge(log, (4995, "start", {}), (4990, "up", {}), (3000, "down", {}))
    log.open(tmp_path / "link.jsonl", now=NOW - 2985)  # deployed
    log.connected(ECHO, now=NOW - 2980)
    _merge(log, (2980, "up", {}), (1000, "start", {}), (990, "up", {}), first=4)  # the app was updated
    log.connected(ECHO, now=NOW - 990)
    s = log.summary(ECHO, now=NOW)
    assert s is not None and s["drops"] == []
    assert s["server_restarts"] == 1 and s["app_starts"] == 1
    assert s["server_side"]["reconnects"] == 1  # the server alone cannot tell the update from a drop


def test_both_ends_note_a_late_heartbeat() -> None:
    log = LinkLog()
    _merge(log, (100, "start", {}), (99, "up", {}))
    log.connected(ECHO, now=NOW - 99)
    for ago in (94, 89, 78, 73):
        log.ping(ECHO, now=NOW - ago)
    s = log.summary(ECHO, now=NOW)
    assert s is not None and s["server_side"] == {"reconnects": 0, "late_heartbeats": 1, "longest_late_s": 6.0}


def test_the_same_notes_twice_count_once_and_a_wrong_clock_is_corrected() -> None:
    log = LinkLog()
    rows = _notes((100, "start", {}), (99, "up", {}), (50, "down", {}), (40, "up", {}))
    assert log.merge(ECHO, NOW + 300, [{**r, "t": r["t"] + 300} for r in rows], now=NOW) == 4
    assert log.merge(ECHO, NOW, rows, now=NOW) == 4
    s = log.summary(ECHO, now=NOW)
    assert s is not None and [d["at"] for d in s["drops"]] == [NOW - 50]


def test_nonsense_from_the_network_is_left_out() -> None:
    log = LinkLog()
    bad = [
        None, 7, {"id": 1}, {"id": True, "t": NOW, "kind": "up"}, {"id": 2, "t": "x", "kind": "up"},
        {"id": 3, "t": NOW, "kind": "evil"}, {"id": 4, "t": float("nan"), "kind": "up"}, {"id": 1e300, "t": NOW, "kind": "up"},
    ]
    assert log.merge(ECHO, None, bad, now=NOW) == 0
    assert log.merge(ECHO, None, "events", now=NOW) == 0
    assert log.merge(ECHO, None, [{"id": 5, "t": NOW, "kind": "slow"}], now=NOW) == 5  # no length: must not break the summary
    s = log.summary(ECHO, now=NOW)
    assert s is not None and s["stalls"] == []


def test_it_survives_a_restart_and_forgets_after_a_day(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "data" / "link.jsonl"
    log = LinkLog()
    log.open(path, now=NOW - 3 * KEEP_S)
    _merge(
        log, (3 * KEEP_S, "start", {}), (3 * KEEP_S, "up", {}), (2 * KEEP_S, "down", {}), (2 * KEEP_S - 9, "up", {}),
        (60, "down", {}), (50, "up", {}),
    )
    with path.open("a") as f:
        f.write('{"device": "echo')  # the power went out in the middle of a line
    again = LinkLog()
    again.open(path, now=NOW)
    assert "1 unreadable" in caplog.text and again.seen(ECHO) == 6
    s = again.summary(ECHO, now=NOW)
    assert s is not None and len(s["drops"]) == 1 and s["hours"] == 24.0
    kept = [json.loads(line) for line in path.read_text().splitlines()]
    assert [r["kind"] for r in kept if r["side"] == "app"] == ["up", "down", "up"]


def test_over_the_wire(monkeypatch: pytest.MonkeyPatch) -> None:
    log = LinkLog()
    for module in (main_module, device_tool):
        monkeypatch.setattr(module, "LINKS", log)

    def answer(ws: Any, kind: str) -> dict[str, Any]:
        while (frame := ws.receive_json())["type"] != kind:
            pass
        return dict(frame)

    with TestClient(create_app()) as client:
        assert client.get("/api/link").json()["recorded"] is False
        with client.websocket_connect(f"/ws/device?device_id={ECHO}") as ws:
            assert answer(ws, "init")["link_seen"] == 0
            assert client.get("/api/link").json() == {"device_id": ECHO, "connected": True, "recorded": False}
            ws.send_json({"type": "link_ping", "id": 77})
            pong = answer(ws, "link_pong")
            assert pong["id"] == 77 and pong["busy_s"] >= 0
            t = time.time()
            events = [{"id": 5, "t": t - 60, "kind": "start"}, {"id": 6, "t": t - 59, "kind": "up"}]
            ws.send_json({"type": "link_log", "now": t, "events": events})
            assert answer(ws, "link_ack")["id"] == 6
            body = client.get("/api/link").json()
            assert body["connected"] is True and body["recorded"] is True and body["device_id"] == ECHO and body["drops"] == []
        with client.websocket_connect(f"/ws/device?device_id={ECHO}") as ws:
            assert answer(ws, "init")["link_seen"] == 6

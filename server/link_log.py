"""The last 24 hours of every display's connection, written down on both ends.

The display app (1.10 on) notes each drop and stall itself, also while it is cut off, and hands its notes over once it is
back (`link_log` frames). The server notes what it saw: connections, and heartbeats (`link_ping`) that came late. The app
knows whether its Wi-Fi was gone or only the server did not answer; the server knows when it was restarted itself.
"""
from __future__ import annotations

import json
import logging
import os
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from server.later import spoken_when
from server.timers import format_duration

logger = logging.getLogger("torva.link")

KEEP_S = 24 * 3600
MAX_EVENTS = 8000  # per display and side; a link that drops every ten seconds fills it in a day
PING_S = 5.0  # LinkLog.kt sends one this often
STALL_S = 2.0  # later than this is a stall, on both ends
_APP_KINDS = {"start", "up", "down", "slow", "wifi_off", "wifi_on"}
_SERVER = ("", "server")

Event = dict[str, Any]


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) < 1e14 else None


class LinkLog:
    def __init__(self) -> None:
        self._path: Path | None = None
        self._lines = 0
        self._events: dict[tuple[str, str], deque[Event]] = {}
        self._pinged: dict[str, float] = {}

    # ------------------------------------------------------------------ writing
    def open(self, path: Path, now: float | None = None) -> None:
        """Read what the last run left, and note that the server was away until now."""
        self._events.clear()
        self._pinged.clear()
        self._path = path
        now = now or time.time()
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            text = ""
        broken = 0
        for line in text.splitlines():
            try:
                row = json.loads(line)
                key = (str(row.pop("device")), str(row.pop("side")))
                row["t"] = float(row["t"])
            except (ValueError, KeyError, TypeError, AttributeError):
                broken += 1  # the server was killed in the middle of a line
                continue
            self._events.setdefault(key, deque(maxlen=MAX_EVENTS)).append(row)
        if broken:
            logger.warning("%d unreadable lines in %s were left out", broken, path.name)
        self._rewrite(now)
        self._note(_SERVER, {"t": now, "kind": "start"})

    def connected(self, device_id: str, now: float | None = None) -> None:
        if device_id.startswith("phone-"):
            return  # comes and goes with its owner
        now = now or time.time()
        self._pinged[device_id] = now
        self._note((device_id, "server"), {"t": now, "kind": "connect"})

    def ping(self, device_id: str, now: float | None = None) -> None:
        now = now or time.time()
        late = now - self._pinged.get(device_id, now) - PING_S
        self._pinged[device_id] = now
        if late > STALL_S:
            self._note((device_id, "server"), {"t": now, "kind": "late", "s": round(late, 1)})

    def seen(self, device_id: str) -> int:
        """The newest note of this display that is here; the app sends what came after it."""
        return max((int(e["id"]) for e in self._events.get((device_id, "app"), ())), default=0)

    def merge(self, device_id: str, sent_at: Any, events: Any, now: float | None = None) -> int:
        now = now or time.time()
        clock = _number(sent_at)
        ahead = clock - now if clock is not None and abs(clock - now) > STALL_S else 0.0
        seen = self.seen(device_id)
        for raw in events[:MAX_EVENTS] if isinstance(events, list) else []:
            if not isinstance(raw, dict) or raw.get("kind") not in _APP_KINDS:
                continue
            number, t = _number(raw.get("id")), _number(raw.get("t"))
            if number is None or t is None or number <= seen:
                continue
            seen = int(number)
            event: Event = {"id": seen, "t": round(t - ahead, 3), "kind": raw["kind"]}
            if seconds := _number(raw.get("s")):
                event["s"] = max(0.0, seconds)
            if raw.get("wifi") is False:
                event["wifi"] = False
            if rssi := _number(raw.get("rssi")):
                event["rssi"] = int(rssi)
            self._note((device_id, "app"), event)
        return seen

    def _note(self, key: tuple[str, str], event: Event) -> None:
        self._events.setdefault(key, deque(maxlen=MAX_EVENTS)).append(event)
        if self._path is None:
            return
        try:
            if self._lines > 2 * MAX_EVENTS:
                self._rewrite(event["t"])
                return
            with self._path.open("a", encoding="utf-8") as f:
                f.write(self._line(key, event))
            self._lines += 1
        except OSError as exc:
            logger.warning("the connection record could not be saved: %s", exc)

    @staticmethod
    def _line(key: tuple[str, str], event: Event) -> str:
        return json.dumps({"device": key[0], "side": key[1], **event}) + "\n"

    def _rewrite(self, now: float) -> None:
        """Forget what is older than a day. The newest older note stays: it tells how long there has been a record."""
        for events in self._events.values():
            while len(events) > 1 and events[1]["t"] < now - KEEP_S:
                events.popleft()
        lines = [self._line(key, e) for key, events in self._events.items() for e in events]
        self._lines = len(lines)
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fresh = self._path.with_suffix(".new")
        fresh.write_text("".join(lines), encoding="utf-8")
        os.replace(fresh, self._path)

    # ------------------------------------------------------------------ reading
    def summary(self, device_id: str, now: float | None = None) -> dict[str, Any] | None:
        """What both ends noted in the last day; None while the display's app is too old to keep a record."""
        now = now or time.time()
        app = list(self._events.get((device_id, "app"), ()))
        if not app:
            return None
        since = max(app[0]["t"], now - KEEP_S)
        server_starts = [e["t"] for e in self._events.get(_SERVER, ())]
        wifi_off = [e["t"] for e in app if e["kind"] == "wifi_off"]
        drops: list[dict[str, Any]] = []
        stalls: list[dict[str, Any]] = []
        app_starts = server_restarts = 0
        down: Event | None = None
        for e in app:
            if e["kind"] == "slow":
                if e["t"] >= since and "s" in e:
                    stalls.append({"at": e["t"] - e["s"], "seconds": round(e["s"], 1)})
            elif e["kind"] == "down" and down is None:
                down = e
            elif e["kind"] in {"up", "start"}:
                app_starts += e["kind"] == "start" and e["t"] > since
                if down is None:
                    continue
                start, end, wifi = down["t"] - down.get("s", 0.0), e["t"], down.get("wifi", True)
                down = None
                if end < since:
                    continue
                if any(start - PING_S <= t <= end for t in server_starts):
                    server_restarts += 1
                    continue
                gone = not wifi or any(start - PING_S <= t <= end for t in wifi_off)
                drops.append({"at": start, "seconds": round(end - start, 1), "cause": "wifi" if gone else "no answer"})
        out: dict[str, Any] = {
            "since": since,
            "hours": round((now - since) / 3600, 1),
            "drops": drops,
            "stalls": stalls,
            "app_starts": app_starts,
            "server_restarts": server_restarts,
            "server_side": self._server_side(device_id, since, server_starts),
        }
        return {**out, "short": _short(out, now), "spoken": _spoken(out, now)}

    def _server_side(self, device_id: str, since: float, server_starts: Iterable[float]) -> dict[str, Any]:
        """The same day seen from here. The first connection after a start of the server is not a reconnect."""
        starts = sorted(server_starts)
        reconnects, late, last = 0, [], 0.0
        for e in self._events.get((device_id, "server"), ()):
            if e["kind"] == "connect":
                first = last == 0.0 or any(last < t <= e["t"] for t in starts)
                reconnects += not first and e["t"] >= since
                last = e["t"]
            elif e["t"] >= since:
                late.append(e["s"])
        return {"reconnects": reconnects, "late_heartbeats": len(late), "longest_late_s": max(late, default=0.0)}


def _times(n: int) -> str:
    return {1: "once", 2: "twice"}.get(n, f"{n} times")


def _span(out: dict[str, Any], now: float) -> str:
    hours = round((now - out["since"]) / 3600)
    if hours >= 2:
        return f"the last {hours} hours"
    minutes = max(1, round((now - out["since"]) / 60))
    return f"the last {minutes} minutes" if minutes > 1 else "the last minute"


def _seconds(value: float) -> str:
    return format_duration(max(1, round(value)))


def _short(out: dict[str, Any], now: float) -> str:
    drops, stalls = out["drops"], len(out["stalls"])
    said = f"{len(drops)} {'drop' if len(drops) == 1 else 'drops'}" if drops else "No drops"
    if stalls:
        said += f", {stalls} {'stall' if stalls == 1 else 'stalls'}"
    said += f" in {_span(out, now)}"
    return f"{said}, {_seconds(sum(d['seconds'] for d in drops))} offline" if drops else said


def _spoken(out: dict[str, Any], now: float) -> str:
    drops, stalls = out["drops"], len(out["stalls"])
    span = f"In {_span(out, now)}"
    if not drops:
        said = f"{span} the connection never dropped"
        return f"{said}, but it stalled {_times(stalls)}." if stalls else f"{said}."
    worst = max(drops, key=lambda d: d["seconds"])
    when = spoken_when(datetime.fromtimestamp(worst["at"]), datetime.fromtimestamp(now))
    if len(drops) == 1:
        said = f"{span} the connection dropped once, for {_seconds(worst['seconds'])}, {when}."
    else:
        said = (
            f"{span} the connection dropped {_times(len(drops))}, {_seconds(sum(d['seconds'] for d in drops))} in all. "
            f"The longest was {_seconds(worst['seconds'])}, {when}."
        )
    return f"{said} It also stalled {_times(stalls)}." if stalls else said


LINKS = LinkLog()

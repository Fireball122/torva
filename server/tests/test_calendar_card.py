"""Calendar card: card shape, filters, free/busy, failure honesty and URL secrecy."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from server.config import Settings
from server.tools import calendar as cal

DEN = ZoneInfo("America/Denver")
SECRET = "SECRETTOKEN123"
HOME_URL = f"https://h.test/private/{SECRET}/basic.ics"
SAM_URL = f"https://s.test/private/{SECRET}-sam/basic.ics"


def _ics(*events: str) -> str:
    return "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n" + "".join(events) + "END:VCALENDAR\r\n"


def _ev(*lines: str) -> str:
    return "BEGIN:VEVENT\r\n" + "".join(f"{ln}\r\n" for ln in lines) + "END:VEVENT\r\n"


def _t(day: int, hhmm: str) -> str:
    return f"DTSTART;TZID=America/Denver:202603{day:02d}T{hhmm}00"


HOME = _ics(
    _ev("UID:1", _t(9, "0700"), "DTEND;TZID=America/Denver:20260309T073000", "SUMMARY:Early run"),
    _ev("UID:2", _t(9, "1400"), "DTEND;TZID=America/Denver:20260309T153000", "SUMMARY:Dentist", "LOCATION:Main St"),
    _ev("UID:3", "DTSTART;VALUE=DATE:20260309", "SUMMARY:Bank holiday"),
    _ev("UID:4", "DTSTART;VALUE=DATE:20260309", "DTEND;VALUE=DATE:20260312", "SUMMARY:Conference"),
    _ev("UID:5", _t(10, "0900"), "SUMMARY:Tomorrow thing"),
    _ev("UID:6", _t(13, "1800"), "SUMMARY:Pizza"),
)
SAM = _ics(_ev("UID:9", _t(9, "1100"), "DTEND;TZID=America/Denver:20260309T120000", "SUMMARY:Soccer"))


def _now(h: int = 8, m: int = 0) -> datetime:
    return datetime(2026, 3, 9, h, m, tzinfo=DEN)  # a Monday


@pytest.fixture(autouse=True)
def _state(monkeypatch: pytest.MonkeyPatch) -> None:
    cal._cache.clear()
    monkeypatch.setattr(cal, "_tz_from_config", lambda: DEN)
    monkeypatch.setattr(cal, "_now", lambda tz: _now())
    monkeypatch.setattr(cal, "_local_events", lambda *a: [])


def _mock_http(monkeypatch: pytest.MonkeyPatch, handler: Any) -> list[str]:
    seen: list[str] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return handler(request)

    orig = httpx.AsyncClient

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(wrapped)
        return orig(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    return seen


def _two_feeds(monkeypatch: pytest.MonkeyPatch, sam_down: bool = False) -> None:
    monkeypatch.setenv(cal.ENV_VAR, f"home={HOME_URL},Sam={SAM_URL}")

    def handler(req: httpx.Request) -> httpx.Response:
        if "s.test" in str(req.url):
            if sam_down:
                raise httpx.ConnectError(f"cannot connect to {req.url}", request=req)
            return httpx.Response(200, text=SAM)
        return httpx.Response(200, text=HOME)

    _mock_http(monkeypatch, handler)


@pytest.mark.asyncio
async def test_today_card_shape_flags_and_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cal, "_now", lambda tz: _now(10, 0))
    _two_feeds(monkeypatch)
    out = await cal.run({"action": "today"}, Settings())
    card = out["card"]
    assert card["type"] == "calendar" and card["range"] == "today"
    assert card["calendars"] == ["home", "Sam"]
    assert len(card["days"]) == 1 and card["days"][0]["label"] == "Today" and card["days"][0]["date"] == "2026-03-09"
    events = card["days"][0]["events"]
    titles = [e["title"] for e in events]
    # all-day first, then timed by start
    assert titles == ["Bank holiday", "Conference", "Early run", "Soccer", "Dentist"]
    by = {e["title"]: e for e in events}
    assert set(by["Dentist"]) == {"title", "start", "end", "all_day", "calendar", "location", "past"}
    assert by["Dentist"]["location"] == "Main St" and by["Dentist"]["calendar"] == "home"
    assert by["Dentist"]["start"] == "2026-03-09T14:00:00-06:00"
    assert by["Bank holiday"]["all_day"] is True and by["Dentist"]["all_day"] is False
    # at 10:00 only the finished events are past
    assert by["Early run"]["past"] is True and by["Dentist"]["past"] is False and by["Bank holiday"]["past"] is False
    assert card["total"] == 5
    # stable: running again gives identical order
    again = await cal.run({"action": "today"}, Settings())
    assert again["card"] == card


@pytest.mark.asyncio
async def test_multi_day_event_shows_on_each_day_and_week_has_seven_days(monkeypatch: pytest.MonkeyPatch) -> None:
    _two_feeds(monkeypatch)
    out = await cal.run({"action": "week"}, Settings())
    card = out["card"]
    assert card["range"] == "week" and len(card["days"]) == 7
    has_conf = [d["date"] for d in card["days"] if any(e["title"] == "Conference" for e in d["events"])]
    assert has_conf == ["2026-03-09", "2026-03-10", "2026-03-11"]  # end date is exclusive
    assert card["days"][1]["label"] == "Tomorrow"
    assert card["days"][3]["events"] == []  # empty days stay in the card so the UI can say "Nothing on"
    assert all(not e["past"] for d in card["days"][1:] for e in d["events"])


@pytest.mark.asyncio
async def test_tomorrow_and_next(monkeypatch: pytest.MonkeyPatch) -> None:
    _two_feeds(monkeypatch)
    tomorrow = await cal.run({"action": "tomorrow"}, Settings())
    assert tomorrow["card"]["range"] == "tomorrow"
    assert [e["title"] for e in tomorrow["card"]["days"][0]["events"]] == ["Conference", "Tomorrow thing"]
    nxt = await cal.run({"action": "next"}, Settings())
    assert nxt["summary"] == "Your next event is Soccer at 11 AM."  # 07:00 run is past; Sam's 11:00 beats the 14:00 dentist
    assert nxt["card"]["range"] == "today"


@pytest.mark.asyncio
async def test_next_with_nothing_has_no_days(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(cal.ENV_VAR, f"home={HOME_URL}")
    _mock_http(monkeypatch, lambda req: httpx.Response(200, text=_ics()))
    out = await cal.run({"action": "next"}, Settings())
    assert out["card"]["days"] == [] and out["card"]["total"] == 0
    assert "Nothing coming up" in out["summary"]


@pytest.mark.asyncio
async def test_calendar_name_filter_case_insensitive_and_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    _two_feeds(monkeypatch)
    sam = await cal.run({"action": "today", "calendar": "SAM"}, Settings())
    assert sam["card"]["calendars"] == ["Sam"] and sam["card"]["title"] == "Sam: Today"
    assert [e["title"] for e in sam["card"]["days"][0]["events"]] == ["Soccer"]
    missing = await cal.run({"action": "today", "calendar": "Kim"}, Settings())
    assert "don't have a calendar called Kim" in missing["summary"]
    assert "card" not in missing


@pytest.mark.asyncio
async def test_free_busy(monkeypatch: pytest.MonkeyPatch) -> None:
    _two_feeds(monkeypatch)
    free = await cal.run({"action": "free", "day": "tomorrow", "time": "15:00"}, Settings())
    assert free["summary"] == "You're free at 3 PM tomorrow."
    assert free["card"]["range"] == "tomorrow"
    busy = await cal.run({"action": "free", "day": "today", "time": "14:30"}, Settings())
    assert busy["summary"] == "No, you have Dentist from 2 PM to 3:30 PM today."
    # all-day events do not make you busy
    assert (await cal.run({"action": "free", "time": "13:00"}, Settings()))["summary"] == "You're free at 1 PM today."
    ask = await cal.run({"action": "free"}, Settings())
    assert "What time" in ask["summary"] and "card" not in ask


@pytest.mark.asyncio
async def test_spoken_summary_is_short(monkeypatch: pytest.MonkeyPatch) -> None:
    many = _ics(*[_ev(f"UID:{i}", _t(9, f"{9 + i:02d}00"), f"SUMMARY:E{i}") for i in range(10)])
    monkeypatch.setenv(cal.ENV_VAR, f"home={HOME_URL}")
    _mock_http(monkeypatch, lambda req: httpx.Response(200, text=many))
    out = await cal.run({"action": "today"}, Settings())
    assert out["summary"].endswith("E0 at 9 AM, E1 at 10 AM, E2 at 11 AM and 7 more.")


@pytest.mark.asyncio
async def test_caps_per_day_and_total(monkeypatch: pytest.MonkeyPatch) -> None:
    many = _ics(*[_ev(f"UID:{i}", _t(9, f"{i % 24:02d}00"), f"SUMMARY:E{i:02d}") for i in range(30)])
    monkeypatch.setenv(cal.ENV_VAR, f"home={HOME_URL}")
    _mock_http(monkeypatch, lambda req: httpx.Response(200, text=many))
    day = (await cal.run({"action": "today"}, Settings()))["card"]["days"][0]
    assert len(day["events"]) == cal.MAX_CARD_EVENTS_PER_DAY and day["more"] == 30 - cal.MAX_CARD_EVENTS_PER_DAY
    monkeypatch.setattr(cal, "MAX_CARD_EVENTS", 5)
    day = (await cal.run({"action": "today"}, Settings()))["card"]["days"][0]
    assert len(day["events"]) == 5


@pytest.mark.asyncio
async def test_no_links_says_how_to_add_something(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(cal.ENV_VAR, raising=False)
    out = await cal.run({"action": "week"}, Settings())
    assert cal.HOW_TO_ADD in out["summary"] and ".md" not in out["summary"]  # a person hears this, not a file name
    assert out["card"]["total"] == 0


@pytest.mark.asyncio
async def test_failed_feed_is_named_and_others_still_show(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    _two_feeds(monkeypatch, sam_down=True)
    with caplog.at_level("DEBUG"):
        out = await cal.run({"action": "today"}, Settings())
    assert out["summary"].endswith("I couldn't reach Sam's calendar.")
    assert out["card"]["calendars"] == ["home"] and out["card"]["unavailable"] == ["Sam"]
    assert any(e["title"] == "Dentist" for e in out["card"]["days"][0]["events"])
    for blob in (out["summary"], str(out["card"]), str(out["telemetry"]), caplog.text):
        assert SECRET not in blob and "h.test" not in blob and "s.test" not in blob


@pytest.mark.asyncio
async def test_stale_cache_served_when_refresh_fails(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv(cal.ENV_VAR, f"home={HOME_URL}")
    state = {"down": False}

    def handler(req: httpx.Request) -> httpx.Response:
        if state["down"]:
            raise httpx.ReadTimeout(f"timeout for {req.url}", request=req)
        return httpx.Response(200, text=HOME)

    _mock_http(monkeypatch, handler)
    first = await cal.run({"action": "today"}, Settings())
    cal._cache[HOME_URL] = (cal._cache[HOME_URL][0] - cal.CACHE_SECONDS - 1, cal._cache[HOME_URL][1])  # expire it
    state["down"] = True
    with caplog.at_level("DEBUG"):
        second = await cal.run({"action": "today"}, Settings())
    assert second["card"] == first["card"] and "couldn't" not in second["summary"]
    assert SECRET not in caplog.text


@pytest.mark.asyncio
async def test_adding_an_event_asks_for_what_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(cal.ENV_VAR, raising=False)
    out = await cal.run({"action": "add"}, Settings())
    assert out["summary"] == "What should I put on your calendar?" and "card" not in out

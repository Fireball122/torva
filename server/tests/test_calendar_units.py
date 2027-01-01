"""Tests for the calendar tool's feeds and the units/arithmetic tool."""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from server.config import Settings
from server.tools import calendar as cal
from server.tools import units

DEN = ZoneInfo("America/Denver")
SECRET_URL = "https://calendar.example.com/private/SECRETTOKEN123/basic.ics"


@pytest.fixture(autouse=True)
def _no_local_events(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cal, "_local_events", lambda *a: [])


def _ics(*events: str, extra: str = "") -> str:
    return "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n" + extra + "".join(events) + "END:VCALENDAR\r\n"


def _ev(*lines: str) -> str:
    return "BEGIN:VEVENT\r\n" + "".join(f"{ln}\r\n" for ln in lines) + "END:VEVENT\r\n"


def _occ(text: str, start: datetime, end: datetime) -> list[cal.Occurrence]:
    return cal.occurrences_between(cal.parse_ics(text, DEN), start, end, DEN, "home")


def _day(y: int, m: int, d: int) -> tuple[datetime, datetime]:
    s = datetime(y, m, d, tzinfo=DEN)
    return s, datetime(y, m, d, tzinfo=DEN) + timedelta(days=1)


def _starts(occs: list[cal.Occurrence]) -> list[Any]:
    return [o.start for o in occs]


# ------------------------------------------------------------------ calendar: parsing


def test_parse_env_names_bare_and_webcal() -> None:
    feeds = cal.parse_calendar_env("home=webcal://x.test/a.ics?k=1, https://y.test/b.ics ,junk,work=http://z.test/c")
    assert feeds == [
        ("home", "https://x.test/a.ics?k=1"),
        ("calendar 2", "https://y.test/b.ics"),
        ("work", "http://z.test/c"),
    ]
    assert cal.parse_calendar_env("") == []
    assert cal.parse_calendar_env(None) == []


def test_folded_lines_and_escapes() -> None:
    text = _ics(_ev(
        "UID:a1",
        "DTSTART:20260310T150000Z",
        "DTEND:20260310T160000Z",
        "SUMMARY:Dentist appoint",
        " ment\\, downtown",
    ))
    occs = _occ(text, *_day(2026, 3, 10))
    assert [o.title for o in occs] == ["Dentist appointment, downtown"]
    assert occs[0].start == datetime(2026, 3, 10, 9, 0, tzinfo=DEN)


def test_tzid_utc_and_floating() -> None:
    text = _ics(
        _ev("UID:1", "DTSTART;TZID=America/New_York:20260310T110000", "SUMMARY:NY"),
        _ev("UID:2", "DTSTART:20260310T160000Z", "SUMMARY:UTC"),
        _ev("UID:3", "DTSTART:20260310T090000", "SUMMARY:Floating"),
        _ev("UID:4", "DTSTART;TZID=Mountain Standard Time:20260310T100000", "SUMMARY:Windows"),
    )
    occs = {o.title: o.start for o in _occ(text, *_day(2026, 3, 10))}
    assert occs["NY"] == datetime(2026, 3, 10, 9, 0, tzinfo=DEN)
    assert occs["UTC"] == datetime(2026, 3, 10, 10, 0, tzinfo=DEN)
    assert occs["Floating"].hour == 9
    assert occs["Windows"].hour == 10


def test_all_day_single_and_multi_day() -> None:
    text = _ics(
        _ev("UID:1", "DTSTART;VALUE=DATE:20260310", "DTEND;VALUE=DATE:20260311", "SUMMARY:Bin day"),
        _ev("UID:2", "DTSTART;VALUE=DATE:20260309", "DTEND;VALUE=DATE:20260312", "SUMMARY:Trip"),
    )
    assert {o.title for o in _occ(text, *_day(2026, 3, 10))} == {"Bin day", "Trip"}
    # DTEND is exclusive: the trip is over on the 12th, bins are not on the 11th.
    assert [o.title for o in _occ(text, *_day(2026, 3, 11))] == ["Trip"]
    assert _occ(text, *_day(2026, 3, 12)) == []
    assert all(o.all_day for o in _occ(text, *_day(2026, 3, 10)))


def test_event_without_end_and_with_duration() -> None:
    text = _ics(
        _ev("UID:1", "DTSTART:20260310T150000Z", "SUMMARY:Point"),
        _ev("UID:2", "DTSTART:20260310T150000Z", "DURATION:PT90M", "SUMMARY:Long"),
    )
    occs = {o.title: o for o in _occ(text, *_day(2026, 3, 10))}
    assert occs["Point"].end == occs["Point"].start
    assert occs["Long"].end - occs["Long"].start == timedelta(minutes=90)


def test_cancelled_and_unreadable_events_skipped() -> None:
    text = _ics(
        _ev("UID:1", "DTSTART:20260310T150000Z", "STATUS:CANCELLED", "SUMMARY:Gone"),
        _ev("UID:2", "DTSTART:notadate", "SUMMARY:Broken"),
        _ev("UID:3", "SUMMARY:No start"),
        _ev("UID:4", "DTSTART:20260310T150000Z", "SUMMARY:Fine", "BEGIN:VALARM", "SUMMARY:Alarm text",
            "END:VALARM"),
    )
    assert [o.title for o in _occ(text, *_day(2026, 3, 10))] == ["Fine"]


def test_malformed_ics_raises() -> None:
    with pytest.raises(cal.CalendarError):
        cal.parse_ics("<html>not a calendar</html>", DEN)
    with pytest.raises(cal.CalendarError):
        cal.parse_ics("", DEN)


# ------------------------------------------------------------------ calendar: recurrence


def test_rrule_daily_interval_count() -> None:
    text = _ics(_ev("UID:1", "DTSTART;TZID=America/Denver:20260302T090000",
                    "RRULE:FREQ=DAILY;INTERVAL=2;COUNT=3", "SUMMARY:Pills"))
    occs = _occ(text, datetime(2026, 3, 1, tzinfo=DEN), datetime(2026, 3, 31, tzinfo=DEN))
    assert [o.start.day for o in occs] == [2, 4, 6]


def test_rrule_weekly_byday_until_and_exdate() -> None:
    text = _ics(_ev(
        "UID:1", "DTSTART;TZID=America/Denver:20260302T180000",
        "RRULE:FREQ=WEEKLY;BYDAY=MO,WE;UNTIL=20260316T000000Z",
        "EXDATE;TZID=America/Denver:20260304T180000",
        "SUMMARY:Class",
    ))
    occs = _occ(text, datetime(2026, 3, 1, tzinfo=DEN), datetime(2026, 4, 30, tzinfo=DEN))
    # Mar 2 (Mon), Mar 4 excluded, Mar 9, Mar 11, Mar 16 18:00 local is after the UTC until.
    assert [o.start.day for o in occs] == [2, 9, 11]


def test_rrule_weekly_interval_two() -> None:
    text = _ics(_ev("UID:1", "DTSTART;TZID=America/Denver:20260303T100000",
                    "RRULE:FREQ=WEEKLY;INTERVAL=2", "SUMMARY:Bins"))
    occs = _occ(text, datetime(2026, 3, 1, tzinfo=DEN), datetime(2026, 4, 5, tzinfo=DEN))
    assert [o.start.day for o in occs] == [3, 17, 31]


def test_rrule_monthly_day_and_nth_weekday_and_clipping() -> None:
    first_mon = _ics(_ev("UID:1", "DTSTART;TZID=America/Denver:20260105T090000",
                         "RRULE:FREQ=MONTHLY;BYDAY=1MO;COUNT=4", "SUMMARY:Board"))
    occs = _occ(first_mon, datetime(2026, 1, 1, tzinfo=DEN), datetime(2026, 12, 31, tzinfo=DEN))
    assert [(o.start.month, o.start.day) for o in occs] == [(1, 5), (2, 2), (3, 2), (4, 6)]

    last_fri = _ics(_ev("UID:2", "DTSTART;TZID=America/Denver:20260130T090000",
                        "RRULE:FREQ=MONTHLY;BYDAY=-1FR;COUNT=3", "SUMMARY:Drinks"))
    occs = _occ(last_fri, datetime(2026, 1, 1, tzinfo=DEN), datetime(2026, 12, 31, tzinfo=DEN))
    assert [(o.start.month, o.start.day) for o in occs] == [(1, 30), (2, 27), (3, 27)]

    # The 31st skips months that do not have one, rather than crashing or drifting.
    thirty_first = _ics(_ev("UID:3", "DTSTART;TZID=America/Denver:20260131T090000",
                            "RRULE:FREQ=MONTHLY;COUNT=3", "SUMMARY:Rent"))
    occs = _occ(thirty_first, datetime(2026, 1, 1, tzinfo=DEN), datetime(2026, 12, 31, tzinfo=DEN))
    assert [(o.start.month, o.start.day) for o in occs] == [(1, 31), (3, 31), (5, 31)]


def test_rrule_yearly_all_day_birthday() -> None:
    text = _ics(_ev("UID:1", "DTSTART;VALUE=DATE:20100620", "DTEND;VALUE=DATE:20100621",
                    "RRULE:FREQ=YEARLY", "SUMMARY:Birthday"))
    occs = _occ(text, datetime(2026, 6, 1, tzinfo=DEN), datetime(2026, 7, 1, tzinfo=DEN))
    assert _starts(occs) == [date(2026, 6, 20)]
    assert occs[0].all_day
    assert _occ(text, datetime(2026, 7, 1, tzinfo=DEN), datetime(2027, 6, 1, tzinfo=DEN)) == []


def test_rrule_bysetpos_last_weekday_and_first_of_set() -> None:
    last_wd = _ics(_ev("UID:1", "DTSTART;TZID=America/Denver:20260130T170000",
                       "RRULE:FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1;COUNT=4", "SUMMARY:Payday"))
    occs = _occ(last_wd, datetime(2026, 1, 1, tzinfo=DEN), datetime(2026, 12, 31, tzinfo=DEN))
    # Jan 30 (Fri), Feb 27 (Fri), Mar 31 (Tue), Apr 30 (Thu): never every weekday.
    assert [(o.start.month, o.start.day) for o in occs] == [(1, 30), (2, 27), (3, 31), (4, 30)]

    first_two = _ics(_ev("UID:2", "DTSTART;TZID=America/Denver:20260101T090000",
                         "RRULE:FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=1,2;COUNT=4", "SUMMARY:Early"))
    occs = _occ(first_two, datetime(2026, 1, 1, tzinfo=DEN), datetime(2026, 12, 31, tzinfo=DEN))
    assert [(o.start.month, o.start.day) for o in occs] == [(1, 1), (1, 2), (2, 2), (2, 3)]

    yearly = _ics(_ev("UID:3", "DTSTART;VALUE=DATE:20260101",
                      "RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=TH;BYSETPOS=4", "SUMMARY:Thanksgiving"))
    occs = _occ(yearly, datetime(2026, 1, 1, tzinfo=DEN), datetime(2028, 1, 1, tzinfo=DEN))
    assert _starts(occs) == [date(2026, 11, 26), date(2027, 11, 25)]


def test_hostile_interval_skips_only_that_event(caplog: pytest.LogCaptureFixture) -> None:
    text = _ics(
        _ev("UID:bad", "DTSTART;TZID=America/Denver:20260309T090000",
            "RRULE:FREQ=DAILY;INTERVAL=99999999", "SUMMARY:Hostile"),
        _ev("UID:bad2", "DTSTART;TZID=America/Denver:20260309T090000",
            "RRULE:FREQ=YEARLY;INTERVAL=99999999999", "SUMMARY:Hostile yearly"),
        _ev("UID:good", "DTSTART;TZID=America/Denver:20260309T100000", "SUMMARY:Good"),
    )
    with caplog.at_level("WARNING"):
        occs = _occ(text, *_day(2026, 3, 9))
    assert [o.title for o in occs] == ["Good"]
    assert "Hostile" not in caplog.text


def test_huge_count_is_bounded_and_fast() -> None:
    text = _ics(_ev("UID:1", "DTSTART;TZID=America/Denver:20260309T090000",
                    "RRULE:FREQ=DAILY;COUNT=999999999999", "SUMMARY:Forever"))
    t0 = time.monotonic()
    occs = _occ(text, *_day(2026, 3, 12))
    assert time.monotonic() - t0 < 2
    assert [o.title for o in occs] == ["Forever"]


@pytest.mark.asyncio
async def test_run_with_hostile_event_still_reports_good_one(monkeypatch: pytest.MonkeyPatch) -> None:
    feed = _ics(
        _ev("UID:bad", "DTSTART;TZID=America/Denver:20260309T090000",
            "RRULE:FREQ=DAILY;INTERVAL=99999999", "SUMMARY:Hostile"),
        _ev("UID:good", "DTSTART;TZID=America/Denver:20260309T100000", "SUMMARY:Good"),
    )
    monkeypatch.setenv(cal.ENV_VAR, "home=https://h.test/a.ics")
    _mock_http(monkeypatch, lambda req: httpx.Response(200, text=feed))
    out = await cal.run({"action": "today"}, Settings())
    assert out["summary"] == "You have 1 event today: Good at 10 AM."


def test_rrule_impossible_rule_terminates_quickly() -> None:
    text = _ics(_ev("UID:1", "DTSTART;VALUE=DATE:20240229", "RRULE:FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=30",
                    "SUMMARY:Never"), _ev("UID:2", "DTSTART:20260101T000000Z", "RRULE:FREQ=BOGUS", "SUMMARY:Bad"))
    t0 = time.monotonic()
    occs = _occ(text, datetime(2026, 1, 1, tzinfo=DEN), datetime(2026, 12, 31, tzinfo=DEN))
    assert time.monotonic() - t0 < 2
    assert [o.title for o in occs] == []


def test_recurrence_override_replaces_instance() -> None:
    text = _ics(
        _ev("UID:s", "DTSTART;TZID=America/Denver:20260302T090000", "RRULE:FREQ=DAILY;COUNT=3", "SUMMARY:Standup"),
        _ev("UID:s", "RECURRENCE-ID;TZID=America/Denver:20260303T090000",
            "DTSTART;TZID=America/Denver:20260303T140000", "SUMMARY:Standup moved"),
    )
    occs = _occ(text, datetime(2026, 3, 1, tzinfo=DEN), datetime(2026, 3, 10, tzinfo=DEN))
    assert [(o.title, o.start.day, o.start.hour) for o in occs] == [
        ("Standup", 2, 9), ("Standup moved", 3, 14), ("Standup", 4, 9),
    ]


# ------------------------------------------------------------------ calendar: DST


def test_weekly_local_time_survives_spring_forward() -> None:
    text = _ics(_ev("UID:1", "DTSTART;TZID=America/Denver:20260302T090000",
                    "RRULE:FREQ=WEEKLY;COUNT=3", "SUMMARY:Local"),
                _ev("UID:2", "DTSTART:20260302T160000Z", "RRULE:FREQ=WEEKLY;COUNT=3", "SUMMARY:Utc"))
    occs = _occ(text, datetime(2026, 3, 1, tzinfo=DEN), datetime(2026, 3, 31, tzinfo=DEN))
    local = [(o.start.day, o.start.hour) for o in occs if o.title == "Local"]
    utc = [(o.start.day, o.start.hour) for o in occs if o.title == "Utc"]
    assert local == [(2, 9), (9, 9), (16, 9)]  # wall clock stays 9 AM
    assert utc == [(2, 9), (9, 10), (16, 10)]  # absolute instant shifts after DST begins


def test_daily_across_fall_back_and_day_length() -> None:
    text = _ics(_ev("UID:1", "DTSTART;TZID=America/Denver:20261030T080000",
                    "RRULE:FREQ=DAILY;COUNT=4", "SUMMARY:Run"))
    occs = _occ(text, datetime(2026, 10, 29, tzinfo=DEN), datetime(2026, 11, 5, tzinfo=DEN))
    assert [(o.start.month, o.start.day, o.start.hour) for o in occs] == [
        (10, 30, 8), (10, 31, 8), (11, 1, 8), (11, 2, 8),
    ]
    now = datetime(2026, 11, 1, 7, 0, tzinfo=DEN)
    start, end = cal._window("today", now, DEN)
    utc = ZoneInfo("UTC")
    assert end.astimezone(utc) - start.astimezone(utc) == timedelta(hours=25)
    start, end = cal._window("today", datetime(2026, 3, 8, 7, 0, tzinfo=DEN), DEN)
    assert end.astimezone(utc) - start.astimezone(utc) == timedelta(hours=23)


def test_nonexistent_spring_forward_time_does_not_crash() -> None:
    text = _ics(_ev("UID:1", "DTSTART;TZID=America/Denver:20260307T023000",
                    "RRULE:FREQ=DAILY;COUNT=3", "SUMMARY:Night"))
    occs = _occ(text, datetime(2026, 3, 7, tzinfo=DEN), datetime(2026, 3, 11, tzinfo=DEN))
    assert len(occs) == 3


# ------------------------------------------------------------------ calendar: speech


def _now(h: int = 8, m: int = 0, day: int = 9) -> datetime:
    return datetime(2026, 3, day, h, m, tzinfo=DEN)  # a Monday


def test_summarise_today_variants() -> None:
    now = _now()
    s, e = _day(2026, 3, 9)
    assert "Nothing on today" in cal.summarise("today", [], now)
    text = _ics(
        _ev("UID:1", "DTSTART;TZID=America/Denver:20260309T090000", "SUMMARY:Standup"),
        _ev("UID:2", "DTSTART;TZID=America/Denver:20260309T143000", "SUMMARY:Dentist"),
        _ev("UID:3", "DTSTART;TZID=America/Denver:20260309T120000", "SUMMARY:Lunch"),
        _ev("UID:4", "DTSTART;VALUE=DATE:20260309", "SUMMARY:Bank holiday"),
    )
    out = cal.summarise("today", _occ(text, s, e), now)
    # spoken summary is capped at the next three events plus "and N more"
    assert out == "You have 4 events today: Bank holiday, all day, Standup at 9 AM, Lunch at noon and 1 more."
    assert "2026" not in out and "T0" not in out


def test_summarise_singular_and_cap() -> None:
    now = _now()
    s, e = _day(2026, 3, 9)
    one = _occ(_ics(_ev("UID:1", "DTSTART;TZID=America/Denver:20260309T090000", "SUMMARY:Standup")), s, e)
    assert cal.summarise("today", one, now) == "You have 1 event today: Standup at 9 AM."
    many = _ics(*[_ev(f"UID:{i}", f"DTSTART;TZID=America/Denver:20260309T{9 + i:02d}0000", f"SUMMARY:E{i}")
                  for i in range(9)])
    out = cal.summarise("today", _occ(many, s, e), now)
    assert "You have 9 events today" in out and out.endswith("and 6 more.")


def test_summarise_tomorrow_and_next_and_week() -> None:
    now = _now(8, 0)
    text = _ics(
        _ev("UID:1", "DTSTART;TZID=America/Denver:20260309T070000", "SUMMARY:Earlier"),
        _ev("UID:2", "DTSTART;TZID=America/Denver:20260309T153000", "SUMMARY:Call"),
        _ev("UID:3", "DTSTART;TZID=America/Denver:20260310T090000", "SUMMARY:Tomorrow thing"),
        _ev("UID:4", "DTSTART;TZID=America/Denver:20260313T180000", "SUMMARY:Pizza"),
    )
    evs = cal.parse_ics(text, DEN)
    s, e = cal._window("tomorrow", now, DEN)
    assert cal.summarise("tomorrow", cal.occurrences_between(evs, s, e, DEN), now) == (
        "You have 1 event tomorrow: Tomorrow thing at 9 AM."
    )
    s, e = cal._window("next", now, DEN)
    occs = cal.occurrences_between(evs, s, e, DEN)
    assert cal.summarise("next", occs, now) == "Your next event is Call at 3:30 PM."
    later = _now(16, 0)
    s, e = cal._window("next", later, DEN)
    out = cal.summarise("next", cal.occurrences_between(evs, s, e, DEN), later)
    assert out == "Your next event is Tomorrow thing at 9 AM tomorrow."
    s, e = cal._window("week", now, DEN)
    out = cal.summarise("week", cal.occurrences_between(evs, s, e, DEN), now)
    assert out.startswith("This week you've got 4 events.")
    assert "Friday: Pizza at 6 PM" in out and "Today: Earlier at 7 AM and Call at 3:30 PM" in out


def test_summarise_next_empty_and_far_event_named_by_weekday() -> None:
    now = _now()
    assert "Nothing coming up" in cal.summarise("next", [], now)
    text = _ics(_ev("UID:1", "DTSTART;TZID=America/Denver:20260313T180000", "SUMMARY:Pizza"))
    s, e = cal._window("next", now, DEN)
    out = cal.summarise("next", _occ(text, s, e), now)
    assert out == "Your next event is Pizza at 6 PM on Friday."


# ------------------------------------------------------------------ calendar: run() with mocked http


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


@pytest.fixture(autouse=True)
def _clean_calendar_state(monkeypatch: pytest.MonkeyPatch) -> None:
    cal._cache.clear()
    monkeypatch.setattr(cal, "_tz_from_config", lambda: DEN)
    monkeypatch.setattr(cal, "_now", lambda tz: _now())


_FEED = _ics(
    _ev("UID:1", "DTSTART;TZID=America/Denver:20260309T090000", "SUMMARY:Standup"),
    _ev("UID:2", "DTSTART;TZID=America/Denver:20260310T100000", "SUMMARY:Dentist"),
)


@pytest.mark.asyncio
async def test_run_not_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(cal.ENV_VAR, raising=False)
    out = await cal.run({"action": "today"}, Settings())
    assert out["summary"].startswith("Nothing on today.") and cal.HOW_TO_ADD in out["summary"]
    assert out["card"]["total"] == 0


@pytest.mark.asyncio
async def test_run_actions_and_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(cal.ENV_VAR, f"home=webcal://{SECRET_URL.removeprefix('https://')}")
    seen = _mock_http(monkeypatch, lambda req: httpx.Response(200, text=_FEED))
    out = await cal.run({"action": "today"}, Settings())
    assert out["summary"] == "You have 1 event today: Standup at 9 AM."
    assert out["telemetry"]["metrics"][0] == {"label": "Events", "value": "1"}
    out = await cal.run({"action": "tomorrow"}, Settings())
    assert out["summary"] == "You have 1 event tomorrow: Dentist at 10 AM."
    out = await cal.run({"action": "week"}, Settings())
    assert out["summary"].startswith("This week you've got 2 events.")
    out = await cal.run({"action": "next"}, Settings())
    assert out["summary"] == "Your next event is Standup at 9 AM."
    assert len(seen) == 1  # cached for five minutes
    assert seen[0].startswith("https://")


@pytest.mark.asyncio
async def test_run_default_action_and_unknown_action(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(cal.ENV_VAR, f"home={SECRET_URL}")
    _mock_http(monkeypatch, lambda req: httpx.Response(200, text=_FEED))
    assert "Standup" in (await cal.run({}, Settings()))["summary"]
    assert "Standup" in (await cal.run({"action": "bogus"}, Settings()))["summary"]


@pytest.mark.asyncio
async def test_run_calendar_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    other = _ics(_ev("UID:9", "DTSTART;TZID=America/Denver:20260309T110000", "SUMMARY:Work sync"))
    monkeypatch.setenv(cal.ENV_VAR, "home=https://h.test/a.ics,work=https://w.test/b.ics")
    _mock_http(monkeypatch, lambda req: httpx.Response(200, text=other if "w.test" in str(req.url) else _FEED))
    both = await cal.run({"action": "today"}, Settings())
    assert both["summary"].startswith("You have 2 events today")
    work = await cal.run({"action": "today", "calendar": "Work"}, Settings())
    assert work["summary"] == "You have 1 event today: Work sync at 11 AM."
    missing = await cal.run({"action": "today", "calendar": "school"}, Settings())
    assert missing["summary"] == "I don't have a calendar called school."


@pytest.mark.asyncio
async def test_run_network_error_is_spoken_and_never_leaks_url(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(cal.ENV_VAR, f"home={SECRET_URL}")

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot connect to {request.url}", request=request)

    _mock_http(monkeypatch, boom)
    with caplog.at_level("DEBUG"):
        out = await cal.run({"action": "today"}, Settings())
    assert out["summary"] == "I couldn't reach your calendar just now. Try again in a minute."
    assert "SECRETTOKEN123" not in out["summary"]
    assert "SECRETTOKEN123" not in caplog.text
    assert "SECRETTOKEN123" not in str(out["telemetry"])


@pytest.mark.asyncio
async def test_run_timeout_and_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(cal.ENV_VAR, f"home={SECRET_URL}")

    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    _mock_http(monkeypatch, slow)
    assert "couldn't reach" in (await cal.run({"action": "today"}, Settings()))["summary"]
    _mock_http(monkeypatch, lambda req: httpx.Response(403))
    assert "couldn't reach" in (await cal.run({"action": "today"}, Settings()))["summary"]


@pytest.mark.asyncio
async def test_run_invalid_ics(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(cal.ENV_VAR, f"home={SECRET_URL}")
    _mock_http(monkeypatch, lambda req: httpx.Response(200, text="<html>login required</html>"))
    out = await cal.run({"action": "today"}, Settings())
    assert "doesn't look like a valid calendar" in out["summary"]
    assert "SECRETTOKEN123" not in out["summary"]


@pytest.mark.asyncio
async def test_run_partial_failure_still_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(cal.ENV_VAR, "home=https://h.test/a.ics,work=https://w.test/b.ics")

    def handler(req: httpx.Request) -> httpx.Response:
        if "w.test" in str(req.url):
            raise httpx.ConnectError("down", request=req)
        return httpx.Response(200, text=_FEED)

    _mock_http(monkeypatch, handler)
    out = await cal.run({"action": "today"}, Settings())
    assert "Standup at 9 AM" in out["summary"]
    assert out["summary"].endswith("I couldn't reach work's calendar.")
    assert out["telemetry"]["status"] == "warn"


def test_tool_spec_shape() -> None:
    for mod, name in ((cal, "calendar"), (units, "units")):
        assert mod.TOOL_SPEC["function"]["name"] == name
        assert mod.TOOL_SPEC["type"] == "function"


# ------------------------------------------------------------------ units


@pytest.mark.parametrize(
    "query,expected",
    [
        ("5 miles in km", "5 miles is 8.05 kilometres."),
        ("what's 350 fahrenheit to celsius", "350 degrees Fahrenheit is 176.67 degrees Celsius."),
        ("350 degrees F to C", "350 degrees Fahrenheit is 176.67 degrees Celsius."),
        ("how many tablespoons in a cup", "1 cup is 16 tablespoons."),
        ("how many teaspoons are in a tablespoon?", "1 tablespoon is 3 teaspoons."),
        ("how many cups in 2 quarts", "2 quarts is 8 cups."),
        ("What's 15 percent of 86?", "15 percent of 86 is 12.9."),
        ("15% of 86", "15 percent of 86 is 12.9."),
        ("what percent is 25 of 200", "25 is 12.5 percent of 200."),
        ("10 is what percent of 40", "10 is 25 percent of 40."),
        ("convert 2 pounds to kilograms", "2 pounds is 0.907 kilograms."),
        ("1 kg in lb", "1 kilogram is 2.2 pounds."),
        ("100 km/h to mph", "100 kilometres per hour is 62.14 miles per hour."),
        ("60 mph in km/h", "60 miles per hour is 96.56 kilometres per hour."),
        ("2 gb in mb", "2 gigabytes is 2,000 megabytes."),
        ("1 gib to mib", "1 gibibyte is 1,024 mebibytes."),
        ("90 minutes in hours", "90 minutes is 1.5 hours."),
        ("how many days in a year", "1 year is 365 days."),
        ("2 hours to seconds", "2 hours is 7,200 seconds."),
        ("1 gallon in liters", "1 gallon is 3.79 litres."),
        ("how many ounces in a pound", "1 pound is 16 ounces."),
        ("how many fluid ounces in a cup", "1 cup is 8 fluid ounces."),
        ("8 oz to cups", "8 fluid ounces is 1 cup."),
        ("16 oz to lb", "16 ounces is 1 pound."),
        ("0 celsius in kelvin", "0 degrees Celsius is 273.15 kelvin."),
        ("-40 c to f", "-40 degrees Celsius is -40 degrees Fahrenheit."),
        ("1/2 cup in tbsp", "0.5 cups is 8 tablespoons."),
        ("1,000 meters in miles", "1,000 metres is 0.621 miles."),
    ],
)
def test_conversions_spoken(query: str, expected: str) -> None:
    assert units.answer(query)["summary"] == expected


@pytest.mark.parametrize(
    "value,src,dst",
    [
        (12.0, "feet", "inches"),
        (3.0, "miles", "kilometers"),
        (7.0, "cups", "tablespoons"),
        (2.5, "kg", "lb"),
        (100.0, "mph", "knots"),
        (5.0, "tb", "gb"),
        (3.0, "weeks", "days"),
    ],
)
def test_round_trip_both_directions(value: float, src: str, dst: str) -> None:
    there = units.convert(value, src, dst)[0]
    back = units.convert(there, dst, src)[0]
    assert back == pytest.approx(value, rel=1e-9)


def test_temperature_both_directions_and_absolute_zero() -> None:
    assert units.convert(212, "f", "c")[0] == pytest.approx(100.0)
    assert units.convert(100, "c", "f")[0] == pytest.approx(212.0)
    assert units.convert(300, "kelvin", "celsius")[0] == pytest.approx(26.85)
    with pytest.raises(units.UnitsError, match="absolute zero"):
        units.convert(-500, "c", "k")


@pytest.mark.parametrize(
    "query,fragment",
    [
        ("100 dollars in euros", "currency"),
        ("convert 5 usd to gbp", "currency"),
        ("what's the exchange rate", "currency"),
        ("5 miles in kilograms", "same sort of thing"),
        ("5 flurbs in km", "don't know the unit"),
        ("", "What would you like"),
        ("hello there", "couldn't work out"),
        ("1/0", "divide by zero"),
        ("5 / (3 - 3)", "divide by zero"),
        ("0 ^ -1", "divide by zero"),
        ("(-8) ^ 0.5", "imaginary"),
        ("2 +", "missing a number"),
        ("(2 + 3", "unclosed"),
        ("2 + * 3", "make sense"),
        ("2 $ 3", "basic sums"),
    ],
)
def test_plain_spoken_errors(query: str, fragment: str) -> None:
    with pytest.raises(units.UnitsError, match=fragment):
        units.answer(query)


@pytest.mark.parametrize(
    "expr,expected",
    [
        ("2 + 3 * 4", 14),
        ("(2 + 3) * 4", 20),
        ("2 ^ 3 ^ 2", 512),
        ("2 ** 10", 1024),
        ("-3 ^ 2", -9),
        ("2 ^ -1", 0.5),
        ("10 / 4", 2.5),
        ("7 - -2", 9),
        ("50%", 0.5),
        ("200 * 10%", 20),
        ("86 + 15%", 98.9),
        ("100 - 25%", 75),
        ("1.5 * 4", 6),
        (".5 + .5", 1),
    ],
)
def test_evaluate(expr: str, expected: float) -> None:
    assert units.evaluate(expr) == pytest.approx(expected)


@pytest.mark.parametrize(
    "query,expected",
    [
        ("what's 12 times 12", "That comes to 144."),
        ("12 plus 8 minus 5", "That comes to 15."),
        ("100 divided by 8", "That comes to 12.5."),
        ("2 to the power of 8", "That comes to 256."),
        ("5 squared", "That comes to 25."),
        ("3 x 4", "That comes to 12."),
        ("1 / 3", "That comes to 0.333."),
        ("20 percent of 50 plus 3", "That comes to 13."),
        ("1,000 * 3", "That comes to 3,000."),
        ("2 × 6", "That comes to 12."),
    ],
)
def test_math_phrases(query: str, expected: str) -> None:
    assert units.answer(query)["summary"] == expected


@pytest.mark.parametrize(
    "query",
    [
        "__import__('os').system('echo hi')",
        "__import__('os')",
        "().__class__.__bases__[0].__subclasses__()",
        "open('/etc/passwd').read()",
        "2 + eval('3')",
        "1; import os",
        "exec('x=1')",
        "lambda: 1",
        "9 ^ 9 ^ 9",
        "9 ** 9 ** 9 ** 9",
        "10 ^ 1001",
        "10 ^ 400",
        "999999999999 ^ 99",
        "(" * 5000 + "1" + ")" * 5000,
        "-" * 5000 + "1",
        "1" + "0" * 400,
        "9" * 5000,
    ],
)
def test_math_injection_and_bombs_rejected_fast(query: str) -> None:
    t0 = time.monotonic()
    with pytest.raises(units.UnitsError):
        units.answer(query)
    assert time.monotonic() - t0 < 1.0


def test_deep_nesting_within_length_limit_rejected() -> None:
    with pytest.raises(units.UnitsError, match="nested"):
        units.evaluate("(" * 90 + "1" + ")" * 90)


@pytest.mark.parametrize(
    "x,expected",
    [
        (0, "0"),
        (1000000, "1,000,000"),
        (16.0000000001, "16"),
        (8.04672, "8.05"),
        (176.6666, "176.67"),
        (8046.72, "8,047"),
        (0.0123456, "0.0123"),
        (0.5, "0.5"),
        (-2.25, "-2.25"),
        (1e-12, "0"),
    ],
)
def test_format_number_precision(x: float, expected: str) -> None:
    assert units.format_number(x) == expected


@pytest.mark.asyncio
async def test_units_run_ok_and_error() -> None:
    ok = await units.run({"query": "5 miles in km"}, Settings())
    assert ok["summary"] == "5 miles is 8.05 kilometres."
    assert ok["telemetry"]["status"] == "ok"
    assert ok["telemetry"]["metrics"][0]["value"] == "8.05 kilometres"
    bad = await units.run({"query": "5 / 0"}, Settings())
    assert "divide by zero" in bad["summary"]
    assert bad["telemetry"]["status"] == "warn"
    empty = await units.run({}, Settings())
    assert "What would you like" in empty["summary"]
    cur = await units.run({"query": "10 dollars to euros"}, Settings())
    assert "currency" in cur["summary"]

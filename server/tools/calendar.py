"""The household calendar: reminders kept here, plus read-only ICS/webcal feeds from TORVA_CALENDAR_ICS (name=url, ...)."""

from __future__ import annotations

import asyncio
import calendar as _stdcal
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any, Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from server.config import Settings, load_runtime_config
from server.day_facts import find_date
from server.tools import lists as lists_tool

logger = logging.getLogger("torva.tools.calendar")

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "calendar",
        "description": (
            "The household calendar. Use for 'what's on today', "
            "'what's on tomorrow', 'what's on this week', 'when is my next appointment', "
            "'am I free at 3 tomorrow' (action free with day and time), 'am I free on saturday', 'what's on january 5' (action day with day) and 'what's on Sam's calendar' "
            "(calendar name). Action add puts something on it: title and due ('friday at 3pm', 'december 25'), one call "
            "per event. Shows a calendar card."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["today", "tomorrow", "next", "week", "day", "free", "add"],
                    "default": "today",
                },
                "title": {"type": "string", "description": "What to add, for action add."},
                "due": {"type": "string", "description": "When it is, for action add: 'tomorrow at 9am', 'december 25'."},
                "day": {"type": "string", "description": "For day and free: today, tomorrow, a weekday, or a date like 'january 5'."},
                "time": {"type": "string", "description": "24-hour HH:MM for action free, e.g. 15:00."},
                "calendar": {
                    "type": "string",
                    "description": "Optional calendar name to limit the answer to.",
                },
            },
            "additionalProperties": False,
        },
    },
}

ENV_VAR = "TORVA_CALENDAR_ICS"
CACHE_SECONDS = 300.0
FETCH_TIMEOUT_SECONDS = 8.0
NEXT_LOOKAHEAD_DAYS = 90
MAX_SPOKEN_EVENTS = 3
MAX_CARD_EVENTS_PER_DAY = 8
MAX_CARD_EVENTS = 40
MAX_ITERATION_YEARS = 40
MAX_FEED_BYTES = 10_000_000
MAX_INTERVAL = 1000
MAX_COUNT = 1_000_000

LOCAL_NAME = "Reminders"  # events added by voice live with the reminders, so they ring and show up in the briefing
HOW_TO_ADD = "To add something, say put dentist on my calendar Friday at 3."

_WINDOWS_TZ = {
    "mountain standard time": "America/Denver",
    "pacific standard time": "America/Los_Angeles",
    "central standard time": "America/Chicago",
    "eastern standard time": "America/New_York",
    "us mountain standard time": "America/Phoenix",
    "utc": "UTC",
}
_WEEKDAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}

# url -> (fetched_at, text)
_cache: dict[str, tuple[float, str]] = {}


class CalendarError(Exception):
    """Error whose message is safe to speak (never contains a feed URL)."""


# ---------------------------------------------------------------- config

def parse_calendar_env(raw: str | None) -> list[tuple[str, str]]:
    """Parse 'name=url,name2=url2' (or bare urls) into [(name, https_url)]."""
    out: list[tuple[str, str]] = []
    for idx, part in enumerate((raw or "").split(","), start=1):
        part = part.strip()
        if not part:
            continue
        m = re.match(r"^([^=:/]+)=(\S+://.*)$", part)
        if m:
            name, url = m.group(1).strip(), m.group(2).strip()
        elif "://" in part:
            name, url = f"calendar {idx}", part
        else:
            continue
        if url.lower().startswith("webcal://"):
            url = "https://" + url[len("webcal://"):]
        elif url.lower().startswith("webcals://"):
            url = "https://" + url[len("webcals://"):]
        if not url.lower().startswith(("http://", "https://")):
            continue
        out.append((name or f"calendar {idx}", url))
    return out


# ---------------------------------------------------------------- ICS parsing

@dataclass
class _Prop:
    name: str
    params: dict[str, str]
    value: str


def _unfold(text: str) -> list[str]:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\n[ \t]", "", text)
    return [ln for ln in text.split("\n") if ln.strip()]


def _split_unquoted(s: str, sep: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    quoted = False
    for ch in s:
        if ch == '"':
            quoted = not quoted
        if ch == sep and not quoted:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return parts


def _parse_line(line: str) -> _Prop | None:
    quoted = False
    colon = -1
    for i, ch in enumerate(line):
        if ch == '"':
            quoted = not quoted
        elif ch == ":" and not quoted:
            colon = i
            break
    if colon <= 0:
        return None
    head, value = line[:colon], line[colon + 1:]
    bits = _split_unquoted(head, ";")
    params: dict[str, str] = {}
    for b in bits[1:]:
        k, _, v = b.partition("=")
        params[k.upper()] = v.strip('"')
    return _Prop(bits[0].upper(), params, value)


def _unescape(v: str) -> str:
    return (
        v.replace("\\n", " ").replace("\\N", " ").replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\")
    ).strip()


def _zone(tzid: str | None, default: Any) -> Any:
    if not tzid:
        return default
    key = tzid.strip().strip('"')
    mapped = _WINDOWS_TZ.get(key.lower())
    for cand in filter(None, (mapped, key, "/".join(key.split("/")[-2:]), key.split("/")[-1])):
        try:
            return ZoneInfo(cand)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            continue
    return default


def _parse_dt(prop: _Prop, default_tz: Any) -> date | datetime:
    """Return a date (all-day) or tz-aware datetime. Floating times take the default zone."""
    v = prop.value.strip()
    if prop.params.get("VALUE", "").upper() == "DATE" or (len(v) == 8 and "T" not in v):
        return datetime.strptime(v[:8], "%Y%m%d").date()
    utc = v.endswith(("Z", "z"))
    naive = datetime.strptime(v.rstrip("Zz"), "%Y%m%dT%H%M%S")
    if utc:
        return naive.replace(tzinfo=timezone.utc)
    return naive.replace(tzinfo=_zone(prop.params.get("TZID"), default_tz))


def _parse_duration(v: str) -> timedelta:
    m = re.match(r"^([-+])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$", v.strip())
    if not m:
        raise ValueError("bad duration")
    sign = -1 if m.group(1) == "-" else 1
    w, d, h, mi, s = (int(g or 0) for g in m.groups()[1:])
    return sign * timedelta(weeks=w, days=d, hours=h, minutes=mi, seconds=s)


@dataclass
class _Event:
    uid: str
    title: str
    location: str
    start: date | datetime
    end: date | datetime | None
    rrule: dict[str, str] = field(default_factory=dict)
    exdates: list[date | datetime] = field(default_factory=list)
    recurrence_id: date | datetime | None = None

    @property
    def all_day(self) -> bool:
        return not isinstance(self.start, datetime)


@dataclass(frozen=True)
class Occurrence:
    """One concrete instance: all-day uses dates (end exclusive), timed uses aware local datetimes."""

    title: str
    location: str
    start: date | datetime
    end: date | datetime
    all_day: bool
    calendar: str = ""


def parse_ics(text: str, default_tz: Any) -> list[_Event]:
    """Parse VEVENTs from ICS text. Raises CalendarError if it is not an ICS feed at all."""
    if "BEGIN:VCALENDAR" not in text.upper():
        raise CalendarError("invalid")
    lines = _unfold(text)
    cal_tz = default_tz
    for ln in lines:
        p = _parse_line(ln)
        if p and p.name == "X-WR-TIMEZONE":
            cal_tz = _zone(p.value, default_tz)
            break

    events: list[_Event] = []
    props: list[_Prop] | None = None
    nested = 0
    for ln in lines:
        p = _parse_line(ln)
        if p is None:
            continue
        if p.name == "BEGIN":
            if p.value.upper() == "VEVENT" and props is None:
                props, nested = [], 0
            elif props is not None:
                nested += 1
            continue
        if p.name == "END":
            if props is not None and nested > 0:
                nested -= 1
            elif props is not None and p.value.upper() == "VEVENT":
                ev = _build_event(props, cal_tz)
                if ev is not None:
                    events.append(ev)
                props = None
            continue
        if props is not None and nested == 0:
            props.append(p)
    return events


def _build_event(props: list[_Prop], tz: Any) -> _Event | None:
    first: dict[str, _Prop] = {}
    exdates: list[date | datetime] = []
    for p in props:
        first.setdefault(p.name, p)
    try:
        if first.get("STATUS") and first["STATUS"].value.strip().upper() == "CANCELLED":
            return None
        if "DTSTART" not in first:
            return None
        start = _parse_dt(first["DTSTART"], tz)
        end: date | datetime | None = None
        if "DTEND" in first:
            end = _parse_dt(first["DTEND"], tz)
        elif "DURATION" in first:
            end = start + _parse_duration(first["DURATION"].value)
        for p in props:
            if p.name == "EXDATE":
                for piece in p.value.split(","):
                    if piece.strip():
                        exdates.append(_parse_dt(_Prop("EXDATE", p.params, piece), tz))
        rid = _parse_dt(first["RECURRENCE-ID"], tz) if "RECURRENCE-ID" in first else None
    except (ValueError, OverflowError):
        logger.warning("Skipping calendar event with unreadable date")
        return None
    rrule: dict[str, str] = {}
    if "RRULE" in first:
        for part in first["RRULE"].value.split(";"):
            k, _, v = part.partition("=")
            if k:
                rrule[k.strip().upper()] = v.strip().upper()
    title = _unescape(first["SUMMARY"].value) if "SUMMARY" in first else ""
    return _Event(
        uid=first["UID"].value.strip() if "UID" in first else "",
        title=title or "Untitled event",
        location=_unescape(first["LOCATION"].value) if "LOCATION" in first else "",
        start=start,
        end=end,
        rrule=rrule,
        exdates=exdates,
        recurrence_id=rid,
    )


# ---------------------------------------------------------------- recurrence

def _byday(rule: dict[str, str]) -> list[tuple[int | None, int]]:
    out: list[tuple[int | None, int]] = []
    for tok in rule.get("BYDAY", "").split(","):
        m = re.match(r"^([+-]?\d+)?(MO|TU|WE|TH|FR|SA|SU)$", tok.strip())
        if m:
            out.append((int(m.group(1)) if m.group(1) else None, _WEEKDAYS[m.group(2)]))
    return out


def _int_list(rule: dict[str, str], key: str) -> list[int]:
    out: list[int] = []
    for tok in rule.get(key, "").split(","):
        try:
            out.append(int(tok))
        except ValueError:
            continue
    return out


def _month_days(year: int, month: int, rule: dict[str, str], base_day: int) -> list[int]:
    last = _stdcal.monthrange(year, month)[1]
    byday = _byday(rule)
    if byday:
        days: set[int] = set()
        for nth, wd in byday:
            matching = [d for d in range(1, last + 1) if date(year, month, d).weekday() == wd]
            if nth is None:
                days.update(matching)
            elif 0 < abs(nth) <= len(matching):
                days.add(matching[nth - 1 if nth > 0 else nth])
        mdays = _int_list(rule, "BYMONTHDAY")
        if mdays:
            allowed = {d if d > 0 else last + 1 + d for d in mdays}
            days &= allowed
        return sorted(days)
    mdays = _int_list(rule, "BYMONTHDAY")
    if mdays:
        return sorted({d if d > 0 else last + 1 + d for d in mdays if 1 <= abs(d) <= last})
    return [base_day] if base_day <= last else []


def _generate(base: datetime, rule: dict[str, str], stop: datetime) -> Iterator[datetime]:
    """Yield naive wall-clock occurrences >= base, in order, until `stop` (naive) or the rule ends."""
    freq = rule.get("FREQ", "")
    try:
        interval = max(1, int(rule.get("INTERVAL", "1")))
    except ValueError:
        interval = 1
    if interval > MAX_INTERVAL:
        raise ValueError("unreasonable INTERVAL")
    setpos = [p for p in _int_list(rule, "BYSETPOS") if p != 0]
    t = base.time()
    wkst = _WEEKDAYS.get(rule.get("WKST", "MO"), 0)
    byday = _byday(rule)
    bymonth = _int_list(rule, "BYMONTH")
    k = 0
    while True:
        cands: list[datetime] = []
        if freq == "DAILY":
            day = base.date() + timedelta(days=k * interval)
            period_start = day
            if not byday or day.weekday() in {wd for _n, wd in byday}:
                cands.append(datetime.combine(day, t))
            if bymonth and day.month not in bymonth:
                cands = []
        elif freq == "WEEKLY":
            wk0 = base.date() - timedelta(days=(base.weekday() - wkst) % 7) + timedelta(weeks=k * interval)
            period_start = wk0
            wds = sorted({wd for _n, wd in byday} or {base.weekday()}, key=lambda w: (w - wkst) % 7)
            cands = [datetime.combine(wk0 + timedelta(days=(wd - wkst) % 7), t) for wd in wds]
            if bymonth:
                cands = [c for c in cands if c.month in bymonth]
        elif freq in ("MONTHLY", "YEARLY"):
            if freq == "MONTHLY":
                idx = base.month - 1 + k * interval
                year, month = base.year + idx // 12, idx % 12 + 1
                months = [month] if not bymonth or month in bymonth else []
            else:
                year = base.year + k * interval
                months = bymonth or [base.month]
            if year > 9999:
                return
            period_start = date(year, 1 if freq == "YEARLY" else month, 1)
            for mo in months:
                for d in _month_days(year, mo, rule, base.day):
                    cands.append(datetime.combine(date(year, mo, d), t))
            cands.sort()
        else:
            return
        if datetime.combine(period_start, dtime()) > stop:
            return
        if setpos:
            cands = sorted(set(cands))
            cands = sorted({cands[p - 1 if p > 0 else p] for p in setpos if abs(p) <= len(cands)})
        for c in cands:
            if c >= base:
                yield c
        k += 1


def _until_naive(rule: dict[str, str], tz: Any) -> datetime | None:
    raw = rule.get("UNTIL")
    if not raw:
        return None
    try:
        if len(raw) == 8:
            return datetime.strptime(raw, "%Y%m%d") + timedelta(days=1) - timedelta(microseconds=1)
        naive = datetime.strptime(raw.rstrip("Z"), "%Y%m%dT%H%M%S")
        if raw.endswith("Z"):
            return naive.replace(tzinfo=timezone.utc).astimezone(tz).replace(tzinfo=None)
        return naive
    except ValueError:
        return None


def _to_local(dt: datetime, tz: Any) -> datetime:
    return dt.astimezone(tz)


def expand(ev: _Event, win_start: datetime, win_end: datetime, tz: Any, name: str = "") -> list[Occurrence]:
    """All occurrences of `ev` overlapping [win_start, win_end) (aware datetimes in the local zone)."""
    if ev.all_day:
        base = datetime.combine(ev.start, dtime())  # type: ignore[arg-type]
        if isinstance(ev.end, date) and not isinstance(ev.end, datetime) and ev.end > ev.start:  # type: ignore[operator]
            span = ev.end - ev.start  # type: ignore[operator]
        else:
            span = timedelta(days=1)
        ev_tz: Any = None
    else:
        assert isinstance(ev.start, datetime)
        ev_tz = ev.start.tzinfo
        base = ev.start.replace(tzinfo=None)
        if isinstance(ev.end, datetime):
            span = ev.end.astimezone(timezone.utc) - ev.start.astimezone(timezone.utc)
        else:
            span = timedelta(0)
        if span < timedelta(0):
            span = timedelta(0)

    out: list[Occurrence] = []

    def emit(wall: datetime) -> None:
        if ev.all_day:
            s_day = wall.date()
            e_day = s_day + span
            local_start = datetime.combine(s_day, dtime(), tzinfo=tz)
            local_end = datetime.combine(e_day, dtime(), tzinfo=tz)
            if local_start < win_end and local_end > win_start:
                out.append(Occurrence(ev.title, ev.location, s_day, e_day, True, name))
        else:
            start_utc = wall.replace(tzinfo=ev_tz).astimezone(timezone.utc)
            s_local = _to_local(start_utc, tz)
            e_local = _to_local(start_utc + span, tz)
            inside = s_local < win_end and (e_local > win_start or (span == timedelta(0) and s_local >= win_start))
            if inside:
                out.append(Occurrence(ev.title, ev.location, s_local, e_local, False, name))

    if not ev.rrule:
        emit(base)
        return out

    count: int | None = None
    if ev.rrule.get("COUNT", "").isdigit():
        count = min(int(ev.rrule["COUNT"]), MAX_COUNT)
    until = _until_naive(ev.rrule, ev_tz or tz)
    # Pad the stop so late-evening wall times near the window edge are never missed across zones.
    stop = win_end.astimezone(ev_tz or tz).replace(tzinfo=None) + timedelta(days=1)
    stop = min(stop, base + timedelta(days=366 * MAX_ITERATION_YEARS))
    ex_dt = {e.astimezone(timezone.utc) for e in ev.exdates if isinstance(e, datetime)}
    ex_days = {e for e in ev.exdates if not isinstance(e, datetime)}
    seen = 0
    for wall in _generate(base, ev.rrule, stop):
        if until is not None and wall > until:
            break
        seen += 1
        if count is not None and seen > count:
            break
        if ev.all_day:
            if wall.date() in ex_days:
                continue
        else:
            if wall.replace(tzinfo=ev_tz).astimezone(timezone.utc) in ex_dt or wall.date() in ex_days:
                continue
        emit(wall)
    return out


def occurrences_between(
    events: list[_Event], win_start: datetime, win_end: datetime, tz: Any, name: str = ""
) -> list[Occurrence]:
    """Expand every event (honouring RECURRENCE-ID overrides) inside the window, sorted by start."""
    overridden: set[tuple[str, Any]] = set()
    for ev in events:
        if ev.recurrence_id is not None and ev.uid:
            rid = ev.recurrence_id
            overridden.add((ev.uid, rid.astimezone(timezone.utc) if isinstance(rid, datetime) else rid))
    out: list[Occurrence] = []
    for ev in events:
        if ev.recurrence_id is None and ev.uid and ev.rrule and overridden:
            masked = {key for uid, key in overridden if uid == ev.uid}
            ev = _Event(ev.uid, ev.title, ev.location, ev.start, ev.end, ev.rrule,
                        ev.exdates + [k for k in masked], None)
        try:
            out.extend(expand(ev, win_start, win_end, tz, name))
        except (OverflowError, ValueError):
            # One hostile or broken event must not take the whole calendar down.
            logger.warning("Skipping calendar event with an unusable recurrence rule")
    out.sort(key=lambda o: _sort_key(o, tz))
    return out


def _sort_key(o: Occurrence, tz: Any) -> tuple[datetime, int, str]:
    if isinstance(o.start, datetime):
        return o.start, 1, o.title
    return datetime.combine(o.start, dtime(), tzinfo=tz), 0, o.title


# ---------------------------------------------------------------- speech

def _spoken_time(dt: datetime) -> str:
    if dt.hour == 12 and dt.minute == 0:
        return "noon"
    if dt.hour == 0 and dt.minute == 0:
        return "midnight"
    suffix = "AM" if dt.hour < 12 else "PM"
    hour = dt.hour % 12 or 12
    return f"{hour} {suffix}" if dt.minute == 0 else f"{hour}:{dt.minute:02d} {suffix}"


def _spoken_event(o: Occurrence) -> str:
    if o.all_day:
        return f"{o.title}, all day"
    assert isinstance(o.start, datetime)
    return f"{o.title} at {_spoken_time(o.start)}"


def _day_of(o: Occurrence) -> date:
    return o.start.date() if isinstance(o.start, datetime) else o.start


def _join(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def _day_name(d: date, today: date) -> str:
    delta = (d - today).days
    if delta == 0:
        return "today"
    if delta == 1:
        return "tomorrow"
    return d.strftime("%A")


def _limit(items: list[str], total: int) -> str:
    shown = items[:MAX_SPOKEN_EVENTS]
    extra = total - len(shown)
    if extra > 0:
        return ", ".join(shown) + f" and {extra} more"
    return _join(shown)


def summarise(action: str, occs: list[Occurrence], now: datetime, label: str = "") -> str:
    """Build the spoken summary for an action from already-filtered occurrences."""
    today = now.date()
    if action == "next":
        upcoming = [o for o in occs if (o.start >= now if isinstance(o.start, datetime) else _day_of(o) > today)]
        if not upcoming:
            return "Nothing coming up in the next three months. Enjoy the quiet."
        o = upcoming[0]
        when = _day_name(_day_of(o), today)
        if o.all_day:
            return f"Your next event is {o.title}, all day {when if when in ('today', 'tomorrow') else 'on ' + when}."
        assert isinstance(o.start, datetime)
        day = "" if when == "today" else (" tomorrow" if when == "tomorrow" else f" on {when}")
        return f"Your next event is {o.title} at {_spoken_time(o.start)}{day}."
    if action == "week":
        if not occs:
            return "Nothing on this week. Quite a clear diary."
        parts: list[str] = []
        by_day: dict[date, list[Occurrence]] = {}
        for o in occs:
            by_day.setdefault(_day_of(o), []).append(o)
        budget = MAX_SPOKEN_EVENTS + 2
        used = 0
        for d, items in by_day.items():
            if used >= budget:
                break
            take = items[: budget - used]
            used += len(take)
            label = _day_name(d, today).capitalize()
            parts.append(f"{label}: {_join([_spoken_event(o) for o in take])}")
        extra = len(occs) - used
        text = f"This week you've got {len(occs)} {'event' if len(occs) == 1 else 'events'}. " + ". ".join(parts) + "."
        return text + (f" Plus {extra} more." if extra > 0 else "")
    label = label or ("today" if action == "today" else "tomorrow")
    if not occs and action == "day":
        return f"Nothing {label}. You're free."
    if not occs:
        return f"Nothing on {label}. Enjoy it." if action == "today" else "Nothing on tomorrow. Lovely."
    n = len(occs)
    lead = f"You have {n} {'event' if n == 1 else 'events'} {label}: "
    return lead + _limit([_spoken_event(o) for o in occs], n) + "."


# ---------------------------------------------------------------- fetching

class _DropFeedUrls(logging.Filter):
    """httpx logs every request line (URL included) at INFO; feed URLs carry secrets, so drop those records."""

    def filter(self, record: logging.LogRecord) -> bool:
        text = record.getMessage()
        return not any(url in text for _, url in parse_calendar_env(os.environ.get(ENV_VAR)))


_guard = _DropFeedUrls()


async def _fetch(url: str) -> str:
    httpx_logger = logging.getLogger("httpx")
    if _guard not in httpx_logger.filters:
        httpx_logger.addFilter(_guard)
    now = time.monotonic()
    hit = _cache.get(url)
    if hit and now - hit[0] < CACHE_SECONDS:
        return hit[1]
    try:
        async with httpx.AsyncClient(timeout=FETCH_TIMEOUT_SECONDS, follow_redirects=True) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            body = resp.text
    except (httpx.HTTPError, OSError):
        if hit:
            # Stale-while-error: an old copy beats an empty answer. Never log the exception (it can embed the URL).
            logger.warning("Calendar refresh failed, serving the cached copy")
            return hit[1]
        raise
    if len(body) > MAX_FEED_BYTES:
        raise CalendarError("invalid")
    _cache[url] = (now, body)
    return body


def _tz_from_config() -> Any:
    try:
        name = load_runtime_config().get("location", {}).get("timezone") or "UTC"
    except (OSError, ValueError, AttributeError):
        logger.warning("Could not read runtime config, using UTC")
        name = "UTC"
    return _zone(name, ZoneInfo("UTC"))


def _now(tz: Any) -> datetime:
    return datetime.now(tz)


def _window(action: str, now: datetime, tz: Any) -> tuple[datetime, datetime]:
    today = now.date()

    def midnight(d: date) -> datetime:
        return datetime.combine(d, dtime(), tzinfo=tz)

    if action == "tomorrow":
        return midnight(today + timedelta(days=1)), midnight(today + timedelta(days=2))
    if action == "week":
        return midnight(today), midnight(today + timedelta(days=7))
    if action == "next":
        return now, midnight(today + timedelta(days=NEXT_LOOKAHEAD_DAYS))
    return midnight(today), midnight(today + timedelta(days=1))


def _telemetry(title_sub: str, status: str, metrics: list[dict[str, str]]) -> dict[str, Any]:
    return {"title": "Calendar", "subtitle": title_sub, "status": status, "metrics": metrics}


def _iso(v: date | datetime) -> str:
    return v.isoformat(timespec="seconds") if isinstance(v, datetime) else v.isoformat()


def _occ_days(o: Occurrence) -> list[date]:
    """Every local day an occurrence touches (multi-day events appear on each day)."""
    first = _day_of(o)
    if isinstance(o.end, datetime):
        end_dt = o.end
        last = (end_dt - timedelta(microseconds=1)).date() if end_dt > o.start else first
    else:
        last = o.end - timedelta(days=1)
    last = max(first, last)
    span = min((last - first).days, 366)
    return [first + timedelta(days=i) for i in range(span + 1)]


def _is_past(o: Occurrence, day: date, now: datetime) -> bool:
    if day != now.date() or not isinstance(o.start, datetime) or not isinstance(o.end, datetime):
        return False
    return o.end <= now if o.end > o.start else o.start < now


def _day_label(d: date, today: date) -> str:
    delta = (d - today).days
    if delta == 0:
        return "Today"
    if delta == 1:
        return "Tomorrow"
    return d.strftime("%A")


def build_card(
    range_: str,
    title: str,
    occs: list[Occurrence],
    now: datetime,
    first_day: date,
    ndays: int,
    calendars: list[str],
    unavailable: list[str],
) -> dict[str, Any]:
    """The calendar card: one group per day, events already in display order and capped."""
    today = now.date()
    by_day: dict[date, list[Occurrence]] = {first_day + timedelta(days=i): [] for i in range(ndays)}
    for o in occs:
        for d in _occ_days(o):
            if d in by_day:
                by_day[d].append(o)
    days: list[dict[str, Any]] = []
    used = 0
    for d, items in by_day.items():
        room = max(0, min(MAX_CARD_EVENTS_PER_DAY, MAX_CARD_EVENTS - used))
        shown = items[:room]
        used += len(shown)
        events = [
            {
                "title": o.title,
                "start": _iso(o.start),
                "end": _iso(o.end),
                "all_day": o.all_day,
                "calendar": o.calendar,
                "location": o.location,
                "past": _is_past(o, d, now),
            }
            for o in shown
        ]
        day: dict[str, Any] = {"label": _day_label(d, today), "date": d.isoformat(), "events": events}
        if len(items) > len(shown):
            day["more"] = len(items) - len(shown)
        days.append(day)
    card: dict[str, Any] = {
        "type": "calendar",
        "title": title,
        "range": range_,
        "days": days,
        "calendars": calendars,
        "total": len(occs),
    }
    if unavailable:
        card["unavailable"] = unavailable
    return card


def _upcoming(o: Occurrence, now: datetime) -> bool:
    return o.start >= now if isinstance(o.start, datetime) else _day_of(o) > now.date()


def _parse_clock(raw: Any) -> dtime | None:
    m = re.match(r"^\s*(\d{1,2})(?::(\d{2}))?\s*$", str(raw or ""))
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    return dtime(h, mi) if h < 24 and mi < 60 else None


def _which_day(said: str, today: date) -> date | None:
    """The day a word like "saturday", "next friday", "january 5" or "2027-01-05" means; today's own weekday is today."""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", said):
        try:
            return date.fromisoformat(said)
        except ValueError:
            return None
    if said in ("today", "tonight", f"{today:%A}".lower()):
        return today
    return today + timedelta(days=1) if said == "tomorrow" else find_date(re.sub(r"^next ", "", said), today)


def _free_summary(occs: list[Occurrence], at: datetime, day_word: str) -> str:
    busy = [o for o in occs if isinstance(o.start, datetime) and isinstance(o.end, datetime)
            and (o.start <= at < o.end or o.start == at)]
    when = f"{_spoken_time(at)} {day_word}"
    if not busy:
        return f"You're free at {when}."
    o = busy[0]
    assert isinstance(o.start, datetime) and isinstance(o.end, datetime)
    extra = f" and {len(busy) - 1} more" if len(busy) > 1 else ""
    return f"No, you have {o.title}{extra} from {_spoken_time(o.start)} to {_spoken_time(o.end)} {day_word}."


def _who(names: list[str]) -> str:
    return f"{names[0]}'s calendar" if len(names) == 1 else f"the {_join(names)} calendars"


def _card_title(action: str, calendars: list[str], wanted: str) -> str:
    base = {"week": "This week", "tomorrow": "Tomorrow", "next": "Next up"}.get(action, "Today")
    return f"{calendars[0]}: {base}" if wanted and len(calendars) == 1 else base


async def _add(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Keep an event as a dated reminder. A time makes it ring; a day on its own does not."""
    title = " ".join(str(args.get("title") or "").split())
    due = str(args.get("due") or "").strip()
    warn = _telemetry("Add event", "warn", [{"label": "Status", "value": "Needs details"}])
    if not title:
        return {"summary": "What should I put on your calendar?", "telemetry": warn}
    due_at, _text = lists_tool.parse_due(due)
    if due_at is None:
        return {"summary": f"What day is {title}?", "telemetry": warn}
    timed = lists_tool.has_clock_time(due)
    saved = await lists_tool.run(
        {"action": "add_reminder", "title": title, "due": due, **({} if timed else {"all_day": "due"})}, settings
    )
    if not str(saved.get("summary") or "").startswith("Reminder added"):
        return saved
    when = datetime.fromtimestamp(due_at)
    today = datetime.now().date()
    day = _day_name(when.date(), today)
    spoken = day if day in ("today", "tomorrow") else f"{when.strftime('%A, %B')} {when.day}"
    spoken = f"{'' if day in ('today', 'tomorrow') else 'on '}{spoken}" + (f" at {_spoken_time(when)}" if timed else "")
    return {
        "summary": f"Added {title} {spoken}.",
        "card": saved.get("card"),
        "telemetry": _telemetry("Added", "ok", [{"label": title, "value": spoken}]),
    }


def _local_events(settings: Settings, start: datetime, end: datetime, tz: Any) -> list[Occurrence]:
    """Dated reminders as calendar events."""
    out: list[Occurrence] = []
    for r in lists_tool.dated_reminders(settings, start.timestamp(), end.timestamp()):
        at = datetime.fromtimestamp(r["due_at"], tz)
        if r["all_day"]:
            out.append(Occurrence(r["title"], "", at.date(), at.date() + timedelta(days=1), True, LOCAL_NAME))
        else:
            out.append(Occurrence(r["title"], "", at, at, False, LOCAL_NAME))
    return out


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Tool entry point."""
    action = str(args.get("action") or "today").strip().lower()
    if action == "add":
        return await _add(args, settings)
    if action not in ("today", "tomorrow", "next", "week", "day", "free"):
        action = "today"
    wanted = str(args.get("calendar") or "").strip().lower()

    feeds = parse_calendar_env(os.environ.get(ENV_VAR))
    linked = bool(feeds)
    use_local = not wanted or wanted in LOCAL_NAME.lower()
    if wanted:
        feeds = [(n, u) for n, u in feeds if wanted in n.lower()]
        if not feeds and not use_local:
            return {
                "summary": f"I don't have a calendar called {args.get('calendar')}.",
                "telemetry": _telemetry("Unknown calendar", "warn", [{"label": "Status", "value": "Not found"}]),
            }

    tz = _tz_from_config()
    now = _now(tz)
    free_at: datetime | None = None
    day_said = re.sub(r"^(?:on|this|for) ", "", str(args.get("day") or "today").strip().lower())
    on = _which_day(day_said, now.date())
    if action in ("day", "free") and on is None:
        return {
            "summary": f"I couldn't work out which day {day_said} is.",
            "telemetry": _telemetry("Which day?", "warn", [{"label": "Status", "value": "Needs a day"}]),
        }
    on = on or now.date()
    ahead = (on - now.date()).days
    free_day = "today" if ahead == 0 else "tomorrow" if ahead == 1 else f"on {on:%A}" if ahead < 7 else f"on {on:%A}, {on:%B} {on.day}"
    clock = _parse_clock(args.get("time"))
    if action == "free" and clock is None and args.get("day"):
        action = "day"  # "am I free on saturday": the whole day, not one hour of it
    if action == "day" and ahead < 2:
        action = free_day
    if action == "free":
        if clock is None:
            return {
                "summary": "What time should I check? Say it like 3 PM.",
                "telemetry": _telemetry("Free?", "warn", [{"label": "Status", "value": "Needs a time"}]),
            }
        free_at = datetime.combine(on, clock, tzinfo=tz)
    if action in ("day", "free"):
        win_start = datetime.combine(on, dtime(), tzinfo=tz)
        win_end = datetime.combine(on + timedelta(days=1), dtime(), tzinfo=tz)
    else:
        win_start, win_end = _window(action, now, tz)
    parsed: list[tuple[str, list[_Event]]] = []
    occs: list[Occurrence] = []
    failed: list[str] = []
    invalid: list[str] = []
    for name, url in feeds:
        try:
            text = await _fetch(url)
            events = parse_ics(text, tz)
        except CalendarError:
            invalid.append(name)
            continue
        except (httpx.HTTPError, OSError):
            # Never log the exception text: httpx messages can embed the secret URL.
            logger.warning("Calendar fetch failed for %r", name)
            failed.append(name)
            continue
        parsed.append((name, events))
        occs.extend(occurrences_between(events, win_start, win_end, tz, name))

    local: list[Occurrence] = []
    if use_local:
        local = await asyncio.to_thread(_local_events, settings, win_start, win_end, tz)
        occs.extend(local)

    if (failed or invalid) and len(failed) + len(invalid) == len(feeds) and not local:
        if failed:
            msg = "I couldn't reach your calendar just now. Try again in a minute."
        else:
            msg = "Your calendar link doesn't look like a valid calendar feed. Worth checking it in the settings."
        return {
            "summary": msg,
            "telemetry": _telemetry("Unavailable", "offline" if failed else "warn",
                                    [{"label": "Status", "value": "Unreachable" if failed else "Invalid feed"}]),
        }

    occs.sort(key=lambda o: _sort_key(o, tz))  # stable: feed order breaks ties
    if free_at is not None:
        summary = _free_summary(occs, free_at, free_day)
    else:
        summary = summarise(action, occs, now, free_day if action == "day" else "")
        if not occs and not linked:
            summary += f" {HOW_TO_ADD}"
    problems = []
    if failed:
        problems.append(f"I couldn't reach {_who(failed)}.")
    if invalid:
        problems.append(f"I couldn't read {_who(invalid)}.")
    if problems:
        summary += " " + " ".join(problems)
    shown = [o for o in occs if action != "next" or _upcoming(o, now)]
    if action == "next":
        shown = shown[:1]
    metrics = [{"label": "Events", "value": str(len(shown))}]
    for o in shown[:3]:
        when = _spoken_time(o.start) if isinstance(o.start, datetime) else "All day"
        metrics.append({"label": when, "value": o.title})

    calendars = [n for n, _ in parsed] + ([LOCAL_NAME] if local else [])
    today = now.date()
    if action == "week":
        range_, first_day, ndays, card_occs = "week", today, 7, occs
    elif action == "next":
        range_, first_day, ndays = "week", today, 1
        card_occs = occs
        if shown:
            first_day = _day_of(shown[0])
            day_start = datetime.combine(first_day, dtime(), tzinfo=tz)
            card_occs = []
            for name, events in parsed:
                card_occs.extend(occurrences_between(events, day_start, day_start + timedelta(days=1), tz, name))
            if use_local:
                card_occs.extend(await asyncio.to_thread(_local_events, settings, day_start, day_start + timedelta(days=1), tz))
            card_occs.sort(key=lambda o: _sort_key(o, tz))
            delta = (first_day - today).days
            range_ = "today" if delta == 0 else "tomorrow" if delta == 1 else "week"
        else:
            ndays, card_occs = 0, []
    else:
        day_word = free_day if action in ("day", "free") else action
        range_ = day_word if day_word in ("today", "tomorrow") else "week"
        first_day, ndays, card_occs = on if range_ == "week" else today + timedelta(days=1 if range_ == "tomorrow" else 0), 1, occs
    title = _card_title(range_ if action == "free" else action, calendars, wanted) if range_ != "week" or action in ("week", "next") else f"{on:%A}"
    card = build_card(range_, title, card_occs, now, first_day, ndays, calendars, failed + invalid)
    return {
        "summary": summary,
        "card": card,
        "telemetry": _telemetry(action.capitalize(), "warn" if (failed or invalid) else "ok", metrics),
    }

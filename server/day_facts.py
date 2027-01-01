"""Dates, day counts and other cities' clocks, worked out instead of asked of a model that guesses."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo, available_timezones

from server.spoken_numbers import words_to_digits

_MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december")
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_MONTH = rf"(?P<month>{'|'.join(_MONTHS)})"
_DATE_RE = re.compile(
    rf"^(?:the )?(?:{_MONTH} (?:the )?(?P<d1>\d{{1,2}})|(?P<d2>\d{{1,2}}) (?:of )?(?P<month2>{'|'.join(_MONTHS)}))(?: (?P<year>(?:19|20)\d\d))?$"
)
_ORDINAL_WORDS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9,
    "tenth": 10, "eleventh": 11, "twelfth": 12, "thirteenth": 13, "fourteenth": 14, "fifteenth": 15, "sixteenth": 16,
    "seventeenth": 17, "eighteenth": 18, "nineteenth": 19, "twentieth": 20, "thirtieth": 30,
}
_FIXED = {
    "christmas": (12, 25), "christmas day": (12, 25), "christmas eve": (12, 24), "new year's eve": (12, 31), "new year's": (1, 1),
    "new year's day": (1, 1), "new year": (1, 1), "the new year": (1, 1), "halloween": (10, 31), "valentine's day": (2, 14),
    "valentine's": (2, 14), "independence day": (7, 4), "the 4 of july": (7, 4), "juneteenth": (6, 19), "veterans day": (11, 11),
    "spring": (3, 20), "summer": (6, 21), "fall": (9, 22), "autumn": (9, 22), "winter": (12, 21),
    "st patrick's day": (3, 17), "saint patrick's day": (3, 17), "pioneer day": (7, 24), "cinco de mayo": (5, 5),
}
# month, weekday (Monday is 0), which one (-1 is the last)
_FLOATING = {
    "thanksgiving": (11, 3, 4), "thanksgiving day": (11, 3, 4), "memorial day": (5, 0, -1), "labor day": (9, 0, 1),
    "mother's day": (5, 6, 2), "father's day": (6, 6, 3), "mlk day": (1, 0, 3), "martin luther king day": (1, 0, 3),
    "presidents day": (2, 0, 3), "president's day": (2, 0, 3), "columbus day": (10, 0, 2),
}
_UNTIL_RE = re.compile(
    r"^how (?:many (?P<unit>days|weeks)|(?P<long>long)) (?:is it |are there |are left |left |do we have )?(?:until|till|til|to|before) (?P<what>.+)$"
)
_WHAT_DAY_RE = re.compile(
    r"^(?:what|which) (?P<ask>day|date)(?: of the week)? (?:is|was|does|will) (?P<what>.+?)(?: (?:on|be|fall on|this year|next year))*$"
    r"|^when(?:'s| is) (?P<when>.+?)(?: this year)?$"
)
_REL_DAY_RE = re.compile(r"^what(?:'s| is| was| will be)? (?:the )?(?:date|day)(?: (?:is|was|will))?(?: it)?(?: be)? (?P<rel>tomorrow|yesterday)$"
                         r"|^what(?:'s| is| was) (?P<own>tomorrow|yesterday)(?:'s)? date$")
_IN_DAYS_RE = re.compile(r"^what (?:day|date) (?:is it|is|will it be|was it|was) (?:in )?(?P<n>\d{1,4}) (?P<unit>days?|weeks?)(?P<ago> ago| from (?:now|today))?$")
_CLOCK_IN_RE = re.compile(
    r"^(?:(?:do you know |tell me )?what(?:'s| is)? (?:the )?(?:current )?time(?: is it| it is)?(?: right now| now)?|(?:the )?time) "
    r"in (?P<place>[a-z .,'-]{2,40}?)(?: right now| now)?$"
)
_CLOCK_GAP_RE = re.compile(
    r"^(?:what(?:'s| is)? the time difference (?:between here and|between us and|to|with|in|from here to|for) (?P<place>[a-z .'-]{2,40}?)"
    r"|how (?:many hours|far) (?:ahead|behind) is (?P<place2>[a-z .'-]{2,40}?))$"
)
_PLACES = {
    "england": "Europe/London", "the uk": "Europe/London", "uk": "Europe/London", "scotland": "Europe/London", "ireland": "Europe/Dublin",
    "france": "Europe/Paris", "germany": "Europe/Berlin", "munich": "Europe/Berlin", "frankfurt": "Europe/Berlin", "spain": "Europe/Madrid",
    "barcelona": "Europe/Madrid", "italy": "Europe/Rome", "milan": "Europe/Rome", "greece": "Europe/Athens", "sweden": "Europe/Stockholm",
    "norway": "Europe/Oslo", "denmark": "Europe/Copenhagen", "finland": "Europe/Helsinki", "poland": "Europe/Warsaw",
    "switzerland": "Europe/Zurich", "geneva": "Europe/Zurich", "austria": "Europe/Vienna", "netherlands": "Europe/Amsterdam",
    "the netherlands": "Europe/Amsterdam", "belgium": "Europe/Brussels", "portugal": "Europe/Lisbon", "ukraine": "Europe/Kiev",
    "kyiv": "Europe/Kiev", "turkey": "Europe/Istanbul", "japan": "Asia/Tokyo", "osaka": "Asia/Tokyo", "kyoto": "Asia/Tokyo",
    "china": "Asia/Shanghai", "beijing": "Asia/Shanghai", "south korea": "Asia/Seoul", "korea": "Asia/Seoul", "india": "Asia/Kolkata",
    "mumbai": "Asia/Kolkata", "delhi": "Asia/Kolkata", "new delhi": "Asia/Kolkata", "bangalore": "Asia/Kolkata", "thailand": "Asia/Bangkok",
    "vietnam": "Asia/Ho_Chi_Minh", "the philippines": "Asia/Manila", "philippines": "Asia/Manila", "israel": "Asia/Jerusalem",
    "tel aviv": "Asia/Jerusalem", "abu dhabi": "Asia/Dubai", "pakistan": "Asia/Karachi", "egypt": "Africa/Cairo",
    "south africa": "Africa/Johannesburg", "cape town": "Africa/Johannesburg", "kenya": "Africa/Nairobi", "nigeria": "Africa/Lagos",
    "hawaii": "Pacific/Honolulu", "alaska": "America/Anchorage", "new zealand": "Pacific/Auckland", "canberra": "Australia/Sydney",
    "california": "America/Los_Angeles", "san francisco": "America/Los_Angeles", "san diego": "America/Los_Angeles",
    "seattle": "America/Los_Angeles", "portland": "America/Los_Angeles", "las vegas": "America/Los_Angeles", "nevada": "America/Los_Angeles",
    "washington dc": "America/New_York", "washington d.c": "America/New_York", "boston": "America/New_York", "miami": "America/New_York",
    "atlanta": "America/New_York", "philadelphia": "America/New_York", "orlando": "America/New_York", "new york city": "America/New_York",
    "georgia": "America/New_York", "ohio": "America/New_York", "dallas": "America/Chicago", "houston": "America/Chicago",
    "austin": "America/Chicago", "san antonio": "America/Chicago", "nashville": "America/Chicago", "minneapolis": "America/Chicago",
    "new orleans": "America/Chicago", "utah": "America/Denver", "salt lake city": "America/Denver", "colorado": "America/Denver",
    "arizona": "America/Phoenix", "eastern time": "America/New_York", "central time": "America/Chicago", "pacific time": "America/Los_Angeles",
    "mountain time": "America/Denver", "montreal": "America/Toronto", "ottawa": "America/Toronto", "calgary": "America/Edmonton",
    "rio": "America/Sao_Paulo", "rio de janeiro": "America/Sao_Paulo", "utc": "UTC", "gmt": "UTC",
}
_SEVERAL_ZONES = {"canada", "australia", "russia", "brazil", "mexico", "the us", "america", "the united states", "texas", "florida"}


def _ordinal(day: int) -> str:
    suffix = "th" if 10 <= day % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return f"{day}{suffix}"


def _say(day: date, today: date) -> str:
    return f"{day:%A}, {day:%B} {_ordinal(day.day)}" + (f", {day.year}" if day.year != today.year else "")


def _digits(text: str) -> str:
    s = re.sub(r"\b(\d{1,2})(?:st|nd|rd|th)\b", r"\1", text.replace("\u2019", "'"))
    s = re.sub(r"\b(twenty|thirty)[ -](first|second|third|fourth|fifth|sixth|seventh|eighth|ninth)\b",
               lambda m: str({"twenty": 20, "thirty": 30}[m.group(1)] + _ORDINAL_WORDS[m.group(2)]), s)
    s = re.sub(rf"\b({'|'.join(_ORDINAL_WORDS)})\b(?= of\b|$)|(?<=\bthe )({'|'.join(_ORDINAL_WORDS)})\b|(?<=[a-z] )({'|'.join(_ORDINAL_WORDS)})$",
               lambda m: str(_ORDINAL_WORDS[next(g for g in m.groups() if g)]), s)
    return words_to_digits(s)


def _nth_weekday(year: int, month: int, weekday: int, nth: int) -> date:
    if nth < 0:
        last = date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)
        return last - timedelta(days=(last.weekday() - weekday) % 7)
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (nth - 1))


def _easter(year: int) -> date:
    a, b, c = year % 19, year // 100, year % 100
    h = (19 * a + b - b // 4 - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    k = (32 + 2 * (b % 4) + 2 * (c // 4) - h - c % 4) % 7
    m = (a + 11 * h + 22 * k) // 451
    return date(year, (h + k - 7 * m + 114) // 31, (h + k - 7 * m + 114) % 31 + 1)


def find_date(spoken: str, today: date) -> date | None:
    """The next date a spoken day means ("christmas", "january 5th", "the last monday" is not one); None otherwise."""
    s = _digits(" ".join(spoken.lower().split()))
    s = re.sub(r"^(?:on |my |next (?=[a-z]+(?:'s)? (?:day|eve)))", "", s)
    s = {"new years": "new year's", "new years eve": "new year's eve", "new years day": "new year's day",
         "valentines day": "valentine's day", "valentines": "valentine's", "mothers day": "mother's day",
         "fathers day": "father's day", "st patricks day": "st patrick's day", "st. patrick's day": "st patrick's day"}.get(s, s)
    if s in _WEEKDAYS:
        return today + timedelta(days=(_WEEKDAYS.index(s) - today.weekday()) % 7 or 7)
    if s == "easter" or s == "easter sunday":
        return next(d for d in (_easter(today.year), _easter(today.year + 1)) if d >= today)
    if s in _FLOATING:
        return next(d for d in (_nth_weekday(y, *_FLOATING[s]) for y in (today.year, today.year + 1)) if d >= today)
    year = None
    if s in _FIXED:
        month, day = _FIXED[s]
    else:
        m = _DATE_RE.match(s)
        if m is None:
            return None
        month, day = _MONTHS.index(m.group("month") or m.group("month2")) + 1, int(m.group("d1") or m.group("d2"))
        year = int(m.group("year")) if m.group("year") else None
    for y in (year,) if year else range(today.year, today.year + 9):  # a leap day can be eight years off
        try:
            found = date(y, month, day)
        except ValueError:
            continue
        if year or found >= today:
            return found
    return None


@lru_cache(maxsize=1)
def _cities() -> dict[str, str]:
    """City name to zone, from the time zone database ("asia/tokyo" gives "tokyo")."""
    out: dict[str, str] = {}
    for zone in available_timezones():
        area, _, city = zone.rpartition("/")
        if area.split("/")[0] in {"Africa", "America", "Asia", "Atlantic", "Australia", "Europe", "Indian", "Pacific"}:
            out[city.replace("_", " ").lower()] = zone
    return {**out, **_PLACES}


def _zone_of(place: str) -> str | None:
    s = re.sub(r"[.,]", " ", place)
    s = " ".join(s.split())
    if s in _SEVERAL_ZONES:
        return None
    return _cities().get(s) or _cities().get(s.replace("the ", ""))


def _place_name(place: str) -> str:
    return " ".join(w if w in {"the", "de"} else w.upper() if w in {"uk", "utc", "gmt", "dc"} else w.capitalize() for w in place.split())


def answer(cleaned: str, now: datetime | None = None) -> str | None:
    """A spoken answer for a date, day-count or world-clock question; None when it is not clearly one."""
    now = now or datetime.now()
    today = now.date()
    s = _digits(cleaned)

    if m := _CLOCK_IN_RE.match(cleaned):
        zone = _zone_of(m.group("place"))
        if zone is None:
            return None
        local_now = now.astimezone()
        there = local_now.astimezone(ZoneInfo(zone))
        gap = (there.date() - local_now.date()).days
        day = {1: " tomorrow", -1: " yesterday"}.get(gap, "")
        name = _place_name(m.group("place"))
        return f"It's {there.hour % 12 or 12}:{there.minute:02d} {'AM' if there.hour < 12 else 'PM'}{day} in {name}."

    if (m := _CLOCK_GAP_RE.match(cleaned)) and (zone := _zone_of(m.group("place") or m.group("place2"))):
        here = now.astimezone()
        minutes = int((here.astimezone(ZoneInfo(zone)).utcoffset() - here.utcoffset()).total_seconds() // 60)
        name = _place_name(m.group("place") or m.group("place2"))
        if not minutes:
            return f"{name} is on the same time as here."
        hours = f"{abs(minutes) / 60:g}"
        return f"{name} is {hours} hour{'' if hours == '1' else 's'} {'ahead of' if minutes > 0 else 'behind'} us."

    if m := _REL_DAY_RE.match(cleaned):
        rel = m.group("rel") or m.group("own")
        day = today + timedelta(days=1 if rel == "tomorrow" else -1)
        return f"{rel.capitalize()} {'is' if rel == 'tomorrow' else 'was'} {_say(day, today)}."

    if (m := _IN_DAYS_RE.match(s)) and (m.group("ago") or " in " in s):
        n = int(m.group("n")) * (7 if m.group("unit").startswith("week") else 1)
        back = (m.group("ago") or "").strip() == "ago"
        return f"That {'was' if back else 'is'} {_say(today + timedelta(days=-n if back else n), today)}."

    if m := _UNTIL_RE.match(s):
        what = m.group("what")
        day = find_date(what, today)
        if day is None or (m.group("long") and re.search(r"\d(?::\d\d)? ?(?:am|pm)?$", what) and _DATE_RE.match(what) is None):
            return None
        days = (day - today).days
        if days < 0:
            return f"That was {-days} days ago."
        if days == 0:
            return "That's today."
        if days == 1:
            return "That's tomorrow."
        if m.group("unit") == "weeks" and days >= 7:
            weeks, rest = divmod(days, 7)
            tail = f" and {rest} day{'s' if rest != 1 else ''}" if rest else ""
            return f"{weeks} week{'s' if weeks != 1 else ''}{tail}, on {_say(day, today)}."
        return f"{days} day{'s' if days != 1 else ''}. It's on {_say(day, today)}."

    if m := _WHAT_DAY_RE.match(s):
        what = m.group("what") or m.group("when") or ""
        day = find_date(re.sub(r"^it (?:on )?", "", what), today)
        if day is None or (m.group("when") and what in _WEEKDAYS):
            return None
        was = day < today
        return f"{'It was' if was else 'It falls'} on {_say(day, today)}{', ' + str(day.year) if was and day.year == today.year else ''}." if day != today else "That's today."
    return None

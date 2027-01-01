"""SQLite grocery checklist and tabbed reminders tool."""

from __future__ import annotations

import asyncio
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from server.config import Settings, config_data_dir
from server.routines import ROUTINES, Routine, describe_when
from server.spoken_numbers import scan_duration, words_to_digits

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "lists",
        "description": (
            "Manage the grocery list, any other named list, and reminders. Whenever the user names a list that is not the "
            "grocery or shopping list, pass its name in list: \"put sunscreen on the packing list\" is add_grocery with item "
            "sunscreen and list packing; \"get rid of the packing list\" is delete_list. Actions: list, add_grocery, check_grocery, "
            "uncheck_grocery, remove_grocery, has_grocery, clear_completed_groceries, clear_groceries (the whole list), "
            "create_list, delete_list, list_names, add_reminder, complete_reminder, "
            "uncomplete_reminder, delete_reminder, clear_reminders (deletes every open one), list_reminders (reads them out). Reminders are grouped Today / Upcoming / Completed. Plans and "
            "dates the user wants kept (\"here's what I'm doing today\", \"put Christmas on the 25th\") are "
            "add_reminder with a title and due, one call per item; the briefing reads them back."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string"},
                "item": {"type": "string", "description": "What to add, check or remove; several with commas."},
                "list": {"type": "string", "description": "Name of a list other than groceries: packing, hardware store, to-do."},
                "qty": {"type": "string", "description": "Optional quantity, e.g. '2 lbs'."},
                "item_id": {"type": "integer", "description": "ID of the grocery item or reminder."},
                "title": {"type": "string", "description": "Reminder title."},
                "due": {"type": "string", "description": "Natural due time: 'today', 'tomorrow', 'in 2 hours', '2026-12-20 09:00'."},
            },
            "additionalProperties": False,
        },
    },
}

_lock = threading.Lock()
_db_paths: dict[str, Path] = {}


def _db_path(settings: Settings | None = None) -> Path:
    if settings is not None and settings.data_dir and settings.data_dir != "data":
        p = Path(settings.data_dir)
        if not p.is_absolute():
            p = config_data_dir() / p
        p.mkdir(parents=True, exist_ok=True)
        return p / "lists.db"
    data_dir = config_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir / "lists.db"


def _connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _init_db(path: Path) -> None:
    with _lock, _connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS grocery_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                qty TEXT NOT NULL DEFAULT '',
                checked INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                completed_at REAL,
                list TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS named_lists (name TEXT PRIMARY KEY, created_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                due_at REAL,
                due_text TEXT NOT NULL DEFAULT '',
                completed INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                completed_at REAL,
                timer_id TEXT
            );
            """
        )
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(reminders)").fetchall()}
        if "timer_id" not in cols:
            conn.execute("ALTER TABLE reminders ADD COLUMN timer_id TEXT")
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(grocery_items)").fetchall()}
        if "list" not in cols:  # the grocery list is the one without a name
            conn.execute("ALTER TABLE grocery_items ADD COLUMN list TEXT NOT NULL DEFAULT ''")
        conn.commit()


def _ensure(path: Path) -> None:
    key = str(path)
    if key not in _db_paths or not path.exists():
        _init_db(path)
        _db_paths[key] = path


_WEEKDAYS = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}


_DAY_NAMES = "monday|tuesday|wednesday|thursday|friday|saturday|sunday"
_PART = r"(?:in the |at )?(?:morning|afternoon|evening|night)"
_DAY_PHRASE = (
    rf"(?:(?:today|tonight|(?:the )?day after tomorrow|tomorrow|this (?:morning|afternoon|evening)|next week|(?:on |next )?(?:{_DAY_NAMES}))(?:\s+{_PART})?"
    r"|(?:first thing )?in the (?:morning|afternoon|evening))"
)
_REL_PHRASE = (
    r"(?:in|within)\s+(?:an?|half an?|\d+(?:\.\d+)?)(?:\s+and\s+a\s+half)?\s*(?:minutes?|mins?|hours?|hrs?|days?|weeks?)"
    r"(?:\s+and\s+a\s+half)?"
)
_TIME_PHRASE = (
    r"(?:(?:(?:at|by|around)\s+)?\d{1,2}(?::\d{2})?\s*(?:am|pm|a\.m\.|p\.m\.)|(?:at|by|around)\s+\d{1,2}(?::\d{2})?"
    r"|\b\d{1,2}:\d{2}|(?:at\s+|by\s+)?(?:noon|midnight))"
)
_DUE_RE = re.compile(rf"\b(?:{_REL_PHRASE}|{_DAY_PHRASE}(?:\s+{_TIME_PHRASE}(?:\s+{_PART})?)?|{_TIME_PHRASE}(?:\s+{_PART})?(?:\s+{_DAY_PHRASE})?)(?!\w)")
_PART_RE = re.compile(r"(?<!this )\b(?:(?:first thing )?in the |at )?(morning|afternoon|evening|night)\b")
_PART_HOUR = {"morning": 9, "afternoon": 15, "evening": 19, "night": 20}
_DAY_TOKEN_RE = re.compile(rf"\b(today|tonight|(?:the )?day after tomorrow|tomorrow|next week|this morning|this afternoon|this evening|(?:on |next )?({_DAY_NAMES}))\b")
_CLOCK_RE = re.compile(
    r"\b(?:(?:at|by|around)\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b"
    r"|\b(?:at|by|around)\s+(\d{1,2})(?::(\d{2}))?\b|\b(\d{1,2}):(\d{2})\b|\b(noon|midnight)\b"
)


def split_due(body: str) -> tuple[str, str]:
    """Split "buy milk tomorrow" / "call mom at 5pm" / "in ten minutes to check the oven" into (title, due text)."""
    spoken = words_to_digits(" ".join(body.split()))
    m = _DUE_RE.search(spoken)
    if not m:
        return body, ""
    rest = " ".join((spoken[: m.start()] + " " + spoken[m.end():]).split())
    rest = re.sub(r"^(?:(?:to|about|that|and|also|for)\s+)+", "", rest)
    rest = re.sub(r"(?:\s+(?:to|and|at|on|by|in|for|about))+$", "", rest)
    if rest in {"to", "and", "at", "on", "by", "in", "for", "about", "that", "also"}:
        rest = ""
    return rest, m.group(0).strip()  # an empty title means only a time was spoken ("remind me tomorrow")


def _fmt_dt(dt: datetime) -> str:
    return dt.strftime("%a, %b %d, %I:%M %p").replace(" 0", " ")


def _spoken_due(text: str, ref: datetime) -> tuple[float, str] | None:
    """Due phrases the simple table below cannot read: "in ten minutes", "5pm", "tomorrow at 9am", "friday at 3"."""
    s = re.sub(r"\b([ap])\.m\b\.?", r"\1m", words_to_digits(text.strip().lower()))
    rel = re.match(r"^(?:in|within)\s+(.+)$", s)
    if rel:
        secs, rest = scan_duration(rel.group(1))
        if secs > 0 and not rest:
            dt = ref + timedelta(seconds=secs)
            return dt.timestamp(), _fmt_dt(dt)
    m_part = _PART_RE.search(s)  # "tomorrow morning", "friday evening at 7", "in the morning"
    part = m_part.group(1) if m_part else ""
    if m_part:
        s = s[: m_part.start()] + " " + s[m_part.end():]
    day = _DAY_TOKEN_RE.search(s)
    clock = _CLOCK_RE.search(s)
    if not day and not clock and not part:
        return None
    left = s
    for m in sorted((x for x in (day, clock) if x), key=lambda x: x.start(), reverse=True):
        left = left[: m.start()] + " " + left[m.end():]
    if re.sub(r"\b(?:at|by|on|next|the|around|o'clock|this)\b", " ", left).strip():
        return None
    token = day.group(1) if day else ""
    weekday = day.group(2) if day else None
    # Default hour when only a day is spoken; the same words as the simple table.
    default_hour = {"tonight": 20, "this afternoon": 15, "this evening": 19, "today": 18}.get(token, 9)
    default_hour = _PART_HOUR.get(part, default_hour)
    hour, minute, ampm = default_hour, 0, ""
    ambiguous = False
    if clock:
        if clock.group(8):
            hour = 12 if clock.group(8) == "noon" else 0
        else:
            h = clock.group(1) or clock.group(4) or clock.group(6)
            mm = clock.group(2) or clock.group(5) or clock.group(7)
            hour, minute, ampm = int(h), int(mm or 0), clock.group(3) or ""
            if ampm:
                if not 1 <= hour <= 12:
                    return None
                hour = hour % 12 + (12 if ampm == "pm" else 0)
            elif hour > 23:
                return None
            else:
                ambiguous = hour <= 12
    if minute > 59:
        return None
    base = ref.replace(second=0, microsecond=0)
    if token in {"tomorrow", "day after tomorrow", "the day after tomorrow", "next week"}:
        base += timedelta(days=1 if token == "tomorrow" else 7 if token == "next week" else 2)
    elif weekday:
        base += timedelta(days=(_WEEKDAYS[weekday] - ref.weekday()) % 7)
    if ambiguous and part:
        ambiguous = False
        if part == "night" and (hour == 12 or 1 <= hour <= 4):  # "at 1 at night" is after midnight
            early = not day and ref.hour < 5  # said after midnight already: still this night
            hour, base = hour % 12, base if early else base + timedelta(days=1)
        else:
            hour = hour % 12 + (0 if part == "morning" else 12)
    if ambiguous:
        # "at 5" with no am/pm: the next 5 o'clock today, or a sensible hour on a later day.
        twelve = hour % 12
        if not day or token in {"today", "tonight", "this morning", "this afternoon", "this evening"}:
            if hour == 12:
                candidates = [12]
            elif token in {"tonight", "this afternoon", "this evening"}:
                candidates = [twelve + 12]
            else:
                candidates = [twelve, twelve + 12]
            hour = next((h for h in candidates if base.replace(hour=h, minute=minute) > ref), candidates[-1])
            if token == "tonight" and 1 <= twelve <= 4:  # "tonight at 2" is after midnight, not in the afternoon
                hour, base = twelve, base if ref.hour < 5 else base + timedelta(days=1)
        else:
            hour = twelve + 12 if (twelve <= 6 or hour == 12) else twelve
    dt = base.replace(hour=hour, minute=minute)
    if weekday and dt <= ref:
        dt += timedelta(days=7)
    elif not clock and dt <= ref and token in {"this afternoon", "this evening", "today", "tonight"}:
        dt = min(ref + timedelta(hours=1), ref.replace(hour=23, minute=59))  # "this evening", said at half past eight
    elif not day and dt <= ref:
        dt += timedelta(days=1)
    return dt.timestamp(), _fmt_dt(dt)


_DATED_RE = re.compile(r"\b\d{4}-\d|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]* (?:the )?\d")
# "December 24", "dec 24th", "the 24th"
_MONTH_DAY_RE = re.compile(
    r"^(?:(?P<month>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(?:the\s+)?(?P<day>\d{1,2})(?:st|nd|rd|th)?"
    r"|(?:the\s+)?(?P<bare>\d{1,2})(?:st|nd|rd|th))$"
)
_HOLIDAYS = (
    ("christmas eve", "december 24"), ("christmas(?: day)?", "december 25"), ("new year'?s eve", "december 31"),
    ("new year'?s(?: day)?", "january 1"), ("halloween", "october 31"), ("valentine'?s(?: day)?", "february 14"),
)
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def has_clock_time(text: str) -> bool:
    """True when a due phrase names a time of day or a length of time, not just a day."""
    s = re.sub(r"\b([ap])\.m\b\.?", r"\1m", words_to_digits(text.strip().lower()))
    return bool(_CLOCK_RE.search(s) or re.search(r"\b\d{1,2}:\d{2}\b|\b(?:minutes?|mins?|hours?|hrs?)\b|\b(?:tonight|morning|afternoon|evening)\b", s))


def _next_month_day(ref: datetime, month: str | None, day: int) -> datetime | None:
    """The next 9 AM on that day of the month (and month, when one was named); None when there is no such date."""
    year, number = ref.year, _MONTHS.index(month) + 1 if month else ref.month
    for _ in range(13):
        try:
            candidate = ref.replace(year=year, month=number, day=day, hour=9, minute=0, second=0, microsecond=0)
        except ValueError:
            candidate = None
        if candidate is not None and candidate.date() >= ref.date():
            return candidate
        if month:
            year += 1
        else:
            year, number = (year + 1, 1) if number == 12 else (year, number + 1)
    return None


def parse_due(text: str | None, now: datetime | None = None) -> tuple[float | None, str]:
    """Parse a natural or ISO due string into (epoch, display text)."""
    if not text:
        return None, ""
    ref = now or datetime.now()
    s = text.strip().lower()
    if s in {"", "none", "someday", "later"}:
        return None, ""
    if s in {"today", "tonight"}:
        hour = 20 if s == "tonight" else 18
        dt = ref.replace(hour=hour, minute=0, second=0, microsecond=0)
        if dt <= ref:
            # Past the default hour: still "today", so cap at 23:59 instead of rolling into tomorrow.
            end_of_day = ref.replace(hour=23, minute=59, second=0, microsecond=0)
            dt = min(ref + timedelta(hours=1), end_of_day)
        return dt.timestamp(), f"{dt.strftime('%a, %b')} {dt.day}"
    if s == "tomorrow":
        dt = (ref + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
        return dt.timestamp(), "Tomorrow"
    m = re.match(r"^in\s+(\d+)\s*(minute|minutes|min|mins|hour|hours|hr|hrs|day|days)$", s)
    if m:
        n = int(m.group(1))
        unit = m.group(2)
        if unit.startswith("min"):
            dt = ref + timedelta(minutes=n)
        elif unit.startswith("h"):
            dt = ref + timedelta(hours=n)
        else:
            dt = ref + timedelta(days=n)
        return dt.timestamp(), dt.strftime("%a, %b %d, %I:%M %p").replace(" 0", " ")
    for name, on in _HOLIDAYS:
        s = re.sub(rf"^(?:on )?{name}\b", on, s)
    if dated := _MONTH_DAY_RE.match(s):
        target = _next_month_day(ref, dated.group("month"), int(dated.group("day") or dated.group("bare")))
        if target is not None:
            return target.timestamp(), f"{target.strftime('%a, %b')} {target.day}"
    if clock := _CLOCK_RE.search(s):  # "december 28 at 4pm", "3 pm on the 5th"
        on = re.sub(r"^on\s+|\s+at$", "", " ".join((s[: clock.start()] + " " + s[clock.end():]).split()))
        dated = _MONTH_DAY_RE.match(on)
        at = _spoken_due(clock.group(0), ref.replace(hour=0, minute=0)) if dated else None
        target = _next_month_day(ref, dated.group("month"), int(dated.group("day") or dated.group("bare"))) if dated else None
        if at and target is not None:
            hour = datetime.fromtimestamp(at[0])
            if not re.search(r"[ap]m|noon|midnight|:", clock.group(0)) and 1 <= hour.hour <= 6:
                hour += timedelta(hours=12)  # "at 3" on a later day is the afternoon, as for "friday at 3"
            when = target.replace(hour=hour.hour, minute=hour.minute)
            return when.timestamp(), _fmt_dt(when)
    if s in _WEEKDAYS:
        days_ahead = (_WEEKDAYS[s] - ref.weekday()) % 7
        if days_ahead == 0:
            days_ahead = 7
        dt = (ref + timedelta(days=days_ahead)).replace(hour=9, minute=0, second=0, microsecond=0)
        return dt.timestamp(), s.title()
    spoken = _spoken_due(s, ref)
    if spoken is not None:
        return spoken
    # ISO date or datetime
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(text.strip(), fmt)
            if fmt == "%Y-%m-%d":
                dt = dt.replace(hour=9)
            return dt.timestamp(), dt.strftime("%a, %b %d, %I:%M %p").replace(" 0", " ")
        except ValueError:
            continue
    # Fallback: try fromisoformat
    try:
        dt = datetime.fromisoformat(text.strip())
        return dt.timestamp(), dt.strftime("%a, %b %d, %I:%M %p").replace(" 0", " ")
    except ValueError:
        pass
    return None, text.strip()


def _human_due(due_at: float | None, due_text: str, now: datetime) -> str:
    if due_at is None:
        return due_text or "Today"
    dt = datetime.fromtimestamp(due_at)
    today = now.date()
    if (dt.hour, dt.minute) == (23, 59) and today <= dt.date() <= today + timedelta(days=1):
        return "Today" if dt.date() == today else "Tomorrow"  # no time was given
    if dt.date() == today:
        return f"Today, {dt.strftime('%I:%M %p').lstrip('0')}"
    if dt.date() == today + timedelta(days=1):
        return f"Tomorrow, {dt.strftime('%I:%M %p').lstrip('0')}"
    return f"{dt.strftime('%a, %b')} {dt.day}"


def _read_state(path: Path) -> dict[str, Any]:
    _ensure(path)
    now = datetime.now()
    end_of_today = datetime.combine(now.date(), datetime.max.time()).timestamp()
    with _lock, _connect(path) as conn:
        groceries = [
            dict(r)
            for r in conn.execute("SELECT * FROM grocery_items ORDER BY checked ASC, created_at DESC").fetchall()
        ]
        names = _list_names(conn)
        reminders = [dict(r) for r in conn.execute("SELECT * FROM reminders ORDER BY completed ASC, due_at IS NULL, due_at ASC, id DESC").fetchall()]

    today: list[dict[str, Any]] = []
    upcoming: list[dict[str, Any]] = []
    completed: list[dict[str, Any]] = []
    for r in reminders:
        item = {
            "id": r["id"],
            "title": r["title"],
            "due_at": r["due_at"],
            "due": _human_due(r["due_at"], r["due_text"], now),
            "completed": bool(r["completed"]),
            "timer_id": r["timer_id"] if "timer_id" in r.keys() else None,
        }
        if r["completed"]:
            completed.append(item)
        elif r["due_at"] is None or r["due_at"] <= end_of_today:
            today.append(item)
        else:
            upcoming.append(item)

    items: dict[str, list[dict[str, Any]]] = {"": [], **{name: [] for name in names}}
    for g in groceries:
        items.setdefault(g["list"], []).append({"id": g["id"], "name": g["name"], "qty": g["qty"], "done": bool(g["checked"])})
    grocery_out = items.pop("")
    return {
        "type": "lists",
        "groceries": grocery_out,
        "named": [{"name": name, "items": rows} for name, rows in items.items()],
        "reminders": {"today": today, "upcoming": upcoming, "completed": completed},
        "counts": {
            "groceries": len(grocery_out),
            "groceries_open": sum(1 for g in grocery_out if not g["done"]),
            "today": len(today),
            "upcoming": len(upcoming),
            "completed": len(completed),
        },
        "updated": time.time(),
    }


MAX_TEXT_CHARS = 200


_ONE_ITEM = {
    "mac and cheese", "macaroni and cheese", "salt and pepper", "half and half", "peanut butter and jelly", "ham and cheese",
    "oil and vinegar", "salt and vinegar chips", "cream and sugar", "sweet and sour sauce", "pork and beans", "rice and beans",
    "cookies and cream", "black and tan", "head and shoulders", "arm and hammer", "ben and jerry's", "m and ms", "fish and chips",
    "biscuits and gravy", "chips and salsa", "chips and dip", "salt and pepper chips", "wipe and dry", "mix and match",
}


def split_items(spoken: str) -> list[str]:
    """ "milk, eggs and bread" is three things; "mac and cheese" is one."""
    items: list[str] = []
    for part in re.split(r"\s*,\s*(?:and\s+)?", spoken):
        keep = part.lower().strip()
        if not keep:
            continue
        held = {name: f"\0{i}\0" for i, name in enumerate(_ONE_ITEM)}
        for name, mark in held.items():
            keep = re.sub(rf"\b{re.escape(name)}(?!\w)", mark, keep)
        # The lowercased text only when a pair was held together, so other names keep their capitals.
        for piece in re.split(r"\s+and\s+(?:(?:some|a|an)\s+)?", keep if "\0" in keep else part, flags=re.I):
            for name, mark in held.items():
                piece = piece.replace(mark, name)
            piece = re.sub(r"^(?:and|some)\s+", "", piece.strip(), flags=re.I)
            if piece:
                items.append(piece)
    return items or [spoken]


def _and(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1] if names else ""


def _like(text: str) -> str:
    """LIKE pattern for "contains text"; "%" and "_" in what was said must not act as wildcards."""
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


_GROCERY_NAMES = {"", "grocery", "groceries", "shopping", "food", "supermarket"}
_TODO_NAMES = {"todo", "to do", "to-do", "task", "tasks", "chore", "chores"}


def list_name(spoken: Any) -> str:
    """ "my hardware store list" is "hardware store"; the grocery list, however it is called, is ""."""
    name = " ".join(re.sub(r"[^\w' -]+", " ", str(spoken or "").lower()).split())
    name = re.sub(r"^(?:(?:my|the|our|a|an|new)(?:\s+|$))+", "", name)
    name = re.sub(r"(?:^|\s+)lists?$", "", name)[:40].strip()
    return "" if name in _GROCERY_NAMES else "to-do" if name in _TODO_NAMES else name


def _list_names(conn: sqlite3.Connection) -> list[str]:
    return [r["name"] for r in conn.execute("SELECT name FROM named_lists ORDER BY created_at, name").fetchall()]


def _same_list(name: str, names: list[str]) -> str:
    """The list meant: "hardware" is the hardware store list when only one list fits. Else the name as it was said."""
    if not name or name in names:
        return name
    words = set(name.split())
    close = [n for n in names if words <= set(n.split()) or set(n.split()) <= words]
    return close[0] if len(close) == 1 else name


_ON_A_LIST = {
    "add_grocery", "has_grocery", "clear_groceries", "check_grocery", "uncheck_grocery", "remove_grocery", "clear_completed_groceries",
}


def _run_sync(action: str, args: dict[str, Any], path: Path) -> dict[str, Any]:
    _ensure(path)
    now_ts = time.time()
    with _lock, _connect(path) as conn:
        names = _list_names(conn)
        spoken = list_name(args.get("list"))
        on = spoken if action == "create_list" else _same_list(spoken, names)
        label = f"{on or 'grocery'} list"

        if action == "list_names":
            others = f"your grocery list, {_and(names)}" if names else "only your grocery list"
            return {"summary": f"You have {others}."}
        if action == "create_list":
            if not on:
                return {"summary": "What should the list be called?" if args.get("list") is None else "Your grocery list is already there."}
            if on in names:
                return {"summary": f"You already have a {label}.", "list": on}
            conn.execute("INSERT INTO named_lists (name, created_at) VALUES (?, ?)", (on, now_ts))
            conn.commit()
            return {"summary": f"Your {label} is ready.", "list": on}
        if on and on not in names and action in {"list", "delete_list", *_ON_A_LIST} - {"add_grocery"}:
            return {"summary": f"You don't have a {label}.", "missing": True}
        if action == "delete_list":
            if not on:
                return {"summary": "The grocery list stays. I can clear it if you say clear my grocery list."}
            count = conn.execute("DELETE FROM grocery_items WHERE list = ?", (on,)).rowcount
            conn.execute("DELETE FROM named_lists WHERE name = ?", (on,))
            conn.commit()
            return {"summary": f"Deleted your {label}" + (f" and the {count} item{'s' if count != 1 else ''} on it." if count else ".")}
        if action == "list" and on:
            todo = [
                r["name"] for r in
                conn.execute("SELECT name FROM grocery_items WHERE list = ? AND checked = 0 ORDER BY created_at DESC, id DESC", (on,))
            ]
            rest = f" and {len(todo) - 8} more" if len(todo) > 8 else ""
            said = f"{', '.join(todo[:8])}{rest}" if rest else _and(todo)
            return {"summary": f"On your {label}: {said}." if todo else f"There's nothing left on your {label}.", "list": on}

        if action == "add_grocery":
            item = " ".join(str(args.get("item") or "").split())
            if not item:
                return {"summary": f"What should I add to the {label}?"}
            if on and on not in names:
                conn.execute("INSERT INTO named_lists (name, created_at) VALUES (?, ?)", (on, now_ts))
            item = item[:MAX_TEXT_CHARS]
            qty = str(args.get("qty") or "").strip()[:40]
            added: list[str] = []
            there: list[str] = []
            new_id = None
            for name in split_items(item):
                row = conn.execute("SELECT id FROM grocery_items WHERE lower(name) = ? AND checked = 0 AND list = ?", (name.lower(), on)).fetchone()
                if row and not qty:
                    there.append(name)
                    continue
                new_id = conn.execute(
                    "INSERT INTO grocery_items (name, qty, created_at, list) VALUES (?, ?, ?, ?)", (name, qty, now_ts, on)
                ).lastrowid
                added.append(name)
            conn.commit()
            new = bool(on) and on not in names
            said = f"Added {_and(added)} to {'a new' if new else 'your'} {label}." if added else ""
            if there:
                said = f"{said} {_and(there)} {'is' if len(there) == 1 else 'are'} already on {'it' if added else f'your {label}'}.".strip()
                said = said[0].upper() + said[1:]
            return {"summary": said, "id": new_id, "list": on}

        if action == "has_grocery":
            name = " ".join(str(args.get("item") or "").lower().split())
            rows = conn.execute(
                "SELECT name FROM grocery_items WHERE checked = 0 AND lower(name) LIKE ? ESCAPE '\\' AND list = ?", (_like(name), on)
            ).fetchall()
            if not name or not rows:
                return {"summary": f"No, {name or 'that'} isn't on your {label}."}
            return {"summary": f"Yes, {_and([r['name'] for r in rows[:4]])} {'is' if len(rows) == 1 else 'are'} on your {label}.", "list": on}

        if action == "clear_groceries":
            cur = conn.execute("DELETE FROM grocery_items WHERE list = ?", (on,))
            conn.commit()
            count = cur.rowcount
            return {"summary": f"Cleared {count} item{'s' if count != 1 else ''} from your {label}." if count else f"Your {label} is already empty.", "list": on}

        if action in {"check_grocery", "uncheck_grocery", "remove_grocery"}:
            item_id = args.get("item_id")
            if item_id is None:
                name = re.sub(r"^(?:the|any|some|my) (?=\S)", "", " ".join(str(args.get("item") or "").lower().split()))
                if not name:
                    return {"summary": f"Which item on your {label} do you mean?" if on else "Which grocery item do you mean?"}
                # Exact name first, then the item still in the state the action needs ("check" wants an open item).
                order = "checked DESC" if action == "uncheck_grocery" else "checked ASC"
                row = conn.execute(
                    f"SELECT id, name FROM grocery_items WHERE lower(name) LIKE ? ESCAPE '\\' AND list = ? "
                    f"ORDER BY (lower(name) = ?) DESC, {order}, id DESC LIMIT 1",
                    (_like(name), on, name),
                ).fetchone()
                item_id = row["id"] if row else None
            if item_id is None:
                return {"summary": f"I could not find that on your {label}."}
            row = conn.execute("SELECT name, list FROM grocery_items WHERE id = ?", (item_id,)).fetchone()
            if row is None:
                return {"summary": "I could not find that grocery item."}
            if action == "remove_grocery":
                conn.execute("DELETE FROM grocery_items WHERE id = ?", (item_id,))
                summary = f"Removed {row['name']} from your {row['list'] or 'grocery'} list."
            else:
                checked = 1 if action == "check_grocery" else 0
                conn.execute(
                    "UPDATE grocery_items SET checked = ?, completed_at = ? WHERE id = ?",
                    (checked, now_ts if checked else None, item_id),
                )
                summary = (
                    f"Checked off {row['name']}."
                    if checked
                    else f"Unchecked {row['name']}."
                )
            conn.commit()
            return {"summary": summary, "list": row["list"]}

        if action == "clear_completed_groceries":
            cur = conn.execute("DELETE FROM grocery_items WHERE checked = 1 AND list = ?", (on,))
            conn.commit()
            done = f"{cur.rowcount} finished item{'s' if cur.rowcount != 1 else ''}"
            return {"summary": f"Cleared {done} from your {label}.", "list": on}

        if action == "add_reminder":
            title = " ".join(str(args.get("title") or args.get("item") or "").split())[:MAX_TEXT_CHARS]
            if not title:
                return {"summary": "What should I remind you about?"}
            due_at, due_text = parse_due(str(args.get("due") or ""))
            if day := args.get("all_day"):  # belongs to a day without a time, so it must not ring
                on = datetime.fromtimestamp(due_at) if day == "due" and due_at else datetime.now() + timedelta(days=day == "tomorrow")
                due_at, due_text = on.replace(hour=23, minute=59, second=0, microsecond=0).timestamp(), ""
            if due_at and now_ts - 86400 < due_at <= now_ts and not day and _CLOCK_RE.search(said := str(args.get("due") or "").lower()) and not _DATED_RE.search(said):
                later = datetime.fromtimestamp(due_at) + timedelta(days=1)  # "at 5", said at eight in the evening
                due_at, due_text = later.timestamp(), _fmt_dt(later)
            if due_at:  # "remind me to call mom", then "at 5": the same reminder, now with a time
                conn.execute(
                    "DELETE FROM reminders WHERE lower(title) = ? AND due_at IS NULL AND completed = 0 AND created_at > ?",
                    (title.lower(), now_ts - 300),
                )
            cur = conn.execute(
                "INSERT INTO reminders (title, due_at, due_text, created_at) VALUES (?, ?, ?, ?)",
                (title, due_at, due_text, now_ts),
            )
            conn.commit()
            when = _human_due(due_at, due_text, datetime.now())
            return {
                "summary": f"Reminder added: {title}" + (f" for {when}." if due_at else "."),
                "reminder_id": cur.lastrowid,
                "title": title,
                "due_at": due_at,
                "scheduled": bool(due_at and due_at > now_ts + 1.0 and not args.get("all_day")),
            }

        if action in {"complete_reminder", "uncomplete_reminder", "delete_reminder"}:
            item_id = args.get("item_id")
            if item_id is None:
                title = " ".join(str(args.get("title") or args.get("item") or "").lower().split())
                if title in {"last", "latest", "newest", "last one", "most recent"}:
                    row = conn.execute("SELECT id FROM reminders WHERE completed = 0 ORDER BY id DESC LIMIT 1").fetchone()
                elif title:
                    row = conn.execute(
                        "SELECT id FROM reminders WHERE lower(title) LIKE ? ESCAPE '\\' "
                        "ORDER BY (lower(title) = ?) DESC, completed ASC, id DESC LIMIT 1",
                        (_like(title), title),
                    ).fetchone()
                else:  # "cancel my reminder": plain enough when there is only one
                    waiting = conn.execute("SELECT id, title FROM reminders WHERE completed = 0 ORDER BY id DESC").fetchall()
                    if not waiting:
                        return {"summary": "You have no reminders."}
                    if len(waiting) > 1:
                        return {"summary": f"Which one: {' or '.join(str(r['title']) for r in waiting[:4])}?"}
                    row = waiting[0]
                item_id = row["id"] if row else None
            if item_id is None:
                return {"summary": "I could not find that reminder."}
            row = conn.execute("SELECT title, due_at, timer_id FROM reminders WHERE id = ?", (item_id,)).fetchone()
            if row is None:
                return {"summary": "I could not find that reminder."}
            extra: dict[str, Any] = {"summary": ""}
            if action == "delete_reminder":
                conn.execute("DELETE FROM reminders WHERE id = ?", (item_id,))
                extra["summary"] = f"Deleted reminder: {row['title']}."
                if row["timer_id"]:
                    extra["cancel_timer_id"] = row["timer_id"]
            else:
                done = 1 if action == "complete_reminder" else 0
                conn.execute(
                    "UPDATE reminders SET completed = ?, completed_at = ? WHERE id = ?",
                    (done, now_ts if done else None, item_id),
                )
                if done:
                    extra["summary"] = f"Completed reminder: {row['title']}."
                    if row["timer_id"]:
                        extra["cancel_timer_id"] = row["timer_id"]
                else:
                    extra["summary"] = f"Reopened reminder: {row['title']}."
                    extra["reschedule"] = bool(row["due_at"] and row["due_at"] > now_ts + 1.0)
                    extra["reminder_id"] = item_id
                    extra["title"] = row["title"]
                    extra["due_at"] = row["due_at"]
                    extra["cancel_timer_id"] = row["timer_id"]
            conn.commit()
            return extra

    return {"summary": ""}


def dated_reminders(settings: Settings, start: float, end: float) -> list[dict[str, Any]]:
    """Reminders due in [start, end): title, due_at, and whether only the day was given. For the calendar."""
    path = _db_path(settings)
    _ensure(path)
    with _lock, _connect(path) as conn:
        rows = conn.execute(
            "SELECT title, due_at FROM reminders WHERE due_at >= ? AND due_at < ? AND (completed = 0 OR due_at <= ?) ORDER BY due_at",
            (start, end, time.time()),
        ).fetchall()
    out = []
    for r in rows:
        due = datetime.fromtimestamp(r["due_at"])
        out.append({"title": r["title"], "due_at": r["due_at"], "all_day": (due.hour, due.minute) == (23, 59)})
    return out


def _set_reminder_timer(path: Path, reminder_id: int, timer_id: str | None) -> None:
    _ensure(path)
    with _lock, _connect(path) as conn:
        conn.execute("UPDATE reminders SET timer_id = ? WHERE id = ?", (timer_id, reminder_id))
        conn.commit()


def mark_reminder_complete_by_timer(timer_id: str, db_path: str | Path | None = None) -> int | None:
    """Mark a reminder completed when its scheduled TimerManager entry fires."""
    path = Path(db_path) if db_path else _db_path()
    _ensure(path)
    with _lock, _connect(path) as conn:
        row = conn.execute(
            "SELECT id FROM reminders WHERE timer_id = ? ORDER BY id DESC LIMIT 1", (timer_id,)
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            "UPDATE reminders SET completed = 1, completed_at = ?, timer_id = NULL WHERE id = ?",
            (time.time(), row["id"]),
        )
        conn.commit()
        return int(row["id"])


def _repeating_reminders() -> list[Routine]:
    """"Remind me every day at 8" is kept as a routine whose only step says it."""
    kept = ROUTINES.store.list() if ROUTINES.store is not None else []
    return [r for r in kept if r.enabled and len(r.steps) == 1 and str(r.steps[0].get("say") or "").startswith("Reminder: ")]


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Execute a grocery/reminder action and return summary + rich card."""
    action = str(args.get("action") or "list")
    path = _db_path(settings)
    if action == "clear_reminders":
        state = await asyncio.to_thread(_read_state, path)
        waiting = [*state["reminders"]["today"], *state["reminders"]["upcoming"]]
        result = {"summary": "You have no reminders."}
        for reminder in waiting:
            result = await run({"action": "delete_reminder", "item_id": reminder["id"]}, settings)
        if len(waiting) > 1:
            result["summary"] = f"Deleted all {len(waiting)} reminders."
        if repeating := _repeating_reminders():
            names = " and ".join(f"{r.name}, {describe_when(r.trigger)}" for r in repeating[:3])
            result["summary"] = f"{result['summary'] if waiting else 'Nothing to clear.'} Still repeating: {names}."
        return result
    if action == "delete_reminder" and args.get("item_id") is None and not str(args.get("title") or args.get("item") or "").strip():
        if repeating := _repeating_reminders():  # "cancel my reminder": plain enough when there is only one of any kind
            state = await asyncio.to_thread(_read_state, path)
            names = [r["title"] for r in (*state["reminders"]["today"], *state["reminders"]["upcoming"])] + [r.name for r in repeating]
            if len(names) > 1:
                return {"summary": f"Which one: {' or '.join(names[:4])}?"}
            args = {**args, "title": names[0]}
    if action == "add_plans":
        day = str(args.get("day") or "today")
        saved: list[str] = []
        result: dict[str, Any] = {"summary": "What are your plans?"}
        for plan in args.get("plans") or []:
            title, due = str(plan.get("title") or ""), str(plan.get("due") or "")
            if due and day == "tomorrow" and "tomorrow" not in due:
                due = f"tomorrow {due}"
            when = {"due": due} if due else {"all_day": day}
            result = await run({"action": "add_reminder", "title": title, **when}, settings)
            saved.append(f"{title} {plan['due']}" if due else title)
        if saved:
            result["summary"] = f"Saved for {day}: {', '.join(saved)}."
        return result
    result = await asyncio.to_thread(_run_sync, action, args, path)
    if action == "delete_reminder" and "could not find" in result["summary"]:
        name = " ".join(str(args.get("title") or "").lower().split())
        repeating = _repeating_reminders()
        # The whole name, or a word or two of it ("the vitamins reminder") when only one has them.
        found = [r for r in repeating if r.name.lower() == name] or [r for r in repeating if re.search(rf"\b{re.escape(name)}\b", r.name.lower())]
        if name and len(found) == 1 and ROUTINES.store is not None and ROUTINES.store.delete(found[0].id):
            result = {"summary": f"Deleted the repeating reminder: {found[0].name}."}
        elif name and len(found) > 1:
            result = {"summary": f"Which one: {' or '.join(r.name for r in found[:4])}?"}

    if result.get("scheduled") or result.get("reschedule"):
        try:
            from server.tools.timers import get_manager

            mgr = get_manager(settings)
            if result.get("cancel_timer_id"):
                await mgr.cancel_by_id(str(result["cancel_timer_id"]))
            entry = await mgr.add_reminder(
                str(result.get("title") or "Reminder"),
                float(result.get("due_at") or 0.0),
                reminder_id=int(result.get("reminder_id") or 0) or None,
            )
            await asyncio.to_thread(_set_reminder_timer, path, int(result["reminder_id"]), entry.id)
        except Exception as exc:
            result["summary"] = str(result.get("summary") or "") + f" (Timer scheduling failed: {exc})"
    elif result.get("cancel_timer_id"):
        try:
            from server.tools.timers import get_manager

            await get_manager(settings).cancel_by_id(str(result["cancel_timer_id"]))
        except Exception:
            pass

    card = await asyncio.to_thread(_read_state, path)
    open_groceries = [g["name"] for g in card["groceries"] if not g["done"]]
    card["focus"] = result.get("list")  # the list this was about, so the screen opens on it
    if action == "list_reminders":
        waiting = [*card["reminders"]["today"], *card["reminders"]["upcoming"]]
        said = [f"{r['title']}{', ' + r['due'] if r['due_at'] else ''}" for r in waiting]
        said += [f"{r.name}, {describe_when(r.trigger)}" for r in _repeating_reminders()]
        more = f"; and {len(said) - 5} more" if len(said) > 5 else ""
        count = f"{len(said)} reminder{'' if len(said) == 1 else 's'}"
        result["summary"] = f"You have {count}: {'; '.join(said[:5])}{more}." if said else "You have no reminders."
    if action == "list" and not result.get("summary"):
        parts: list[str] = []
        if open_groceries:
            parts.append("On your grocery list: " + ", ".join(open_groceries[:6]) + ".")
        else:
            parts.append("Your grocery list is empty.")
        today_count = card["counts"]["today"]
        if today_count:
            parts.append(f"You have {today_count} reminder" + ("s" if today_count != 1 else "") + " for today.")
        result["summary"] = " ".join(parts)
    summary = str(result.get("summary") or "")
    return {
        "summary": summary,
        "card": card,
        "data": card,
        "telemetry": {
            "title": "Lists and Reminders",
            "subtitle": f"{card['counts']['groceries_open']} groceries · {card['counts']['today']} today",
            "status": "ok",
            "metrics": [
                {"label": "Groceries", "value": str(card["counts"]["groceries_open"])},
                {"label": "Today", "value": str(card["counts"]["today"])},
                {"label": "Upcoming", "value": str(card["counts"]["upcoming"])},
            ],
        },
    }

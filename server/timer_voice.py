"""Spoken changes to timers and alarms that already exist: pause, take time off, move, skip, cancel the named one."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from server.spoken_numbers import scan_duration, words_to_digits
from server.timers import MAX_TIMER_SECONDS, TimerManager, _spoken_clock, alarms_spoken, format_duration, repeat_words

if TYPE_CHECKING:
    from server.router import RouteResult

_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_DAY = rf"(?:{'|'.join(_DAYS)})"
_POLITE = r"^(?:(?:can|could|would|will) you )?(?:please )?"
_MY = r"(?:the |my |that |this )?"

_PAUSE_RE = re.compile(rf"{_POLITE}(?P<verb>pause|hold|freeze|resume|continue|unpause|restart|reset) {_MY}(?P<label>[a-z0-9' ]{{1,24}} )?timers?$")
_UNPAUSE_RE = re.compile(rf"{_POLITE}(?P<verb>start|restart) {_MY}(?P<label>[a-z0-9' ]{{1,24}} )?timer (?P<over>again|over|over again)$")
_TAKE_OFF_RE = re.compile(
    rf"{_POLITE}(?:take|remove|subtract|knock|cut) (?P<much>.{{1,40}}?) (?:off|from|off of) {_MY}(?P<label>[a-z0-9' ]{{1,24}} )?timer$"
)
_VALUE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*-?\s*(hours?|hrs?|minutes?|mins?|seconds?|secs?)?\b")
_TWO_TIMERS_RE = re.compile(r"\btimers\b|\btimer\b.{0,40}\band (?:a |another )(?:timer |second |one )?.{0,40}\d")
_COUNT_RE = re.compile(r"\b(2|3|4|5) (?:different |separate )?timers\b")

_CLOCK_WORDS_RE = re.compile(r"[ap]\.?m\b|\bnoon\b|\bmidnight\b|\bmorning\b|\bevening\b|\bafternoon\b|\btonight\b|\bnight\b")
_MOVE_RE = re.compile(
    rf"{_POLITE}(?:move|change|push|shift|reschedule|switch) {_MY}(?P<which>.{{0,40}}?)\s?alarm(?P<from> (?:from|for|at) .{{1,20}}?)? to (?P<to>.+)$"
)
_SHIFT_RE = re.compile(
    rf"{_POLITE}(?:move|change|push|shift|make|set) {_MY}(?P<which>.{{0,40}}?)\s?alarm (?P<rest>.+)$"
)
_SKIP_RE = re.compile(rf"{_POLITE}skip {_MY}(?P<which>.{{0,40}}?)\s?alarm\b(?P<rest>.*)$|^no alarm (?P<day>tomorrow)$")
_ALARM_NAME_RE = re.compile(r"\b([a-z][a-z']+) alarms?\b")
_NOT_A_NAME = {
    "the", "my", "a", "an", "this", "that", "all", "every", "any", "am", "pm", "of", "for", "o'clock", "next", "first", "off",
    "cancel", "stop", "clear", "delete", "remove", "dismiss", "kill", "skip", "current", "only", "other", "daily", "me",
    "tomorrow", "tomorrow's", "today's", "tonight's", "weekday", "weekend", "noon", "midnight", "on", "both", "those", "these",
    *_DAYS, *(f"{d}'s" for d in _DAYS),
}


def split_days(text: str, today: date | None = None) -> tuple[str, list[int] | None, date | None]:
    """Take the day out of an alarm request: ("wake me up at 7", [0..4], None) for "every weekday"."""
    today = today or date.today()
    s = text
    days: list[int] | None = None
    on: date | None = None

    def cut(pattern: str) -> bool:
        nonlocal s
        out, n = re.subn(pattern, " ", s, count=1)
        s = " ".join(out.split())
        return bool(n)

    if cut(r"\b(?:on |every )?(?:weekdays?|week days?|monday (?:to|through) friday)\b"):
        days = [0, 1, 2, 3, 4]
    elif cut(r"\b(?:on |at )?(?:every weekend|weekends)\b"):
        days = [5, 6]
    elif cut(r"\b(?:every ?day|daily|each day|every morning)\b"):
        days = list(range(7))
    elif m := re.search(rf"\b(?:every |on )?({_DAY}s?)((?: and |,? ){_DAY}s?)*\b", s):
        names = re.findall(_DAY, m.group(0))
        repeating = "every" in m.group(0) or bool(re.search(rf"{_DAY}s\b", m.group(0)))
        if repeating:
            days = [_DAYS.index(n) for n in names]
        elif len(names) == 1 and not re.search(r"\bnext\s*$", s[: m.start()]):
            on = today + timedelta(days=(_DAYS.index(names[0]) - today.weekday()) % 7 or 7)
        else:
            return text, None, None
        s = " ".join((s[: m.start()] + " " + s[m.end():]).split())
    elif cut(r"\b(?:for )?tomorrow\b"):
        on = today + timedelta(days=1)
    if days is not None or on is not None:
        s = re.sub(r"\bfor at\b", "at", re.sub(r"\s+(?:for|on|at)$", "", s))
        s = re.sub(r"\balarm (?=\d)", "alarm for ", s)
    return s, days, on


def _active(timers: TimerManager, label: str | None) -> list[dict[str, Any]]:
    label = (label or "").strip()
    pool = timers.list_active("timer")
    if not label or label in {"countdown", "kitchen timer"}:
        return pool
    seconds, rest = scan_duration(label)
    if seconds and not rest.strip(" -"):
        return [t for t in pool if t["total_seconds"] == seconds]
    return [t for t in pool if label in str(t["label"]).lower()]


def _name(timer: Any) -> str:
    label = timer["label"] if isinstance(timer, dict) else timer.label
    return "" if label == "Timer" else f"{label} "


async def timer_change(cleaned: str, timers: TimerManager) -> RouteResult | None:
    """Pause, resume, restart, shorten, or several timers at once; None for anything else."""
    from server.router import RouteResult, _timer_telemetry

    def done(intent: str, reply: str) -> RouteResult:
        return RouteResult(intent=intent, reply=reply, timers_changed=True, telemetry=_timer_telemetry(timers))

    if m := _TAKE_OFF_RE.match(cleaned):
        cut, rest = scan_duration(m.group("much"))
        if not cut or rest.strip():
            return None
        pool = _active(timers, m.group("label"))
        if not pool:
            return RouteResult(intent="extend_timer", reply="I couldn't find that timer.")
        try:
            entry = await timers.extend(str(pool[0]["id"]), -cut)
        except ValueError as exc:
            return RouteResult(intent="extend_timer", reply=str(exc))
        if entry is None:
            return RouteResult(intent="extend_timer", reply="That timer just finished.")
        return done("extend_timer", f"Took {format_duration(cut)} off your {_name(entry)}timer. {format_duration(entry.remaining_seconds())} left.")

    if m := _PAUSE_RE.match(cleaned) or _UNPAUSE_RE.match(cleaned):
        verb = m.group("verb")
        over = m.re is _UNPAUSE_RE
        action = "pause" if verb in {"pause", "hold", "freeze"} else "restart" if verb in {"restart", "reset"} or over else "resume"
        pool = _active(timers, m.group("label"))
        if not pool:
            return RouteResult(intent=f"{action}_timer", reply="There is no timer to " + action + ".")
        # The one this can apply to: pausing wants a running timer, carrying on wants a paused one.
        fits = [t for t in pool if bool(t["paused"]) == (action == "resume")] if action != "restart" else pool
        if not fits:
            state = "already paused" if action == "pause" else "already running"
            return RouteResult(intent=f"{action}_timer", reply=f"Your {_name(pool[0])}timer is {state}.")
        entry = await getattr(timers, action)(str(fits[0]["id"]))
        if entry is None:
            return RouteResult(intent=f"{action}_timer", reply="That timer just finished.")
        left = format_duration(entry.remaining_seconds())
        said = {"pause": "Paused your {}timer with {} left.", "resume": "Your {}timer is running again, {} left.",
                "restart": "Started your {}timer over, {} left."}[action]
        return done(f"{action}_timer", said.format(_name(entry), left))

    lengths = _several(cleaned)
    if lengths:
        for seconds in lengths:
            await timers.add_timer(seconds)
        spoken = [format_duration(s) for s in lengths]
        return done("set_timer", f"{len(lengths)} timers set, for {', '.join(spoken[:-1])} and {spoken[-1]}.")
    return None


def _several(cleaned: str) -> list[int] | None:
    """[300, 600] for "set two timers for 5 and 10 minutes"; None when it is one timer or not clear."""
    s = words_to_digits(cleaned)
    if not re.match(rf"{_POLITE}(?:set|start|make|create)\b", s) or not _TWO_TIMERS_RE.search(s):
        return None
    count = _COUNT_RE.search(s)
    s = _COUNT_RE.sub("timers", s)
    if re.search(r"\b(?:called|named|half|quarter)\b", s):
        return None  # names and fractions are better left to the model than half understood
    found = [(float(n), u or "") for n, u in _VALUE_RE.findall(s)]
    if len(found) < 2 or not found[-1][1] or (count and int(count.group(1)) != len(found)):
        return None
    if not count and re.search(r"hours? and \d+ minutes?", s):
        return None  # "timers for 1 hour and 30 minutes" is one length
    out, unit = [], ""
    for amount, own in reversed(found):  # "5 and 10 minutes": a bare number takes the unit that follows
        unit = own or unit
        out.append(int(amount * {"h": 3600, "m": 60, "s": 1}[unit[0]]))
    out.reverse()
    return out if all(0 < s <= MAX_TIMER_SECONDS for s in out) else None


# ------------------------------------------------------------------ alarms
def _spoken_time(text: str) -> tuple[int, int, bool] | None:
    """(hour, minute, am/pm was said) for the clock time in `text`."""
    from server.router import _parse_alarm_time

    s = words_to_digits(text)
    if not re.search(r"\d|\bnoon\b|\bmidnight\b", s):
        return None
    m = re.search(r"\b(?:half|quarter|\d{1,2}) (?:past|to) \d{1,2}\b|\b\d{1,4}(?::\d{2}| \d{2})?\b|\bnoon\b|\bmidnight\b", s)
    if m is None:
        return None
    tail = re.match(r"\s*(?:o'?clock\s*)?(?:[ap]\.?\s?m\b\.?|in the (?:morning|evening|afternoon)|at night|tonight)?", s[m.end():])
    parsed = _parse_alarm_time(m.group(0) + (tail.group(0) if tail else ""), wake=True)
    if parsed is None:
        return None
    return parsed[0], parsed[1], bool(_CLOCK_WORDS_RE.search(m.group(0) + (tail.group(0) if tail else "")))


def _pick(text: str, timers: TimerManager) -> tuple[list[dict[str, Any]], bool]:
    """The alarms a sentence is about, and whether it named one (by time or label)."""
    alarms = timers.list_active("alarm")
    at = _spoken_time(re.sub(r"\btomorrow\b", " ", text))
    if at is not None:
        ids = {e.id for e in timers.alarms_at(at[0], at[1], exact=at[2])}
        return [a for a in alarms if a["id"] in ids], True
    m = _ALARM_NAME_RE.search(text)
    word = m.group(1) if m else ""
    if word == "morning":
        return [a for a in alarms if datetime.fromtimestamp(a["fire_at"], timers.tz).hour < 12], True
    if word and word not in _NOT_A_NAME:
        return [a for a in alarms if word in str(a["label"]).lower()], True
    if re.search(r"\b(?:next|first) alarm\b", text):
        return alarms[:1], True
    return alarms, False


def _clock_of(alarm: dict[str, Any], timers: TimerManager) -> str:
    when = datetime.fromtimestamp(alarm["fire_at"], timers.tz)
    return _spoken_clock(when.hour, when.minute)


def _which(timers: TimerManager, verb: str) -> str:
    return f"{alarms_spoken(timers)} Which one should I {verb}?"


def _no_such(timers: TimerManager) -> str:
    return "You have no alarms set." if not timers.list_active("alarm") else f"I don't see that alarm. {alarms_spoken(timers)}"


def _day_named(text: str, timers: TimerManager) -> tuple[date | None, str]:
    today = datetime.now(timers.tz).date()
    if re.search(r"\btomorrow(?:'s)?\b", text):
        return today + timedelta(days=1), "tomorrow"
    if m := re.search(rf"\b({_DAY})\b", text):
        return today + timedelta(days=(_DAYS.index(m.group(1)) - today.weekday()) % 7), f"on {m.group(1).title()}"
    return None, ""


async def alarm_cancel(cleaned: str, timers: TimerManager) -> RouteResult:
    """Cancel the alarm that was named, all of them when asked, and say which one went."""
    from server.router import RouteResult

    def out(reply: str, changed: bool = False) -> RouteResult:
        return RouteResult(intent="cancel_alarm", reply=reply, timers_changed=changed)

    if re.search(r"\b(?:all|every|any|both)\b", cleaned) and not re.search(rf"\b(?:every ?(?:day|{_DAY})|{_DAY})\b", cleaned):
        removed = await timers.cancel_matching(kind="alarm", cancel_all=True)
        return out(f"Cancelled {len(removed)} alarm{'s' if len(removed) != 1 else ''}." if removed else "You have no alarms set.", bool(removed))
    found, named = _pick(cleaned, timers)
    day, spoken_day = _day_named(cleaned, timers)
    if day is not None:
        found = [a for a in found if datetime.fromtimestamp(a["fire_at"], timers.tz).date() == day]
    if not found:
        return out(_no_such(timers))
    if len(found) > 1:
        return out(_which(timers, "cancel") if not named else f"There are {len(found)} like that. {_which(timers, 'cancel')}")
    target = found[0]
    if day is not None and target["repeat"]:
        return await _skip(target, spoken_day, timers)
    at, repeat = _clock_of(target, timers), target["repeat"]
    await timers.cancel_by_id(target["id"])
    return out(f"Cancelled your {at} alarm{', the one ' + repeat if repeat else ''}.", True)


async def _skip(target: dict[str, Any], spoken_day: str, timers: TimerManager) -> RouteResult:
    from server.router import RouteResult

    at = _clock_of(target, timers)
    entry = await timers.skip_next(target["id"])
    if entry is None:
        return RouteResult(intent="cancel_alarm", reply="That alarm just went off.")
    back = datetime.fromtimestamp(entry.fire_at, timers.tz)
    return RouteResult(
        intent="cancel_alarm", reply=f"Skipping your {at} alarm {spoken_day}. It's back on {back:%A}.", timers_changed=True
    )


async def alarm_change(cleaned: str, timers: TimerManager) -> RouteResult | None:
    """Skip a repeating alarm once, or move an alarm to another time; None for anything else."""
    from server.router import RouteResult, _parse_alarm_time

    if m := _SKIP_RE.match(cleaned):
        found, named = _pick(cleaned, timers)
        day, _spoken = _day_named(cleaned, timers)
        if day is not None:
            found = [a for a in found if datetime.fromtimestamp(a["fire_at"], timers.tz).date() == day]
        if not found:
            return RouteResult(intent="cancel_alarm", reply=_no_such(timers))
        if len(found) > 1 and not (named and day):
            return RouteResult(intent="cancel_alarm", reply=_which(timers, "skip"))
        target = found[0]
        if target["repeat"]:
            when = datetime.fromtimestamp(target["fire_at"], timers.tz)
            tomorrow = datetime.now(timers.tz).date() + timedelta(days=1)
            return await _skip(target, "tomorrow" if when.date() == tomorrow else f"on {when:%A}", timers)
        at = _clock_of(target, timers)
        await timers.cancel_by_id(target["id"])
        return RouteResult(intent="cancel_alarm", reply=f"Cancelled your {at} alarm.", timers_changed=True)

    m = _MOVE_RE.match(cleaned)
    shift = 0
    if m is None:
        m = _SHIFT_RE.match(cleaned)
        if m is None:
            return None
        shift, rest = scan_duration(m.group("rest"))
        words = set(rest.split())
        if not shift or not words or words - {"back", "later", "earlier", "forward", "up", "by", "sooner"}:
            return None
        if words & {"earlier", "forward", "up", "sooner"}:
            shift = -shift
        found, _named = _pick(f"{m.group('which')} alarm", timers)
    else:
        if re.search(r"\b(?:volume|song|music|tone|sound|play|label|name|recipe)\b", cleaned):
            return None
        found, _named = _pick(f"{m.group('which')} alarm {m.group('from') or ''}", timers)
    if not found:
        return RouteResult(intent="update_alarm", reply=_no_such(timers))
    if len(found) > 1:
        return RouteResult(intent="update_alarm", reply=_which(timers, "change"))
    target = found[0]
    old = datetime.fromtimestamp(target["fire_at"], timers.tz)
    if shift:
        new = old + timedelta(seconds=shift)
        hour, minute = new.hour, new.minute
    else:
        parsed = _parse_alarm_time(m.group("to"), wake=True)
        if parsed is None:
            return None  # "to tomorrow", "to a different song"
        hour, minute, _daily = parsed
        if not _CLOCK_WORDS_RE.search(m.group("to")) and hour <= 12:
            hour = hour % 12 + (12 if old.hour >= 12 else 0)  # "to 8" keeps a morning alarm in the morning
    entry = await timers.update_alarm(target["id"], hour=hour, minute=minute)
    if entry is None:
        return RouteResult(intent="update_alarm", reply="That alarm just went off.")
    tail = f", {repeat_words(entry)}" if entry.repeat_daily else ""
    return RouteResult(
        intent="update_alarm",
        reply=f"Moved your alarm from {_spoken_clock(old.hour, old.minute)} to {_spoken_clock(hour, minute)}{tail}.",
        timers_changed=True,
    )

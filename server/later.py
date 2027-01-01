"""House and music commands with a time in them: "turn off the lights in 10 minutes", "stop the music at 11".

The command is kept as the sentence it was said in and goes through the normal router when it comes due. It is held by a
second TimerManager, so it survives a restart, is dropped when it is long overdue, and never shows up as a ringing timer.
"""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from server.spoken_numbers import scan_duration, words_to_digits
from server.timer_voice import split_days
from server.timers import TimerManager

_POLITE_RE = re.compile(r"^(?:(?:can|could|would|will) you )?(?:please )?")
_MUSIC = r"(?:the |my |some )?(?:music|song|songs|playback|audio|movie|video|show|radio)"
_VERB = r"(?:turn|switch|dim|brighten|set|lock|unlock|close|open|shut|stop|pause|resume|play)"
_COMMAND_RE = re.compile(
    rf"^(?:(?:turn|switch) (?:on|off) .+|(?:turn|switch) .+ (?:on|off)|(?:dim|brighten|lock|unlock|close|open|shut) .+"
    rf"|set .+ to .+|(?:stop|pause|resume|play|turn off) {_MUSIC}|stop playing(?: music)?)$"
)
_MUSIC_COMMAND_RE = re.compile(rf"^(?:stop|pause|resume|play|turn off) {_MUSIC}$|^stop playing(?: music)?$")
_OTHER_THINGS_RE = re.compile(r"\b(?:timers?|alarms?|reminders?|remind|volume|recipes?|wake\s*word|and then|and also)\b")
_UNLOCKS_RE = re.compile(r"^(?:unlock\b|open\b.*\b(?:door|doors|garage|gate|lock)\b)")
_CLOCK = (
    r"(?:(?:half|quarter|\d{1,2}) (?:past|to) )?\d{1,2}(?::\d{2}| \d{2})?(?: ?o'?clock)?(?: ?[ap]\.? ?m\b\.?)?"
    r"|\d{3,4}(?: ?[ap]\.? ?m\b\.?)?|noon|midnight"
)
_PART = r"(?: (?:tonight|this evening|in the (?:morning|evening|afternoon)|at night))?"
_AT_RE = re.compile(rf"^(?P<cmd>.+?)(?P<part> tonight)? (?:at|around|by) (?P<at>(?:{_CLOCK}){_PART})$")
_AT_FIRST_RE = re.compile(rf"^(?:at|around) (?P<at>(?:{_CLOCK}){_PART}) (?P<cmd>{_VERB}\b.+)$")
_SUN_RE = re.compile(r"^(?P<cmd>.+?) (?:at|after) (?P<sun>sunset|sundown|dusk|sunrise|dawn)$")
_SUN_FIRST_RE = re.compile(rf"^(?:at|after) (?P<sun>sunset|sundown|dusk|sunrise|dawn) (?P<cmd>{_VERB}\b.+)$")
_IN_RE = re.compile(r"^(?P<cmd>.+) (?:in|after) (?P<dur>.+?)(?: from now| time)?$|^(?P<cmd2>.+?) (?P<dur2>\S+ \S+) from now$")
_IN_FIRST_RE = re.compile(rf"^(?:in|after) (?P<dur>.+?) (?P<cmd>{_VERB}\b.+)$")
_FOR_RE = re.compile(r"^(?P<cmd>.+) for (?P<dur>.+)$")
_SLEEP_RE = re.compile(
    r"^(?:(?:set|start|put on|make|turn on) )?(?:a |the |my )?(?:(?P<before>.+?) )?sleep timer(?: (?:(?:for|to|of|in) )?(?P<after>.+))?$"
)
# A time or a condition this module cannot act on. Doing the command now would be the one wrong answer.
_WHEN_LEFT_RE = re.compile(
    r"\b(?:when|whenever|once|until|unless|if|every|each|after|before|tomorrow|tonight|later|sunset|sunrise|"
    r"(?:in|for) (?:an?|\d+|half|a few|a couple)\b.{0,20}\b(?:minutes?|mins?|hours?|hrs?|seconds?|secs?|days?|while|bit)|in \d+$)\b"
)
_OPPOSITE = {"on": "off", "off": "on"}


def has_a_when(cleaned: str) -> bool:
    """True when the sentence asks for something at another time or on a condition."""
    return bool(_WHEN_LEFT_RE.search(words_to_digits(cleaned)))


def is_music(command: str) -> bool:
    return bool(_MUSIC_COMMAND_RE.match(command))


def _seconds(text: str) -> int:
    """The whole of `text` as a length of time, else 0."""
    seconds, rest = scan_duration(re.sub(r"^(?:about|around) ", "", text))
    return 0 if rest.strip() else seconds


def _command(text: str) -> str | None:
    cmd = _POLITE_RE.sub("", text).strip()
    return cmd if _COMMAND_RE.match(cmd) and not _OTHER_THINGS_RE.search(cmd) else None


def _undo(cmd: str) -> str | None:
    m = re.match(r"^(turn|switch) (on|off) (.+)$", cmd) or re.match(r"^(turn|switch) (.+) (on|off)$", cmd)
    if m is None:
        return "resume the music" if is_music(cmd) and cmd.startswith("pause") else None
    a, b = m.group(2), m.group(3)
    return f"{m.group(1)} {_OPPOSITE[a]} {b}" if a in _OPPOSITE else f"{m.group(1)} {_OPPOSITE[b]} {a}"


def parse_later(cleaned: str, today: date | None = None) -> dict[str, Any] | None:
    """Arguments for the `later` tool (or `routines`, under "repeat_days"); None when no command and time are both clear."""
    from server.router import _parse_alarm_time

    s = _POLITE_RE.sub("", words_to_digits(cleaned)).strip()
    if m := _SLEEP_RE.match(s):
        seconds = _seconds(m.group("after") or m.group("before") or "")
        return {"action": "add", "command": "stop the music", "in_seconds": seconds} if seconds else None
    if _OTHER_THINGS_RE.search(s):
        return None

    for m in (_IN_FIRST_RE.match(s), _IN_RE.match(s)):
        if m is None:
            continue
        groups = m.groupdict()
        cmd, seconds = _command(groups.get("cmd") or groups.get("cmd2") or ""), _seconds(groups.get("dur") or groups.get("dur2") or "")
        if cmd and seconds:
            return {"action": "add", "command": cmd, "in_seconds": seconds}
    if (m := _FOR_RE.match(s)) and (seconds := _seconds(m.group("dur"))):
        cmd = _command(m.group("cmd"))
        back = _undo(cmd) if cmd else None
        if cmd and back:
            return {"action": "add", "command": back, "in_seconds": seconds, "first": cmd}
    if (m := _SUN_RE.match(s) or _SUN_FIRST_RE.match(s)) and (cmd := _command(m.group("cmd"))):
        return {"action": "add", "command": cmd, "sun": "sunrise" if m.group("sun") in {"sunrise", "dawn"} else "sunset"}

    bare, days, on = split_days(re.sub(r"\bevery night\b", "every day", s), today)
    m = _AT_RE.match(bare) or _AT_FIRST_RE.match(bare)
    if m is None:
        return None
    spoken = m.group("at") + (m.groupdict().get("part") or (" tonight" if "every night" in s else ""))
    cmd, parsed = _command(m.group("cmd")), _parse_alarm_time(spoken)
    if cmd is None or parsed is None:
        return None
    out: dict[str, Any] = {"action": "add", "command": cmd, "time": f"{parsed[0]:02d}:{parsed[1]:02d}"}
    if days is not None:
        return {**out, "repeat_days": days}
    return {**out, "date": on.isoformat()} if on else out


def spoken_when(when: datetime, now: datetime) -> str:
    clock = f"{when.hour % 12 or 12}:{when.minute:02d} {'AM' if when.hour < 12 else 'PM'}".replace(":00", "")
    away = (when.date() - now.date()).days
    return f"at {clock}" if away == 0 else f"tomorrow at {clock}" if away == 1 else f"on {when:%A} at {clock}"


class LaterService:
    """Process-wide handle the `later` tool uses (same pattern as ROUTINES)."""

    def __init__(self) -> None:
        self.manager: TimerManager | None = None

    def attach(self, manager: TimerManager) -> None:
        self.manager = manager

    def waiting(self) -> list[dict[str, Any]]:
        return self.manager.list_active() if self.manager is not None else []


LATER = LaterService()

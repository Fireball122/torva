"""Spoken numbers and durations as Whisper writes them: "twenty five", "two and a half minutes", "a quarter of an hour"."""

from __future__ import annotations

import re

_ONES = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
_NUM_WORD_RE = re.compile(
    rf"\b(?:({'|'.join(_TENS)})(?:[\s-]+(one|two|three|four|five|six|seven|eight|nine))?|({'|'.join(_ONES)}))\b"
)
_HUNDRED_RE = re.compile(r"\b(\d+)\s+hundred(?:\s+(?:and\s+)?(\d+))?\b")

_UNIT = r"(hours?|hrs?|minutes?|mins?|seconds?|secs?|days?|weeks?)"
_UNIT_SECONDS = {"h": 3600, "m": 60, "s": 1, "d": 86400, "w": 604800}
_NUM = r"(?:\d+(?:\.\d+)?|an?)"

_AND_HALF_RE = re.compile(rf"\b({_NUM})\s*{_UNIT}\s+and\s+(?:a\s+)?half\b|\b({_NUM})\s+and\s+(?:a\s+)?half\s+{_UNIT}\b")
_QUARTERS_RE = re.compile(r"\b(?:(\d+|a|an)\s+)?quarters?\s+(?:of\s+)?(?:an?\s+)?(hour|minute)\b")
_HALF_RE = re.compile(r"\bhalf\s+(?:an?\s+)?(hour|minute|day)\b")
_PLAIN_RE = re.compile(rf"\b(?:(\d+(?:\.\d+)?)\s*|(an?)\s+){_UNIT}\b")


def words_to_digits(text: str) -> str:
    """Replace spelled-out numbers with digits: "forty-five" -> "45", "seven thirty" -> "7 30"."""

    def sub(m: re.Match[str]) -> str:
        if m.group(1):
            return str(_TENS[m.group(1)] + (_ONES[m.group(2)] if m.group(2) else 0))
        return str(_ONES[m.group(3)])

    out = _NUM_WORD_RE.sub(sub, text)
    return _HUNDRED_RE.sub(lambda m: str(int(m.group(1)) * 100 + int(m.group(2) or 0)), out)


def _count(token: str | None) -> float:
    if token is None or token in {"a", "an"}:
        return 1.0
    return float(token)


def scan_duration(text: str) -> tuple[int, str]:
    """(seconds, text with every duration phrase removed). Seconds is 0 when no duration is spoken."""
    s = words_to_digits(text.lower())
    total = 0.0
    hours_seen = minutes_seen = False

    def add(amount: float, unit: str) -> str:
        nonlocal total, hours_seen, minutes_seen
        total += amount * _UNIT_SECONDS[unit[0]]
        hours_seen = hours_seen or unit[0] == "h"
        minutes_seen = minutes_seen or unit[0] == "m"
        return " "

    def and_half(m: re.Match[str]) -> str:
        if m.group(1) is not None:
            return add(_count(m.group(1)) + 0.5, m.group(2))
        return add(_count(m.group(3)) + 0.5, m.group(4))

    s = _AND_HALF_RE.sub(and_half, s)
    s = _QUARTERS_RE.sub(lambda m: add(_count(m.group(1)) * 0.25, m.group(2)), s)
    s = _HALF_RE.sub(lambda m: add(0.5, m.group(1)), s)
    s = _PLAIN_RE.sub(lambda m: add(_count(m.group(1) or m.group(2)), m.group(3)), s)
    if hours_seen and not minutes_seen:
        # "one hour thirty": a bare trailing number after hours is minutes.
        tail = re.search(r"\b(\d{1,2})\s*$", s)
        if tail and int(tail.group(1)) < 60:
            total += int(tail.group(1)) * 60
            s = s[: tail.start()]
    return int(round(total)), " ".join(s.split())


def parse_duration_seconds(text: str) -> int:
    return scan_duration(text)[0]

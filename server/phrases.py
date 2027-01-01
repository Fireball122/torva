"""Common requests, word for word, used to repair a transcript that is one slip away from one of them.

Speech recognition stays in charge. A transcript is only rewritten when it holds a word that no request uses and, as a
whole, sounds almost exactly like one known request and clearly less like every other.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from functools import lru_cache

from server.vocab import _COMMON, _sim, phonetic_key

COMMANDS = (
    "go to my home page", "go to the home page", "go home", "go back", "show me the weather", "what's the weather",
    "what's the weather today", "what's the weather tomorrow", "what time is it", "what's the date today",
    "set an alarm", "set a timer", "set a reminder", "stop the alarm", "cancel the alarm", "turn off the alarm",
    "snooze the alarm", "cancel my alarm", "cancel the timer", "stop the timer", "how much time is left",
    "play some music", "play the music", "pause the music", "stop the music", "resume the music", "turn off the music",
    "pause the movie", "stop the movie", "resume the movie", "pause the song", "skip this song", "play the next song",
    "play the last song", "show me the lyrics", "turn the volume up", "turn the volume down", "turn up the volume",
    "turn down the volume", "turn the lights on", "turn the lights off", "turn on the lights", "turn off the lights",
    "turn off the screen", "turn on night mode", "turn off night mode", "show me the news", "what's on my calendar",
    "what's on my grocery list", "show me my grocery list", "show me the slideshow", "be quiet", "never mind",
)
_LEAD = re.compile(r"^(?:(?:ok|okay|hey|please|can you|could you|would you|will you)\b[\s,]*)+", re.IGNORECASE)
_WORD = re.compile(r"[a-z0-9']+")
_KNOWN = frozenset(w for c in COMMANDS for w in _WORD.findall(c))
MIN_SCORE = 0.88
MIN_LEAD = 0.06  # over the runner-up: "pause the music" and "play the music" must not be a coin toss
MIN_KEY = 6
_VIDEO_TITLE = re.compile(r"^(?P<artist>.{2,60}?) [-\u2013] (?P<song>[^(\[|]{2,80})")
# Low, because the song next to it already says whose it is; a cover by somebody else must keep its own singer though, so
# the name has to start with the same sound too ("yesterday by Ray Charles" scores 0.62 against The Beatles).
ARTIST_MIN_SCORE = 0.6
_NOT_A_SINGER = {"my", "our", "your", "youtube", "spotify", "jellyfin"}


@lru_cache(maxsize=1)
def _keys() -> tuple[tuple[str, str], ...]:
    return tuple((c, phonetic_key(c)) for c in COMMANDS)


def nearest_command(text: str) -> tuple[str, float] | None:
    """(`text` with its garbled request put right, how close it was), or None to leave it alone."""
    lead = _LEAD.match(text)
    start = lead.end() if lead else 0
    said = text[start:].strip(" .,!?")
    words = _WORD.findall(said.lower())
    if not 2 <= len(words) <= 8 or all(w in _KNOWN or w in _COMMON or w.isdigit() for w in words):
        return None
    key = phonetic_key(said)
    if len(key) < MIN_KEY:
        return None
    ranked = sorted(((_sim(key, k, MIN_SCORE - MIN_LEAD), c) for c, k in _keys()), reverse=True)
    (best, command), (second, _other) = ranked[:2]
    if best < MIN_SCORE or best - second < MIN_LEAD:
        return None
    fixed = text[:start] + command
    return fixed[:1].upper() + fixed[1:] + ("?" if text.rstrip().endswith("?") else "."), best


@lru_cache(maxsize=4)
def _songs(tracks: tuple[str, ...]) -> dict[str, tuple[str, ...]]:
    """Song title -> who sings it, from library names like "Laufey - From The Start (Official Audio)"."""
    out: dict[str, dict[str, None]] = {}
    for track in tracks:
        match = _VIDEO_TITLE.match(track)
        if match:
            song = " ".join(_WORD.findall(match["song"].lower()))
            if len(song) >= 6:
                out.setdefault(song, {}).setdefault(match["artist"].strip(), None)
    return {song: tuple(artists) for song, artists in out.items()}


def right_artist(text: str, tracks: Iterable[str]) -> tuple[str, str, str, float] | None:
    """Fix a garbled singer after a song the library has: "From the Start by Loughy" -> "... by Laufey".

    Returns (new text, what was heard, the artist, how close it was), or None.
    """
    low = text.lower()
    if " by " not in low and " from " not in low:
        return None
    said = f" {' '.join(_WORD.findall(low))} "
    for song, artists in _songs(tuple(tracks)).items():
        if f" {song} " not in said:
            continue
        words = r"[\s,'\u2019-]+".join(map(re.escape, song.split()))
        match = re.search(rf"\b{words}[\s,]+(?:by|from) (?P<who>[^,.?!]+?)(?= (?:and|at|on|for|then|please|in)\b|[,.?!]|$)", low)
        if match is None or len(match["who"].split()) > 4 or match["who"].split()[0] in _NOT_A_SINGER:
            continue
        if any(re.search(r"&|\band\b", a, re.IGNORECASE) for a in artists):
            return None  # where such a name ends is anybody's guess
        key = phonetic_key(match["who"])
        score, artist = max((_sim(key, phonetic_key(a)), a) for a in artists)
        if score < ARTIST_MIN_SCORE or artist.lower() == match["who"] or key[:1] != phonetic_key(artist)[:1]:
            return None
        return text[: match.start("who")] + artist + text[match.end("who") :], text[match.start("who") : match.end("who")], artist, score
    return None

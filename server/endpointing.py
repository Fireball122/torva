"""Adaptive end-of-speech hints: did the user stop mid-clause?

A fixed silence hangover cuts people off when they pause to think ("turn on the ... kitchen light").
After the base hangover the clip is transcribed; if the text trails off on a word that cannot end a
command, the capture waits a little longer for the rest and merges the audio.
"""
from __future__ import annotations

import re

# Words a finished command essentially never ends on. "on"/"off"/"up"/"down" are deliberately absent:
# "turn the lights on" is complete.
_CONTINUATION = frozenset(
    {
        "and", "or", "but", "so", "then", "to", "of", "for", "with", "the", "a", "an", "my", "your",
        "in", "at", "that", "um", "uh", "er", "erm", "like", "because", "if", "when", "from", "about",
        "into", "by", "as", "than", "is", "are", "its", "it's", "some", "any", "this", "these", "those",
    }
)
# A lone verb that needs an object. "stop" / "pause" / "resume" are complete commands and are excluded.
_NEEDS_OBJECT = frozenset(
    {"play", "set", "turn", "open", "show", "remind", "call", "add", "search", "find", "tell", "put", "switch",
     "what", "who", "how", "where", "why", "whats", "what's", "take", "go"}
)
_TRAILING_PUNCT = re.compile(r"[\s.!?\"')\]]+$")
_WORD = re.compile(r"[a-z0-9']+")


def looks_unfinished(text: str) -> bool:
    """True when `text` plausibly stops mid-clause, so more speech is likely coming."""
    s = (text or "").strip().lower()
    if not s:
        return False
    if s.endswith(("...", "\u2026", ",", ":", "-", "\u2014", ";")):
        return True
    # Whisper adds a full stop even to cut-off audio ("Turn on the."), so judge by the last word.
    words = _WORD.findall(_TRAILING_PUNCT.sub("", s))
    if not words:
        return False
    if words[-1] in _CONTINUATION:
        return True
    return len(words) == 1 and words[0] in _NEEDS_OBJECT

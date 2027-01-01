"""What the microphone hears while Torva is talking, or just after: a wish for quiet, or Torva's own voice."""
from __future__ import annotations

import re
from difflib import SequenceMatcher

_HUSH = re.compile(
    r"(?:(?:ok|okay|hey|please|just|torva) )*"
    r"(?:stop(?: it| that| talking| speaking)?|shut up|be quiet|quiet|hush|enough|that's enough|never ?mind|cancel)"
    r"(?: please| now| torva)*"
)
_WORD = re.compile(r"[a-z0-9']+")
OWN_WORDS_MIN = 5  # fewer words in common can be chance, or somebody answering with the words of the question
OWN_WORDS_SHARE = 0.7
_MIXED_SHARE = 0.6


def _words(text: str) -> list[str]:
    return _WORD.findall((text or "").lower().replace("\u2019", "'"))


def wants_quiet(heard: str, spoken: str) -> bool:
    """Did somebody tell Torva to stop while it was saying `spoken`?

    The microphone also picks up the reply itself, so its words may surround a "stop"; a reply that says "stop" on its
    own account proves nothing.
    """
    words, own = _words(heard), _words(spoken)
    if not words:
        return False
    if _HUSH.fullmatch(" ".join(words)):
        said = {"stop", "quiet", "enough", "cancel", "shut", "hush", "mind", "nevermind"} & set(words)
        return not said & set(own)
    if "stop" in own or "stop" not in (words[0], words[-1]):
        return False
    rest = words[1:] if words[0] == "stop" else words[:-1]
    return len(rest) >= 2 and sum(w in own for w in rest) >= _MIXED_SHARE * len(rest)


def is_own_name(heard: str, spoken: str, name: str) -> bool:
    """Did the microphone catch Torva saying its own name? The word before or after it is then the one Torva said there."""
    def beside(text: str) -> set[tuple[str, str]]:
        words = _words(text)
        at = [i for i, w in enumerate(words) if w == name.lower()]
        return {("before", words[i - 1]) for i in at if i} | {("after", words[i + 1]) for i in at if i + 1 < len(words)}

    return bool(beside(heard) & beside(spoken))


def is_own_voice(heard: str, spoken: str) -> bool:
    """Is this transcript mostly Torva's last sentence, picked up by its own microphone?"""
    sentences = [s for s in (_words(p) for p in re.split(r"(?<=[.!?])\s+", spoken or "")) if s]
    words = _words(heard)
    if not sentences or len(words) < OWN_WORDS_MIN:
        return False
    last = sentences[-1]
    same = sum(b.size for b in SequenceMatcher(None, last, words, autojunk=False).get_matching_blocks())
    return same >= OWN_WORDS_MIN and same >= OWN_WORDS_SHARE * max(len(last), len(words))

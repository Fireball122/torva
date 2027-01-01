"""Second-stage wake-word check: does a Whisper transcript of the wake clip contain the phrase?

The acoustic model is cheap but over-permissive on real speech. Whisper is already loaded, so
the clip it flagged is transcribed and fuzzy-matched against the phrase. Whisper rarely writes
an unusual name the same way twice ("Torva", "Torba", "Torla"), so a word matches when it
shares a long enough prefix with the phrase or is close in edit similarity.
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher

from server.vocab import _COMMON, phonetic_key

_WORD = re.compile(r"[a-z0-9']+")
_FILLER = {"hey", "hi", "ok", "okay", "yo", "oh", "uh", "um", "hello"}
# Whisper writes "hey" as "he" or "hay" often enough that they are not part of the name either.
_LEAD_FILLER = _FILLER | {"he", "hay", "a"}
# Only the opening words can be the wake phrase; a match deep in a sentence is just speech.
_LEADING_WORDS = 3


def _words(text: str) -> list[str]:
    return _WORD.findall((text or "").lower())


def is_near_miss(transcript: str, phrase: str, *, floor: float = 0.4) -> bool:
    """True when a rejected transcript still sounds a bit like the phrase ("Tour go" for "Torva").

    Such clips may be a real wake that Whisper garbled, so they must not be filed as training negatives.
    """
    heard = _words(transcript)
    target = _words(phrase)
    if not heard or not target:
        return False
    token = max(target, key=len)
    # A garbled rendering keeps the initial sound ("Tour" for "Torva"); "your" for "torva" is just other speech.
    return any(
        w[0] == token[0] and SequenceMatcher(None, w, token).ratio() >= floor
        for w in heard[:_LEADING_WORDS]
        if len(w) >= 3
    )


def _fold(word: str) -> str:
    """Collapse spellings that sound alike, so "Dorva", "Torba" and "Thorva" all meet "Torva"."""
    w = word
    for a, b in (("ph", "f"), ("th", "t"), ("qu", "kw"), ("au", "o"), ("aw", "o"), ("ou", "o"), ("ck", "k")):
        w = w.replace(a, b)
    w = w.translate(str.maketrans({"d": "t", "b": "v", "w": "v", "c": "k", "h": "", "'": ""}))
    return re.sub(r"(.)\1+", r"\1", w)


_NAME_THEN = re.compile(r"\s*(?:(?:hey|hi|ok|okay)[\s,]+)?(?P<name>[A-Za-z']+)(?P<stop>\s*[,.!?]+)?\s*", re.IGNORECASE)


def without_name(text: str, phrase: str) -> tuple[str, bool]:
    """`text` without a misheard wake name in front ("Orva, play some music"), and whether there was one.

    What gets misheard is the start ("Corba", "Farba", "Morva"): the word must still end the way the name does, with the
    same consonants, so that "Tomorrow", "Torah" and "Nova" stay.
    """
    match = _NAME_THEN.match(text or "")
    target = _words(phrase)
    if match is None or not target:
        return text, False
    word, token = match["name"].lower(), max(target, key=len)
    if len(word) < 4 or word in _COMMON:
        return text, False
    heard, name = (re.sub(r"^[^aeiou]+", "", _fold(w)) for w in (word, token))
    consonants, wanted = (re.sub(r"[aeiou]", "", w) for w in (heard, name))
    if consonants != wanted or heard[-1:] != name[-1:] or abs(len(heard) - len(name)) > 1:
        return text, False
    return text[match.end() :].strip(), True


def _skeleton(word_or_words: str) -> str:
    """Consonant skeleton of how a word sounds. "Torva", "Corvele", "drove" and "tour of" all give t-r-f."""
    key = phonetic_key(word_or_words)
    s = "".join(c for c in key if c not in "aiowyh")
    # A velar for an alveolar start is the commonest slip ("Corbett"); p and f are one place of articulation.
    return ("t" + s[1:] if s[:1] == "k" else s).replace("p", "f")


def _first_vowel(word_or_words: str) -> str:
    return next((c for c in phonetic_key(word_or_words) if c in "aio"), "")


def sounds_like(spoken: list[str], token: str) -> bool:
    """Phonetic match of the first spoken word(s) against the phrase token.

    Whisper splits and mangles an unfamiliar name ("He tour of him", "He drove him", "Corbett"), so words
    are glued together and compared by consonant skeleton. Only the opening words count; a skeleton equal
    to the token's (or the token's plus one trailing consonant when the first vowel is the token's) is a match.
    """
    while spoken and spoken[0] in _LEAD_FILLER:
        spoken = spoken[1:]
    want = _skeleton(token)
    if len(want) < 3 or not spoken:
        return False
    want_vowel = _first_vowel(token)
    for start in range(min(2, len(spoken))):
        if start and len(spoken[0]) > 3:
            break  # only a scrap of a word may come first: "Southern Drove" is not "Torva"
        for width in (1, 2, 3):
            words = spoken[start : start + width]
            if len(words) < width:
                break
            glued = "".join(words)
            if len(glued) < 3 or len(glued) > len(token) + 6:
                continue
            got = _skeleton(glued)
            vowel = _first_vowel(glued)
            if got == want and (vowel == want_vowel or "v" in glued):
                return True
            # "Corvele", "Torvin": one extra final consonant after a vowel ("trouble" has none, so it fails).
            key = phonetic_key(glued)
            if len(got) == len(want) + 1 and got.startswith(want) and vowel == want_vowel and key[-2:-1] in ("a", "i", "o"):
                return True
    return False


def phrase_matches(transcript: str, phrase: str, *, min_ratio: float = 0.7) -> bool:
    """True when one of the first few words of `transcript` is a plausible rendering of `phrase`."""
    target = _words(phrase)
    heard = _words(transcript)
    if not target or not heard:
        return False
    # Compare against the longest phrase token ("torva" in "hey torva").
    token = max(target, key=len)
    if sounds_like(heard[: _LEADING_WORDS + 2], token):
        return True
    folded_token = _fold(token)
    min_prefix = max(3, (len(token) * 3 + 4) // 5)  # 60% of the token, at least 3 chars
    spoken = [w for w in heard[: _LEADING_WORDS + 1] if w not in _FILLER][:_LEADING_WORDS]
    # "Thor va" is one word to the ear; try neighbouring pairs glued together as well.
    candidates = spoken + [a + b for a, b in zip(spoken, spoken[1:])]
    for word in candidates:
        if len(word) < 3:
            continue
        prefix = 0
        for a, b in zip(word, token):
            if a != b:
                break
            prefix += 1
        if prefix >= min_prefix and len(word) <= len(token) + 4:
            return True
        if SequenceMatcher(None, word, token).ratio() >= min_ratio:
            return True
        if SequenceMatcher(None, _fold(word), folded_token).ratio() >= max(min_ratio, 0.8):
            return True
    return False


# The three rules below let a wake through although Whisper did not hear the name. They are
# mostly false alarms, so a wake they accept is only tentative: Torva listens without a sound and answers only if the words are a request (server/addressed.py).
TENTATIVE_REASONS = frozenset({"strong acoustic match", "short garble", "repeat attempt"})

# Whisper mangles an unusual name
# often enough to reject real wakes.
STRONG_SCORE = 0.95
# A second strong try soon after a rejected one is the user repeating themselves, not a coincidence.
RETRY_SCORE = 0.85
# One to three words of mush ("Four hours.", "More clockwise.", "All right.") at a high score can be a real "Torva"
# that Whisper garbled, and just as easily the end of somebody's sentence.
SHORT_GARBLE_SCORE = 0.91
_SHORT_GARBLE_WORDS = 3
RETRY_WINDOW_S = 25.0
# More than this many words with no hint of the phrase is a sentence of ordinary speech, however high it scored.
_OTHER_SPEECH_WORDS = 5


def decide_wake(
    transcript: str,
    phrase: str,
    score: float,
    *,
    seconds_since_reject: float | None = None,
    lenient: bool = True,
) -> tuple[bool, str]:
    """(accepted, reason) for a clip the acoustic model flagged and Whisper transcribed.

    Without `lenient` only a clip in which the phrase was heard passes (audio.wakeword.verify.lenient).
    """
    if phrase_matches(transcript, phrase):
        return True, "phrase heard"
    words = _words(transcript)
    clearly_other_speech = len(words) >= _OTHER_SPEECH_WORDS and not is_near_miss(transcript, phrase)
    if clearly_other_speech:
        return False, "other speech"
    if not lenient:
        return False, "phrase not heard"
    if score >= STRONG_SCORE:
        return True, "strong acoustic match"
    if words and len(words) <= _SHORT_GARBLE_WORDS and score >= SHORT_GARBLE_SCORE:
        return True, "short garble"
    if seconds_since_reject is not None and seconds_since_reject <= RETRY_WINDOW_S and score >= RETRY_SCORE:
        return True, "repeat attempt"
    return False, "phrase not heard"

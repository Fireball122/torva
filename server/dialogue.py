"""Short-term dialogue state: follow-up carry-over (item 29) and clarifying questions (item 28).

Everything here is per display (the device a turn came from), in memory and bounded:

* Carry-over remembers the last subject the user acted on for ~2 minutes (a light or switch, music, the volume, a
  timer) and, before the fast router runs, rewrites a short follow-up ("turn it up", "make it dimmer", "and in the
  kitchen?", "do that again", "undo that") into the explicit sentence the router already understands. A sentence that
  does not clearly refer to the remembered subject is returned untouched, and a subject that is a lock, garage, door,
  the main PC or a heat source is never remembered, so carry-over alone can never create a safety-gated action.
* A clarifying question is held when a tool result carries `needs_clarification`. The next utterance from the same
  display, within 30 s, is read as the answer ("the first one", "both", a name, "cancel") and applied to the held
  request. Anything clearly unrelated drops the question and is handled as a normal turn.

Tool contract (the home tools produce it, this module consumes it):

    {"needs_clarification": True, "question": str, "options": [str, ...], "tool": str, "args": dict,
     "slot": str (optional)}

`args` is the original request. An option is applied by re-running `tool` with one argument replaced by the option.
The argument is `slot` when the result names it, otherwise the first of `entity_name` / `name` already present in
`args`, otherwise the tool's own name field (`query` for the `home` tool, `entity_name` for everything else).
"""

from __future__ import annotations

import logging
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable

from server import router as _router
from server.action_safety import assess_action, spoken_exactly
from server.spoken_numbers import words_to_digits
from server.ui_bus import CURRENT_DEVICE

logger = logging.getLogger("torva.dialogue")

MEMORY_TTL_S = 120.0
CLARIFY_TTL_S = 30.0
MAX_DEVICES = 64  # displays tracked at once; the least recently used are forgotten first
MAX_OPTIONS = 8
MAX_REASKS = 1  # a bare "yes" or an unusable answer is asked again once, then the question is dropped
MAX_ANSWER_WORDS = 8
FOLLOW_UP_MARK = " [FOLLOW_UP]"  # the marker `llm.extract_follow_up` already understands

# Sentences that wipe what we remember (and drop a held question). The router still sees them: "never mind"
# stops Torva talking and "cancel that" cancels a timer that was just set.
_CLEAR_PHRASES = frozenset(
    {
        "never mind", "nevermind", "cancel that", "cancel it", "forget it", "forget that", "scrap that", "disregard that",
        "ignore that",
    }
)

ROOMS = (
    "living room", "dining room", "family room", "master bedroom", "guest room", "kids room", "kids bedroom",
    "laundry room", "utility room", "play room", "playroom", "game room", "bonus room", "front room", "bathroom",
    "bedroom", "kitchen", "hallway", "hall", "office", "study", "den", "lounge", "basement", "attic", "nursery",
    "porch", "patio", "entryway", "landing", "loft", "cellar", "pantry", "garden", "deck", "mudroom", "closet",
)  # no "garage": a garage is door-adjacent, so it is never swapped in by carry-over
_ROOM_ALT = "|".join(re.escape(r) for r in sorted(ROOMS, key=len, reverse=True))
_ROOM_RE = re.compile(rf"\b(?P<room>{_ROOM_ALT})\b")

# Things carry-over must never act on by itself: doors and locks, the main PC, heat sources.
_RISKY_WORDS = frozenset(
    {
        "lock", "locks", "unlock", "door", "doors", "garage", "gate", "gates", "shutter", "shutters", "pc", "computer",
        "desktop", "alarm", "security", "script", "safe", "oven", "stove", "cooker", "hob", "burner", "heater",
        "iron", "fireplace", "kettle",
    }
)
_WORD_RE = re.compile(r"[a-z0-9']+")
_PRONOUNS = frozenset({"it", "them", "that", "this", "those", "these", "everything", "all", "one", "ones"})
_LIGHT_NOUN_RE = re.compile(
    r"(?:(?:ceiling|main|overhead|table|floor|desk|bedside|night|reading|wall|corner|string|strip) )?"
    r"(?:lights?|lamps?|bulbs?|fans?|leds?)"
)
_BRIGHT_NOUN_RE = re.compile(r".*\b(?:lights?|lamps?|bulbs?|leds?)$")
_EDGE_LINKS_RE = re.compile(r"^(?:(?:in|at|of|the|my) )+|(?: (?:in|at|of|the|my))+$")

_LEAD_RE = re.compile(r"^(?:(?:hey|hi|ok|okay|um+|uh+|er+|so|well|yo|please|torva) )+")
_TRAIL_RE = re.compile(r"(?: (?:please|thanks|thank you|torva))+$")


def _norm(text: str) -> str:
    """Lowercase, punctuation-free words with edge fillers dropped; "and" is kept ("and in the kitchen")."""
    s = str(text or "").lower().replace("\u2019", "'")
    s = " ".join(re.sub(r"[^a-z0-9'%# ]+", " ", s).split())
    s = _TRAIL_RE.sub("", _LEAD_RE.sub("", s)).strip()
    return s


def device_key(device: Any) -> str:
    """Display id as a dict key; an untagged tab (or the all-displays sentinel) shares the empty key."""
    return device if isinstance(device, str) else ""


def _protected(target: str) -> bool:
    """True when a device phrase is a lock, door, the main PC, a heat source, or otherwise safety-gated."""
    if set(_WORD_RE.findall(target.lower())) & _RISKY_WORDS:
        return True
    return assess_action("home", {"action": "control", "query": target, "command": "on"}, "") is not None


@dataclass
class Subject:
    """What the user last acted on."""

    kind: str  # light | music | volume | timer
    action: str = ""  # light: on off dim brighten set status; volume: up down set mute; music: pause resume ...
    target: str = ""  # light/switch: the device phrase ("kitchen lights"); timer: its label
    room: str = ""
    noun: str = ""  # the device word once the room is taken out ("lights"); empty when it cannot be re-roomed
    utterance: str = ""  # explicit sentence that repeats this action; empty = not repeatable
    undo: str = ""  # explicit sentence that reverses it; empty = not reversible
    at: float = 0.0


@dataclass
class Held:
    """A clarifying question waiting for its answer."""

    tool: str
    args: dict[str, Any]
    question: str
    options: list[str]
    slot: str = ""
    expires: float = 0.0
    attempts: int = 0


@dataclass
class Turn:
    """What the turn hook decided. `reply` set means the dialogue handled the turn; `text` is what to route otherwise."""

    text: str
    reply: str | None = None  # may end in [FOLLOW_UP]
    card: dict[str, Any] | None = None


# ----------------------------------------------------------------------------- reading what the user acted on
def _device_target(raw: str) -> str:
    """A usable device phrase from the words after turn on/off, or "" (pronoun, long, conditional, protected)."""
    t = re.sub(r"^(?:the|my|all the|all my)\s+", "", raw.strip())
    t = re.sub(r"\s+(?:for me|please|now|again)$", "", t).strip()
    words = t.split()
    if not t or len(words) > 5 or set(words) & _PRONOUNS:
        return ""
    if _router._NOT_HOME_RE.search(t) or _router._CONDITIONAL_RE.search(t):
        return ""
    return t


def _split_room(target: str) -> tuple[str, str]:
    """(room, noun) of a device phrase; noun is "" unless it is a plain light/lamp/fan word that a room can precede."""
    m = _ROOM_RE.search(target)
    if not m:
        base, room = target, ""
    else:
        room = m.group("room")
        base = _EDGE_LINKS_RE.sub("", " ".join((target[: m.start()] + " " + target[m.end() :]).split()))
    return room, base if _LIGHT_NOUN_RE.fullmatch(base) else ""


def _light_subject(action: str, target: str, now: float) -> Subject | None:
    t = _device_target(target)
    if not t or _protected(t):
        return None
    room, noun = _split_room(t)
    sub = Subject("light", action, target=t, room=room, noun=noun, at=now)
    if action in {"on", "off"}:
        sub.utterance = f"turn {action} the {t}"
        sub.undo = f"turn {'off' if action == 'on' else 'on'} the {t}"
    elif action in {"dim", "brighten"} and _BRIGHT_NOUN_RE.match(t):
        word = "dimmer" if action == "dim" else "brighter"
        sub.utterance = f"make the {t} {word}"
        sub.undo = f"make the {t} {'brighter' if action == 'dim' else 'dimmer'}"
    elif action in {"dim", "brighten"}:
        return None
    return sub


_ON_OFF_A = re.compile(r"^(?:turn|switch) (on|off) (?P<t>.+)$")
_ON_OFF_B = re.compile(r"^(?:turn|switch) (?P<t>.+?) (on|off)$")
_DIM_A = re.compile(r"^(dim|brighten) (?P<t>.+)$")
_DIM_B = re.compile(r"^(?:make|turn) (?P<t>.+?) (?:a (?:bit|little) )?(brighter|dimmer)$")
_SET_LIGHT = re.compile(r"^set (?P<t>.+?) (?:brightness )?to \d{1,3} ?(?:%|percent)?$")
_STATUS = re.compile(r"^(?:is|are) (?P<t>.+?) (?:turned |switched )?(on|off)$")


def read_subject(text: str, now: float) -> Subject | None:
    """The subject a sentence acts on, or None. Mirrors how the fast router reads the same sentence."""
    cleaned = _router._normalize(text)
    words = cleaned.split()
    if not words or len(words) > 12 or _router._CONDITIONAL_RE.search(cleaned):
        return None
    if _router._TIMER_TRIGGER_RE.search(cleaned):
        label = _router._extract_timer_label(cleaned)
        return Subject("timer", target="" if label == "Timer" else label, at=now)
    if len(words) <= 8:
        digits = words_to_digits(cleaned)
        if _router._VOL_MAX_RE.search(cleaned) or _router._VOL_MIN_RE.search(cleaned) or _router._VOL_SET_RE.search(digits):
            return Subject("volume", "set", utterance=cleaned, at=now)
        if _router._VOL_UP_RE.search(cleaned):
            return Subject("volume", "up", utterance="turn the volume up", undo="turn the volume down", at=now)
        if _router._VOL_DOWN_RE.search(cleaned):
            return Subject("volume", "down", utterance="turn the volume down", undo="turn the volume up", at=now)
        if _router._MUTE_RE.search(cleaned):
            return Subject("volume", "mute", at=now)
    if _router._MEDIA_PAUSE_RE.search(cleaned):
        return Subject("music", "pause", utterance="pause music", undo="resume music", at=now)
    if _router._MEDIA_RESUME_RE.search(cleaned):
        return Subject("music", "resume", utterance="resume music", undo="pause music", at=now)
    if _router._MEDIA_NEXT_RE.search(cleaned) or _router._MEDIA_PREV_RE.search(cleaned):
        return Subject("music", "skip", at=now)
    if _router._MEDIA_STOP_RE.search(cleaned):
        return Subject("music", "stop", at=now)
    m_play = _router._MUSIC_PLAY_RE.match(cleaned)
    if m_play and not _router._NOT_MUSIC_RE.match(m_play.group(2) or ""):
        return Subject("music", "play", at=now)
    m = _ON_OFF_A.match(cleaned)
    if m:
        return _light_subject(m.group(1), m.group("t"), now)
    m = _ON_OFF_B.match(cleaned)
    if m:
        return _light_subject(m.group(2), m.group("t"), now)
    m = _DIM_A.match(cleaned)
    if m:
        return _light_subject(m.group(1), m.group("t"), now)
    m = _DIM_B.match(cleaned)
    if m:
        return _light_subject("dim" if m.group(2) == "dimmer" else "brighten", m.group("t"), now)
    m = _SET_LIGHT.match(cleaned)
    if m and _BRIGHT_NOUN_RE.match(m.group("t")):
        return _light_subject("set", m.group("t"), now)
    m = _STATUS.match(cleaned)
    if m and _BRIGHT_NOUN_RE.match(m.group("t")):
        return _light_subject("status", m.group("t"), now)
    return None


def _is_risky_home_sentence(text: str) -> bool:
    """A home-control sentence aimed at something protected: the old subject must not survive it."""
    cleaned = _router._normalize(text)
    if not re.match(r"^(?:turn|switch|lock|unlock|open|close|set|shut|start|activate|disarm|arm)\b", cleaned):
        return False
    return bool(set(_WORD_RE.findall(cleaned)) & _RISKY_WORDS)


# ----------------------------------------------------------------------------- follow-up patterns
_MOD = r"(?:(?:a (?:bit|little|touch|lot)|a little bit|just a little|much|way|even|slightly) )?"
_VOL_UP_FU = re.compile(
    rf"^(?:(?:can|could) you )?(?:turn (?:it|that|this) up(?: a (?:bit|little|notch|touch))?|(?:make (?:it|that) )?{_MOD}louder"
    r"|up a (?:bit|little|notch))$"
)
_VOL_DOWN_FU = re.compile(
    rf"^(?:(?:can|could) you )?(?:turn (?:it|that|this) down(?: a (?:bit|little|notch|touch))?|(?:make (?:it|that) )?{_MOD}"
    r"(?:quieter|softer)|down a (?:bit|little|notch))$"
)
_ON_OFF_FU = re.compile(
    r"^(?:turn|switch) (?:(?:it|them|that|those|these) (on|off)|(on|off) (?:it|them|that|those|these))(?: again| now)?$"
)
_BRIGHT_FU = re.compile(
    rf"^(?:(?:make|turn) (?:it|them|that|those) )?{_MOD}(brighter|dimmer)$|^(dim|brighten) (?:it|them|that|those)$"
)
_LEAD_ROOM = (
    r"(?:(?:and|also|now|then) (?:(?:what|how) about )?|(?:what|how) about |same (?:for|in|with) |do the same (?:in|for|with) )"
)
_ROOM_FU = re.compile(
    rf"^{_LEAD_ROOM}(?:in |for |on |with )?(?:the |my )?(?P<room>{_ROOM_ALT})(?: too| as well| also)?$"
)
_CONJ_RE = re.compile(r"^(?:and|also|then) ")
_AGAIN_FU = re.compile(r"^(?:do (?:that|it|the same) again|do that one more time|same again)$")
_UNDO_FU = re.compile(r"^(?:undo (?:that|it)|put (?:it|that) back|reverse (?:that|it)|take that back)$")
_TIMER_ADD_FU = re.compile(
    r"^(?:add|give me|put on|extend (?:it|that) by) (?:another |an extra |a further )?"
    r"(?P<amt>[a-z0-9 -]{1,24}? (?:seconds?|minutes?|hours?))(?: more| extra| to it| on)?$"
)


def _volume_words(norm: str) -> str | None:
    if _VOL_UP_FU.match(norm):
        return "turn the volume up"
    if _VOL_DOWN_FU.match(norm):
        return "turn the volume down"
    return None


def follow_up_text(subj: Subject, norm: str) -> str | None:
    """Explicit sentence for a follow-up that clearly refers to `subj`, else None (leave the text alone)."""
    bare = _CONJ_RE.sub("", norm)  # the router drops a leading "and" too ("and turn it off")
    if subj.kind in {"music", "volume"}:
        return _volume_words(bare) or _again_or_undo(subj, bare)
    if subj.kind == "light":
        if subj.target and _protected(subj.target):
            return None
        m = _ON_OFF_FU.match(bare)
        if m:
            return f"turn {m.group(1) or m.group(2)} the {subj.target}"
        m = _BRIGHT_FU.match(bare)
        if m and _BRIGHT_NOUN_RE.match(subj.target):
            way = m.group(1) or ("dimmer" if m.group(2) == "dim" else "brighter")
            return f"make the {subj.target} {way}"
        m = _ROOM_FU.match(norm)  # keeps its own "and"
        if m:
            return _swap_room(subj, m.group("room"))
        return _again_or_undo(subj, bare)
    if subj.kind == "timer":
        m = _TIMER_ADD_FU.match(bare)
        if m:
            amount = re.sub(r"\b(?:more|extra)\s*", "", m.group("amt")).strip()
            label = subj.target.lower()
            return f"add {amount} to the {label + ' ' if label and len(label.split()) <= 2 else ''}timer"
    return None


def _again_or_undo(subj: Subject, norm: str) -> str | None:
    if _AGAIN_FU.match(norm):
        return subj.utterance or None
    if _UNDO_FU.match(norm):
        return subj.undo or None
    return None


def _swap_room(subj: Subject, room: str) -> str | None:
    """Repeat the previous light verb in another room; only for plain lights/lamps/fans that a room can precede."""
    if not subj.noun or room == "garage":
        return None
    if subj.action in {"on", "off"}:
        return f"turn {subj.action} the {room} {subj.noun}"
    if subj.action in {"dim", "brighten"} and _BRIGHT_NOUN_RE.match(subj.noun):
        return f"make the {room} {subj.noun} {'dimmer' if subj.action == 'dim' else 'brighter'}"
    if subj.action == "status":
        return f"are the {room} {subj.noun} on"
    return None


# ----------------------------------------------------------------------------- reading a clarifying answer
_CANCEL_ANSWER = re.compile(
    r"^(?:no|nope|nah|none|neither|never ?mind|cancel(?: (?:that|it))?|forget it|skip it|leave it|don'?t)(?: thanks| thank you)?$"
)
_ALL_ANSWER = re.compile(
    r"^(?:both|all|everything|all of (?:them|these|those)|them all|all of the above|both of (?:them|those)|every one"
    r"|all the (?:lights|ones|above))(?: please| of them)?$"
)
_BARE_YES = re.compile(r"^(?:yes|yeah|yep|yup|sure|ok|okay|please|um|uh|hmm|mm)(?: please)?$")
_ORDINALS = {
    "first": 0, "1st": 0, "one": 0, "1": 0, "second": 1, "2nd": 1, "two": 1, "2": 1, "third": 2, "3rd": 2, "three": 2,
    "3": 2, "fourth": 3, "4th": 3, "four": 3, "4": 3, "fifth": 4, "5th": 4, "five": 4, "5": 4, "last": -1,
}
_ORDINAL_ANSWER = re.compile(
    r"^(?:(?:the|number|option|#) ?)*(first|second|third|fourth|fifth|1st|2nd|3rd|4th|5th|one|two|three|four|five|[1-5]|last)"
    r"(?: one| option)?$"
)
_ANSWER_LEAD = re.compile(r"^(?:(?:yes|yeah|yep|um|uh|oh|ok|okay|i mean|i said|the one in|just|only|let's say) )+")
_ANSWER_FILLER = frozenset(
    "the a an one ones light lights lamp lamps bulb bulbs please um uh i mean want said in on of at that this it just only "
    "room with and or too also number option".split()
)


def _words_of(text: str) -> list[str]:
    return _WORD_RE.findall(text.lower())


def _content(words: list[str]) -> set[str]:
    return {w for w in words if w not in _ANSWER_FILLER} or set(words)


def _match_part(part: str, options: list[str]) -> list[int]:
    """Indexes of the options a short phrase names; only phrases made of the option's own words count."""
    words = _words_of(part)
    wanted = {w for w in words if w not in _ANSWER_FILLER}
    if not wanted:
        return []
    cands = [i for i, o in enumerate(options) if wanted <= _content(_words_of(o))]
    exact = [i for i in cands if wanted == _content(_words_of(options[i]))]
    return exact if len(exact) == 1 else cands


def read_answer(norm: str, options: list[str]) -> tuple[str, list[int]]:
    """Classify an utterance against held options: (kind, indexes).

    kind: "cancel" | "select" | "narrow" (several fit, ask again among them) | "again" (no usable answer yet,
    ask again) | "unrelated" (drop the question, handle the sentence normally).
    """
    if _CANCEL_ANSWER.match(norm):
        return "cancel", []
    if _BARE_YES.match(norm):
        return "again", []
    text = _ANSWER_LEAD.sub("", norm).strip()
    if not text or len(text.split()) > MAX_ANSWER_WORDS:
        return "unrelated", []
    if _ALL_ANSWER.match(text):
        return "select", list(range(len(options)))
    m = _ORDINAL_ANSWER.match(text)
    if m:
        idx = _ORDINALS[m.group(1)]
        idx = len(options) + idx if idx < 0 else idx
        return ("select", [idx]) if 0 <= idx < len(options) else ("again", [])
    parts = [p for p in re.split(r"\s+(?:and|plus)\s+", text) if p.strip()]
    if len(parts) > 1:
        picked = [_match_part(p, options) for p in parts]
        if all(len(p) == 1 for p in picked):
            return "select", sorted({p[0] for p in picked})
    cands = _match_part(text, options)
    if len(cands) == 1:
        return "select", cands
    if len(cands) > 1:
        return ("narrow", cands) if len(cands) < len(options) else ("again", [])
    return "unrelated", []


def option_args(tool: str, args: dict[str, Any], option: str, slot: str = "") -> dict[str, Any]:
    """The original request with its target replaced by the chosen option (see the module docstring)."""
    out = dict(args)
    key = slot or next((k for k in ("entity_name", "name") if k in out), "") or ("query" if tool == "home" else "entity_name")
    out[key] = option
    return out


def _command_word(args: dict[str, Any]) -> str:
    raw = str(args.get("command") or args.get("operation") or args.get("service") or "").lower()
    return {"on": "on", "turn_on": "on", "off": "off", "turn_off": "off"}.get(raw, "")


# ----------------------------------------------------------------------------- the manager
class Dialogue:
    """Per-display carry-over memory and held clarifying questions. `clock` is injectable for tests."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._memory: OrderedDict[str, Subject] = OrderedDict()
        self._held: OrderedDict[str, Held] = OrderedDict()

    # -- state
    def _prune(self, now: float) -> None:
        for key in [k for k, s in self._memory.items() if now - s.at > MEMORY_TTL_S]:
            del self._memory[key]
        for key in [k for k, h in self._held.items() if now >= h.expires]:
            del self._held[key]

    @staticmethod
    def _bounded(store: OrderedDict[str, Any], key: str, value: Any) -> None:
        store[key] = value
        store.move_to_end(key)
        while len(store) > MAX_DEVICES:
            store.popitem(last=False)

    def subject(self, device: Any) -> Subject | None:
        s = self._memory.get(device_key(device))
        return s if s is not None and self._clock() - s.at <= MEMORY_TTL_S else None

    def remember(self, device: Any, subject: Subject) -> None:
        self._bounded(self._memory, device_key(device), subject)

    def forget(self, device: Any) -> None:
        self._memory.pop(device_key(device), None)

    def held(self, device: Any) -> Held | None:
        h = self._held.get(device_key(device))
        return h if h is not None and self._clock() < h.expires else None

    def has_held(self, device: Any) -> bool:
        """True while a clarifying question is waiting for this display (the caller keeps the mic open)."""
        return self.held(device) is not None

    def hold(self, device: Any, held: Held) -> None:
        held.expires = self._clock() + CLARIFY_TTL_S
        self._bounded(self._held, device_key(device), held)

    def hold_from_result(self, device: Any, tool: str, args: dict[str, Any] | None, result: Any) -> Held | None:
        """Hold the question carried by a tool result, if it carries one with at least two options."""
        if not isinstance(result, dict) or not result.get("needs_clarification"):
            return None
        raw = result.get("options")
        options = [str(o).strip() for o in raw if str(o).strip()][:MAX_OPTIONS] if isinstance(raw, (list, tuple)) else []
        question = str(result.get("question") or result.get("summary") or "").strip()
        if len(options) < 2 or not question:
            return None
        original = result.get("args") if isinstance(result.get("args"), dict) else (args or {})
        held = Held(
            tool=str(result.get("tool") or tool),
            args=dict(original),
            question=question,
            options=options,
            slot=str(result.get("slot") or ""),
        )
        self.hold(device, held)
        return held

    def attach(self, registry: Any) -> None:
        """Wrap `registry.execute` once so every tool path (fast router, planner, answers) can hold a question."""
        if getattr(registry, "_dialogue_attached", False):
            return
        original = registry.execute

        async def observed(name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
            result = await original(name, args)
            held = self.hold_from_result(CURRENT_DEVICE.get(), name, args, result)
            if held is not None:
                result["summary"] = held.question  # what the fast router speaks and the planner reads
            return result

        registry.execute = observed
        registry._dialogue_attached = True

    # -- carry-over
    def rewrite(self, device: Any, text: str) -> str:
        """The explicit sentence for a follow-up that clearly refers to the remembered subject, else `text`."""
        subj = self.subject(device)
        norm = _norm(text)
        if subj is None or not norm:
            return text
        return follow_up_text(subj, norm) or text

    def observe(self, device: Any, text: str) -> None:
        """Remember what an (explicit) sentence acted on; a protected target makes the old subject unusable."""
        if _is_risky_home_sentence(text):
            self.forget(device)
            return
        subject = read_subject(text, self._clock())
        if subject is not None:
            self.remember(device, subject)

    # -- the turn hook
    async def before_turn(self, text: str, device: Any, registry: Any) -> Turn:
        key = device_key(device)
        self._prune(self._clock())
        norm = _norm(text)
        held = self._held.pop(key, None)
        if held is not None:
            turn = await self._answer(held, text, norm, key, registry)
            if turn is not None:
                return turn
            logger.debug("Dropped held clarification for %r: the user moved on", key)
        if norm in _CLEAR_PHRASES:
            self.forget(key)
            return Turn(text)
        text = self.rewrite(key, text)
        self.observe(key, text)
        return Turn(text)

    async def _answer(self, held: Held, text: str, norm: str, key: str, registry: Any) -> Turn | None:
        kind, picked = read_answer(norm, held.options)
        if kind == "unrelated":
            return None
        if kind == "cancel":
            self.forget(key)
            return Turn(text, reply="Okay, never mind.")
        if kind in {"again", "narrow"}:
            if kind == "narrow":
                held.options = [held.options[i] for i in picked]
                held.question = f"Which one: {', '.join(held.options[:-1])} or {held.options[-1]}?"
            else:
                held.attempts += 1
                if held.attempts > MAX_REASKS:
                    return Turn(text, reply="No problem, I'll leave it.")
            self.hold(key, held)
            return Turn(text, reply=held.question + FOLLOW_UP_MARK)
        return await self._apply(held, [held.options[i] for i in picked], text, key, registry)

    async def _apply(self, held: Held, chosen: list[str], answer: str, key: str, registry: Any) -> Turn:
        spoken: list[str] = []
        skipped: list[str] = []
        card: dict[str, Any] | None = None
        for option in chosen:
            args = option_args(held.tool, held.args, option, held.slot)
            # A lock, garage door or the main PC is only ever run when the answer itself named it.
            if assess_action(held.tool, args, answer) is not None or (
                _protected(option) and not spoken_exactly(option, answer)
            ):
                skipped.append(option)
                continue
            result = await registry.execute(held.tool, args)
            again = self.hold_from_result(key, held.tool, args, result)
            if again is not None:
                return Turn(answer, reply=again.question + FOLLOW_UP_MARK)
            text = str(result.get("summary") or "").strip()
            if text and text not in spoken:
                spoken.append(text)
            maybe_card = result.get("card") or result.get("telemetry")
            card = maybe_card if isinstance(maybe_card, dict) else card
            action = _command_word(args)
            if action:
                sub = _light_subject(action, _norm(option), self._clock())
                if sub is not None:
                    self.remember(key, sub)
        if skipped:
            spoken.append(f"I left out {', '.join(skipped)}: ask me for it by name.")
        return Turn(answer, reply=" ".join(spoken) or "Done.", card=card)


DIALOGUE = Dialogue()

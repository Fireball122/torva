"""Safety gate for planner (re-plan) tool calls that touch high-impact devices.

The fast path matches patterns the user clearly asked for. The planner, however, re-reads a request that already
went wrong, so it may "helpfully" pick a nearby device. For locks, garage doors, protected switches and similar,
a replanned call only runs when the user plainly named the device, or after they say yes to a spoken question.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any

from server.capabilities import is_affirmative
from server.config import load_runtime_config

# Domains where a wrong guess has real-world consequences.
DEFAULT_CONFIRM_DOMAINS = ("lock", "alarm_control_panel", "script")
# Entities that must be named outright (their object-id words all spoken) before the planner may switch them.
DEFAULT_PROTECTED_ENTITIES: tuple[str, ...] = ()  # .env PROTECTED_ENTITIES
# Spoken names that count as naming a protected entity outright. Empty by default: "turn off the main pc" asking
# first is deliberate (a loose match once toggled the desktop). Opt in per entity with `safety.aliases` in config.yaml.
DEFAULT_ALIASES: dict[str, tuple[str, ...]] = {}
# A cover is only high-impact when it is a door-like thing (blinds and shades are fine).
_DOOR_WORDS = {"garage", "gate", "door", "doors", "shutter"}
_GENERIC_WORDS = {"the", "a", "an", "my", "please", "turn", "switch", "on", "off", "to", "of"}
_WORD_RE = re.compile(r"[a-z0-9]+")
# Talking about how commands should behave ("I say cancel the alarm when it rings") quotes commands
# without giving them.
ABOUT_COMMANDS_RE = re.compile(
    r"\b(?:let me (?:also )?(?:be able to )?say|(?:when|whenever|if) i (?:say|tell you)|all (?:that|it) does is"
    r"|i(?:'d like| would like| have| need| want| should) (?:to )?(?:be able to )?(?:just )?say)\b",
    re.IGNORECASE,
)
# What the user has to have said for a song to be fetched from YouTube. A few words heard from across the room
# once downloaded a Beatles song nobody wanted.
_WANTS_MUSIC_RE = re.compile(
    r"\b(?:play\w*|songs?|music|tracks?|albums?|download\w*|get|grab|add|find|fetch|put|save|queue|youtube|jellyfin|alarm|wake|listen|hear|by|rip|throw on|pull up|blast|want|more|one)\b",
    re.IGNORECASE,
)
# A model that hears "restart the song" or "open it" must not take the whole display away on its own idea.
# "the kitchen screen" is another one: the words before the noun have to be plain ones.
_THIS_DEVICE = (
    r"\b(?:(?:the|this|your|re ?start|re ?boot|unlock)\s+(?:(?:amazon|torva|whole|entire)\s+)*"
    r"(?:echo|device|tablet|screen|display)|yourself|torva)\b"
)
_DEVICE_ASKED = {
    "restart_device": (
        re.compile(rf"\b(?:re ?start|re ?boot|power cycle)\w*\b.*{_THIS_DEVICE}", re.IGNORECASE), "restart the whole device",
    ),
    "unlock": (
        re.compile(rf"\b(?:kiosk|settings)\b|\bunlock\b.*{_THIS_DEVICE}", re.IGNORECASE), "open the Android settings",
    ),
}
PENDING_TTL_SECONDS = 45.0


def _words(text: Any) -> list[str]:
    return _WORD_RE.findall(str(text or "").lower())


def _safety_cfg(cfg: dict[str, Any] | None) -> dict[str, Any]:
    cfg = cfg if cfg is not None else load_runtime_config()
    section = cfg.get("safety") if isinstance(cfg, dict) else None
    return section if isinstance(section, dict) else {}


@dataclass
class Assessment:
    reason: str
    question: str
    tool: str
    args: dict[str, Any]
    target: str


@dataclass
class PendingAction:
    tool: str
    args: dict[str, Any]
    question: str
    expires: float = field(default_factory=lambda: time.time() + PENDING_TTL_SECONDS)
    device: str | None = None  # the display that was asked; only it can answer

    def live(self) -> bool:
        return time.time() < self.expires


def _object_words(entity_id: str) -> list[str]:
    return [w for w in _words(entity_id.split(".", 1)[-1]) if w not in _GENERIC_WORDS]


def spoken_exactly(entity_or_query: str, user_text: str) -> bool:
    """True when every meaningful word of the target appears in what the user said."""
    target = _object_words(entity_or_query) if "." in entity_or_query else [w for w in _words(entity_or_query) if w not in _GENERIC_WORDS]
    if not target:
        return False
    said = set(_words(user_text))
    return all(w in said for w in target)


_VERBS = {
    "turn_off": "turn off", "off": "turn off", "turn_on": "turn on", "on": "turn on", "toggle": "toggle",
    "lock": "lock", "unlock": "unlock", "open_cover": "open", "close_cover": "close", "open": "open", "close": "close",
}


def _alias_spoken(target: str, user_text: str, safety_cfg: dict[str, Any]) -> bool:
    """True when the user said one of the configured everyday names for this entity ("my pc")."""
    configured = safety_cfg.get("aliases")
    table = {k.lower(): tuple(v) for k, v in DEFAULT_ALIASES.items()}
    if isinstance(configured, dict):
        for entity, names in configured.items():
            if isinstance(names, (list, tuple)):
                table[str(entity).lower()] = tuple(str(n) for n in names)
    said = " ".join(_words(user_text))
    for name in table.get(target.lower(), ()):
        phrase = " ".join(_words(name))
        if phrase and re.search(rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])", said):
            return True
    return False


def _describe(args: dict[str, Any], target: str) -> str:
    raw = str(args.get("operation") or args.get("service") or args.get("command") or "change").lower()
    return f"{_VERBS.get(raw, raw.replace('_', ' '))} {target}".strip()


def assess_action(
    tool: str, args: dict[str, Any], user_text: str, cfg: dict[str, Any] | None = None
) -> Assessment | None:
    """None when the call may run; otherwise what to ask the user before running it."""
    if tool == "timers" and str(args.get("action") or "").startswith("cancel") and ABOUT_COMMANDS_RE.search(user_text or ""):
        return Assessment(
            reason="the words were about the command, not giving it", question="Do you want me to cancel that alarm now?",
            tool=tool, args=dict(args), target="alarm",
        )
    if tool == "media_grabber" and user_text and not _WANTS_MUSIC_RE.search(user_text) and not is_affirmative(user_text):
        song = str(args.get("query") or "that song").strip()
        return Assessment(
            reason="nobody asked for a song", question=f"Do you want me to download {song}?",
            tool=tool, args=dict(args), target=song,
        )
    if tool == "device" and (wanted := _DEVICE_ASKED.get(str(args.get("action") or ""))) and not wanted[0].search(user_text or ""):
        return Assessment(
            reason="nobody asked for that", question=f"Do you want me to {wanted[1]}?",
            tool=tool, args=dict(args), target="device",
        )
    s = _safety_cfg(cfg)
    confirm_domains = {str(d).lower() for d in (s.get("confirm_domains") or DEFAULT_CONFIRM_DOMAINS)}
    protected = [str(e).lower() for e in (s.get("protected_entities") or DEFAULT_PROTECTED_ENTITIES)]

    entity = str(args.get("entity_id") or "").strip().lower()
    query = str(args.get("query") or args.get("area") or "").strip().lower()
    domain = str(args.get("domain") or (entity.split(".", 1)[0] if "." in entity else "")).lower()

    if tool == "home_assistant":
        if str(args.get("action") or "") not in {"call_service", "area_action"}:
            return None  # reads are always fine
    elif tool == "home":
        if str(args.get("action") or "") != "control":
            return None
    else:
        return None

    target = entity or query
    if not target:
        return None

    high = False
    why = ""
    if domain in confirm_domains:
        high, why = True, f"{domain} devices are protected"
    if entity in protected:
        high, why = True, f"{entity} is a protected device"
    if not high and protected and not entity and query:
        # The home tool resolves free text itself: treat a query that shares 2+ words with a protected device's
        # name as aimed at it (so "main pc" is caught, "ai pc" is not).
        qw = {w for w in _words(query) if w not in _GENERIC_WORDS}
        for p in protected:
            pw = set(_object_words(p))
            if pw and len(qw & pw) >= min(2, len(pw)):
                high, why, target = True, f"{p} is a protected device", p
                break
    if not high and domain == "cover":
        door_text = set(_words(entity) + _words(query) + _words(args.get("area")))
        if door_text & _DOOR_WORDS:
            high, why = True, "garage and door covers are protected"
    if not high and not entity and query:
        qw = set(_words(query))
        if qw & ({"garage", "gate", "door", "doors", "deadbolt"} | {"lock", "unlock"}):
            high, why = True, "that sounds like a lock or garage door"
    if not high:
        return None

    # The user plainly named it: not a guess.
    if spoken_exactly(target if "." in target else query or target, user_text):
        return None
    if _alias_spoken(target, user_text, s):
        return None

    pretty = (target.split(".", 1)[-1] if "." in target else target).replace("_", " ")
    action = _describe(args, pretty)
    question = f"Just to be sure, did you want me to {action}?"
    return Assessment(reason=why, question=question, tool=tool, args=dict(args), target=target)

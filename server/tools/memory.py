"""Durable household memory tool (remember_fact, recall_facts, forget_fact) plus the voice flows for it.

The deterministic router calls `parse_voice` for phrases like "remember that my wife's name is Sam", "what do you
remember", "forget that" and "forget all of it"; the resulting args are executed here, so the LLM path and the voice
path share one store, one set of privacy rules and one set of caps. See docs/memory.md.
"""

from __future__ import annotations

import gc
import logging
import os
import re
import sqlite3
import time
from typing import Any

from server import memory as memory_store
from server.config import Settings
from server.ui_bus import ALL_DEVICES, CURRENT_DEVICE

logger = logging.getLogger("torva.memory")

MAX_FACTS = 100  # server.memory.recall() tops out at 100 rows, so a bigger store could never be listed
MAX_VOICE_CHARS = 200  # a spoken fact is a sentence, not a paragraph
SPOKEN_ITEMS = 6
PENDING_TTL_S = 30.0
UNDO_WINDOW_S = 600.0
REFUSAL = "I won't store passwords or keys; use a password manager."
CORRUPT_NOTE = "My memory file was damaged, so I moved it aside and started fresh."

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "memory",
        "description": (
            "Remember and recall durable household preferences and facts across sessions: "
            "favorite playlists, default alarm volumes, room aliases, quiet hours, people, routines. "
            "Actions: remember_fact (key, value, category), recall_facts (optional query/category), "
            "forget_fact (key or query). Never store passwords, keys, PINs or card numbers."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["remember_fact", "recall_facts", "forget_fact"],
                },
                "key": {"type": "string", "description": "Short preference key, e.g. default_alarm_volume."},
                "value": {"type": "string", "description": "Fact or preference to remember."},
                "category": {"type": "string", "description": "Optional category such as alarms, music, rooms, quiet_hours."},
                "query": {"type": "string", "description": "Search text for recall or forget."},
                "limit": {"type": "integer", "description": "Maximum facts to recall (default 25)."},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
}

# -- process state (single server process; a restart forgets both, which is the safe direction) --------------------
_LAST: dict[str, Any] | None = None  # the most recent save: {key, previous, category, at}
_PENDING_WIPE: dict[str, float] = {}  # device -> time the "forget everything?" question was asked
_NOTE = ""  # spoken once after a corrupt store was moved aside


def reset_state() -> None:
    """Forget the last save, any open wipe question and the corrupt-file note (used by tests)."""
    global _LAST, _NOTE
    _LAST = None
    _NOTE = ""
    _PENDING_WIPE.clear()


def _device() -> str:
    device = CURRENT_DEVICE.get()
    return "" if device is ALL_DEVICES or device is None else str(device)


# -- privacy ------------------------------------------------------------------------------------------------------
_SECRET_WORD_RE = re.compile(
    r"\b(?:passwords?|passcodes?|passphrases?|pass phrases?|pins?|pin codes?|api keys?|apikeys?|secret (?:keys?|codes?|phrases?)"
    r"|tokens?|credentials?|cvv|cvc|card numbers?|credit cards?|debit cards?|security codes?|ssn|social security"
    r"|private keys?|recovery codes?|2fa|otp|(?:door|gate|alarm|garage|lock|access|unlock|safe) codes?|combination)\b"
)
_SECRET_VALUE_RES = (
    re.compile(r"\b(?:\d[ -]?){13,19}\b"),  # card number
    re.compile(r"\b(?:sk|pk|ghp|gho|xox[abprs]|akia|aiza)[-_a-z0-9]{10,}", re.I),  # well-known key prefixes
)
_LONG_TOKEN_RE = re.compile(r"[A-Za-z0-9+/_=-]{24,}")


def looks_secret(*parts: str) -> bool:
    """True for text that mentions a password/key/PIN/card, or contains a card number or a long random token."""
    for part in parts:
        text = str(part or "")
        if _SECRET_WORD_RE.search(text.lower().replace("’", "'")):
            return True
        if any(rx.search(text) for rx in _SECRET_VALUE_RES):
            return True
        for token in _LONG_TOKEN_RE.findall(text):
            if re.search(r"\d", token) and re.search(r"[A-Za-z]", token):
                return True
    return False


# -- store access with corrupt-file recovery ----------------------------------------------------------------------
def _is_corrupt(exc: sqlite3.DatabaseError) -> bool:
    msg = str(exc).lower()
    return "not a database" in msg or "malformed" in msg or "corrupt" in msg


def _move_aside() -> None:
    path = memory_store.memory_db_path()
    target = path.with_name(f"{path.stem}.corrupt-{int(time.time())}{path.suffix}")
    gc.collect()  # the store leaves connections to the garbage collector; release the file first
    os.replace(path, target)
    logger.error("memory store %s was corrupt; moved to %s", path, target)


def _guarded(fn, *args, **kwargs):
    """Run a store call; a corrupt database file is moved aside once and the call retried against an empty store."""
    global _NOTE
    try:
        return fn(*args, **kwargs)
    except sqlite3.DatabaseError as exc:
        if not _is_corrupt(exc):
            raise
        _move_aside()
        _NOTE = CORRUPT_NOTE
        return fn(*args, **kwargs)


def _take_note() -> str:
    global _NOTE
    note, _NOTE = _NOTE, ""
    return note


def _all() -> list[dict[str, Any]]:
    return _guarded(memory_store.recall, None, None, MAX_FACTS)


def _stamp_source(key: str, device: str) -> None:
    """Record which device a fact came from. The column is added on first use so existing stores keep working."""
    try:
        with memory_store._LOCK, memory_store._connect() as conn:
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(memory)")}
            if "source" not in cols:
                conn.execute("ALTER TABLE memory ADD COLUMN source TEXT NOT NULL DEFAULT ''")
            conn.execute("UPDATE memory SET source = ? WHERE key = ?", (device, key))
            conn.commit()
    except sqlite3.Error:
        logger.warning("could not record the source device for a memory", exc_info=True)


def _delete_keys(keys: list[str]) -> int:
    def run() -> int:
        with memory_store._LOCK:
            memory_store.init_db()
            with memory_store._connect() as conn:
                count = 0
                for key in keys:
                    count += int(conn.execute("DELETE FROM memory WHERE key = ?", (key,)).rowcount or 0)
                conn.commit()
        return count

    return _guarded(run)


def _delete_all() -> int:
    def run() -> int:
        with memory_store._LOCK:
            memory_store.init_db()
            with memory_store._connect() as conn:
                count = int(conn.execute("DELETE FROM memory").rowcount or 0)
                conn.commit()
        return count

    return _guarded(run)


# -- wording --------------------------------------------------------------------------------------------------------
def _phrase(fact: dict[str, Any]) -> str:
    key, value, cat = fact["key"], fact["value"], fact.get("category")
    if cat == "personal":
        return f"your {key} is {value}"
    if cat == "note":
        return str(value)
    return f"{key} is {value}"


def _display(fact: dict[str, Any]) -> str:
    return str(fact["value"]) if fact.get("category") == "note" else f"{fact['key']}: {fact['value']}"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


_STOP = {"the", "a", "an", "my", "our", "your", "of", "about", "me", "is", "are", "preference", "preferences", "thing", "things", "stuff", "info", "information"}


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", re.sub(r"'s\b", "", str(text or "").lower().replace("’", "'")))


def _sig(text: str) -> set[str]:
    return {t for t in _tokens(text) if t not in _STOP}


def _find_exact(query: str, facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    want = _sig(query)
    return [f for f in facts if want and _sig(f["key"]) == want]


def _find_topic(query: str, facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    want = _sig(query)
    if not want:
        return []
    return [f for f in facts if want <= _sig(f["key"]) | _sig(f["value"])]


def _spoken_list(facts: list[dict[str, Any]]) -> str:
    shown = "; ".join(_phrase(f) for f in facts[:SPOKEN_ITEMS])
    more = len(facts) - SPOKEN_ITEMS
    return shown + (f"; and {more} more" if more > 0 else "")


def _memory_card(facts: list[dict[str, Any]], title: str) -> dict[str, Any]:
    """A "lists" card (existing renderer) with the memories as plain rows. No ids on purpose: the card's tap
    handlers call the lists tool, and a memory row must never match a grocery or reminder id."""
    rows = [{"name": _display(f), "qty": "", "done": False} for f in facts]
    return {
        "type": "lists",
        "kind": "memory",
        "title": title,
        "groceries": rows,
        "reminders": {"today": [], "upcoming": [], "completed": []},
        "items": [{"key": f["key"], "value": f["value"], "category": f.get("category")} for f in facts],
        "counts": {"groceries": len(rows), "groceries_open": len(rows), "today": 0, "upcoming": 0, "completed": 0},
        "updated": time.time(),
    }


# -- voice parsing --------------------------------------------------------------------------------------------------
_LEAD = r"^(?:(?:can|could|would|will) you )?(?:please )?"
_REMEMBER_RE = re.compile(
    _LEAD + r"(?:remember(?: that)?|keep in mind(?: that)?)\s+(.+)$"  # "make a note" is left to reminders and the planner
)
_NOT_A_FACT_RE = re.compile(
    r"^(?:when|how|what|why|where|who|which|to|me|us|if|whether|the time|the day|the way|the last time|that time|back when|"
    r"the first time|it|that|this)\b"
)
_PRONOUNS = {"i", "i'm", "im", "i've", "ive", "i'd", "i'll", "you", "we", "they", "he", "she", "it", "that", "this", "there", "here", "what", "who"}
_I_FORM_RE = re.compile(r"^(?:i'm|im|i am|i've|ive|i'd|i'll|i)\s+(.+)$")
_MY_RE = re.compile(r"^(?:my|our) (.{1,60}?) (?:is|are|was|were) (.+)$")
_SUBJECT_RE = re.compile(r"^(?:the )?([a-z0-9' ]{1,60}?) (?:is|are) (.+)$")

_FORGET_LAST_RE = re.compile(
    _LEAD + r"(?:forget|delete|erase|remove|drop) (?:that|that one|the last (?:thing|one|fact|note|item)"
    r"|the last thing (?:i|you) (?:said|told you|saved|remembered)|what i just (?:said|told you))$"
)
_UNDO_RE = re.compile(r"^(?:(?:please )?(?:don'?t|do not|dont)|never) (?:remember|save|store) (?:that|it|this)$")
_FORGET_ALL_RE = re.compile(
    _LEAD + r"(?:forget|delete|erase|wipe|clear) (?:all of it|all of that|everything|all|(?:all )?(?:of )?(?:my|your) (?:memory|memories)"
    r"|(?:everything|all) (?:you (?:know|remember)|about me)|your memory|(?:all )?(?:my )?(?:saved )?(?:memories|facts))$"
)
_FORGET_TOPIC_RE = re.compile(
    _LEAD + r"(?:forget|delete|erase|remove) (?:everything|all|anything|what you (?:know|remember)|whatever you (?:know|remember))"
    r"(?: that)?(?: you (?:know|remember|have))? (?:about|on|regarding) (.+)$"
)
_FORGET_MINE_RE = re.compile(_LEAD + r"(?:forget|delete|erase|remove) (?:about )?((?:my|our) .+)$")
_FORGET_ABOUT_RE = re.compile(_LEAD + r"forget about (.+)$")
_NOT_A_TOPIC = {"it", "that", "this", "them", "him", "her", "us", "all", "everything", "nothing", "the whole thing", "those"}
# "delete my reminder to call mum" and "remove my 7 am alarm" are about those things, not about what Torva remembers.
_NOT_MEMORY_RE = re.compile(r"\b(?:alarms?|timers?|reminders?|lists?|routines?|playlists?|appointments?|events?|calendar)\b")

_RECALL_ALL_RE = re.compile(
    _LEAD + r"(?:(?:tell me|show me|list) )?(?:what|everything)(?: (?:(?:do|did|have) )?you)? (?:remember|remembered|saved|stored)"
    r"(?: about (?:me|us|my family|our family|the family))?(?: so far| now| already)?$"
    r"|" + _LEAD + r"(?:(?:tell me|show me) )?what do you know about (?:me|us|my family|our family|the family)(?: so far| now)?$"
)
_RECALL_TOPIC_RE = re.compile(_LEAD + r"(?:tell me |show me )?what (?:do|did) you (?:remember|have saved) about (.+)$")
_ASK_RE = re.compile(_LEAD + r"(?:what(?:'s| is| are|s)|who(?:'s| is)|do you (?:know|remember)) my (.+)$")
# "call me Dave", "my name is Dave"; not "call me back", "call me a cab", "call me when it's done"
_NAME_RE = re.compile(
    r"^(?:(?:from now on|you can|please) )*(?:call me|my name(?:'s| is)) (?!(?:back|later|when|if|tomorrow|tonight|at|on|in|a|an|the|up|now|maybe|not|whatever|anything)\b)"
    r"([a-z][a-z'-]+(?: [a-z][a-z'-]+)?)(?: from now on| please)?$"
)
_PERSONAL_RE = re.compile(
    r"\b(?:wife|husband|partner|spouse|girlfriend|boyfriend|mom|mum|mother|dad|father|son|daughter|kids?|child|children|brother|sister"
    r"|dog|cat|pet|birthday|anniversary|allerg\w*|favou?rite|address|doctor|dentist|job)\b|\b\w+'s name\b"
)
_YES_RE = re.compile(r"^(?:yes|yeah|yep|yup|sure|ok|okay|do it|go ahead|confirm|i'm sure|im sure|yes i'm sure|absolutely|affirmative)$")
_NO_RE = re.compile(r"^(?:no|nope|nah|cancel|stop|never mind|nevermind|don't|dont|do not|keep it|keep them|no thanks)$")


def _restore_case(raw: str, piece: str) -> str:
    """Find `piece` (lowercased, commas dropped by the router) in the original transcript to get its capitals back."""
    words = piece.split()
    if not words:
        return piece
    m = re.search(r"[\s,]+".join(re.escape(w) for w in words), raw, re.I)
    return " ".join(m.group(0).split()) if m else piece


def _second_person(text: str) -> str:
    out = re.sub(r"^(?:i'm|im|i am)\b", "you are", text, flags=re.I)
    out = re.sub(r"^(?:i've|ive)\b", "you've", out, flags=re.I)
    out = re.sub(r"^i'd\b", "you'd", out, flags=re.I)
    out = re.sub(r"^i'll\b", "you'll", out, flags=re.I)
    out = re.sub(r"^i\b", "you", out, flags=re.I)
    out = re.sub(r"\bmyself\b", "yourself", out, flags=re.I)
    out = re.sub(r"\bmy\b", "your", out, flags=re.I)
    return re.sub(r"\bme\b", "you", out, flags=re.I)


def _remember_args(body: str, raw: str) -> dict[str, Any] | None:
    if _NOT_A_FACT_RE.match(body) or len(body.split()) < 2:
        return None
    if looks_secret(body, _restore_case(raw, body)):
        return {"action": "refuse_secret"}
    m = _I_FORM_RE.match(body)
    if m:
        key = m.group(1)
        value = _second_person(_restore_case(raw, body))
        return {"action": "remember_fact", "key": key[:memory_store.MAX_KEY_CHARS].strip(), "value": value, "category": "note", "voice": True}
    m = _MY_RE.match(body)
    if m:
        return {
            "action": "remember_fact",
            "key": m.group(1),
            "value": _restore_case(raw, m.group(2)),
            "category": "personal",
            "voice": True,
        }
    m = _SUBJECT_RE.match(body)
    if m and m.group(1).split()[0] not in _PRONOUNS:
        return {"action": "remember_fact", "key": m.group(1), "value": _restore_case(raw, m.group(2)), "category": "fact", "voice": True}
    return {
        "action": "remember_fact",
        "key": body[: memory_store.MAX_KEY_CHARS].strip(),
        "value": _restore_case(raw, body),
        "category": "note",
        "voice": True,
    }


def _topic(text: str) -> str:
    return re.sub(r"^(?:the|my|our|your)\s+", "", text.strip())


def parse_voice(cleaned: str, raw: str = "") -> tuple[str, dict[str, Any]] | None:
    """Map a normalized utterance to (intent, tool args) for a memory phrase, or None for anything else.

    `cleaned` is the router's lowercase text; `raw` the original transcript (to keep capitals in stored values).
    """
    s = (cleaned or "").replace("’", "'").strip()
    raw = (raw or cleaned or "").replace("’", "'")
    if not s:
        return None
    device = _device()
    asked = _PENDING_WIPE.get(device)
    if asked is not None:
        _PENDING_WIPE.pop(device, None)  # any next utterance settles the question; a stale "yes" must never wipe
        if time.monotonic() - asked <= PENDING_TTL_S:
            if _YES_RE.match(s):
                return "memory_forget", {"action": "confirm_forget_all"}
            if _NO_RE.match(s):
                return "memory_forget", {"action": "decline_forget_all"}

    if _FORGET_LAST_RE.match(s):
        return "memory_forget", {"action": "forget_last"}
    if _UNDO_RE.match(s):
        return "memory_forget", {"action": "undo_last"}
    if _FORGET_ALL_RE.match(s):
        return "memory_forget", {"action": "forget_all"}
    m = _FORGET_TOPIC_RE.match(s)
    if m:
        topic = _topic(m.group(1))
        if topic in {"me", "us", "myself"}:
            return "memory_forget", {"action": "forget_all"}
        return "memory_forget", {"action": "forget_topic", "query": topic}
    m = _FORGET_MINE_RE.match(s) or _FORGET_ABOUT_RE.match(s)
    if m and m.group(1).strip() not in _NOT_A_TOPIC and not (m.re is _FORGET_MINE_RE and _NOT_MEMORY_RE.search(s)):
        return "memory_forget", {"action": "forget_topic", "query": _topic(m.group(1))}

    if _RECALL_ALL_RE.match(s):
        return "memory_recall", {"action": "what_remember"}
    m = _RECALL_TOPIC_RE.match(s)
    if m:
        return "memory_recall", {"action": "what_remember", "query": _topic(m.group(1))}
    m = _ASK_RE.match(s)
    if m:
        query = m.group(1).strip()
        # Only claim the question when it is about something stored or clearly personal: "what's my next alarm"
        # and "what's my schedule" belong to the planner.
        try:
            known = bool(_find_exact(query, _all()))
        except Exception:
            logger.exception("memory lookup failed while routing")
            known = False
        if known or _PERSONAL_RE.search(query):
            return "memory_recall", {"action": "ask_fact", "query": query}
        return None

    m = _NAME_RE.match(s)
    if m:
        name = _restore_case(raw, m.group(1))
        return "memory_remember", {
            "action": "remember_fact", "key": "name", "value": name if name != m.group(1) else name.title(), "category": "personal", "voice": True
        }

    m = _REMEMBER_RE.match(s)
    if m:
        args = _remember_args(m.group(1).strip(), raw)
        if args:
            return "memory_remember", args
    return None


# -- actions --------------------------------------------------------------------------------------------------------
def _error(exc: Exception) -> dict[str, Any]:
    logger.exception("memory tool failed")
    return {"summary": "I could not reach my memory just now.", "data": {"error": str(exc)}}


def _remember(args: dict[str, Any]) -> dict[str, Any]:
    global _LAST
    key = " ".join(str(args.get("key") or args.get("topic") or "").strip().lower().split())
    value = " ".join(str(args.get("value") or args.get("fact") or "").strip().split())
    category = " ".join(str(args.get("category") or "general").strip().lower().split()) or "general"
    if not key or not value:
        return {"summary": "Tell me both what to remember and the value.", "data": {"error": "missing key/value"}}
    if looks_secret(key, value):
        return {"summary": REFUSAL, "data": {"refused": "secret"}}
    if args.get("voice") and len(value) > MAX_VOICE_CHARS:
        return {"summary": "That is too long to remember. Say it in a sentence or two.", "data": {"error": "too long"}}
    facts = _all()
    existing = next((f for f in facts if f["key"] == key), None)
    if existing is None and len(facts) >= MAX_FACTS:
        return {"summary": "My memory is full. Ask me to forget something first.", "data": {"error": "full"}}
    try:
        fact = _guarded(memory_store.remember, key, value, category)
    except ValueError as exc:
        return {"summary": f"I could not save that: {exc}", "data": {"error": str(exc)}}
    _stamp_source(fact["key"], _device())
    _LAST = {
        "key": fact["key"],
        "previous": existing["value"] if existing else None,
        "category": existing.get("category", "general") if existing else category,
        "at": time.monotonic(),
    }
    if existing is None:
        summary = f"Okay, I'll remember that {_phrase(fact)}."
    elif existing["value"] == fact["value"]:
        summary = "I already knew that."
    else:
        label = f"your {fact['key']}" if category == "personal" else fact["key"]
        summary = f"Okay, I updated {label} from {existing['value']} to {fact['value']}."
    return {
        "summary": summary,
        "data": {"fact": fact, "updated": existing is not None},
        "telemetry": {
            "title": "Memory",
            "subtitle": fact["category"],
            "status": "ok",
            "metrics": [{"label": fact["key"], "value": fact["value"][:42]}],
        },
    }


def _forget_last() -> dict[str, Any]:
    global _LAST
    facts = _all()
    target = next((f for f in facts if _LAST and f["key"] == _LAST["key"]), None) or (facts[0] if facts else None)
    if target is None:
        return {"summary": "I don't have anything saved to forget.", "data": {"deleted": 0}}
    _delete_keys([target["key"]])
    _LAST = None
    return {"summary": f"Okay, I forgot that {_phrase(target)}.", "data": {"deleted": 1, "fact": target}}


def _undo_last() -> dict[str, Any]:
    global _LAST
    last = _LAST
    if last is None or time.monotonic() - float(last["at"]) > UNDO_WINDOW_S:
        _LAST = None
        return {"summary": "I haven't saved anything just now, so there is nothing to undo.", "data": {"deleted": 0}}
    _LAST = None
    current = next((f for f in _all() if f["key"] == last["key"]), None)
    if last["previous"] is not None:
        fact = _guarded(memory_store.remember, last["key"], last["previous"], last["category"])
        return {"summary": f"Okay, I put it back to {fact['value']}.", "data": {"restored": fact}}
    if current is None:
        return {"summary": "That is already gone.", "data": {"deleted": 0}}
    _delete_keys([last["key"]])
    return {"summary": f"Okay, I won't keep that. I dropped that {_phrase(current)}.", "data": {"deleted": 1, "fact": current}}


def _forget_topic(query: str) -> dict[str, Any]:
    global _LAST
    facts = _all()
    hits = _find_exact(query, facts) or _find_topic(query, facts)
    if not hits:
        return {"summary": f"I don't have anything saved about {query or 'that'}.", "data": {"deleted": 0}}
    _delete_keys([f["key"] for f in hits])
    if _LAST and _LAST["key"] in {f["key"] for f in hits}:
        _LAST = None
    if len(hits) == 1:
        return {"summary": f"Okay, I forgot that {_phrase(hits[0])}.", "data": {"deleted": 1}}
    listed = "; ".join(_phrase(f) for f in hits[:3]) + (f"; and {len(hits) - 3} more" if len(hits) > 3 else "")
    return {"summary": f"Okay, I forgot {len(hits)} things about {query}: {listed}.", "data": {"deleted": len(hits)}}


def _forget_all() -> dict[str, Any]:
    count = len(_all())
    if count == 0:
        return {"summary": "I don't have anything saved.", "data": {"deleted": 0}}
    _PENDING_WIPE[_device()] = time.monotonic()
    return {
        "summary": f"Are you sure? That erases all {_plural(count, 'thing')} I remember. Say yes to confirm.",
        "data": {"pending": count},
        "extra": {"await_reply": True},
    }


def _confirm_forget_all() -> dict[str, Any]:
    global _LAST
    count = _delete_all()
    _LAST = None
    return {"summary": f"Done. I forgot all {_plural(count, 'thing')}.", "data": {"deleted": count}}


def _what_remember(query: str) -> dict[str, Any]:
    facts = _all()
    if query:
        facts = _find_exact(query, facts) or _find_topic(query, facts)
        if not facts:
            return {"summary": f"I don't have anything saved about {query}.", "data": {"facts": []}}
    elif not facts:
        return {"summary": "I don't have anything saved yet.", "data": {"facts": []}}
    title = f"What I remember about {query}" if query else "What I remember"
    return {
        "summary": f"I remember {_plural(len(facts), 'thing')}: {_spoken_list(facts)}.",
        "data": {"facts": facts},
        "card": _memory_card(facts, title),
    }


def _ask_fact(query: str) -> dict[str, Any]:
    hits = _find_exact(query, _all())
    if not hits:
        return {"summary": f"I don't know your {_topic(query)} yet.", "data": {"facts": []}}
    return {"summary": f"{_phrase(hits[0])[0].upper()}{_phrase(hits[0])[1:]}.", "data": {"facts": hits}}


def _as_limit(value: Any) -> int:
    try:
        return int(value or 25)
    except (TypeError, ValueError, OverflowError):
        return 25


def _legacy(action: str, args: dict[str, Any]) -> dict[str, Any]:
    if action == "forget_fact":
        key = str(args.get("key") or args.get("query") or args.get("fact") or "").strip()
        try:
            count = _guarded(memory_store.forget, key)
        except ValueError as exc:
            return {"summary": str(exc), "data": {"deleted": 0, "error": str(exc)}}
        if count <= 0:
            return {"summary": "I could not find a saved preference matching that.", "data": {"deleted": 0}}
        return {
            "summary": f"Forgot {count} saved preference" + ("" if count == 1 else "s") + ".",
            "data": {"deleted": count},
        }

    facts = _guarded(
        memory_store.recall,
        str(args.get("query") or args.get("key") or "").strip() or None,
        str(args.get("category") or "").strip() or None,
        _as_limit(args.get("limit")),
    )
    if not facts:
        return {"summary": "I do not have any saved preferences matching that yet.", "data": {"facts": []}}
    spoken = "; ".join(f"{f['key']}: {f['value']}" for f in facts[:4])
    return {
        "summary": f"I remember: {spoken}." if len(facts) <= 4 else f"I remember {len(facts)} preferences, including {spoken}.",
        "data": {"facts": facts},
        "telemetry": {
            "title": "Memory",
            "subtitle": f"{len(facts)} saved facts",
            "status": "ok",
            "metrics": [{"label": f["key"], "value": f["value"][:42]} for f in facts[:5]],
        },
    }


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Execute a memory action and return summary plus structured data. Never raises: a turn must not crash on memory."""
    action = str(args.get("action") or "recall_facts").lower()
    query = str(args.get("query") or "").strip()
    try:
        if action == "remember_fact":
            out = _remember(args)
        elif action == "refuse_secret":
            out = {"summary": REFUSAL, "data": {"refused": "secret"}}
        elif action == "forget_last":
            out = _forget_last()
        elif action == "undo_last":
            out = _undo_last()
        elif action == "forget_topic":
            out = _forget_topic(query)
        elif action == "forget_all":
            out = _forget_all()
        elif action == "confirm_forget_all":
            out = _confirm_forget_all()
        elif action == "decline_forget_all":
            out = {"summary": "Okay, I kept everything.", "data": {"deleted": 0}}
        elif action == "what_remember":
            out = _what_remember(query)
        elif action == "ask_fact":
            out = _ask_fact(query)
        else:
            out = _legacy(action, args)
    except Exception as exc:
        return _error(exc)
    note = _take_note()
    if note:
        out["summary"] = f"{note} {out['summary']}"
    return out

"""Sentences for sleep sounds, news, the stopwatch, chance and named lists. Each gives the tool call, or None."""
from __future__ import annotations

import re
from typing import Any

from server import sounds
from server.spoken_numbers import scan_duration, words_to_digits
from server.tools import news, stopwatch
from server.tools.lists import list_name

Call = tuple[str, dict[str, Any]]

_ASK = r"^(?:(?:can|could|would|will) you )?(?:please )?"

# --- sleep sounds: "sounds" or "noise" has to be said, because "play Rain" is a song
_SOUND_KIND = r"(?:(?:white|brown|pink) noise|(?:the )?sounds? of (?:the |a )?[a-z ]{2,24}|[a-z ]{2,24} (?:sounds?|noises?))"
_SOUND_RE = re.compile(
    rf"{_ASK}(?:play|put on|start|turn on|i want|give me|help me (?:sleep|relax|focus) with)(?: me)? (?:some |a |the )?(?P<what>{_SOUND_KIND})"
    r"(?P<rest> .{1,40})?$"
)
_SOUND_LIST_RE = re.compile(
    r"^(?:what|which) (?:sleep |relaxing |background )?sounds (?:do you have|can you play|are there)$|^(?:show|open)(?: me)? (?:the |your )?sleep sounds$"
    rf"|{_ASK}play (?:some |a )?(?:sleep|sleeping|relaxing|background|calming|nature|ambient) (?:sounds?|noises?)$"
)
_SOUND_STOP_RE = re.compile(rf"^(?:please )?(?:stop|turn off|end|kill) (?:the )?(?:{_SOUND_KIND}|noise|sounds?|(?P<one>rain|storm|thunder|ocean|waves|stream|wind|fire))$")

# --- news
_TOPICS = {"tech": "technology", "sport": "sports", "international": "world", "main": "top", "financial": "business",
           "a.i": "ai", "artificial intelligence": "ai"}
_TOPIC = r"(?P<topic>top|main|local|world|international|business|financial|tech|technology|ai|a\.i|artificial intelligence|science|health|sports?)"
_NEWS_LEAD = (
    r"(?:(?:what(?:'s| is| are)|give me|tell me(?: about)?|read(?: me| out)?|show me|play(?: me)?|get me|let me hear|i want(?: to hear)?|do you have|is there|"
    r"how about|open|turn on|put on|any) )?(?:(?:some|any|the|today's|this morning's|latest|current|new|my|a few|of) )*"
)
_WHEN_TAIL = r"(?: (?:today|as of (?:today|now|right now)|tonight|this (?:morning|evening|afternoon)|right now|for today|please))?"
_NEWS_RE = re.compile(rf"{_ASK}{_NEWS_LEAD}(?:{_TOPIC} )?(?:news|news headlines|headlines|news stories)(?: headlines)?{_WHEN_TAIL}$")
_NEWS_IN_RE = re.compile(rf"^what(?:'s| is) (?:new |happening |going on )?in the (?P<topic>news|world){_WHEN_TAIL}$")
# The topic said last: "any news about ai", "what's new in tech", "a rundown of the current situation with ai".
_NEWS_ABOUT_RE = re.compile(
    rf"(?:{_ASK}{_NEWS_LEAD}(?:news|headlines|latest) (?:about|on|in|with|from)|^what(?:'s| is) (?:new|happening|going on) (?:in|with)"
    rf"|{_ASK}(?:give|get) me (?:an? |the )?(?:quick )?(?:run ?down|update|summary) (?:of|on|about) (?:the )?(?:(?:current|latest) )?(?:(?:situation|state|news) (?:with|of|in|on|about) )?)"
    rf" ?(?:the )?{_TOPIC}(?: world| news)?{_WHEN_TAIL}$"
)
_NEWS_MORE_RE = re.compile(r"^(?:(?:give me|read|tell me|show me|any) )?(?:some |the )?(?:more|other|next) (?:news|headlines|stories)$")
_NTH = {"1st": 1, "first": 1, "2nd": 2, "second": 2, "3rd": 3, "third": 3, "4th": 4, "fourth": 4, "5th": 5, "fifth": 5, "6th": 6, "sixth": 6, "last": -1}
_NEWS_READ_RE = re.compile(
    r"^(?:(?:tell me|read me|read|give me|say|i want to hear) )?(?:(?:more|more about|about|more on) )?(?:the |headline |story |number )*"
    r"(?P<n>1st|2nd|3rd|4th|5th|6th|first|second|third|fourth|fifth|sixth|last|\d{1,2})(?: (?:one|story|headline|news))?$"
)

# --- stopwatch
_WATCH_RE = re.compile(
    rf"{_ASK}(?P<verb>start|begin|run|resume|continue|stop|pause|end|reset|clear|restart|show(?: me)?|open|check) (?:(?:a|the|my) )?stop ?watch$"
)
_WATCH_ASK_RE = re.compile(
    r"^(?:how long (?:has|is) the stop ?watch(?: (?:been )?(?:running|at|on))?|what(?:'s| is| does) (?:on )?the stop ?watch(?: (?:at|on|say))?"
    r"|(?:what(?:'s| is) the )?stop ?watch(?: time)?)$"
)
_LAP_RE = re.compile(r"^(?:(?:start |new |next |mark (?:a |the )?|add a )?lap|lap time)$")
_WATCH_VERBS = {
    "start": "start", "begin": "start", "run": "start", "resume": "start", "continue": "start", "stop": "stop", "pause": "stop", "end": "stop",
    "reset": "reset", "clear": "reset", "restart": "restart",
}
_TIME_THIS_RE = re.compile(rf"{_ASK}time (?:me|this|us|how long (?:this|it|i|we) takes?(?: me| us)?)(?: please)?$")

# --- chance
_COIN_RE = re.compile(rf"{_ASK}(?:(?:flip|toss) (?:a |the |me a )?coin(?: for me)?|heads or tails|coin (?:flip|toss))$")
_DICE_RE = re.compile(
    rf"{_ASK}(?:roll|throw)(?: me)? (?:(?P<count>\d) |a |an |the |some |a pair of |my )?"
    r"(?:(?:(?P<sides>\d{1,3})[- ]sided )?(?:dice|die)|d(?P<d>\d{1,3}))(?: again| for me)?$"
)
_NUMBER_RE = re.compile(
    rf"{_ASK}(?:pick|choose|give me|tell me|think of|generate|say|draw)(?: me)? (?:a |any )?(?:random )?number"
    r"(?: (?:between|from) (?P<low>-?\d{1,9}) (?:and|to|through) (?P<high>-?\d{1,9}))?$"
)
_CHOOSE_RE = re.compile(
    r"^(?:(?:can|could|would|will) you )?(?:please )?(?:(?:choose|pick|decide)(?: for (?:me|us))?(?: one(?: for (?:me|us))?)?(?: (?:between|from|out of|of))?"
    r"|help (?:me|us) (?:choose|pick|decide) between)[:,]? (?P<options>.+)$", re.I
)

# --- named lists; read from the sentence as it was said, so names keep their capitals and commas split items
_LIST = r"(?P<list>[a-z][\w' -]{0,38}?) list"
_L_ADD_RE = re.compile(rf"\b(?:add|put|write(?: down)?) (?P<item>.{{1,160}}?) (?:to|on|onto|in) (?:my |the |our |a |a new )?{_LIST}$", re.I)
_L_TAKE_RE = re.compile(rf"\b(?:remove|delete|take|cross|scratch) (?P<item>.{{1,100}}?) (?:from|off|off of) (?:my |the |our ){_LIST}$", re.I)
_L_CHECK_RE = re.compile(rf"\b(?:check|mark|tick|cross)(?: off)? (?P<item>.{{1,100}}?)(?: off| as done)? on (?:my |the |our ){_LIST}$", re.I)
_L_HAS_RE = re.compile(rf"^(?:is|are) (?:there )?(?P<item>.{{1,80}}?) (?:already )?on (?:my |the |our ){_LIST}$", re.I)
_L_SHOW_RE = re.compile(
    rf"{_ASK}(?:what(?:'s| is| do i have)(?: left| still)? on|show(?: me)?|read(?: me| out)?|open|check) (?:my |the |our ){_LIST}$", re.I
)
_L_CLEAR_RE = re.compile(rf"^(?:please )?(?:clear|empty|wipe|clear off) (?P<done>(?:the )?(?:checked|completed|done|finished) (?:items |things )?(?:from |on |off ))?(?:my |the |our ){_LIST}$", re.I)
_L_DELETE_RE = re.compile(rf"^(?:please )?(?:delete|remove|get rid of|throw away) (?!.*\b(?:from|off)\b)(?:my |the |our ){_LIST}$", re.I)
_L_NEW_RE = re.compile(rf"{_ASK}(?:create|make|start|set up)(?: me| us)? (?:a |an |my |the |our )(?:new )?{_LIST}$", re.I)
_L_NEW_CALLED_RE = re.compile(rf"{_ASK}(?:create|make|start|set up)(?: me| us)? (?:a |an )(?:new )?list (?:called|named|for) (?P<list>[a-z][\w' -]{{1,38}})$", re.I)
_L_NAMES_RE = re.compile(r"^(?:what|which) lists (?:do i|do we|have i) (?:have|got|made)$|^(?:what are|show me|show|read) (?:all )?my lists$")
# "play list", "a list": not a list of ours.
_NOT_A_LIST = {"play", "guest", "black", "white", "price", "channel", "device", "alarm", "timer", "reminder", "reminders", "alarms", "timers", "this", "that", "long", "new"}


def _named(m: re.Match[str]) -> str | None:
    name = list_name(m.group("list"))
    return None if not name or name in _NOT_A_LIST or name.startswith("list of") else name


def _lists(cleaned: str, spoken: str) -> Call | None:
    if _L_NAMES_RE.match(cleaned):
        return "lists", {"action": "list_names"}
    for pattern, action in (
        (_L_ADD_RE, "add_grocery"), (_L_TAKE_RE, "remove_grocery"), (_L_CHECK_RE, "check_grocery"), (_L_HAS_RE, "has_grocery"),
    ):
        if (m := pattern.search(spoken)) and (name := _named(m)):
            item = re.sub(r"^(?:any|the)\s+", "", m.group("item").strip(" ,"), flags=re.I)
            return "lists", {"action": action, "item": item, "list": name}
    if (m := _L_CLEAR_RE.match(cleaned)) and (name := _named(m)):
        return "lists", {"action": "clear_completed_groceries" if m.group("done") else "clear_groceries", "list": name}
    for pattern, action in (
        (_L_DELETE_RE, "delete_list"), (_L_NEW_RE, "create_list"), (_L_NEW_CALLED_RE, "create_list"), (_L_SHOW_RE, "list"),
    ):
        if (m := pattern.match(cleaned)) and (name := _named(m)):
            return "lists", {"action": action, "list": name}
    return None


def _chance(cleaned: str, spoken: str) -> Call | None:
    if _COIN_RE.match(cleaned):
        return "chance", {"action": "coin"}
    digits = words_to_digits(cleaned)
    if m := _DICE_RE.match(digits):
        pair = "pair of" in digits or bool(re.search(r"\bthe dice$", digits))
        return "chance", {"action": "dice", "count": int(m.group("count") or (2 if pair else 1)), "sides": int(m.group("sides") or m.group("d") or 6)}
    if m := _NUMBER_RE.match(digits):
        return "chance", {"action": "number", "low": int(m.group("low") or 1), "high": int(m.group("high") or 100)}
    if m := _CHOOSE_RE.match(spoken):
        said = m.group("options")
        between = re.search(r"\b(?:between|from|out of|one)\b", spoken[: m.start("options")], re.I)
        if not re.search(r"\bor\b", said, re.I) and not (between and re.search(r"\band\b|,", said, re.I)):
            return None  # "pick up milk", "choose a song": nothing to choose between
        joins = r"\s*,\s*(?:(?:or|and)\s+)?|\s+or\s+" + ("" if re.search(r"\bor\b", said, re.I) else r"|\s+and\s+")
        options = [o for o in (re.sub(r"^(?:either|the)\s+", "", part.strip(), flags=re.I) for part in re.split(joins, said, flags=re.I)) if o]
        if 2 <= len(options) <= 12 and all(len(o.split()) <= 6 for o in options):
            return "chance", {"action": "choose", "options": options}
    return None


def parse_extra(cleaned: str, text: str) -> Call | None:
    """`cleaned` is the router's lowercase form, `text` the sentence as it was heard."""
    spoken = " ".join(text.split()).strip(" .!?")

    if _SOUND_LIST_RE.match(cleaned):
        return "sounds", {"action": "list"}
    if (m := _SOUND_RE.match(cleaned)) and (sound := sounds.find(m.group("what"))):
        rest = re.sub(r"^(?: please| for me| to (?:sleep|help me sleep|relax))+", "", m.group("rest") or "").strip()
        args: dict[str, Any] = {"action": "play", "sound": sound}
        if rest:
            seconds, left = scan_duration(words_to_digits(re.sub(r"^for\s+", "", rest)))
            if not rest.startswith("for ") or seconds < 60 or left:
                return None  # "play ocean sounds by ...": a track, or a when we did not understand
            args["minutes"] = round(seconds / 60)
        return "sounds", args
    if m := _SOUND_STOP_RE.match(cleaned):
        current = sounds.card()["current"]
        if current and (m.group("one") is None or sounds.find(m.group("one")) == current):
            return "sounds", {"action": "stop"}

    if _NEWS_MORE_RE.match(cleaned):
        return "news", {"action": "more"}
    if m := _NEWS_RE.match(cleaned) or _NEWS_IN_RE.match(cleaned) or _NEWS_ABOUT_RE.match(cleaned):
        said = m.group("topic") or "top"
        topic = _TOPICS.get(said, "top" if said == "news" else said)
        return "news", {"action": "headlines", "topic": topic}
    if news.recent() and (m := _NEWS_READ_RE.match(cleaned)):
        n = m.group("n")
        return "news", {"action": "read", "number": _NTH.get(n) or int(n)}

    if m := _WATCH_RE.match(cleaned):
        return "stopwatch", {"action": _WATCH_VERBS.get(m.group("verb"), "show")}
    if _TIME_THIS_RE.match(cleaned):
        return "stopwatch", {"action": "restart"}
    if _WATCH_ASK_RE.match(cleaned):
        return "stopwatch", {"action": "show"}
    if stopwatch.elapsed() and _LAP_RE.match(cleaned):
        return "stopwatch", {"action": "lap"}

    return _chance(cleaned, spoken) or _lists(cleaned, spoken)

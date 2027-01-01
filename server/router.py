"""Tier-1 deterministic fast router (<5 ms) + Tier-2 Qwen4-35B-A3B tool orchestrator."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from datetime import date, datetime, timedelta

from server import day_facts
from server.action_safety import ABOUT_COMMANDS_RE
from server.config import Settings, load_runtime_config
from server.day_facts import _ordinal
from server.extras_voice import parse_extra
from server.jellyfin_media import any_video, junk_request
from server.later import LATER, has_a_when, parse_later
from server.spoken_numbers import scan_duration, words_to_digits
from server.timer_voice import alarm_cancel, alarm_change, split_days, timer_change
from server.timers import MAX_TIMER_SECONDS, TimerManager, named_entry, repeat_words, timer_card
from server.tools import units
from server.tools.memory import parse_voice as parse_memory_voice
from server.ui_theme import all_names as all_theme_names

logger = logging.getLogger("torva.router")

# A spoken command is never this long. Longer text (pasted text, a hallucinated transcript) goes to the LLM, and
# several patterns below scan the whole sentence, so the cap also keeps the router linear.
MAX_ROUTE_CHARS = 300

# Fillers Whisper keeps at the edges of a command ("um, hey torva, set a timer for ten minutes, thank you").
_LEAD_FILLER_RE = re.compile(
    r"^(?:(?:hey|hi|hello|ok|okay|um+|uh+|er+|erm|so|well|yo|please|torva|dorva|thor va|tor va|and|then)\b[\s,.:;!-]*)+"
)
# The wake name as Whisper mangles it ("Orva?", "Farba,", "Morva"): it must be set off by punctuation or a command.
_MISHEARD_NAME_RE = re.compile(
    r"^(?:(?:hey|hi|ok|okay)[\s,]+)?[bcdfgkmnpt]{0,2}[oa]r[vbf]a"
    r"(?:\s*[,.?!:]+\s*|\s+(?=(?:can|could|would|will|play|what|turn|set|stop|skip|pause|navigate|i)\b))(?=\S)"
)
# "No, can you start playing music?": the "no" answers what was said before, the rest is a request of its own.
_NO_LEAD_RE = re.compile(r"^(?:no|nope|nah)\s+(?=(?:(?:can|could|would|will) you|play|start|skip|turn|set|put on|show)\b)")
_TRAIL_FILLER_RE = re.compile(r"(?:[\s,.:;!-]{1,4}(?:please|thanks|thank you(?: very much)?|thanks a lot|torva))+$")
# Mis-hearings that are safe to repair because the wrong word is not a word anyone says to an assistant.
_HOMOPHONES = (
    (re.compile(r"\btime her\b"), "timer"),
    (re.compile(r"\b(the|today'?s) whether\b"), r"\1 weather"),
    (re.compile(r"^((?:turn|switch|shut)\b.*) of$"), r"\1 off"),
    (re.compile(r"\bit'?s going train\b"), "it's going to rain"),
    (re.compile(r"\b(skip|jump) (?:two|too) (?=(?:an?|the)\b)"), r"\1 to "),
)


def _normalize(text: str) -> str:
    """Lowercase, drop edge fillers and sentence punctuation, and repair known mis-hearings."""
    s = re.sub(r"\s+", " ", (text or "").strip().lower())
    s = _MISHEARD_NAME_RE.sub("", s)
    s = re.sub(r"(?<!\d),|,(?!\d)", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    while True:
        t = _TRAIL_FILLER_RE.sub("", re.sub(r"[.!?]+$", "", s).strip()).strip()
        if t == s:
            break
        s = t
    stripped = _LEAD_FILLER_RE.sub("", s).strip()
    if stripped:  # "hey torva" alone stays as it was
        s = stripped
    s = _NO_LEAD_RE.sub("", s)
    for rx, rep in _HOMOPHONES:
        s = rx.sub(rep, s)
    return s

_NOISE_TRANSCRIPT_RE = re.compile(
    r"^(?:you|thanks for (?:watching|listening)|thank you for (?:watching|listening)|please subscribe|subtitles by .*|www\..*"
    r"|[\[\(][^\]\)]{1,30}[\]\)])$"
)
_TIMER_OR_ALARM_WORDS = re.compile(r"\b(?:timers?|alarms?|recipe)\b")

# "change the theme to green", "make it red", "go back to the blue colors". Needs a UI word (theme / colour /
# the screen / the eyes / it) so "turn the lights red" still goes to Home Assistant.
_THEME_NAMES = "|".join(all_theme_names())
_THEME_RE_A = re.compile(rf"\b(?:theme|colou?rs?|accent)\b.*\b({_THEME_NAMES})\b|\b({_THEME_NAMES})\b.*\b(?:theme|colou?rs?|accent)\b")
_THEME_RE_B = re.compile(
    rf"\bmake (?:it|everything|this|the (?:screen|display|ui|eyes|interface|whole thing)|your eyes)(?: look)? ({_THEME_NAMES})\b"
)
# The clock and calendar are facts, not opinions: answer from the system clock instead of asking an LLM that guesses.
# Anchored to the whole sentence: "what time does the store close" and "what's the date on the milk" are not clock questions.
_TIME_RE = re.compile(
    r"^(?:(?:can|could|would) you )?(?:please )?(?:(?:tell|give) me |do you know |what(?:'s|s| is) )?"
    r"(?:(?:the (?:current )?|current )time|what time (?:it is|is it))(?: (?:now|right now|currently))?$"
)
_DATE_RE = re.compile(
    r"^(?:(?:can|could|would) you )?(?:please )?(?:(?:tell|give) me |do you know )?"
    r"(?:(?:what(?:'s|s| is) )?(?:the |today'?s |todays )(?:current )?date(?: today)?"
    r"|what (?:day|date) (?:is it|is today|it is)(?: today)?"
    r"|what(?:'s|s| is) today)$"
)


def clock_reply(kind: str, now: datetime | None = None) -> str:
    now = now or datetime.now()
    if kind == "time":
        hour = now.hour % 12 or 12
        return f"It's {hour}:{now.minute:02d} {'AM' if now.hour < 12 else 'PM'}."
    return f"It's {now.strftime('%A')}, {now.strftime('%B')} {_ordinal(now.day)}."


# "take a picture", "snap a selfie", "what do you see", "room check". The camera tool captures and shows the photo.
_CAMERA_RE = re.compile(
    r"\b(?:take|snap|grab|capture|shoot)\s+(?:me\s+)?(?:a|an|one|my|another)?\s*(?:quick\s+)?(?:picture|photo|pic|selfie|snapshot)\b"
    r"|\bwhat (?:do|can) you see\b|\broom check\b|\blook (?:at me|around|through the camera)\b|\bselfie\b"
)
_THEME_VERB = re.compile(r"\b(?:change|set|switch|use|make|turn|go|pick|choose|put|try|show|give|want|like|prefer|need)\b")
_PERSONA_WORDS = {
    "wild": "wild", "unfiltered": "wild", "no filter": "wild",
    "straight": "straight", "serious": "straight",
    "relaxed": "relaxed", "chill": "relaxed", "normal": "relaxed", "normally": "relaxed",
}
_PERSONA_SET_RE = re.compile(
    r"\b(?:go|switch|change|set|be|use|turn on|put on|talk(?!\s+(?:about|to me about))|get|make)\b.{0,60}\b(wild|unfiltered|no filter|straight|serious|relaxed|chill|normal)\b"
    r"(?:\s+(?:mode|personality|persona|with me))?"
    r"|\b(wild|unfiltered|straight|serious|relaxed)\s+(?:mode|personality|persona)\b"
)
_PERSONA_BACK_RE = re.compile(
    r"^(?:go |get |switch |change )?back to (?:the )?(wild|unfiltered|straight|serious|relaxed|chill|normal)(?: mode| personality| persona)?$"
    r"|^(?:stop being|quit being|no more|exit|leave) (wild|unfiltered|straight|serious)(?: mode)?$"
    r"|^(?:talk|speak|act) (normally)$"
)
_PERSONA_NEG_RE = re.compile(r"\b(?:turn off|stop|quit|end|exit|leave|disable|no more|cancel)\b")
_PERSONA_DEFAULT_RE = re.compile(r"\b(?:always|by default|from now on|everywhere|as the default|the default)\b")
_PERSONA_ASK_RE = re.compile(r"\b(?:what|which)\b.{0,40}\b(?:mode|personality|persona)\b.{0,40}\b(?:you|are you|on)\b")
# Words that make a "normal"/"serious" request about something else (thermostat, timers, volume).
_PERSONA_NOT_RE = re.compile(
    r"\b(?:lights?|lamp|bulb|led|strip|thermostat|temperature|degrees?|timer|alarm|volume|music|brightness|"
    r"fan|heating|heat|mode on the|left|right|then|ahead|mile|miles|block|blocks|street|road|lane)\b|\d"
)
_THEME_ASK_RE = re.compile(r"\b(?:what|which|list)\b.{0,40}\b(?:themes?|colou?rs?)\b.{0,40}\b(?:have|available|can you|options|do)\b|\bchange (?:the )?(?:theme|colou?rs?)\s*$")

_STOP_WORDS = {
    "stop",
    "nevermind",
    "never mind",
    "cancel",
    "cancel that",
    "shut up",
    "quiet",
    "be quiet",
    "hush",
    "dismiss",
    "abort",
    "stop it",
    "stop that",
    "stop talking",
    "stop listening",
    "stop speaking",
    "stop now",
    "enough",
    "that's enough",
    "thats enough",
    "shush",
    "shh",
    "quiet down",
}
_SHUT_UP_RE = re.compile(r"^(?:just |please )?shut (?:\S+ ){1,3}up$")  # "shut your ... up", in whatever words
# "All right, thank you." used to reach the model, which fetched the weather again. Matched on the raw words because
# the polite tail is stripped from every other sentence.
_THANKS_RE = re.compile(
    r"^(?:(?:ok|okay|all right|alright|great|cool|perfect|awesome|nice|good|lovely|got it|that'?s (?:all|it|great|perfect)"
    r")[\s,.!]+)*(?:thanks|thank you|cheers)(?: (?:so|very) much| a lot| torva)?[\s.!]*$",
    re.IGNORECASE,
)
# "cancel that" right after "timer set for five minutes" means the timer, not "stop talking".
_CANCEL_JUST_SET = {"cancel that", "cancel it", "delete that", "delete it", "undo that", "undo it", "scrap that", "scrap it"}
_CANCEL_JUST_SET_WINDOW_S = 25.0

_TIMER_MISHEARD_RE = re.compile(r"\b(set|start|make)\s+(?:(?:a|the)\s+)?time(?:\s+of)?\s+(?=for\s)")
_TIMER_MISHEARD_ADJ_RE = re.compile(
    r"\b(set|start|make)\s+(?:a|an|the)\s+"
    r"((?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty|thirty|forty|fifty|"
    r"half(?:\s+an?)?|a)[\s-]+(?:seconds?|secs?|minutes?|mins?|hours?|hrs?))\s+time\b"
)
_TIMER_TRIGGER_RE = re.compile(r"\btimers?\b|\bcountdown\b")
# Bounded gap (not ".*") so a long sentence cannot make the scan quadratic.
_TIMER_CANCEL_RE = re.compile(
    r"\b(?:cancel|stop|clear|delete|remove)\b.{0,60}?\btimers?\b"
    r"|\b(?:dismiss|kill|end|turn off|switch off|shut off)\s+(?:the\s+|my\s+|that\s+|this\s+|all\s+)?(?:[a-z0-9']+\s+){0,2}timers?\b"
)
_TIMER_SET_VERB_RE = re.compile(r"\b(?:set|start|make|create|begin|add|put|need|want|get|new|another)\b")
# "turn off the lights when the timer ends" and "stop the music after the timer" are conditions, not cancellations.
_CONDITIONAL_RE = re.compile(r"\b(?:when|after|once|if|while|until|before|then)\b")
_TIMER_LABEL_BEFORE_RE = re.compile(r"\b([a-z][a-z0-9']*)\s+timers?\b")
_TIMER_LABEL_SKIP = {
    "the", "my", "a", "an", "this", "that", "current", "active", "all", "every", "any", "those", "these", "minute",
    "second", "hour", "set", "start", "make", "create", "new", "another", "quick", "short", "long", "countdown",
    "cancel", "stop", "clear", "delete", "remove", "dismiss", "of", "for", "me", "your",
}
_TIMER_CHECK_RE = re.compile(
    r"\b(?:how (?:much|long)(?: time)? (?:is |do i have )?(?:left|remaining)|time left|what timers|"
    r"(?:check|list|show|active)\s+(?:my\s+|the\s+)?(?:active\s+)?timers?|do i have any timers?|how many timers|"
    r"how many minutes (?:are )?left)\b"
)
_PLAYING = r"(?:this|the) (?:movie|film|show|episode|song|track|video)"
_MEDIA_LEFT_RE = re.compile(
    rf"^how (?:much|long|many minutes)\b.{{0,24}}\b(?:left|remaining)\b.{{0,20}}\b{_PLAYING}$|^how (?:much|long|many minutes)\b.{{0,24}}\b{_PLAYING} (?:(?:is|has|have) )?(?:left|remaining)$"
    rf"|^how long is {_PLAYING}$|^(?:when|what time) (?:does|will|is) {_PLAYING} (?:end|over|finish(?:ed)?|done|be over)$"
)
_ALARM_SET_RE = re.compile(
    r"\b(?:set\s+(?:an?\s+|the\s+|my\s+)?(?:\w+\s+)?alarm|wake\s+me(?:\s+up)?(?:\s+(?P<tod>in the (?:morning|evening|afternoon)))?|^alarm)\s+(?:for|at)\s+(.+)$"
)
# "set alarm 7am" and "set a 7 am alarm": the time follows "alarm" directly or sits between "a" and "alarm".
_ALARM_BARE_RE = re.compile(r"\bset\s+(?:an?\s+|the\s+|my\s+)?(?:\w+\s+)?alarm\s+(\d.*)$")
_ALARM_ADJ_RE = re.compile(r"\bset\s+an?\s+(.{1,30}?)\s+alarm\b(.*)$")
# "set an alarm in ten minutes", "wake me in 20 minutes"
_ALARM_IN_RE = re.compile(r"\b(?:set\s+(?:an?\s+)?alarm|wake\s+me(?:\s+up)?)\s+in\s+(.+)$")
# "add five minutes to the pasta timer"
_TIMER_EXTEND_RE = re.compile(r"^(?:add|give me|put|extend)\s+(.{1,40}?)\s+(?:to|onto|on)\s+(?:the\s+|my\s+)?(?:(?:[a-z0-9']+\s+){0,2})?timer\b")
_DAY_WORDS_RE = re.compile(
    r"\b(?:tomorrow|monday|tuesday|wednesday|thursday|friday|saturday|sunday|weekdays?|weekends?|every|next|week)\b"
)
_AMPM_RE = r"(?:\s*(?P<ap>[ap])\.?\s?m\b\.?)?"
_CLOCK_PAST_RE = re.compile(rf"\b(?P<n>half|quarter|\d{{1,2}})\s+(?P<dir>past|to)\s+(?P<h>\d{{1,2}}){_AMPM_RE}")
_CLOCK_HM_RE = re.compile(rf"\b(?P<h>\d{{1,2}})(?:(?::|\s+oh\s+|\s+)(?P<m>\d{{1,2}}))?(?:\s*o'?clock)?{_AMPM_RE}")
_SNOOZE_RE = re.compile(r"^\s*snooze(?:\s+(.+))?$")
# Anchored at the end too: "good morning, how did you sleep" is a greeting for the LLM, not a request for the briefing.
_BRIEFING_RE = re.compile(
    r"^\s*(?:good\s+(?:morning|afternoon|evening)|morning\s+briefing|daily\s+briefing|"
    r"brief\s+me(?:\s+in)?|(?:what'?s\s+)?my\s+(?:daily\s+)?briefing|"
    r"what'?s\s+(?:on\s+)?(?:for\s+)?today|what'?s\s+my\s+day(?:\s+look\s+like)?|"
    r"what(?:'s|\s+is)\s+on\s+my\s+(?:plate|agenda|schedule)(?:\s+(?:for\s+)?today)?|"
    r"what\s+am\s+i\s+doing\s+today)(?:\s+(?:torva|dorva))?\s*$"
)
_GOODNIGHT_RE = re.compile(r"^\s*(?:good\s*night|goodnight|i'?m\s+going\s+to\s+sleep|bedtime)\s*$")
_ANNOUNCE_RE = re.compile(
    r"^\s*(?:please\s+)?(?:announce|broadcast|make\s+an\s+announcement|tell\s+everyone)\b[:\s]*(.+)$"
)
# "why did you cancel the alarm" is a complaint, not a request to cancel one.
_WHY_RE = re.compile(
    r"(?:^|[.?!]\s+)(?:why(?! not\b)|how come|did (?:you|i|it)|who(?! cares\b))\b"
    r"|\b(?:why|how come) (?:did|would|have|has|do|does|are|was|were)\b"  # after "that is not what I asked," or "wait,"
)
_ALARM_CANCEL_RE = re.compile(r"\b(cancel|stop|clear|delete|remove)\b.{0,60}?\balarms?\b")
# "turn off the alarm" is only an alarm request when one is set; otherwise it may be a security panel for Home Assistant.
_ALARM_TURN_OFF_RE = re.compile(
    r"\b(?:turn off|switch off|shut off|dismiss|kill)\b.{0,60}?\balarms?\b|\bturn\s+(?:the\s+|my\s+)?alarms?\s+off\b"
)
_VOL_SET_RE = re.compile(r"\b(?:set\s+)?(?:the\s+)?(?:music\s+|sound\s+)?volume\s+(?:to\s+|at\s+|of\s+)?(\d{1,3})\s*(%|percent)?(?!\d)")
# "increase the volume by 20%", "turn it down 10", "turned down to 30": an amount, or a level to go to.
_VOL_WHAT = r"(?:it|(?:(?:the|my|your)\s+)?(?:(?:music|sound|audio|speaker)\s+)?volume|(?:the\s+)?(?:music|sound|audio))"
_VOL_MOVE_RE = re.compile(
    r"^(?:(?:can|could|would|will) you\s+)?(?:"
    rf"(?P<up>(?:increase|raise|boost)\s+{_VOL_WHAT}|turn(?:ed)?\s+(?:{_VOL_WHAT}\s+up|up(?:\s+{_VOL_WHAT})?)|volume\s+up)"
    rf"|(?P<down>(?:decrease|lower|reduce|drop)\s+{_VOL_WHAT}|turn(?:ed)?\s+(?:{_VOL_WHAT}\s+down|down(?:\s+{_VOL_WHAT})?)|volume\s+down)"
    r")\s+(?P<how>by\s+|to\s+|)(?P<n>\d{1,3})\s*(?:%|percent)?(?:\s+percent)?$"
)
# "turn up the heat" and "turn down the lights" are not volume requests.
_NOT_VOLUME = r"(?!\s+(?:the\s+)?(?:heat|heating|lights?|lamps?|temperature|thermostat|fan|ac|air|brightness|oven|stove|burner|tv)\b)"
_VOL_UP_RE = re.compile(
    rf"\b(volume\s+up|turn\s+(?:it\s+|the\s+(?:volume|music|sound|audio)\s+)?up{_NOT_VOLUME}|louder)\b"
)
_VOL_DOWN_RE = re.compile(
    rf"\b(volume\s+down|turn\s+(?:it\s+|the\s+(?:volume|music|sound|audio)\s+)?down{_NOT_VOLUME}|quieter|softer)\b"
)
_MIC_OFF_RE = re.compile(
    r"^(?:(?:can|could) you )?(?:please )?(?:(?:mute|turn off|switch off|disable) (?:the |your |my )?(?:mic|mike|microphone)"
    r"|turn (?:the |your |my )?(?:mic|mike|microphone) off)$"
)
# Only the speaker itself: "mute the tv" and "mute my microphone" are not the display's volume.
_MUTE_RE = re.compile(r"^(?:(?:can|could) you\s+)?(mute|unmute)(?:\s+(?:yourself|torva|it|the\s+(?:volume|sound|audio|music)|volume|sound))?$")
_VOL_MAX_RE = re.compile(
    r"\b(?:volume|turn it|turn the (?:volume|music|sound) |louder)\b.{0,20}\b(?:max|maximum|full|all the way up|as loud as)\b"
    r"|^(?:max(?:imum)?|full) volume$"
)
_VOL_MIN_RE = re.compile(r"\b(?:volume|turn it|turn the (?:volume|music|sound) )\b.{0,20}\b(?:min|minimum|all the way down)\b")

# Recipe controls must be checked before generic media "next".
_RECIPE_NEXT_RE = re.compile(r"\b(next\s+(?:step|instruction)|continue\s+recipe)\b|^(?:what'?s|what\s+is)\s+next$")
_RECIPE_BACK_RE = re.compile(r"\b(previous\s+step|go\s+back\s+(?:a\s+)?step|back\s+a\s+step)\b")
_RECIPE_REPEAT_RE = re.compile(r"\b(repeat\s+(?:that\s+)?(?:step|instruction)|say\s+that\s+again)\b")
# While a recipe is open and nothing is playing, the short words mean the recipe: "next", "back", "repeat that".
_RECIPE_SHORT_NEXT_RE = re.compile(r"^(?:next|continue|go on|keep going|ok next|done|i'?m done|ready)(?:\s+one)?$")
_RECIPE_SHORT_BACK_RE = re.compile(r"^(?:back|go back|previous|last one|before that)$")
_RECIPE_SHORT_REPEAT_RE = re.compile(r"^(?:repeat(?:\s+(?:that|it))?|again|say (?:it|that) again|what was that(?: step)?|what'?s the step)$")
_RECIPE_CANCEL_RE = re.compile(r"\b(stop|cancel|quit|end)\s+(?:the\s+)?recipe\b")
# Only an explicit recipe request starts a recipe. "make the lights blue", "start my day" and "make a reservation"
# used to match a bare make/start verb and open a recipe search; the LLM picks the recipes tool for "make lasagna".
_RECIPE_START_RE = re.compile(
    r"^(?:(?:can|could|would|will) you )?(?:start|begin|open|show)\s+(?:me\s+)?(?:a\s+|the\s+|my\s+)?recipe(?:\s+(?:for|of)\s+(.+))?$"
)
_RECIPE_QUERY_RE = re.compile(
    r"\b(?:recipes?\s+(?:for|of)|how\s+(?:do|can|should|would)\s+(?:i|we|you)\s+(?:make|cook|bake|prepare)|"
    r"how\s+to\s+(?:make|cook|bake|prepare))\s+(.+)"
)
_RECIPE_INGREDIENTS_RE = re.compile(
    r"^(?:what(?:'s|s| are| is)? (?:the |in the )?ingredients?(?: (?:do )?i need)?|what do i need|"
    r"(?:read|tell) me (?:the )?ingredients?|read (?:out )?the ingredients?|ingredients?(?: list)?)$"
)

# Media controls are whole-sentence commands. Matching "next" or "pause" anywhere hijacked "play next to me by
# Imagine Dragons", "when is my next appointment" and "ignore previous instructions".
_CTL_LEAD = r"^(?:(?:can|could|would|will) you\s+|go ahead and\s+|just\s+|now\s+)*"
# The display's own screen; "turn the lights up" stays with Home Assistant.
_SCREEN = r"(?:(?:the|your|this|my|torva'?s?|echo'?s?)\s+)*(?:screen|display)(?:'?s)?"
_BRIGHTNESS = rf"(?:{_SCREEN}\s+brightness|(?:(?:the|your|my)\s+)?brightness(?:\s+(?:of|on|for)\s+{_SCREEN})?)"
_BRIGHT_SET_RE = re.compile(
    rf"{_CTL_LEAD}(?:please\s+)?(?:(?:(?:set|turn|put|change|bring|raise|lower|increase|decrease|reduce)\s+(?:(?:up|down)\s+)?{_BRIGHTNESS}(?:\s+(?:up|down))?"
    rf"|dim\s+{_SCREEN})\s+(?:to|at)|{_BRIGHTNESS}(?:\s+(?:to|at))?)\s+(?:the\s+)?"
    r"(?P<level>\d{1,3}|max(?:imum)?|full|highest|half|low|lowest|min(?:imum)?)\s*(?:%|percent)?(?:\s+please)?$"
)
_BRIGHT_WORDS = {"max": 100, "maximum": 100, "full": 100, "highest": 100, "half": 50, "low": 25, "lowest": 15, "min": 15, "minimum": 15}
_BRIGHT_MOVE_RE = re.compile(
    rf"{_CTL_LEAD}(?:please\s+)?(?:(?P<up>(?:turn|bring)\s+(?:{_BRIGHTNESS}\s+up|up\s+{_BRIGHTNESS})|{_BRIGHTNESS}\s+up|(?:increase|raise|boost)\s+{_BRIGHTNESS}"
    rf"|brighten\s+(?:up\s+)?{_SCREEN}|(?:make\s+)?{_SCREEN}\s+(?:a\s+(?:little\s+)?(?:bit|little)\s+)?brighter|{_SCREEN}\s+is\s+too\s+(?:dark|dim))"
    rf"|(?:turn|bring)\s+(?:{_BRIGHTNESS}\s+down|down\s+{_BRIGHTNESS})|{_BRIGHTNESS}\s+down|(?:decrease|lower|reduce)\s+{_BRIGHTNESS}"
    rf"|dim\s+{_SCREEN}|(?:make\s+)?{_SCREEN}\s+(?:a\s+(?:little\s+)?(?:bit|little)\s+)?(?:dimmer|darker)|{_SCREEN}\s+is\s+too\s+bright)"
    r"(?:\s+(?:some|more|a\s+(?:little\s+)?(?:bit|little)))*(?:\s+(?:by\s+)?(?P<n>\d{1,3})\s*(?:%|percent)?)?(?:\s+please)?$"
)
_SCREEN_OFF_RE = re.compile(rf"{_CTL_LEAD}(?:please\s+)?(?:(?:turn|switch|shut)\s+(?:off\s+{_SCREEN}|{_SCREEN}\s+off)|{_SCREEN}\s+off)(?:\s+please)?$")
_SCREEN_ON_RE = re.compile(rf"{_CTL_LEAD}(?:please\s+)?(?:turn|switch)\s+(?:(?:back\s+)?on\s+{_SCREEN}|{_SCREEN}\s+(?:back\s+)?on)(?:\s+please)?$")
# The display as a device. Whole sentences only: "restart the song" and "the wifi password" belong to others.
_DEVICE = r"(?:(?:the|this|your|my)\s+)?(?:(?:amazon\s+)?echo(?:\s+show)?(?:\s+(?:5|five))?|device|tablet)"
_TORVA_APP = r"(?:(?:(?:the|this|your)\s+)?(?:torva\s+)?(?:app|kiosk|page)|torva|yourself|(?:the|this|your)\s+(?:screen|display))"
_WIFI = r"(?:(?:the|your|this|my)\s+)?(?:screen'?s?\s+|echo'?s?\s+)?wi\s?-?\s?fi(?:\s+(?:signal|connection|strength|signal\s+strength))?"
_DEVICE_END = r"(?:\s+(?:please|now|again|for me|right now))*$"
_LINK = rf"(?:{_WIFI}|(?:the|your)\s+(?:wi\s?-?\s?fi\s+)?connection)"
_LINK_WHEN = r"(?:\s+(?:lately|today|tonight|last night|overnight|(?:in|over)\s+the\s+(?:last|past)\s+(?:day|24\s+hours)))?"
_DEVICE_PHRASES: tuple[tuple[re.Pattern[str], dict[str, str]], ...] = (
    (re.compile(rf"{_CTL_LEAD}(?:please\s+)?(?:re\s?-?\s?(?:start|boot)\s+{_DEVICE}|re\s?-?\s?boot\s+(?:yourself|torva|(?:the|this|your)\s+(?:screen|display))){_DEVICE_END}"),
     {"action": "restart_device"}),
    (re.compile(rf"{_CTL_LEAD}(?:please\s+)?(?:re\s?-?\s?start|refresh|reload)\s+{_TORVA_APP}{_DEVICE_END}"), {"action": "restart_app"}),
    (re.compile(rf"{_CTL_LEAD}(?:please\s+)?(?:(?:update|upgrade)\s+(?:{_TORVA_APP}|{_DEVICE}(?:\s+app)?)|install\s+(?:the|that|your)\s+(?:app\s+)?update){_DEVICE_END}"),
     {"action": "update_app"}),
    (re.compile(rf"(?:how(?:'s|\s+is)\s+{_WIFI}(?:\s+doing)?|how\s+(?:strong|good|bad|weak)\s+is\s+{_WIFI}|what(?:'s|\s+is)\s+(?:the|your)\s+wi\s?-?\s?fi\s+(?:signal|strength|signal\s+strength)"
                rf"|is\s+(?:the|your)\s+wi\s?-?\s?fi(?:\s+signal)?\s+(?:ok|okay|good|bad|weak|strong|slow)|check\s+{_WIFI}){_DEVICE_END}"),
     {"action": "status", "about": "wifi"}),
    (re.compile(rf"(?:how(?:'s|\s+has)\s+{_LINK}\s+been(?:\s+doing)?|(?:did|has)\s+{_LINK}\s+(?:been\s+)?(?:drop|dropped|dropping|cut|cutting)(?:\s+(?:out|off))?"
                rf"|how\s+(?:often|many\s+times)\s+(?:did|has)\s+{_LINK}\s+(?:drop|dropped)(?:\s+(?:out|off))?){_LINK_WHEN}{_DEVICE_END}"),
     {"action": "status", "about": "wifi"}),
    (re.compile(rf"(?:(?:what|which)\s+(?:app\s+)?version\s+(?:are\s+you|is\s+(?:{_DEVICE}|{_TORVA_APP}))(?:\s+(?:running|on))*|are\s+you\s+up\s+to\s+date"
                rf"|is\s+(?:{_DEVICE}|{_TORVA_APP})\s+up\s+to\s+date|(?:is\s+there|do\s+you\s+have)\s+(?:an|any)\s+(?:app\s+)?updates?(?:\s+for\s+(?:you|{_DEVICE}|{_TORVA_APP}))?|check\s+for\s+(?:app\s+)?updates){_DEVICE_END}"),
     {"action": "status", "about": "version"}),
    (re.compile(rf"{_CTL_LEAD}(?:please\s+)?(?:(?:open|show(?:\s+me)?|go\s+to)\s+(?:the\s+)?(?:android|echo|tablet|device|system|wi\s?-?\s?fi)'?s?\s+settings|unlock\s+(?:{_DEVICE}|(?:the\s+)?kiosk)){_DEVICE_END}"),
     {"action": "unlock"}),
    (re.compile(rf"{_CTL_LEAD}(?:please\s+)?lock\s+(?:{_DEVICE}|(?:the\s+)?kiosk){_DEVICE_END}"), {"action": "lock"}),
)
_CTL_TAIL = r"(?:\s+(?:now|again|too|as well|for me|right now|a (?:bit|sec|second|moment)))*$"
_CTL_KIND = r"(?:track|song|one|episode|video|tune)"
_CTL_OBJ = (
    r"(?:\s+(?:(?:the|this|that|my)\s+)?(?:music|media|playback|song|songs|track|tracks|tune|video|movie|film|"
    r"episode|audio|show|it|one|playing)|\s+(?:this|that))?"
)
_MEDIA_PAUSE_RE = re.compile(rf"{_CTL_LEAD}pause{_CTL_OBJ}{_CTL_TAIL}")
_MEDIA_RESUME_RE = re.compile(
    rf"{_CTL_LEAD}(?:resume|unpause|un pause|continue|keep going|carry on|keep playing)(?:\s+playing)?{_CTL_OBJ}{_CTL_TAIL}"
)
_MEDIA_NEXT_COUNT_RE = re.compile(
    rf"{_CTL_LEAD}skip(?:\s+(?:ahead|forward))?(?:\s+(?:the\s+)?next)?\s+(?P<n>\d{{1,2}})(?:\s+{_CTL_KIND}s?)?{_CTL_TAIL}"
)
_MEDIA_NEXT_RE = re.compile(
    rf"{_CTL_LEAD}(?:(?:skip|next)(?:\s+(?:to\s+)?(?:the\s+)?(?:next\s+)?{_CTL_KIND})?"
    rf"|(?:play|go to|skip to|put on)\s+(?:the\s+)?next(?:\s+{_CTL_KIND})?"
    rf"|skip\s+(?:this|that)(?:\s+{_CTL_KIND})?){_CTL_TAIL}"
)
_MEDIA_PREV_RE = re.compile(
    rf"{_CTL_LEAD}(?:(?:previous|prev)(?:\s+{_CTL_KIND})?|last\s+(?:track|song|tune)"
    rf"|go back(?:\s+(?:to\s+)?(?:the\s+)?(?:(?:previous|last)\s+)?{_CTL_KIND})?"
    rf"|(?:play|go to|skip to|put on)\s+(?:the\s+)?(?:previous|last)(?:\s+{_CTL_KIND})?){_CTL_TAIL}"
)

# Local tool fast paths
_WEATHER_RE = re.compile(
    r"\b(weather|forecast|temperature outside|how hot is it|how cold is it|will it (?:rain|snow)|rain today|snow today|"
    r"is it (?:going to|gonna) (?:rain|snow)|what'?s the temperature(?: outside| today| now)?|what'?s it like outside|"
    r"do i need an? (?:umbrella|jacket|coat))\b"
)
# "drive" and "route" need a destination marker: "drive safe", "my drive was awful" and "take a route through the
# mountains" are not requests for directions.
_DIRECTIONS_RE = re.compile(
    r"\b(?:directions?|route|eta)\s+(?:to|for)\s+(.+)|\bnavigate\s+(?:me\s+)?(?:to\s+)?(.+)"
    r"|\b(?:drive|walk|cycle|bike)\s+(?:me\s+)?to\s+(.+)|\bdirections?\s+(home)$"
)
# "take me to the airport", "drive me home". "to" is required unless the place is just "home", so "get me a coffee"
# never becomes a route.
_NAV_TAKE_RE = re.compile(r"\b(?:take me|bring me|get me|drive me|head)\s+(?:to\s+(.+)|(home))\b")
_NAV_TAKE_SKIP_RE = re.compile(r"^(?:my\s+)?(?:home\s*page|homepage|home\s*screen)\b")
_DIRECTIONS_FROM_RE = re.compile(r"\bhow far (?:away )?is (.{1,80}?) from (?:here|home|my location)\b")
_DIRECTIONS_ETA_RE = re.compile(
    r"\bhow long (?:does it take )?(?:me )?to (?:drive|get|go|walk|ride) (?:to )?(.+)|\bhow far is it to (.+)"
    r"|^(?:tell me )?how (?:do|can|would|should) (?:i|we) get to (?!sleep\b|bed\b|know\b|(?:the |my |your )?(?:next|settings?|menu|home ?screen|bottom|end|top|photos?|pictures?|calendar|lists?|music|lights?|level|alarms?|timers?|fall asleep)\b)(.+)"
    r"|^(?:(?:how|what)(?:'?s| is)(?: the)?|is there(?: any| a lot of| much)?|check(?: the)?|any) traffic (?:like )?(?:on the way |on the road |going )?to (?!be\b)(.+)"
)
# "stop the movie", "turn off the music", "stop playing". Anchored to the whole sentence so
# "turn off the kitchen lights and show me the weather" never matches; a bare "stop" stays a barge-in.
_MEDIA_STOP_ITEM = r"(?:music|movie|film|video|songs?|tracks?|playback|audio|media|show|jellyfin)"
_MEDIA_STOP_RE = re.compile(
    rf"{_CTL_LEAD}(?:"
    rf"(?:stop|end|quit|turn\s+off|shut\s+off)\s+(?:(?:the|this|that|my)\s+)?{_MEDIA_STOP_ITEM}"
    rf"|(?:turn|shut)\s+(?:(?:the|this|that|my)\s+)?{_MEDIA_STOP_ITEM}\s+off"
    rf"|stop\s+playing(?:\s+(?:(?:the|this|that|my)\s+)?{_MEDIA_STOP_ITEM})?"
    rf"){_CTL_TAIL}"
)
_MUSIC_SHUFFLE_RE = re.compile(
    r"\b(?:shuffle|put on|turn on|listen to|i (?:want|wanna|would like) to (?:hear|listen to)|start)\s+(?:some\s+|my\s+|the\s+|a\s+)?"
    r"(?:random\s+)?(?:music|songs?|tunes|something|anything|my\s+library)\b"
)
# "play" opens the sentence (after a polite lead-in). "how do I play chess" and "what does the play button do"
# used to start a search for "play chess" in Jellyfin.
_MUSIC_PLAY_RE = re.compile(
    r"^(?:(?:please|can you|could you|would you|will you|i want you to|i'd like you to|go ahead and|just|now|actually)\s+)*"
    r"(?P<p>(?:start|begin)\s+playing|play)\s+(?:some\s+|the\s+)?(?:music|song|songs|album|artist)?\s*(.*)"
)
_NOT_MUSIC_RE = re.compile(
    r"^(?:(?:a|the|some)\s+)?(?:games?|chess|checkers|trivia|quiz|poker|cards|hide and seek|twenty questions|20 questions|"
    r"truth or dare|tic tac toe|hangman|dead|along|around|with)\b"
)
# "play the song from the start", "start it over", "restart this song", "play that again": the current or last
# track, never a search for the words "from the start".
_MUSIC_RESTART_RE = re.compile(
    r"^(?:please\s+|can you\s+|could you\s+|hey\s+)*(?:"
    r"(?:play|start|put on|run)\s+(?:the\s+|this\s+|that\s+|it\s+)?(?:song\s+|track\s+|one\s+)?(?:it\s+|that\s+|this\s+)?"
    r"(?:from\s+(?:the\s+)?(?:start|beginning|top)|again|over|from scratch)"
    r"|(?:restart|replay|rewind)\s+(?:the\s+|this\s+|that\s+|it\b)?\s*(?:song|track|one|music)?"
    r"|start\s+(?:the\s+|this\s+|that\s+)?(?:song\s+|track\s+)?(?:it\s+)?over"
    r")(?:\s+please)?$"
)
# The same request through a garbled lead-in ("he drove to play that song from the start"): still a restart.
_MUSIC_RESTART_GARBLED_RE = re.compile(
    r"^(?:[a-z']+\s+){1,4}(?:to\s+)?play\s+(?:this|that)\s+(?:song|track)\s+from\s+the\s+(?:start|beginning|top)$"
)
# Queue control for the display's player ("what's next", "play X next", "add X to the queue", "shuffle", "repeat on").
_QUEUE_ASK_RE = re.compile(
    r"^(?:(?:can|could) you\s+)?(?:tell me\s+)?(?:what'?s|what is|whats|what (?:song|track) is|which (?:song|track) is)\s+"
    r"(?:the\s+)?(?:up\s+next|next(?:\s+(?:song|track|up))?|coming\s+up(?:\s+next)?|in\s+the\s+queue)$"
)
_QUEUE_ASK_BARE = {"what's next", "what is next", "whats next"}
_QUEUE_NEXT_RE = re.compile(
    r"^(?:please\s+)?(?:(?:play|queue(?:\s+up)?|put\s+on)\s+(?:next\s+)?(.+?)\s+next|play\s+next\s+(.+))$"
)
_QUEUE_ADD_RE = re.compile(
    r"^(?:please\s+)?(?:add|put|queue(?:\s+up)?)\s+(.+?)\s+(?:to|on|onto|in)\s+(?:the\s+|my\s+)?(?:music\s+)?(?:queue|up\s+next)$"
)
_QUEUE_NOT_TITLE = frozenset({"the", "a", "an", "song", "track", "one", "music", "it", "this", "that", "episode"})
_QUEUE_SHUFFLE_RE = re.compile(
    r"^(?:please\s+)?(?:shuffle(?:\s+(?:it|this|them|the\s+(?:queue|playlist|rest)|my\s+queue|the\s+rest))?"
    r"|(?:turn|switch)\s+(?:on\s+)?shuffle(?:\s+on)?)$"
)
_QUEUE_REPEAT_RE = re.compile(
    r"^(?:please\s+)?(?:(?:turn|switch|set)\s+repeat\s+(on|off)|(?:turn|switch)\s+(on|off)\s+repeat|repeat\s+(on|off)"
    r"|(repeat|loop)\s+(?:this|the|that)\s+(?:song|track|one)|(?:play|put|keep)\s+(?:it|this|that)(?:\s+(?:song|track))?\s+on\s+(?P<it>repeat|loop)|(repeat|loop)\s+(?:the\s+)?(?:queue|playlist|album|all)"
    r"|stop\s+repeating)$"
)
# "something upbeat": a mood with no verb in front of it.
_MUSIC_MOOD_RE = re.compile(
    r"^something\s+(?:that(?:'s|\s+is|\s+sounds)?\s+)?(upbeat|chill|chilled|relaxing|relaxed|calm|happy|energetic|party|focus|sleepy)$"
)
_MUSIC_LYRICS_RE = re.compile(r"\b(?:lyrics|the words (?:to|of|for) (?:this|that) (?:song|track))\b")
_MUSIC_NOW_RE = re.compile(r"\b(what'?s playing|what is playing|now playing|what song is this|current music)\b|^who(?:'?s| is)? (?:sings?|singing) (?:this|it)(?: song)?$")
_MUSIC_CARD_RE = re.compile(
    rf"{_CTL_LEAD}(?:"
    r"(?:show|display|open|view|bring\s+up|pull\s+up)(?:\s+me)?\s+(?:(?:the|my|this)\s+)?"
    r"(?:album\s+art(?:work)?|album\s+cover|cover(?:\s+art)?|now\s+playing(?:\s+(?:card|screen|view))?|what(?:'s|\s+is)\s+playing|music\s+(?:card|player|screen|view))"
    r"|why\s+can'?t\s+i\s+see\s+(?:the\s+)?(?:album\s+art(?:work)?|album\s+cover|cover(?:\s+art)?|what(?:'s|\s+is)\s+playing|the\s+music(?:\s+card)?)"
    r")(?:\s+(?:please|right\s+now|now))?$"
)
_MUSIC_SEARCH_RE = re.compile(r"\b(?:search|find)\s+(?:for\s+)?(?:music|songs?|album)\s+(?:for\s+)?(.+)")
_SEARCH_RE = re.compile(r"\b(?:search(?:\s+the\s+web)?\s+for|look\s+up|google|wikipedia)\s+(.+)", re.I)
# These run on the sentence as Whisper wrote it ("Add milk to the shopping list."), so they are case-insensitive.
_LIST_ADD_RE = re.compile(
    r"\b(?:add|put)\s+(.{1,100}?)\s+(?:to|on)\s+(?:my\s+|the\s+)?(grocery|groceries|shopping|shopping\s+list|list)\b", re.I
)
_LIST_CHECK_RE = re.compile(
    r"\b(?:check|mark|tick)\s+(?:off\s+)?(.{1,100}?)(?:\s+off)?\s+on\s+(?:my\s+|the\s+)?(?:grocery|shopping)?\s*list\b", re.I
)
_LIST_REMOVE_RE = re.compile(
    r"\b(?:remove|delete|take|cross)\s+(.{1,100}?)\s+(?:from|off)\s+(?:of\s+)?(?:my\s+|the\s+)?(?:grocery|groceries|shopping)?\s*list\b", re.I
)
_LIST_WORD = r"(?:(?:my|the) )?(?:(?:grocery|groceries|shopping) )?list"
_LIST_HAS_RE = re.compile(
    rf"^(?:(?:is|are) (?:there )?(.{{1,60}}?) (?:already )?on {_LIST_WORD}(?: already)?|(?:do i have|did i (?:add|put)) (.{{1,60}}?) on {_LIST_WORD})$"
)
_LIST_CLEAR_RE = re.compile(
    rf"^(?:please )?(?:clear|empty|wipe|erase|delete everything (?:on|from)|clear off|clear everything (?:on|off|from)) (?P<done>(?:the )?(?:checked|completed|done|finished) (?:items |things )?(?:from |on |off )?)?{_LIST_WORD}$"
)
_LIST_CHECK_OFF_RE = re.compile(r"^(?:please )?(?:check|cross|tick|mark) off (?!that\b|it\b|this\b|the list\b)(?:the )?([a-z][a-z0-9' ]{1,40})$")
_LIST_SHOW_RE = re.compile(r"\b(what(?:'?s|\s+is)\s+on|show|read|check)\s+(?:me\s+)?(?:my\s+|the\s+)?(grocery|groceries|shopping)?\s*list\b")
_REMINDER_ADD_RE = re.compile(r"\b(?:remind me|(?:set|add|create|make)(?: me)? an? reminder)\s+(?:to\s+|about\s+)?(.+)")
_REMINDER_FIRST_RE = re.compile(
    r"^(?:(?:can|could|would|will) you )?(?:remind me|(?:set|add|create|make)(?: me)? an? reminder)\s+(?:to\s+|about\s+)?(.+)"
)
_NOTE_RE = re.compile(
    r"^(?:please )?(?:(?:make|take|write|add) (?:me )?a note(?: (?:to|that|saying|of))?|note to self|write (?:this )?down(?: that)?)(?: i (?:need|have) to)? (?!and\b|on\b|in\b|to my\b)(\w+ .{2,100})$"
)
_REMINDER_SHOW_RE = re.compile(
    r"\b(what (?:are|were) my reminders|what reminders (?:do i have|are there|have i got)|do i have any reminders|(?:list|read)(?: me)? my reminders"
    r"|show (?:me )?(?:my )?reminders|check reminders|what'?s on my reminders|what notes (?:do i have|are there)|(?:read|show)(?: me)? my notes)\b"
)
_HOME_CONTROL_RE = re.compile(
    r"^(?:please\s+)?(turn|switch|set|lock|unlock|open|close)\s+(.+)$"
)
# Machines you can ask about by name: the ones in HOMELAB_NODES, plus what anybody would say.
_MACHINES = "|".join(
    ["(?:(?:my|the) )?(?:server|nas|homelab)"]
    + [re.escape(str(n["name"]).lower()) for n in ((load_runtime_config().get("tools") or {}).get("homelab") or {}).get("nodes") or []]
)
_HOME_STATUS_RE = re.compile(
    rf"\b((?:home|homelab|smart home|nodes?|services?)\s+(?:status|health)|is\s+(?:{_MACHINES})\s+(?:up|online))\b"
)
_GPU_NOUN = r"(?:status|usage|utili[sz]ation|monitor|stats?|screen|page|vram|memory|temperature|temps?)"
_GPU_RE = re.compile(
    rf"{_CTL_LEAD}(?:"
    r"(?:show|display|open|view|check|make|build|create|give|pull\s+up|bring\s+up)(?:\s+me)?\s+"
    rf"(?:(?:a|the|my|live|server(?:'?s)?)\s+)*gpu(?:\s+{_GPU_NOUN})*"
    r"|how(?:\s+is|'?s)\s+(?:(?:the|my|server(?:'?s)?)\s+)*gpu(?:\s+doing)?"
    rf"|(?:(?:the|my|server(?:'?s)?)\s+)*gpu(?:\s+{_GPU_NOUN})+"
    r")(?:\s+(?:for|on|of)\s+(?:(?:my\s+|the\s+)?server|me))*(?:\s+(?:please|right\s+now|now))?$"
)
_HOME_SERVERS_RE = re.compile(
    rf"{_CTL_LEAD}(?:"
    r"(?:show|display|open|view|check|pull\s+up|bring\s+up)(?:\s+me)?\s+(?:(?:a|the|my)\s+)?"
    r"(?:(?:page|screen|view|dashboard)\s+(?:that\s+shows?|for|with|of)\s+(?:my\s+|the\s+)?)?"
    r"(?:(?:servers?|homelab|cluster|nodes?)\s+(?:stats?|statistics|utilization|usage|metrics|status|health|dashboards?|pages?)"
    r"|(?:dashboards?|stats?|statistics|utilization|metrics)\s+(?:for|of)\s+(?:my\s+|the\s+)?(?:servers?|homelab|cluster|nodes?)"
    r"|utilization)"
    r"|how\s+(?:are|is|'s)\s+(?:my|the)\s+(?:servers?|homelab|cluster|nodes?)(?:\s+(?:doing|holding\s+up|running|looking))?"
    r"|(?:servers?|homelab)\s+(?:stats?|utilization|dashboards?)"
    r")(?:\s+(?:please|right\s+now|now))?$"
)
_HOME_DEVICE_RE = re.compile(r"\b(turn\s+(?:on|off)|switch\s+(?:on|off)|lights?\s+(?:on|off)|lock|unlock)\b")
_WAKEWORD_RE = re.compile(
    r"\b(change|train|enroll|set\s+up|create|retrain)\b.{0,40}\bwake\s*(?:word|phrase)\b|\bwhat'?s my wake (?:word|phrase)\b"
)
_REMINDER_DELETE_RE = re.compile(
    r"^(?:(?:can|could|would) you )?(?:please )?(?:delete|cancel|remove|forget|clear|drop) (?:my |the |that )?"
    r"(?:reminder (?P<a>(?:to|about|for) .+)|(?!all\b|every)(?P<b>(?!reminders?\b)[a-z0-9' ]{2,40}?) reminder)$"
)
_REMINDER_CLEAR_RE = re.compile(
    r"^(?:(?:can|could|would) you )?(?:please )?(?:(?:delete|cancel|remove|clear|erase) (?:out )?(?:all (?:of )?)?(?:my |the )?reminders"
    r"|get rid of (?:all (?:of )?)?(?:my |the )?reminders)$"
)
_LATER_CANCEL_RE = re.compile(
    r"^(?:please )?(?:cancel|stop|delete|remove|turn off) (?:the |my |that )?(?:(?P<sleep>sleep timer)|scheduled (?:command|action|thing)s?|what(?:'s| is) scheduled)$"
)
_LATER_LIST_RE = re.compile(
    r"^(?:(?:tell me )?what(?:'s| is| do you have| you have| have you got)? (?:scheduled|coming up later|planned to do(?: later)?|planned for later)"
    r"|what are you going to do later|is (?:the|a|my) sleep timer (?:on|set|running)"
    r"|how (?:long|much)(?: time)?(?: is)? (?:left )?on (?:the|my) sleep timer)$"
)
# Words that mean a "turn/set/open ..." sentence is about something other than a Home Assistant device.
_NOT_HOME_RE = re.compile(
    r"\b(?:timers?|alarms?|reminders?|volume|countdown|recipes?|playlist|songs?|music|spotify|calendar|wake\s*word|wake\s*phrase)\b"
)
# "is the garage door open", "are the lights on": questions, not commands.
_QUESTION_LEAD_RE = re.compile(r"^(?:is|are|was|were|am|does|did|do|has|have|what|what's|whats|which|who|why|when|where|how)\b")
# Negated action sentences go to the LLM rather than risking the wrong fast-path command.
_NEGATED_ACTION_RE = re.compile(r"\b(?:don'?t|do\s+not|didn'?t|did\s+not|never)\b")
# "I've set an alarm for 6:30" is a report, often the display's own voice coming back through the microphone.
_ALREADY_SET_RE = re.compile(r"^(?:i|we|you)(?:(?:'ve| have)(?: already| just)?| already| just) (?:set|started|cancelled|canceled)\b")
_TODAY_WORDS = {"today", "tonight", "now", "outside", "right now", "morning", "afternoon", "evening", "later", "later today"}
# Other ways to ask "will it rain": "what's the chance of snow", "tell me whether or not it's going to rain".
_WEATHER_CHANCE_RE = re.compile(
    r"^(?:(?:what(?:'?s| is| are)|is there) (?:the |any |a )?(?:chances?|odds) (?:of|that) (?:it(?:'?s|'?ll| will)? )?(?:going to |gonna )?"
    r"|(?:(?:can|could|would|will) you )?tell me (?:if|whether(?: or not)?) (?:it'?s|it is|it will|it'?ll) (?:going to |gonna )?)"
    r"(?P<wet>rain|snow)(?:ing|s)?\b"
)
_WEATHER_ASK_RE = re.compile(
    r"^(?:(?P<umbrella>(?:do|will|should) (?:i|we) (?:need|take|bring|want|carry|pack)(?: to (?:take|bring|carry))? (?:an? |my |the )?umbrella)"
    r"|(?P<jacket>(?:do|will|should) (?:i|we) (?:need|take|bring|wear|want)(?: to (?:take|bring|wear))? (?:an? |my |the )?(?:jacket|coat|sweater|hoodie))"
    r"|(?P<rain>(?:is it|will it)(?: (?:going to|gonna))? (?:be raining|be rainy|rain))"
    r"|(?P<snow>(?:is it|will it)(?: (?:going to|gonna))? (?:be snowing|be snowy|snow)))"
    r"(?: (?:for )?(?P<day>today|tonight|tomorrow|now|right now|outside|later|later today|this (?:morning|afternoon|evening)"
    r"|(?:this |the |over the )?weekend|(?:on )?(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)))?$"
)
_WEATHER_DAY = r"today|tonight|tomorrow|(?:this |the )?weekend|(?:on )?(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
_WEATHER_ONE_DAY_RE = re.compile(rf"(?<!next )(?<!last )\b(?P<day>{_WEATHER_DAY})$")
# "is it cold out", "how hot will it get tomorrow", "what's the high today": the day's numbers answer all of them.
_WEATHER_FEEL_RE = re.compile(
    r"^(?:(?:is it|will it be|is it (?:going to|gonna) be) (?:(?P<now>raining|snowing|sunny|windy|cloudy|humid|foggy)|cold|hot|warm|chilly|freezing|nice)"
    r"|how (?:hot|cold|warm|chilly|windy) (?:is it|will it|is it (?:going to|gonna))(?: (?:be|get))?"
    r"|what(?:'?s| is| will)(?: be)? the (?:high|low|high and low)(?: temperature| temp)?(?: be)?)"
    rf"(?: (?P<out>out(?:side)?|right now))?(?: (?:for )?(?P<day>{_WEATHER_DAY}))?$"
)
_UV_RE = re.compile(
    r"^(?:(?:what(?:'?s| is)|how(?:'?s| is| high is)) the (?:uv|u v)(?: index| level)?|(?:do|will|should) (?:i|we) (?:need|wear|use|put on) (?:any )?(?:sunscreen|sun ?block))(?: today| tomorrow| right now)?$"
)
_AIR_RE = re.compile(
    r"^(?:(?:what(?:'?s| is)|how(?:'?s| is)|how bad is|check) the (?:air(?: quality)?(?: index)?|aqi|pollution|inversion|smog)(?: like)?|is the air (?:bad|good|ok|okay|clean|safe|unhealthy)|is there an inversion)"
    r"(?: (?:outside|today|right now|out there))*$"
)
_SUN_TIME_RE = re.compile(
    r"^(?:when|what time)(?: is|'?s| does| will)? (?:the )?(?P<sun>sunset|sunrise|sun (?:sets?|goes down|go down|rises?|comes? up))"
    r"(?: (?P<day>today|tonight|tomorrow))?$"
)
# Indoor rooms or days beyond tomorrow belong to Home Assistant / the LLM rather than current outdoor weather.
_WEATHER_ROOM_RE = re.compile(
    r"\b(?:living\s+room|bed\s*room|master\s+bedroom|guest\s+room|kitchen|bath\s*room|dining\s+room|"
    r"family\s+room|laundry\s+room|utility\s+room|office|study|garage|basement|attic|hallway|nursery|den|patio|porch|shed|barn|shop"
    r"|inside|indoors|in\s+here|in\s+the\s+house|in\s+this\s+room)\b"
)
_WEATHER_SPAN_RE = re.compile(
    r"\b(?:(?:next|coming|following)\s+(?:(?P<n>\d+|few|couple(?:\s+of)?)\s+)?(?:days?|week)|this\s+week|the\s+week|(?P<n2>\d+)[\s-]day(?:s)?\s+forecast|weekly\s+forecast)\b"
)
_WHITE_CHRISTMAS_RE = re.compile(r"\bwhite\s+christmas\b")
_WEATHER_FUTURE_DAY_RE = re.compile(
    r"\b(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
    r"next\s+(?:week|weekend|month|monday|tuesday|wednesday|thursday|friday|saturday|sunday)|"
    r"this\s+(?:weekend|week)|day\s+after\s+tomorrow|in\s+\d+\s+days?)\b"
)
# "open"/"close" only make sense for physical things; "open spotify" is an app request for the capability harness.
_OPENABLE_RE = re.compile(r"\b(?:doors?|garage|blinds?|curtains?|shades?|gates?|windows?|covers?|shutters?|lid|vents?)\b")
# "energy drink" and "I have no energy" are not the energy card; only the bare card name is.
_ENERGY_RE = re.compile(
    r"^(?:(?:the|my|home)\s+)*(?:energy|power\s+usage|system\s+status|telemetry)(?:\s+(?:usage|card|stats|dashboard|view|screen))?$"
)
# "weather for tomorrow" and "weather in the morning" name a time, not a place to geocode.
_WEATHER_NOT_PLACE_RE = re.compile(
    r"^(?:today|tomorrow|tonight|now|right now|outside|here|home|me|a bit|this (?:week|weekend|morning|afternoon|evening)|"
    r"the (?:morning|afternoon|evening|weekend|week|day|next (?:few )?days?)|next (?:week|weekend)|"
    r"monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b"
)


_PAUSE_IT_RE = re.compile(r"(?:please )?pause(?: (?:it|that|this))?(?: please)?")


def _music_playing() -> bool:
    from server.local_player import PLAYER

    return bool(PLAYER.active)


def recipes_active() -> bool:
    """True while a recipe is open (so "say that again" and "what are the ingredients" mean the recipe)."""
    from server.tools import recipes

    return recipes.active_session() is not None


_MY_PHOTOS_RE = re.compile(r"^(?:please )?(?:(?:show|display|play|open|see)(?: me)?|(?:how (?:do|can) i|let me|can i) (?:get to|see|look at)) (?:my|our|the family|family) (?:family )?(?:photos?|pictures?|pics)(?: slideshow| album)?$")
_SPEECH_PACE_RE = re.compile(
    r"^(?:(?:can|could) you )?(?:please )?(?:(?:talk|speak) (?:a (?:little|bit|little bit|lot) )?(?:slower|faster|quicker|more (?:slowly|quickly))"
    r"|slow down(?: when you (?:talk|speak))?|(?:you(?:'?re| are) )?(?:talking|speaking) too (?:fast|slow|slowly|quickly)|you (?:talk|speak) too (?:fast|slow|slowly|quickly))(?: please)?$"
)
_SLIDESHOW_RE = re.compile(
    r"\b(?:start|show|play|launch|open|display)(?:\s+me)?(?:\s+(?:the|a|my))?\s*"
    r"(?:slideshow|nature\s+(?:photos?|pictures?|wallpapers?)|ambient\s+(?:photos?|mode)?)\b"
    r"|\b(?:slideshow|nature\s+(?:photos?|pictures?|wallpapers?))\b"
)
_APP_HOME_RE = re.compile(
    r"^(?:please\s+|hey\s+torva\s+|torva\s+)?"
    r"(?:take\s+me\s+(?:back\s+)?to\s+(?:my\s+|the\s+)?home(?:\s*page|\s*screen)?|"
    r"go\s+(?:back\s+)?(?:to\s+(?:my\s+|the\s+|your\s+)?)?home(?:\s*page|\s*screen)?|home\s*screen|exit\s+(?:the\s+|this\s+)?app|"
    r"close\s+(?:the\s+|this\s+)?app)(?:\s+please)?$"
)
# "stop the movie and go to my home page"; Whisper writes "movie" as "moving" often enough to accept it.
_STOP_AND_RE = re.compile(
    r"^(?:please\s+)?(?:stop|close|turn\s+off|exit)\s+(?:the\s+|this\s+|my\s+)?(?:movie|moving|video|show|music|song)"
    r"\s*,?\s+(?:and\s+)?(?:then\s+)?(.+)$"
)
_DISPLAY_NIGHT_OFF_RE = re.compile(
    rf"{_CTL_LEAD}(?:"
    r"(?:end|stop|turn\s+off|switch\s+off|shut\s+off|exit|leave|quit|disable)\s+(?:the\s+|your\s+|my\s+)?night\s+mode"
    r"|turn\s+(?:the\s+|your\s+|my\s+)?night\s+mode\s+off"
    r"|night\s+mode\s+off"
    r"|go\s+(?:back\s+)?to\s+day\s+mode"
    r")$"
)
_DISPLAY_NIGHT_ON_RE = re.compile(
    rf"{_CTL_LEAD}(?:"
    r"(?:turn\s+on|switch\s+on|start|enable|enter|activate)\s+(?:the\s+|your\s+|my\s+)?night\s+mode"
    r"|turn\s+(?:the\s+|your\s+|my\s+)?night\s+mode\s+on"
    r"|switch\s+to\s+night\s+mode"
    r"|night\s+mode\s+on"
    r")$"
)
# "Don't let timers fill the screen" / "timers can fill the screen again".
_TIMERS_SMALL_RE = re.compile(
    r"^(?:please )?(?:(?:don'?t|do not|stop) (?:let |make |making |letting |show |showing )?(?:the |my )?timers? (?:from )?"
    r"(?:fill|filling|take over|taking over|cover|covering|go|going|full|on)\b.*"
    r"|(?:keep|make|show) (?:the |my )?timers? (?:small|smaller|little)|small timers)$"
)
_TIMERS_FULL_RE = re.compile(
    r"^(?:please )?(?:(?:let |make |show )?(?:the |my )?timers? (?:can )?(?:fill the (?:whole )?screen|(?:go )?full ?screen|big|bigger)(?: again)?"
    r"|(?:big|full ?screen) timers)$"
)
_VIDEO_FILL_RE = re.compile(
    rf"{_CTL_LEAD}(?:(?:make|turn|put)\s+(?:it|this|that|the\s+(?:movie|video|show|film|picture))\s+(?:go\s+)?(?:in\s+|to\s+|on\s+)?full\s*screen"
    r"|full\s*screen(?:\s+(?:it|this|that|please|mode|the\s+(?:movie|video|show|film|picture)))?|(?:fill|zoom to fill)\s+the\s+(?:whole\s+)?screen)$"
)
_VIDEO_FIT_RE = re.compile(
    rf"{_CTL_LEAD}(?:show\s+the\s+whole\s+(?:picture|movie|video)|fit\s+(?:it\s+)?(?:to\s+)?the\s+screen|(?:un|exit |leave |stop |no )full\s*screen(?:\s+it)?"
    r"|stop\s+(?:cropping|cutting\s+off)\s+the\s+(?:movie|video|picture))$"
)
_CALENDAR_RE = re.compile(
    r"^(?:(?:what(?:'s|s| is)|show(?: me)?|read|check|open|pull up)\s+(?:on\s+|up\s+on\s+)?(?:my|the|our)\s+(?:calendar|schedule|agenda)"
    r"|(?:do i have|is there) anything on (?:my|the) (?:calendar|schedule))(?:\s+(?:for\s+)?(?P<when>today|tomorrow|this week|the week|next))?$"
    r"|^(?:(?:what(?:'s|s| is) (?:on )?my (?:calendar|schedule)|what(?:'s| do i have| am i doing|'s going on)|do i have (?:any plans|anything(?: going on)?)|(?:am i|are we) (?:free|busy))"
    r"(?: like)?) (?:on |for )?(?:this )?(?P<day>(?:mon|tues|wednes|thurs|fri|satur|sun)day)$"
)
_CALENDAR_ADD_RE = re.compile(
    r"^(?:(?:can|could|would|will) you\s+)?(?:add|put)\s+(?P<title>.{1,80}?)\s+(?:to|on|in)\s+(?:my|the|our)\s+(?:calendar|schedule)"
    r"(?:\s+(?P<due>.+))?$"
)
_MENU_RE = re.compile(rf"{_CTL_LEAD}(?:open|show|bring up|pull up)(?: me)? (?:the |your )?(?:menu|settings|controls)(?: please)?$")
_ALARM_LIST_RE = re.compile(
    r"^(?:(?:what|when|which|how many)\b.*\balarms?\b.*|(?:list|read|tell me|show|show me|open|pull up)\b.{0,20}\balarms?\b.{0,20}|do i have (?:any|an) .*alarms?\b.*)$"
)
_ALARM_OTHERS_RE = re.compile(r"^(?:and )?(?:what|when)\b.{0,30}\b(?:others?|rest)\b.{0,20}$")
_DISPLAY_CLOSE_RE = re.compile(
    rf"{_CTL_LEAD}(?:"
    r"(?:close|exit|leave|dismiss|hide)\s+(?:the\s+|this\s+|that\s+|my\s+)?"
    r"(?:home\s*assistant|jelly\s*fin|immich|plex|youtube|netflix|spotify|browser|web|app|card|overlay|window|view)"
    r"(?:\s+(?:page|screen|view|window|app|card|dashboard))?"
    r"|(?:close|exit|leave|dismiss|hide)\s+(?:the\s+|this\s+|that\s+|my\s+)?(?:page|screen|view|window|card|overlay)"
    r"|go\s+(?:back\s+)?(?:to|into)\s+(?:(?:the\s+|your\s+|my\s+)?(?:torva(?:\s+(?:app|page|screen|home))?|(?:main|own)\s+(?:page|screen|app))|your\s+(?:page|screen|app|home))"
    r"(?:\s+and\s+(?:close|exit|leave|dismiss|hide)\b.{0,60})?"
    r")$"
)


@dataclass
class RouteResult:
    """Structured result from the deterministic fast router."""

    intent: str
    reply: str
    abort: bool = False
    device_action: dict[str, Any] | None = None
    telemetry: dict[str, Any] | None = None
    timers_changed: bool = False
    media_command: str | None = None
    tool_call: dict[str, Any] | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def _each_timer(active: list[dict[str, Any]], most: int = 4) -> str:
    """"Pasta has 4 minutes left, and the 10 minute timer has 9 minutes left." Soonest first."""
    parts = []
    for t in active[:most]:
        name = str(t["label"])
        if name == "Timer":
            length = re.sub(r"s\b", "", _format_duration(int(t["total_seconds"])))
            name = f"the {length} timer"
        parts.append(f"{name} has {_format_duration(t['remaining_seconds'])} left")
    if len(active) > most:
        parts.append(f"{len(active) - most} more after that")
    text = f"{', '.join(parts[:-1])}, and {parts[-1]}."
    return text[0].upper() + text[1:]


def _format_duration(seconds: int) -> str:
    hrs, rem = divmod(max(0, seconds), 3600)
    mins, secs = divmod(rem, 60)
    parts: list[str] = []
    if hrs:
        parts.append(f"{hrs} hour" + ("s" if hrs != 1 else ""))
    if mins:
        parts.append(f"{mins} minute" + ("s" if mins != 1 else ""))
    if secs or not parts:
        parts.append(f"{secs} second" + ("s" if secs != 1 else ""))
    return " ".join(parts)


def _parse_duration_seconds(text: str) -> int:
    return scan_duration(text)[0]


def _timer_label_candidate(cand: str) -> str:
    cand = re.sub(r"^(?:the|my|a|an)\s+", "", cand.strip()).strip(" -_'")
    if not cand or cand in {"me", "now", "please", "it", "that", "this", "for"} or len(cand) > 24:
        return ""
    return cand.title()


def _extract_timer_label(text: str) -> str:
    """"set a pasta timer", "timer for pizza", "timer called tea" -> the label; "Timer" when none is spoken."""
    _, rest = scan_duration(text)
    rest = re.sub(r"\b(for|in|of)(?:\s+\1\b)+", r"\1", rest)  # "timer for 10 minutes for the pasta" -> "timer for for the pasta"
    rest = re.sub(r"\s+(?:for|in|of|and)$", "", rest).strip()
    m_named = re.search(r"\b(?:called|named|labell?ed)\s+([a-z0-9][a-z0-9\s_'-]*?)(?:\s+(?:for|in))?$", rest)
    if m_named:
        label = _timer_label_candidate(m_named.group(1))
        if label:
            return label
    m_for = re.search(r"\btimers?\s+for\s+([a-z][a-z0-9\s_'-]*)$", rest)
    if m_for:
        label = _timer_label_candidate(m_for.group(1))
        if label:
            return label
    m_before = _TIMER_LABEL_BEFORE_RE.search(rest)
    if m_before and m_before.group(1) not in _TIMER_LABEL_SKIP:
        return _timer_label_candidate(m_before.group(1)) or "Timer"
    return "Timer"


# Words after the time that change what the alarm does. The quick route cannot honour them, so the model takes it.
_ALARM_EXTRA_RE = re.compile(
    r"\b(?:to|with|play(?:s|ing)?|song|music|playlist|track|volume|called|named|labell?ed|ascending|gradually)\b"
)


def _parse_alarm_time(when: str, *, wake: bool = False, now: datetime | None = None) -> tuple[int, int, bool] | None:
    """Hour, minute and "every day" from the words after "alarm for"; None when it is not a plain clock time.

    A time with no am/pm means the next time the clock reads that, except for wake-ups and daily alarms (morning).
    """
    s = words_to_digits(when.lower())
    s = re.sub(r"\b(\d{1,2})[.-]([0-5]\d)(?!\d| ?(?:min|sec|hour|hr|day))", r"\1:\2", s)  # "9.13pm" and "9-13" are how Parakeet writes "nine thirteen"
    s = re.sub(r"\b(\d{1,2})([0-5]\d)\b", r"\1:\2", s)  # "630" is how Whisper writes "six thirty"
    daily = bool(re.search(r"\b(?:every\s*day|daily|each day)\b", s))
    at_night = bool(re.search(r"\bat\s+night\b", s))
    implied_pm = bool(
        re.search(r"\b(?:tonight|this\s+(?:evening|afternoon)|in\s+the\s+(?:evening|afternoon)|at\s+night)\b", s)
    )
    implied_am = bool(re.search(r"\b(?:this\s+morning|in\s+the\s+morning)\b", s))
    s = re.sub(
        r"\b(?:every\s*day|daily|each day|please|today|tonight|at\s+night|this\s+(?:morning|evening|afternoon)|in\s+the\s+(?:morning|evening|afternoon))\b",
        " ",
        s,
    )
    if _DAY_WORDS_RE.search(s):
        return None  # "tomorrow at 8" and "every monday": the alarm tool only knows the next occurrence of a time
    s = re.sub(r"\bnoon\b", "12 pm", s)
    s = re.sub(r"\bmidnight\b", "12 am", s)
    s = " ".join(s.split())
    m = _CLOCK_PAST_RE.search(s)
    if m:
        base = int(m.group("h"))
        n = {"half": 30, "quarter": 15}.get(m.group("n")) or int(m.group("n"))
        hour, minute = (base, n) if m.group("dir") == "past" else (base - 1, 60 - n)
        ap, rest = m.group("ap"), s[: m.start()] + " " + s[m.end():]
        if hour < 0:
            hour += 12
    else:
        m = _CLOCK_HM_RE.search(s)
        if not m:
            return None
        hour, minute = int(m.group("h")), int(m.group("m") or 0)
        ap, rest = m.group("ap"), s[: m.start()] + " " + s[m.end():]
    if re.search(r"\d", rest) or _ALARM_EXTRA_RE.search(rest):
        return None  # leftover numbers mean it was not a clock time ("7 99"); a song or volume needs the model
    if ap:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if ap == "p" else 0)
    elif implied_pm:
        if hour == 12 and at_night:
            hour = 0
        elif 1 <= hour < 12:
            hour += 12
    elif implied_am:
        if hour == 12:
            hour = 0
    elif 1 <= hour <= 12 and not (wake or daily):
        now = now or datetime.now()
        minutes_now = now.hour * 60 + now.minute
        half = [(hour % 12) * 60 + minute, (hour % 12 + 12) * 60 + minute]
        hour = min(half, key=lambda m: (m - minutes_now - 1) % 1440) // 60
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute, daily


# How speech recognition writes "ten eleven p.m." and "nine twelve": "10, 11 p.m.", "9.12 pm", "alarm for 9-12".
_SPLIT_CLOCK_RE = re.compile(r"\b(1[0-2]|[1-9])(?:, ?|\.|-)([0-5]\d)(?= ?[ap]\.? ?m\b)|(?<=\balarm for )(1[0-2]|[1-9])[.-]([0-5]\d)\b(?! ?(?:min|sec|hour|hr|day))", re.I)
_HALF_OF_DAY_RE = re.compile(
    r"(?<![a-z])[ap]\.? ?m\b|\b(?:morning|afternoon|evening|night|tonight|noon|midday|midnight|wake|waking|get up|work|school|gym|breakfast|dinner|supper)\b", re.I
)
_DATE_BEFORE_RE = re.compile(r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.? (?:the )?$|\bthe $", re.I)
_SOON_MIN = 6 * 60  # an evening further off than this is a guess no better than the model's morning


def join_clock_times(text: str) -> str:
    """"set an alarm for 10, 11 p.m." -> "... 10:11 p.m."; "alarms for 10, 11 p.m." is two of them and stays."""
    if re.search(r"\balarms\b", text, re.I):
        return text
    return _SPLIT_CLOCK_RE.sub(
        lambda m: m[0] if _DATE_BEFORE_RE.search(text[: m.start()]) else f"{m[1] or m[3]}:{m[2] or m[4]}", text
    )


_REPEAT_WORDS_RE = re.compile(r"\b(?:every|each|daily|always|repeat\w*|recurring|usual|from now on|week ?days?|week ?ends?|\w+days|mornings|nights|evenings)\b")


def next_time_said(args: dict[str, Any], said: str, now: datetime | None = None) -> dict[str, Any]:
    """The model's set_alarm call with the hour moved to the next time the clock reads what the user said.

    Asked at eight in the evening for "an alarm for 9:12", the model picks the morning. Left alone when the user named
    a half of the day, a day, or something mornings are for, and when the time is not one they said.
    """
    hour, minute = args.get("hour"), args.get("minute") or 0
    if args.get("action") != "set_alarm" or type(hour) is not int or type(minute) is not int or not 1 <= hour <= 23:
        return args
    s = words_to_digits(said.lower())
    if args.get("repeat_daily") and re.search(rf"(?<!\d){hour % 12 or 12}(?!\d)", s) and not _REPEAT_WORDS_RE.search(s):
        args = {k: v for k, v in args.items() if k != "repeat_daily"}  # "wake me up at 7" is one morning, not all of them
    if args.get("date") or args.get("days") or args.get("repeat_daily") or _HALF_OF_DAY_RE.search(s) or _DAY_WORDS_RE.search(s):
        return args
    if not re.search(rf"(?<!\d){hour % 12 or 12}(?:[:.\- ]?{minute:02d}{'|' if minute == 0 else ''})(?![\d:])", s):
        return args
    now = now or datetime.now()
    at = now.hour * 60 + now.minute
    wait, soonest = min(((h * 60 + minute - at - 1) % 1440, h) for h in (hour % 12, hour % 12 + 12))
    return args if soonest >= 12 and wait >= _SOON_MIN else {**args, "hour": soonest}


# "skip to an hour in", "go to the 45 minute mark", "fast forward 10 minutes", "rewind 30 seconds"
_SEEK_RE = re.compile(
    r"^(?:(?:can|could|would|will) you )?(?:please )?"
    r"(?P<verb>skip|jump|seek|go|fast forward|rewind)\b(?P<dir> (?:ahead|forward|back|backwards?))?(?P<to> to)?\s+(?P<rest>.+)$"
)
# Everything but the duration itself; anything else left over means the sentence is about something different.
_SEEK_FILLER = {"the", "mark", "in", "into", "of", "movie", "show", "song", "it", "this", "by", "about", "like",
                "ahead", "forward", "back", "backwards", "please", "for", "me"}


def _seek_args(cleaned: str) -> dict[str, Any] | None:
    m = _SEEK_RE.match(cleaned)
    if not m:
        return None
    if m.group("verb") != "go" and m.group("rest") in {"a bit", "a little", "a little bit"} | {"back a bit", "back a little"}:
        back = m.group("verb") == "rewind" or "back" in cleaned
        return {"action": "seek", "offset_seconds": -30 if back else 30}
    seconds, rest = scan_duration(m.group("rest"))
    words = rest.split()
    if not seconds or any(w not in _SEEK_FILLER for w in words):
        return None
    back = m.group("verb") == "rewind" or "back" in (m.group("dir") or "") or "back" in " ".join(words)
    forward = m.group("verb") == "fast forward" or (m.group("dir") or "").strip() in {"ahead", "forward"}
    if m.group("to") or (not back and not forward and ("in" in words or "into" in words or "mark" in words)):
        return {"action": "seek", "position_seconds": seconds}
    if m.group("verb") == "go" and not (back or forward):
        return None
    return {"action": "seek", "offset_seconds": -seconds if back else seconds}


# "... and skip to an hour in", "... starting at the 45 minute mark", after the thing to play.
_PLAY_FROM_RE = re.compile(
    r" (?:(?:and|then) ){0,2}(?:(?:(?:can|could|would|will) you|i want you to) )?"
    r"(?:skip|jump|go|seek|fast forward|start(?:ing)?|begin(?:ning)?) (?:it )?(?:(?:to|at|from) )?(?P<rest>\S.*)$"
)


def _play_from(query: str) -> tuple[str, int | None]:
    """Split "play moana and skip to an hour in" into the thing to play and the seconds to start at."""
    m = _PLAY_FROM_RE.search(query)
    while m:
        seek = _seek_args(f"skip to {m.group('rest')}")
        if seek and len(query[: m.start()].split()) > 1:
            return query[: m.start()], seek["position_seconds"]
        m = _PLAY_FROM_RE.search(query, m.start() + 1)
    return query, None


# The end of a sentence, but not the full stop in "Dr. Stone" or "Vol. 2".
_SENTENCE_BREAK_RE = re.compile(r"(?<!\bdr)(?<!\bmr)(?<!\bmrs)(?<!\bms)(?<!\bst)(?<!\bno)(?<!\bvs)(?<!\bvol)(?<!\bjr)[.?!]+\s+(?=\S)", re.I)
# Requests where talk after them is worth ignoring: nothing here changes a device, a timer or a list.
_TALKED_OVER_RE = re.compile(r"^(?:(?:(?:can|could|would|will) you|i want you to)\s+)?(?:play|skip|jump|fast forward|rewind|tell me|give me|get me|what|is it|will it)\b")


def _before_the_talk(text: str) -> str | None:
    """The request in "play Moana. He made it, that's something", when what follows it asks for nothing."""
    m = _SENTENCE_BREAK_RE.search(text)
    if not m:
        return None
    head, rest = text[: m.start()], text[m.end():]
    if len(rest.split()) < 2 or _ACTION_VERB_RE.search(rest) or (rest.rstrip().endswith("?") and _QUESTION_LEAD_RE.match(rest.lower())):
        return None
    return head if _TALKED_OVER_RE.match(_normalize(head)) else None


_CHATTER_RE = re.compile(r"\b(?:it|that|this|i(?![- ]\d)|you|he|she|we|they|because|is|was)\b")  # not the "I-95" of an address


def _drop_chatter(place: str, text: str) -> str:
    """"colorado springs" from "navigate me to Colorado Springs, grab that bag, and off we go": talk after a comma."""
    m = re.search(",? ".join(re.escape(w) for w in place.split()), " ".join(text.lower().split()))
    if m is None:
        return place
    kept: list[str] = []
    for part in m[0].split(","):
        if kept and _CHATTER_RE.search(part):
            break
        kept.append(part.strip())
    return " ".join(kept)


def _clean_capture(text: str) -> str:
    return re.sub(r"[.!?]+$", "", text.strip()).strip()


async def try_route(text: str, timers: TimerManager) -> RouteResult | None:
    """Attempt deterministic routing; return None if query needs the LLM."""
    if text and len(text) <= MAX_ROUTE_CHARS and (head := _before_the_talk(text)):
        routed = await _route(head, timers)
        if routed is not None:
            return routed
    return await _route(text, timers)


async def _route(text: str, timers: TimerManager) -> RouteResult | None:
    if not (text or "").strip():
        return RouteResult(intent="noop", reply="", abort=False)
    if len(text) > MAX_ROUTE_CHARS:
        return None
    cleaned = _normalize(text)
    if not cleaned:
        return RouteResult(intent="noop", reply="", abort=False)

    if _THANKS_RE.match(text.strip()):
        return RouteResult(intent="thanks", reply="Anytime.")

    # 0. Whisper writes captions for silence and room noise ("you", "Thanks for watching!", "[BLANK_AUDIO]"). Answering
    # them wastes an LLM turn and Torva talks to nobody.
    if _NOISE_TRANSCRIPT_RE.match(cleaned):
        return RouteResult(intent="noop", reply="", abort=False)

    if ABOUT_COMMANDS_RE.search(cleaned):
        return None  # the model can tell an explanation from an order; the patterns below cannot

    if seek := _seek_args(cleaned):
        return RouteResult(intent="media_seek", reply="", tool_call={"name": "music", "args": seek})

    if _REMINDER_CLEAR_RE.match(cleaned):
        return RouteResult(intent="reminder_clear", reply="", tool_call={"name": "lists", "args": {"action": "clear_reminders"}})

    if m_unremind := _REMINDER_DELETE_RE.match(cleaned):
        title = re.sub(r"^(?:to|about|for)\s+|^(?:my|the|that|this|a)$", "", m_unremind.group("a") or m_unremind.group("b"))
        return RouteResult(
            intent="reminder_delete", reply="", tool_call={"name": "lists", "args": {"action": "delete_reminder", "title": title}}
        )

    # 0b. Memory: "remember that ...", "what do you remember", "forget that", "forget all of it" (and the yes/no that
    # answers its "are you sure?"). Before the stop words so a pending wipe question can be declined with "no".
    mem_route = parse_memory_voice(cleaned, text)
    if mem_route is not None:
        return RouteResult(intent=mem_route[0], reply="", tool_call={"name": "memory", "args": mem_route[1]})

    # 1. Immediate stop / barge-in / nevermind
    if cleaned in _CANCEL_JUST_SET and timers is not None:
        put_off = LATER.waiting()
        fresh = [
            t for t in [*timers.list_active(), *put_off] if time.time() - float(t["created_at"]) <= _CANCEL_JUST_SET_WINDOW_S
        ]
        if fresh:
            newest = max(fresh, key=lambda t: float(t["created_at"]))
            if newest in put_off:
                return RouteResult(
                    intent="later", reply="",
                    tool_call={"name": "later", "args": {"action": "cancel", "command": newest["label"]}},
                )
            removed = await timers.cancel_by_id(str(newest["id"]))
            if removed is not None:
                return RouteResult(
                    intent="cancel_timer",
                    reply=f"Cancelled your {named_entry(removed)}.",
                    timers_changed=True,
                    telemetry=_timer_telemetry(timers),
                )
    if cleaned in _STOP_WORDS or _SHUT_UP_RE.match(cleaned):
        return RouteResult(intent="cancel", reply="", abort=True)

    for pattern, action in (
        (_TIMERS_SMALL_RE, "timers_small"), (_TIMERS_FULL_RE, "timers_full"), (_MENU_RE, "menu"),
        (_VIDEO_FILL_RE, "video_fill"), (_VIDEO_FIT_RE, "video_fit"),
    ):
        if pattern.match(cleaned):
            return RouteResult(intent="display", reply="", tool_call={"name": "display", "args": {"action": action}})

    if _NEGATED_ACTION_RE.search(cleaned) or _ALREADY_SET_RE.match(cleaned):
        return None

    if _SCREEN_ON_RE.match(cleaned):
        return RouteResult(intent="display", reply="The screen is on.")  # hearing its name already woke it
    if screen := _screen_args(words_to_digits(cleaned)):
        return RouteResult(intent="display", reply="", tool_call={"name": "display", "args": screen})
    said = re.sub(r"[^\w\s'-]+", " ", text.lower()).strip()
    said = re.sub(r"^(?:hey )?torva\s+", "", said)  # "restart torva" keeps the name that `cleaned` has lost
    for phrase, device_args in _DEVICE_PHRASES:
        if phrase.match(cleaned) or phrase.match(said):
            return RouteResult(intent="device", reply="", tool_call={"name": "device", "args": dict(device_args)})

    if _ALARM_LIST_RE.match(cleaned) or (_ALARM_OTHERS_RE.match(cleaned) and len(timers.list_active("alarm")) > 1):
        return RouteResult(
            intent="list_alarms",
            reply="",
            tool_call={
                "name": "timers",
                "args": {
                    "action": "list_alarms",
                    "others": bool(re.search(r"\b(?:others?|rest)\b", cleaned)),
                    "show": bool(re.match(r"(?:show|open|pull up)\b", cleaned)),
                },
            },
        )

    if _TIME_RE.search(cleaned):
        return RouteResult(intent="time", reply=clock_reply("time"))
    if _DATE_RE.search(cleaned):
        return RouteResult(intent="date", reply=clock_reply("date"))
    if fact := day_facts.answer(cleaned):
        return RouteResult(intent="date", reply=fact)
    if sum_reply := units.quick(cleaned):
        return RouteResult(intent="units", reply=sum_reply)

    if extra := parse_extra(cleaned, text):
        return RouteResult(intent=extra[0], reply="", tool_call={"name": extra[0], "args": extra[1]})

    # A command with a time in it waits for that time; it is never done now because the time was not understood.
    if later := parse_later(cleaned):
        days = later.pop("repeat_days", None)
        if days is None:
            return RouteResult(intent="later", reply="", tool_call={"name": "later", "args": later})
        step = await try_route(later["command"], timers)
        if step is None or not step.tool_call:
            return None
        return RouteResult(
            intent="routine_create", reply="",
            tool_call={
                "name": "routines",
                "args": {"action": "create", "name": later["command"], "time": later["time"], "days": days,
                         "steps": [{"tool": step.tool_call["name"], "args": step.tool_call["args"]}]},
            },
        )
    if m_unlater := _LATER_CANCEL_RE.match(cleaned):
        args = {"action": "cancel"}
        if m_unlater.group("sleep"):
            args["command"] = "stop the music"
        return RouteResult(intent="later", reply="", tool_call={"name": "later", "args": args})
    if _LATER_LIST_RE.match(cleaned):
        return RouteResult(intent="later", reply="", tool_call={"name": "later", "args": {"action": "list"}})
    if _CAMERA_RE.search(cleaned):
        return RouteResult(intent="camera", reply="", tool_call={"name": "camera", "args": {}})

    is_question = bool(_QUESTION_LEAD_RE.search(cleaned))
    m_theme = (
        (_THEME_RE_B.search(cleaned) or (_THEME_RE_A.search(cleaned) if _THEME_VERB.search(cleaned) else None))
        if not is_question
        else None
    )
    theme_no_shades = re.sub(
        r"\blight\s+(?:blue|green|purple|pink|grey|gray|teal|red|orange|amber|yellow)\b",
        "pale",
        cleaned,
    )
    if m_theme and not re.search(r"\b(?:lights?|lamp|bulb|led|strip)\b", theme_no_shades):
        color = next(g for g in m_theme.groups() if g)
        return RouteResult(intent="theme", reply="", tool_call={"name": "theme", "args": {"color": color}})
    if _THEME_ASK_RE.search(cleaned):
        return RouteResult(intent="theme", reply="", tool_call={"name": "theme", "args": {}})

    if len(cleaned.split()) <= 10 and not _PERSONA_NOT_RE.search(cleaned):
        m_persona = (_PERSONA_SET_RE.search(cleaned) or _PERSONA_BACK_RE.search(cleaned)) if not is_question else None
        if m_persona:
            word = next(g for g in m_persona.groups() if g)
            target = _PERSONA_WORDS[word]
            if _PERSONA_NEG_RE.search(cleaned):
                # "turn off wild mode" / "stop being wild" mean the opposite of "wild mode"; going back to the
                # default personality is the only reading that is not a guess.
                target = "relaxed" if target in {"wild", "straight"} else ""
            if target:
                return RouteResult(
                    intent="persona",
                    reply="",
                    tool_call={
                        "name": "persona",
                        "args": {
                            "action": "set",
                            "persona": target,
                            "scope": "default" if _PERSONA_DEFAULT_RE.search(cleaned) else "device",
                        },
                    },
                )
        if _PERSONA_ASK_RE.search(cleaned):
            return RouteResult(intent="persona", reply="", tool_call={"name": "persona", "args": {"action": "describe"}})

    if _MEDIA_STOP_RE.search(cleaned) and not _TIMER_OR_ALARM_WORDS.search(cleaned):
        return RouteResult(intent="media_stop", reply="", tool_call={"name": "music", "args": {"action": "stop"}})

    # 1a. House-wide announcement / broadcast
    m_announce = _ANNOUNCE_RE.search(cleaned)
    if m_announce:
        message = re.sub(r"^that\s+(?=\S+\s)", "", _clean_capture(m_announce.group(1)))
        if message:
            return RouteResult(
                intent="announce",
                reply="",
                tool_call={"name": "announce", "args": {"message": message}},
            )

    # 1b. Ambient slideshow intent (must precede recipe/music "start/play" matches)
    if _MY_PHOTOS_RE.match(cleaned):
        return RouteResult(intent="slideshow", reply="Here are your photos.", extra={"slideshow": True, "slideshow_source": "immich"})
    if _SPEECH_PACE_RE.match(cleaned):
        fast, too = bool(re.search(r"fast|quick", cleaned)), " too " in cleaned  # "too fast" asks for slower
        change = "faster" if fast != too else "slower"
        return RouteResult(intent="persona", reply="", tool_call={"name": "persona", "args": {"action": "pace", "pace": change}})
    if _SLIDESHOW_RE.search(cleaned):
        source = None
        if "immich" in cleaned:
            source = "immich"
        elif "nature" in cleaned or "photos" in cleaned or "pictures" in cleaned or "wallpaper" in cleaned:
            source = "nature"
        label = "Immich" if source == "immich" else "nature"
        return RouteResult(
            intent="slideshow",
            reply=f"Starting the {label} slideshow.",
            extra={"slideshow": True, "slideshow_source": source},
        )

    # 1c. Voice home control for embedded app views (Jellyfin, etc.) and display controls (night mode, close views)
    if _APP_HOME_RE.match(cleaned):
        return RouteResult(
            intent="app_view",
            reply="Heading back to your homepage.",
            extra={"app_view": {"action": "close"}},
        )
    if plans := parse_plans(text):
        return RouteResult(intent="plans_add", reply="", tool_call={"name": "lists", "args": {"action": "add_plans", **plans}})
    if (m_stop := _STOP_AND_RE.match(cleaned)) and _APP_HOME_RE.match(m_stop.group(1)):
        return RouteResult(
            intent="media_stop",
            reply="",
            tool_call={"name": "music", "args": {"action": "stop"}},
            extra={"app_view": {"action": "close"}},
        )
    if not is_question and _DISPLAY_NIGHT_OFF_RE.match(cleaned):
        return RouteResult(intent="display", reply="", tool_call={"name": "display", "args": {"action": "night_off"}})
    if not is_question and _DISPLAY_NIGHT_ON_RE.match(cleaned):
        return RouteResult(intent="display", reply="", tool_call={"name": "display", "args": {"action": "night_on"}})
    if not is_question and _DISPLAY_CLOSE_RE.match(cleaned):
        disp_action = "home" if cleaned.startswith("go ") or " go " in cleaned else "close"
        return RouteResult(intent="display", reply="", tool_call={"name": "display", "args": {"action": disp_action}})

    # 1d. "remind me in ten minutes to check the timer" is a reminder, whatever other words it contains.
    m_remind_first = _REMINDER_FIRST_RE.match(cleaned)
    if m_remind_first:
        return _reminder_route(m_remind_first.group(1))  # None when no title was spoken

    if changed := await timer_change(cleaned, timers):
        return changed

    # 2. Timer cancellation (must check before timer creation)
    m_tcancel = _TIMER_CANCEL_RE.search(cleaned) if not is_question else None
    if m_tcancel and not _CONDITIONAL_RE.search(cleaned):
        cancel_all = bool(re.search(r"\b(?:all|every|any)\b", cleaned))
        m_label = _TIMER_LABEL_BEFORE_RE.search(cleaned[m_tcancel.start():])
        label_q = m_label.group(1) if m_label and m_label.group(1) not in _TIMER_LABEL_SKIP else None
        # "cancel the ten minute timer" names the timer by its length, not a label.
        length = None if cancel_all or label_q else (_parse_duration_seconds(cleaned) or None)
        removed = await timers.cancel_matching(
            kind="timer", label_query=label_q, cancel_all=cancel_all, total_seconds=length
        )
        if not removed:
            if label_q or length:
                spoken = label_q.title() if label_q else _format_duration(length or 0)
                return RouteResult(intent="cancel_timer", reply=f"I couldn't find a {spoken} timer.")
            return RouteResult(intent="cancel_timer", reply="There are no active timers to cancel.")
        if len(removed) == 1:
            reply = f"Cancelled your {named_entry(removed[0])}."
        else:
            reply = f"Cancelled {len(removed)} timers."
        return RouteResult(
            intent="cancel_timer",
            reply=reply,
            timers_changed=True,
            telemetry=_timer_telemetry(timers),
        )

    # 2b. "add five minutes to the pasta timer"
    m_extend = _TIMER_EXTEND_RE.match(cleaned)
    if m_extend and _parse_duration_seconds(m_extend.group(1)) > 0:
        extra = _parse_duration_seconds(m_extend.group(1))
        m_label = _TIMER_LABEL_BEFORE_RE.search(cleaned[m_extend.end(1):])
        label_q = m_label.group(1).lower() if m_label and m_label.group(1) not in _TIMER_LABEL_SKIP else None
        active = timers.list_active(kind="timer")
        pool = [t for t in active if label_q is None or label_q in str(t["label"]).lower()]
        if not pool:
            return RouteResult(intent="extend_timer", reply=f"I couldn't find a {label_q.title()} timer." if label_q else "You have no active timers.")
        # Without a name, the timer that is closest to going off is the one being talked about.
        target = pool[0]
        try:
            entry = await timers.extend(str(target["id"]), extra)
        except ValueError:
            return RouteResult(intent="extend_timer", reply=f"That would be too long. A timer can be up to {MAX_TIMER_SECONDS // 86400} days.")
        if entry is None:
            return RouteResult(intent="extend_timer", reply="That timer just finished.")
        return RouteResult(
            intent="extend_timer",
            reply=(
                f"Added {_format_duration(extra)} to your {entry.label + ' ' if entry.label != 'Timer' else ''}timer. "
                f"{_format_duration(entry.remaining_seconds())} left."
            ),
            timers_changed=True,
            telemetry=_timer_telemetry(timers),
        )

    if _MEDIA_LEFT_RE.search(cleaned):
        return RouteResult(intent="media_time_left", reply="", tool_call={"name": "music", "args": {"action": "time_left"}})

    # 3. Check active timers
    if _TIMER_CHECK_RE.search(cleaned):
        active = timers.list_active(kind="timer")
        m_label = _TIMER_LABEL_BEFORE_RE.search(cleaned)
        if active and m_label and m_label.group(1) not in _TIMER_LABEL_SKIP:
            named = [t for t in active if m_label.group(1) in str(t["label"]).lower()]
            if named:
                active = named  # "how much time is left on the pasta timer" asks about that one
        if not active and _music_playing():
            return RouteResult(intent="media_time_left", reply="", tool_call={"name": "music", "args": {"action": "time_left"}})
        if not active:
            return RouteResult(intent="check_timers", reply="You have no active timers.")
        if len(active) == 1:
            name = "" if active[0]["label"] == "Timer" else f"{active[0]['label']} "
            held = ", and it's paused" if active[0]["paused"] else ""
            reply = f"You have {_format_duration(active[0]['remaining_seconds'])} left on your {name}timer{held}."
        else:
            reply = f"You have {len(active)} timers running. {_each_timer(active)}"
        return RouteResult(
            intent="check_timers",
            reply=reply,
            telemetry=_timer_telemetry(timers),
        )

    # 4. Set timer
    # Whisper often drops the "r": "set a time of for ten minutes" / "set a 10 minute time" are timers.
    cleaned = _TIMER_MISHEARD_RE.sub(r"\1 a timer ", cleaned)
    cleaned = _TIMER_MISHEARD_ADJ_RE.sub(r"\1 a \2 timer", cleaned)
    if not is_question and _TIMER_TRIGGER_RE.search(cleaned) and not cleaned.startswith("remind"):
        seconds = _parse_duration_seconds(cleaned)
        if seconds > MAX_TIMER_SECONDS:
            return RouteResult(
                intent="set_timer",
                reply=f"That's too long for a timer. I can do up to {MAX_TIMER_SECONDS // 86400} days.",
            )
        if seconds > 0:
            label = _extract_timer_label(cleaned)
            entry = await timers.add_timer(seconds, label=label)
            dur_str = _format_duration(seconds)
            prefix = f"{entry.label} timer" if entry.label != "Timer" else "Timer"
            return RouteResult(
                intent="set_timer",
                reply=f"{prefix} set for {dur_str}.",
                timers_changed=True,
                telemetry=_timer_telemetry(timers),
            )
        # A timer request with no length we understand ("set a timer for a bit") goes to the LLM, which can ask. It must
        # not fall through to the home-control matcher, which used to treat "a timer" as a device to set.
        if _TIMER_SET_VERB_RE.search(cleaned) and not cleaned.startswith("play "):
            label = _extract_timer_label(cleaned)
            if label != "Timer" and "timer" in text.lower() and len(cleaned.split()) <= 8 and not re.search(r"\d|\b(?:bit|while|few|moment|couple|hours?|minutes?|seconds?)\b", cleaned):
                return RouteResult(intent="set_timer", reply=f"How long should the {label.lower()} timer be?")  # the model made one up
            return None

    # 5. Cancel alarm
    if not _WHY_RE.search(cleaned) and (_ALARM_CANCEL_RE.search(cleaned) or (_ALARM_TURN_OFF_RE.search(cleaned) and timers.list_active(kind="alarm"))) \
            and not _CONDITIONAL_RE.search(cleaned):
        return await alarm_cancel(cleaned, timers)
    if changed := await alarm_change(cleaned, timers):
        return changed

    # 6. Set alarm
    alarm_days: list[int] | None = None
    alarm_on: date | None = None
    if re.search(r"\balarm\b|\bwake me\b", cleaned):
        cleaned, alarm_days, alarm_on = split_days(re.sub(r"\balarm to (?=\d)", "alarm for ", cleaned))
    m_alarm_in = _ALARM_IN_RE.search(cleaned)
    if m_alarm_in:
        secs = _parse_duration_seconds(m_alarm_in.group(1))
        if 0 < secs <= 86400:
            when = datetime.now() + timedelta(seconds=secs)
            entry = await timers.add_alarm(when.hour, when.minute)
            display_h = when.hour % 12 or 12
            return RouteResult(
                intent="set_alarm",
                reply=f"Alarm set for {display_h}:{when.minute:02d} {'PM' if when.hour >= 12 else 'AM'}.",
                timers_changed=True,
                extra={"alarm_id": entry.id, "repeat_daily": False},
            )
        if secs > 86400:
            return None
    m_alarm = _ALARM_SET_RE.search(cleaned)
    when_text = None
    if m_alarm:
        tod = m_alarm.group("tod") or ""
        when_text = f"{m_alarm.group(2)} {tod}".strip()
    if when_text is None:
        m_bare = _ALARM_BARE_RE.search(cleaned)
        m_adj = _ALARM_ADJ_RE.search(cleaned) if not m_bare else None
        if m_bare:
            m_alarm, when_text = m_bare, m_bare.group(1)
        elif m_adj and re.search(r"\d|noon|midnight", m_adj.group(1)):
            m_alarm, when_text = m_adj, f"{m_adj.group(1)} {m_adj.group(2)}"
    if m_alarm and when_text is not None:
        wake = "wake" in m_alarm.group(0)
        parsed = _parse_alarm_time(when_text, wake=wake or alarm_days is not None or alarm_on is not None)
        if parsed is not None:
            hour, minute, repeat_daily = parsed
            if alarm_on and not wake and 1 <= hour <= 4 and not re.search(r"\d\s*a\.?m|morning", when_text):
                hour += 12  # "an alarm for tomorrow at 3" is the afternoon
            repeat_daily = repeat_daily or alarm_days is not None
            entry = await timers.add_alarm(hour, minute, repeat_daily=repeat_daily, days=alarm_days, on=alarm_on)
            display_h = hour % 12 or 12
            suffix = "PM" if hour >= 12 else "AM"
            day_text = f", {repeat_words(entry)}" if repeat_daily else ""
            if alarm_on:
                day_text = " tomorrow" if alarm_on == date.today() + timedelta(days=1) else f" on {alarm_on:%A}"
            return RouteResult(
                intent="set_alarm",
                reply=f"Alarm set for {display_h}:{minute:02d} {suffix}{day_text}.",
                timers_changed=True,
                extra={"alarm_id": entry.id, "repeat_daily": repeat_daily},
            )
        # An alarm request whose time we cannot read ("tomorrow at 8", "25:00") goes to the LLM, never to home control.
        return None

    # 6b. The calendar: linked feeds and the reminders kept here
    if m_cal := _CALENDAR_RE.match(cleaned):
        if m_cal.group("day"):
            return RouteResult(intent="calendar", reply="", tool_call={"name": "calendar", "args": {"action": "day", "day": m_cal.group("day")}})
        when = {"tomorrow": "tomorrow", "this week": "week", "the week": "week", "next": "next"}.get(m_cal.group("when") or "", "today")
        return RouteResult(intent="calendar", reply="", tool_call={"name": "calendar", "args": {"action": when}})
    if m_cadd := _CALENDAR_ADD_RE.match(cleaned):
        title, due = m_cadd.group("title").strip(), re.sub(r"^(?:for|on)\s+", "", (m_cadd.group("due") or "").strip())
        if not due:
            title, due = _split_reminder_due(title)
        title = re.sub(r"^(?:an?|the|my)\s+", "", title)
        if title and due:  # with no day the model asks which one
            return RouteResult(
                intent="calendar_add", reply="",
                tool_call={"name": "calendar", "args": {"action": "add", "title": title, "due": due}},
            )
        return None

    # 7. Volume controls
    if re.search(r"\bvolume\b", cleaned) and re.search(r"\b(?:in|after|for) (?:an?|half|\d+)\b.*\b(?:second|minute|hour)s?\b", words_to_digits(cleaned)):
        return None  # a later volume change cannot be kept, and changing it now is not what was asked
    # "Alarm volume" is the alarm's own setting, never the speaker's.
    if re.search(r"\balarm(?:'?s)?\b", cleaned) and re.search(r"\b(?:volume|louder|quieter)\b", cleaned):
        m_vol = _VOL_SET_RE.search(words_to_digits(cleaned))
        if not m_vol or len(cleaned.split()) > 8:
            return None  # a longer sentence may also be about the speaker
        level = int(m_vol.group(1))
        level = max(1, min(10, level if level <= 10 and not m_vol.group(2) else round(level / 10)))
        entry = await timers.update_alarm(volume_level=level)
        return RouteResult(
            intent="alarm_volume",
            reply=f"Alarm volume set to {level} out of 10." if entry else "You don't have an alarm set to change.",
            timers_changed=entry is not None,
        )
    if len(cleaned.split()) <= 8 and (_VOL_MAX_RE.search(cleaned) or _VOL_MIN_RE.search(cleaned)):
        level = 100 if _VOL_MAX_RE.search(cleaned) else 0
        return RouteResult(
            intent="volume_set",
            reply=f"Volume set to {level} percent.",
            device_action={"action": "volume_set", "level": level},
        )
    m_move = _VOL_MOVE_RE.match(words_to_digits(cleaned))
    if m_move and int(m_move.group("n")) <= 100:
        amount = int(m_move.group("n"))
        if m_move.group("how").strip() == "to":
            level = amount * 10 if amount <= 10 and "%" not in cleaned and "percent" not in cleaned else amount
            return RouteResult(
                intent="volume_set",
                reply=f"Volume set to {level} percent.",
                device_action={"action": "volume_set", "level": level},
            )
        up = bool(m_move.group("up"))
        return RouteResult(
            intent="volume_up" if up else "volume_down",
            reply=f"{'Up' if up else 'Down'} {amount} percent.",
            device_action={"action": "volume_delta", "delta": amount if up else -amount},
        )
    m_vol = _VOL_SET_RE.search(re.sub(r"\b(volume (?:to |at )?)half(?:way)?\b", r"\g<1>50 percent", words_to_digits(cleaned)))
    if m_vol:
        level = int(m_vol.group(1))
        if level <= 10 and not m_vol.group(2):
            level *= 10  # "volume 7" is seven out of ten, as on every other speaker
        level = max(0, min(100, level))
        return RouteResult(
            intent="volume_set",
            reply=f"Volume set to {level} percent.",
            device_action={"action": "volume_set", "level": level},
        )
    short_sentence = len(cleaned.split()) <= 8  # "louder" inside a long sentence is conversation, not a command
    if short_sentence and _VOL_UP_RE.search(cleaned):
        return RouteResult(
            intent="volume_up",
            reply="Turning volume up.",
            device_action={"action": "volume_delta", "delta": 15},
        )
    if short_sentence and _VOL_DOWN_RE.search(cleaned):
        return RouteResult(
            intent="volume_down",
            reply="Turning volume down.",
            device_action={"action": "volume_delta", "delta": -15},
        )
    if _MIC_OFF_RE.match(cleaned):
        return RouteResult(intent="mic_off", reply="", tool_call={"name": "display", "args": {"action": "mic_off"}})
    m_mute = _MUTE_RE.search(cleaned) if short_sentence else None
    if m_mute:
        muted = m_mute.group(1) == "mute"
        return RouteResult(
            intent="volume_mute",
            reply="Muted." if muted else "Unmuted.",
            device_action={"action": "volume_mute", "muted": muted},
        )

    # 7b. Snooze, briefing, and good night
    m_snooze = _SNOOZE_RE.search(cleaned)
    if m_snooze:
        dur_text = m_snooze.group(1) or ""
        secs = _parse_duration_seconds(dur_text) if dur_text else 0
        if secs <= 0:
            secs = 300
        return RouteResult(
            intent="snooze",
            reply="",
            tool_call={"name": "timers", "args": {"action": "snooze", "seconds": secs}},
        )
    if _BRIEFING_RE.search(cleaned):
        return RouteResult(
            intent="briefing",
            reply="",
            tool_call={"name": "briefing", "args": {"action": "get"}},
        )
    if _GOODNIGHT_RE.search(cleaned):
        return RouteResult(
            intent="sleep",
            reply="Good night. I'll be here if you need me.",
            extra={"sleep": True},
        )

    # 7c. Home routines, energy/system view, and Echo Show camera look-in
    m_routine = re.match(
        r"^\s*(?:(?:start|run|activate|set)\s+)?"
        r"(movie\s+night|focus\s+mode|focus|away\s+mode|away|i'?m\s+home|i\s+am\s+home|we'?re\s+home|welcome\s+home)\s*$",
        cleaned,
    )
    if m_routine:
        raw = re.sub(r"\s+", " ", m_routine.group(1))
        action = {
            "movie night": "movie",
            "focus mode": "focus",
            "focus": "focus",
            "away mode": "away",
            "away": "away",
            "i'm home": "home",
            "im home": "home",
            "i am home": "home",
            "we're home": "home",
            "welcome home": "home",
        }.get(raw, raw)
        return RouteResult(intent="routine", reply="", extra={"routine": action})
    if re.search(
        r"\b(?:show|open|view|check|display)\s+(?:my\s+)?(?:energy|power\s+usage|usage|system\s+status|telemetry)\b",
        cleaned,
    ) or _ENERGY_RE.search(cleaned):
        return RouteResult(intent="energy", reply="", extra={"open_card": "energy"})
    if re.search(
        r"\b(?:take\s+a\s+look|what\s+do\s+you\s+see|look\s+around|camera\s+(?:check|look)|room\s+check)\b",
        cleaned,
    ):
        return RouteResult(intent="camera", reply="", extra={"open_card": "camera"})
    if _MUSIC_CARD_RE.match(cleaned):
        return RouteResult(intent="music_card", reply="Here's what's playing.", extra={"open_card": "music"})

    # 7d. "play it from the start" / "start it over" (before recipes, which also use "start", and before the play matcher)
    if _MUSIC_RESTART_RE.search(cleaned):
        return RouteResult(intent="music_restart", reply="", tool_call={"name": "music", "args": {"action": "restart", "query": cleaned}})

    if _MUSIC_RESTART_GARBLED_RE.search(cleaned):
        return RouteResult(intent="music_restart", reply="", tool_call={"name": "music", "args": {"action": "restart", "query": cleaned}})

    # 7e. Queue control. "what's next" is a recipe question while a recipe is open and no music is playing.
    if _QUEUE_ASK_RE.search(cleaned) and (cleaned not in _QUEUE_ASK_BARE or (_music_playing() and not recipes_active())):
        return RouteResult(intent="music_queue", reply="", tool_call={"name": "music", "args": {"action": "whats_next"}})
    m_qnext = _QUEUE_NEXT_RE.search(cleaned)
    if m_qnext and _music_playing():
        title = (m_qnext.group(1) or m_qnext.group(2) or "").strip()
        if title and not set(title.split()) <= _QUEUE_NOT_TITLE:
            return RouteResult(intent="music_queue", reply="", tool_call={"name": "music", "args": {"action": "queue_next", "query": title}})
    m_qadd = _QUEUE_ADD_RE.search(cleaned)
    if m_qadd and not set(m_qadd.group(1).split()) <= _QUEUE_NOT_TITLE:
        return RouteResult(intent="music_queue", reply="", tool_call={"name": "music", "args": {"action": "queue_add", "query": m_qadd.group(1).strip()}})
    if _QUEUE_SHUFFLE_RE.search(cleaned):
        return RouteResult(intent="music_queue", reply="", tool_call={"name": "music", "args": {"action": "shuffle"}})
    m_repeat = _QUEUE_REPEAT_RE.search(cleaned)
    if m_repeat:
        g = m_repeat.groups()
        # (on|off) three ways, then "repeat this song" (one), "repeat the queue" (all); "stop repeating" matches none.
        mode = "one" if g[3] or g[4] else "all" if g[5] else (g[0] or g[1] or g[2] or "off")
        return RouteResult(intent="music_queue", reply="", tool_call={"name": "music", "args": {"action": "repeat", "mode": mode}})

    # 8. Recipe step controls (before generic media next)
    if recipes_active() and not _music_playing():
        # Mid-recipe, a bare "next" or "repeat that" is about the recipe, not the music.
        if _RECIPE_SHORT_NEXT_RE.match(cleaned):
            return RouteResult(intent="recipe_next", reply="", tool_call={"name": "recipes", "args": {"action": "next"}})
        if _RECIPE_SHORT_BACK_RE.match(cleaned):
            return RouteResult(intent="recipe_back", reply="", tool_call={"name": "recipes", "args": {"action": "back"}})
        if _RECIPE_SHORT_REPEAT_RE.match(cleaned):
            return RouteResult(intent="recipe_repeat", reply="", tool_call={"name": "recipes", "args": {"action": "repeat"}})
    if _RECIPE_NEXT_RE.search(cleaned):
        return RouteResult(intent="recipe_next", reply="", tool_call={"name": "recipes", "args": {"action": "next"}})
    if _RECIPE_BACK_RE.search(cleaned):
        return RouteResult(intent="recipe_back", reply="", tool_call={"name": "recipes", "args": {"action": "back"}})
    # "say that again" is only a recipe command while a recipe is open; otherwise it asks the LLM to repeat its answer.
    if _RECIPE_REPEAT_RE.search(cleaned) and ("step" in cleaned or recipes_active()):
        return RouteResult(intent="recipe_repeat", reply="", tool_call={"name": "recipes", "args": {"action": "repeat"}})
    if _RECIPE_CANCEL_RE.search(cleaned):
        return RouteResult(intent="recipe_cancel", reply="", tool_call={"name": "recipes", "args": {"action": "cancel"}})
    if _RECIPE_INGREDIENTS_RE.search(cleaned) and recipes_active():
        return RouteResult(intent="recipe_ingredients", reply="", tool_call={"name": "recipes", "args": {"action": "ingredients"}})
    if not cleaned.startswith("play "):
        m_recipe = _RECIPE_QUERY_RE.search(cleaned) or _RECIPE_START_RE.search(cleaned)
        if m_recipe:
            dish = _clean_capture(m_recipe.group(1) or "")
            if not dish and m_recipe.re is _RECIPE_START_RE:
                # "start the recipe" with no dish: carry on with the open recipe, or ask which one.
                return RouteResult(intent="recipe_current", reply="", tool_call={"name": "recipes", "args": {"action": "current"}})
            if dish and not re.match(r"^(music|song|songs|the\s+game|a\s+game)", dish):
                return RouteResult(
                    intent="recipe_start",
                    reply="",
                    tool_call={"name": "recipes", "args": {"action": "start", "query": dish}},
                )

    # 9. Media controls
    if cleaned == "play it":
        return RouteResult(
            intent="media_resume",
            reply="Resuming playback.",
            device_action={"action": "media_resume"},
            media_command="Unpause",
            tool_call={"name": "music", "args": {"action": "unpause"}},
        )
    if _MEDIA_PAUSE_RE.search(cleaned):
        if _PAUSE_IT_RE.fullmatch(cleaned) and not _music_playing() and timers.list_active(kind="timer"):
            return await try_route("pause the timer", timers)
        return RouteResult(
            intent="media_pause",
            reply="Paused.",
            device_action={"action": "media_pause"},
            media_command="Pause",
            tool_call={"name": "music", "args": {"action": "pause"}},
        )
    if _MEDIA_RESUME_RE.search(cleaned):
        return RouteResult(
            intent="media_resume",
            reply="Resuming playback.",
            device_action={"action": "media_resume"},
            media_command="Unpause",
            tool_call={"name": "music", "args": {"action": "unpause"}},
        )
    m_next_n = _MEDIA_NEXT_COUNT_RE.search(words_to_digits(cleaned))
    if m_next_n:
        count = int(m_next_n.group("n"))
        if 1 <= count <= 10:
            args: dict[str, Any] = {"action": "next"}
            dev_action: dict[str, Any] = {"action": "media_next"}
            if count > 1:
                args["count"] = count
                dev_action["count"] = count
            return RouteResult(
                intent="media_next",
                reply="Skipping to the next track." if count == 1 else f"Skipping ahead {count} tracks.",
                device_action=dev_action,
                media_command="NextTrack",
                tool_call={"name": "music", "args": args},
            )
    if _MEDIA_NEXT_RE.search(cleaned):
        return RouteResult(
            intent="media_next",
            reply="Skipping to the next track.",
            device_action={"action": "media_next"},
            media_command="NextTrack",
            tool_call={"name": "music", "args": {"action": "next"}},
        )
    if _MEDIA_PREV_RE.search(cleaned):
        return RouteResult(
            intent="media_previous",
            reply="Going back to the previous track.",
            device_action={"action": "media_previous"},
            media_command="PreviousTrack",
            tool_call={"name": "music", "args": {"action": "previous"}},
        )

    # 10. Music playback/search/now-playing
    if _MUSIC_LYRICS_RE.search(cleaned) and not re.search(r"\bplay\b", cleaned):
        return RouteResult(intent="music_lyrics", reply="", tool_call={"name": "music", "args": {"action": "lyrics"}})
    if _MUSIC_NOW_RE.search(cleaned):
        return RouteResult(intent="music_now", reply="", tool_call={"name": "music", "args": {"action": "now_playing"}})
    m_msearch = _MUSIC_SEARCH_RE.search(cleaned)
    if m_msearch:
        query = _clean_capture(m_msearch.group(1))
        return RouteResult(intent="music_search", reply="", tool_call={"name": "music", "args": {"action": "search", "query": query}})
    # The player decides what is a title and what is filler ("random", "on jellyfin"), so it gets the whole phrase.
    m_mood = _MUSIC_MOOD_RE.match(cleaned)
    if m_mood:
        return RouteResult(intent="music_play", reply="", tool_call={"name": "music", "args": {"action": "play", "query": f"play something {m_mood.group(1)}"}})
    m_mplay = _MUSIC_PLAY_RE.search(cleaned)
    if m_mplay and _NOT_MUSIC_RE.search(m_mplay.group(2).strip()):
        m_mplay = None  # "play a game", "play dead": not a request for music
    m_mshuffle = _MUSIC_SHUFFLE_RE.search(cleaned)
    if m_mplay or m_mshuffle:
        start = m_mplay.start("p") if m_mplay else m_mshuffle.start()
        query = re.sub(r"\s+please$", "", cleaned[start:]).strip()
        query = re.sub(r"^(?:start|begin)\s+playing\b", "play", query)
        query, start_at = _play_from(query)
        # Filler where a title should be ("play that's the") is not worth a Jellyfin search: let the LLM sort it out.
        if not junk_request(query):
            play: dict[str, Any] = {"action": "play", "query": query}
            if start_at:
                play["position_seconds"] = start_at
            return RouteResult(intent="music_play", reply="", tool_call={"name": "music", "args": play})
    elif any_video(cleaned):  # "put on a christmas movie", "let's watch a movie"
        return RouteResult(intent="music_play", reply="", tool_call={"name": "music", "args": {"action": "play", "query": cleaned}})

    # 10b. General web knowledge lookup
    m_search = _SEARCH_RE.search(text.strip())
    if m_search and "music" not in m_search.group(1).lower()[:12]:
        query = _clean_capture(m_search.group(1))
        if query:
            return RouteResult(
                intent="web_search",
                reply="",
                tool_call={"name": "search", "args": {"query": query}},
            )

    # 11. Weather
    if _WHITE_CHRISTMAS_RE.search(cleaned) and re.search(r"\b(?:will|going to|gonna|chance|have|get|be)\b", cleaned):
        return RouteResult(
            intent="weather", reply="", tool_call={"name": "weather", "args": {"action": "forecast", "day": "christmas", "snow": True}}
        )
    m_span = _WEATHER_SPAN_RE.search(words_to_digits(cleaned))
    if m_span and _WEATHER_RE.search(cleaned) and not _WEATHER_ROOM_RE.search(cleaned):
        spoken_n = (m_span.group("n") or m_span.group("n2") or "").split(" ")[0]
        days = int(spoken_n) if spoken_n.isdigit() else {"few": 3, "couple": 2}.get(spoken_n, 7)
        if 1 <= days <= 10:
            args = {"action": "forecast", "days": days}
            m_place = re.search(r"\bin\s+(?!the\b)([a-z][a-z .'-]{1,40}?)(?:\s+(?:for|over|this|the|next)\b.*)?$", cleaned)
            if m_place and not _WEATHER_NOT_PLACE_RE.match(m_place.group(1)):
                args["location"] = m_place.group(1).strip()
            return RouteResult(intent="weather", reply="", tool_call={"name": "weather", "args": args})
    if m_need := _WEATHER_ASK_RE.match(_WEATHER_CHANCE_RE.sub(r"will it \g<wet>", cleaned)):
        ask = next(k for k, v in m_need.groupdict().items() if v and k != "day")
        day = re.sub(r"^(?:on |over |this |the )+", "", m_need.group("day") or "today")
        return RouteResult(
            intent="weather", reply="",
            tool_call={"name": "weather", "args": {"action": "current", "day": "today" if day in _TODAY_WORDS else day, "ask": ask}},
        )
    if re.search(r"\b(?:and|then|plus) (?:\w+ ){0,3}(?:news|headlines|calendar|schedule|reminders|scores?)\b|\b(?:news|calendar|schedule|reminders) and\b", cleaned):
        return None  # two things asked for; the shortcut below would answer only the weather
    if _UV_RE.match(cleaned) or _AIR_RE.match(cleaned):
        day = "tomorrow" if cleaned.endswith("tomorrow") and _UV_RE.match(cleaned) else "today"
        ask = "uv" if _UV_RE.match(cleaned) else "air"
        return RouteResult(
            intent="weather", reply="", tool_call={"name": "weather", "args": {"action": "current", "day": day, "ask": ask}}
        )
    if m_sun := _SUN_TIME_RE.match(cleaned):
        ask = "sunrise" if re.search(r"sunrise|rise|up", m_sun.group("sun")) else "sunset"
        day = "tomorrow" if m_sun.group("day") == "tomorrow" else "today"
        return RouteResult(
            intent="weather", reply="", tool_call={"name": "weather", "args": {"action": "current", "day": day, "ask": ask}}
        )
    m_feel = _WEATHER_FEEL_RE.match(cleaned)
    if m_feel and (m_feel.group("day") or m_feel.group("out") or m_feel.group("now") or "high" in cleaned or "low" in cleaned):
        args = {"action": "current"}
        if "windy" in cleaned:
            args["ask"], args["day"] = "wind", "today"
        if m_feel.group("day") or not (m_feel.group("out") or m_feel.group("now")):
            args["day"] = re.sub(r"^(?:on |this |the )+", "", m_feel.group("day") or "today")
        return RouteResult(intent="weather", reply="", tool_call={"name": "weather", "args": args})
    if _WEATHER_RE.search(cleaned):
        if _WEATHER_ROOM_RE.search(cleaned):
            return None
        if _WEATHER_FUTURE_DAY_RE.search(words_to_digits(cleaned)):
            m_day = _WEATHER_ONE_DAY_RE.search(cleaned)
            if not m_day or re.search(
                r"\bin\s+(?!the\b)[a-z]|\b(?:for|at)\s+(?!(?:the|this|next|my|me|us|to(?:day|night|morrow)|weekend|christmas|new|(?:mon|tues|wednes|thurs|fri|satur|sun)day)\b)[a-z]",
                cleaned,
            ):
                return None  # a place as well as a day, or a day the forecast has to work out
            day = re.sub(r"^(?:on |this |the )+", "", m_day.group("day"))
            return RouteResult(
                intent="weather", reply="", tool_call={"name": "weather", "args": {"action": "forecast", "day": day}}
            )
        loc_m = re.search(r"\b(?:in|for|at)\s+([a-z][a-z .'-]{1,40}?)(?:\s+(?:today|tonight|tomorrow|right now))?$", cleaned)
        args: dict[str, Any] = {"action": "current"}
        if re.search(r"\btomorrow\b", cleaned):
            args["day"] = "tomorrow"
        if loc_m and not _WEATHER_NOT_PLACE_RE.match(loc_m.group(1).strip()):
            args["location"] = loc_m.group(1).strip()
        return RouteResult(intent="weather", reply="", tool_call={"name": "weather", "args": args})

    # 12. Directions
    for pattern in (_NAV_TAKE_RE, _DIRECTIONS_RE, _DIRECTIONS_FROM_RE, _DIRECTIONS_ETA_RE):
        m_dir = pattern.search(cleaned)
        if m_dir:
            dest = _clean_capture(next((g for g in m_dir.groups() if g), ""))
            if pattern is _NAV_TAKE_RE and _NAV_TAKE_SKIP_RE.search(dest):
                continue
            dest = re.sub(r"^(?:the\s+)?(?:directions?|route)\s+(?:to\s+)?", "", dest).strip()
            dest = re.sub(r"\b(?:from\s+(?:here|home|my location)|right now|please)\b", "", dest).strip()
            dest = _drop_chatter(dest, text)
            if dest and len(dest) <= 80:
                return RouteResult(
                    intent="directions",
                    reply="",
                    tool_call={"name": "directions", "args": {"destination": dest}},
                )

    # 13. Grocery list and reminders
    if m_has := _LIST_HAS_RE.match(cleaned):
        return RouteResult(
            intent="list_check", reply="",
            tool_call={"name": "lists", "args": {"action": "has_grocery", "item": re.sub(r"^(?:any|some|the)\s+", "", m_has.group(1) or m_has.group(2))}},
        )
    if m_clear := _LIST_CLEAR_RE.match(cleaned):
        done_only = m_clear.group("done")
        return RouteResult(
            intent="list_clear", reply="",
            tool_call={"name": "lists", "args": {"action": "clear_completed_groceries" if done_only else "clear_groceries"}},
        )
    if m_off := _LIST_CHECK_OFF_RE.match(cleaned):
        return RouteResult(
            intent="list_check", reply="", tool_call={"name": "lists", "args": {"action": "check_grocery", "item": m_off.group(1)}}
        )
    m_ladd = _LIST_ADD_RE.search(text.strip())
    if m_ladd:
        item = _clean_capture(m_ladd.group(1))
        container = m_ladd.group(2).lower()
        action = "add_reminder" if "remind" in cleaned else "add_grocery"
        if action == "add_grocery" and container in {"list", "my list"} and "shopping" in cleaned:
            action = "add_grocery"
        return RouteResult(
            intent="list_add" if action == "add_grocery" else "reminder_add",
            reply="",
            tool_call={"name": "lists", "args": {"action": "add_grocery", "item": item}},
        )
    m_lcheck = _LIST_CHECK_RE.search(text.strip())
    if m_lcheck:
        return RouteResult(
            intent="list_check",
            reply="",
            tool_call={"name": "lists", "args": {"action": "check_grocery", "item": _clean_capture(m_lcheck.group(1))}},
        )
    m_lremove = _LIST_REMOVE_RE.search(text.strip())
    if m_lremove:
        return RouteResult(
            intent="list_remove",
            reply="",
            tool_call={"name": "lists", "args": {"action": "remove_grocery", "item": _clean_capture(m_lremove.group(1))}},
        )
    if _LIST_SHOW_RE.search(cleaned):
        return RouteResult(intent="list_show", reply="", tool_call={"name": "lists", "args": {"action": "list"}})
    if m_note := _NOTE_RE.match(cleaned):  # it rings only when a time was said; the model made one up
        return _reminder_route(re.sub(r"^(?:to )?remind me (?:to |about )?", "", m_note.group(1)))
    m_rem = _REMINDER_ADD_RE.search(cleaned)
    if m_rem:
        return _reminder_route(m_rem.group(1))
    if _REMINDER_SHOW_RE.search(cleaned):
        return RouteResult(intent="reminder_show", reply="", tool_call={"name": "lists", "args": {"action": "list_reminders"}})

    # 14. Local Home / homelab
    if _GPU_RE.match(cleaned):
        return RouteResult(intent="gpu_monitor", reply="", tool_call={"name": "gpu_status", "args": {}})
    if _HOME_SERVERS_RE.match(cleaned):
        return RouteResult(intent="home_servers", reply="", tool_call={"name": "home", "args": {"action": "servers"}})
    if _HOME_STATUS_RE.search(cleaned):
        return RouteResult(intent="home_status", reply="", tool_call={"name": "home", "args": {"action": "status"}})
    home_candidate = not _NOT_HOME_RE.search(cleaned) and not _QUESTION_LEAD_RE.search(cleaned)
    if home_candidate and has_a_when(cleaned) and (_HOME_DEVICE_RE.search(cleaned) or _HOME_CONTROL_RE.search(cleaned)):
        return None  # "turn off the lights when the film ends": the model can explain or build a routine; never now
    m_home = _HOME_DEVICE_RE.search(cleaned) if home_candidate else None
    if m_home:
        args = _parse_home_command(cleaned)
        if args:
            return RouteResult(intent="home_control", reply="", tool_call={"name": "home", "args": args})
    m_control = _HOME_CONTROL_RE.search(cleaned) if home_candidate else None
    if m_control and m_control.group(1) in {"open", "close"} and not _OPENABLE_RE.search(cleaned):
        m_control = None  # "open spotify" is an app, not a Home Assistant device
    elif m_control and m_control.group(1) == "set" and not re.search(r"\bto\s+\S", cleaned):
        m_control = None  # "set the table" / "set a reminder": only "set X to Y" is a device command
    if m_control:
        args = _parse_home_command(cleaned)
        if args:
            return RouteResult(intent="home_control", reply="", tool_call={"name": "home", "args": args})

    # 15. Wake-word enrollment intent (UI opens walk-around flow)
    if _WAKEWORD_RE.search(cleaned):
        return RouteResult(
            intent="wakeword_enroll",
            reply="Opening walk-around wake word setup. Stand still for room noise, then walk around and say your phrase thirty times.",
            extra={"open": "enrollment"},
        )

    return None


def _screen_args(cleaned: str) -> dict[str, Any] | None:
    """The display tool call for "dim the screen", "brightness to 30" or "turn off the screen"; None for anything else."""
    if _SCREEN_OFF_RE.match(cleaned):
        return {"action": "screen_off"}
    if m := _BRIGHT_SET_RE.match(cleaned):
        word = m.group("level")
        return {"action": "brightness", "level": _BRIGHT_WORDS[word] if word in _BRIGHT_WORDS else min(100, int(word))}
    if m := _BRIGHT_MOVE_RE.match(cleaned):
        step = min(100, int(m.group("n") or 25))
        return {"action": "brightness_change", "level": step if m.group("up") else -step}
    return None


def _reminder_route(raw_body: str) -> RouteResult | None:
    body = _clean_capture(raw_body)
    if re.search(r"\bwhen (?:i|we) (?:get|leave|arrive|am|are|go|reach|come)\b", body):
        return RouteResult(intent="reminder_add", reply="I can't tell where you are, so I can't do that one. Give me a time and I'll remind you then.")
    if re.search(r"\b(?:every|each|daily|weekdays|weekends)\b", body):
        return _repeating_reminder(body)
    title, due = _split_reminder_due(body)
    if not title:
        return None  # "remind me tomorrow": the LLM asks what about
    return RouteResult(
        intent="reminder_add",
        reply="",
        tool_call={"name": "lists", "args": {"action": "add_reminder", "title": title, "due": due}},
    )


def _repeating_reminder(body: str) -> RouteResult | None:
    """ "every day at 9 to take my pills" becomes a routine that says it; None when the rhythm is not a daily one."""
    night = bool(re.search(r"\bevery (?:night|evening)\b", body))
    bare, days, _on = split_days(re.sub(r"\bevery (?:night|evening)\b", "every day", body))
    if days is None or re.search(r"\b(?:every|each|other)\b", bare):
        return None  # "every hour", "every month": the model says what it can do instead
    title, due = _split_reminder_due(re.sub(r"^(?:to|about)\s+", "", bare))
    if not title:
        return None
    hour, minute = 21 if night else 9, 0  # no time given: the usual morning hour, and the reply says which
    if due:
        parsed = _parse_alarm_time(re.sub(r"^(?:at|by|around)\s+", "", due), wake=True)
        if parsed is None:
            return None
        hour, minute, _daily = parsed
        if hour < 12 and not re.search(r"\d\s*a\.?m|morning|midnight", due) and (hour < 6 or night):
            hour += 12
    return RouteResult(
        intent="reminder_add", reply="",
        tool_call={"name": "routines", "args": {
            "action": "create", "name": title, "time": f"{hour:02d}:{minute:02d}", "days": days, "steps": [{"say": f"Reminder: {title}."}],
        }},
    )


# "Here's what I'm doing today: laundry, then the dentist at 3". The model used to read such a list back unsaved.
_PLANS_RE = re.compile(
    r"^\W*(?:(?:okay|ok|so|hey|alright|torva)[\s,]+)*"
    r"(?:here(?:['\u2019]?s| is| are) (?:what i(?:['\u2019]?m| am) doing|what i(?:['\u2019]?ve| have) got(?: going on)?|my plans?)|my plans?)"
    r"(?: for)? (?P<day>today|tomorrow)(?: (?:is|are)(?: to)?)?[\s,:.\-]+(?P<items>.+)$",
    re.IGNORECASE | re.DOTALL,
)
_PLAN_LEAD = (
    r"(?:(?:and|then|also|i['\u2019]?m|i am|i['\u2019]?ve|i have|i|got|need to|have to|gotta|going to|gonna|want to|doing)\s+)*"
)
# "and" only separates two plans when a new one clearly starts: "dinner with Mom and Dad" is a single plan.
_PLAN_SEP_RE = re.compile(
    r"[,;]|[.!] | (?:and )?then "
    r"| and (?=(?:i|i['\u2019]\w+|the|a|an|my|go|going|pick|call|clean|do|doing|get|take|meet|visit|buy|finish|work)\b)",
    re.IGNORECASE,
)


def parse_plans(text: str) -> dict[str, Any] | None:
    """The day and the separate plans in "here's what I'm doing today, ..."; None when it is anything else."""
    m = _PLANS_RE.match(" ".join((text or "").split()))
    if m is None:
        return None
    plans = []
    for piece in _PLAN_SEP_RE.split(m.group("items")):
        body = re.sub(rf"^{_PLAN_LEAD}", "", piece.strip(" .,!?"), flags=re.IGNORECASE)
        title, due = _split_reminder_due(body) if body else ("", "")
        if title:
            plans.append({"title": title, "due": due})
    return {"day": m.group("day").lower(), "plans": plans} if plans else None


def _split_reminder_due(body: str) -> tuple[str, str]:
    """Split 'buy milk tomorrow' / 'call mom at 5pm' into title and due text."""
    from server.tools.lists import split_due

    return split_due(body)


def _parse_home_command(cleaned: str) -> dict[str, Any] | None:
    """Parse natural smart-home commands into a home tool call."""
    command = "toggle"
    value: float | None = None
    query = cleaned
    if re.match(r"^(?:please\s+)?(?:turn|switch)\s+on\b", cleaned):
        command = "on"
        query = re.sub(r"^(?:please\s+)?(?:turn|switch)\s+on\b\s*", "", cleaned)
    elif re.match(r"^(?:please\s+)?(?:turn|switch)\s+off\b", cleaned):
        command = "off"
        query = re.sub(r"^(?:please\s+)?(?:turn|switch)\s+off\b\s*", "", cleaned)
    elif re.match(r"^(?:please\s+)?set\s+", cleaned):
        command = "set"
        spoken = words_to_digits(cleaned)  # "set the thermostat to seventy"
        m_val = re.search(r"\bto\s+(\d+(?:\.\d+)?)\b", spoken)
        if m_val:
            value = float(m_val.group(1))
        m_dev = re.search(r"^(?:please\s+)?set\s+(.+?)\s+to\s+\d+", spoken)
        query = m_dev.group(1) if m_dev else re.sub(r"^(?:please\s+)?set\s+", "", cleaned)
    elif re.match(r"^(?:please\s+)?(?:lock|unlock|open|close)\b", cleaned):
        verb = cleaned.split()[0]
        if cleaned.startswith("please "):
            verb = cleaned.split()[1]
        command = "on" if verb in {"unlock", "open"} else "off"
        query = re.sub(r"^(?:please\s+)?(?:lock|unlock|open|close)\s+", "", cleaned)
    elif m_split := re.match(r"^(?:please\s+)?(?:turn|switch)\s+(?!(?:it|this|that|them|these|those|every\w*|all)\b)(.+?)\s+(on|off)$", cleaned):
        query, command = m_split.group(1), m_split.group(2)
    elif re.match(r"^lights?\s+(on|off)\b", cleaned):
        command = "on" if cleaned.endswith("on") else "off"
        query = "lights"
    elif "lights off" in cleaned or "lights on" in cleaned:
        command = "on" if "lights on" in cleaned else "off"
        query = cleaned.replace("lights on", "").replace("lights off", "").strip() or "lights"
    else:
        m_toggle = re.search(r"\b(?:toggle|switch(?!\s+to\b))\s+(.+)", cleaned)
        if not m_toggle:
            return None  # no verb we understand: toggling "whatever matched" could flip the wrong device
        query = m_toggle.group(1)
    query = re.sub(r"\b(?:for me|please|now)\b", "", query).strip()
    if not query:
        return None
    args: dict[str, Any] = {"action": "control", "query": query, "command": command}
    if value is not None:
        args["value"] = value
    return args


def _timer_telemetry(timers: TimerManager) -> dict[str, Any]:
    active = timers.list_active()
    metrics = [
        {"label": t["label"], "value": _format_duration(t["remaining_seconds"])}
        for t in active[:5]
    ]
    return {
        "title": "Timers and Alarms",
        "subtitle": f"{len(active)} active",
        "status": "ok" if active else "idle",
        "metrics": metrics or [{"label": "Active", "value": "None"}],
        "type": "timer",
        "timers": [t for t in active if t["kind"] == "timer"],
        "alarms": [t for t in active if t["kind"] == "alarm"],
        "later": timer_card(timers)["later"],
    }


@dataclass
class RoutedOutcome:
    """Normalized outcome for both tiers of the router."""

    intent: str
    reply: str
    card: dict[str, Any] | None = None
    device_action: dict[str, Any] | None = None
    media_command: str | None = None
    abort: bool = False
    source: str = "fast"  # fast | tool | llm
    extra: dict[str, Any] = field(default_factory=dict)


class ToolOrchestrator:
    """Executes tier-1 routes/tools and escalates open-ended queries to Qwen4-35B-A3B."""

    def __init__(self, settings: Settings, registry: Any, llm: Any | None = None) -> None:
        self.settings = settings
        self.registry = registry
        self.llm = llm

    async def route_fast(
        self,
        text: str,
        timers: TimerManager,
        on_card: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> RoutedOutcome | None:
        routed = await try_route(text, timers)
        if routed is None:
            return None
        if routed.tool_call:
            name = str(routed.tool_call.get("name") or "")
            args = routed.tool_call.get("args") or {}
            result = await self.registry.execute(name, args)
            card = result.get("card") or result.get("telemetry")
            if card and on_card is not None:
                await on_card(card)
            return RoutedOutcome(
                intent=routed.intent,
                reply=str(result.get("summary") or ""),
                card=card,
                device_action=routed.device_action,
                media_command=routed.media_command,
                source="tool",
                extra={**routed.extra, "tool_result": result},
            )
        if routed.telemetry and on_card is not None:
            await on_card(routed.telemetry)
        return RoutedOutcome(
            intent=routed.intent,
            reply=routed.reply,
            card=routed.telemetry,
            device_action=routed.device_action,
            media_command=routed.media_command,
            abort=routed.abort,
            source="fast",
            extra=routed.extra,
        )

    async def run_query(self, text: str, timers: TimerManager, history: list[dict[str, Any]] | None = None) -> RoutedOutcome:
        """Run tier-1 or tier-2 for REST/non-streaming callers."""
        outcome = await self.route_fast(text, timers)
        if outcome is not None:
            return outcome
        if self.llm is None:
            return RoutedOutcome(intent="llm", reply="The local language model is not available.", source="llm")
        sentences: list[str] = []
        cards: list[dict[str, Any]] = []

        async def on_sentence(s: str) -> None:
            sentences.append(s)

        async def on_card(c: dict[str, Any]) -> None:
            cards.append(c)

        reply = await self.llm.run_turn(
            text, history or [], on_sentence, on_card, asyncio.Event()
        )
        return RoutedOutcome(
            intent="llm",
            reply=reply or " ".join(sentences),
            card=cards[-1] if cards else None,
            source="llm",
            extra={"cards": cards},
        )


# ------------------------------------------------ fast-ack async multi-step triage
# Only requests that really fetch or convert media. "what is a grab bar", "who runs youtube", "grab me a coffee" and
# "convert 5 miles to km" used to start a background agent job and answer "On it."
_SLOW_IO_RE = re.compile(
    r"\b(?:download|rip|add\s+to\s+jellyfin)\b"
    r"|\bgrab\s+(?:me\s+)?(?:the\s+|a\s+|some\s+)?(?:song|track|album|video|movie|music|playlist)\b"
    r"|\b(?:youtube|yt)\b.{0,40}\b(?:download|grab|mp3|rip)\b|\b(?:grab|rip)\b.{0,40}\byoutube\b"
    r"|\bconvert\b.{0,40}\b(?:mp3|mp4|audio|video)\b",
    re.IGNORECASE,
)
_ACTION_VERBS = (
    "set", "turn", "switch", "download", "grab", "play", "add", "remind", "start", "launch",
    "open", "close", "lock", "unlock", "pause", "resume", "skip", "cancel", "stop", "toggle",
    "make", "tell", "create", "run", "activate", "dim", "raise", "lower", "schedule", "put",
    "change", "show", "display", "what'?s", r"full\s*screen", 
    # Only with something to act on: "Keep Calm and Continue" is a title.
    r"(?:continue|increase|decrease|mute|unmute)(?=\s+(?:the|my|it|that|this|playing|volume|brightness|music|song)\b)",
    r"send\s+(?:the\s+)?volume",
    "navigate", r"take\s+me", r"drive\s+me", r"(?:get|give)\s+(?:me\s+)?directions",
)
_SPLIT_VERBS = r"(?:" + "|".join(_ACTION_VERBS) + r")"
_ACTION_VERB_RE = re.compile(rf"\b{_SPLIT_VERBS}\b", re.IGNORECASE)
# Ordered separators ("then") start a new stage; plain "and"/"but"/comma separators are independent and may run together.
# "and", "but" and a comma only split before another action verb, so "play X and Y", "5 minutes and 30 seconds" and
# "the kitchen and hallway lights" stay whole.
# No leading `\s*` anywhere: it made the search quadratic on a long run of spaces (the clause strip trims them).
_SEQ_SEP_RE = r";|(?:,\s*)?\band\s+then\b|(?:,\s*)?\bthen\b|(?:,\s*)?\bafter\s+that\b"
_PAR_SEP_RE = (
    rf"(?:,\s*)?\b(?:and|but)\s+(?=(?:also\s+)?{_SPLIT_VERBS}\b)|(?:,\s*)?\band\s+(?=(?:another|a\s+second|also)\b)"
    rf"|,\s*(?:also\s+)?(?={_SPLIT_VERBS}\b)|(?:,\s*)?\balso\s+(?={_SPLIT_VERBS}\b)"
)
_COMPOUND_SEP_RE = re.compile(rf"(?P<seq>{_SEQ_SEP_RE})|(?P<par>{_PAR_SEP_RE})", re.IGNORECASE)
_REMIND_LEAD_RE = re.compile(r"^\s*(?:please\s+|can\s+you\s+|could\s+you\s+)?remind\b", re.IGNORECASE)
_LEADING_ALSO_RE = re.compile(r"^also\s+", re.IGNORECASE)


def split_compound(text: str, glue: bool = True) -> list[tuple[str, bool]]:
    """Split one utterance into (clause, starts_new_stage) pairs; the flag is True after "then" / ";".

    With `glue`, a piece with no action verb ("Y" in "play X and then Y") is not a request of its own and is joined
    back onto the clause before it. A reminder swallows plain "and" ("remind me to turn off the oven and set the table").
    """
    raw = (text or "").strip()
    pieces: list[tuple[str, bool, str]] = []  # (clause, starts_new_stage, separator that came before it)
    start, new_stage, sep = 0, False, ""
    for m in _COMPOUND_SEP_RE.finditer(raw):
        if m.group("par") is not None and _REMIND_LEAD_RE.match(raw[start:m.start()]):
            continue
        pieces.append((raw[start:m.start()], new_stage, sep))
        start, new_stage, sep = m.end(), m.group("seq") is not None, m.group(0)
    pieces.append((raw[start:], new_stage, sep))
    clauses: list[tuple[str, bool]] = []
    for clause, stage, before in pieces:
        body = _LEADING_ALSO_RE.sub("", clause.strip(" ,."))
        if not body:
            continue
        # "play X and skip to an hour in" is one request: run apart, the skip would come before the film has loaded.
        starts_at = clauses and re.search(r"\bplay\b", clauses[-1][0], re.I) and _play_from(f"play x {_normalize(_SENTENCE_BREAK_RE.split(body)[0])}")[1]
        if starts_at or (glue and clauses and not _ACTION_VERB_RE.search(body)):
            prev, prev_stage = clauses[-1]
            sep = before.strip()
            clauses[-1] = (f"{prev}{'' if sep[:1] in ',;' else ' '}{sep} {body}", prev_stage)  # keep every word
        else:
            clauses.append((body, stage and bool(clauses)))
    return clauses


def _compound_clauses(text: str) -> list[str]:
    # Unglued: counting steps wants every piece ("and another alarm at 6:45"), the runner wants whole requests.
    return [c for c, _stage in split_compound(text, glue=False)]


def is_slow_io_request(text: str) -> bool:
    """True for a download / rip / grab-media request, which keeps the background agent-job path."""
    return bool(_SLOW_IO_RE.search(text or ""))


def estimate_steps(text: str) -> int:
    """Estimate how many tool/action steps a compound request needs."""
    clauses = _compound_clauses(text)
    action_clauses = [
        c
        for c in clauses
        if _ACTION_VERB_RE.search(c) or re.search(r"\balarms?\b", c, re.IGNORECASE)
    ]
    steps = len(action_clauses)
    if _SLOW_IO_RE.search(text or ""):
        steps = max(steps, 2)
    return max(1, steps)


# "It goes on to the next song by itself, right?"
_ASKING_IF_SO_RE = re.compile(r"^(?:so\s+)?(?:it|that|this|they)(?:'ll|\s+will|(?:'s|\s+is|\s+are)\s+going\s+to)\b|[, ]right\?", re.IGNORECASE)


_ABOUT_DOWNLOADS_RE = re.compile(
    r"^(?:so )?(?:(?:what(?:'?s| is| are)|how(?:'?s| is| are)|is|are|did|has|have)\b.{0,20}\bdownload(?:s|ed|ing)?\b.{0,30}|(?:show|check) (?:me )?(?:my |the )?download(?:s| queue| status))[?.!]*$",
    re.IGNORECASE,
)


def asks_about_downloads(text: str) -> bool:
    """"did the download finish" and "what's in my download queue" ask after downloads; they do not start one."""
    return bool(_ABOUT_DOWNLOADS_RE.match((text or "").strip())) and not re.search(r"\byou download\b", text, re.IGNORECASE)


def is_multi_step_request(text: str) -> bool:
    """True for slow-I/O or compound multi-action requests that should run as an async job."""
    raw = (text or "").strip()
    if not raw:
        return False
    if parse_plans(raw) or asks_about_downloads(raw) or ABOUT_COMMANDS_RE.search(raw) or _ASKING_IF_SO_RE.search(raw):
        return False  # things the user will do, is explaining or wants confirmed, not things to run
    if _SLOW_IO_RE.search(raw):
        return True
    clauses = _compound_clauses(raw)
    action_clauses = [c for c in clauses if _ACTION_VERB_RE.search(c)]
    if len(action_clauses) >= 2:
        return True
    alarms = re.findall(r"\balarms?\b", raw, re.IGNORECASE)
    if len(alarms) >= 2 and re.search(r"\b(and|then)\b", raw, re.IGNORECASE):
        return True
    return False


def fast_ack_for(text: str) -> str:
    """Pick a short cached acknowledgment phrase for the fast-ack path."""
    if _SLOW_IO_RE.search(text or "") and not re.search(r"\b(?:movies?|films?|shows?|series|episodes?)\b", text, re.IGNORECASE):
        return "On it. Downloading that track and setting everything up now."
    return "On it. Working through that now."

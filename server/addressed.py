"""Was that said to Torva? Decided from the words, for when the wake word itself was doubtful.

`judge` sorts a transcript into "yes" (an unmistakable command or a question about something Torva does), "no"
(a statement, chatter, a fragment) and "maybe" (a question or an order that could be for anybody in the room).
The caller settles "maybe" with the language model, and treats no answer as "no": staying quiet costs a repeat,
butting into a conversation is what people turn the thing off for.
"""
from __future__ import annotations

import re

_LEAD = re.compile(
    r"^(?:(?:hey|hi|ok|okay|um+|uh+|so|well|and|please|now|also|actually|just|then|alright|all right)\b[\s,.!-]*)+"
)
_POLITE = re.compile(
    r"^(?:(?:can|could|would|will) you (?:please )?|i (?:want|need|would like|'d like) you to |i'd like you to |go ahead and )"
)
# Whole sentences that only ever steer a speaker or a display.
_WHOLE = re.compile(
    r"^(?:stop|pause|resume|unpause|skip|next|previous|cancel|cancel that|snooze|mute|unmute|louder|quieter|nevermind|never mind"
    r"|(?:turn|switch) (?:it|that|this) (?:up|down|off|on)|turned? (?:it )?(?:up|down)(?: to)? \d+|go home|good ?night|good morning"
    r"|skip (?:this|that|the|to|ahead|back|forward)\b.*|full ?screen\b.*)$"
)
_VERB = (
    r"(?:play|pause|resume|stop|skip|set|turn|switch|show|display|open|close|put|add|remove|delete|cancel|start|make|create"
    r"|tell me|give me|read|check|find|search|look up|pull up|bring up|remind|change|increase|decrease|raise|lower|dim"
    r"|lock|unlock|shuffle|repeat|queue|take me|go (?:back )?to|navigate)"
)
_THING = re.compile(
    r"\b(?:music|songs?|album|playlist|lyrics|movie|video|volume|timers?|alarms?|reminders?|weather|forecast|temperature|lights?"
    r"|lamp|thermostat|recipe|calendar|briefing|news|grocery|shopping list|home ?(?:page|screen)|night mode|gpu|servers?"
    r"|jellyfin|spotify|slideshow|camera|garage|directions|routine|screen|full ?screen|brightness)\b"
)
_PLAY = re.compile(r"^(?:play|shuffle)\s+\S")
_REMIND = re.compile(r"^remind me\b")
_ASK_THING = re.compile(
    r"^(?:what(?:'s|s| is| are)?|when(?:'s| is)?|how(?:'s| is| much| many| long)?|is|are|will|do|does|did)\b"
)
_CLOCK = re.compile(r"^what(?:'s| is)? (?:the )?(?:time|date|day)\b(?! (?:did|does|do|are|were|was))")
_QUESTION = re.compile(
    r"^(?:what|when|where|which|who|whose|why|how|is|are|was|were|will|would|can|could|should|do|does|did|have|has|am)\b"
)
_WANTS_ANSWER = re.compile(r"\b(?:i want to know|tell me|do you know|can you|could you|look (?:it|that) up)\b")


def _clean(text: str) -> str:
    s = " ".join((text or "").lower().replace("\u2019", "'").split())
    s = re.sub(r"[.!?,]+$", "", s)
    stripped = _LEAD.sub("", s).strip()
    return stripped or s


def judge(text: str) -> str:
    """"yes", "maybe" or "no": how sure the words alone make us that Torva was being spoken to."""
    asked = "?" in (text or "")
    s = _clean(text)
    if not s:
        return "no"
    body = _POLITE.sub("", s)
    if _WHOLE.match(body):
        return "yes"
    if _PLAY.match(body) and not re.match(r"^play (?:with|along|dead|nice|fair|outside)\b", body):
        return "yes"
    if _REMIND.match(body) or _CLOCK.match(s):
        return "yes"
    if _THING.search(body):
        if re.match(rf"^{_VERB}\b", body) or _ASK_THING.match(s) or len(body.split()) <= 4:
            return "yes"
    if asked or body != s or _QUESTION.match(s) or _WANTS_ANSWER.search(s) or re.match(rf"^{_VERB}\b", body):
        return "maybe"
    return "no"


# The answer to "maybe". Short on purpose: it runs while the room is silent.
JUDGE_PROMPT = (
    "A voice assistant heard one sentence and does not know if it was meant for it. Answer \"assistant\" when the "
    "sentence asks for general knowledge, weather, news, a look-up, a joke or an opinion, asks about the assistant "
    "itself, or asks for something a speaker, screen or computer can do. Answer \"people\" when it is about the private "
    "life, whereabouts, body, money, feelings or past of someone in the room, asks a person to move or fetch something, "
    "or is a fragment that asks for nothing. Reply with that one word.\n"
    "How tall is the Eiffel Tower? assistant\n"
    "Will it be icy on New Year's Eve? assistant\n"
    "What can you do? assistant\n"
    "Search the web for that. assistant\n"
    "Where did you put my keys? people\n"
    "Are you going to finish that? people\n"
    "Did he say anything to her about it? people\n"
    "Can you pass me the salt? people"
)


def judged_for_assistant(answer: str) -> bool:
    return bool(re.match(r"^\W*assistant\b", (answer or "").strip().lower()))


# "I wasn't talking to you", "stop waking up so often, I'm not saying your name": the last wake was a mistake.
_COMPLAINT = re.compile(
    r"\b(?:(?:i'?m|i am|i was|we'?re|we are|we were|nobody'?s|nobody is|nobody was|no one is|no one was)"
    r"(?:n'?t| not)? (?:talking|speaking) to you"
    r"|i (?:didn'?t|did not|never) (?:talk to|speak to|call|ask|say your name|call your name|say torva)"
    r"|(?:not|didn'?t|never) (?:saying|say|said) your name"
    r"|(?:stop|quit) (?:activating|waking up|butting in|responding to (?:me|us)|listening to (?:me|us)|interrupting)"
    r"|(?:that|this) (?:wasn'?t|was not|isn'?t) (?:for|to) you"
    r"|(?:nobody|no one) (?:asked|called) you"
    r"|false (?:alarm|wake|activation))\b"
)
# "I am talking to you" is the opposite, and the pattern above allows a missing "not" only after "nobody".
_NOT_COMPLAINT = re.compile(r"\b(?:i'?m|i am|i was|we'?re|we are|we were) (?:talking|speaking) to you\b")


def is_false_wake_complaint(text: str) -> bool:
    s = " ".join((text or "").lower().replace("\u2019", "'").split())
    return len(s.split()) <= 20 and bool(_COMPLAINT.search(s)) and not _NOT_COMPLAINT.search(s)

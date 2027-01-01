"""Compound requests ("dim the lights, set a 10 minute timer and play jazz") on the fast path.

The utterance is split into clauses (router.split_compound). Each clause goes through the same fast router and tool
registry a single request uses; clauses the router cannot read go to the planner one at a time. Independent clauses
run together, "then" starts a new stage that waits for the one before it, and ONE merged sentence comes back.

Every clause passes the action-safety gate on its own: a protected step is not run, the safe ones are, and the
question about the held one is asked last and held as a PendingAction.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import re
from typing import Any, Awaitable, Callable

from server.action_safety import PendingAction, assess_action
from server.llm import extract_follow_up, sanitize_spoken_text, tool_result_failed
from server.router import RouteResult, is_slow_io_request, split_compound, try_route

logger = logging.getLogger("torva.compound")

CLAUSE_TIMEOUT_S = 20.0  # one fast-router clause (route + tool)
PLAN_TIMEOUT_S = 45.0  # one planner clause
MAX_PHRASE_CHARS = 70
MAX_PLAN_PHRASE_CHARS = 140
MAX_TOLD_CHARS = 260
# Steps the user asked in order to hear the answer, which "Done: ..." does not suit.
_TELLING_INTENTS = frozenset({"weather", "date", "time", "units", "calendar", "briefing"})
# Which step's card wins the screen: what the user will look at or listen to first.
_CARD_PRIORITY = {"music": 3, "timers": 2, "home": 1, "home_assistant": 1}

_SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s+")
_SORRY_RE = re.compile(r"^(?:sorry|oops|unfortunately)[,.!]?\s+", re.IGNORECASE)
_NEGATIVE_LEAD_RE = re.compile(r"^(?:i\s+)?(?:couldn'?t|could\s+not|can'?t|cannot|wasn'?t\s+able|unable)\b", re.IGNORECASE)
# A clause that acts on whatever the earlier "play" started.
_POSITION_RE = re.compile(r"^(?:(?:and|also|can you|could you|please)\s+)*(?:skip|jump|fast[ -]?forward|rewind|seek)\b(?!.*\b(?:alarm|timer|reminder)s?\b)", re.IGNORECASE)
_PLAY_RE = re.compile(r"\bplay\b", re.IGNORECASE)
_POLITE_LEAD_RE = re.compile(r"^(?:please\s+|hey\s+torva[, ]+|(?:can|could|will|would)\s+you\s+(?:please\s+)?)", re.IGNORECASE)

PlanFn = Callable[[str], Awaitable[str]]
RouteFn = Callable[[str, Any], Awaitable["RouteResult | None"]]


@dataclass
class StepResult:
    clause: str
    ok: bool = True
    summary: str = ""
    reason: str = ""
    tool: str = ""
    intent: str = ""
    card: dict[str, Any] | None = None
    telemetry: dict[str, Any] | None = None
    device_action: dict[str, Any] | None = None
    question: str = ""  # a confirmation or clarifying question for the user
    held: Any = None  # Assessment of a protected call that was not run
    skipped: bool = False
    planner: bool = False


@dataclass
class CompoundOutcome:
    reply: str
    steps: list[StepResult]
    card: dict[str, Any] | None = None
    card_intent: str = ""
    telemetry: list[dict[str, Any]] = field(default_factory=list)
    device_actions: list[dict[str, Any]] = field(default_factory=list)
    hold: PendingAction | None = None
    follow_up: bool = False


def _lower_first(text: str) -> str:
    if len(text) > 1 and text[0].isupper() and not text[1].isupper() and not re.match(r"I\b", text):
        return text[0].lower() + text[1:]
    return text


def _short(text: Any, limit: int = MAX_PHRASE_CHARS) -> str:
    """First sentence of a tool summary, trimmed to a phrase that reads well inside a list."""
    clean = " ".join(sanitize_spoken_text(str(text or "")).split())
    first = _SENTENCE_END_RE.split(clean, maxsplit=1)[0].strip().rstrip(".!?;:, ")
    if len(first) > limit:
        first = first[:limit].rsplit(" ", 1)[0].rstrip(".,;: ") + "..."
    return _lower_first(first)


def _clause_phrase(clause: str) -> str:
    return _lower_first(_POLITE_LEAD_RE.sub("", clause.strip()).strip(" .,"))[:MAX_PHRASE_CHARS]


def _join(items: list[str]) -> str:
    if len(items) <= 2:
        return " and ".join(items)
    return ", ".join(items[:-1]) + ", and " + items[-1]


def _told(step: StepResult) -> str:
    """An answer in whole sentences: "Maybe. Tomorrow: overcast" cut to its first sentence says nothing."""
    clean = " ".join(sanitize_spoken_text(step.summary).split())
    while len(clean) > MAX_TOLD_CHARS and len(sentences := _SENTENCE_END_RE.split(clean)) > 1:
        clean = " ".join(sentences[:-1])
    return clean if clean.endswith((".", "!", "?")) else f"{clean}."


def _failure_text(step: StepResult) -> str:
    reason = _SORRY_RE.sub("", _short(step.reason or step.summary)).strip()
    if reason and _NEGATIVE_LEAD_RE.match(reason):
        return reason  # already reads "couldn't find ...": naming the step again would repeat it
    what = _clause_phrase(step.clause)
    return f"I couldn't {what}" + (f": {reason}" if reason else "")


def merge_reply(steps: list[StepResult]) -> str:
    """One short spoken sentence from the per-step summaries; failed and held steps are named, never hidden."""
    live = [s for s in steps if not s.skipped]
    good = [s for s in live if s.ok and not s.held and not s.question]
    told = [_told(s) for s in good if s.intent in _TELLING_INTENTS and s.summary]
    phrases = [
        _short(s.summary, MAX_PLAN_PHRASE_CHARS if s.planner else MAX_PHRASE_CHARS) or _clause_phrase(s.clause)
        for s in good
        if not (s.intent in _TELLING_INTENTS and s.summary)
    ]
    phrases = [p for p in phrases if p != "done"] or phrases[:1]
    failed = [_failure_text(s) for s in live if not s.ok and not s.held]
    # A planner question is already held by the planner itself, so it is the one asked; a held router step waits.
    questions = sorted((s for s in live if s.held or s.question), key=lambda s: s.held is not None)
    parts: list[str] = told
    if phrases == ["done"]:
        parts.append("Done." if not failed else f"Done, but {_join(failed)}.")
    elif phrases and failed:
        parts.append(f"Done: {_join(phrases)}, but {_join(failed)}.")
    elif phrases:
        parts.append(f"Done: {_join(phrases)}.")
    elif failed:
        parts.append(f"Sorry, {_join(failed)}.")
    if questions:
        first = questions[0]
        parts.append(first.question or first.held.question)
        rest = [_clause_phrase(s.clause) for s in questions[1:]]
        if rest:
            parts.append(f"I left {_join(rest)} for now.")
    return " ".join(parts) or "Done."


class CompoundRunner:
    """Runs the clauses of one compound utterance and merges the results (see the module docstring)."""

    def __init__(
        self,
        registry: Any,
        timers: Any,
        plan: PlanFn | None = None,
        *,
        route: RouteFn = try_route,
        device: str | None = None,
        clause_timeout: float = CLAUSE_TIMEOUT_S,
        plan_timeout: float = PLAN_TIMEOUT_S,
    ) -> None:
        self.registry = registry
        self.timers = timers
        self.plan = plan
        self.route = route
        self.device = device
        self.clause_timeout = clause_timeout
        self.plan_timeout = plan_timeout
        self._plan_lock = asyncio.Lock()  # the planner keeps one pending question; run its clauses one at a time

    async def run(self, text: str, cancel: asyncio.Event | None = None) -> CompoundOutcome | None:
        """Run a compound utterance; None means "not for this path" (slow I/O, or fewer than two clauses)."""
        if is_slow_io_request(text):
            return None
        parts = split_compound(text)
        if len(parts) < 2:
            return None
        stages: list[list[str]] = []
        for i, (clause, new_stage) in enumerate(parts):
            after_play = _POSITION_RE.match(clause) and any(_PLAY_RE.search(c) for c, _ in parts[:i])
            if new_stage or after_play or not stages:
                stages.append([])
            stages[-1].append(clause)
        steps: list[StepResult] = []
        for stage in stages:
            if cancel is not None and cancel.is_set():
                raise asyncio.CancelledError  # barge-in: the remaining stages never start
            nothing_playing = any(_PLAY_RE.search(s.clause) and not s.ok for s in steps)
            steps.extend(await asyncio.gather(*(
                self._skip(c) if nothing_playing and _POSITION_RE.match(c) else self._step(c) for c in stage
            )))
        return self._outcome(steps)

    # ------------------------------------------------------------------ one clause
    @staticmethod
    async def _skip(clause: str) -> StepResult:
        return StepResult(clause, skipped=True)  # the play it depends on failed, and that failure is already named

    async def _step(self, clause: str) -> StepResult:
        try:
            routed = await asyncio.wait_for(self.route(clause, self.timers), self.clause_timeout)
            if routed is not None and routed.intent == "noop":
                return StepResult(clause, skipped=True)
            if self._fast_ok(routed):
                return await asyncio.wait_for(self._run_routed(clause, routed), self.clause_timeout)
            return await asyncio.wait_for(self._run_planner(clause), self.plan_timeout)
        except asyncio.TimeoutError:
            return StepResult(clause, ok=False, reason="that took too long")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Compound clause %r failed", clause)
            return StepResult(clause, ok=False, reason=f"it hit an error ({type(exc).__name__})")

    @staticmethod
    def _fast_ok(routed: RouteResult | None) -> bool:
        """The router read the clause and everything it needs is a tool call or a plain reply."""
        if routed is None or routed.abort or routed.extra:
            return False
        tool = str((routed.tool_call or {}).get("name") or "")
        return not (routed.media_command and tool != "music")

    async def _run_routed(self, clause: str, routed: RouteResult) -> StepResult:
        call = routed.tool_call
        if not call:
            tele = routed.telemetry if isinstance(routed.telemetry, dict) else None
            return StepResult(
                clause, summary=routed.reply, intent=routed.intent, card=tele, telemetry=tele,
                device_action=routed.device_action,
            )
        name = str(call.get("name") or "")
        args = call.get("args") or {}
        verdict = assess_action(name, args, clause)
        if verdict is not None:
            return StepResult(clause, tool=name, intent=routed.intent, held=verdict, question=verdict.question)
        result = await self.registry.execute(name, args)
        if not isinstance(result, dict):
            result = {"summary": str(result)}
        summary = str(result.get("summary") or routed.reply or "")
        failed = bool(result.get("error")) or result.get("ok") is False or tool_result_failed(name, result)
        tele = result.get("telemetry") if isinstance(result.get("telemetry"), dict) else None
        card = result.get("card") if isinstance(result.get("card"), dict) else tele
        step = StepResult(
            clause, ok=not failed, tool=name, intent=routed.intent, card=card, telemetry=tele,
            device_action=routed.device_action,
        )
        if failed:
            step.reason = summary
            step.card = step.telemetry = None
        else:
            step.summary = summary
        return step

    async def _run_planner(self, clause: str) -> StepResult:
        if self.plan is None:
            return StepResult(clause, ok=False, reason="I didn't understand that part", planner=True)
        async with self._plan_lock:
            said = await self.plan(clause)
        cleaned, follow_up = extract_follow_up(said or "")
        cleaned = sanitize_spoken_text(cleaned).strip()
        if follow_up and cleaned:
            return StepResult(clause, planner=True, question=cleaned)
        if not cleaned:
            return StepResult(clause, ok=False, reason="I got no answer for that", planner=True)
        return StepResult(clause, summary=cleaned, planner=True)

    # ------------------------------------------------------------------ merge
    def _outcome(self, steps: list[StepResult]) -> CompoundOutcome:
        ok_steps = [s for s in steps if s.ok and not s.held and not s.skipped]
        carded = [s for s in ok_steps if s.card]
        best = max(carded, key=lambda s: _CARD_PRIORITY.get(s.tool, 0), default=None)  # first wins a tie
        card = best.card if best else None
        telemetry: list[dict[str, Any]] = []
        for s in ok_steps:
            tele = s.telemetry
            if tele and tele not in telemetry and (tele is not card or s.tool in ("timers", "")):
                telemetry.append(tele)
        hold: PendingAction | None = None
        first_held = next((s for s in steps if s.held), None)
        if first_held is not None and not any(s.question and not s.held for s in steps):
            hold = PendingAction(
                first_held.tool, dict(first_held.held.args), first_held.held.question, device=self.device
            )
        return CompoundOutcome(
            reply=merge_reply(steps),
            steps=steps,
            card=card,
            card_intent=best.intent if best else "",
            telemetry=telemetry,
            device_actions=[s.device_action for s in ok_steps if s.device_action],
            hold=hold,
            follow_up=any(s.held or s.question for s in steps),
        )

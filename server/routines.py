"""Voice-made automations: a spoken phrase or a time of day runs a short list of tool calls and sentences."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable

from server.interaction_log import CURRENT_TURN

logger = logging.getLogger("torva.routines")

MAX_STEPS = 12
TICK_SECONDS = 15
# A routine must never be able to rewrite Torva itself or recursively start more routines.
FORBIDDEN_TOOLS = frozenset({"routines", "self_improve", "capabilities"})
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_LEAD_RE = re.compile(r"^(?:run|start|do|play)\s+")
_TRAIL_RE = re.compile(r"(?<!\s)\s+(?:routine|please)$")
_RESERVED_PHRASES = frozenset(
    {
        "stop", "cancel", "nevermind", "never mind", "quiet", "hush", "pause", "resume", "play", "next", "skip", "previous",
        "mute", "unmute", "yes", "no", "snooze", "volume up", "volume down", "louder", "quieter", "dismiss", "abort",
    }
)
DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def normalise_phrase(text: str) -> str:
    """Lowercase, drop punctuation and a leading 'run' or trailing 'routine' so loose wording still matches."""
    # Same edge-filler handling as the router, so "hey torva good morning" and "good morning, thanks" still match.
    from server.router import _normalize

    t = re.sub(r"[^a-z0-9' ]+", " ", _normalize(str(text or "")[:300]))
    t = " ".join(t.split())
    for _ in range(2):
        t = _TRAIL_RE.sub("", _LEAD_RE.sub("", t)).strip()
    return t


class RoutineError(ValueError):
    """A routine definition that cannot be saved."""


@dataclass
class Routine:
    id: str
    name: str
    trigger: dict[str, Any]
    steps: list[dict[str, Any]]
    enabled: bool = True
    created: float = field(default_factory=time.time)
    last_run: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "name": self.name, "trigger": self.trigger, "steps": self.steps,
            "enabled": self.enabled, "created": self.created, "last_run": self.last_run,
        }


def validate_definition(trigger: dict[str, Any], steps: list[dict[str, Any]]) -> None:
    """Structure checks that do not need the tool registry."""
    kind = trigger.get("kind")
    if kind == "voice":
        phrase = normalise_phrase(str(trigger.get("phrase") or ""))
        if not phrase:
            raise RoutineError("a voice trigger needs a phrase")
        # A spoken routine is matched before the router, so a phrase like "stop" would make Torva impossible to silence.
        if phrase in _RESERVED_PHRASES:
            raise RoutineError(f"{phrase} is a command Torva already understands, so it can't start a routine")
    elif kind == "time":
        if not _TIME_RE.match(str(trigger.get("time") or "")):
            raise RoutineError("time must look like 06:45")
        days = trigger.get("days")
        if not isinstance(days, list) or not days or not all(isinstance(d, int) and 0 <= d <= 6 for d in days):
            raise RoutineError("days must be numbers from 0 (Monday) to 6 (Sunday)")
    else:
        raise RoutineError("trigger kind must be voice or time")
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS:
        raise RoutineError(f"a routine needs one to {MAX_STEPS} steps")
    for step in steps:
        if not isinstance(step, dict):
            raise RoutineError("each step must be an object")
        if "say" in step:
            text = str(step["say"]).strip()
            if not text or len(text) > 300:
                raise RoutineError("a say step needs 1 to 300 characters")
        elif isinstance(step.get("tool"), str) and step["tool"]:
            if not isinstance(step.get("args", {}), dict):
                raise RoutineError("step args must be an object")
        else:
            raise RoutineError("each step needs a tool or a say")


class RoutineStore:
    """SQLite table of routines (in memory when `path` is None)."""

    def __init__(self, path: Path | None = None) -> None:
        self._lock = threading.Lock()
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path) if path is not None else ":memory:", check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock, self._db:
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS routines (id TEXT PRIMARY KEY, name TEXT UNIQUE, trigger_json TEXT, "
                "steps_json TEXT, enabled INTEGER, created REAL, last_run REAL)"
            )

    @staticmethod
    def _row(row: sqlite3.Row) -> Routine:
        return Routine(
            id=row["id"], name=row["name"], trigger=json.loads(row["trigger_json"]), steps=json.loads(row["steps_json"]),
            enabled=bool(row["enabled"]), created=float(row["created"]), last_run=row["last_run"],
        )

    def create(self, name: str, trigger: dict[str, Any], steps: list[dict[str, Any]]) -> Routine:
        clean = " ".join(str(name or "").split())
        if not clean or len(clean) > 60:
            raise RoutineError("a routine needs a name of up to 60 characters")
        validate_definition(trigger, steps)
        if self.get(clean) is not None:
            raise RoutineError(f"I already have a routine called {clean}")
        routine = Routine(id=uuid.uuid4().hex[:8], name=clean, trigger=trigger, steps=steps)
        try:
            with self._lock, self._db:
                self._db.execute(
                    "INSERT INTO routines (id, name, trigger_json, steps_json, enabled, created, last_run) VALUES (?,?,?,?,1,?,NULL)",
                    (routine.id, routine.name, json.dumps(trigger), json.dumps(steps), routine.created),
                )
        except sqlite3.IntegrityError:
            raise RoutineError(f"I already have a routine called {clean}") from None
        return routine

    def list(self) -> list[Routine]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM routines ORDER BY created").fetchall()
        return [self._row(r) for r in rows]

    def get(self, key: str) -> Routine | None:
        needle = " ".join(str(key or "").lower().split())
        for routine in self.list():
            if routine.id == key or routine.name.lower() == needle:
                return routine
        return None

    def delete(self, key: str) -> bool:
        routine = self.get(key)
        if routine is None:
            return False
        with self._lock, self._db:
            self._db.execute("DELETE FROM routines WHERE id = ?", (routine.id,))
        return True

    def set_enabled(self, key: str, enabled: bool) -> bool:
        routine = self.get(key)
        if routine is None:
            return False
        with self._lock, self._db:
            self._db.execute("UPDATE routines SET enabled = ? WHERE id = ?", (1 if enabled else 0, routine.id))
        return True

    def mark_run(self, routine_id: str, when: float | None = None) -> None:
        with self._lock, self._db:
            self._db.execute("UPDATE routines SET last_run = ? WHERE id = ?", (when or time.time(), routine_id))

    def match_voice(self, text: str) -> Routine | None:
        """The enabled routine whose spoken phrase equals `text` once both are normalised."""
        spoken = normalise_phrase(text)
        if not spoken:
            return None
        for routine in self.list():
            if routine.enabled and routine.trigger.get("kind") == "voice":
                if normalise_phrase(str(routine.trigger.get("phrase"))) == spoken:
                    return routine
        return None


Say = Callable[[str, Any], Awaitable[None]]


class RoutineRunner:
    """Runs routines: on a spoken match, from the clock, or when asked."""

    def __init__(
        self,
        store: RoutineStore,
        execute: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
        say: Say,
        timezone: str = "",
    ) -> None:
        self._store = store
        self._execute = execute
        self._say = say
        self._tz = None
        if timezone:
            with contextlib.suppress(Exception):
                from zoneinfo import ZoneInfo

                self._tz = ZoneInfo(timezone)

    def now(self) -> datetime:
        return datetime.now(self._tz) if self._tz is not None else datetime.now()

    def match_voice(self, text: str) -> Routine | None:
        return self._store.match_voice(text)

    async def loop(self) -> None:
        while True:
            try:
                await self.tick(self.now())
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("routine tick failed")
            await asyncio.sleep(TICK_SECONDS)

    async def tick(self, now: datetime) -> list[str]:
        """Start every enabled time routine due at `now` that has not already run today. Returns their names."""
        fired: list[str] = []
        hhmm = now.strftime("%H:%M")
        for routine in self._store.list():
            trig = routine.trigger
            if not routine.enabled or trig.get("kind") != "time":
                continue
            if now.weekday() not in trig.get("days", []) or trig.get("time") != hhmm:
                continue
            if routine.last_run is not None and datetime.fromtimestamp(routine.last_run, now.tzinfo).date() == now.date():
                continue
            self._store.mark_run(routine.id, now.timestamp())
            fired.append(routine.name)
            await self.run(routine)
        return fired

    async def run(self, routine: Routine, device: Any = None) -> int:
        """Run the steps in order. A failing step is recorded and the rest still run. Returns how many succeeded."""
        ok = 0
        for index, step in enumerate(routine.steps, start=1):
            try:
                if "say" in step:
                    await self._say(str(step["say"]), device)
                else:
                    result = await self._execute(str(step["tool"]), dict(step.get("args") or {}))
                    if isinstance(result, dict) and result.get("summary") and _failed(result):
                        raise RuntimeError(str(result["summary"]))
                ok += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._note(f"routine {routine.name} step {index} failed: {exc}")
        if routine.trigger.get("kind") != "time":
            self._store.mark_run(routine.id)
        return ok

    @staticmethod
    def _note(message: str) -> None:
        logger.warning(message)
        turn = CURRENT_TURN.get()
        if turn is not None:
            turn.note(message)


def _failed(result: dict[str, Any]) -> bool:
    from server.llm import tool_result_failed

    return tool_result_failed("routine", result)


class RoutineService:
    """Process-wide handle the routines tool uses (same pattern as THEME and PERSONA)."""

    def __init__(self) -> None:
        self.store: RoutineStore | None = None
        self.runner: RoutineRunner | None = None
        self.tool_names: Callable[[], list[str]] = lambda: []

    def attach(self, store: RoutineStore, runner: RoutineRunner, tool_names: Callable[[], list[str]]) -> None:
        self.store, self.runner, self.tool_names = store, runner, tool_names


ROUTINES = RoutineService()


def describe_when(trigger: dict[str, Any]) -> str:
    if trigger.get("kind") == "voice":
        return f'when you say "{trigger.get("phrase")}"'
    days = sorted(set(trigger.get("days") or []))
    if days == [0, 1, 2, 3, 4]:
        label = "every weekday"
    elif days == list(range(7)):
        label = "every day"
    elif days == [5, 6]:
        label = "every weekend"
    else:
        label = "on " + ", ".join(DAY_NAMES[d][:3] for d in days)
    hour, minute = (int(x) for x in str(trigger.get("time")).split(":"))
    clock = f"{hour % 12 or 12}:{minute:02d} {'AM' if hour < 12 else 'PM'}"
    return f"{label} at {clock}"

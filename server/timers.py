"""Async timer and alarm manager with SQLite persistence, media, and ascending volume."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, tzinfo
from datetime import time as dtime
from pathlib import Path
from typing import Any, Awaitable, Callable

logger = logging.getLogger("torva.timers")

# Something that came due while the server was down rings late only inside this window; beyond it, it is recorded as
# missed and announced once ("While I was away you missed ..."). TORVA_MISSED_GRACE_S overrides the default.
MISSED_GRACE_SECONDS = 120.0
# Announced missed-alarm rows are kept this long (for the audit trail) and then pruned.
MISSED_KEEP_SECONDS = 30 * 86400
# A wall-clock step bigger than this (versus the monotonic clock) counts as a clock jump.
CLOCK_JUMP_SECONDS = 30.0
# At most this many missed items are listed in the spoken summary; the rest become "and N more".
MISSED_SPOKEN_MAX = 5

# A timer longer than this is almost certainly a mis-heard number ("99999999 minutes"). It also keeps fire_at inside
# SQLite's INTEGER/REAL range: one out-of-range row made every later _persist() fail and lost all timers on restart.
MAX_TIMER_SECONDS = 7 * 86400
# "Stop the alarm" and "snooze" refer to what just went off for this long afterwards.
RINGING_SECONDS = 600.0
# An alarm plays on the display until somebody turns it off, so it stays answerable that long.
ALARM_RINGING_SECONDS = 6 * 3600.0


def _clamp_level(value: Any, default: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(10, n))


@dataclass
class TimerEntry:
    """Represents a countdown timer, scheduled alarm, or reminder."""

    id: str
    kind: str  # "timer", "alarm", or "reminder"
    label: str
    total_seconds: int
    fire_at: float
    created_at: float = field(default_factory=time.time)
    repeat_daily: bool = False
    reminder_id: int | None = None
    volume_level: int | None = None
    ascending: bool = False
    ascending_start: int = 2
    ascending_max: int = 9
    ascending_step_sec: int = 60
    media: dict[str, Any] | None = None
    wall_hhmm: str | None = None  # alarms: the local wall-clock time ("07:00"), so a daily repeat survives DST
    days: list[int] | None = None  # a repeating alarm limited to some days, Monday is 0; None is every day
    dated: bool = False  # an alarm for one named day ("friday at 7"), so its date must survive a clock change
    paused_remaining: int | None = None  # a paused timer: what was left; it never fires until resumed

    def remaining_seconds(self, now: float | None = None) -> int:
        """Return non-negative integer seconds remaining until expiration."""
        if self.paused_remaining is not None:
            return self.paused_remaining
        ref = now if now is not None else time.time()
        return max(0, int(round(self.fire_at - ref)))

    def to_dict(self, now: float | None = None) -> dict[str, Any]:
        """Serialize timer entry for JSON API and WebSocket frames."""
        rem = self.remaining_seconds(now)
        media = self.media if isinstance(self.media, dict) else None
        return {
            "id": self.id,
            "kind": self.kind,
            "label": self.label,
            "total_seconds": self.total_seconds,
            "remaining_seconds": rem,
            "fire_at": self.fire_at,
            "created_at": self.created_at,
            # The Echo re-arms a daily alarm by itself, so one that skips some days is sent as a single alarm each time.
            "repeat_daily": self.repeat_daily and not self.days,
            "repeat": repeat_words(self) if self.repeat_daily else "",
            "paused": self.paused_remaining is not None,
            "paused_remaining": self.paused_remaining,
            "reminder_id": self.reminder_id,
            "volume_level": self.volume_level,
            "ascending": self.ascending,
            "ascending_start": self.ascending_start,
            "ascending_max": self.ascending_max,
            "ascending_step_sec": self.ascending_step_sec,
            "media": media,
            "media_json": json.dumps(media, ensure_ascii=False) if media else None,
        }


def _grace_from_env() -> float:
    raw = os.environ.get("TORVA_MISSED_GRACE_S")
    if raw is None or not raw.strip():
        return MISSED_GRACE_SECONDS
    try:
        value = float(raw)
    except ValueError:
        logger.warning("Ignoring TORVA_MISSED_GRACE_S=%r: not a number", raw)
        return MISSED_GRACE_SECONDS
    if not math.isfinite(value) or value < 0:
        logger.warning("Ignoring TORVA_MISSED_GRACE_S=%r: must be a non-negative number", raw)
        return MISSED_GRACE_SECONDS
    return value


def _next_wall_occurrence(
    hour: int, minute: int, after: float, tz: tzinfo | None = None, days: list[int] | None = None
) -> float:
    """Epoch seconds of the first local hh:mm strictly after `after`, on one of `days` when given.

    Works on wall-clock dates, not +86400, so an alarm set for 07:00 stays at 07:00 across a DST change.
    """
    base = datetime.fromtimestamp(after, tz)
    for add_days in range(0, 9):
        candidate = datetime.combine(base.date() + timedelta(days=add_days), dtime(hour % 24, minute % 60), tzinfo=tz)
        stamp = candidate.timestamp()
        if stamp > after and (not days or candidate.weekday() in days):
            return stamp
    return after + 86400.0  # unreachable in practice; never loops forever on a broken clock


def _parse_hhmm(value: str | None) -> tuple[int, int] | None:
    if not value:
        return None
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", value.strip())
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        return None
    return hour, minute


_DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def repeat_words(entry: TimerEntry) -> str:
    """ "every day", "every weekday", "every Monday and Friday"; for a repeating alarm."""
    days = sorted(set(entry.days or []))
    if not days or len(days) == 7:
        return "every day"
    if days == [0, 1, 2, 3, 4]:
        return "every weekday"
    if days == [5, 6]:
        return "every weekend"
    names = [_DAY_NAMES[d] for d in days]
    return "every " + (names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1])


def _wall_time(entry: TimerEntry, tz: tzinfo | None) -> tuple[int, int]:
    parsed = _parse_hhmm(entry.wall_hhmm)
    if parsed is not None:
        return parsed
    local = datetime.fromtimestamp(entry.fire_at, tz)
    return local.hour, local.minute


class TimerManager:
    """Tracks active timers and alarms and invokes async callbacks on fire.

    Anything that came due while the server was down (beyond `missed_grace_seconds`) is not rung hours late: it is
    recorded once in the `missed_alarms` table and handed out by `pop_missed()` / `announce_missed()`.
    """

    def __init__(
        self,
        on_fire: Callable[[TimerEntry], Awaitable[None]] | None = None,
        on_change: Callable[[list[dict[str, Any]]], Awaitable[None]] | None = None,
        db_path: str | Path | None = None,
        *,
        missed_grace_seconds: float | None = None,
        tz: tzinfo | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._entries: dict[str, TimerEntry] = {}
        self._rang: list[tuple[TimerEntry, float]] = []  # fired and not answered yet, oldest first, and when
        self._on_fire = on_fire
        self._on_change = on_change
        self.on_dismiss: Callable[[TimerEntry], Awaitable[None]] | None = None  # silences the displays
        self._task: asyncio.Task[None] | None = None
        self._db_path: Path | None = Path(db_path) if db_path else None
        self._tz = tz  # None: the system local zone
        self._clock: Callable[[], float] = clock if clock is not None else (lambda: time.time())
        grace = _grace_from_env() if missed_grace_seconds is None else float(missed_grace_seconds)
        self._grace = grace if math.isfinite(grace) and grace >= 0 else MISSED_GRACE_SECONDS
        self._missed: dict[str, dict[str, Any]] = {}
        self._last_wall = self._clock()
        self._last_mono = time.monotonic()
        if self._db_path is not None:
            self._init_db()
            self._load_persisted()
            self._load_missed()
        now = self._clock()
        self._reanchor_future(now)
        self.recover_missed(now)

    # ------------------------------------------------------------------ SQLite
    def _connect(self) -> sqlite3.Connection:
        assert self._db_path is not None
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self._db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS timers (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    label TEXT NOT NULL,
                    total_seconds INTEGER NOT NULL,
                    fire_at REAL NOT NULL,
                    created_at REAL NOT NULL,
                    repeat_daily INTEGER NOT NULL DEFAULT 0,
                    reminder_id INTEGER,
                    volume_level INTEGER,
                    ascending INTEGER NOT NULL DEFAULT 0,
                    ascending_start INTEGER NOT NULL DEFAULT 2,
                    ascending_max INTEGER NOT NULL DEFAULT 9,
                    ascending_step_sec INTEGER NOT NULL DEFAULT 60,
                    media_json TEXT
                )
                """
            )
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(timers)").fetchall()}
            migrations: dict[str, str] = {
                "reminder_id": "INTEGER",
                "volume_level": "INTEGER",
                "ascending": "INTEGER NOT NULL DEFAULT 0",
                "ascending_start": "INTEGER NOT NULL DEFAULT 2",
                "ascending_max": "INTEGER NOT NULL DEFAULT 9",
                "ascending_step_sec": "INTEGER NOT NULL DEFAULT 60",
                "media_json": "TEXT",
                "wall_hhmm": "TEXT",
                "days": "TEXT",
                "dated": "INTEGER NOT NULL DEFAULT 0",
                "paused_remaining": "INTEGER",
            }
            for column, ddl in migrations.items():
                if column not in cols:
                    conn.execute(f"ALTER TABLE timers ADD COLUMN {column} {ddl}")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS missed_alarms (
                    key TEXT PRIMARY KEY,
                    entry_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    label TEXT NOT NULL,
                    total_seconds INTEGER NOT NULL DEFAULT 0,
                    fire_at REAL NOT NULL,
                    repeat_daily INTEGER NOT NULL DEFAULT 0,
                    reminder_id INTEGER,
                    recorded_at REAL NOT NULL,
                    announced INTEGER NOT NULL DEFAULT 0,
                    announced_at REAL
                )
                """
            )
            conn.commit()

    def _load_persisted(self) -> None:
        # Everything is loaded, however overdue; recover_missed() then splits "rings now" from "missed".
        try:
            with self._connect() as conn:
                rows = conn.execute("SELECT * FROM timers ORDER BY fire_at ASC").fetchall()
        except sqlite3.Error:
            logger.exception("Could not read persisted timers from %s", self._db_path)
            return
        for row in rows:
            keys = set(row.keys())
            media: dict[str, Any] | None = None
            raw_media = row["media_json"] if "media_json" in keys else None
            if raw_media:
                try:
                    parsed = json.loads(raw_media)
                    if isinstance(parsed, dict):
                        media = parsed
                except (json.JSONDecodeError, TypeError):
                    media = None
            volume_raw = row["volume_level"] if "volume_level" in keys else None
            volume_level = _clamp_level(volume_raw, 5) if volume_raw is not None else None
            entry = TimerEntry(
                id=row["id"],
                kind=row["kind"],
                label=row["label"],
                total_seconds=int(row["total_seconds"]),
                fire_at=float(row["fire_at"]),
                created_at=float(row["created_at"]),
                repeat_daily=bool(row["repeat_daily"]),
                reminder_id=row["reminder_id"] if "reminder_id" in keys else None,
                volume_level=volume_level,
                ascending=bool(row["ascending"]) if "ascending" in keys and row["ascending"] is not None else False,
                ascending_start=_clamp_level(row["ascending_start"], 2) if "ascending_start" in keys and row["ascending_start"] is not None else 2,
                ascending_max=_clamp_level(row["ascending_max"], 9) if "ascending_max" in keys and row["ascending_max"] is not None else 9,
                ascending_step_sec=max(1, int(row["ascending_step_sec"])) if "ascending_step_sec" in keys and row["ascending_step_sec"] is not None else 60,
                media=media,
                wall_hhmm=row["wall_hhmm"] if "wall_hhmm" in keys else None,
                days=[int(d) for d in str(row["days"]) if d in "0123456"] or None if row["days"] else None,
                dated=bool(row["dated"]),
                paused_remaining=row["paused_remaining"],
            )
            self._entries[entry.id] = entry

    def _persist(self) -> None:
        if self._db_path is None:
            return
        try:
            with self._connect() as conn:
                conn.execute("DELETE FROM timers")
                conn.executemany(
                    """
                    INSERT INTO timers (
                        id, kind, label, total_seconds, fire_at, created_at, repeat_daily, reminder_id,
                        volume_level, ascending, ascending_start, ascending_max, ascending_step_sec, media_json, wall_hhmm,
                        days, dated, paused_remaining
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            e.id,
                            e.kind,
                            e.label,
                            e.total_seconds,
                            e.fire_at,
                            e.created_at,
                            1 if e.repeat_daily else 0,
                            e.reminder_id,
                            e.volume_level,
                            1 if e.ascending else 0,
                            e.ascending_start,
                            e.ascending_max,
                            e.ascending_step_sec,
                            json.dumps(e.media, ensure_ascii=False) if e.media else None,
                            e.wall_hhmm,
                            "".join(str(d) for d in e.days) if e.days else None,
                            1 if e.dated else 0,
                            e.paused_remaining,
                        )
                        for e in self._entries.values()
                    ],
                )
                conn.commit()
        except (sqlite3.Error, OverflowError):
            logger.exception("Could not persist timers to %s", self._db_path)

    @property
    def tz(self) -> tzinfo | None:
        """Zone alarms are interpreted in (None: the system local zone)."""
        return self._tz

    # ------------------------------------------------------------ missed alarms
    def _load_missed(self) -> None:
        """Reload the missed-alarm ledger (announced flags included) and prune old announced rows."""
        try:
            with self._connect() as conn:
                conn.execute(
                    "DELETE FROM missed_alarms WHERE announced = 1 AND COALESCE(announced_at, recorded_at) < ?",
                    (self._clock() - MISSED_KEEP_SECONDS,),
                )
                conn.commit()
                rows = conn.execute("SELECT * FROM missed_alarms ORDER BY fire_at ASC").fetchall()
        except sqlite3.Error:
            logger.exception("Could not read the missed-alarm ledger from %s", self._db_path)
            return
        for row in rows:
            self._missed[row["key"]] = {
                "key": row["key"],
                "id": row["entry_id"],
                "kind": row["kind"],
                "label": row["label"],
                "total_seconds": int(row["total_seconds"] or 0),
                "fire_at": float(row["fire_at"]),
                "repeat_daily": bool(row["repeat_daily"]),
                "reminder_id": row["reminder_id"],
                "recorded_at": float(row["recorded_at"]),
                "announced": bool(row["announced"]),
            }

    def _store_missed(self, record: dict[str, Any]) -> None:
        if self._db_path is None:
            return
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO missed_alarms (
                        key, entry_id, kind, label, total_seconds, fire_at, repeat_daily, reminder_id, recorded_at, announced
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                    """,
                    (
                        record["key"], record["id"], record["kind"], record["label"], record["total_seconds"],
                        record["fire_at"], 1 if record["repeat_daily"] else 0, record["reminder_id"], record["recorded_at"],
                    ),
                )
                conn.commit()
        except (sqlite3.Error, OverflowError):
            logger.exception("Could not record missed %s %s", record["kind"], record["id"])

    def _reanchor_future(self, now: float) -> None:
        """Repair entries scheduled implausibly far ahead: the clock stepped backwards while the server was down.

        A countdown timer keeps at most its own duration; an alarm goes back to the next time its wall-clock hh:mm occurs.
        """
        for entry in self._entries.values():
            ahead = entry.fire_at - now
            if entry.kind == "timer":
                if ahead > entry.total_seconds + CLOCK_JUMP_SECONDS:
                    entry.fire_at = now + entry.total_seconds
            elif entry.kind == "alarm" and not entry.dated:
                if ahead > max(entry.total_seconds, 86400) + 2 * 3600:
                    hour, minute = _wall_time(entry, self._tz)
                    entry.fire_at = _next_wall_occurrence(hour, minute, now, self._tz, entry.days)

    def recover_missed(self, now: float | None = None, grace: float | None = None) -> list[dict[str, Any]]:
        """Move anything overdue by more than the grace into the missed ledger; returns the newly missed items.

        Idempotent: an item is keyed by (id, original fire time), so running this again, or restarting before the
        announcement, never records or announces it twice. A repeating alarm is rescheduled to its next occurrence.
        Called automatically when the manager starts; entries inside the grace stay and ring on the next tick.
        """
        ref = self._clock() if now is None else now
        window = self._grace if grace is None else max(0.0, grace)
        overdue = sorted(
            (e for e in self._entries.values() if e.paused_remaining is None and e.fire_at < ref - window),
            key=lambda e: e.fire_at,
        )
        if not overdue:
            return []
        fresh: list[dict[str, Any]] = []
        for entry in overdue:
            key = f"{entry.id}@{int(entry.fire_at)}"
            if key not in self._missed:
                record = {
                    "key": key, "id": entry.id, "kind": entry.kind, "label": entry.label,
                    "total_seconds": entry.total_seconds, "fire_at": entry.fire_at, "repeat_daily": entry.repeat_daily,
                    "reminder_id": entry.reminder_id, "recorded_at": ref, "announced": False,
                }
                self._missed[key] = record
                self._store_missed(record)
                fresh.append(dict(record))
            if entry.kind == "alarm" and entry.repeat_daily:
                hour, minute = _wall_time(entry, self._tz)
                entry.wall_hhmm = f"{hour:02d}:{minute:02d}"
                entry.fire_at = _next_wall_occurrence(hour, minute, ref, self._tz, entry.days)
                entry.created_at = ref
                entry.total_seconds = max(1, int(entry.fire_at - ref))
            else:
                self._entries.pop(entry.id, None)
        self._persist()
        if fresh:
            logger.info("Recorded %d missed timer(s)/alarm(s)", len(fresh))
        return fresh

    def peek_missed(self) -> list[dict[str, Any]]:
        """Missed items not yet announced, oldest first, without marking them."""
        items = [dict(r) for r in self._missed.values() if not r["announced"]]
        items.sort(key=lambda r: r["fire_at"])
        return items

    def recent_missed(self, max_age_seconds: float = 2 * 86400) -> list[dict[str, Any]]:
        """Missed items recorded in the last `max_age_seconds`, announced or not ("did I miss an alarm?")."""
        cutoff = self._clock() - max_age_seconds
        items = [dict(r) for r in self._missed.values() if r["recorded_at"] >= cutoff]
        items.sort(key=lambda r: r["fire_at"])
        return items

    def pop_missed(self) -> list[dict[str, Any]]:
        """Return the unannounced missed items (oldest first) and mark them announced, persistently."""
        items = self.peek_missed()
        if not items:
            return []
        stamp = self._clock()
        for item in items:
            self._missed[item["key"]]["announced"] = True
        if self._db_path is not None:
            try:
                with self._connect() as conn:
                    conn.executemany(
                        "UPDATE missed_alarms SET announced = 1, announced_at = ? WHERE key = ?",
                        [(stamp, item["key"]) for item in items],
                    )
                    conn.commit()
            except sqlite3.Error:
                logger.exception("Could not persist the announced flag; these may be announced again after a restart")
        return items

    def announce_missed(self, now: float | None = None) -> str:
        """Pop the missed items and return the spoken summary ("" when nothing was missed)."""
        return self.describe_missed(self.pop_missed(), now)

    def describe_missed(self, items: list[dict[str, Any]], now: float | None = None) -> str:
        """The spoken summary for `items`, with days worded relative to this manager's clock and zone."""
        return missed_summary(items, now=self._clock() if now is None else now, tz=self._tz)

    def _detect_clock_step(self, wall: float, mono: float) -> float:
        """Seconds the wall clock moved relative to the monotonic clock since the last look (negative: backwards)."""
        step = (wall - self._last_wall) - (mono - self._last_mono)
        self._last_wall, self._last_mono = wall, mono
        return step if abs(step) >= CLOCK_JUMP_SECONDS else 0.0

    def handle_clock_step(self, step: float, now: float | None = None) -> None:
        """React to a backwards wall-clock step: timers keep their remaining time, alarms stay on their wall time."""
        if step >= 0:
            return
        ref = self._clock() if now is None else now
        for entry in self._entries.values():
            if entry.kind == "timer":
                entry.fire_at += step
            elif entry.kind == "alarm" and not entry.dated:
                hour, minute = _wall_time(entry, self._tz)
                entry.fire_at = _next_wall_occurrence(hour, minute, ref, self._tz, entry.days)
        logger.warning("Wall clock stepped back %.0fs; re-anchored %d timer(s)", -step, len(self._entries))
        self._persist()

    # ---------------------------------------------------------------- lifecycle
    def start(self) -> None:
        """Start background timer monitor task if not already running."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        """Stop background timer monitor task."""
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _notify_change(self) -> None:
        self._persist()
        if self._on_change is not None:
            await self._on_change(self.list_active())

    async def _run_loop(self) -> None:
        while True:
            await asyncio.sleep(0.5)
            try:
                self.handle_clock_step(self._detect_clock_step(self._clock(), time.monotonic()))
                await self.check_expired()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Timer monitor iteration failed; continuing")

    async def check_expired(self, now: float | None = None) -> list[TimerEntry]:
        """Fire and remove any timers/alarms whose fire_at <= now."""
        ref = now if now is not None else self._clock()
        expired = [e for e in self._entries.values() if e.paused_remaining is None and e.fire_at <= ref]
        if not expired:
            return []
        for entry in expired:
            self._entries.pop(entry.id, None)
        self._rang.extend((entry, ref) for entry in expired)
        for entry in expired:
            if self._on_fire is not None:
                try:
                    await self._on_fire(entry)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # The timers were already removed above: an error here must not drop the others that expired in
                    # the same tick, nor skip re-arming a daily alarm.
                    logger.exception("on_fire failed for %s %s", entry.kind, entry.id)
            if entry.kind == "alarm" and entry.repeat_daily:
                hour, minute = _wall_time(entry, self._tz)
                nxt = _next_wall_occurrence(hour, minute, ref, self._tz, entry.days)
                clone = TimerEntry(
                    id=uuid.uuid4().hex[:8],
                    kind="alarm",
                    label=entry.label,
                    total_seconds=max(1, int(nxt - self._clock())),
                    fire_at=nxt,
                    created_at=self._clock(),
                    repeat_daily=True,
                    days=entry.days,
                    wall_hhmm=f"{hour:02d}:{minute:02d}",
                    volume_level=entry.volume_level,
                    ascending=entry.ascending,
                    ascending_start=entry.ascending_start,
                    ascending_max=entry.ascending_max,
                    ascending_step_sec=entry.ascending_step_sec,
                    media=dict(entry.media) if entry.media else None,
                )
                self._entries[clone.id] = clone
        await self._notify_change()
        return expired

    # --------------------------------------------------------------- mutations
    async def add_timer(
        self,
        duration_seconds: int,
        label: str = "Timer",
        *,
        id: str | None = None,
    ) -> TimerEntry:
        """Create and register a countdown timer."""
        duration = max(1, int(duration_seconds))
        if duration > MAX_TIMER_SECONDS:
            raise ValueError(f"A timer can be at most {MAX_TIMER_SECONDS // 86400} days long.")
        now = self._clock()
        clean_label = re.sub(r"\s+timer$", "", label.strip(), flags=re.I) or "Timer"  # said as "your {label} timer"
        entry = TimerEntry(
            id=id or uuid.uuid4().hex[:8],
            kind="timer",
            label=clean_label,
            total_seconds=duration,
            fire_at=now + duration,
            created_at=now,
        )
        self._entries[entry.id] = entry
        await self._notify_change()
        return entry

    async def add_alarm(
        self,
        hour: int,
        minute: int,
        label: str = "Alarm",
        *,
        repeat_daily: bool = False,
        id: str | None = None,
        volume_level: int | None = None,
        ascending: bool = False,
        ascending_start: int = 2,
        ascending_max: int = 9,
        ascending_step_sec: int = 60,
        media: dict[str, Any] | None = None,
        days: list[int] | None = None,
        on: date | None = None,
    ) -> TimerEntry:
        """Create and register an alarm for the next occurrence of hour:minute.

        `days` (Monday is 0) repeats it on those days only; `on` rings it once on that date.
        """
        now_ts = self._clock()
        days = sorted(set(days)) if days and not on and set(days) != set(range(7)) else None
        # Wall-clock arithmetic, not "now + N seconds": the gap to 07:00 is an hour shorter or longer across a DST change.
        fire_at = _next_wall_occurrence(hour % 24, minute % 60, now_ts, self._tz, days)
        if on is not None:
            fire_at = datetime.combine(on, dtime(hour % 24, minute % 60), tzinfo=self._tz).timestamp()
            if fire_at <= now_ts:
                raise ValueError("That time has already passed.")
        delta_s = max(1, int(fire_at - now_ts))
        clean_label = label.strip() or f"Alarm {hour:02d}:{minute:02d}"
        vol = _clamp_level(volume_level, 5) if volume_level is not None else None
        a_start = _clamp_level(ascending_start, 2)
        a_max = _clamp_level(ascending_max, 9)
        if a_max < a_start:
            a_max = a_start
        entry = TimerEntry(
            id=id or uuid.uuid4().hex[:8],
            kind="alarm",
            label=clean_label,
            total_seconds=delta_s,
            fire_at=fire_at,
            created_at=now_ts,
            repeat_daily=bool(repeat_daily or days) and on is None,
            days=days,
            dated=on is not None,
            wall_hhmm=f"{hour % 24:02d}:{minute % 60:02d}",
            volume_level=vol,
            ascending=bool(ascending),
            ascending_start=a_start,
            ascending_max=a_max,
            ascending_step_sec=max(1, int(ascending_step_sec or 60)),
            media=dict(media) if isinstance(media, dict) else None,
        )
        self._entries[entry.id] = entry
        await self._notify_change()
        return entry

    async def update_alarm(
        self,
        entry_id: str | None = None,
        *,
        hour: int | None = None,
        minute: int = 0,
        volume_level: int | None = None,
        media: dict[str, Any] | None = None,
    ) -> TimerEntry | None:
        """Change a scheduled alarm in place; without an id, the one set most recently ("that alarm")."""
        alarms = [e for e in self._entries.values() if e.kind == "alarm"]
        if entry_id:
            old = next((e for e in alarms if e.id == entry_id), None)
        else:
            old = max(alarms, key=lambda e: e.created_at, default=None)
        if old is None:
            return None
        changes: dict[str, Any] = {}
        if hour is not None:
            now_ts = self._clock()
            fire_at = _next_wall_occurrence(hour % 24, minute % 60, now_ts, self._tz, old.days)
            if old.dated:  # "move my friday alarm to 8" stays on friday
                on = datetime.fromtimestamp(old.fire_at, self._tz).date()
                same_day = datetime.combine(on, dtime(hour % 24, minute % 60), tzinfo=self._tz).timestamp()
                fire_at = same_day if same_day > now_ts else fire_at
            changes.update(
                fire_at=fire_at, total_seconds=max(1, int(fire_at - now_ts)), wall_hhmm=f"{hour % 24:02d}:{minute % 60:02d}"
            )
            if old.label == f"Alarm {old.wall_hhmm}":
                changes["label"] = f"Alarm {hour % 24:02d}:{minute % 60:02d}"
        if volume_level is not None:
            changes.update(volume_level=_clamp_level(volume_level, 5), ascending=False)
        if media is not None:
            changes["media"] = dict(media)
        # A new id, so displays drop the old schedule and fetch the new song instead of keeping the cached one.
        entry = replace(old, id=uuid.uuid4().hex[:8], created_at=self._clock(), **changes)
        del self._entries[old.id]
        self._entries[entry.id] = entry
        await self._notify_change()
        return entry

    def ringing(self, kind: str | None = None, entry_id: str | None = None) -> TimerEntry | None:
        """What just went off and has not been dismissed. It has already left the active list, so "stop the alarm"
        must act on this, never on the next alarm that is still scheduled."""
        now = self._clock()
        self._rang = [
            (e, at) for e, at in self._rang
            if now - at <= (ALARM_RINGING_SECONDS if e.kind == "alarm" else RINGING_SECONDS)
        ]
        for entry, _at in reversed(self._rang):
            if kind in (None, entry.kind) and entry_id in (None, entry.id):
                return entry
        return None

    async def dismiss_ringing(self, kind: str | None = None, entry_id: str | None = None) -> TimerEntry | None:
        entry = self.ringing(kind, entry_id)
        if entry is None:
            return None
        # The display plays one alarm at a time, so answering it answers every alarm still ringing; an older one left
        # behind would later be snoozed into ringing again by an unrelated "stop".
        gone = [e for e, _ in self._rang if e.id == entry.id or entry.kind == e.kind == "alarm"]
        self._rang = [(e, at) for e, at in self._rang if e not in gone]
        if self.on_dismiss is not None:
            for each in gone:
                await self.on_dismiss(each)
        return entry

    async def snooze_ringing(self, seconds: int, entry_id: str | None = None) -> TimerEntry | None:
        """Ring the same alarm again in `seconds`, with its own volume, ramp and song. None when nothing is ringing."""
        source = await self.dismiss_ringing(entry_id=entry_id)
        if source is None:
            return None
        now = self._clock()
        entry = replace(
            source,
            id=uuid.uuid4().hex[:8],
            total_seconds=seconds,
            fire_at=now + seconds,
            created_at=now,
            repeat_daily=False,  # the daily one has already been re-armed for tomorrow
            days=None,
            wall_hhmm=None,
            reminder_id=None,
            media=dict(source.media) if source.media else None,
        )
        self._entries[entry.id] = entry
        await self._notify_change()
        return entry

    async def add_reminder(
        self,
        label: str,
        fire_at: float,
        *,
        reminder_id: int | None = None,
        media: dict[str, Any] | None = None,
    ) -> TimerEntry:
        """Schedule a one-shot reminder at an absolute timestamp."""
        now = self._clock()
        target = max(now + 1.0, float(fire_at))
        clean_label = label.strip() or "Reminder"
        entry = TimerEntry(
            id=uuid.uuid4().hex[:8],
            kind="reminder",
            label=clean_label,
            total_seconds=int(round(target - now)),
            fire_at=target,
            created_at=now,
            reminder_id=reminder_id,
            media=media,
        )
        self._entries[entry.id] = entry
        await self._notify_change()
        return entry

    async def extend(self, entry_id: str, seconds: int) -> TimerEntry | None:
        """Add time to a timer, or take it off when negative; None when the timer is gone."""
        entry = self._entries.get(entry_id)
        extra = int(seconds)
        if entry is None or entry.kind != "timer" or not extra:
            return None
        if entry.total_seconds + extra > MAX_TIMER_SECONDS:
            raise ValueError(f"A timer can be at most {MAX_TIMER_SECONDS // 86400} days long.")
        left = entry.remaining_seconds(self._clock())
        if left + extra <= 0:
            raise ValueError(f"That timer only has {format_duration(left)} left.")
        entry.fire_at += extra
        entry.total_seconds = max(1, entry.total_seconds + extra)
        if entry.paused_remaining is not None:
            entry.paused_remaining += extra
        await self._notify_change()
        return entry

    async def pause(self, entry_id: str) -> TimerEntry | None:
        """Hold a running timer at what it has left; None when it is gone."""
        entry = self._entries.get(entry_id)
        if entry is None or entry.kind != "timer":
            return None
        if entry.paused_remaining is None:
            entry.paused_remaining = max(1, entry.remaining_seconds(self._clock()))
            await self._notify_change()
        return entry

    async def resume(self, entry_id: str) -> TimerEntry | None:
        """Carry on a paused timer from where it stopped."""
        entry = self._entries.get(entry_id)
        if entry is None or entry.kind != "timer":
            return None
        if entry.paused_remaining is not None:
            entry.fire_at = self._clock() + entry.paused_remaining
            entry.paused_remaining = None
            await self._notify_change()
        return entry

    async def restart(self, entry_id: str) -> TimerEntry | None:
        """Start a timer over from its full length."""
        entry = self._entries.get(entry_id)
        if entry is None or entry.kind != "timer":
            return None
        entry.fire_at, entry.paused_remaining = self._clock() + entry.total_seconds, None
        await self._notify_change()
        return entry

    async def skip_next(self, entry_id: str) -> TimerEntry | None:
        """A repeating alarm sits out its next ring and carries on after that; None when it does not repeat."""
        entry = self._entries.get(entry_id)
        if entry is None or entry.kind != "alarm" or not entry.repeat_daily:
            return None
        hour, minute = _wall_time(entry, self._tz)
        entry.fire_at = _next_wall_occurrence(hour, minute, entry.fire_at, self._tz, entry.days)
        entry.total_seconds = max(1, int(entry.fire_at - self._clock()))
        await self._notify_change()
        return entry

    def alarms_at(self, hour: int, minute: int = 0, exact: bool = True) -> list[TimerEntry]:
        """Alarms set for that wall time, soonest first; not `exact` lets 7 mean seven in the evening as well."""
        found = []
        for entry in self._entries.values():
            if entry.kind != "alarm":
                continue
            h, m = _wall_time(entry, self._tz)
            if m == minute and (h == hour if exact else h % 12 == hour % 12):
                found.append(entry)
        return sorted(found, key=lambda e: e.fire_at)

    async def cancel_by_id(self, entry_id: str) -> TimerEntry | None:
        """Cancel a specific timer or alarm by ID."""
        removed = self._entries.pop(entry_id, None)
        if removed is not None:
            await self._notify_change()
        return removed

    async def cancel_matching(
        self,
        kind: str | None = None,
        label_query: str | None = None,
        cancel_all: bool = False,
        total_seconds: int | None = None,
    ) -> list[TimerEntry]:
        """Cancel all, label- or length-matched, or the most recently created matching timer/alarm.

        A label or length that matches nothing cancels nothing: guessing would silently kill an unrelated timer.
        """
        candidates = [e for e in self._entries.values() if kind is None or e.kind == kind]
        if not candidates:
            return []

        if cancel_all:
            removed = list(candidates)
        elif total_seconds:
            removed = [e for e in candidates if e.total_seconds == total_seconds]
        elif label_query:
            q = label_query.strip().lower()
            # "t1" is the timer called t1 before it is any of t10..t19.
            removed = [e for e in candidates if q == e.label.lower()] or [e for e in candidates if q in e.label.lower()]
        else:
            removed = [max(candidates, key=lambda e: e.created_at)]

        for entry in removed:
            self._entries.pop(entry.id, None)
        if removed:
            await self._notify_change()
        return removed

    # ----------------------------------------------------------------- queries
    def list_active(self, kind: str | None = None) -> list[dict[str, Any]]:
        """Return serialized active timers/alarms sorted by soonest expiration."""
        now = self._clock()
        items = [e for e in self._entries.values() if kind is None or e.kind == kind]
        items.sort(key=lambda e: (e.paused_remaining is not None, e.fire_at))
        return [e.to_dict(now) for e in items]


_DAYS = [name.lower() for name in _DAY_NAMES]
# Tool parameter. Names, because models count weekdays from 1 whatever the description says: "weekdays" as numbers came
# back as [1, 2, 3, 4, 5], which rings on Saturday and not on Monday.
DAYS_SCHEMA: dict[str, Any] = {"type": "array", "items": {"type": "string", "enum": _DAYS}}


def day_numbers(raw: list[Any]) -> list[Any]:
    """Day names as numbers, Monday 0. Numbers (from the router) and anything unknown pass through for the caller to check."""
    return [_DAYS.index(d.strip().lower()) if isinstance(d, str) and d.strip().lower() in _DAYS else d for d in raw]


def ringable(active: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What the Echo app may ring by itself. It knows nothing of pausing, so a paused timer is kept from it."""
    return [t for t in active if not t.get("paused")]


def format_duration(seconds: int) -> str:
    """Format a number of seconds as natural spoken English."""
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


def named_entry(entry: TimerEntry) -> str:
    """"pasta timer", "6:30 AM alarm": what to call one after "your"."""
    if entry.label.strip().lower() not in {"", entry.kind}:
        return entry.label if entry.label.lower().endswith(entry.kind) else f"{entry.label} {entry.kind}"
    if entry.kind == "alarm":
        hour, _, minute = (entry.wall_hhmm or datetime.fromtimestamp(entry.fire_at).strftime("%H:%M")).partition(":")
        return f"{int(hour) % 12 or 12}:{minute} {'AM' if int(hour) < 12 else 'PM'} alarm"
    return entry.kind


def timer_card(timers: TimerManager) -> dict[str, Any]:
    """Build the rich timer/alarms card payload for the display UI."""
    from server.later import LATER

    active = timers.list_active()
    return {
        "type": "timer",
        "timers": [t for t in active if t["kind"] == "timer"],
        "alarms": [t for t in active if t["kind"] == "alarm"],
        "reminders": [t for t in active if t["kind"] == "reminder"],
        "later": [{"id": w["id"], "label": w["label"], "fire_at": w["fire_at"]} for w in LATER.waiting()],
        "count": len(active),
        "updated": time.time(),
    }


def timer_speech(entry: TimerEntry | dict[str, Any]) -> str:
    """Natural alert line for a fired timer, alarm, or reminder."""
    if isinstance(entry, TimerEntry):
        kind, label = entry.kind, entry.label
    else:
        kind, label = str(entry.get("kind") or "timer"), str(entry.get("label") or "")
    if kind == "reminder":
        return f"Reminder: {label}."
    if kind == "alarm":
        return f"{label or 'Alarm'}."
    return f"Your {label or 'Timer'} timer is done."


_DEFAULT_ALARM_LABEL = re.compile(r"alarm( \d{1,2}:\d{2})?", re.I)


def _spoken_clock(hour: int, minute: int) -> str:
    if (hour, minute) == (0, 0):
        return "midnight"
    if (hour, minute) == (12, 0):
        return "noon"
    suffix = "am" if hour < 12 else "pm"
    h12 = hour % 12 or 12
    return f"{h12}{suffix}" if minute == 0 else f"{h12}:{minute:02d}{suffix}"


def alarms_spoken(mgr: TimerManager, others: bool = False) -> str:
    """ "You have 3 alarms: 6am, 7:30am for Work and 9:15am." With `others`, everything after the first one."""

    def one(entry: dict[str, Any]) -> str:
        when = datetime.fromtimestamp(entry["fire_at"], mgr.tz)
        label = str(entry["label"] or "")
        named = f" for {label}" if label and not label.lower().startswith("alarm") else ""
        far = f" on {when:%A}" if not entry["repeat"] and entry["fire_at"] - time.time() > 86400 else ""
        return _spoken_clock(when.hour, when.minute) + named + (f", {entry['repeat']}" if entry["repeat"] else far)

    def joined(items: list[str]) -> str:
        return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]

    alarms = [one(e) for e in mgr.list_active("alarm")]
    if not alarms:
        return "You have no alarms set."
    if len(alarms) == 1:
        return f"Your {'only ' if others else ''}alarm is at {alarms[0]}."
    if others:
        return f"{'The other one is' if len(alarms) == 2 else 'The others are'} at {joined(alarms[1:])}."
    return f"You have {len(alarms)} alarms: {joined(alarms)}."


def _article(word: str) -> str:
    return "an" if re.match(r"(?:8|11)(?!\d)", word) else "a"


def _missed_day_suffix(when: datetime, today: datetime) -> str:
    days = (today.date() - when.date()).days
    if days <= 0:
        return ""
    if days == 1:
        return " yesterday"
    if days < 7:
        return f" on {when.strftime('%A')}"
    return f" on {when.day} {when.strftime('%B')}"


def _missed_phrase(item: dict[str, Any], now: float, tz: tzinfo | None) -> str:
    kind = str(item.get("kind") or "timer")
    label = " ".join(str(item.get("label") or "").split())
    try:
        when = datetime.fromtimestamp(float(item["fire_at"]), tz)
        today = datetime.fromtimestamp(now, tz)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        when = today = None  # an unreadable time: say what it was without saying when
    suffix = _missed_day_suffix(when, today) if when is not None and today is not None else ""
    clock = _spoken_clock(when.hour, when.minute) if when is not None else ""
    if kind == "alarm":
        if not label or _DEFAULT_ALARM_LABEL.fullmatch(label):
            core = f"{_article(clock)} {clock} alarm" if clock else "an alarm"
        else:
            noun = label if "alarm" in label.lower() else f"{label} alarm"
            core = f"the {noun}" + (f" at {clock}" if clock else "")
    elif kind == "reminder":
        core = f"a reminder about {label}" if label else "a reminder"
    else:
        if not label or label.lower() == "timer":
            secs = int(item.get("total_seconds") or 0)
            core = f"a timer for {format_duration(secs)}" if secs > 0 else "a timer"
        else:
            core = f"the {label}" if label.lower().endswith("timer") else f"the {label} timer"
    return core + suffix


def missed_summary(items: list[dict[str, Any]], now: float | None = None, tz: tzinfo | None = None) -> str:
    """One spoken line for missed timers/alarms ("" for none): 'While I was away you missed a 7am alarm, and the pasta timer.'"""
    if not items:
        return ""
    ref = time.time() if now is None else now
    phrases = [_missed_phrase(i, ref, tz) for i in items[:MISSED_SPOKEN_MAX]]
    extra = len(items) - len(phrases)
    if extra > 0:
        phrases.append(f"{extra} more")
    if len(phrases) == 1:
        joined = phrases[0]
    elif len(phrases) == 2:
        joined = f"{phrases[0]}, and {phrases[1]}"
    else:
        joined = ", ".join(phrases[:-1]) + f", and {phrases[-1]}"
    return f"While I was away you missed {joined}."

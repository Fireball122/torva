"""Timers and alarms that came due while the server was down are recorded once and announced once, never rung late."""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest

from server.config import Settings
from server.timers import TimerManager, missed_summary
from server.tools import timers as timers_tool

UTC = timezone.utc


class Clock:
    def __init__(self, when: datetime) -> None:
        self.t = when.timestamp()

    def __call__(self) -> float:
        return self.t


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


def make(db: Path, clock: Clock, **kw) -> TimerManager:
    return TimerManager(db_path=db, clock=clock, tz=kw.pop("tz", UTC), **kw)


def london() -> ZoneInfo:
    try:
        return ZoneInfo("Europe/London")
    except ZoneInfoNotFoundError:
        pytest.skip("tz database not available")


@pytest.fixture(autouse=True)
def _no_grace_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TORVA_MISSED_GRACE_S", raising=False)


async def _seed(db: Path) -> Clock:
    """06:30 UTC: a 07:00 alarm and a 40 minute pasta timer (rings 07:10), plus a long 'roast' timer."""
    clock = Clock(utc(2026, 6, 10, 6, 30))
    mgr = make(db, clock)
    await mgr.add_alarm(7, 0, label="")
    await mgr.add_timer(2400, "pasta")
    await mgr.add_timer(6 * 3600, "roast")
    return clock


@pytest.mark.asyncio
async def test_downtime_records_missed_and_speaks_a_summary(tmp_path: Path) -> None:
    db = tmp_path / "timers.db"
    clock = await _seed(db)
    clock.t = utc(2026, 6, 10, 8, 0).timestamp()  # server was down until 08:00
    mgr = make(db, clock)
    assert [t["label"] for t in mgr.list_active()] == ["roast"]  # nothing rings hours late
    assert mgr.announce_missed() == "While I was away you missed a 7am alarm, and the pasta timer."


@pytest.mark.asyncio
async def test_pop_missed_returns_label_and_original_time(tmp_path: Path) -> None:
    db = tmp_path / "timers.db"
    clock = await _seed(db)
    clock.t = utc(2026, 6, 10, 8, 0).timestamp()
    items = make(db, clock).pop_missed()
    assert [(i["kind"], i["label"]) for i in items] == [("alarm", "Alarm 07:00"), ("timer", "pasta")]
    assert items[0]["fire_at"] == utc(2026, 6, 10, 7, 0).timestamp()
    assert items[1]["fire_at"] == utc(2026, 6, 10, 7, 10).timestamp()


@pytest.mark.asyncio
async def test_timers_that_fired_normally_are_not_missed(tmp_path: Path) -> None:
    db = tmp_path / "timers.db"
    clock = await _seed(db)
    mgr = make(db, clock)
    clock.t = utc(2026, 6, 10, 7, 15).timestamp()
    fired = await mgr.check_expired()
    assert {e.label for e in fired} == {"Alarm 07:00", "pasta"}
    clock.t = utc(2026, 6, 10, 8, 0).timestamp()
    restarted = make(db, clock)
    assert restarted.pop_missed() == []
    assert restarted.announce_missed() == ""


@pytest.mark.asyncio
async def test_inside_the_grace_it_still_rings_outside_it_is_missed(tmp_path: Path) -> None:
    db = tmp_path / "timers.db"
    clock = Clock(utc(2026, 6, 10, 6, 0))
    mgr = make(db, clock)
    await mgr.add_timer(60, "tea")
    await mgr.add_timer(30, "toast")
    clock.t = utc(2026, 6, 10, 6, 0).timestamp() + 60 + 90  # tea is 90s late, toast 120s late
    restarted = make(db, clock, missed_grace_seconds=100)
    assert [t["label"] for t in restarted.list_active()] == ["tea"]
    assert [i["label"] for i in restarted.pop_missed()] == ["toast"]
    fired = await restarted.check_expired()
    assert [e.label for e in fired] == ["tea"]


@pytest.mark.asyncio
async def test_default_grace_is_two_minutes_and_env_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "timers.db"
    clock = Clock(utc(2026, 6, 10, 6, 0))
    await make(db, clock).add_timer(10, "a")
    clock.t += 10 + 119
    assert [t["label"] for t in make(db, clock).list_active()] == ["a"]
    clock.t += 5  # now 124s late
    assert make(db, clock).list_active() == []
    monkeypatch.setenv("TORVA_MISSED_GRACE_S", "banana")  # bad value falls back to the default
    assert make(db, clock)._grace == 120.0
    monkeypatch.setenv("TORVA_MISSED_GRACE_S", "-5")
    assert make(db, clock)._grace == 120.0
    monkeypatch.setenv("TORVA_MISSED_GRACE_S", "600")
    assert make(db, clock)._grace == 600.0


@pytest.mark.asyncio
async def test_idempotent_across_calls_and_restarts(tmp_path: Path) -> None:
    db = tmp_path / "timers.db"
    clock = await _seed(db)
    clock.t = utc(2026, 6, 10, 8, 0).timestamp()
    first = make(db, clock)
    assert first.recover_missed(clock.t) == []  # the constructor already did it
    # restarted again before anyone announced: still exactly one copy of each
    second = make(db, clock)
    assert len(second.peek_missed()) == 2
    assert len(second.pop_missed()) == 2
    assert second.pop_missed() == []
    third = make(db, clock)  # announced flag survives a restart
    assert third.peek_missed() == [] and third.announce_missed() == ""
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*), SUM(announced) FROM missed_alarms").fetchone() == (2, 2)


@pytest.mark.asyncio
async def test_recover_missed_by_hand_with_an_explicit_now(tmp_path: Path) -> None:
    db = tmp_path / "timers.db"
    clock = Clock(utc(2026, 6, 10, 6, 0))
    mgr = make(db, clock)
    await mgr.add_timer(600, "eggs")
    assert mgr.recover_missed(clock.t) == []  # not due
    later = clock.t + 600 + 300
    got = mgr.recover_missed(later)
    assert [g["label"] for g in got] == ["eggs"]
    assert mgr.recover_missed(later) == []
    assert mgr.list_active() == []
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM timers").fetchone() == (0,)  # gone from the live table too


@pytest.mark.asyncio
async def test_repeating_alarm_is_recorded_and_rescheduled(tmp_path: Path) -> None:
    db = tmp_path / "timers.db"
    clock = Clock(utc(2026, 6, 10, 20, 0))
    mgr = make(db, clock)
    await mgr.add_alarm(7, 0, label="Gym", repeat_daily=True)
    clock.t = utc(2026, 6, 13, 12, 0).timestamp()  # down for three days
    restarted = make(db, clock)
    [alarm] = restarted.list_active(kind="alarm")
    assert alarm["repeat_daily"] is True
    assert datetime.fromtimestamp(alarm["fire_at"], UTC) == utc(2026, 6, 14, 7, 0)
    assert alarm["remaining_seconds"] > 0
    items = restarted.peek_missed()
    assert [i["label"] for i in items] == ["Gym"]
    assert items[0]["fire_at"] == utc(2026, 6, 11, 7, 0).timestamp()  # the original time
    assert restarted.announce_missed() == "While I was away you missed the Gym alarm at 7am on Thursday."
    again = make(db, clock)  # restarting again does not re-record the same miss
    assert again.pop_missed() == []
    assert len(again.list_active(kind="alarm")) == 1


@pytest.mark.asyncio
async def test_daily_alarm_stays_at_wall_time_across_dst_when_it_misses(tmp_path: Path) -> None:
    tz = london()
    db = tmp_path / "timers.db"
    clock = Clock(datetime(2026, 3, 27, 20, 0, tzinfo=tz))
    mgr = make(db, clock, tz=tz)
    await mgr.add_alarm(7, 0, label="Wake", repeat_daily=True)
    clock.t = datetime(2026, 3, 30, 12, 0, tzinfo=tz).timestamp()  # clocks went forward on the 29th
    restarted = make(db, clock, tz=tz)
    [alarm] = restarted.list_active(kind="alarm")
    local = datetime.fromtimestamp(alarm["fire_at"], tz)
    assert (local.year, local.month, local.day, local.hour, local.minute) == (2026, 3, 31, 7, 0)
    assert datetime.fromtimestamp(alarm["fire_at"], UTC).hour == 6  # 07:00 BST is 06:00 UTC, not a fixed +24h
    assert "7am" in restarted.announce_missed()


@pytest.mark.asyncio
async def test_set_alarm_gap_is_correct_over_dst_changes(tmp_path: Path) -> None:
    tz = london()
    spring = Clock(datetime(2026, 3, 28, 22, 0, tzinfo=tz))
    entry = await make(tmp_path / "a.db", spring, tz=tz).add_alarm(7, 0)
    assert entry.total_seconds == 8 * 3600  # an hour lost overnight
    assert datetime.fromtimestamp(entry.fire_at, tz).hour == 7
    autumn = Clock(datetime(2026, 10, 24, 22, 0, tzinfo=tz))
    entry = await make(tmp_path / "b.db", autumn, tz=tz).add_alarm(7, 0)
    assert entry.total_seconds == 10 * 3600  # an hour gained
    assert datetime.fromtimestamp(entry.fire_at, tz).hour == 7


@pytest.mark.asyncio
async def test_daily_repeat_after_ringing_keeps_wall_time_over_dst() -> None:
    tz = london()
    clock = Clock(datetime(2026, 3, 28, 20, 0, tzinfo=tz))
    fired: list[str] = []

    async def on_fire(entry) -> None:
        fired.append(entry.label)

    mgr = TimerManager(on_fire=on_fire, clock=clock, tz=tz)
    await mgr.add_alarm(7, 0, label="Wake", repeat_daily=True)
    clock.t = datetime(2026, 3, 29, 7, 0, 1, tzinfo=tz).timestamp()  # the morning the clocks went forward
    await mgr.check_expired()
    assert fired == ["Wake"]
    [alarm] = mgr.list_active(kind="alarm")
    assert datetime.fromtimestamp(alarm["fire_at"], tz).replace(tzinfo=None) == datetime(2026, 3, 30, 7, 0)


@pytest.mark.asyncio
async def test_clock_jumped_backwards_while_down(tmp_path: Path) -> None:
    db = tmp_path / "timers.db"
    clock = Clock(utc(2026, 6, 10, 6, 0))
    mgr = make(db, clock)
    await mgr.add_timer(600, "pasta")
    await mgr.add_alarm(7, 0, label="Wake")
    clock.t = utc(2026, 6, 7, 5, 0).timestamp()  # RTC reset three days early
    restarted = make(db, clock)
    by_label = {t["label"]: t for t in restarted.list_active()}
    assert by_label["pasta"]["remaining_seconds"] <= 600  # never longer than the timer was set for
    assert datetime.fromtimestamp(by_label["Wake"]["fire_at"], UTC) == utc(2026, 6, 7, 7, 0)
    assert restarted.peek_missed() == []


@pytest.mark.asyncio
async def test_clock_stepping_backwards_while_running_keeps_timer_remaining(tmp_path: Path) -> None:
    clock = Clock(utc(2026, 6, 10, 6, 0))
    mgr = TimerManager(clock=clock, tz=UTC)
    timer = await mgr.add_timer(600, "eggs")
    alarm = await mgr.add_alarm(7, 0, label="Wake")
    mgr._last_wall, mgr._last_mono = clock.t, 1000.0
    clock.t -= 3600
    step = mgr._detect_clock_step(clock.t, 1001.0)
    assert -3602 < step < -3598
    mgr.handle_clock_step(step)
    assert timer.remaining_seconds(clock.t) in range(595, 606)
    assert datetime.fromtimestamp(alarm.fire_at, UTC) == utc(2026, 6, 10, 7, 0)
    # ordinary jitter and forward steps are left alone
    assert mgr._detect_clock_step(clock.t + 1.2, 1002.0) == 0.0
    before = timer.fire_at
    mgr.handle_clock_step(0.0)
    mgr.handle_clock_step(4000.0)
    assert timer.fire_at == before


@pytest.mark.asyncio
async def test_old_database_without_new_columns_migrates_and_recovers(tmp_path: Path) -> None:
    db = tmp_path / "timers.db"
    fire = utc(2026, 6, 10, 7, 0).timestamp()
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE timers (id TEXT PRIMARY KEY, kind TEXT NOT NULL, label TEXT NOT NULL, total_seconds INTEGER NOT NULL,"
            " fire_at REAL NOT NULL, created_at REAL NOT NULL, repeat_daily INTEGER NOT NULL DEFAULT 0, reminder_id INTEGER)"
        )
        conn.execute("INSERT INTO timers VALUES ('old', 'alarm', 'Alarm 07:00', 3600, ?, ?, 0, NULL)", (fire, fire - 3600))
        conn.commit()
    mgr = make(db, Clock(utc(2026, 6, 10, 9, 0)))
    assert mgr.announce_missed() == "While I was away you missed a 7am alarm."
    assert mgr.list_active() == []


@pytest.mark.asyncio
async def test_a_failing_database_does_not_crash_recovery(tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock(utc(2026, 6, 10, 6, 0))
    mgr = make(tmp_path / "timers.db", clock)
    await mgr.add_timer(60, "eggs")

    def boom() -> sqlite3.Connection:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(mgr, "_connect", boom)
    with caplog.at_level(logging.ERROR, logger="torva.timers"):
        got = mgr.recover_missed(clock.t + 3600)
        popped = mgr.pop_missed()
    assert [g["label"] for g in got] == ["eggs"] and [p["label"] for p in popped] == ["eggs"]
    assert any("disk I/O error" in (r.exc_text or "") or "Could not" in r.getMessage() for r in caplog.records)


def test_summary_wording() -> None:
    now = utc(2026, 6, 10, 12, 0).timestamp()

    def item(kind: str, label: str, when: datetime, secs: int = 0) -> dict:
        return {"kind": kind, "label": label, "fire_at": when.timestamp(), "total_seconds": secs}

    today = utc(2026, 6, 10, 8, 0)
    assert missed_summary([], now=now, tz=UTC) == ""
    assert missed_summary([item("alarm", "Alarm 08:00", today)], now=now, tz=UTC) == "While I was away you missed an 8am alarm."
    assert missed_summary([item("timer", "Timer", today, 600)], now=now, tz=UTC) == "While I was away you missed a timer for 10 minutes."
    assert "a reminder about call mum" in missed_summary([item("reminder", "call mum", today)], now=now, tz=UTC)
    three = [item("alarm", "Alarm 07:30", today.replace(hour=7, minute=30)), item("timer", "pasta timer", today), item("alarm", "Gym", today)]
    assert missed_summary(three, now=now, tz=UTC) == (
        "While I was away you missed a 7:30am alarm, the pasta timer, and the Gym alarm at 8am."
    )
    assert missed_summary([item("alarm", "Alarm 07:00", utc(2026, 6, 9, 7, 0))], now=now, tz=UTC).endswith("a 7am alarm yesterday.")
    assert missed_summary([item("alarm", "Alarm 07:00", utc(2026, 6, 6, 7, 0))], now=now, tz=UTC).endswith("on Saturday.")
    many = [item("timer", f"t{i}", today) for i in range(8)]
    assert missed_summary(many, now=now, tz=UTC).endswith("the t4 timer, and 3 more.")


def test_summary_survives_garbage_input() -> None:
    bad = [{"kind": "alarm", "label": None, "fire_at": "nope"}, {"kind": "timer", "label": "", "fire_at": float("inf"), "total_seconds": None}, {}]
    text = missed_summary(bad, now=0.0, tz=UTC)
    assert text.startswith("While I was away you missed")


@pytest.mark.asyncio
async def test_tool_missed_action(tmp_path: Path) -> None:
    db = tmp_path / "timers.db"
    clock = await _seed(db)
    clock.t = utc(2026, 6, 10, 8, 0).timestamp()
    mgr = make(db, clock)
    timers_tool.register_manager(mgr)
    try:
        out = await timers_tool.run({"action": "missed"}, Settings())
        assert out["summary"] == "While I was away you missed a 7am alarm, and the pasta timer."
        assert len(out["data"]["missed"]) == 2
        mgr.pop_missed()
        again = await timers_tool.run({"action": "missed"}, Settings())  # asking later still answers
        assert "pasta" in again["summary"]
        clean = make(tmp_path / "other.db", clock)
        timers_tool.register_manager(clean)
        none = await timers_tool.run({"action": "missed"}, Settings())
        assert "Nothing missed" in none["summary"] and none["data"]["missed"] == []
    finally:
        timers_tool.register_manager(TimerManager())

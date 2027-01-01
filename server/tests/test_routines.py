"""Routines: storage, phrase matching, clock triggers, step execution, tool validation and the voice path."""
from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

import server.main as main_mod
from server.config import Settings
from server.personas import PERSONA
from server.routines import (
    ROUTINES, RoutineError, RoutineRunner, RoutineStore, describe_when, normalise_phrase,
)
from server.tools import routines as routines_tool

WEEKDAY_MORNING = {"kind": "time", "days": [0, 1, 2, 3, 4], "time": "06:45"}
STEPS = [{"tool": "home", "args": {"action": "control", "query": "kitchen lights"}}, {"say": "Good morning."}]


def test_store_crud_and_uniqueness() -> None:
    store = RoutineStore()
    r = store.create("Weekday mornings", WEEKDAY_MORNING, STEPS)
    assert [x.name for x in store.list()] == ["Weekday mornings"]
    assert store.get("weekday MORNINGS").id == r.id and store.get(r.id).name == "Weekday mornings"
    with pytest.raises(RoutineError):
        store.create("weekday mornings", WEEKDAY_MORNING, STEPS)
    assert store.set_enabled("Weekday mornings", False) and store.get(r.id).enabled is False
    store.mark_run(r.id, 123.0)
    assert store.get(r.id).last_run == 123.0
    assert store.delete(r.id) and store.list() == [] and not store.delete(r.id)


@pytest.mark.parametrize(
    "trigger,steps",
    [
        ({"kind": "time", "time": "25:00", "days": [0]}, STEPS),
        ({"kind": "time", "time": "06:60", "days": [0]}, STEPS),
        ({"kind": "time", "time": "06:45", "days": [7]}, STEPS),
        ({"kind": "time", "time": "06:45", "days": []}, STEPS),
        ({"kind": "voice", "phrase": "  "}, STEPS),
        ({"kind": "voice", "phrase": "go"}, []),
        ({"kind": "voice", "phrase": "go"}, [{"say": "x"}] * 13),
        ({"kind": "other"}, STEPS),
    ],
)
def test_definition_validation(trigger, steps) -> None:
    with pytest.raises(RoutineError):
        RoutineStore().create("x", trigger, steps)


@pytest.mark.parametrize(
    "spoken", ["Good morning", "good morning!", "run good morning", "good morning please", "play good morning routine"]
)
def test_match_voice_normalises(spoken: str) -> None:
    store = RoutineStore()
    store.create("Morning", {"kind": "voice", "phrase": "Good morning"}, [{"say": "hi"}])
    assert store.match_voice(spoken) is not None
    assert store.match_voice("good evening") is None
    store.set_enabled("Morning", False)
    assert store.match_voice(spoken) is None


def test_normalise_phrase() -> None:
    assert normalise_phrase("Run Movie Night routine.") == "movie night"


class _Recorder:
    def __init__(self, fail_tool: str = "") -> None:
        self.calls: list[tuple[str, dict]] = []
        self.said: list[tuple[str, Any]] = []
        self.fail_tool = fail_tool

    async def execute(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, args))
        if name == self.fail_tool:
            raise RuntimeError("boom")
        return {"summary": "ok"}

    async def say(self, text: str, device: Any) -> None:
        self.said.append((text, device))


def _runner(rec: _Recorder, store: RoutineStore) -> RoutineRunner:
    return RoutineRunner(store, rec.execute, rec.say)


@pytest.mark.asyncio
async def test_time_trigger_fires_once_per_day() -> None:
    store, rec = RoutineStore(), _Recorder()
    store.create("Weekday mornings", WEEKDAY_MORNING, STEPS)
    runner = _runner(rec, store)
    monday = datetime(2026, 3, 2, 6, 45, 10)  # a Monday
    assert monday.weekday() == 0
    assert await runner.tick(monday) == ["Weekday mornings"]
    assert await runner.tick(monday.replace(second=40)) == []  # same minute, already ran today
    assert await runner.tick(datetime(2026, 3, 2, 6, 46)) == []
    assert await runner.tick(datetime(2026, 3, 7, 6, 45)) == []  # Saturday is not in the days list
    assert await runner.tick(datetime(2026, 3, 3, 6, 45)) == ["Weekday mornings"]  # next day runs again
    assert [c[0] for c in rec.calls] == ["home", "home"] and len(rec.said) == 2


@pytest.mark.asyncio
async def test_paused_time_routine_does_not_fire() -> None:
    store, rec = RoutineStore(), _Recorder()
    store.create("Weekday mornings", WEEKDAY_MORNING, STEPS)
    store.set_enabled("Weekday mornings", False)
    assert await _runner(rec, store).tick(datetime(2026, 3, 2, 6, 45)) == []


@pytest.mark.asyncio
async def test_failing_step_does_not_stop_later_steps() -> None:
    store, rec = RoutineStore(), _Recorder(fail_tool="home")
    routine = store.create("R", {"kind": "voice", "phrase": "go"}, STEPS + [{"tool": "weather", "args": {}}])
    ok = await _runner(rec, store).run(routine, "echo-show-5")
    assert ok == 2 and [c[0] for c in rec.calls] == ["home", "weather"] and rec.said == [("Good morning.", "echo-show-5")]


@pytest.fixture
def attached():
    store, rec = RoutineStore(), _Recorder()
    ROUTINES.attach(store, _runner(rec, store), lambda: ["home", "weather", "timers", "routines", "self_improve", "capabilities"])
    yield store
    ROUTINES.store = ROUTINES.runner = None


@pytest.mark.asyncio
async def test_tool_creates_lists_pauses_runs_deletes(attached) -> None:
    out = await routines_tool.run(
        {"action": "create", "name": "Weekday mornings", "time": "06:45", "days": [0, 1, 2, 3, 4],
         "steps": [{"tool": "weather", "args": {}}, {"say": "Morning."}]},
        Settings(),
    )
    assert out["summary"] == "Okay, Weekday mornings runs every weekday at 6:45 AM and does 2 things."
    assert "Weekday mornings" in (await routines_tool.run({"action": "list"}, Settings()))["summary"]
    assert "paused" in (await routines_tool.run({"action": "pause", "name": "weekday mornings"}, Settings()))["summary"]
    assert "back on" in (await routines_tool.run({"action": "resume", "name": "weekday mornings"}, Settings()))["summary"]
    assert "2 of 2" in (await routines_tool.run({"action": "run", "name": "Weekday mornings"}, Settings()))["summary"]
    assert "Deleted" in (await routines_tool.run({"action": "delete", "name": "Weekday mornings"}, Settings()))["summary"]
    assert "no routines" in (await routines_tool.run({"action": "list"}, Settings()))["summary"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["routines", "self_improve", "capabilities", "nonexistent"])
async def test_tool_rejects_forbidden_and_unknown_tools(attached, tool: str) -> None:
    out = await routines_tool.run(
        {"action": "create", "name": "Bad", "phrase": "bad", "steps": [{"tool": tool, "args": {}}]}, Settings()
    )
    assert out["summary"] == f"I can't use {tool} in a routine." and attached.list() == []


@pytest.mark.asyncio
async def test_tool_refuses_protected_device(attached) -> None:
    step = {"tool": "home_assistant", "args": {"action": "call_service", "entity_id": "switch.main_pc_desktop", "service": "toggle"}}
    ROUTINES.tool_names = lambda: ["home_assistant"]
    out = await routines_tool.run({"action": "create", "name": "Pc", "phrase": "pc", "steps": [step]}, Settings())
    assert out["summary"] == "I won't automate that one, do it by hand." and attached.list() == []


@pytest.mark.asyncio
async def test_tool_validates_time_and_days(attached) -> None:
    for args in ({"time": "25:00", "days": [0]}, {"time": "06:45", "days": [9]}):
        out = await routines_tool.run({"action": "create", "name": "T", "steps": [{"say": "hi"}], **args}, Settings())
        assert "couldn't save" in out["summary"]
    both = await routines_tool.run({"action": "create", "name": "T", "phrase": "x", "time": "06:45", "steps": [{"say": "hi"}]}, Settings())
    assert "not both" in both["summary"] and attached.list() == []


def test_describe_when() -> None:
    assert describe_when({"kind": "time", "days": [5, 6], "time": "20:05"}) == "every weekend at 8:05 PM"
    assert describe_when({"kind": "time", "days": list(range(7)), "time": "00:30"}) == "every day at 12:30 AM"
    assert describe_when({"kind": "time", "days": [0, 2], "time": "13:00"}) == "on Mon, Wed at 1:00 PM"


def test_voice_phrase_runs_steps_and_replies_with_an_ack(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Audio:
        wav_bytes = b"RIFF" + b"\x00" * 60
        backend, sample_rate, whisper, volume_scale = "stub", 24000, False, 1.0

    with TestClient(main_mod.create_app(preload_stt=False)) as client:
        runtime = client.app.state.runtime
        executed: list[tuple[str, dict]] = []

        async def execute(name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
            executed.append((name, args or {}))
            return {"summary": "done"}

        async def synth(text: str, whisper_mode: bool = False, voice: Any = None, speed: Any = None) -> Any:
            return _Audio()

        runtime.registry.execute = execute
        runtime.audio.synthesize = synth
        runtime.routines.create("Morning", {"kind": "voice", "phrase": "good morning"}, [{"tool": "weather", "args": {}}])
        with client.websocket_connect("/ws/device?device_id=t1") as ws:
            ws.receive_json()
            ws.send_json({"type": "text_query", "text": "good morning"})
            chunks = []
            for _ in range(40):
                msg = ws.receive_json()
                if msg["type"] == "tts_chunk":
                    chunks.append(msg["text"])
                if msg["type"] == "tts_done":
                    break
    assert ("weather", {}) in executed
    assert chunks and chunks[-1] in PERSONA.get("relaxed").ack_lines

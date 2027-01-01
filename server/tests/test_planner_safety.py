"""Planner guardrail: replanned calls on high-impact devices need an exact spoken name or a spoken yes."""

from __future__ import annotations

from typing import Any

import pytest

from server.action_safety import assess_action, spoken_exactly
from server.interaction_log import InteractionLog, fold
from server.llm import LLMBrain


CFG: dict[str, Any] = {"safety": {"protected_entities": ["switch.main_pc_desktop"]}}


def _ha(**args: Any) -> dict[str, Any]:
    return {"action": "call_service", **args}


def test_reads_and_ordinary_lights_pass() -> None:
    assert assess_action("home_assistant", {"action": "get_state", "entity_id": "lock.front_door"}, "is it locked", CFG) is None
    assert assess_action("home_assistant", _ha(entity_id="light.kitchen", domain="light", service="turn_off"), "kitchen lights off", CFG) is None
    assert assess_action("timers", {"seconds": 60}, "timer", CFG) is None


def test_lock_needs_the_name_spoken() -> None:
    guess = assess_action("home_assistant", _ha(entity_id="lock.front_door", domain="lock", service="unlock"), "let me in", CFG)
    assert guess is not None and "unlock front door" in guess.question
    named = assess_action("home_assistant", _ha(entity_id="lock.front_door", domain="lock", service="unlock"), "unlock the front door", CFG)
    assert named is None


def test_protected_switch_needs_every_word_of_its_name() -> None:
    args = _ha(entity_id="switch.main_pc_desktop", domain="switch", service="turn_off")
    assert assess_action("home_assistant", args, "turn off the main pc", CFG) is not None
    assert assess_action("home_assistant", args, "turn off main pc desktop", CFG) is None


def test_home_tool_query_close_to_protected_device_is_caught() -> None:
    v = assess_action("home", {"action": "control", "query": "main pc", "command": "off"}, "shut down the big computer", CFG)
    assert v is not None and v.target == "switch.main_pc_desktop"
    assert assess_action("home", {"action": "control", "query": "ai pc", "command": "off"}, "turn off the ai pc", CFG) is None


def test_garage_cover_is_high_impact_but_blinds_are_not() -> None:
    garage = _ha(entity_id="cover.garage_door", domain="cover", service="open_cover")
    assert assess_action("home_assistant", garage, "open up", CFG) is not None
    assert assess_action("home_assistant", garage, "open the garage door", CFG) is None
    blinds = _ha(entity_id="cover.lr_blinds", domain="cover", service="close_cover")
    assert assess_action("home_assistant", blinds, "close the blinds", CFG) is None


def test_area_action_on_locks_is_gated() -> None:
    v = assess_action(
        "home_assistant", {"action": "area_action", "area": "hallway", "domain": "lock", "operation": "turn_off"}, "secure the house", CFG
    )
    assert v is not None


def test_config_overrides_protected_entities() -> None:
    cfg = {"safety": {"protected_entities": ["switch.nas"], "confirm_domains": []}}
    assert assess_action("home_assistant", _ha(entity_id="switch.main_pc_desktop", domain="switch", service="turn_off"), "off", cfg) is None
    assert assess_action("home_assistant", _ha(entity_id="switch.nas", domain="switch", service="turn_off"), "off", cfg) is not None


def test_spoken_exactly() -> None:
    assert spoken_exactly("lock.front_door", "please unlock the front door")
    assert not spoken_exactly("lock.front_door", "unlock the back door")
    assert not spoken_exactly("", "anything")


class _Registry:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def names(self) -> list[str]:
        return []

    async def execute(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, args))
        return {"summary": "Unlocked the front door."}


class _Settings:
    pass


def _brain(registry: _Registry) -> LLMBrain:
    brain = LLMBrain.__new__(LLMBrain)
    brain._registry = registry  # type: ignore[attr-defined]
    brain._pending_confirm = None  # type: ignore[attr-defined]

    async def _prompt() -> str:
        return "system"

    brain._system_prompt = _prompt  # type: ignore[method-assign]
    return brain


async def _noop(*_: Any) -> None:
    return None


@pytest.mark.asyncio
async def test_pending_confirmation_yes_runs_the_exact_held_call() -> None:
    from server.action_safety import PendingAction
    import asyncio

    reg = _Registry()
    brain = _brain(reg)
    brain._pending_confirm = PendingAction("home_assistant", _ha(entity_id="lock.front_door", domain="lock", service="unlock"), "q")
    spoken: list[str] = []

    async def on_sentence(s: str) -> None:
        spoken.append(s)

    out = await brain.run_turn("yes", [], on_sentence, _noop, asyncio.Event())
    assert reg.calls == [("home_assistant", {"action": "call_service", "entity_id": "lock.front_door", "domain": "lock", "service": "unlock"})]
    assert out == "Unlocked the front door." and spoken == [out]
    assert brain._pending_confirm is None


@pytest.mark.asyncio
async def test_pending_confirmation_no_runs_nothing() -> None:
    from server.action_safety import PendingAction
    import asyncio

    reg = _Registry()
    brain = _brain(reg)
    brain._pending_confirm = PendingAction("home_assistant", _ha(entity_id="lock.front_door", domain="lock", service="unlock"), "q")
    out = await brain.run_turn("no thanks", [], _noop, _noop, asyncio.Event())
    assert reg.calls == [] and "leave it alone" in out and brain._pending_confirm is None


@pytest.mark.asyncio
async def test_expired_confirmation_is_dropped_and_logged(tmp_path) -> None:
    from server.action_safety import PendingAction
    from server import interaction_log

    log = InteractionLog(tmp_path / "i.jsonl")
    turn = log.begin("yes", source="test")
    token = interaction_log.CURRENT_TURN.set(turn)
    try:
        reg = _Registry()
        brain = _brain(reg)
        stale = PendingAction("home_assistant", _ha(entity_id="lock.front_door", domain="lock", service="unlock"), "q", expires=0.0)
        brain._pending_confirm = stale
        # No endpoints configured -> the turn fails fast; what matters is that the stale call never ran.
        brain._endpoint_specs = lambda: []  # type: ignore[method-assign]
        import asyncio

        await brain.run_turn("yes", [], _noop, _noop, asyncio.Event())
        assert reg.calls == []
    finally:
        interaction_log.CURRENT_TURN.reset(token)
    turns = fold(log.read_events())
    assert turns[0]["replans"][0]["decision"] == "expired"
    assert any("replan expired" in n for n in turns[0]["notes"])


def _planner_brain(reg: _Registry, tool_args: dict[str, Any]) -> LLMBrain:
    import json

    brain = _brain(reg)
    brain._endpoint_specs = lambda: [{"base_url": "http://x", "model": "m"}]  # type: ignore[method-assign]
    rounds = {"n": 0}

    async def avail(ep: Any) -> bool:
        return True

    async def stream_once(ep: Any, messages: Any, handler: Any, cancel: Any, think: bool = False) -> tuple[str, list[dict[str, Any]]]:
        rounds["n"] += 1
        if rounds["n"] == 1:
            return "", [{"id": "1", "function": {"name": "home_assistant", "arguments": json.dumps(tool_args)}}]
        return "", []

    brain._endpoint_available = avail  # type: ignore[method-assign]
    brain._stream_once = stream_once  # type: ignore[method-assign]
    return brain


@pytest.mark.asyncio
async def test_planner_blocks_a_guessed_lock_and_asks_first() -> None:
    import asyncio

    reg = _Registry()
    brain = _planner_brain(reg, _ha(entity_id="lock.front_door", domain="lock", service="unlock"))
    spoken: list[str] = []

    async def on_sentence(s: str) -> None:
        spoken.append(s)

    out = await brain.run_turn("let me in", [], on_sentence, _noop, asyncio.Event(), escalate_note="quick route failed")
    assert reg.calls == []  # nothing ran
    assert out.endswith("[FOLLOW_UP]") and spoken and "unlock front door" in spoken[0]
    assert brain._pending_confirm is not None and brain._pending_confirm.tool == "home_assistant"


@pytest.mark.asyncio
async def test_planner_runs_the_same_call_when_the_user_named_it() -> None:
    import asyncio

    reg = _Registry()
    brain = _planner_brain(reg, _ha(entity_id="lock.front_door", domain="lock", service="unlock"))
    await brain.run_turn("unlock the front door", [], _noop, _noop, asyncio.Event(), escalate_note="quick route failed")
    assert len(reg.calls) == 1 and brain._pending_confirm is None


@pytest.mark.asyncio
async def test_fast_path_guessed_lock_is_gated_too() -> None:
    import asyncio

    reg = _Registry()
    brain = _planner_brain(reg, _ha(entity_id="lock.front_door", domain="lock", service="unlock"))
    out = await brain.run_turn("let me in", [], _noop, _noop, asyncio.Event())  # first attempt, no escalation
    assert reg.calls == [] and out.endswith("[FOLLOW_UP]")
    assert brain._pending_confirm is not None


@pytest.mark.asyncio
async def test_fast_path_runs_a_named_lock_and_ungated_tools() -> None:
    import asyncio

    reg = _Registry()
    brain = _planner_brain(reg, _ha(entity_id="lock.front_door", domain="lock", service="unlock"))
    await brain.run_turn("unlock the front door", [], _noop, _noop, asyncio.Event())
    assert len(reg.calls) == 1 and brain._pending_confirm is None

    reg2 = _Registry()
    brain2 = _planner_brain(reg2, {"action": "get_state", "entity_id": "light.kitchen"})
    await brain2.run_turn("is the kitchen light on", [], _noop, _noop, asyncio.Event())
    assert len(reg2.calls) == 1  # reads are never gated


def test_aliases_are_opt_in_and_match_whole_words_only() -> None:
    args = {"action": "call_service", "entity_id": "switch.main_pc_desktop", "domain": "switch", "service": "turn_on"}
    assert assess_action("home_assistant", args, "turn on my pc", cfg=CFG) is not None  # strict by default
    cfg = {"safety": {**CFG["safety"], "aliases": {"switch.main_pc_desktop": ["my pc", "battle station"]}}}
    assert assess_action("home_assistant", args, "turn on my pc", cfg=cfg) is None
    assert assess_action("home_assistant", args, "wake the battle station", cfg=cfg) is None
    assert assess_action("home_assistant", args, "turn on my pcb", cfg=cfg) is not None  # whole words only
    assert assess_action("home_assistant", args, "turn on the lights", cfg=cfg) is not None


@pytest.mark.asyncio
async def test_pending_confirmation_belongs_to_the_display_that_was_asked() -> None:
    import asyncio

    from server.action_safety import PendingAction
    from server.ui_bus import CURRENT_DEVICE

    reg = _Registry()
    brain = _brain(reg)
    brain._endpoint_specs = lambda: []  # type: ignore[method-assign]
    held = PendingAction("home_assistant", _ha(entity_id="lock.front_door", domain="lock", service="unlock"), "q", device="echo")
    brain._pending_confirm = held

    token = CURRENT_DEVICE.set("phone-tess")
    try:
        await brain.run_turn("yes", [], _noop, _noop, asyncio.Event())  # another display saying yes
    finally:
        CURRENT_DEVICE.reset(token)
    assert reg.calls == [] and brain._pending_confirm is held  # not run, not lost

    token = CURRENT_DEVICE.set("echo")
    try:
        await brain.run_turn("yes", [], _noop, _noop, asyncio.Event())
    finally:
        CURRENT_DEVICE.reset(token)
    assert len(reg.calls) == 1 and brain._pending_confirm is None


def test_clear_pending_drops_the_held_question() -> None:
    from server.action_safety import PendingAction

    brain = _brain(_Registry())
    brain._pending_confirm = PendingAction("home_assistant", {}, "q")
    brain.clear_pending()
    assert brain._pending_confirm is None


def test_replan_events_fold_into_the_turn(tmp_path) -> None:
    log = InteractionLog(tmp_path / "i.jsonl")
    turn = log.begin("unlock it", source="test")
    turn.replan("escalated", detail="quick route failed")
    turn.replan("blocked", "home_assistant", {"entity_id": "lock.front_door"}, "lock devices are protected")
    folded = fold(log.read_events())[0]
    assert [r["decision"] for r in folded["replans"]] == ["escalated", "blocked"]
    assert folded["replans"][1]["tool"] == "home_assistant"

"""Voice memory: remember / recall / forget phrases routed by the fast router, executed by the memory tool."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from server import memory as store
from server import router as router_mod
from server.config import Settings
from server.router import is_multi_step_request, try_route
from server.timers import TimerManager
from server.tools import memory as tool


@pytest.fixture(autouse=True)
def mem(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("TORVA_MEMORY_DB", raising=False)
    store.set_db_path(tmp_path / "memory.db")
    tool.reset_state()
    monkeypatch.setattr(router_mod, "_music_playing", lambda: False)
    yield tmp_path / "memory.db"
    store.set_db_path(None)
    tool.reset_state()


async def say(text: str) -> tuple[str | None, dict]:
    """Route one utterance and run its memory tool call. (None, {}) when the router leaves it to the LLM."""
    routed = await try_route(text, TimerManager())
    if routed is None or routed.tool_call is None or routed.tool_call["name"] != "memory":
        return None, {}
    return routed.intent, await tool.run(routed.tool_call["args"], Settings())


def facts() -> dict[str, str]:
    return {f["key"]: f["value"] for f in store.recall()}


# -- remember -------------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_remember_keyed_fact_keeps_capitals() -> None:
    intent, out = await say("Remember that my wife's name is Sam.")
    assert intent == "memory_remember"
    assert facts() == {"wife's name": "Sam"}
    assert out["summary"] == "Okay, I'll remember that your wife's name is Sam."


@pytest.mark.asyncio
async def test_remember_first_person_statement() -> None:
    intent, out = await say("remember I'm allergic to peanuts")
    assert intent == "memory_remember"
    assert facts() == {"allergic to peanuts": "you are allergic to peanuts"}
    assert "you are allergic to peanuts" in out["summary"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    ["could you please remember that I like my coffee black", "Hey Torva, remember I like my coffee black.", "keep in mind I like my coffee black"],
)
async def test_remember_phrasing_is_tolerant(text: str) -> None:
    intent, _ = await say(text)
    assert intent == "memory_remember"
    assert facts() == {"like my coffee black": "you like your coffee black"}


@pytest.mark.asyncio
async def test_remember_generic_subject_fact() -> None:
    await say("remember that the meeting is at 3 on Thursday")
    assert facts() == {"meeting": "at 3 on Thursday"}
    await say("remember that the recycling goes out on Thursday")
    assert facts()["the recycling goes out on thursday"] == "the recycling goes out on Thursday"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "remember when we went to the lake",
        "I remember that song",
        "do you remember that song",
        "remember to buy milk",
        "forget it",
        "never mind",
        "forget about it",
        "remember how we did it",
        "what's my next alarm",
        "what's my schedule",
        "remember me",
        "make a note that I need to call the plumber",
    ],
)
async def test_false_triggers_leave_memory_alone(text: str) -> None:
    store.remember("wife's name", "Sam", "personal")
    intent, _ = await say(text)
    assert intent is None
    assert facts() == {"wife's name": "Sam"}


@pytest.mark.asyncio
async def test_single_requests_are_not_multi_step() -> None:
    for text in ("remember that my wife's name is Sam", "what do you remember", "forget everything about peanuts"):
        assert not is_multi_step_request(text), text


# -- update in place --------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_restating_a_key_updates_in_place_and_says_so() -> None:
    await say("remember that my wife's name is Sam")
    _, out = await say("remember that my wife's name is Anna")
    assert facts() == {"wife's name": "Anna"}
    assert out["summary"] == "Okay, I updated your wife's name from Sam to Anna."
    _, again = await say("remember that my wife's name is Anna")
    assert again["summary"] == "I already knew that."
    assert len(store.recall()) == 1


@pytest.mark.asyncio
async def test_source_device_is_recorded(mem: Path) -> None:
    from server.ui_bus import CURRENT_DEVICE

    token = CURRENT_DEVICE.set("echo-kitchen")
    try:
        await say("remember that my wife's name is Sam")
    finally:
        CURRENT_DEVICE.reset(token)
    row = sqlite3.connect(mem).execute("SELECT source, created_at FROM memory").fetchone()
    assert row[0] == "echo-kitchen" and row[1] > 0


# -- privacy ---------------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "remember the wifi password is hunter2",
        "remember my wifi password is blue",
        "remember that my pin is 4821",
        "remember my card number is 4111 1111 1111 1111",
        "remember the garage code is 1234",
        "remember my api key is sk-abcdefghijklmnop",
        "remember that my token is a1b2c3d4e5f6a1b2c3d4e5f6a1b2",
    ],
)
async def test_secrets_are_refused_and_never_stored(text: str) -> None:
    intent, out = await say(text)
    assert intent == "memory_remember"
    assert out["summary"] == "I won't store passwords or keys; use a password manager."
    assert facts() == {}


@pytest.mark.asyncio
async def test_secret_refused_on_the_llm_path_too() -> None:
    out = await tool.run({"action": "remember_fact", "key": "router login", "value": "password is abc"}, Settings())
    assert out["summary"] == tool.REFUSAL and facts() == {}


def test_ordinary_numbers_are_not_secrets() -> None:
    assert not tool.looks_secret("my daughter's birthday is on the 14th", "phone 555 0100")


# -- recall ---------------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_what_do_you_remember_empty() -> None:
    intent, out = await say("what do you remember")
    assert intent == "memory_recall"
    assert out["summary"] == "I don't have anything saved yet."


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["what do you remember", "what do you know about me", "what do you remember about me", "show me what you remember"])
async def test_summary_and_card_for_small_store(text: str) -> None:
    await say("remember that my wife's name is Sam")
    await say("remember I'm allergic to peanuts")
    intent, out = await say(text)
    assert intent == "memory_recall"
    assert out["summary"] == "I remember 2 things: you are allergic to peanuts; your wife's name is Sam."  # newest first
    card = out["card"]
    assert card["type"] == "lists" and len(card["groceries"]) == 2
    assert all("id" not in row for row in card["groceries"])


@pytest.mark.asyncio
async def test_long_summary_is_capped_with_and_n_more() -> None:
    for i in range(9):
        store.remember(f"item {i}", f"value {i}")
    _, out = await say("what do you remember")
    assert out["summary"].count(";") == tool.SPOKEN_ITEMS  # six items, then "; and 3 more"
    assert out["summary"].endswith("and 3 more.")
    assert len(out["card"]["groceries"]) == 9


@pytest.mark.asyncio
async def test_what_do_you_remember_about_topic() -> None:
    await say("remember I'm allergic to peanuts")
    await say("remember that my wife's name is Sam")
    _, out = await say("what do you remember about peanuts")
    assert "peanuts" in out["summary"] and "Sam" not in out["summary"]
    _, none = await say("what do you remember about bananas")
    assert none["summary"] == "I don't have anything saved about bananas."


@pytest.mark.asyncio
async def test_ask_a_stored_fact_and_an_unknown_one() -> None:
    await say("remember that my wife's name is Sam")
    intent, out = await say("what's my wife's name")
    assert intent == "memory_recall" and out["summary"] == "Your wife's name is Sam."
    _, unknown = await say("what is my husband's name")
    assert unknown["summary"] == "I don't know your husband's name yet."


# -- forget ---------------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_forget_that_drops_the_last_item_and_says_what() -> None:
    await say("remember that my wife's name is Sam")
    await say("remember I'm allergic to peanuts")
    intent, out = await say("forget that")
    assert intent == "memory_forget"
    assert out["summary"] == "Okay, I forgot that you are allergic to peanuts."
    assert facts() == {"wife's name": "Sam"}


@pytest.mark.asyncio
async def test_forget_that_with_empty_store() -> None:
    _, out = await say("forget that")
    assert out["summary"] == "I don't have anything saved to forget."


@pytest.mark.asyncio
async def test_forget_everything_about_a_topic() -> None:
    await say("remember I'm allergic to peanuts")
    await say("remember that my son's snack is peanut butter")
    await say("remember that my wife's name is Sam")
    store.remember("peanuts note", "a")
    store.remember("peanuts again", "b")
    store.remember("peanuts three", "c")
    intent, out = await say("forget everything about peanuts")
    assert intent == "memory_forget"
    assert "forgot 4 things about peanuts" in out["summary"] and "and 1 more" in out["summary"]
    assert "wife's name" in facts() and len(facts()) == 2  # "peanut butter" is a different token, so it stays


@pytest.mark.asyncio
async def test_forget_my_thing_and_not_found() -> None:
    await say("remember that my wife's name is Sam")
    _, miss = await say("forget my dentist")
    assert miss["summary"] == "I don't have anything saved about dentist."
    _, hit = await say("forget my wife's name")
    assert hit["summary"] == "Okay, I forgot that your wife's name is Sam." and facts() == {}


@pytest.mark.asyncio
async def test_forget_all_needs_a_yes() -> None:
    await say("remember that my wife's name is Sam")
    await say("remember I'm allergic to peanuts")
    intent, ask = await say("forget all of it")
    assert intent == "memory_forget" and ask["summary"].startswith("Are you sure?") and len(facts()) == 2
    intent, done = await say("yes")
    assert intent == "memory_forget" and done["summary"] == "Done. I forgot all 2 things."
    assert facts() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["no", "never mind", "cancel"])
async def test_forget_all_declined(answer: str) -> None:
    await say("remember that my wife's name is Sam")
    await say("forget everything")
    _, out = await say(answer)
    assert out["summary"] == "Okay, I kept everything." and len(facts()) == 1
    assert (await say("yes"))[0] is None  # no question is open any more


@pytest.mark.asyncio
async def test_yes_without_a_question_does_nothing() -> None:
    await say("remember that my wife's name is Sam")
    assert (await say("yes"))[0] is None
    assert len(facts()) == 1


@pytest.mark.asyncio
async def test_unrelated_utterance_cancels_the_wipe_question() -> None:
    await say("remember that my wife's name is Sam")
    await say("forget all of it")
    await say("what time is it")
    assert (await say("yes"))[0] is None
    assert len(facts()) == 1


@pytest.mark.asyncio
async def test_wipe_question_expires() -> None:
    await say("remember that my wife's name is Sam")
    await say("forget all of it")
    tool._PENDING_WIPE[""] -= tool.PENDING_TTL_S + 1  # the default (untagged) device asked it
    assert (await say("yes"))[0] is None
    assert len(facts()) == 1


@pytest.mark.asyncio
async def test_wipe_confirmation_is_per_device() -> None:
    from server.ui_bus import CURRENT_DEVICE

    await say("remember that my wife's name is Sam")
    token = CURRENT_DEVICE.set("echo-a")
    try:
        await say("forget all of it")
    finally:
        CURRENT_DEVICE.reset(token)
    assert (await say("yes"))[0] is None  # another device cannot confirm it
    assert len(facts()) == 1


@pytest.mark.asyncio
async def test_forget_all_on_empty_store_does_not_ask() -> None:
    _, out = await say("forget all of it")
    assert out["summary"] == "I don't have anything saved."
    assert (await say("yes"))[0] is None


@pytest.mark.asyncio
async def test_dont_remember_that_undoes_the_last_save() -> None:
    await say("remember that my wife's name is Sam")
    await say("remember I'm allergic to peanuts")
    intent, out = await say("don't remember that")
    assert intent == "memory_forget" and "won't keep that" in out["summary"]
    assert facts() == {"wife's name": "Sam"}
    assert "nothing to undo" in (await say("don't remember that"))[1]["summary"]


@pytest.mark.asyncio
async def test_undo_of_an_update_restores_the_old_value() -> None:
    await say("remember that my wife's name is Sam")
    await say("remember that my wife's name is Anna")
    _, out = await say("don't remember that")
    assert out["summary"] == "Okay, I put it back to Sam." and facts() == {"wife's name": "Sam"}


# -- caps and corruption --------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_entry_length_and_count_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    _, long_out = await say("remember that my notes are " + "very " * 45 + "long")
    assert "too long" in long_out["summary"] and facts() == {}
    out = await tool.run({"action": "remember_fact", "key": "k" * 81, "value": "x"}, Settings())
    assert "too long" in out["summary"]
    monkeypatch.setattr(tool, "MAX_FACTS", 3)
    for i in range(3):
        store.remember(f"k{i}", "v")
    _, full = await say("remember that my cat's name is Tom")
    assert "memory is full" in full["summary"].lower() and len(facts()) == 3
    out = await tool.run({"action": "remember_fact", "key": "k1", "value": "changed"}, Settings())
    assert facts()["k1"] == "changed"  # updating an existing key is still allowed when full


@pytest.mark.asyncio
async def test_corrupt_store_is_moved_aside_with_a_spoken_note(mem: Path) -> None:
    mem.write_bytes(b"this is not a sqlite database" * 10)
    _, out = await say("remember that my wife's name is Sam")
    assert out["summary"].startswith(tool.CORRUPT_NOTE)
    assert "Okay, I'll remember that your wife's name is Sam." in out["summary"]
    assert facts() == {"wife's name": "Sam"}
    assert list(mem.parent.glob("memory.corrupt-*.db"))
    _, second = await say("what's my wife's name")
    assert second["summary"] == "Your wife's name is Sam."  # the note is spoken once


@pytest.mark.asyncio
async def test_corrupt_store_on_recall_starts_empty(mem: Path) -> None:
    mem.write_bytes(b"\x00garbage" * 50)
    _, out = await say("what do you remember")
    assert out["summary"] == f"{tool.CORRUPT_NOTE} I don't have anything saved yet."


@pytest.mark.asyncio
async def test_tool_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a, **_k):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(store, "recall", boom)
    out = await tool.run({"action": "what_remember"}, Settings())
    assert out["summary"] == "I could not reach my memory just now."


@pytest.mark.asyncio
async def test_prompt_context_still_lists_voice_facts() -> None:
    await say("remember that my wife's name is Sam")
    assert "wife's name: Sam" in store.prompt_context()

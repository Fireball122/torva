"""The model's reasoning ("The user is asking ...") must never be spoken."""
import asyncio

import pytest

from server.config import Settings
from server.llm import LEAK_FALLBACK, LLMBrain, looks_like_reasoning_leak
from server.tool_loader import ToolRegistry

# How a model starts when it reasons out loud.
LEAKS = [
    "The user is asking me to whisper, and I should confirm this request while keeping my tone.",
    'The user said "The Blue One." This is a bit unclear.',
    "The user wants me to play \"Blue Lamp\" again, and they're asking about the weather.",
    "The user's message \"over.\" is unclear and doesn't look like a full request.",
    "The user seems to be talking about a film, possibly \"Lantern\" by someone.",
    "The user is asking if Torva can climb trees, which seems like a playful question.",
    "The user is asking to open the settings, which I can do by saying open settings.",
    "Let me think about that. I can't actually browse your server.",
]
REPLIES = [
    "Sure, playing Bewitched by Laufey now.",
    "It's 72 and sunny.",
    "I can't display images from here, sorry.",  # an honest inability is not a leak
    "Your timer is set for ten minutes.",
    "Hmm, I'm not sure about that one.",
    "That user account is locked, so I left it alone.",
]


@pytest.mark.parametrize("text", LEAKS)
def test_real_leaked_reasoning_is_recognised(text: str) -> None:
    assert looks_like_reasoning_leak(text)


@pytest.mark.parametrize("text", REPLIES)
def test_ordinary_replies_are_not_treated_as_leaks(text: str) -> None:
    assert not looks_like_reasoning_leak(text)


def _brain(script: list[str]) -> LLMBrain:
    brain = LLMBrain(Settings(), ToolRegistry(Settings()))
    queue = list(script)

    async def fake_stream(self, endpoint, messages, on_token, cancel_event, max_tokens=None, think=False):
        text = queue.pop(0)
        for word in text.split(" "):
            if word:
                await on_token(word + " ")
        return text, []

    async def available(self, ep):
        return True

    async def prompt(self):
        return "SYSTEM"

    brain._stream_once = fake_stream.__get__(brain)  # type: ignore[method-assign]
    brain._endpoint_available = available.__get__(brain)  # type: ignore[method-assign]
    brain._system_prompt = prompt.__get__(brain)  # type: ignore[method-assign]
    brain._endpoint_specs = lambda: [{"base_url": "http://x", "model": "m"}]  # type: ignore[method-assign]
    return brain


def _run(brain: LLMBrain) -> tuple[str, list[str]]:
    spoken: list[str] = []

    async def on_sentence(s: str) -> None:
        spoken.append(s)

    async def on_tel(_c) -> None:
        return None

    out = asyncio.run(brain.run_turn("shut up", [], on_sentence, on_tel, asyncio.Event()))
    return out, spoken


LEAKED = "The user is asking me to whisper. I should confirm this request. I will keep my reply brief."


def test_a_reply_that_is_all_reasoning_gets_one_more_try() -> None:
    out, spoken = _run(_brain([LEAKED, "Granite is far more common."]))
    assert [s.strip() for s in spoken] == ["Granite is far more common."] and "user" not in out.lower()


def test_reasoning_twice_in_a_row_ends_in_a_short_apology() -> None:
    out, spoken = _run(_brain([LEAKED, LEAKED]))
    assert spoken == [LEAK_FALLBACK] and out == LEAK_FALLBACK
    unterminated = "The user said hello and wants a greeting back"
    assert _run(_brain([unterminated, unterminated]))[1] == [LEAK_FALLBACK]


def test_reasoning_in_the_middle_or_end_of_a_good_reply_is_not_spoken() -> None:
    leak = "The user wanted that change, so I should confirm it was done."
    out, spoken = _run(_brain([f"It rings at 4 PM. {leak} Sleep well."]))
    assert [s.strip() for s in spoken] == ["It rings at 4 PM.", "Sleep well."]
    assert "user" not in out.lower()
    out, spoken = _run(_brain([f"It rings at 4 PM. {leak[:-1]}"]))
    assert [s.strip() for s in spoken] == ["It rings at 4 PM."]
    assert "user" not in out.lower()


def test_a_normal_reply_is_untouched() -> None:
    out, spoken = _run(_brain(["Sure. Playing it now. Enjoy."]))
    assert [s.strip() for s in spoken] == ["Sure.", "Playing it now.", "Enjoy."]
    assert LEAK_FALLBACK not in out

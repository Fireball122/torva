"""Low-thinking planner: a failed or give-up first attempt is retried once in planning mode."""
import asyncio

import pytest

from server.config import Settings
from server.llm import LLMBrain, tool_result_failed
from server.tool_loader import ToolRegistry


class _Registry(ToolRegistry):
    def __init__(self, results: dict[str, dict]) -> None:
        super().__init__(Settings())
        self.results = results
        self.calls: list[tuple[str, dict]] = []

    async def execute(self, name, args=None):
        self.calls.append((name, args or {}))
        return self.results[name]


def _brain(registry: _Registry, script: list[tuple[str, list[dict]]], seen: list[dict]) -> LLMBrain:
    brain = LLMBrain(Settings(), registry)
    queue = list(script)

    async def fake_stream(self, endpoint, messages, on_token, cancel_event, max_tokens=None, think=False):
        seen.append({"think": think, "system": messages[0]["content"]})
        text, calls = queue.pop(0)
        for word in text.split(" "):
            if word:
                await on_token(word + " ")
        return text, calls

    async def available(self, ep):
        return True

    async def prompt(self):
        return "SYSTEM"

    brain._stream_once = fake_stream.__get__(brain)  # type: ignore[method-assign]
    brain._endpoint_available = available.__get__(brain)  # type: ignore[method-assign]
    brain._system_prompt = prompt.__get__(brain)  # type: ignore[method-assign]
    brain._endpoint_specs = lambda: [{"base_url": "http://x", "model": "m"}]  # type: ignore[method-assign]
    return brain


def _call(name: str, args: str = "{}") -> dict:
    return {"id": "c1", "type": "function", "function": {"name": name, "arguments": args}}


async def _run(brain: LLMBrain, **kw):
    spoken: list[str] = []
    escalations: list[str] = []

    async def on_sentence(s):
        spoken.append(s)

    async def on_tel(_c):
        return None

    async def on_esc(reason):
        escalations.append(reason)

    out = await brain.run_turn("do the thing", [], on_sentence, on_tel, asyncio.Event(), on_escalate=on_esc, **kw)
    return out, spoken, escalations


def test_giving_up_first_sentence_is_replaced_by_a_planned_attempt() -> None:
    reg = _Registry({"search": {"summary": "Gold is about 2000."}})
    seen: list[dict] = []
    brain = _brain(
        reg,
        [("I can't do that one, sorry.", []), ("", [_call("search")]), ("It is about two thousand.", [])],
        seen,
    )
    out, spoken, esc = asyncio.run(_run(brain))
    # Thinking is used to plan the tool calls only; the spoken answer after the tools does not think again.
    assert [s["think"] for s in seen] == [False, True, False]
    assert "PLANNING MODE" in seen[1]["system"] and "PLANNING MODE" not in seen[0]["system"]
    assert reg.calls == [("search", {})] and len(esc) == 1
    assert not any("can't" in s for s in spoken), "the give-up must never be spoken"
    assert "two thousand" in out


def test_failed_tool_triggers_a_planned_retry() -> None:
    reg = _Registry({"home": {"summary": "I couldn't find a device matching that."}, "search": {"summary": "ok result"}})
    seen: list[dict] = []
    brain = _brain(
        reg,
        [("", [_call("home")]), ("", [_call("search")]), ("Found it.", [])],
        seen,
    )
    out, spoken, esc = asyncio.run(_run(brain))
    assert [s["think"] for s in seen] == [False, True, False]
    assert [c[0] for c in reg.calls] == ["home", "search"] and len(esc) == 1
    assert out == "Found it."


def test_flow_tools_never_escalate() -> None:
    reg = _Registry({"self_improve": {"summary": "I can't do that yet; logged the gap."}})
    seen: list[dict] = []
    brain = _brain(reg, [("", [_call("self_improve")]), ("Want me to build that?", [])], seen)
    out, _spoken, esc = asyncio.run(_run(brain))
    assert esc == [] and [s["think"] for s in seen] == [False, False]
    assert tool_result_failed("self_improve", {"summary": "couldn't"}) is False


def test_normal_answers_stay_on_the_fast_path() -> None:
    reg = _Registry({})
    seen: list[dict] = []
    brain = _brain(reg, [("Paris is the capital of France.", [])], seen)
    out, _spoken, esc = asyncio.run(_run(brain))
    assert esc == [] and [s["think"] for s in seen] == [False] and "Paris" in out


def test_replan_note_starts_in_planning_mode() -> None:
    reg = _Registry({})
    seen: list[dict] = []
    brain = _brain(reg, [("Sorted.", [])], seen)
    _out, _spoken, esc = asyncio.run(_run(brain, escalate_note="the quick route failed"))
    assert [s["think"] for s in seen] == [True] and "the quick route failed" in seen[0]["system"] and len(esc) == 1


@pytest.mark.parametrize(
    "summary,expected",
    [
        ("I couldn't find a smart home device matching that.", True),
        ("Tool foo failed: boom", True),
        ("It's 21 degrees and sunny.", False),
        ("Playing Queen.", False),
    ],
)
def test_tool_failure_wording(summary: str, expected: bool) -> None:
    assert tool_result_failed("home", {"summary": summary}) is expected

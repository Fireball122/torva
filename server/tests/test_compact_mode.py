"""Compact mode: a short prompt and only the tools that fit, for a small model on a processor."""

from __future__ import annotations

from typing import Any

from server.config import Settings
from server.llm import COMPACT_PROMPT, COMPACT_TOOLS, LLMBrain, SYSTEM_PROMPT, compact_spec
from server.setup_wizard import BUNDLED_MODEL


def _spec(name: str) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": "x " * 300,
            "parameters": {"type": "object", "properties": {"query": {"type": "string", "description": "y " * 200}}},
        },
    }


class _Registry:
    def __init__(self, names: list[str]) -> None:
        self._names = names

    def openai_tools(self) -> list[dict[str, Any]]:
        return [_spec(n) for n in self._names]


def _brain(names: list[str], compact: bool = True) -> LLMBrain:
    brain = LLMBrain.__new__(LLMBrain)
    brain._registry = _Registry(names)  # type: ignore[attr-defined]
    brain._settings = Settings()  # type: ignore[attr-defined]
    brain._compact = compact  # type: ignore[attr-defined]
    return brain


def test_a_bundled_small_model_gets_compact_mode() -> None:
    assert BUNDLED_MODEL == "granite4:3b" and not Settings().llm_compact
    assert Settings(llm_compact=True).llm_compact


def test_compact_mode_sends_a_fraction_of_the_tools() -> None:
    names = ["timers", "weather", "search", "home_assistant", "self_improve", "camera"]
    tools = _brain(names)._tools()
    sent = [t["function"]["name"] for t in tools]
    assert "home_assistant" not in sent and "self_improve" not in sent
    assert {"timers", "weather", "search", "camera"} <= set(sent)
    assert [n for n in sent if n in COMPACT_TOOLS] == sent
    assert all(len(t["function"]["description"]) <= 200 for t in tools)


def test_compact_prompt_is_much_shorter_and_names_what_is_missing() -> None:
    brain = _brain(["timers", "weather", "search"])
    prompt = brain._compact_prompt()
    assert prompt.startswith(COMPACT_PROMPT) and len(prompt) * 4 < len(SYSTEM_PROMPT)
    assert "- timers and alarms: timers" in prompt
    assert "Home Assistant" in prompt and "Jellyfin" in prompt and "never say it was done" in prompt


def test_the_tools_a_set_up_service_offers_are_listed_without_the_missing_note() -> None:
    brain = _brain(["timers", "weather"])
    brain._settings = Settings(ha_url="http://hass:8123", ha_token="t0ken")  # type: ignore[attr-defined]
    brain._registry = _Registry(["timers", "weather", "home_assistant"])  # type: ignore[attr-defined]
    prompt = brain._compact_prompt()
    assert "Home Assistant" not in prompt.split("Not set up on this machine:")[1].split(".")[0]
    assert "Jellyfin" in prompt.split("Not set up on this machine:")[1]


def test_compact_tool_specs_keep_names_and_parameters_but_shorten_text() -> None:
    long = _spec("weather")
    short = compact_spec(long)
    assert short["function"]["name"] == "weather"
    assert len(short["function"]["description"]) <= 200
    assert len(short["function"]["parameters"]["properties"]["query"]["description"]) <= 80
    assert long["function"]["description"].startswith("x x ")
    assert set(COMPACT_TOOLS) >= {"timers", "lists", "weather", "directions", "search", "routines"}

"""The router sends free-text targets to the `home` tool as `query`.

Policy (see `action_safety.py`): a protected device (lock, garage, main PC) the user did not name outright asks first;
one they named outright runs. These tests pin both halves so a refactor cannot silently flip either.
"""
from __future__ import annotations

import pytest

from server.action_safety import assess_action


@pytest.mark.parametrize(
    "query,command,utterance",
    [
        ("the front door", "on", "turn that on"),  # steered by retrieved text or a mishearing, never named
        ("front door lock", "off", "turn everything off"),
        ("the garage door", "on", "open up"),
        ("main pc", "off", "shut it down"),
    ],
)
def test_protected_target_not_named_by_the_user_asks(query: str, command: str, utterance: str) -> None:
    held = assess_action("home", {"action": "control", "query": query, "command": command}, utterance, cfg={"safety": {"protected_entities": ["switch.main_pc_desktop"]}})
    assert held is not None, f"{utterance!r} would run without asking"


@pytest.mark.parametrize(
    "query,command,utterance",
    [("front door", "on", "unlock the front door"), ("garage", "on", "open the garage door")],
)
def test_protected_target_named_outright_runs(query: str, command: str, utterance: str) -> None:
    assert assess_action("home", {"action": "control", "query": query, "command": command}, utterance, cfg={}) is None


def test_ordinary_lights_do_not_ask() -> None:
    assert assess_action("home", {"action": "control", "query": "the lights", "command": "off"}, "turn off the lights", cfg={}) is None

"""The HA tool's clarification result and the dialogue layer's answer handling must agree on the real argument names.

Both halves are unit tested alone with fakes; this drives the real HA tool, answers its question through
`dialogue.option_args`, and checks that exactly the chosen entity is switched.
"""

from __future__ import annotations

import pytest

from server import dialogue
from server.tests.test_ha_exposure import SETTINGS, FakeHA, _expose
from server.tools import home_assistant as ha


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_args",
    [
        {"action": "area_action", "domain": "light", "operation": "turn_off"},
        {"action": "area_action", "domain": "light", "operation": "turn_off", "query": "the lights"},
    ],
)
async def test_answering_the_question_switches_only_the_chosen_light(monkeypatch: pytest.MonkeyPatch, first_args: dict) -> None:
    _expose(monkeypatch, None)
    fake = FakeHA(monkeypatch)

    asked = await ha.run(dict(first_args), SETTINGS)
    assert asked["needs_clarification"] is True and "Kitchen Strip Light" in asked["options"]
    assert fake.calls == []

    follow_up = dialogue.option_args(asked["tool"], asked["args"], "Kitchen Strip Light", str(asked.get("slot") or ""))
    done = await ha.run(follow_up, SETTINGS)

    assert not done.get("needs_clarification"), done
    assert fake.calls == [("light/turn_off", {"entity_id": ["light.kitchen_strip"]})] or fake.calls == [
        ("light/turn_off", {"entity_id": "light.kitchen_strip"})
    ], fake.calls

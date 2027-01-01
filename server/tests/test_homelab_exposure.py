"""The 'home' (homelab) tool honours HA exposure, speaks the honest resolver text, and asks on ties."""

from __future__ import annotations

import json
import time
from typing import Any

import httpx
import pytest

from server.config import Settings
from server.tools import home_assistant as ha
from server.tools import homelab

SETTINGS = Settings(ha_url="http://mock-ha:8123/api", ha_token="secret-token")
_REAL_CLIENT = httpx.AsyncClient  # captured before any test patches it

AREAS = [{"area_id": "kitchen", "name": "Kitchen"}]


def _ent(eid: str, name: str, area_id: str | None = None, area_name: str = "") -> dict[str, Any]:
    return {
        "entity_id": eid,
        "domain": eid.split(".", 1)[0],
        "name": name,
        "state": "off",
        "area_id": area_id,
        "area_name": area_name,
        "disabled": False,
    }


def _state(ent: dict[str, Any]) -> dict[str, Any]:
    return {"entity_id": ent["entity_id"], "state": "off", "attributes": {"friendly_name": ent["name"]}}


class Home:
    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        items: list[dict[str, Any]],
        expose: dict[str, Any] | None = None,
        stub_card: bool = True,
    ) -> None:
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self.states = [_state(e) for e in items]
        ents = {e["entity_id"]: e for e in items}
        monkeypatch.setattr(
            ha,
            "_REGISTRY",
            {
                "updated_at": time.time(),
                "areas": list(AREAS),
                "devices": [],
                "entities": ents,
                "area_entities": {"kitchen": [k for k, v in ents.items() if v.get("area_id") == "kitchen"]},
                "scenes": [],
                "scripts": [],
                "error": None,
            },
        )
        monkeypatch.setattr(ha, "_expose_cfg", lambda: dict(expose or {}))

        async def no_sync(settings: Settings) -> dict[str, Any]:
            return ha._REGISTRY

        async def fetch(ha_url: str, token: str, cache_seconds: float = 5.0) -> list[dict[str, Any]]:
            return self.states

        async def card(settings: Settings) -> dict[str, Any]:
            return {"type": "home"}

        def handler(request: httpx.Request) -> httpx.Response:
            if "/services/" in request.url.path:
                self.posts.append((request.url.path.removeprefix("/api/services/"), json.loads(request.content)))
            return httpx.Response(200, json=[])

        transport = httpx.MockTransport(handler)
        monkeypatch.setattr(ha, "ensure_registry", no_sync)
        monkeypatch.setattr(homelab, "_fetch_ha_states", fetch)
        if stub_card:
            monkeypatch.setattr(homelab, "build_home_card", card)
        monkeypatch.setattr(homelab, "_ha_cache", {})
        monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: _REAL_CLIENT(*a, transport=transport, **k))


LIGHTS = [
    _ent("light.kitchen_main", "Kitchen Light", "kitchen", "Kitchen"),
    _ent("light.hall", "Hallway Light"),
    _ent("light.lr", "Living Room Light"),
    _ent("switch.main_pc_desktop", "Main PC Desktop"),
]


@pytest.mark.asyncio
async def test_missing_device_speaks_honest_sentence_not_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    h = Home(monkeypatch, LIGHTS)
    res = await homelab.run({"action": "control", "query": "bedroom light", "command": "on"}, SETTINGS)
    assert res["summary"] == "I don't see a bedroom light. I have: hallway, kitchen and living room lights."
    assert h.posts == []


@pytest.mark.asyncio
async def test_tie_returns_clarification_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    h = Home(monkeypatch, LIGHTS)
    args = {"action": "control", "query": "the lights", "command": "off"}
    res = await homelab.run(args, SETTINGS)
    assert res["needs_clarification"] is True
    assert res["summary"] == res["question"] and res["question"].startswith("Which light do you mean")
    assert res["tool"] == "home" and res["args"] == args
    assert 2 <= len(res["options"]) <= 6 and "Hallway Light" in res["options"]
    assert res["card"] == {"type": "home"}
    assert h.posts == []


@pytest.mark.asyncio
async def test_answering_the_tie_question_switches_only_that_light(monkeypatch: pytest.MonkeyPatch) -> None:
    from server import dialogue

    h = Home(monkeypatch, LIGHTS)
    asked = await homelab.run({"action": "control", "query": "the lights", "command": "off"}, SETTINGS)
    follow_up = dialogue.option_args(asked["tool"], asked["args"], "Hallway Light", str(asked.get("slot") or ""))
    done = await homelab.run(follow_up, SETTINGS)
    assert "needs_clarification" not in done, done
    assert len(h.posts) == 1 and h.posts[0][0] == "light/turn_off"
    assert h.posts[0][1]["entity_id"] in ("light.hall", ["light.hall"])


@pytest.mark.asyncio
async def test_all_the_lights_still_acts_without_asking(monkeypatch: pytest.MonkeyPatch) -> None:
    h = Home(monkeypatch, LIGHTS)
    res = await homelab.run({"action": "control", "query": "all the lights", "command": "off"}, SETTINGS)
    assert "needs_clarification" not in res
    assert len(h.posts) == 1 and h.posts[0][0] == "light/turn_off"
    assert sorted(h.posts[0][1]["entity_id"]) == ["light.hall", "light.kitchen_main", "light.lr"]


@pytest.mark.asyncio
async def test_hidden_entity_by_explicit_id_is_not_controlled(monkeypatch: pytest.MonkeyPatch) -> None:
    h = Home(monkeypatch, LIGHTS, {"deny": ["switch.main_pc_desktop"]})
    res = await homelab.run({"action": "control", "entity_id": "switch.main_pc_desktop", "command": "off"}, SETTINGS)
    assert h.posts == []
    assert "Turned off" not in res["summary"] and "Main PC" not in res["summary"]


@pytest.mark.asyncio
async def test_hidden_entity_state_is_not_readable(monkeypatch: pytest.MonkeyPatch) -> None:
    Home(monkeypatch, LIGHTS, {"domains": ["light"]})
    res = await homelab.run({"action": "get_state", "entity_id": "switch.main_pc_desktop"}, SETTINGS)
    assert " is off" not in res["summary"] and "Main PC" not in res["summary"]


@pytest.mark.asyncio
async def test_loose_fallback_is_limited_to_resolved_entities(monkeypatch: pytest.MonkeyPatch) -> None:
    # The resolver finds the one thermostat; the loose scorer must not wander to the scene listed first.
    items = [_ent("climate.main", "Thermostat")]
    h = Home(monkeypatch, items)
    h.states.insert(0, _state(_ent("scene.thermostat_boost", "Thermostat Boost")))
    await homelab.run({"action": "control", "query": "thermostat", "command": "off"}, SETTINGS)
    assert [p[0] for p in h.posts] == ["climate/turn_off"]
    assert h.posts[0][1] == {"entity_id": "climate.main"}


@pytest.mark.asyncio
async def test_home_card_omits_hidden_devices(monkeypatch: pytest.MonkeyPatch) -> None:
    Home(monkeypatch, LIGHTS, {"deny": ["switch.main_pc_desktop"]}, stub_card=False)
    monkeypatch.setattr(homelab, "load_runtime_config", lambda: {"tools": {"homelab": {"nodes": []}}})
    card = await homelab.build_home_card(SETTINGS)
    names = {e["name"] for e in card["ha"]["entities"]}
    assert "Main PC Desktop" not in names and "Hallway Light" in names
    assert all(d["name"] != "Main PC Desktop" for d in card["devices"])

"""Home Assistant exposure control, ambiguity, missing-device honesty, listing and failure paths.

Everything runs against a fake registry and ``httpx.MockTransport``; nothing touches the network.
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable

import httpx
import pytest

from server.config import Settings
from server.tools import home_assistant as ha
from server.tools.home_assistant import resolve_query

SETTINGS = Settings(ha_url="http://mock-ha:8123/api", ha_token="secret-token")
_REAL_CLIENT = httpx.AsyncClient  # captured before any test patches it, so repeated FakeHA() calls do not nest


def _ent(eid: str, name: str, area_id: str | None = None, area_name: str = "", state: str = "off", **extra: Any) -> dict[str, Any]:
    return {
        "entity_id": eid,
        "domain": eid.split(".", 1)[0],
        "name": name,
        "state": state,
        "area_id": area_id,
        "area_name": area_name,
        "disabled": False,
        **extra,
    }


AREAS = [
    {"area_id": "kitchen", "name": "Kitchen"},
    {"area_id": "living_room", "name": "Living Room"},
    {"area_id": "bedroom", "name": "Bedroom"},
]

HOUSE = [
    _ent("light.kitchen_main", "Kitchen Light", "kitchen", "Kitchen"),
    _ent("light.kitchen_strip", "Kitchen Strip Light", "kitchen", "Kitchen"),
    _ent("light.lr_floor", "Living Room Light", "living_room", "Living Room"),
    _ent("light.hall", "Hallway Light"),
    _ent("switch.main_pc_desktop", "Main PC Desktop"),
    _ent("switch.fan_plug", "Desk Fan Plug", "living_room", "Living Room"),
    _ent("fan.lr_fan", "Living Room Fan", "living_room", "Living Room"),
    _ent("sensor.kitchen_temp", "Kitchen Temperature", "kitchen", "Kitchen", state="21"),
]


def _entities(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {e["entity_id"]: e for e in items}


def _registry(items: list[dict[str, Any]]) -> dict[str, Any]:
    ents = _entities(items)
    area_entities: dict[str, list[str]] = {a["area_id"]: [] for a in AREAS}
    for eid, e in ents.items():
        if e.get("area_id") in area_entities:
            area_entities[e["area_id"]].append(eid)
    return {
        "updated_at": time.time(),
        "areas": list(AREAS),
        "devices": [],
        "entities": ents,
        "area_entities": area_entities,
        "scenes": [],
        "scripts": [],
        "error": None,
    }


def _expose(monkeypatch: pytest.MonkeyPatch, cfg: dict[str, Any] | None) -> None:
    monkeypatch.setattr(ha, "_expose_cfg", lambda: dict(cfg or {}))


class FakeHA:
    """Fake HA REST endpoint: records service calls, optionally failing with a status or exception."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, items: list[dict[str, Any]] | None = None, handler: Callable[[httpx.Request], httpx.Response] | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self._handler = handler
        monkeypatch.setattr(ha, "_REGISTRY", _registry(HOUSE if items is None else items))
        transport = httpx.MockTransport(self._handle)

        def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = transport
            return _REAL_CLIENT(*args, **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", client)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self._handler:
            return self._handler(request)
        return httpx.Response(200, json=[])

    @property
    def calls(self) -> list[tuple[str, dict[str, Any]]]:
        return [(r.url.path.removeprefix("/api/services/"), json.loads(r.content)) for r in self.requests if "/services/" in r.url.path]


# ---------------------------------------------------------------- exposure (resolve_query)


def test_exposure_absent_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, None)
    assert ha.exposure_active() is False
    res = resolve_query("main pc desktop", None, _entities(HOUSE), AREAS)
    assert res["entity_ids"] == ["switch.main_pc_desktop"]


def test_domain_allow_list_hides_other_domains(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, {"domains": ["light"]})
    ents = _entities(HOUSE)
    assert resolve_query("main pc desktop", None, ents, AREAS)["entity_ids"] == []
    assert resolve_query("kitchen lights", None, ents, AREAS)["entity_ids"] == ["light.kitchen_main", "light.kitchen_strip"]
    assert "switch.fan_plug" not in resolve_query("all the switches", None, ents, AREAS)["entity_ids"]


def test_area_and_entity_allow_lists_are_a_union(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, {"areas": ["Living Room"], "entities": ["light.hall"]})
    ents = ha.filter_exposed(_entities(HOUSE))
    assert set(ents) == {"light.lr_floor", "switch.fan_plug", "fan.lr_fan", "light.hall"}


def test_deny_always_wins_over_allow(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, {"domains": ["light", "switch"], "entities": ["switch.main_pc_desktop"], "deny": ["switch.main_pc*", "light.hall"]})
    ents = ha.filter_exposed(_entities(HOUSE))
    assert "switch.main_pc_desktop" not in ents and "light.hall" not in ents
    assert "light.kitchen_main" in ents and "switch.fan_plug" in ents
    assert resolve_query("main pc desktop", None, _entities(HOUSE), AREAS)["entity_ids"] == []


def test_deny_alone_hides_only_the_denied(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, {"deny": ["switch.main_pc_desktop"]})
    ents = ha.filter_exposed(_entities(HOUSE))
    assert "switch.main_pc_desktop" not in ents and len(ents) == len(HOUSE) - 1


def test_hidden_entities_never_appear_in_honest_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, {"domains": ["light"]})
    res = resolve_query("garage opener", None, _entities(HOUSE), AREAS)
    assert res["entity_ids"] == []
    assert "Main PC" not in res["spoken"]


def test_compact_prompt_omits_hidden_entities(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeHA(monkeypatch)
    _expose(monkeypatch, {"domains": ["light"]})
    text = ha.compact_prompt()
    assert "light.kitchen_main" in text and "switch.fan_plug" not in text


# ---------------------------------------------------------------- exact beats substring, ties


def test_exact_friendly_name_beats_longer_name(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, None)
    items = [
        _ent("light.desk", "Desk Lamp"),
        _ent("light.desk_strip", "Desk Lamp Strip"),
    ]
    res = resolve_query("desk lamp", None, _entities(items), AREAS)
    assert res["entity_ids"] == ["light.desk"] and res["scope"] == "name"


def test_alias_counts_as_exact(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, None)
    items = [
        _ent("light.hall", "Hallway Light", aliases=["Corridor"]),
        _ent("light.hall_strip", "Corridor Strip Light"),
    ]
    assert resolve_query("the corridor", None, _entities(items), AREAS)["entity_ids"] == ["light.hall"]


def test_whole_word_beats_fuzzy(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, None)
    items = [
        _ent("light.hall_main", "Hall Light"),
        _ent("light.hallo", "Hallo Strip"),
    ]
    # 'hall' fuzzy-matches 'hallo' too; the whole-word hit must win outright instead of tying.
    assert resolve_query("hall", None, _entities(items), AREAS)["entity_ids"] == ["light.hall_main"]


def test_tie_reports_options_instead_of_picking(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, None)
    items = [
        _ent("switch.main_pc", "Main PC"),
        _ent("switch.ai_pc", "AI PC"),
        _ent("light.hall", "Hallway Light"),
    ]
    res = resolve_query("pc", None, _entities(items), AREAS)
    assert res["entity_ids"] == [] and res["scope"] == "ambiguous"
    assert res["options"] == ["AI PC", "Main PC"]
    assert res["question"] == res["spoken"] and "AI PC or Main PC" in res["question"]


def test_two_exact_name_duplicates_are_a_tie(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, None)
    items = [_ent("light.a", "Nook"), _ent("light.b", "Nook")]
    res = resolve_query("nook", None, _entities(items), AREAS)
    assert res["scope"] == "ambiguous" and res["entity_ids"] == [] and res["options"] == ["Nook"]


# ---------------------------------------------------------------- ambiguity and groups via run()


@pytest.mark.asyncio
async def test_bare_domain_with_many_lights_asks_which(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, None)
    fake = FakeHA(monkeypatch)
    args = {"action": "area_action", "domain": "light", "operation": "turn_off"}
    res = await ha.run(args, SETTINGS)
    assert res["needs_clarification"] is True
    assert res["tool"] == "home_assistant" and res["args"] == args
    assert res["summary"] == res["question"]
    assert 2 <= len(res["options"]) <= 6
    assert set(res["options"]) <= {"Kitchen Light", "Kitchen Strip Light", "Living Room Light", "Hallway Light"}
    assert fake.calls == []  # nothing was switched while the question is open


@pytest.mark.asyncio
async def test_options_are_capped_at_six(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, None)
    items = [_ent(f"light.l{i}", f"Lamp {i}") for i in range(10)]
    FakeHA(monkeypatch, items)
    res = await ha.run({"action": "area_action", "query": "the lights", "operation": "turn_off"}, SETTINGS)
    assert res["needs_clarification"] is True and len(res["options"]) == 6
    assert "10 lights" in res["question"]


@pytest.mark.asyncio
async def test_single_light_acts_without_asking(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, None)
    fake = FakeHA(monkeypatch, [_ent("light.only", "Only Light")])
    res = await ha.run({"action": "area_action", "domain": "light", "operation": "turn_off"}, SETTINGS)
    assert "needs_clarification" not in res
    assert fake.calls == [("light/turn_off", {"entity_id": ["light.only"]})]


@pytest.mark.asyncio
async def test_all_the_lights_acts_on_whole_set_in_one_call(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, None)
    fake = FakeHA(monkeypatch)
    res = await ha.run({"action": "area_action", "area": "all", "domain": "light", "operation": "turn_off"}, SETTINGS)
    assert "needs_clarification" not in res
    assert len(fake.calls) == 1
    path, payload = fake.calls[0]
    assert path == "light/turn_off"
    assert sorted(payload["entity_id"]) == ["light.hall", "light.kitchen_main", "light.kitchen_strip", "light.lr_floor"]
    assert res["summary"].startswith("Turned off 4 lights")


@pytest.mark.asyncio
async def test_all_flag_without_area_acts_on_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, None)
    fake = FakeHA(monkeypatch)
    res = await ha.run({"action": "area_action", "query": "lights", "all": True, "operation": "turn_on"}, SETTINGS)
    assert "needs_clarification" not in res and len(fake.calls) == 1 and fake.calls[0][0] == "light/turn_on"


@pytest.mark.asyncio
async def test_every_light_in_the_kitchen_is_one_call(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, None)
    fake = FakeHA(monkeypatch)
    res = await ha.run({"action": "area_action", "area": "every light in the kitchen", "operation": "turn_off"}, SETTINGS)
    assert "needs_clarification" not in res
    assert fake.calls == [("light/turn_off", {"entity_id": ["light.kitchen_main", "light.kitchen_strip"]})]
    assert "Kitchen" in res["summary"] and "2 lights" in res["summary"]


@pytest.mark.asyncio
async def test_mixed_domains_use_one_call_per_domain(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, None)
    fake = FakeHA(monkeypatch)
    res = await ha.run(
        {"action": "area_action", "entity_id": "light.kitchen_main,light.hall,fan.lr_fan", "operation": "turn_off", "area": "downstairs"},
        SETTINGS,
    )
    assert fake.calls == [
        ("light/turn_off", {"entity_id": ["light.kitchen_main", "light.hall"]}),
        ("fan/turn_off", {"entity_id": ["fan.lr_fan"]}),
    ]
    assert "2 lights and 1 fan" in res["summary"]


@pytest.mark.asyncio
async def test_exposure_blocks_service_calls_and_state(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, {"domains": ["light"], "deny": ["light.hall"]})
    fake = FakeHA(monkeypatch)
    off = await ha.run({"action": "call_service", "domain": "switch", "service": "turn_off", "entity_id": "switch.main_pc_desktop"}, SETTINGS)
    assert "not set up to control Main PC Desktop" in off["summary"]
    hall = await ha.run({"action": "area_action", "entity_id": "light.hall", "operation": "turn_off", "area": "hall"}, SETTINGS)
    assert "not set up to control Hallway Light" in hall["summary"]
    state = await ha.run({"action": "get_state", "entity_id": "switch.main_pc_desktop"}, SETTINGS)
    assert "not set up to control" in state["summary"]
    untargeted = await ha.run({"action": "call_service", "domain": "light", "service": "turn_off", "service_data": {"area_id": "kitchen"}}, SETTINGS)
    assert "specific device" in untargeted["summary"]
    everything = await ha.run({"action": "call_service", "domain": "light", "service": "turn_off", "entity_id": "all"}, SETTINGS)
    assert "everything at once" in everything["summary"]
    assert fake.requests == []  # none of the blocked requests reached Home Assistant


@pytest.mark.asyncio
async def test_exposed_service_call_still_works(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, {"domains": ["light"]})
    fake = FakeHA(monkeypatch)
    res = await ha.run({"action": "call_service", "domain": "light", "service": "turn_off", "entity_id": "light.hall"}, SETTINGS)
    assert res["telemetry"]["status"] == "ok"
    assert fake.calls == [("light/turn_off", {"entity_id": "light.hall"})]


@pytest.mark.asyncio
async def test_unknown_explicit_entity_is_not_reported_as_success(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, None)
    fake = FakeHA(monkeypatch)
    res = await ha.run({"action": "call_service", "domain": "light", "service": "turn_on", "entity_id": "light.bedroom"}, SETTINGS)
    assert "don't see bedroom in Home Assistant" in res["summary"] and "didn't do anything" in res["summary"]
    assert fake.requests == []


# ---------------------------------------------------------------- missing device honesty


@pytest.mark.asyncio
async def test_missing_bedroom_light_says_what_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, None)
    items = [
        _ent("light.kitchen", "Kitchen Light", "kitchen", "Kitchen"),
        _ent("light.lr", "Living Room Light", "living_room", "Living Room"),
        _ent("light.hall", "Hallway Light"),
        _ent("switch.main_pc_desktop", "Main PC Desktop"),
    ]
    fake = FakeHA(monkeypatch, items)
    res = await ha.run({"action": "area_action", "area": "bedroom", "domain": "light", "operation": "turn_on"}, SETTINGS)
    assert res["summary"] == "I don't see a bedroom light. I have: hallway, kitchen and living room lights."
    assert "success" not in res["summary"].lower() and res["telemetry"]["status"] == "warn"
    assert fake.calls == []


@pytest.mark.asyncio
async def test_missing_device_with_none_of_that_type_offers_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, None)
    FakeHA(monkeypatch, [_ent("switch.main_pc_desktop", "Main PC Desktop")])
    res = await ha.run({"action": "area_action", "area": "bedroom lights", "operation": "turn_off"}, SETTINGS)
    assert "I don't see a bedroom light." in res["summary"]
    assert "no lights to control" in res["summary"] and "Add one" in res["summary"]


@pytest.mark.asyncio
async def test_unknown_device_name_lists_devices(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, None)
    FakeHA(monkeypatch)
    res = await ha.run({"action": "area_action", "area": "garage door opener", "operation": "turn_on"}, SETTINGS)
    assert res["summary"].startswith("I don't see a garage door opener.")
    assert "I have:" in res["summary"] and "needs_clarification" not in res


# ---------------------------------------------------------------- list queries


@pytest.mark.asyncio
async def test_which_lights_do_you_have(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, None)
    FakeHA(monkeypatch)
    res = await ha.run({"action": "list_entities", "domain": "light"}, SETTINGS)
    assert res["summary"] == "I have 4 lights: hallway, kitchen, kitchen strip and living room lights."
    assert res["card"]["type"] == "devices" and res["card"]["total"] == 4
    assert {i["entity_id"] for i in res["card"]["items"]} == {"light.hall", "light.kitchen_main", "light.kitchen_strip", "light.lr_floor"}


@pytest.mark.asyncio
async def test_list_in_area_without_type(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, None)
    FakeHA(monkeypatch)
    res = await ha.run({"action": "list_entities", "query": "what devices are in the kitchen"}, SETTINGS)
    assert res["summary"].startswith("In the kitchen I have 2 devices:")
    assert {i["entity_id"] for i in res["card"]["items"]} == {"light.kitchen_main", "light.kitchen_strip"}


@pytest.mark.asyncio
async def test_list_my_switches_and_exposure(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, {"deny": ["switch.main_pc_desktop"]})
    FakeHA(monkeypatch)
    res = await ha.run({"action": "list_entities", "query": "list my switches"}, SETTINGS)
    assert res["summary"].startswith("I have 1 switch:")
    assert [i["entity_id"] for i in res["card"]["items"]] == ["switch.fan_plug"]
    assert "Main PC" not in json.dumps(res)


@pytest.mark.asyncio
async def test_long_list_is_capped_in_speech_but_full_on_card(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, None)
    FakeHA(monkeypatch, [_ent(f"light.l{i:02d}", f"Lamp {i:02d}") for i in range(12)])
    res = await ha.run({"action": "list_entities", "domain": "light"}, SETTINGS)
    assert "and 4 more" in res["summary"] and "Lamp 07" in res["summary"] and "Lamp 08" not in res["summary"]
    assert len(res["card"]["items"]) == 12


@pytest.mark.asyncio
async def test_list_empty_and_unknown_area(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, None)
    FakeHA(monkeypatch)
    none = await ha.run({"action": "list_entities", "domain": "light", "area": "bedroom"}, SETTINGS)
    assert none["summary"].startswith("I don't see any lights in the bedroom.") and "I do have:" in none["summary"]
    nowhere = await ha.run({"action": "list_entities", "domain": "light", "area": "garage"}, SETTINGS)
    assert nowhere["summary"].startswith("I don't have an area called garage.") and "Kitchen" in nowhere["summary"]
    covers = await ha.run({"action": "list_entities", "domain": "cover"}, SETTINGS)
    assert covers["summary"].startswith("I don't see any covers.")


@pytest.mark.asyncio
async def test_list_with_no_registry_is_honest(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, None)
    FakeHA(monkeypatch, [])
    monkeypatch.setattr(ha, "ensure_registry", _no_sync)
    res = await ha.run({"action": "list_entities", "domain": "light"}, SETTINGS)
    assert res["summary"] == "I can't read the device list from Home Assistant right now."


async def _no_sync(settings: Settings) -> dict[str, Any]:
    return ha._REGISTRY


# ---------------------------------------------------------------- failure paths


@pytest.mark.parametrize(
    ("status", "needle"),
    [(401, "access token"), (403, "access token"), (404, "doesn't know"), (400, "didn't accept"), (500, "problem handling")],
)
@pytest.mark.asyncio
async def test_http_status_failures_are_short_and_clean(monkeypatch: pytest.MonkeyPatch, status: int, needle: str) -> None:
    _expose(monkeypatch, None)
    FakeHA(monkeypatch, handler=lambda r: httpx.Response(status, json={"message": "x"}))
    res = await ha.run({"action": "area_action", "area": "kitchen", "domain": "light", "operation": "turn_off"}, SETTINGS)
    assert needle in res["summary"]
    _assert_clean(res)


@pytest.mark.asyncio
async def test_timeout_and_unreachable_are_short_and_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, None)

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out", request=request)

    FakeHA(monkeypatch, handler=timeout)
    res = await ha.run({"action": "area_action", "area": "kitchen", "domain": "light", "operation": "turn_off"}, SETTINGS)
    assert res["summary"] == "Home Assistant took too long to answer."
    _assert_clean(res)

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    FakeHA(monkeypatch, handler=down)
    res = await ha.run({"action": "get_state", "entity_id": "light.hall"}, SETTINGS)
    assert res["summary"] == "I can't reach Home Assistant right now."
    _assert_clean(res)


@pytest.mark.asyncio
async def test_weather_when_ha_is_down_does_not_claim_no_entity(monkeypatch: pytest.MonkeyPatch) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    FakeHA(monkeypatch, handler=down)
    res = await ha.run({"action": "get_weather"}, SETTINGS)
    assert res["summary"] == "I can't reach Home Assistant right now."
    _assert_clean(res)


@pytest.mark.asyncio
async def test_unexpected_error_does_not_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeHA(monkeypatch, handler=lambda r: httpx.Response(200, content=b"not json"))
    res = await ha.run({"action": "get_state", "entity_id": "light.hall"}, SETTINGS)
    assert res["summary"] == "Something went wrong talking to Home Assistant."
    _assert_clean(res)


@pytest.mark.asyncio
async def test_registry_down_area_action_is_honest(monkeypatch: pytest.MonkeyPatch) -> None:
    _expose(monkeypatch, None)
    FakeHA(monkeypatch, [])
    monkeypatch.setattr(ha, "ensure_registry", _no_sync)
    res = await ha.run({"action": "area_action", "area": "kitchen", "domain": "light", "operation": "turn_off"}, SETTINGS)
    assert res["summary"] == "I can't read the device list from Home Assistant right now."


def _assert_clean(res: dict[str, Any]) -> None:
    blob = json.dumps(res)
    assert "mock-ha" not in blob and "http" not in blob.lower() and "Traceback" not in blob
    assert "secret-token" not in blob
    assert len(res["summary"]) < 120

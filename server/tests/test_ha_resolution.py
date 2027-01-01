"""Unit tests for Home Assistant natural-phrase resolution (fake registry, no network)."""

from __future__ import annotations

import pytest

from server.tools.home_assistant import resolve_query


def _ent(eid: str, name: str, area_id: str | None = None, area_name: str = "", state: str = "off", disabled: bool = False) -> dict:
    return {
        "entity_id": eid,
        "domain": eid.split(".", 1)[0],
        "name": name,
        "state": state,
        "area_id": area_id,
        "area_name": area_name,
        "disabled": disabled,
    }


AREAS = [
    {"area_id": "living_room", "name": "Living Room"},
    {"area_id": "kitchen", "name": "Kitchen"},
    {"area_id": "bedroom", "name": "Bedroom"},
    {"area_id": "homelab", "name": "Homelab"},
]

ENTITIES = {
    e["entity_id"]: e
    for e in [
        _ent("light.bed_ceiling", "Bedroom Ceiling", "bedroom", "Bedroom"),
        _ent("light.bed_lamp", "Nightstand Lamp", "bedroom", "Bedroom"),
        _ent("light.lr_floor", "Floor Light", "living_room", "Living Room"),
        _ent("light.kitchen_strip", "Under Cabinet", "kitchen", "Kitchen"),
        _ent("light.hall", "Hallway Light"),
        _ent("light.dead", "Old Bulb", "bedroom", "Bedroom", disabled=True),
        _ent("fan.bed_fan", "Bedroom Fan", "bedroom", "Bedroom"),
        _ent("cover.lr_blinds", "Living Room Blinds", "living_room", "Living Room"),
        _ent("switch.main_pc", "Main PC"),
        _ent("switch.ai_pc", "AI PC"),
        _ent("scene.movie", "Movie Night", "living_room", "Living Room"),
    ]
}


def test_bedroom_lights_resolves_all_enabled_lights_in_area() -> None:
    res = resolve_query("the bedroom lights", None, ENTITIES, AREAS)
    assert res["entity_ids"] == ["light.bed_ceiling", "light.bed_lamp"]
    assert res["area"] == "Bedroom" and res["scope"] == "area"


@pytest.mark.parametrize("phrase", ["bedroom light", "bed room lights", "lights in the bedroom", "bedroom lamp", "bedroom lamps"])
def test_plural_singular_word_order_and_domain_synonyms(phrase: str) -> None:
    res = resolve_query(phrase, None, ENTITIES, AREAS)
    assert res["entity_ids"] == ["light.bed_ceiling", "light.bed_lamp"], phrase


def test_domain_argument_overrides_default_group() -> None:
    res = resolve_query("bedroom", "fan", ENTITIES, AREAS)
    assert res["entity_ids"] == ["fan.bed_fan"]
    res = resolve_query("bedroom fan", None, ENTITIES, AREAS)
    assert res["entity_ids"] == ["fan.bed_fan"]


def test_blinds_map_to_cover_domain() -> None:
    res = resolve_query("living room blinds", None, ENTITIES, AREAS)
    assert res["entity_ids"] == ["cover.lr_blinds"]


def test_two_word_area_and_multiple_areas() -> None:
    assert resolve_query("living room lights", None, ENTITIES, AREAS)["entity_ids"] == ["light.lr_floor"]
    both = resolve_query("kitchen and living room lights", None, ENTITIES, AREAS)
    assert both["entity_ids"] == ["light.kitchen_strip", "light.lr_floor"]


def test_area_with_leftover_word_filters_by_name() -> None:
    res = resolve_query("bedroom ceiling light", None, ENTITIES, AREAS)
    assert res["entity_ids"] == ["light.bed_ceiling"]


def test_device_inherits_area_via_entity_area_id() -> None:
    # The registry sync stores the device's area on the entity; resolution relies on area_id only.
    ents = {"light.x": _ent("light.x", "Lamp X", "kitchen", "Kitchen")}
    assert resolve_query("kitchen lights", None, ents, AREAS)["entity_ids"] == ["light.x"]


def test_whole_home_scopes() -> None:
    res = resolve_query("all the lights", None, ENTITIES, AREAS)
    assert res["scope"] == "all"
    assert res["entity_ids"] == sorted(["light.bed_ceiling", "light.bed_lamp", "light.lr_floor", "light.kitchen_strip", "light.hall"])
    down = resolve_query("everything downstairs", None, ENTITIES, AREAS)
    assert down["scope"] == "all" and "light.hall" in down["entity_ids"]
    assert "switch.main_pc" not in down["entity_ids"]


def test_friendly_name_fuzzy_and_ambiguity_guard() -> None:
    assert resolve_query("hallway lights", None, ENTITIES, AREAS)["entity_ids"] == ["light.hall"]
    assert resolve_query("movie night", None, ENTITIES, AREAS)["entity_ids"] == ["scene.movie"]
    assert resolve_query("nightstand lamp", None, ENTITIES, AREAS)["entity_ids"] == ["light.bed_lamp"]
    amb = resolve_query("pc", None, ENTITIES, AREAS)
    assert amb["entity_ids"] == [] and amb["scope"] == "ambiguous"
    assert resolve_query("main pc", None, ENTITIES, AREAS)["entity_ids"] == ["switch.main_pc"]


def test_question_words_are_ignored() -> None:
    assert resolve_query("is the nightstand lamp on", None, ENTITIES, AREAS)["entity_ids"] == ["light.bed_lamp"]


def test_disabled_entities_are_never_targeted() -> None:
    assert "light.dead" not in resolve_query("bedroom lights", None, ENTITIES, AREAS)["entity_ids"]


def test_empty_area_gives_specific_actionable_failure() -> None:
    ents = {
        "light.amzn_screen": _ent("light.amzn_screen", "Amzn Screen", state="unavailable"),
        "light.hall": _ent("light.hall", "Hallway Light"),
    }
    res = resolve_query("bedroom lights", None, ents, AREAS)
    assert res["entity_ids"] == []
    assert "2 lights but none in a Bedroom area" in res["reason"]
    assert "want me to use" in res["reason"]
    assert res["suggestions"][0] == "light.hall"  # available entity ranks before unavailable


def test_no_lights_at_all_says_what_to_add() -> None:
    res = resolve_query("bedroom lights", None, {"switch.main_pc": _ent("switch.main_pc", "Main PC")}, AREAS)
    assert res["entity_ids"] == []
    assert "0 lights but none in a Bedroom area" in res["reason"]
    assert "assign it to the Bedroom area" in res["reason"]


def test_unknown_name_failure_is_specific() -> None:
    res = resolve_query("garage door opener", None, ENTITIES, AREAS)
    assert res["entity_ids"] == []
    assert res["reason"] and "Home Assistant has" in res["reason"]


@pytest.mark.parametrize("phrase", ["the bedroom lights", "bedroom light", "lights in the bedroom", "bedroom lamp"])
def test_missing_bedroom_light_never_resolves_to_main_pc_switch(phrase: str) -> None:
    ents = {
        e["entity_id"]: e
        for e in [
            _ent("light.lr_floor", "Floor Light", "living_room", "Living Room"),
            _ent("switch.main_pc_desktop", "Main PC Desktop"),
            _ent("switch.ai_pc", "AI PC"),
            _ent("fan.bed_fan", "Bedroom Fan", "bedroom", "Bedroom"),
        ]
    }
    res = resolve_query(phrase, None, ents, AREAS)
    assert res["entity_ids"] == [], (phrase, res)

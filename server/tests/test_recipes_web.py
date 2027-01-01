"""Offline tests for the web-sourced recipes tool (JSON-LD parsing, fallbacks, cache)."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from server.config import Settings
from server.tools import recipes


def _page(*blocks: Any, extra_head: str = "") -> str:
    scripts = "".join(
        f'<script type="application/ld+json">{b if isinstance(b, str) else json.dumps(b)}</script>' for b in blocks
    )
    return f"<html><head><title>x</title>{extra_head}{scripts}</head><body><h1>Page</h1></body></html>"


TIKKA_FLAT = {
    "@context": "https://schema.org",
    "@type": "Recipe",
    "name": "Easy Chicken Tikka Masala",
    "recipeYield": ["4", "4 servings"],
    "totalTime": "PT1H15M",
    "recipeIngredient": [
        "1 &frac12; lb boneless chicken thighs",
        "<b>1 cup</b> plain yogurt",
        "2 tbsp garam masala",
        "1 can (14 oz) crushed tomatoes",
    ],
    "recipeInstructions": [
        "Marinate the chicken in yogurt and spices for 30 minutes.",
        "Broil the chicken for 8 minutes per side.",
        "Simmer the tomatoes and cream for 15 minutes, then add the chicken.",
    ],
}

PAD_THAI_GRAPH = {
    "@context": "https://schema.org",
    "@graph": [
        {"@type": "WebSite", "name": "Some Food Blog"},
        {"@type": ["Article", "Thing"], "headline": "Not a recipe"},
        {
            "@type": ["Recipe"],
            "name": "Authentic Pad Thai",
            "recipeYield": "Serves 2-3",
            "prepTime": "PT20M",
            "cookTime": "PT10M",
            "recipeIngredient": ["8 oz rice noodles", "2 tbsp tamarind paste", "1 egg", "bean sprouts"],
            "recipeInstructions": [
                {"@type": "HowToSection", "name": "Sauce", "itemListElement": [
                    {"@type": "HowToStep", "text": "Whisk tamarind, fish sauce and palm sugar."},
                    {"@type": "HowToStep", "text": "Simmer for 3 minutes until syrupy."},
                ]},
                {"@type": "HowToSection", "name": "Stir fry", "itemListElement": [
                    {"@type": "HowToStep", "name": "Soak", "text": "Soak the noodles in warm water for 20 minutes."},
                    {"@type": "HowToStep", "text": "Stir fry noodles with the sauce and egg for 2 minutes."},
                ]},
            ],
        },
    ],
}


def test_flat_recipe_normalized() -> None:
    rec = recipes.extract_recipe_jsonld(_page(TIKKA_FLAT), "https://www.seriouseats.com/tikka")
    assert rec is not None
    assert rec["title"] == "Easy Chicken Tikka Masala"
    assert rec["servings"] == 4
    assert rec["total_time"] == "1 hr 15 min"
    assert rec["source"] == "seriouseats.com"
    assert rec["ingredients"][1] == "1 cup plain yogurt"  # html stripped
    assert "\u00bd" in rec["ingredients"][0]  # entities decoded
    assert len(rec["steps"]) == 3
    assert recipes.parse_durations(rec["steps"][0])[0]["seconds"] == 1800


def test_graph_with_howto_sections() -> None:
    rec = recipes.extract_recipe_jsonld(_page(PAD_THAI_GRAPH), "https://thewoksoflife.com/pad-thai/")
    assert rec is not None
    assert rec["title"] == "Authentic Pad Thai"
    assert rec["servings"] == 2
    assert rec["total_time"] == "30 min"  # prep + cook when totalTime is missing
    assert rec["steps"][0].startswith("Sauce: Whisk tamarind")
    assert rec["steps"][2].startswith("Stir fry: Soak the noodles")  # text preferred over name
    assert len(rec["steps"]) == 4


def test_top_level_list_and_multiple_blocks_with_bad_json() -> None:
    page = _page("{ not json", [{"@type": "BreadcrumbList"}, TIKKA_FLAT])
    rec = recipes.extract_recipe_jsonld(page)
    assert rec is not None and rec["title"] == "Easy Chicken Tikka Masala"


def test_trailing_comma_and_single_string_instructions() -> None:
    node = {
        "@type": "Recipe",
        "name": "Toast",
        "recipeYield": 2,
        "recipeIngredient": ["2 slices bread", "butter"],
        "recipeInstructions": "<p>Toast the bread for 2 minutes.</p><p>Butter it while hot.</p>",
    }
    raw = json.dumps(node)[:-1] + ",}"
    rec = recipes.extract_recipe_jsonld(_page(raw))
    assert rec is not None
    assert rec["steps"] == ["Toast the bread for 2 minutes.", "Butter it while hot."]
    assert rec["servings"] == 2


def test_long_paragraph_is_split_into_readable_steps() -> None:
    sentence = "Stir the sauce gently over medium heat until it thickens slightly."
    node = {
        "@type": "Recipe",
        "name": "Long",
        "recipeIngredient": ["a", "b"],
        "recipeInstructions": [" ".join([sentence] * 12)],
    }
    rec = recipes.normalize_recipe_node(node, "https://x.com/r")
    assert rec is not None
    assert len(rec["steps"]) > 1
    assert all(len(s) <= recipes._STEP_SOFT_CHARS for s in rec["steps"])


def test_step_cap_and_numbering_prefix_removed() -> None:
    node = {
        "@type": "Recipe",
        "name": "Many",
        "recipeIngredient": ["a", "b"],
        "recipeInstructions": [f"{i + 1}. Do thing number {i + 1} carefully." for i in range(60)],
    }
    rec = recipes.normalize_recipe_node(node, "https://x.com/r")
    assert rec is not None
    assert len(rec["steps"]) == recipes._MAX_STEPS
    assert rec["steps"][0] == "Do thing number 1 carefully."


def test_unusable_recipe_rejected() -> None:
    assert recipes.extract_recipe_jsonld(_page({"@type": "Recipe", "name": "Empty"})) is None
    assert recipes.extract_recipe_jsonld("<html>no ld</html>") is None


def test_heuristic_extraction_without_jsonld() -> None:
    page = (
        "<html><head><title>Sheet Pan Gnocchi</title></head><body><h1>Sheet Pan Gnocchi</h1>"
        "<h2>Ingredients</h2><ul><li>1 lb gnocchi</li><li>2 cups cherry tomatoes</li><li>3 tbsp olive oil</li></ul>"
        "<h2>Instructions</h2><ol><li>Heat the oven to 425 degrees and oil a sheet pan.</li>"
        "<li>Roast everything for 20 minutes, tossing once halfway through.</li></ol>"
        "<h2>Notes</h2><p>Leftovers keep for three days in the fridge.</p></body></html>"
    )
    rec = recipes.extract_recipe_heuristic(page, "https://example.com/gnocchi")
    assert rec is not None
    assert rec["title"] == "Sheet Pan Gnocchi"
    assert rec["ingredients"] == ["1 lb gnocchi", "2 cups cherry tomatoes", "3 tbsp olive oil"]
    assert len(rec["steps"]) == 2  # Notes heading stops extraction


def test_query_cleaning() -> None:
    assert recipes._clean_query("give me a recipe for chicken tikka masala") == "chicken tikka masala"
    assert recipes._clean_query("how do I make pad thai?") == "pad thai"
    assert recipes._clean_query("Pad Thai recipe") == "pad thai"


def test_bing_redirect_decoding() -> None:
    import base64

    target = "https://www.seriouseats.com/pad-thai"
    token = "a1" + base64.urlsafe_b64encode(target.encode()).decode().rstrip("=")
    assert recipes._decode_bing_href(f"https://www.bing.com/ck/a?!&amp;p=1&amp;u={token}&amp;ntb=1") == target
    assert recipes._decode_bing_href("https://example.com/x") == "https://example.com/x"


def test_rank_urls_filters_and_prefers_recipe_sites() -> None:
    ranked = recipes._rank_urls(
        [
            "https://www.pinterest.com/pin/1",
            "https://someblog.example/pad-thai",
            "https://www.allrecipes.com/recipe/1/pad-thai/",
            "https://www.allrecipes.com/recipe/2/other/",
            "https://cooking.nytimes.com/recipes/1",
            "https://www.seriouseats.com/pad-thai",
        ]
    )
    assert ranked == [
        "https://www.allrecipes.com/recipe/1/pad-thai/",
        "https://www.seriouseats.com/pad-thai",
        "https://someblog.example/pad-thai",
    ]


# --- pipeline / tool behaviour with the network stubbed out ---


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(recipes, "_cache_dir", lambda: tmp_path / "recipe_cache")
    monkeypatch.setattr(recipes, "_active", None)


def _stub_network(monkeypatch: pytest.MonkeyPatch, pages: dict[str, str]) -> list[str]:
    fetched: list[str] = []

    async def fake_search(_client: Any, _dish: str) -> list[str]:
        return list(pages)

    async def fake_fetch(_client: Any, url: str) -> str | None:
        fetched.append(url)
        return pages.get(url)

    monkeypatch.setattr(recipes, "_search_urls", fake_search)
    monkeypatch.setattr(recipes, "_fetch_html", fake_fetch)
    return fetched


@pytest.mark.asyncio
async def test_fetch_recipe_web_then_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    fetched = _stub_network(
        monkeypatch,
        {
            "https://www.seriouseats.com/tikka": _page(TIKKA_FLAT),
            "https://blog.example/none": "<html>nothing</html>",
        },
    )
    rec, origin = await recipes.fetch_recipe("give me a recipe for chicken tikka masala", Settings())
    assert origin == "web" and rec is not None and rec["source"] == "seriouseats.com"
    n = len(fetched)

    # Second request is served from the disk cache without touching the network.
    rec2, origin2 = await recipes.fetch_recipe("chicken tikka masala", Settings())
    assert origin2 == "cache" and rec2 == rec and len(fetched) == n


@pytest.mark.asyncio
async def test_irrelevant_recipe_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_network(monkeypatch, {"https://www.allrecipes.com/toast": _page({**TIKKA_FLAT, "name": "Banana Bread"})})

    async def no_llm(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(recipes, "_llm_extract", no_llm)
    rec, origin = await recipes.fetch_recipe("pad thai", Settings())
    assert rec is None and origin == "none"


@pytest.mark.asyncio
async def test_stale_cache_used_when_web_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    rec = recipes.extract_recipe_jsonld(_page(TIKKA_FLAT), "https://www.seriouseats.com/tikka")
    recipes._cache_write("chicken tikka masala", rec)
    path = recipes._cache_dir() / "chicken-tikka-masala.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["fetched_at"] = time.time() - 30 * 24 * 3600
    path.write_text(json.dumps(data), encoding="utf-8")
    assert recipes._cache_read("chicken tikka masala") is None  # expired for normal reads
    _stub_network(monkeypatch, {})
    got, origin = await recipes.fetch_recipe("chicken tikka masala", Settings())
    assert origin == "stale-cache" and got == rec


@pytest.mark.asyncio
async def test_run_start_uses_web_source_and_keeps_session(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_network(monkeypatch, {"https://www.seriouseats.com/tikka": _page(TIKKA_FLAT)})
    out = await recipes.run({"action": "start", "query": "chicken tikka masala", "start_timer": False}, Settings())
    card = out["card"]
    assert card["type"] == "recipe"
    assert card["title"] == "Easy Chicken Tikka Masala"
    assert card["source"] == "seriouseats.com" and card["subtitle"] == "via seriouseats.com"
    assert card["step_count"] == 3 and card["step_number"] == 1
    assert "seriouseats.com" in out["summary"]
    assert card["inline_timers"][0]["seconds"] == 1800

    nxt = await recipes.run({"action": "next", "start_timer": False}, Settings())
    assert nxt["card"]["step_number"] == 2 and nxt["card"]["source"] == "seriouseats.com"
    back = await recipes.run({"action": "back"}, Settings())
    assert back["card"]["step_number"] == 1


@pytest.mark.asyncio
async def test_timer_request_with_active_session_is_not_a_new_recipe(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from server.tools import timers

    class FakeManager:
        async def add_timer(self, seconds: int, label: str = "") -> Any:
            return SimpleNamespace(id="t1", seconds=seconds, label=label)

    monkeypatch.setattr(timers, "get_manager", lambda: FakeManager())
    _stub_network(monkeypatch, {"https://www.seriouseats.com/tikka": _page(TIKKA_FLAT)})
    await recipes.run({"action": "start", "query": "chicken tikka masala", "start_timer": False}, Settings())
    out = await recipes.run({"action": "start", "query": "timer for this step"}, Settings())
    assert out["card"]["title"] == "Easy Chicken Tikka Masala"
    assert out["card"]["inline_timers"][0]["started"] is True
    assert "Timer started for 30 minutes" in out["summary"]


@pytest.mark.asyncio
async def test_run_falls_back_to_local_list_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_network(monkeypatch, {})
    out = await recipes.run({"action": "start", "query": "tacos", "start_timer": False}, Settings())
    assert "couldn't reach the web" in out["summary"]
    assert out["card"]["title"] == "Weeknight Tacos"
    assert out["card"]["source"] == ""


@pytest.mark.asyncio
async def test_run_not_found_when_nothing_matches(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_network(monkeypatch, {})

    async def no_llm(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(recipes, "_llm_extract", no_llm)
    out = await recipes.run({"action": "start", "query": "zzyzx stew"}, Settings())
    assert out["card"]["not_found"] is True

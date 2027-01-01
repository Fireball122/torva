"""Multi-step recipe state machine with duration extraction for inline timers.

Recipes are pulled from the web (schema.org Recipe JSON-LD from reputable recipe sites), cached
on disk for a week, and only fall back to the small built-in list when the web is unreachable.
"""

from __future__ import annotations

import asyncio
import base64
import html as html_lib
import json
import logging
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from server.config import Settings, config_data_dir

logger = logging.getLogger(__name__)

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "recipes",
        "description": (
            "Guide the user through a recipe step by step. Recipes are pulled from the web for any dish. "
            "Actions: start (query), next, back, repeat, current, cancel, add (custom title/steps/ingredients), "
            "ingredients (read out the open recipe's ingredients), "
            "timer (start the timer for the current step). Extracts durations from step text "
            "and starts inline timers automatically."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["start", "next", "back", "repeat", "current", "cancel", "add", "timer", "ingredients"],
                    "default": "current",
                },
                "query": {"type": "string", "description": "Recipe name or dish."},
                "title": {"type": "string", "description": "Custom recipe title (for add)."},
                "steps": {"type": "array", "items": {"type": "string"}, "description": "Custom recipe step texts."},
                "ingredients": {"type": "array", "items": {"type": "string"}, "description": "Optional ingredients."},
                "start_timer": {"type": "boolean", "description": "Start inline timer for this step (default true)."},
            },
            "additionalProperties": False,
        },
    },
}

_NUM_WORDS = {
    "a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "twelve": 12,
    "fifteen": 15, "twenty": 20, "thirty": 30, "forty": 40, "forty-five": 45,
    "sixty": 60,
}
_DURATION_RE = re.compile(
    r"\b(\d+(?:\.\d+)?|a|an|one|two|three|four|five|six|seven|eight|nine|ten|twelve|"
    r"fifteen|twenty|thirty|forty-five|forty|sixty)\s*"
    r"(seconds?|secs?|minutes?|mins?|hours?|hrs?)\b",
    re.IGNORECASE,
)
_UNIT_SECONDS = {
    "second": 1, "seconds": 1, "sec": 1, "secs": 1,
    "minute": 60, "minutes": 60, "min": 60, "mins": 60,
    "hour": 3600, "hours": 3600, "hr": 3600, "hrs": 3600,
}

_RECIPES: list[dict[str, Any]] = [
    {
        "key": "garlic butter pasta",
        "title": "Garlic Butter Pasta",
        "servings": 4,
        "ingredients": [
            "12 oz spaghetti",
            "4 tbsp butter",
            "4 garlic cloves, minced",
            "1/2 cup parmesan",
            "1/2 cup pasta water",
            "Salt and pepper",
        ],
        "steps": [
            "Bring a large pot of salted water to a boil.",
            "Cook the spaghetti for 9 minutes until al dente.",
            "Melt the butter in a skillet over medium heat while the pasta cooks.",
            "Add the garlic and sauté for 1 minute until fragrant.",
            "Drain the pasta, reserving 1/2 cup of pasta water.",
            "Toss pasta with garlic butter, parmesan, and a splash of pasta water. Season and serve.",
        ],
    },
    {
        "key": "classic pancakes",
        "title": "Classic Pancakes",
        "servings": 4,
        "ingredients": [
            "1 1/2 cups flour",
            "2 tbsp sugar",
            "2 tsp baking powder",
            "1 1/4 cups milk",
            "1 egg",
            "3 tbsp melted butter",
        ],
        "steps": [
            "Whisk the flour, sugar, baking powder, and a pinch of salt in a large bowl.",
            "In another bowl, whisk the milk, egg, and melted butter.",
            "Pour the wet ingredients into the dry and stir gently until just combined. Rest for 2 minutes.",
            "Heat a griddle over medium heat and lightly grease it.",
            "Pour 1/4 cup of batter per pancake and cook for 2 minutes until bubbles form.",
            "Flip and cook for 1 minute until golden. Serve warm with syrup.",
        ],
    },
    {
        "key": "chicken stir fry",
        "title": "Chicken Stir Fry",
        "servings": 4,
        "ingredients": [
            "1 lb chicken breast, sliced",
            "2 cups mixed vegetables",
            "3 tbsp soy sauce",
            "1 tbsp sesame oil",
            "2 garlic cloves, minced",
            "1 tbsp cornstarch",
        ],
        "steps": [
            "Whisk soy sauce, sesame oil, cornstarch, and 1/4 cup water into a sauce.",
            "Heat a wok over high heat and add oil.",
            "Cook the sliced chicken for 5 minutes until golden.",
            "Add the vegetables and garlic and stir fry for 4 minutes.",
            "Pour in the sauce and simmer for 2 minutes until glossy. Serve over rice.",
        ],
    },
    {
        "key": "sheet pan salmon",
        "title": "Sheet Pan Salmon",
        "servings": 4,
        "ingredients": [
            "4 salmon fillets",
            "1 lb baby potatoes, halved",
            "1 bunch asparagus",
            "2 tbsp olive oil",
            "1 lemon",
            "Salt, pepper, garlic powder",
        ],
        "steps": [
            "Preheat the oven to 400 degrees and line a sheet pan with parchment.",
            "Toss the potatoes with olive oil and seasoning, then roast for 10 minutes.",
            "Add the salmon and asparagus to the pan and drizzle with olive oil and lemon juice.",
            "Roast for 12 minutes until the salmon flakes easily.",
            "Rest for 2 minutes and serve with lemon wedges.",
        ],
    },
    {
        "key": "scrambled eggs",
        "title": "Soft Scrambled Eggs",
        "servings": 2,
        "ingredients": ["4 eggs", "1 tbsp butter", "1 tbsp cream", "Salt and pepper", "Chives"],
        "steps": [
            "Crack the eggs into a bowl, add cream, salt, and pepper, and whisk until smooth.",
            "Melt the butter in a nonstick skillet over medium-low heat.",
            "Pour in the eggs and cook for 3 minutes, stirring slowly with a spatula.",
            "Remove from heat while still glossy and top with chives.",
        ],
    },
    {
        "key": "tacos",
        "title": "Weeknight Tacos",
        "servings": 4,
        "ingredients": [
            "1 lb ground beef",
            "1 packet taco seasoning",
            "8 small tortillas",
            "Shredded lettuce",
            "Shredded cheese",
            "Salsa",
        ],
        "steps": [
            "Brown the ground beef in a skillet over medium-high heat for 8 minutes, breaking it apart.",
            "Drain excess fat, add taco seasoning and 1/2 cup water, and simmer for 3 minutes.",
            "Warm the tortillas in a dry pan for 30 seconds per side.",
            "Fill the tortillas with beef and top with lettuce, cheese, and salsa.",
        ],
    },
    {
        "key": "chocolate chip cookies",
        "title": "Chocolate Chip Cookies",
        "servings": 24,
        "ingredients": [
            "2 1/4 cups flour",
            "1 cup butter, softened",
            "3/4 cup sugar",
            "3/4 cup brown sugar",
            "2 eggs",
            "2 cups chocolate chips",
            "1 tsp baking soda",
        ],
        "steps": [
            "Preheat the oven to 375 degrees.",
            "Cream the butter, sugar, and brown sugar for 3 minutes until fluffy.",
            "Beat in the eggs one at a time, then mix in the flour and baking soda.",
            "Fold in the chocolate chips.",
            "Scoop dough onto baking sheets and bake for 10 minutes until golden.",
            "Cool for 5 minutes before serving.",
        ],
    },
]

_active: dict[str, Any] | None = None
_history: list[dict[str, Any]] = []


def active_session() -> dict[str, Any] | None:
    """The open recipe session, or None (the router uses this to tell "say that again" for a recipe from a plain one)."""
    return _active


def parse_durations(text: str) -> list[dict[str, Any]]:
    """Extract durations mentioned in a recipe step and convert them to seconds."""
    found: list[dict[str, Any]] = []
    for match in _DURATION_RE.finditer(text or ""):
        raw_num, unit = match.group(1).lower(), match.group(2).lower()
        try:
            num = float(raw_num) if raw_num[0].isdigit() else float(_NUM_WORDS.get(raw_num, 0))
        except ValueError:
            continue
        unit_key = unit.rstrip("s") if unit not in {"mins", "secs", "hrs"} else unit
        mult = _UNIT_SECONDS.get(unit_key, _UNIT_SECONDS.get(unit, 0))
        seconds = int(round(num * mult))
        if seconds <= 0:
            continue
        found.append(
            {
                "text": match.group(0).strip(),
                "seconds": seconds,
                "label": _format_secs(seconds),
            }
        )
    return found


def _format_secs(seconds: int) -> str:
    if seconds % 3600 == 0:
        h = seconds // 3600
        return f"{h} hour" + ("s" if h != 1 else "")
    if seconds % 60 == 0:
        m = seconds // 60
        return f"{m} minute" + ("s" if m != 1 else "")
    return f"{seconds} second" + ("s" if seconds != 1 else "")


# ---------------------------------------------------------------------------
# Web recipe source: search -> fetch -> schema.org JSON-LD -> heuristic/LLM -> disk cache
# ---------------------------------------------------------------------------

_WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
# Major recipe sites (Dotdash Meredith, Food Network) return 403 unless the request looks like a navigation.
_WEB_HEADERS = {
    "User-Agent": _WEB_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}
_FETCH_TIMEOUT_S = 6.0  # per request
_JSONLD_STAGE_S = 7.0  # search + parallel page fetches
_WEB_TOTAL_S = 14.0  # hard cap for the whole web path including the optional LLM extraction
_CACHE_TTL_S = 7 * 24 * 3600
_MAX_PAGES = 4
_MAX_STEPS = 40
_STEP_SOFT_CHARS = 240  # long paragraphs are split on sentence boundaries to stay readable on 5 inches
_MAX_INGREDIENTS = 40

_PREFERRED_SITES = (
    "seriouseats.com", "allrecipes.com", "foodnetwork.com", "simplyrecipes.com", "bbcgoodfood.com",
    "bonappetit.com", "epicurious.com", "thekitchn.com", "recipetineats.com", "budgetbytes.com",
    "thewoksoflife.com", "tasteofhome.com", "delish.com", "jamieoliver.com", "cookieandkate.com",
    "minimalistbaker.com", "sallysbakingaddiction.com", "kingarthurbaking.com", "food52.com",
    "indianhealthyrecipes.com", "hot-thai-kitchen.com", "cafedelites.com", "ministryofcurry.com",
    "tastesbetterfromscratch.com", "twokooksinthekitchen.com", "damndelicious.net", "skinnytaste.com",
    "loveandlemons.com", "justonecookbook.com", "foodandwine.com", "eatingwell.com", "bbc.co.uk",
)
_BLOCKED_SITES = (
    "pinterest.", "youtube.", "youtu.be", "facebook.", "instagram.", "tiktok.", "reddit.", "wikipedia.",
    "amazon.", "quora.", "twitter.", "x.com", "nytimes.com", "bing.com", "microsoft.com",
    "duckduckgo.com", "wikihow.", "yelp.",
)
_QUERY_NOISE_RE = re.compile(
    r"\b(?:please|can you|could you|give me|show me|tell me|i (?:want|need|would like)(?: to)?|let'?s|"
    r"how (?:do|can|would|should) (?:i|you|we)|how to|(?:a|an|the|some)\s+(?:recipe|way)(?: for| to| of)?|"
    r"recipes? (?:for|of)|recipes?|make|cook|prepare|bake|start|begin|for me|me|a|an|the)\b",
    re.IGNORECASE,
)
_STOPWORDS = {"and", "with", "or", "of", "in", "on", "style"}
_TIMER_REQUEST_RE = re.compile(r"\b(?:timers?|this step|current step|the step)\b", re.IGNORECASE)


def _clean_query(query: str) -> str:
    """Reduce a spoken request ('give me a recipe for X') to the dish name."""
    q = re.sub(r"[^A-Za-z0-9&' -]+", " ", query or "")
    q = _QUERY_NOISE_RE.sub(" ", q)
    return " ".join(q.split()).lower()[:80].strip()


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60]


def _host(url: str) -> str:
    return (urlparse(url).netloc or "").lower().removeprefix("www.")


def _clean_text(value: Any) -> str:
    """Strip HTML/entities and collapse whitespace."""
    text = str(value or "")
    for _ in range(2):  # twice: some feeds double-escape entities (&amp;#39;)
        text = re.sub(r"</?(?:br|p|li|div|ul|ol|h\d)\b[^>]*>", " ", text, flags=re.IGNORECASE)
        text = re.sub(r"<[^>]+>", "", text)
        text = html_lib.unescape(text)
    return " ".join(text.replace("\u00a0", " ").split())


def _parse_iso_minutes(value: Any) -> int:
    m = re.fullmatch(
        r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:\d+S)?)?", str(value or "").strip(), flags=re.IGNORECASE
    )
    if not m:
        return 0
    days, hours, mins = (int(g or 0) for g in m.groups())
    return days * 1440 + hours * 60 + mins


def _format_minutes(minutes: int) -> str:
    if minutes <= 0:
        return ""
    if minutes < 60:
        return f"{minutes} min"
    h, m = divmod(minutes, 60)
    return f"{h} hr" + (f" {m} min" if m else "")


def _parse_servings(value: Any) -> int:
    if isinstance(value, (list, tuple)):
        for item in value:
            n = _parse_servings(item)
            if n:
                return n
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    m = re.search(r"\d+", str(value or ""))
    return int(m.group(0)) if m else 0


def _split_long_step(text: str) -> list[str]:
    """Split an over-long instruction paragraph into sentence groups of readable length."""
    if len(text) <= _STEP_SOFT_CHARS:
        return [text]
    sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])", text)
    chunks: list[str] = []
    current = ""
    for sentence in sentences:
        if current and len(current) + 1 + len(sentence) > _STEP_SOFT_CHARS:
            chunks.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}".strip()
    if current:
        chunks.append(current)
    return chunks


def _flatten_instructions(raw: Any) -> list[str]:
    """Flatten recipeInstructions (string | HowToStep | HowToSection | nested lists) into step strings."""
    if raw is None:
        return []
    if isinstance(raw, str):
        text = re.sub(r"</?(?:br|p|li)\b[^>]*>", "\n", raw, flags=re.IGNORECASE)
        return [s for s in (_clean_text(line) for line in text.splitlines()) if s]
    if isinstance(raw, list):
        out: list[str] = []
        for item in raw:
            out.extend(_flatten_instructions(item))
        return out
    if isinstance(raw, dict):
        kind = raw.get("@type")
        kinds = kind if isinstance(kind, list) else [kind]
        nested = raw.get("itemListElement")
        if "HowToSection" in kinds or (nested and not raw.get("text")):
            steps = _flatten_instructions(nested)
            name = _clean_text(raw.get("name"))
            if steps and name and len(name) <= 40 and "HowToSection" in kinds:
                steps[0] = f"{name}: {steps[0]}"
            return steps
        text = _clean_text(raw.get("text") or raw.get("name") or raw.get("description"))
        return [text] if text else []
    return []


def _finalize_recipe(
    title: str,
    servings: int,
    ingredients: list[str],
    steps: list[str],
    total_minutes: int,
    url: str,
) -> dict[str, Any] | None:
    """Clean and cap a recipe for the 5-inch voice display; None when it is not usable."""
    ings = [s[:140] for s in (_clean_text(i) for i in ingredients) if s][:_MAX_INGREDIENTS]
    cleaned: list[str] = []
    for step in steps:
        step = re.sub(r"^\s*(?:step\s*)?\d{1,2}\s*[.):-]\s+", "", _clean_text(step), flags=re.IGNORECASE)
        if len(step) >= 3:
            cleaned.extend(_split_long_step(step))
    cleaned = cleaned[:_MAX_STEPS]
    if len(ings) < 2 or len(cleaned) < 2:
        return None
    host = _host(url)
    return {
        "title": _clean_text(title)[:80] or "Recipe",
        "servings": servings or 4,
        "ingredients": ings,
        "steps": cleaned,
        "total_time": _format_minutes(total_minutes),
        "source": host,
        "source_url": url,
    }


def normalize_recipe_node(node: dict[str, Any], url: str = "") -> dict[str, Any] | None:
    """Normalize one schema.org Recipe node."""
    ingredients = node.get("recipeIngredient") or node.get("ingredients") or []
    if isinstance(ingredients, str):
        ingredients = [ingredients]
    minutes = _parse_iso_minutes(node.get("totalTime"))
    if not minutes:
        minutes = _parse_iso_minutes(node.get("prepTime")) + _parse_iso_minutes(node.get("cookTime"))
    return _finalize_recipe(
        str(node.get("name") or node.get("headline") or ""),
        _parse_servings(node.get("recipeYield")),
        [str(i) for i in ingredients if isinstance(i, (str, int, float))],
        _flatten_instructions(node.get("recipeInstructions")),
        minutes,
        url,
    )


def _iter_ld_nodes(obj: Any):
    """Yield every dict reachable through lists, @graph and mainEntity."""
    if isinstance(obj, list):
        for item in obj:
            yield from _iter_ld_nodes(item)
    elif isinstance(obj, dict):
        yield obj
        for key in ("@graph", "mainEntity", "mainEntityOfPage"):
            if key in obj:
                yield from _iter_ld_nodes(obj[key])


def _is_recipe_node(node: dict[str, Any]) -> bool:
    kind = node.get("@type")
    kinds = kind if isinstance(kind, list) else [kind]
    return any(str(k).lower().endswith("recipe") for k in kinds)


_LDJSON_RE = re.compile(
    r"<script[^>]+type\s*=\s*[\"']?application/ld\+json[\"']?[^>]*>(.*?)</script>", re.IGNORECASE | re.DOTALL
)


def extract_recipe_jsonld(page_html: str, url: str = "") -> dict[str, Any] | None:
    """Return the first usable schema.org Recipe found in a page's JSON-LD blocks."""
    for match in _LDJSON_RE.finditer(page_html or ""):
        body = match.group(1).strip()
        body = re.sub(r"^(?:<!--)?\s*(?://)?\s*<!\[CDATA\[|\]\]>\s*(?:-->)?$", "", body).strip()
        data: Any = None
        for candidate in (body, re.sub(r",\s*([}\]])", r"\1", body)):
            try:
                data = json.loads(candidate, strict=False)
                break
            except ValueError:
                continue
        if data is None:
            continue
        for node in _iter_ld_nodes(data):
            if _is_recipe_node(node):
                rec = normalize_recipe_node(node, url)
                if rec:
                    return rec
    return None


# --- pages without usable JSON-LD: text heuristic, then the local LLM ---

_STOP_HEADING_RE = re.compile(
    r"^(notes?|nutrition(?: facts)?|video|reviews?|comments?|equipment|you might also like|related|"
    r"more recipes|tips|storage|faqs?)\b",
    re.IGNORECASE,
)


def _page_lines(page_html: str) -> list[str]:
    body = re.sub(r"<(script|style|nav|footer|header|noscript|svg)\b.*?</\1>", " ", page_html or "", flags=re.I | re.S)
    body = re.sub(r"</?(?:p|li|div|br|h\d|tr|section|ul|ol)\b[^>]*>", "\n", body, flags=re.I)
    body = html_lib.unescape(re.sub(r"<[^>]+>", "", body))
    return [ln for ln in (" ".join(raw.split()) for raw in body.splitlines()) if ln]


def _page_title(page_html: str) -> str:
    m = re.search(r"<h1[^>]*>(.*?)</h1>", page_html or "", flags=re.I | re.S) or re.search(
        r"<title[^>]*>(.*?)</title>", page_html or "", flags=re.I | re.S
    )
    return _clean_text(m.group(1)) if m else ""


def extract_recipe_heuristic(page_html: str, url: str = "") -> dict[str, Any] | None:
    """Pull ingredients/steps from the visible text between 'Ingredients' and 'Instructions' headings."""
    lines = _page_lines(page_html)
    ing_idx = next((i for i, ln in enumerate(lines) if re.fullmatch(r"ingredients:?", ln, re.I)), None)
    if ing_idx is None:
        return None
    step_idx = next(
        (
            i
            for i, ln in enumerate(lines)
            if i > ing_idx and re.fullmatch(r"(?:instructions|directions|method|preparation|steps):?", ln, re.I)
        ),
        None,
    )
    if step_idx is None:
        return None
    ingredients = [ln for ln in lines[ing_idx + 1 : step_idx] if len(ln) < 160][:_MAX_INGREDIENTS]
    steps: list[str] = []
    for ln in lines[step_idx + 1 :]:
        if _STOP_HEADING_RE.match(ln) and len(ln) < 40:
            break
        if len(ln) >= 25:
            steps.append(ln)
        if len(steps) >= _MAX_STEPS:
            break
    return _finalize_recipe(_page_title(page_html), 0, ingredients, steps, 0, url)


async def _llm_extract(
    page_html: str, url: str, settings: Settings, timeout: float
) -> dict[str, Any] | None:
    """Ask the local LLM to extract a recipe from page text (last-resort web fallback)."""
    lines = _page_lines(page_html)
    text = "\n".join(lines)
    start = max(0, text.lower().find("ingredient") - 300)
    text = text[start : start + 7000]
    payload = {
        "model": settings.llm_model,
        "temperature": 0,
        "max_tokens": 1800,
        "chat_template_kwargs": {"enable_thinking": False},
        "messages": [
            {
                "role": "system",
                "content": (
                    "Extract the recipe from the page text. Reply with only JSON: "
                    '{"title": str, "servings": int, "ingredients": [str], "steps": [str]}. '
                    "Steps are short imperative instructions. If there is no recipe reply {}."
                ),
            },
            {"role": "user", "content": text},
        ],
    }
    headers = {"Authorization": f"Bearer {settings.llm_api_key}"} if settings.llm_api_key else {}
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                settings.llm_base_url.rstrip("/") + "/chat/completions", json=payload, headers=headers
            )
        resp.raise_for_status()
        content = str(resp.json()["choices"][0]["message"]["content"] or "")
    except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
        logger.info("recipe LLM extraction failed: %r", exc)
        return None
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.S)
    lo, hi = content.find("{"), content.rfind("}")
    if lo < 0 or hi <= lo:
        return None
    try:
        data = json.loads(content[lo : hi + 1], strict=False)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    return _finalize_recipe(
        str(data.get("title") or _page_title(page_html)),
        _parse_servings(data.get("servings")),
        [str(i) for i in (data.get("ingredients") or [])],
        [str(s) for s in (data.get("steps") or [])],
        0,
        url,
    )


# --- search + fetch ---


def _decode_bing_href(href: str) -> str:
    href = html_lib.unescape(href)
    if "bing.com/ck/a" in href:
        token = parse_qs(urlparse(href).query).get("u", [""])[0]
        if token.startswith("a1"):
            token = token[2:]
            try:
                return base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                return ""
    return href


async def _bing_urls(client: httpx.AsyncClient, query: str) -> list[str]:
    try:
        resp = await client.get(
            "https://www.bing.com/search",
            params={"q": query, "setlang": "en-US"},
            headers={"Accept-Language": "en-US,en;q=0.9"},
        )
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        logger.info("recipe bing search failed: %r", exc)
        return []
    hrefs = re.findall(r"<h2[^>]*>\s*<a[^>]+href=\"([^\"]+)\"", resp.text)
    return [u for u in (_decode_bing_href(h) for h in hrefs) if u.startswith("http")]


async def _ddg_urls(client: httpx.AsyncClient, query: str) -> list[str]:
    try:
        resp = await client.post("https://html.duckduckgo.com/html/", data={"q": query})
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        logger.info("recipe duckduckgo search failed: %r", exc)
        return []
    urls = []
    for href in re.findall(r"class=\"result__a\"[^>]+href=\"([^\"]+)\"", resp.text):
        target = parse_qs(urlparse(html_lib.unescape(href)).query).get("uddg", [""])[0]
        if target:
            urls.append(unquote(target))
    return urls


async def _tavily_urls(client: httpx.AsyncClient, query: str) -> list[str]:
    """Reuse the search tool's Tavily provider when a key is configured."""
    from server.tools import search as search_tool

    key = search_tool._extra_keys().get("TAVILY_API_KEY")
    if not key:
        return []
    result = await search_tool._tavily(client, query, key)
    return [s["url"] for s in (result or {}).get("sources", []) if s.get("url")]


def _rank_urls(urls: list[str]) -> list[str]:
    """Drop junk/paywalled hosts, de-duplicate by site, put reputable recipe sites first."""
    seen: set[str] = set()
    preferred: list[str] = []
    others: list[str] = []
    for url in urls:
        host = _host(url)
        if not host or host in seen or any(b in host for b in _BLOCKED_SITES):
            continue
        seen.add(host)
        if any(host == p or host.endswith("." + p) for p in _PREFERRED_SITES):
            preferred.append(url)
        else:
            others.append(url)
    return preferred + others


async def _search_urls(client: httpx.AsyncClient, dish: str) -> list[str]:
    query = f"{dish} recipe"
    tavily, bing = await asyncio.gather(_tavily_urls(client, query), _bing_urls(client, query))
    urls = tavily + bing
    if not urls:
        urls = await _ddg_urls(client, query)
    return _rank_urls(urls)


async def _fetch_html(client: httpx.AsyncClient, url: str) -> str | None:
    try:
        resp = await client.get(url)
    except httpx.HTTPError as exc:
        logger.info("recipe fetch failed %s: %s", _host(url), exc)
        return None
    if resp.status_code != 200 or "html" not in resp.headers.get("content-type", "html").lower():
        logger.info("recipe fetch %s -> HTTP %s", _host(url), resp.status_code)
        return None
    return resp.text[:2_000_000]


def _relevant(dish: str, rec: dict[str, Any]) -> bool:
    """Reject results that do not share at least half the dish words with the title/URL."""
    tokens = {t.rstrip("s") for t in re.findall(r"[a-z0-9]+", dish.lower()) if t not in _STOPWORDS and len(t) > 1}
    if not tokens:
        return True
    haystack = {t.rstrip("s") for t in re.findall(r"[a-z0-9]+", f"{rec['title']} {rec.get('source_url', '')}".lower())}
    return len(tokens & haystack) * 2 >= len(tokens)


async def _jsonld_stage(
    client: httpx.AsyncClient, dish: str, leftovers: list[tuple[str, str]]
) -> dict[str, Any] | None:
    """Fetch the top pages concurrently and return the first one with a usable Recipe JSON-LD."""
    urls = (await _search_urls(client, dish))[:_MAX_PAGES]
    if not urls:
        return None
    tasks = {asyncio.create_task(_fetch_html(client, u)): u for u in urls}
    pending = set(tasks)
    try:
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                page = task.result()
                if not page:
                    continue
                url = tasks[task]
                rec = extract_recipe_jsonld(page, url)
                if rec and _relevant(dish, rec):
                    return rec
                if rec is None:
                    leftovers.append((url, page))
    finally:
        for task in pending:
            task.cancel()
    return None


async def _web_pipeline(dish: str, settings: Settings) -> dict[str, Any] | None:
    deadline = time.monotonic() + _WEB_TOTAL_S
    leftovers: list[tuple[str, str]] = []
    async with httpx.AsyncClient(
        headers=_WEB_HEADERS,
        timeout=httpx.Timeout(_FETCH_TIMEOUT_S, connect=4.0),
        follow_redirects=True,
    ) as client:
        try:
            rec = await asyncio.wait_for(_jsonld_stage(client, dish, leftovers), _JSONLD_STAGE_S)
        except asyncio.TimeoutError:
            logger.info("recipe web stage timed out for %r", dish)
            rec = None
    if rec:
        return rec
    for url, page in leftovers:
        rec = extract_recipe_heuristic(page, url)
        if rec and _relevant(dish, rec):
            return rec
    for url, page in leftovers[:1]:
        remaining = deadline - time.monotonic()
        if remaining < 3.0:
            break
        rec = await _llm_extract(page, url, settings, timeout=min(remaining, 14.0))
        if rec and _relevant(dish, rec):
            return rec
    return None


# --- disk cache ---


def _cache_dir() -> Path:
    return config_data_dir() / "recipe_cache"


def _cache_read(dish: str, allow_stale: bool = False) -> dict[str, Any] | None:
    path = _cache_dir() / f"{_slug(dish)}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning("recipe cache unreadable %s: %s", path, exc)
        return None
    fresh = time.time() - float(data.get("fetched_at", 0)) < _CACHE_TTL_S
    rec = data.get("recipe")
    if not isinstance(rec, dict) or not rec.get("steps") or not (fresh or allow_stale):
        return None
    return rec


def _cache_write(dish: str, rec: dict[str, Any]) -> None:
    path = _cache_dir() / f"{_slug(dish)}.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"fetched_at": time.time(), "query": dish, "recipe": rec}), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        logger.warning("recipe cache write failed %s: %s", path, exc)


async def fetch_recipe(query: str, settings: Settings) -> tuple[dict[str, Any] | None, str]:
    """Resolve a dish to a recipe. Returns (recipe, origin) with origin in web/cache/stale-cache/none."""
    dish = _clean_query(query)
    if not dish:
        return None, "none"
    cached = _cache_read(dish)
    if cached:
        return cached, "cache"
    try:
        rec = await asyncio.wait_for(_web_pipeline(dish, settings), _WEB_TOTAL_S + 1.0)
    except asyncio.TimeoutError:
        logger.info("recipe web pipeline timed out for %r", dish)
        rec = None
    if rec:
        _cache_write(dish, rec)
        return rec, "web"
    stale = _cache_read(dish, allow_stale=True)
    if stale:
        return stale, "stale-cache"
    return None, "none"


def _find_recipe(query: str) -> dict[str, Any] | None:
    q = re.sub(r"[^a-z0-9 ]+", " ", (query or "").lower())
    q = re.sub(r"\s+", " ", q).strip()
    if not q:
        return None
    # Drop filler words
    for filler in ("recipe for", "recipe", "how to make", "how do i make", "how to cook", "cook", "make", "start", "begin"):
        q = q.replace(filler, " ")
    q = re.sub(r"\s+", " ", q).strip()
    if not q:
        return None
    for rec in _RECIPES:
        if q == rec["key"] or q in rec["key"] or rec["key"] in q:
            return rec
    # Token overlap scoring
    q_tokens = set(q.split())
    best: tuple[int, dict[str, Any] | None] = (0, None)
    for rec in _RECIPES:
        r_tokens = set(rec["key"].split()) | set(rec["title"].lower().split())
        score = len(q_tokens & r_tokens)
        if score > best[0]:
            best = (score, rec)
    if best[0] >= 1:
        return best[1]
    return None


async def _activate_step(session: dict[str, Any], start_timer: bool) -> dict[str, Any]:
    idx = int(session["index"])
    steps = session["steps"]
    text = steps[idx]
    durations = parse_durations(text)
    inline: list[dict[str, Any]] = []
    if durations:
        from server.tools.timers import get_manager

        mgr = get_manager()
        for i, dur in enumerate(durations[:1]):  # one inline timer per step keeps speech simple
            prefix = session["title"]
            label = f"{prefix} step {idx + 1}" if len(prefix) < 22 else f"{prefix[:20]} step {idx + 1}"
            if start_timer:
                entry = await mgr.add_timer(dur["seconds"], label=label)
                inline.append(
                    {
                        "id": entry.id,
                        "label": label,
                        "seconds": dur["seconds"],
                        "text": dur["label"],
                        "started": True,
                    }
                )
            else:
                inline.append(
                    {
                        "id": None,
                        "label": label,
                        "seconds": dur["seconds"],
                        "text": dur["label"],
                        "started": False,
                    }
                )
    return {"step_timers": inline, "durations": [d["seconds"] for d in durations]}


def _card(session: dict[str, Any], step_timers: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    idx = int(session["index"])
    steps = session["steps"]
    return {
        "type": "recipe",
        "title": session["title"],
        "servings": session.get("servings", 2),
        "ingredients": session.get("ingredients", []),
        "steps": steps,
        "step_index": idx,
        "step_count": len(steps),
        "step_number": idx + 1,
        "step_text": steps[idx],
        "next_step": steps[idx + 1] if idx + 1 < len(steps) else None,
        "progress": round((idx + 1) / max(1, len(steps)), 3),
        "inline_timers": step_timers if step_timers is not None else parse_durations(steps[idx]),
        "complete": False,
        "updated": time.time(),
        "source": session.get("source", ""),
        "source_url": session.get("source_url", ""),
        "subtitle": f"via {session['source']}" if session.get("source") else "",
        "total_time": session.get("total_time", ""),
    }


def _normalize_steps(raw: Any) -> list[str]:
    if isinstance(raw, str):
        return [s.strip() for s in re.split(r"\n+", raw) if s.strip()]
    if isinstance(raw, list):
        out: list[str] = []
        for item in raw:
            if isinstance(item, dict):
                txt = str(item.get("text") or item.get("instruction") or "").strip()
            else:
                txt = str(item).strip()
            if txt:
                out.append(txt)
        return out
    return []


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Execute a recipe state-machine action."""
    global _active, _history
    action = str(args.get("action") or "current").strip().lower()
    start_timer = bool(args.get("start_timer", True))
    # "start a timer for this step" can be routed as a recipe start; with a session open it means "timer".
    if (
        action in {"start", "search"}
        and _active is not None
        and not args.get("steps")
        and _TIMER_REQUEST_RE.search(str(args.get("query") or ""))
    ):
        action = "timer"

    if action == "add":
        steps = _normalize_steps(args.get("steps"))
        title = str(args.get("title") or args.get("query") or "Custom Recipe").strip()
        if not steps:
            return {"summary": "I need at least one step to start that recipe.", "card": {"type": "recipe", "title": title, "steps": [], "step_index": 0, "step_count": 0, "step_text": "", "inline_timers": [], "ingredients": []}}
        session = {
            "title": title,
            "servings": int(args.get("servings") or 2),
            "ingredients": [str(x) for x in (args.get("ingredients") or [])],
            "steps": steps,
            "index": 0,
            "started_at": time.time(),
        }
        _active = session
        _history.append(_card(session))
        timers = await _activate_step(session, start_timer)
        card = _card(session, timers["step_timers"])
        return {
            "summary": f"Starting {title}. Step 1 of {len(steps)}: {steps[0]}",
            "card": card,
            "telemetry": {"title": "Recipe", "subtitle": title, "status": "ok", "metrics": [{"label": "Step", "value": f"1 / {len(steps)}"}]},
        }

    if action in {"start", "search"}:
        query = str(args.get("query") or args.get("title") or "").strip()
        custom_steps = _normalize_steps(args.get("steps"))
        rec: dict[str, Any] | None = None
        offline_note = ""
        if custom_steps:
            rec = {
                "title": str(args.get("title") or query or "Custom Recipe"),
                "servings": int(args.get("servings") or 2),
                "ingredients": [str(x) for x in (args.get("ingredients") or [])],
                "steps": custom_steps,
            }
        else:
            if not query:
                return {
                    "summary": "What would you like to make?",
                    "card": {"type": "recipe", "title": "Recipe", "steps": [], "step_index": 0, "step_count": 0, "step_text": "", "inline_timers": [], "ingredients": [], "not_found": True},
                }
            rec, origin = await fetch_recipe(query, settings)
            if rec is None:
                rec = _find_recipe(query)
                if rec is not None:
                    offline_note = f"I couldn't reach the web, so here's my own version of {rec['title']}."
        if rec is None:
            return {
                "summary": f"I couldn't find a recipe for {query or 'that'} online and I don't have one saved.",
                "card": {"type": "recipe", "title": query or "Recipe", "steps": [], "step_index": 0, "step_count": 0, "step_text": "", "inline_timers": [], "ingredients": [], "not_found": True},
            }
        session = {
            "title": rec["title"],
            "servings": int(rec.get("servings", 2)),
            "ingredients": list(rec.get("ingredients", [])),
            "steps": list(rec["steps"]),
            "index": 0,
            "started_at": time.time(),
            "source": str(rec.get("source") or ""),
            "source_url": str(rec.get("source_url") or ""),
            "total_time": str(rec.get("total_time") or ""),
        }
        _active = session
        timers = await _activate_step(session, start_timer)
        card = _card(session, timers["step_timers"])
        _history.append(card)
        if offline_note:
            intro = f"{offline_note} {len(session['steps'])} steps."
        elif session["source"]:
            intro = f"Here's {session['title']} from {session['source']}. {len(session['steps'])} steps."
        else:
            intro = f"Starting {session['title']}."
        return {
            "summary": f"{intro} Step 1: {session['steps'][0]}",
            "card": card,
            "telemetry": {"title": "Recipe", "subtitle": session["title"], "status": "ok", "metrics": [{"label": "Step", "value": f"1 / {len(session['steps'])}"}]},
        }

    if action == "cancel":
        if _active is None:
            return {"summary": "There is no active recipe.", "card": {"type": "recipe", "title": "", "steps": [], "step_index": 0, "step_count": 0, "step_text": "", "inline_timers": [], "ingredients": []}}
        title = _active["title"]
        _active = None
        return {
            "summary": f"Stopped the {title} recipe.",
            "card": {"type": "recipe", "title": title, "steps": [], "step_index": 0, "step_count": 0, "step_text": "", "inline_timers": [], "ingredients": [], "cancelled": True},
        }

    if _active is None:
        if action == "current":
            return {
                "summary": "No recipe is active. Ask me to start one.",
                "card": {"type": "recipe", "title": "", "steps": [], "step_index": 0, "step_count": 0, "step_text": "", "inline_timers": [], "ingredients": []},
            }
        return {"summary": "No recipe is active. Tell me which recipe to start.", "card": {"type": "recipe", "title": "", "steps": [], "step_index": 0, "step_count": 0, "step_text": "", "inline_timers": [], "ingredients": []}}

    session = _active
    steps = session["steps"]
    if action == "ingredients":
        ingredients = [str(x) for x in session.get("ingredients") or [] if str(x).strip()]
        card = _card(session)
        if not ingredients:
            return {"summary": f"I don't have an ingredient list for {session['title']}.", "card": card}
        spoken = "; ".join(ingredients[:12])
        more = f", and {len(ingredients) - 12} more on the screen" if len(ingredients) > 12 else ""
        return {"summary": f"For {session['title']} you need: {spoken}{more}.", "card": card}
    if action == "next":
        if session["index"] + 1 >= len(steps):
            _active = None
            done_title = session["title"]
            return {
                "summary": f"That's the last step. {done_title} is ready. Enjoy!",
                "card": {"type": "recipe", "title": done_title, "steps": steps, "step_index": len(steps) - 1, "step_count": len(steps), "step_number": len(steps), "step_text": steps[-1], "next_step": None, "progress": 1.0, "inline_timers": [], "complete": True, "ingredients": session.get("ingredients", [])},
            }
        session["index"] += 1
        timers = await _activate_step(session, start_timer)
        card = _card(session, timers["step_timers"])
        _history.append(card)
        return {
            "summary": f"Step {session['index'] + 1} of {len(steps)}: {steps[session['index']]}",
            "card": card,
            "telemetry": {"title": "Recipe", "subtitle": session["title"], "status": "ok", "metrics": [{"label": "Step", "value": f"{session['index'] + 1} / {len(steps)}"}]},
        }
    if action == "timer":
        timers = await _activate_step(session, True)
        step_no = session["index"] + 1
        card = _card(session, timers["step_timers"])
        if not timers["step_timers"]:
            return {"summary": f"Step {step_no} doesn't mention a time, so there's nothing to time.", "card": card}
        return {
            "summary": f"Timer started for {timers['step_timers'][0]['text']} on step {step_no}.",
            "card": card,
        }
    if action == "back":
        session["index"] = max(0, session["index"] - 1)
        timers = await _activate_step(session, start_timer=False)
        card = _card(session, timers["step_timers"])
        return {
            "summary": f"Back to step {session['index'] + 1} of {len(steps)}: {steps[session['index']]}",
            "card": card,
        }
    if action == "repeat":
        timers = await _activate_step(session, False)
        card = _card(session, timers["step_timers"])
        return {
            "summary": f"Step {session['index'] + 1} of {len(steps)}: {steps[session['index']]}",
            "card": card,
        }
    # current
    timers = await _activate_step(session, False)
    card = _card(session, timers["step_timers"])
    return {
        "summary": f"Step {session['index'] + 1} of {len(steps)}: {steps[session['index']]}",
        "card": card,
    }

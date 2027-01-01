"""Home Assistant weather, registry-aware area control, and push alert bridge."""

from __future__ import annotations

import asyncio
import base64
import difflib
import fnmatch
import json
import logging
import time
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

import httpx

from server.config import Settings, load_runtime_config

logger = logging.getLogger("torva.home_assistant")

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "home_assistant",
        "description": (
            "Query Home Assistant weather, sensor states, call a service directly, or perform "
            "batch area actions. For natural room requests like 'turn off bedroom lights' or "
            "'set living room thermostat to 69', use action=area_action with area, domain, and "
            "operation (turn_on, turn_off, toggle, set_brightness, set_temperature, activate_scene). "
            "Also supports get_weather, get_state, call_service, list_areas, and list_entities "
            "('which lights do you have', 'what devices are in the kitchen'). For 'all the lights' or "
            "'every light in the kitchen' set area and domain (area 'all' for the whole home)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "get_weather",
                        "get_state",
                        "call_service",
                        "area_action",
                        "list_areas",
                        "list_entities",
                    ],
                    "description": "Operation to perform against Home Assistant.",
                },
                "entity_id": {
                    "type": "string",
                    "description": "Entity ID for get_state, call_service, or area_action, such as light.bedroom.",
                },
                "domain": {
                    "type": "string",
                    "description": "Service domain, e.g. light, switch, climate, lock, cover, scene.",
                },
                "service": {
                    "type": "string",
                    "description": "Service name for call_service, e.g. turn_on, turn_off, toggle.",
                },
                "service_data": {
                    "type": "object",
                    "description": "Optional extra JSON payload for call_service.",
                },
                "area": {
                    "type": "string",
                    "description": "Area name or area_id for area_action, e.g. bedroom, living_room.",
                },
                "operation": {
                    "type": "string",
                    "enum": [
                        "turn_on",
                        "turn_off",
                        "toggle",
                        "set_brightness",
                        "set_temperature",
                        "activate_scene",
                    ],
                    "description": "Batch operation for area_action.",
                },
                "value": {
                    "type": "number",
                    "description": "Brightness percent (0-100) or temperature setpoint for area_action.",
                },
                "query": {
                    "type": "string",
                    "description": "Free-text device phrase for area_action or list_entities when no area applies, e.g. 'desk lamp'.",
                },
                "all": {
                    "type": "boolean",
                    "description": "True when the user said all/every, so the whole matching set is acted on without asking.",
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
}

_CONTROLLABLE_DOMAINS = (
    "light",
    "switch",
    "climate",
    "lock",
    "cover",
    "fan",
    "media_player",
    "scene",
    "script",
    "camera",
)

_REGISTRY: dict[str, Any] = {
    "updated_at": 0.0,
    "areas": [],
    "devices": [],
    "entities": {},
    "area_entities": {},
    "scenes": [],
    "scripts": [],
    "error": None,
}
_SYNC_LOCK = asyncio.Lock()
_ALERT_STATUS: dict[str, Any] = {"connected": False, "error": None, "alerts_sent": 0, "updated_at": 0.0}


def _headers(token: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _ws_url(ha_url: str) -> str:
    parts = urlsplit(ha_url)
    scheme = "wss" if parts.scheme == "https" else "ws"
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 8123)
    return f"{scheme}://{host}:{port}/api/websocket"


def _normalize(text: Any) -> str:
    return " ".join(str(text or "").lower().replace("-", " ").replace("_", " ").split())


def _slug(text: Any) -> str:
    return "_".join(_normalize(text).split())


async def _fetch_states(settings: Settings) -> list[dict[str, Any]]:
    base = settings.ha_url.rstrip("/")
    async with httpx.AsyncClient(timeout=4.0) as client:
        resp = await client.get(f"{base}/states", headers=_headers(settings.ha_token))
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else []


async def _ws_registry(settings: Settings) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Fetch area/device/entity registries over Home Assistant's WebSocket API."""
    import websockets

    url = _ws_url(settings.ha_url)
    async with websockets.connect(url, open_timeout=4, close_timeout=1) as ws:
        first = json.loads(await asyncio.wait_for(ws.recv(), timeout=4.0))
        if first.get("type") == "auth_required":
            await ws.send(json.dumps({"type": "auth", "access_token": settings.ha_token}))
            auth = json.loads(await asyncio.wait_for(ws.recv(), timeout=4.0))
            if auth.get("type") != "auth_ok":
                raise RuntimeError(f"Home Assistant auth failed: {auth.get('message') or auth.get('type')}")

        async def command(cid: int, cmd_type: str) -> list[dict[str, Any]]:
            await ws.send(json.dumps({"id": cid, "type": cmd_type}))
            while True:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
                if msg.get("id") != cid:
                    continue
                if not msg.get("success"):
                    raise RuntimeError(str(msg.get("error")))
                result = msg.get("result")
                return result if isinstance(result, list) else []

        areas = await command(1, "config/area_registry/list")
        devices = await command(2, "config/device_registry/list")
        entities = await command(3, "config/entity_registry/list")
        return areas, devices, entities


async def sync_registry(settings: Settings, force: bool = False) -> dict[str, Any]:
    """Sync HA areas, devices, entities, scenes, and scripts every 60 seconds."""
    if not settings.ha_token:
        return _REGISTRY
    ttl = float(load_runtime_config().get("home_assistant", {}).get("registry_ttl_seconds", 60) or 60)
    now = time.time()
    if not force and _REGISTRY["areas"] and now - float(_REGISTRY.get("updated_at") or 0.0) < ttl:
        return _REGISTRY
    async with _SYNC_LOCK:
        now = time.time()
        if not force and _REGISTRY["areas"] and now - float(_REGISTRY.get("updated_at") or 0.0) < ttl:
            return _REGISTRY
        states: list[dict[str, Any]] = []
        areas: list[dict[str, Any]] = []
        devices: list[dict[str, Any]] = []
        registry_entities: list[dict[str, Any]] = []
        error: str | None = None
        try:
            states = await _fetch_states(settings)
        except Exception as exc:
            error = f"states: {exc}"
        try:
            areas, devices, registry_entities = await _ws_registry(settings)
        except Exception as exc:
            error = f"{error + '; ' if error else ''}registry: {exc}"
            logger.warning("Home Assistant registry sync failed: %r", exc)

        state_by_id = {
            str(item.get("entity_id")): item
            for item in states
            if isinstance(item, dict) and item.get("entity_id")
        }
        area_by_id = {str(a.get("area_id")): a for a in areas if a.get("area_id")}
        device_by_id = {str(d.get("id")): d for d in devices if d.get("id")}
        entities: dict[str, dict[str, Any]] = {}

        for ent in registry_entities:
            eid = str(ent.get("entity_id") or "")
            if not eid:
                continue
            st = state_by_id.get(eid) or {}
            attrs = st.get("attributes") or {}
            dev = device_by_id.get(str(ent.get("device_id") or "")) or {}
            area_id = ent.get("area_id") or dev.get("area_id") or None
            area = area_by_id.get(str(area_id)) if area_id else None
            friendly = (
                ent.get("name")
                or attrs.get("friendly_name")
                or ent.get("original_name")
                or eid
            )
            entities[eid] = {
                "entity_id": eid,
                "domain": eid.split(".", 1)[0],
                "name": str(friendly),
                "state": str(st.get("state") if st else "unknown"),
                "unit": str(attrs.get("unit_of_measurement") or ""),
                "area_id": area_id,
                "area_name": str(area.get("name") or "") if area else "",
                "device_id": ent.get("device_id"),
                "platform": ent.get("platform"),
                "disabled": bool(ent.get("disabled_by")),
                "aliases": [str(a) for a in (ent.get("aliases") or []) if str(a).strip()],
            }

        # Include any state entities not present in the entity registry.
        for eid, st in state_by_id.items():
            if eid in entities:
                continue
            attrs = st.get("attributes") or {}
            entities[eid] = {
                "entity_id": eid,
                "domain": eid.split(".", 1)[0],
                "name": str(attrs.get("friendly_name") or eid),
                "state": str(st.get("state") or "unknown"),
                "unit": str(attrs.get("unit_of_measurement") or ""),
                "area_id": None,
                "area_name": "",
                "device_id": None,
                "platform": None,
                "disabled": False,
            }

        area_entities: dict[str, list[str]] = {aid: [] for aid in area_by_id}
        for eid, info in entities.items():
            aid = info.get("area_id")
            if aid and aid in area_entities:
                area_entities[aid].append(eid)

        scenes = [
            {"entity_id": e["entity_id"], "name": e["name"], "area_id": e.get("area_id"), "area_name": e.get("area_name", "")}
            for e in entities.values()
            if e["domain"] == "scene"
        ]
        scripts = [
            {"entity_id": e["entity_id"], "name": e["name"], "area_id": e.get("area_id"), "area_name": e.get("area_name", "")}
            for e in entities.values()
            if e["domain"] == "script"
        ]

        if states or areas or registry_entities:
            _REGISTRY.update(
                {
                    "updated_at": now,
                    "areas": [a for a in areas if isinstance(a, dict)],
                    "devices": devices,
                    "entities": entities,
                    "area_entities": area_entities,
                    "scenes": sorted(scenes, key=lambda x: x["name"]),
                    "scripts": sorted(scripts, key=lambda x: x["name"]),
                    "error": error,
                }
            )
        else:
            _REGISTRY["error"] = error or "Home Assistant unavailable"
        return _REGISTRY


async def ensure_registry(settings: Settings) -> dict[str, Any]:
    """Return the registry, syncing if stale or empty."""
    if not settings.ha_token:
        return _REGISTRY
    ttl = float(load_runtime_config().get("home_assistant", {}).get("registry_ttl_seconds", 60) or 60)
    if _REGISTRY["areas"] and time.time() - float(_REGISTRY.get("updated_at") or 0.0) < ttl:
        return _REGISTRY
    try:
        await asyncio.wait_for(sync_registry(settings), timeout=5.0)
    except Exception as exc:
        logger.debug("Home Assistant registry ensure failed: %s", exc)
    return _REGISTRY


def compact_prompt(max_chars: int = 4500) -> str:
    """Build a compact Area -> Entities map for injection into the Qwen system prompt."""
    reg = _REGISTRY
    areas = reg.get("areas") or []
    if not areas:
        return ""
    # No live on/off states here: they go stale between syncs and every change would throw away the model's prompt cache.
    lines = [
        "Home Assistant areas and entities (use home_assistant area_action for room batches, get_state to check "
        "whether something is on):"
    ]
    for area in areas:
        aid = str(area.get("area_id") or "")
        name = str(area.get("name") or aid)
        eids = (reg.get("area_entities") or {}).get(aid) or []
        ents = reg.get("entities") or {}
        parts: list[str] = []
        for eid in eids:
            info = ents.get(eid) or {}
            if info.get("disabled") or not is_exposed(eid, info):
                continue
            domain = info.get("domain") or eid.split(".", 1)[0]
            if domain not in _CONTROLLABLE_DOMAINS:
                continue
            label = info.get("name") or eid
            parts.append(f"{eid} ({label})")
            if len(parts) >= 12:
                break
        if parts:
            lines.append(f"- {name} [{aid}]: " + ", ".join(parts))
    scenes = [s for s in (reg.get("scenes") or []) if is_exposed(s["entity_id"], s)]
    if scenes:
        lines.append("Scenes: " + ", ".join(f"{s['entity_id']} ({s['name']})" for s in scenes[:12]))
    scripts = [s for s in (reg.get("scripts") or []) if is_exposed(s["entity_id"], s)]
    if scripts:
        lines.append("Scripts: " + ", ".join(f"{s['entity_id']} ({s['name']})" for s in scripts[:10]))
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[: max_chars - 20].rsplit("\n", 1)[0] + "\n- (registry truncated)"
    return text


_STOP_WORDS = frozenset({
    "the", "a", "an", "my", "our", "please", "turn", "set", "of", "in", "on", "off", "to", "up", "down",
    "from", "for", "and", "is", "are", "was", "what", "whats", "status", "state", "check",
})
_SCOPE_WORDS = frozenset({"all", "every", "everything", "everywhere", "whole", "entire", "house", "home"})
_FLOOR_WORDS = frozenset({"downstairs", "upstairs", "downstair", "upstair"})
_DOMAIN_WORDS = {
    "light": "light", "lamp": "light", "bulb": "light", "lighting": "light",
    "fan": "fan",
    "blind": "cover", "shade": "cover", "curtain": "cover", "shutter": "cover", "cover": "cover",
    "switch": "switch", "plug": "switch", "outlet": "switch",
    "scene": "scene", "script": "script",
    "thermostat": "climate", "climate": "climate",
    "tv": "media_player", "speaker": "media_player",
    "lock": "lock",
}
# Domains acted on, in preference order, when the request names no device type.
_DEFAULT_GROUP_DOMAINS = ("light", "switch", "fan")


def _singular(token: str) -> str:
    if len(token) > 4 and token.endswith("ies"):
        return token[:-3] + "y"
    if len(token) > 5 and token.endswith(("ches", "shes", "xes")):
        return token[:-2]
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def _tokens(text: Any) -> list[str]:
    return [_singular(t) for t in _normalize(text).split() if t not in _STOP_WORDS]


def _token_matches(want: str, have: set[str]) -> bool:
    if want in have:
        return True
    return any(
        len(want) > 3 and len(h) > 3 and (difflib.SequenceMatcher(None, want, h).ratio() >= 0.84)
        for h in have
    )


def _domain_label(domain: str, plural: bool = True) -> str:
    label = {"media_player": "media player"}.get(domain, domain)
    return label + ("s" if plural else "")


def _usable(info: dict[str, Any]) -> bool:
    return not info.get("disabled")


_SPOKEN_CAP = 8
_OPTION_CAP = 6
# Domains considered when the user asks 'what devices do you have' without naming a type.
_LIST_DOMAINS = ("light", "switch", "fan", "cover", "climate", "lock", "media_player")


def _expose_cfg() -> dict[str, Any]:
    cfg = (load_runtime_config().get("home_assistant") or {}).get("expose")
    return cfg if isinstance(cfg, dict) else {}


def _str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [str(v).strip() for v in value if str(v).strip()]


def exposure_active(expose: dict[str, Any] | None = None) -> bool:
    """True when any of expose.domains/areas/entities/deny is configured."""
    cfg = _expose_cfg() if expose is None else expose
    return any(_str_list(cfg.get(k)) for k in ("domains", "areas", "entities", "deny"))


def is_exposed(entity_id: str, info: dict[str, Any] | None = None, expose: dict[str, Any] | None = None) -> bool:
    """Whether the assistant may see and control an entity.

    ``expose.deny`` (entity IDs or globs) always wins. When ``domains``, ``areas`` or ``entities`` are
    configured they form an allow-list (an entity passes if it matches any of them). With nothing
    configured every entity is exposed, so existing setups are unchanged.
    """
    cfg = _expose_cfg() if expose is None else expose
    eid = str(entity_id or "").strip().lower()
    if any(fnmatch.fnmatchcase(eid, p.lower()) for p in _str_list(cfg.get("deny"))):
        return False
    domains = {d.lower() for d in _str_list(cfg.get("domains"))}
    areas = {_slug(a) for a in _str_list(cfg.get("areas"))}
    allowed = [p.lower() for p in _str_list(cfg.get("entities"))]
    if not (domains or areas or allowed):
        return True
    if eid.split(".", 1)[0] in domains:
        return True
    if any(fnmatch.fnmatchcase(eid, p) for p in allowed):
        return True
    if areas:
        meta = info if info is not None else (_REGISTRY.get("entities") or {}).get(entity_id) or {}
        have = {_slug(meta.get("area_id")), _slug(meta.get("area_name"))} - {""}
        return bool(have & areas)
    return False


def filter_exposed(entities: dict[str, dict[str, Any]], expose: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    cfg = _expose_cfg() if expose is None else expose
    if not exposure_active(cfg):
        return entities
    return {eid: info for eid, info in entities.items() if is_exposed(eid, info, cfg)}


def _or_join(items: list[str], word: str = "or") -> str:
    if len(items) <= 1:
        return "".join(items)
    return f"{', '.join(items[:-1])} {word} {items[-1]}"


def _spoken_list(names: list[str], domain: str | None = None, cap: int = _SPOKEN_CAP) -> str:
    """Speakable list capped at ``cap`` names plus 'and N more'.

    When every name ends with the domain word ('Kitchen Light', 'Hallway Light') the word is dropped
    and appended once: 'kitchen, hallway and living room lights'.
    """
    names = list(dict.fromkeys(n.strip() for n in names if n and n.strip()))
    shown, more = names[:cap], max(0, len(names) - cap)
    suffix = ""
    if domain and len(names) > 1:
        word = _domain_label(domain, False)
        tail = f" {word}"
        if all(n.lower().endswith(tail) and len(n) > len(tail) for n in names):
            shown = [n[: -len(tail)].strip().lower() for n in shown]
            suffix = " " + _domain_label(domain)
    if more:
        return f"{', '.join(shown)} and {more} more{suffix}"
    return f"{_or_join(shown, 'and')}{suffix}"


def _by_availability(infos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        infos,
        key=lambda i: (str(i.get("state")) in {"unavailable", "unknown"}, _normalize(i.get("name")), str(i.get("entity_id"))),
    )


def _match_areas(rest: list[str], areas: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], set[str]]:
    """Areas whose every name token appears in the phrase (or the squashed phrase), plus the tokens used."""
    squashed = "".join(rest)
    matched: list[dict[str, Any]] = []
    used: set[str] = set()
    for area in areas:
        atoks = _tokens(area.get("name")) or _tokens(area.get("area_id"))
        if not atoks:
            continue
        ok = all(_token_matches(a, set(rest)) for a in atoks) or "".join(atoks) in squashed
        if ok:
            matched.append(area)
            used.update(atoks)
            used.update(r for r in rest if any(_token_matches(a, {r}) for a in atoks))
    return matched, used


def resolve_query(
    query: str,
    domain: str | None,
    entities: dict[str, dict[str, Any]],
    areas: list[dict[str, Any]],
    expose: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve a natural phrase ('bedroom lights', 'the fan', 'everything downstairs') to entity IDs.

    Pure function over registry data (plus the optional ``expose`` allow/deny config, read from
    config.yaml when not given). Returns ``entity_ids`` (possibly empty), the matched ``area``
    name, the ``domain`` acted on, and for failures a specific ``reason`` plus ``suggestions``.
    ``scope == "ambiguous"`` results carry the spoken ``question`` and friendly-name ``options``;
    failures also carry ``spoken``, an honest 'I don't see X. I have: ...' sentence.
    """
    entities = filter_exposed(entities, expose)
    raw_tokens = _normalize(query).split()
    plural_hint = any(t not in _STOP_WORDS and t.endswith("s") and not t.endswith("ss") and len(t) > 3 for t in raw_tokens)
    toks = _tokens(query)
    scope_all = any(t in _SCOPE_WORDS for t in toks) or any(t in _FLOOR_WORDS for t in toks)
    floor_hint = next((t for t in toks if t in _FLOOR_WORDS), "")
    hinted: set[str] = set()
    if domain:
        hinted.add(domain.lower())
    rest: list[str] = []
    for t in toks:
        if t in _DOMAIN_WORDS:
            hinted.add(_DOMAIN_WORDS[t])
        elif t not in _SCOPE_WORDS and t not in _FLOOR_WORDS:
            rest.append(t)

    matched_areas, used = _match_areas(rest, areas)
    area_squash = ["".join(_tokens(a.get("name")) or _tokens(a.get("area_id"))) for a in matched_areas]
    leftover = [t for t in rest if t not in used and not any(t in sq for sq in area_squash)]

    live = {eid: info for eid, info in entities.items() if _usable(info)}

    def in_domain(info: dict[str, Any], doms: set[str]) -> bool:
        return not doms or str(info.get("domain") or "") in doms

    def name_tokens(eid: str, info: dict[str, Any]) -> set[str]:
        return set(_tokens(info.get("name"))) | set(_tokens(eid.split(".", 1)[-1]))

    def pick_default_domain(pool: dict[str, dict[str, Any]]) -> set[str]:
        for dom in _DEFAULT_GROUP_DOMAINS:
            if any(i.get("domain") == dom for i in pool.values()):
                return {dom}
        return set()

    def suggestions_for(doms: set[str]) -> list[str]:
        pool = [(eid, i) for eid, i in live.items() if in_domain(i, doms) and doms]
        want = " ".join(rest) or _normalize(query)
        pool.sort(key=lambda p: (
            str(p[1].get("state")) in {"unavailable", "unknown"},
            -difflib.SequenceMatcher(None, want, _normalize(p[1].get("name"))).ratio(),
        ))
        return [eid for eid, _ in pool[:2]]

    def label(eid: str) -> str:
        return str((entities.get(eid) or {}).get("name") or eid)

    def spoken_failure(area_name: str, dom: str) -> str:
        if not live and _REGISTRY.get("error"):
            return "I can't reach Home Assistant right now."
        spoken_doms = set(hinted) or ({dom} if area_name else set())
        scope_doms = spoken_doms or set(_LIST_DOMAINS)
        pool = _by_availability([i for i in live.values() if str(i.get("domain")) in scope_doms])
        names = [str(i.get("name") or i.get("entity_id")) for i in pool]
        noun = _domain_label(dom, False) if spoken_doms else "device"
        words = " ".join(rest)
        if area_name:
            subject = f"{_normalize(area_name)} {noun}"
        elif words:
            subject = words if (not spoken_doms or noun in words) else f"{words} {noun}"
        else:
            subject = noun
        msg = f"I don't see {'an' if subject[:1] in 'aeiou' else 'a'} {subject}."
        if names:
            return f"{msg} I have: {_spoken_list(names, dom if len(spoken_doms) == 1 else None)}."
        plural = _domain_label(dom) if spoken_doms else "devices"
        msg += f" Home Assistant has no {plural} to control."
        return msg + (f" Add one and assign it to the {area_name} area, then ask again." if area_name else " Add one in Home Assistant, then ask again.")

    def failure(area_name: str, doms: set[str]) -> dict[str, Any]:
        dom = sorted(doms)[0] if doms else (hinted and sorted(hinted)[0]) or "light"
        total = sum(1 for i in live.values() if i.get("domain") == dom)
        sugg = suggestions_for({dom})
        word = _domain_label(dom, total != 1)
        if area_name:
            head = f"Home Assistant has {total} {word} but none in a {area_name} area"
        else:
            head = f"I couldn't find a {_domain_label(dom, False)} matching {query.strip() or 'that'}; Home Assistant has {total} {word}"
        if total == 0:
            reason = f"{head}, so there is nothing to control. Add one and assign it to the {area_name or 'right'} area in Home Assistant."
        elif sugg:
            names = " and ".join(label(e) for e in sugg)
            reason = f"{head}; the closest {'is' if len(sugg) == 1 else 'are'} {names} - want me to use {'it' if len(sugg) == 1 else 'one of those'}?"
        else:
            reason = f"{head}."
        return {
            "entity_ids": [], "area": area_name or None, "domain": dom, "scope": "none",
            "reason": reason, "spoken": spoken_failure(area_name, dom), "suggestions": sugg,
        }

    def ambiguous(cands: list[str], domain_only: bool = False) -> dict[str, Any]:
        cands = sorted(cands, key=lambda e: (_normalize(label(e)), e))
        names = list(dict.fromkeys(label(e) for e in cands))
        doms_c = {e.split(".", 1)[0] for e in cands}
        dom = next(iter(doms_c)) if len(doms_c) == 1 else None
        noun = _domain_label(dom, False) if dom else "device"
        options = names[:_OPTION_CAP]
        if len(names) <= _OPTION_CAP:
            question = f"Which {noun} do you mean: {_or_join(options)}?"
        else:
            question = f"I have {len(names)} {_domain_label(dom) if dom else 'devices'}. Which one: {', '.join(options)}, or something else?"
        if domain_only:
            question += " Or say all of them."
        return {
            "entity_ids": [], "area": None, "domain": dom, "scope": "ambiguous", "reason": question,
            "spoken": question, "question": question, "options": options,
            "suggestions": cands[:_OPTION_CAP], "candidates": cands,
        }

    def named(ids: list[str]) -> dict[str, Any]:
        ids = sorted(ids)
        doms_n = {e.split(".", 1)[0] for e in ids}
        # Several matches act as a group only when the user said so ('the desk lamps', 'all ...').
        if len(ids) == 1 or (len(doms_n) == 1 and (plural_hint or scope_all)):
            return {
                "entity_ids": ids, "area": None, "domain": ids[0].split(".", 1)[0] if len(doms_n) == 1 else None,
                "scope": "name", "reason": None, "suggestions": [],
            }
        return ambiguous(ids)

    # 1. Area scope (one or several named areas).
    if matched_areas:
        ids = {str(a.get("area_id")) for a in matched_areas}
        area_name = " and ".join(str(a.get("name") or a.get("area_id")) for a in matched_areas)
        pool = {eid: i for eid, i in live.items() if str(i.get("area_id") or "") in ids}
        doms = set(hinted) or pick_default_domain(pool)
        cand = {eid: i for eid, i in pool.items() if in_domain(i, doms)}
        if leftover:
            cand = {eid: i for eid, i in cand.items() if all(_token_matches(t, name_tokens(eid, i)) for t in leftover)}
        if cand:
            return {"entity_ids": sorted(cand), "area": area_name, "domain": sorted(doms)[0] if doms else None, "scope": "area", "reason": None, "suggestions": []}
        return failure(area_name, doms or {"light"})

    # 2. Whole-home scope ('all the lights', 'everything downstairs').
    if scope_all and not rest:
        doms = set(hinted) or pick_default_domain(live) or {"light"}
        cand = [eid for eid, i in live.items() if in_domain(i, doms)]
        if cand:
            area_name = f"the whole home{' (no floor data, so ' + floor_hint + ' means everywhere)' if floor_hint else ''}"
            return {"entity_ids": sorted(cand), "area": area_name, "domain": sorted(doms)[0], "scope": "all", "reason": None, "suggestions": []}
        return failure("", doms)

    # 2b. A bare device type with no area and no 'all' ('turn off the lights'): one match acts, several ask.
    if not rest and hinted:
        cand = [eid for eid, i in live.items() if in_domain(i, hinted)]
        if cand:
            return named(cand) if len(cand) == 1 else ambiguous(cand, domain_only=True)
        return failure("", hinted)

    # 3. Device name: exact friendly name or alias, then whole words, then typo-tolerant. A tier with
    # several hits is a tie and is reported, never resolved by picking one.
    if rest:
        doms = set(hinted)
        pool = {eid: i for eid, i in live.items() if in_domain(i, doms)}
        want = sorted(_tokens(query))

        def spellings(eid: str, info: dict[str, Any]) -> list[list[str]]:
            return [sorted(_tokens(info.get("name"))), sorted(_tokens(eid.split(".", 1)[-1]))] + [
                sorted(_tokens(a)) for a in (info.get("aliases") or [])
            ]

        exact = [eid for eid, i in pool.items() if want in spellings(eid, i)]
        if exact:
            return named(exact)
        whole = [
            eid for eid, i in pool.items()
            if all(t in name_tokens(eid, i) | set(_tokens(i.get("area_name"))) for t in rest)
        ]
        if whole:
            return named(whole)
        fuzzy = [
            eid for eid, i in pool.items()
            if all(_token_matches(t, name_tokens(eid, i) | set(_tokens(i.get("area_name")))) for t in rest)
        ]
        if fuzzy:
            return named(fuzzy)
    return failure("", set(hinted) or {"light"})


def _resolve_area_entities(area_query: str, domain: str | None, operation: str) -> tuple[str, list[str]]:
    """Resolve an area name/id plus domain into matching entity IDs (compat wrapper)."""
    res = _resolve_area_resolution(area_query, domain, operation)
    return (res.get("area") or area_query or (domain or "home")), list(res["entity_ids"])


def _resolve_area_resolution(area_query: str, domain: str | None, operation: str) -> dict[str, Any]:
    target_domain = (domain or "").lower()
    if operation == "activate_scene" and not target_domain:
        target_domain = "scene"
    return resolve_query(area_query, target_domain or None, _REGISTRY.get("entities") or {}, _REGISTRY.get("areas") or [])


def _weather_from_states(states: list[dict[str, Any]]) -> dict[str, Any] | None:
    for item in states:
        eid = str(item.get("entity_id") or "")
        if eid.startswith("weather."):
            attrs = item.get("attributes") or {}
            temp = attrs.get("temperature")
            unit = attrs.get("temperature_unit", "F")
            cond = str(item.get("state") or "unknown").replace("-", " ").title()
            return {
                "entity_id": eid,
                "condition": cond,
                "temperature": temp,
                "unit": unit,
                "humidity": attrs.get("humidity"),
            }
    return None


async def fetch_weather_summary(settings: Settings) -> dict[str, Any] | None:
    """Fetch first weather entity from Home Assistant for display home screen."""
    if not settings.ha_token:
        return None
    try:
        states = await _fetch_states(settings)
    except Exception:
        return None
    return _weather_from_states(states)


async def _call_service(client: httpx.AsyncClient, base: str, token: str, domain: str, service: str, payload: dict[str, Any]) -> None:
    resp = await client.post(
        f"{base}/services/{domain}/{service}",
        headers=_headers(token),
        json=payload,
    )
    resp.raise_for_status()


def _result(summary: str, status: str = "warn", metric: tuple[str, str] | None = None, **extra: Any) -> dict[str, Any]:
    """Short spoken result with a Home Assistant telemetry tile (never carries a URL)."""
    telemetry = {
        "title": "Home Assistant",
        "subtitle": "Home Assistant",
        "status": status,
        "metrics": [{"label": metric[0], "value": metric[1]}] if metric else [],
    }
    return {"summary": summary, "telemetry": telemetry, **extra}


def _failure_result(exc: BaseException) -> dict[str, Any]:
    """Map any transport/HTTP/unexpected failure to a short spoken sentence (no URL, no trace)."""
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code in (401, 403):
            return _result("Home Assistant rejected my access token, so I can't do that until it is renewed.", metric=("Error", "Auth"))
        if code == 404:
            return _result("Home Assistant doesn't know that device or service.", metric=("Error", "Not found"))
        if 400 <= code < 500:
            return _result("Home Assistant didn't accept that command.", metric=("Error", "Rejected"))
        return _result("Home Assistant had a problem handling that. Try again in a moment.", metric=("Error", "Server error"))
    if isinstance(exc, httpx.TimeoutException):
        return _result("Home Assistant took too long to answer.", metric=("Error", "Timeout"))
    if isinstance(exc, httpx.RequestError):
        return _result("I can't reach Home Assistant right now.", metric=("Error", "Unreachable"))
    return _result("Something went wrong talking to Home Assistant.", metric=("Error", "Unexpected"))


def _entity_list(raw: Any) -> list[str]:
    if isinstance(raw, str):
        raw = raw.split(",")
    if not isinstance(raw, (list, tuple)):
        return []
    return [str(e).strip() for e in raw if str(e).strip()]


def _friendly(entity_id: str) -> str:
    return str(((_REGISTRY.get("entities") or {}).get(entity_id) or {}).get("name") or entity_id.split(".", 1)[-1].replace("_", " "))


def _entity_gate(entity_ids: list[str], must_exist: bool = True) -> dict[str, Any] | None:
    """Refuse entities that are not exposed, or that the live registry says do not exist."""
    blocked = [e for e in entity_ids if not is_exposed(e)]
    if blocked:
        return _result(f"I'm not set up to control {_or_join([_friendly(e) for e in blocked], 'or')}.", metric=("Blocked", str(len(blocked))))
    known = _REGISTRY.get("entities") or {}
    if must_exist and known:
        missing = [e for e in entity_ids if e not in known or known[e].get("disabled")]
        if missing:
            return _result(
                f"I don't see {_or_join([_friendly(e) for e in missing], 'or')} in Home Assistant, so I didn't do anything.",
                metric=("Matches", "0"),
            )
    return None


def _service_gate(domain: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    ids = _entity_list(payload.get("entity_id"))
    if not ids:
        if exposure_active() and (domain in _CONTROLLABLE_DOMAINS or domain == "homeassistant"):
            return _result("I need a specific device name for that.", metric=("Blocked", "No target"))
        return None
    if "all" in ids:
        return _result("I can't act on everything at once. Tell me which devices.", metric=("Blocked", "All")) if exposure_active() else None
    return _entity_gate(ids)


def _registry_down() -> dict[str, Any]:
    return _result("I can't read the device list from Home Assistant right now.", metric=("Error", "No device list"))


def _clarification(resolution: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    question = str(resolution.get("question") or resolution.get("reason") or "Which one do you mean?")
    return {
        "summary": question,
        "needs_clarification": True,
        "question": question,
        "options": list(resolution.get("options") or [])[:_OPTION_CAP],
        "tool": "home_assistant",
        "args": dict(args),
        # The chosen friendly name is re-run as the query; it is an exact-name match, so it cannot tie again.
        "slot": "query",
        "telemetry": None,
    }


async def _list_entities(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Answer 'which lights do you have' / 'what devices are in the kitchen' from the real entity list."""
    reg = await ensure_registry(settings)
    entities = filter_exposed(reg.get("entities") or {})
    if not entities:
        return _registry_down()
    areas = reg.get("areas") or []
    area_arg = str(args.get("area") or "").strip()
    toks = _tokens(" ".join(p for p in (area_arg, str(args.get("query") or "")) if p))
    hinted = {str(args.get("domain") or "").lower()} - {""}
    hinted.update(_DOMAIN_WORDS[t] for t in toks if t in _DOMAIN_WORDS)
    rest = [t for t in toks if t not in _DOMAIN_WORDS and t not in _SCOPE_WORDS and t not in _FLOOR_WORDS]
    matched, used = _match_areas(rest, areas)
    if area_arg and not matched and not _SCOPE_WORDS.intersection(_tokens(area_arg)):
        names = [str(a.get("name") or a.get("area_id")) for a in areas]
        said = " ".join(t for t in _tokens(area_arg) if t not in _DOMAIN_WORDS) or area_arg
        return _result(
            f"I don't have an area called {said}." + (f" My areas are: {_spoken_list(names)}." if names else ""),
            metric=("Matches", "0"),
        )
    domains = hinted or set(_LIST_DOMAINS)
    area_ids = {str(a.get("area_id")) for a in matched}
    area_name = " and ".join(str(a.get("name") or a.get("area_id")) for a in matched)
    rows = _by_availability([
        i for i in entities.values()
        if _usable(i) and str(i.get("domain")) in domains and (not area_ids or str(i.get("area_id") or "") in area_ids)
    ])
    dom = next(iter(hinted)) if len(hinted) == 1 else None
    plural = _domain_label(dom) if dom else "devices"
    names = [str(i.get("name") or i.get("entity_id")) for i in rows]
    where = f" in the {area_name.lower()}" if area_name else ""
    if not rows:
        summary = f"I don't see any {plural}{where}."
        if area_name and dom and any(str(i.get("domain")) == dom for i in entities.values()):
            others = [str(i.get("name") or i.get("entity_id")) for i in entities.values() if str(i.get("domain")) == dom and _usable(i)]
            summary += f" I do have: {_spoken_list(others, dom)}."
        elif not area_name:
            summary += " Add one in Home Assistant and I'll see it within a minute."
    else:
        lead = f"In the {area_name.lower()} I have" if area_name else "I have"
        noun = _domain_label(dom, len(rows) != 1) if dom else ("device" if len(rows) == 1 else "devices")
        summary = f"{lead} {len(rows)} {noun}: {_spoken_list(names, dom)}."
    items = [
        {
            "entity_id": str(i.get("entity_id")),
            "name": str(i.get("name") or i.get("entity_id")),
            "domain": str(i.get("domain")),
            "area": str(i.get("area_name") or ""),
            "state": str(i.get("state") or "unknown"),
        }
        for i in rows
    ]
    title = f"{area_name} {plural}" if area_name else plural.capitalize()
    return {
        "summary": summary,
        "card": {"type": "devices", "title": title[:1].upper() + title[1:], "total": len(items), "items": items},
        "data": {"entities": items},
        "telemetry": {
            "title": "Home Assistant",
            "subtitle": "Devices",
            "status": "ok" if items else "warn",
            "metrics": [{"label": "Devices", "value": str(len(items))}],
        },
    }


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Execute Home Assistant weather, state, service, listing, or area batch request.

    Never raises: every failure becomes a short spoken summary without URLs or stack traces.
    """
    action = str(args.get("action") or "get_weather")
    base = settings.ha_url.rstrip("/")
    if not settings.ha_token:
        return {
            "summary": "Home Assistant token is not configured in server .env.",
            "telemetry": {
                "title": "Home Assistant",
                "subtitle": base,
                "status": "warn",
                "metrics": [{"label": "Config", "value": "Missing HA_TOKEN"}],
            },
        }
    try:
        return await _dispatch(action, args, settings, base)
    except Exception as exc:
        if isinstance(exc, httpx.HTTPError):
            logger.warning("Home Assistant %s failed: %s", action, type(exc).__name__)
        else:
            logger.warning("Home Assistant %s failed unexpectedly", action, exc_info=True)
        return _failure_result(exc)


async def _dispatch(action: str, args: dict[str, Any], settings: Settings, base: str) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=5.0) as client:
        if action == "get_weather":
            eid = args.get("entity_id")
            if eid:
                resp = await client.get(f"{base}/states/{eid}", headers=_headers(settings.ha_token))
                resp.raise_for_status()
                w = resp.json()
                attrs = w.get("attributes") or {}
                temp = attrs.get("temperature")
                unit = attrs.get("temperature_unit", "F")
                cond = str(w.get("state") or "unknown").replace("-", " ").title()
                weather = {
                    "entity_id": eid,
                    "condition": cond,
                    "temperature": temp,
                    "unit": unit,
                    "humidity": attrs.get("humidity"),
                }
            else:
                weather = _weather_from_states(await _fetch_states(settings))

            if not weather:
                return {
                    "summary": "No weather entity was found in Home Assistant.",
                    "telemetry": {
                        "title": "Weather",
                        "subtitle": "Home Assistant",
                        "status": "warn",
                        "metrics": [{"label": "Entity", "value": "Not found"}],
                    },
                }
            temp_str = f"{weather['temperature']} {weather['unit']}" if weather["temperature"] is not None else "N/A"
            hum_str = f"{weather['humidity']}%" if weather.get("humidity") is not None else "N/A"
            return {
                "summary": f"It is currently {weather['condition']} and {temp_str}.",
                "telemetry": {
                    "title": "Weather",
                    "subtitle": weather["entity_id"],
                    "status": "ok",
                    "metrics": [
                        {"label": "Condition", "value": weather["condition"]},
                        {"label": "Temperature", "value": temp_str},
                        {"label": "Humidity", "value": hum_str},
                    ],
                },
                "data": weather,
            }

        if action == "list_areas":
            reg = await ensure_registry(settings)
            ents = filter_exposed(reg.get("entities") or {})
            lines = []
            for area in reg.get("areas") or []:
                aid = area.get("area_id") or area.get("area_id")
                eids = [e for e in ((reg.get("area_entities") or {}).get(str(aid)) or []) if e in ents]
                names = [str(ents.get(e, {}).get("name") or e) for e in eids[:6]]
                lines.append(f"{area.get('name')}: {', '.join(names) if names else 'no controllable entities'}")
            summary = "Areas: " + "; ".join(lines) if lines else "No Home Assistant areas are available right now."
            return {
                "summary": summary,
                "data": {"areas": reg.get("areas") or [], "area_entities": reg.get("area_entities") or {}},
                "telemetry": {
                    "title": "Home Assistant",
                    "subtitle": "Areas",
                    "status": "ok",
                    "metrics": [{"label": "Areas", "value": str(len(reg.get("areas") or []))}],
                },
            }

        if action in {"list_entities", "list_devices"}:
            return await _list_entities(args, settings)

        if action == "get_state":
            eid = str(args.get("entity_id") or "").strip()
            if not eid:
                return {"summary": "Please specify an entity_id to check.", "telemetry": None}
            blocked = _entity_gate([eid], must_exist=False)
            if blocked:
                return blocked
            resp = await client.get(f"{base}/states/{eid}", headers=_headers(settings.ha_token))
            resp.raise_for_status()
            st = resp.json()
            attrs = st.get("attributes") or {}
            friendly = attrs.get("friendly_name") or eid
            val = st.get("state")
            unit = attrs.get("unit_of_measurement") or ""
            display = f"{val} {unit}".strip()
            return {
                "summary": f"{friendly} is {display}.",
                "telemetry": {
                    "title": str(friendly),
                    "subtitle": eid,
                    "status": "ok",
                    "metrics": [{"label": "State", "value": display}],
                },
                "data": st,
            }

        if action == "call_service":
            domain = str(args.get("domain") or "").strip()
            service = str(args.get("service") or "").strip()
            if not domain or not service:
                return {"summary": "Both domain and service are required for call_service.", "telemetry": None}
            payload = dict(args.get("service_data") or {})
            if args.get("entity_id"):
                payload["entity_id"] = args["entity_id"]
            await ensure_registry(settings)
            blocked = _service_gate(domain, payload)
            if blocked:
                return blocked
            await _call_service(client, base, settings.ha_token, domain, service, payload)
            target_label = str(payload.get("entity_id") or domain)
            return {
                "summary": f"Called {domain}.{service} on {target_label}.",
                "telemetry": {
                    "title": "Home Assistant",
                    "subtitle": f"{domain}.{service}",
                    "status": "ok",
                    "metrics": [{"label": "Target", "value": target_label}],
                },
                "data": {"domain": domain, "service": service, "target": target_label},
            }

        if action == "area_action":
            await ensure_registry(settings)
            area_query = str(args.get("area") or "").strip()
            phrase = area_query or str(args.get("query") or "").strip()
            if args.get("all") and not _SCOPE_WORDS.intersection(_tokens(phrase)):
                phrase = f"all {phrase}".strip()
            domain = str(args.get("domain") or "").strip().lower()
            operation = str(args.get("operation") or args.get("service") or "").strip().lower()
            explicit_eid = str(args.get("entity_id") or "").strip()
            if operation not in {"turn_on", "turn_off", "toggle", "set_brightness", "set_temperature", "activate_scene"}:
                return {"summary": f"Unsupported Home Assistant area operation: {operation or 'none'}.", "telemetry": None}
            resolution: dict[str, Any] = {}
            if explicit_eid:
                entity_ids = _entity_list(explicit_eid)
                area_name = area_query or explicit_eid
                blocked = _entity_gate(entity_ids)
                if blocked:
                    return blocked
            else:
                if not phrase and not domain:
                    return {"summary": "Which area should I control?", "telemetry": None}
                if not _REGISTRY.get("entities"):
                    return _registry_down()
                resolution = _resolve_area_resolution(phrase, domain or None, operation)
                if resolution.get("scope") == "ambiguous":
                    return _clarification(resolution, args)
                area_name, entity_ids = (resolution.get("area") or phrase or domain), resolution["entity_ids"]
                if not domain and resolution.get("domain"):
                    domain = str(resolution["domain"])
            if not entity_ids:
                return {
                    "summary": str(resolution.get("spoken") or resolution.get("reason") or f"I could not find {explicit_eid}."),
                    "telemetry": {
                        "title": "Home Assistant",
                        "subtitle": area_name,
                        "status": "warn",
                        "metrics": [{"label": "Matches", "value": "0"}],
                    },
                }

            value = args.get("value")
            groups: dict[str, list[str]] = {}
            for e in entity_ids:
                groups.setdefault(e.split(".", 1)[0], []).append(e)
            if operation == "activate_scene":
                calls = [("scene", "turn_on", {"entity_id": entity_ids})]
                spoken_op = "activated the scene"
            elif operation == "set_brightness":
                try:
                    pct = max(0.0, min(100.0, float(value if value is not None else 100)))
                except (TypeError, ValueError):
                    pct = 100.0
                calls = [("light", "turn_on", {"entity_id": entity_ids, "brightness_pct": pct})]
                spoken_op = f"set brightness to {round(pct)} percent in"
            elif operation == "set_temperature":
                try:
                    temp = float(value if value is not None else 68)
                except (TypeError, ValueError):
                    return {"summary": "Please specify a numeric temperature setpoint.", "telemetry": None}
                calls = [("climate", "set_temperature", {"entity_id": entity_ids, "temperature": temp})]
                spoken_op = f"set temperature to {temp:g} degrees in"
            else:
                # One service call per domain, each carrying the whole entity set for that domain.
                calls = [(d, operation, {"entity_id": ids}) for d, ids in groups.items()]
                spoken_op = {"turn_on": "turned on", "turn_off": "turned off", "toggle": "toggled"}[operation]

            for svc_domain, svc, payload in calls:
                await _call_service(client, base, settings.ha_token, svc_domain, svc, payload)
            svc_domains = ", ".join(dict.fromkeys(c[0] for c in calls))
            normalized_op = operation.replace("_", " ")
            if operation in {"turn_on", "turn_off", "toggle"}:
                counts = _or_join([f"{len(ids)} {_domain_label(d, len(ids) != 1)}" for d, ids in groups.items()], "and")
                summary = f"{spoken_op[0].upper() + spoken_op[1:]} {counts} in {area_name}."
            elif operation == "activate_scene":
                summary = f"Activated {len(entity_ids)} scene{'' if len(entity_ids) == 1 else 's'} in {area_name}."
            else:
                summary = f"{spoken_op[0].upper() + spoken_op[1:]} {area_name}."
            return {
                "summary": summary,
                "data": {
                    "area": area_name,
                    "domain": svc_domains,
                    "operation": operation,
                    "count": len(entity_ids),
                    "entity_ids": entity_ids,
                },
                "telemetry": {
                    "title": "Home Assistant",
                    "subtitle": area_name,
                    "status": "ok",
                    "metrics": [
                        {"label": "Operation", "value": normalized_op},
                        {"label": "Devices", "value": str(len(entity_ids))},
                        {"label": "Domain", "value": svc_domains},
                    ],
                },
            }

        return {"summary": f"Unsupported Home Assistant action: {action}.", "telemetry": None}


async def _fetch_camera_snapshot(settings: Settings, entity_id: str) -> str | None:
    """Fetch a camera still from Home Assistant and return base64 JPEG/PNG."""
    base = settings.ha_url.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(
                f"{base}/camera_proxy/{entity_id}",
                headers={"Authorization": f"Bearer {settings.ha_token}"},
            )
            if resp.status_code == 200 and resp.content:
                return base64.b64encode(resp.content).decode("ascii")
    except Exception as exc:
        logger.debug("HA camera snapshot failed for %s: %s", entity_id, exc)
    return None


class HomeAssistantAlertBridge:
    """Background Home Assistant WebSocket listener for configured priority push alerts."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._last_sent: dict[str, float] = {}

    def _rules(self) -> list[dict[str, Any]]:
        cfg = load_runtime_config().get("home_assistant", {}) or {}
        rules = cfg.get("push_alerts") or []
        return [r for r in rules if isinstance(r, dict) and r.get("enabled", False)]

    def _match_rule(self, rule: dict[str, Any], entity_id: str, old_state: Any, new_state: Any) -> bool:
        if str(rule.get("entity_id") or "") != entity_id:
            return False
        if new_state is None:
            return False
        new_s = str(new_state)
        old_s = None if old_state is None else str(old_state)
        if rule.get("to_state") is not None:
            target = str(rule.get("to_state"))
            return new_s == target and old_s != target
        if rule.get("from_state") is not None and old_s != str(rule.get("from_state")):
            return False
        try:
            num = float(new_s)
        except (TypeError, ValueError):
            return False
        if rule.get("below") is not None:
            thresh = float(rule["below"])
            try:
                old_num = float(old_s) if old_s is not None else None
            except (TypeError, ValueError):
                old_num = None
            return num < thresh and (old_num is None or old_num >= thresh)
        if rule.get("above") is not None:
            thresh = float(rule["above"])
            try:
                old_num = float(old_s) if old_s is not None else None
            except (TypeError, ValueError):
                old_num = None
            return num > thresh and (old_num is None or old_num <= thresh)
        return True

    async def run(self, on_alert: Callable[[dict[str, Any]], Awaitable[None]]) -> None:
        import websockets

        url = _ws_url(self.settings.ha_url)
        backoff = 2.0
        while True:
            try:
                async with websockets.connect(url, open_timeout=5, close_timeout=1) as ws:
                    first = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
                    if first.get("type") == "auth_required":
                        await ws.send(json.dumps({"type": "auth", "access_token": self.settings.ha_token}))
                        auth = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
                        if auth.get("type") != "auth_ok":
                            raise RuntimeError(f"auth failed: {auth.get('message') or auth.get('type')}")
                    await ws.send(json.dumps({"id": 1, "type": "subscribe_events", "event_type": "state_changed"}))
                    subscribed = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
                    if not subscribed.get("success", True):
                        raise RuntimeError(str(subscribed.get("error")))
                    _ALERT_STATUS.update({"connected": True, "error": None, "updated_at": time.time()})
                    backoff = 2.0
                    logger.info("Home Assistant alert listener connected")
                    while True:
                        raw = await ws.recv()
                        msg = json.loads(raw)
                        if msg.get("type") != "event":
                            continue
                        event = (msg.get("event") or {}).get("data") or {}
                        entity_id = str(event.get("entity_id") or "")
                        old_state = (event.get("old_state") or {}).get("state")
                        new_state = (event.get("new_state") or {}).get("state")
                        for rule in self._rules():
                            if not self._match_rule(rule, entity_id, old_state, new_state):
                                continue
                            rid = str(rule.get("id") or entity_id)
                            cooldown = float(rule.get("cooldown_seconds", 60) or 60)
                            now = time.monotonic()
                            if now - self._last_sent.get(rid, -1e9) < cooldown:
                                continue
                            self._last_sent[rid] = now
                            title = str(rule.get("title") or "Home Assistant alert")
                            message = str(rule.get("message") or f"{entity_id} is {new_state}.")
                            snapshot_b64 = None
                            cam = str(rule.get("camera_entity") or "").strip()
                            if cam:
                                snapshot_b64 = await _fetch_camera_snapshot(self.settings, cam)
                            payload = {
                                "type": "ha_alert",
                                "id": rid,
                                "title": title,
                                "message": message,
                                "entity_id": entity_id,
                                "state": new_state,
                                "snapshot_entity": cam or None,
                                "snapshot_b64": snapshot_b64,
                                "ts": time.time(),
                            }
                            _ALERT_STATUS["alerts_sent"] = int(_ALERT_STATUS.get("alerts_sent") or 0) + 1
                            _ALERT_STATUS["updated_at"] = time.time()
                            await on_alert(payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _ALERT_STATUS.update({"connected": False, "error": str(exc), "updated_at": time.time()})
                logger.debug("HA alert listener disconnected: %s", exc)
                await asyncio.sleep(backoff)
                backoff = min(30.0, backoff * 1.6)


def alert_status() -> dict[str, Any]:
    """Return alert listener status for /health."""
    return dict(_ALERT_STATUS)

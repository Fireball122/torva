"""OSRM routing ETA, route summary, and dark static SVG map preview."""

from __future__ import annotations

import html
import math
import re
import time
from datetime import datetime, timedelta
from typing import Any

import httpx

from server.config import Settings, home_location, load_runtime_config, place_search
from server.ui_bus import CURRENT_LOCATION, on_fixed_display

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "directions",
        "description": "Get driving directions, distance, ETA, turn-by-turn route summary, and a map preview.",
        "parameters": {
            "type": "object",
            "properties": {
                "destination": {"type": "string", "description": "Destination place or address."},
                "origin": {"type": "string", "description": "Optional origin; defaults to home."},
                "mode": {"type": "string", "enum": ["driving", "walking", "cycling"], "default": "driving"},
            },
            "required": ["destination"],
            "additionalProperties": False,
        },
    },
}

_PLACE_ALIASES = {"my house": "home", "the house": "home", "my place": "home"}
# Places only the household knows. Geocoding "work" or "mom's house" finds some unrelated address.
_PERSONAL_PLACE_RE = re.compile(r"^(?:my |the )?(?:work|office|school|gym|[a-z]+'s (?:house|place|home|apartment))$")
_geocode_cache: dict[str, tuple[float, float, str]] = {}
_route_cache: dict[str, tuple[float, dict[str, Any]]] = {}


async def geocode(place: str, cfg: dict[str, Any]) -> tuple[float, float, str]:
    """Resolve a destination name to (lat, lon, display label)."""
    key = _PLACE_ALIASES.get(place.strip().lower(), place.strip().lower())
    if key == "here" and CURRENT_LOCATION.get() is not None:
        return CURRENT_LOCATION.get()  # type: ignore[return-value]
    if key in {"home", "here", ""}:
        return home_location(cfg)
    if key in _geocode_cache:
        return _geocode_cache[key]
    if _PERSONAL_PLACE_RE.match(key):
        raise ValueError(f"I don't know where {place.strip()} is yet. Give me the address")
    tools = cfg.get("tools", {}).get("directions", {})
    base = tools.get("nominatim_url", "https://nominatim.openstreetmap.org").rstrip("/")
    ua = tools.get("user_agent", "TorvaSmartDisplay/2.0")
    async with httpx.AsyncClient(timeout=8.0, headers={"User-Agent": ua}) as client:
        resp = await client.get(
            f"{base}/search",
            params=place_search(place, cfg, near_home=True),
        )
        resp.raise_for_status()
        results = resp.json()
    if not results:
        raise ValueError(f"I could not find {place}")
    top = results[0]
    parts = [p.strip() for p in str(top.get("display_name", place)).split(",")]
    label = parts[0]
    if len(parts) >= 2:
        label = f"{label}, {parts[1]}"
        if len(parts) >= 3 and len(parts[2].strip()) == 2:
            label = f"{label}, {parts[2].strip()}"
    result = (float(top["lat"]), float(top["lon"]), label)
    _geocode_cache[key] = result
    return result


_STEP_TEXT: dict[str, str] = {
    "depart": "Head {mod} on {road}",
    "turn": "Turn {mod} onto {road}",
    "new name": "Continue {mod} onto {road}",
    "continue": "Continue {mod} on {road}",
    "merge": "Merge {mod} onto {road}",
    "on ramp": "Take the ramp {mod} onto {road}",
    "off ramp": "Take the exit {mod} onto {road}",
    "fork": "Keep {mod} at the fork onto {road}",
    "roundabout": "Take the roundabout onto {road}",
    "rotary": "Take the rotary onto {road}",
    "roundabout turn": "At the roundabout, turn onto {road}",
    "end of road": "At the end of the road, turn {mod} onto {road}",
    "arrive": "Arrive at {road}",
}

_MOD_TEXT: dict[str, str] = {
    "left": "left",
    "right": "right",
    "slight left": "slightly left",
    "slight right": "slightly right",
    "sharp left": "sharply left",
    "sharp right": "sharply right",
    "straight": "straight",
    "uturn": "around",
    "": "straight",
}


def _format_step(step: dict[str, Any]) -> str:
    maneuver = step.get("maneuver") or {}
    mtype = str(maneuver.get("type") or "continue")
    modifier = str(maneuver.get("modifier") or "")
    road = str(step.get("name") or "").strip()
    if not road:
        road = "the road"
    tmpl = _STEP_TEXT.get(mtype, "Continue {mod} on {road}")
    if mtype == "arrive":
        return f"Arrive at {maneuver.get('name') or road or 'your destination'}"
    return tmpl.format(mod=_MOD_TEXT.get(modifier, modifier or "straight"), road=road).replace("  ", " ")


def _mi(meters: float) -> float:
    return meters / 1609.344


def _build_map_svg(
    route_coords: list[list[float]],
    origin: tuple[float, float],
    dest: tuple[float, float],
    origin_label: str,
    dest_label: str,
) -> str:
    """Create a dark static map SVG with the normalized route polyline and markers."""
    w, h = 420, 150
    pad = 20
    lons = [c[0] for c in route_coords] or [origin[1], dest[1]]
    lats = [c[1] for c in route_coords] or [origin[0], dest[0]]
    min_lon, max_lon = min(lons), max(lons)
    min_lat, max_lat = min(lats), max(lats)
    span_lon = max(max_lon - min_lon, 0.015)
    span_lat = max(max_lat - min_lat, 0.012)
    cos_lat = math.cos(math.radians((min_lat + max_lat) / 2))
    # Keep geographic aspect ratio, fit within the padded box.
    bb_w = w - pad * 2
    bb_h = h - pad * 2
    scale = min(bb_w / (span_lon * cos_lat), bb_h / span_lat)
    draw_w = span_lon * cos_lat * scale
    draw_h = span_lat * scale
    off_x = pad + (bb_w - draw_w) / 2
    off_y = pad + (bb_h - draw_h) / 2

    def project(lon: float, lat: float) -> tuple[float, float]:
        x = off_x + (lon - min_lon) * cos_lat * scale
        y = off_y + (max_lat - lat) * scale
        return round(x, 1), round(y, 1)

    if len(route_coords) > 220:
        step = max(1, len(route_coords) // 220)
        coords = route_coords[::step] + [route_coords[-1]]
    else:
        coords = route_coords
    points = [project(c[0], c[1]) for c in coords]
    path_d = "M " + " L ".join(f"{x} {y}" for x, y in points)
    sx, sy = project(origin[1], origin[0])
    ex, ey = project(dest[1], dest[0])

    # Subtle decorative street grid aligned to the map box.
    grid_lines: list[str] = []
    for i in range(1, 7):
        x = round(pad + bb_w * i / 7, 1)
        grid_lines.append(f'<line x1="{x}" y1="{pad-6}" x2="{x}" y2="{h-pad+6}" />')
    for i in range(1, 4):
        y = round(pad + bb_h * i / 4, 1)
        grid_lines.append(f'<line x1="{pad-6}" y1="{y}" x2="{w-pad+6}" y2="{y}" />')

    def label(x: float, y: float, text: str, extra: str = "") -> str:
        # Endpoints sit at the padded edges, so the text has to run toward the centre or it is clipped.
        left = x > w / 2
        anchor = ' text-anchor="end"' if left else ""
        return f'<text x="{x - 9 if left else x + 9}" y="{max(12, y)}"{anchor}{extra}>{html.escape(text[:26])}</text>'

    origin_text = label(sx, sy - 7, origin_label)
    dest_text = label(ex, ey - 15, dest_label, ' fill="#DCD7C9"')
    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" role="img" aria-label="Route map">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#131a1d"/>
      <stop offset="1" stop-color="#0c1012"/>
    </linearGradient>
    <filter id="glow" x="-40%" y="-40%" width="180%" height="180%">
      <feGaussianBlur stdDeviation="3.4" result="blur"/>
      <feMerge><feMergeNode in="blur"/><feMergeNode in="SourceGraphic"/></feMerge>
    </filter>
  </defs>
  <rect width="{w}" height="{h}" rx="16" fill="url(#bg)"/>
  <g stroke="rgba(143,211,244,0.06)" stroke-width="1">{''.join(grid_lines)}</g>
  <path d="M 0 {h - 34} Q 100 {h - 54} 210 {h - 24} T 420 {h - 44} L 420 {h} L 0 {h} Z" fill="rgba(143,211,244,0.025)"/>
  <path d="{path_d}" fill="none" stroke="rgba(143,211,244,0.18)" stroke-width="9" stroke-linecap="round" stroke-linejoin="round"/>
  <path d="{path_d}" fill="none" stroke="#8FD3F4" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" filter="url(#glow)"/>
  <circle cx="{sx}" cy="{sy}" r="5.5" fill="#0c1012" stroke="#DCD7C9" stroke-width="2.5"/>
  <circle cx="{ex}" cy="{ey}" r="7" fill="#8FD3F4" stroke="#0c1012" stroke-width="2.5"/>
  <circle cx="{ex}" cy="{ey}" r="13" fill="none" stroke="rgba(143,211,244,0.35)" stroke-width="1.5"/>
  <g font-family="ui-sans-serif, system-ui, sans-serif" font-size="9" fill="#B6B1A6">
    {origin_text}
    {dest_text}
  </g>
  <g transform="translate({w - 28} 22)" opacity="0.55">
    <circle r="10" fill="none" stroke="#8FD3F4" stroke-width="1"/>
    <path d="M 0 -6 L 3 4 L 0 2 L -3 4 Z" fill="#8FD3F4"/>
  </g>
</svg>"""


async def fetch_directions(
    destination: str,
    origin: str = "",
    mode: str = "driving",
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute route via OSRM and return the full card payload."""
    cfg = cfg or load_runtime_config()
    o_lat, o_lon, o_label = await geocode(origin, cfg) if origin else (CURRENT_LOCATION.get() or home_location(cfg))
    d_lat, d_lon, d_label = await geocode(destination, cfg)
    cache_key = f"{o_lat:.4f},{o_lon:.4f}->{d_lat:.4f},{d_lon:.4f}:{mode}"
    now = time.time()
    if cache_key in _route_cache and now - _route_cache[cache_key][0] < 120:
        return _route_cache[cache_key][1]

    tools = cfg.get("tools", {}).get("directions", {})
    osrm = tools.get("osrm_url", "https://router.project-osrm.org").rstrip("/")
    profile = {"driving": "driving", "walking": "foot", "cycling": "bike"}.get(mode, "driving")
    url = f"{osrm}/route/v1/{profile}/{o_lon:.5f},{o_lat:.5f};{d_lon:.5f},{d_lat:.5f}"
    params = {"overview": "full", "geometries": "geojson", "steps": "true", "alternatives": "false"}
    async with httpx.AsyncClient(timeout=10.0, headers={"User-Agent": "TorvaSmartDisplay/2.0"}) as client:
        resp = await client.get(url, params=params)
        resp.raise_for_status()
        data = resp.json()
    if data.get("code") != "Ok" or not data.get("routes"):
        raise ValueError(f"OSRM could not find a route: {data.get('message') or data.get('code')}")
    route = data["routes"][0]
    distance_m = float(route.get("distance") or 0.0)
    duration_s = float(route.get("duration") or 0.0)
    coords = ((route.get("geometry") or {}).get("coordinates")) or []
    steps_raw = ((route.get("legs") or [{}])[0]).get("steps") or []
    steps: list[dict[str, Any]] = []
    for st in steps_raw[:12]:
        dist_mi = _mi(float(st.get("distance") or 0.0))
        dur_s = float(st.get("duration") or 0.0)
        steps.append(
            {
                "instruction": _format_step(st),
                "distance_miles": round(dist_mi, 1),
                "distance": f"{round(dist_mi, 1)} mi" if dist_mi >= 0.1 else f"{int(float(st.get('distance') or 0))} ft",
                "duration_min": max(1, round(dur_s / 60)),
                "type": ((st.get("maneuver") or {}).get("type")) or "continue",
            }
        )

    dist_mi = round(_mi(distance_m), 1)
    dur_min = max(1, round(duration_s / 60))
    if mode == "driving":
        eta_dt = datetime.now() + timedelta(seconds=duration_s)
    else:
        eta_dt = datetime.now() + timedelta(seconds=duration_s)
    eta = eta_dt.strftime("%I:%M %p").lstrip("0")
    card: dict[str, Any] = {
        "type": "directions",
        "origin": o_label,
        "destination": d_label,
        "dest_lat": d_lat,
        "dest_lon": d_lon,
        "mode": mode,
        "distance_miles": dist_mi,
        "distance": f"{dist_mi} mi",
        "duration_minutes": dur_min,
        "duration": f"{dur_min} min",
        "eta": eta,
        "steps": steps,
        "map_svg": _build_map_svg(coords, (o_lat, o_lon), (d_lat, d_lon), o_label, d_label),
        "updated": now,
    }
    _route_cache[cache_key] = (now, card)
    return card


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Execute directions lookup."""
    destination = str(args.get("destination") or "").strip()
    # Turn-by-turn is a phone feature: the Echo only answers with distance and time, and shows no directions card.
    fixed = on_fixed_display()
    if not destination:
        if fixed:
            return {"summary": "Directions live on your phone. Ask it there and it will open Google Maps."}
        return {
            "summary": "Where would you like directions to?",
            "card": {"type": "directions", "destination": "", "steps": [], "map_svg": ""},
        }
    mode = str(args.get("mode") or "driving")
    try:
        card = await fetch_directions(destination, str(args.get("origin") or ""), mode)
    except Exception as exc:
        # A ValueError carries a sentence meant for the user; anything else (HTTP errors) is not fit to read aloud.
        reason = str(exc) if isinstance(exc, ValueError) else "the routing service did not answer"
        if fixed:
            return {"summary": f"I could not get directions to {destination}: {reason}."}
        return {
            "summary": f"I could not get directions to {destination}: {reason}.",
            "card": {
                "type": "directions",
                "origin": "Home",
                "destination": destination,
                "distance_miles": None,
                "duration_minutes": None,
                "eta": "--",
                "steps": [],
                "map_svg": "",
                "error": str(exc),
            },
            "telemetry": {
                "title": "Directions",
                "subtitle": destination,
                "status": "warn",
                "metrics": [{"label": "Error", "value": str(exc)[:40]}],
            },
        }
    first_step = card["steps"][0]["instruction"] if card.get("steps") else ""
    summary = (
        f"It's about {card['distance_miles']} miles to {card['destination']}, "
        f"roughly {card['duration_minutes']} minutes by {card['mode']}. "
        f"You'll arrive around {card['eta']}."
    )
    if fixed:
        return {
            "summary": f"It's about {card['distance_miles']} miles to {card['destination']}, roughly "
            f"{card['duration_minutes']} minutes by {card['mode']}. I keep turn-by-turn on your phone, so ask it there.",
            "data": {"destination": card["destination"], "duration_minutes": card["duration_minutes"],
                     "distance_miles": card["distance_miles"], "eta": card["eta"]},
        }
    if first_step:
        summary += f" First, {first_step.lower()}."
    return {
        "summary": summary,
        "card": card,
        "data": card,
        # Phones hand the route to Google Maps; the Echo ignores action kinds it does not know.
        "device_action": {
            "action": "navigate",
            "query": card["destination"],
            "lat": card["dest_lat"],
            "lon": card["dest_lon"],
            "mode": {"driving": "d", "walking": "w", "cycling": "b"}.get(str(card.get("mode")), "d"),
        },
        "telemetry": {
            "title": "Directions",
            "subtitle": card["destination"],
            "status": "ok",
            "metrics": [
                {"label": "ETA", "value": card["eta"]},
                {"label": "Duration", "value": card["duration"]},
                {"label": "Distance", "value": card["distance"]},
            ],
        },
    }

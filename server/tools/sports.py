"""Live ESPN public scoreboard tool with a 15 second cache and offline fallback."""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from server.config import Settings

logger = logging.getLogger("torva.sports")

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "sports",
        "description": (
            "Get live or recent sports scores from ESPN public scoreboards: nfl, nba, mlb, nhl, "
            "college-football, college-basketball, soccer, or epl. Optional team filter by name or abbreviation."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "league": {
                    "type": "string",
                    "description": "League: nfl, nba, mlb, nhl, college-football, college-basketball, soccer, epl.",
                    "default": "nfl",
                },
                "team": {
                    "type": "string",
                    "description": "Optional team name or abbreviation to filter, e.g. Jazz, Chiefs, BYU.",
                },
            },
            "additionalProperties": False,
        },
    },
}

_LEAGUES: dict[str, tuple[str, str]] = {
    "nfl": ("football", "nfl"),
    "nba": ("basketball", "nba"),
    "mlb": ("baseball", "mlb"),
    "nhl": ("hockey", "nhl"),
    "college-football": ("football", "college-football"),
    "cfb": ("football", "college-football"),
    "ncaaf": ("football", "college-football"),
    "college-basketball": ("basketball", "mens-college-basketball"),
    "cbb": ("basketball", "mens-college-basketball"),
    "ncaab": ("basketball", "mens-college-basketball"),
    "soccer": ("soccer", "usa.1"),
    "mls": ("soccer", "usa.1"),
    "epl": ("soccer", "eng.1"),
}

_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_CACHE_TTL = 15.0


def _team_obj(competitor: dict[str, Any]) -> dict[str, Any]:
    team = competitor.get("team") or {}
    return {
        "name": team.get("displayName") or team.get("name") or "Unknown",
        "abbreviation": team.get("abbreviation") or team.get("shortDisplayName") or "",
        "short_name": team.get("shortDisplayName") or team.get("name") or "",
        "color": "#" + str(team.get("color") or "7CC4FA").lstrip("#"),
        "logo": team.get("logo") or "",
        "score": competitor.get("score"),
    }


def _parse_event(event: dict[str, Any], league_label: str) -> dict[str, Any] | None:
    comps = event.get("competitions") or []
    if not comps:
        return None
    comp = comps[0] or {}
    competitors = comp.get("competitors") or []
    home = next((c for c in competitors if c.get("homeAway") == "home"), None)
    away = next((c for c in competitors if c.get("homeAway") == "away"), None)
    if home is None or away is None:
        if len(competitors) < 2:
            return None
        home, away = competitors[1], competitors[0]
    home_team = _team_obj(home)
    away_team = _team_obj(away)
    status = comp.get("status") or event.get("status") or {}
    st_type = status.get("type") or {}
    state = str(st_type.get("state") or "pre")
    completed = bool(st_type.get("completed")) or state == "post"
    period = status.get("period")
    clock = status.get("displayClock") or ""
    detail = st_type.get("detail") or status.get("summary") or st_type.get("description") or ""
    if completed:
        status_text = "final"
        detail = detail or "Final"
    elif state == "in":
        status_text = "live"
    else:
        status_text = "pre"
    card: dict[str, Any] = {
        "type": "sports",
        "sport": league_label,
        "league": league_label,
        "online": True,
        "home_team": home_team,
        "away_team": away_team,
        "home_score": home.get("score") if home.get("score") is not None else home_team.get("score", 0),
        "away_score": away.get("score") if away.get("score") is not None else away_team.get("score", 0),
        "status": status_text,
        "status_detail": detail,
        "complete": completed,
        "period": period,
        "clock": clock,
        "event_id": event.get("id"),
        "name": event.get("name") or f"{away_team['name']} at {home_team['name']}",
        "date": event.get("date"),
    }
    situation = comp.get("situation") or {}
    if situation:
        poss = situation.get("possession")
        poss_team = ""
        if poss:
            poss_str = str(poss)
            if poss_str == str(home.get("id")):
                poss_team = home_team["abbreviation"] or home_team["name"]
            elif poss_str == str(away.get("id")):
                poss_team = away_team["abbreviation"] or away_team["name"]
        desc = situation.get("downDistanceText") or situation.get("shortDownDistanceText") or ""
        yard = situation.get("yardLine")
        if yard is not None:
            desc = f"{desc} at the {yard} yard line".strip()
        if poss_team or desc:
            card["drive"] = {
                "team": poss_team,
                "description": desc or "Drive in progress",
                "possesssion": poss_team,
            }
    return card


def _pick_event(cards: list[dict[str, Any]], team: str | None) -> dict[str, Any] | None:
    if not cards:
        return None
    if team:
        q = team.strip().lower()
        matched = [
            c
            for c in cards
            if q in str(c["home_team"].get("name", "")).lower()
            or q in str(c["home_team"].get("abbreviation", "")).lower()
            or q in str(c["away_team"].get("name", "")).lower()
            or q in str(c["away_team"].get("abbreviation", "")).lower()
        ]
        if matched:
            cards = matched
    order = {"live": 0, "pre": 1, "final": 2}
    return sorted(cards, key=lambda c: order.get(c.get("status", "pre"), 3))[0]


async def _fetch_scoreboard(league: str, settings: Settings) -> dict[str, Any]:
    norm = (league or "nfl").strip().lower()
    sport, path = _LEAGUES.get(norm, _LEAGUES["nfl"])
    url = f"https://site.api.espn.com/apis/site/v2/sports/{sport}/{path}/scoreboard"
    async with httpx.AsyncClient(timeout=5.0, headers={"User-Agent": "TorvaAssistant/3.0"}) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        return resp.json()


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Fetch scoreboard, cache for 15s, and build a rich sports card."""
    league = str(args.get("league") or "nfl").strip().lower()
    team = str(args.get("team") or "").strip() or None
    now = time.time()
    cached = _CACHE.get(league)
    if cached and now - cached[0] < _CACHE_TTL:
        data = cached[1]
    else:
        try:
            data = await _fetch_scoreboard(league, settings)
            _CACHE[league] = (now, data)
        except Exception as exc:
            logger.debug("Sports fetch failed for %s: %s", league, exc)
            card = {
                "type": "sports",
                "league": league,
                "online": False,
                "error": "Sports scores need internet, which is currently unavailable.",
                "status_detail": "Offline",
            }
            return {
                "summary": "Sports scores need internet right now, but your local alarms and home controls still work.",
                "card": card,
                "data": {"online": False, "error": str(exc)},
            }

    league_name = str(data.get("leagues", [{}])[0].get("name") or league.upper()) if isinstance(data.get("leagues"), list) else league.upper()
    cards = []
    for event in data.get("events") or []:
        card = _parse_event(event, league_name)
        if card:
            cards.append(card)
    chosen = _pick_event(cards, team)
    if chosen is None:
        label = team or league_name
        return {
            "summary": f"No games found for {label} on the current scoreboard.",
            "card": {"type": "sports", "league": league_name, "online": True, "empty": True, "status_detail": "No games"},
            "data": {"games": [], "league": league},
        }
    home = chosen["home_team"]
    away = chosen["away_team"]
    status = chosen.get("status")
    if status == "final":
        summary = f"Final: {away['name']} {chosen['away_score']}, {home['name']} {chosen['home_score']}."
    elif status == "live":
        period = chosen.get("period")
        clock = chosen.get("clock") or ""
        extra = " ".join(str(x) for x in [f"Period {period}" if period else "", clock] if x)
        summary = f"{away['name']} {chosen['away_score']}, {home['name']} {chosen['home_score']}" + (f", {extra}." if extra else ".")
    else:
        detail = chosen.get("status_detail") or "Scheduled"
        summary = f"{away['name']} at {home['name']}: {detail}."
    return {
        "summary": summary,
        "card": chosen,
        "data": {"game": chosen, "league": league, "games_count": len(cards)},
        "telemetry": {
            "title": f"Sports · {league_name}",
            "subtitle": chosen.get("status_detail") or status,
            "status": "ok",
            "metrics": [
                {"label": away.get("abbreviation") or away.get("name"), "value": str(chosen["away_score"])},
                {"label": home.get("abbreviation") or home.get("name"), "value": str(chosen["home_score"])},
            ],
        },
    }

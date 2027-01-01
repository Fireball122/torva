"""Open-Meteo weather and forecast tool."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import date, datetime, timedelta
from typing import Any

import httpx

from server.config import LocationNotSet, Settings, home_location, load_runtime_config, place_search

logger = logging.getLogger("torva.weather")

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "weather",
        "description": (
            "Get current weather and a forecast up to ten days ahead for home "
            "(or a named location). Use for weather, temperature, rain, snow, wind, or forecast questions. "
            "For one later day pass day; for a stretch pass days. One call answers the question."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["current", "forecast"],
                    "default": "current",
                },
                "location": {
                    "type": "string",
                    "description": "Optional city/location; defaults to home.",
                },
                "day": {
                    "type": "string",
                    "description": "One day to report: tomorrow, a weekday, weekend, christmas, or a date as YYYY-MM-DD.",
                },
                "days": {"type": "integer", "minimum": 1, "maximum": 10, "description": "How many days to read out, from today."},
                "ask": {
                    "type": "string",
                    "enum": ["rain", "snow", "umbrella", "jacket", "wind", "uv", "air", "sunset", "sunrise"],
                    "description": "With day: answer yes or no first, when the sun sets or rises, the UV index (sunscreen), or the air quality.",
                },
            },
            "additionalProperties": False,
        },
    },
}

# WMO weather interpretation codes -> (label, icon, is_precip)
_WMO: dict[int, tuple[str, str]] = {
    0: ("Clear sky", "clear"),
    1: ("Mainly clear", "clear"),
    2: ("Partly cloudy", "partly-cloudy"),
    3: ("Overcast", "cloudy"),
    45: ("Fog", "fog"),
    48: ("Freezing fog", "fog"),
    51: ("Light drizzle", "drizzle"),
    53: ("Drizzle", "drizzle"),
    55: ("Heavy drizzle", "drizzle"),
    56: ("Freezing drizzle", "drizzle"),
    57: ("Freezing drizzle", "drizzle"),
    61: ("Light rain", "rain"),
    63: ("Rain", "rain"),
    65: ("Heavy rain", "rain"),
    66: ("Freezing rain", "rain"),
    67: ("Freezing rain", "rain"),
    71: ("Light snow", "snow"),
    73: ("Snow", "snow"),
    75: ("Heavy snow", "snow"),
    77: ("Snow grains", "snow"),
    80: ("Light showers", "rain"),
    81: ("Rain showers", "rain"),
    82: ("Heavy showers", "rain"),
    85: ("Snow showers", "snow"),
    86: ("Heavy snow showers", "snow"),
    95: ("Thunderstorm", "storm"),
    96: ("Thunderstorm with hail", "storm"),
    99: ("Thunderstorm with hail", "storm"),
}

FORECAST_DAYS = 10
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_HOLIDAYS = {"christmas eve": (12, 24), "christmas day": (12, 25), "christmas": (12, 25), "new year's eve": (12, 31),
             "new year's day": (1, 1), "new year's": (1, 1), "halloween": (10, 31), "valentine's day": (2, 14)}

_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_cache_lock = asyncio.Lock()
_STALE_OK_S = 3600.0  # an hour-old forecast beats "I could not reach the weather service"


def describe_code(code: int | None) -> tuple[str, str]:
    """Return (human condition, icon name) for a WMO weather code."""
    return _WMO.get(int(code or 0), ("Unknown", "clear"))


async def _geocode(location: str, cfg: dict[str, Any]) -> tuple[float, float, str]:
    key = location.strip().lower()
    if key in {"", "here", "home", "my location"}:
        return home_location(cfg)
    tools = cfg.get("tools", {}).get("weather", {})
    base = tools.get("nominatim_url", "https://nominatim.openstreetmap.org").rstrip("/")
    ua = tools.get("user_agent", "TorvaSmartDisplay/2.0")
    async with httpx.AsyncClient(timeout=6.0, headers={"User-Agent": ua}) as client:
        resp = await client.get(
            f"{base}/search",
            params=place_search(location, cfg),
        )
        resp.raise_for_status()
        results = resp.json()
    if not results:
        raise ValueError(f"Could not find location: {location}")
    top = results[0]
    label = str(top.get("display_name", location)).split(",")[0].strip()
    state = str(top.get("display_name", "")).split(",")
    if len(state) > 2:
        label = f"{label}, {state[2].strip()[:2]}"
    return float(top["lat"]), float(top["lon"]), label


def _clock(iso: str | None) -> str:
    if not iso:
        return ""
    try:
        hhmm = iso.split("T", 1)[1][:5]
        h, m = hhmm.split(":")
        hr = int(h)
        suffix = "AM" if hr < 12 else "PM"
        return f"{(hr % 12) or 12}:{m} {suffix}"
    except Exception:
        return iso


async def _air_answer(location: str) -> str:
    """The US air quality index now, in the words the EPA uses for it."""
    lat, lon, label = await _geocode(location, load_runtime_config())
    async with httpx.AsyncClient(timeout=8.0) as client:
        resp = await client.get(
            "https://air-quality-api.open-meteo.com/v1/air-quality", params={"latitude": lat, "longitude": lon, "current": "us_aqi"}
        )
        resp.raise_for_status()
    aqi = (resp.json().get("current") or {}).get("us_aqi")
    if aqi is None:
        return "There's no air quality reading right now."
    bands = ((50, "good"), (100, "moderate"), (150, "unhealthy for sensitive groups"), (200, "unhealthy"), (300, "very unhealthy"))
    word = next((w for most, w in bands if aqi <= most), "hazardous")
    return f"The air quality index in {label} is {round(aqi)}, which is {word}."


async def _forecast(params: dict[str, Any]) -> dict[str, Any]:
    """The raw forecast, asked for twice: the service drops the odd request and answers the next one."""
    async with httpx.AsyncClient(timeout=8.0, headers={"User-Agent": "TorvaSmartDisplay/2.0"}) as client:
        for last_try in (False, True):
            try:
                resp = await client.get("https://api.open-meteo.com/v1/forecast", params=params)
                resp.raise_for_status()
                return resp.json()
            except httpx.HTTPError as exc:
                if last_try:
                    raise
                logger.info("Weather service failed (%r); asking again", exc)
                await asyncio.sleep(0.5)
    raise AssertionError("unreachable")


async def fetch_weather(location: str = "", cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Fetch Open-Meteo current + hourly + 5-day forecast and build a card payload."""
    cfg = cfg or load_runtime_config()
    loc_cfg = cfg.get("location", {})
    cache_ttl = float(cfg.get("tools", {}).get("weather", {}).get("cache_seconds", 300))
    key = (location or loc_cfg.get("name") or "home").strip().lower()
    now = time.time()
    cached = _cache.get(key)
    if cached and now - cached[0] < cache_ttl:
        return cached[1]

    lat, lon, label = await _geocode(location, cfg)
    tz = "auto" if location else loc_cfg.get("timezone") or "auto"
    params = {
        "latitude": lat,
        "longitude": lon,
        "current": (
            "temperature_2m,relative_humidity_2m,apparent_temperature,is_day,"
            "precipitation,weather_code,cloud_cover,wind_speed_10m,wind_direction_10m,surface_pressure"
        ),
        "hourly": "temperature_2m,precipitation_probability,weather_code",
        "daily": (
            "weather_code,temperature_2m_max,temperature_2m_min,sunrise,sunset,"
            "precipitation_probability_max,wind_speed_10m_max,snowfall_sum,uv_index_max"
        ),
        "temperature_unit": "fahrenheit",
        "wind_speed_unit": "mph",
        "precipitation_unit": "inch",
        "timezone": tz,
        "forecast_days": FORECAST_DAYS,
    }
    try:
        raw = await _forecast(params)
    except httpx.HTTPError as exc:
        if cached is None or now - cached[0] > _STALE_OK_S or time.localtime(now).tm_yday != time.localtime(cached[0]).tm_yday:
            raise
        logger.warning("Weather service failed (%r); using the forecast from %d minutes ago", exc, (now - cached[0]) // 60)
        return cached[1]

    current = raw.get("current") or {}
    hourly = raw.get("hourly") or {}
    daily = raw.get("daily") or {}
    cond, icon = describe_code(current.get("weather_code"))

    # Locate the current hour in the hourly series.
    cur_time = str(current.get("time") or "")
    times: list[str] = list(hourly.get("time") or [])
    start_idx = 0
    for i, t in enumerate(times):
        if t >= cur_time[:13] + ":00":
            start_idx = i
            break
    hourly_out: list[dict[str, Any]] = []
    for offset in range(0, 12):
        idx = start_idx + offset
        if idx >= len(times):
            break
        h_cond, h_icon = describe_code((hourly.get("weather_code") or [])[idx])
        hourly_out.append(
            {
                "time": "Now" if offset == 0 else _clock(times[idx]),
                "temp": round(float((hourly.get("temperature_2m") or [])[idx])),
                "precip": int((hourly.get("precipitation_probability") or [])[idx] or 0),
                "icon": h_icon,
                "condition": h_cond,
            }
        )

    daily_out: list[dict[str, Any]] = []
    dates = daily.get("time") or []
    snowfall = daily.get("snowfall_sum") or []
    for i in range(min(FORECAST_DAYS, len(dates))):
        d_cond, d_icon = describe_code((daily.get("weather_code") or [])[i])
        daily_out.append(
            {
                "day": "Today" if i == 0 else _weekday(dates[i]),
                "date": dates[i],
                "high": round(float((daily.get("temperature_2m_max") or [])[i])),
                "low": round(float((daily.get("temperature_2m_min") or [])[i])),
                "icon": d_icon,
                "condition": d_cond,
                "precip": int((daily.get("precipitation_probability_max") or [])[i] or 0),
                "wind": round(float((daily.get("wind_speed_10m_max") or [])[i] or 0)),
                "uv": round(float(((daily.get("uv_index_max") or [])[i : i + 1] or [0])[0] or 0)),
                "sunrise": ((daily.get("sunrise") or [])[i : i + 1] or [""])[0],
                "sunset": ((daily.get("sunset") or [])[i : i + 1] or [""])[0],
                "snow_inches": round(float((snowfall[i] if i < len(snowfall) else 0) or 0), 1),
            }
        )

    high = daily_out[0]["high"] if daily_out else round(float(current.get("temperature_2m", 0)))
    low = daily_out[0]["low"] if daily_out else high
    precip = daily_out[0]["precip"] if daily_out else 0
    card: dict[str, Any] = {
        "type": "weather",
        "location": label,
        "temperature": round(float(current.get("temperature_2m", 0))),
        "unit": "F",
        "feels_like": round(float(current.get("apparent_temperature", current.get("temperature_2m", 0)))),
        "condition": cond,
        "icon": icon,
        "is_day": bool(current.get("is_day", 1)),
        "high": high,
        "low": low,
        "humidity": int(current.get("relative_humidity_2m") or 0),
        "wind_mph": round(float(current.get("wind_speed_10m") or 0)),
        "wind_dir": int(current.get("wind_direction_10m") or 0),
        "precip_chance": precip,
        "cloud_cover": int(current.get("cloud_cover") or 0),
        "sunrise": _clock((daily.get("sunrise") or [""])[0]),
        "sunset": _clock((daily.get("sunset") or [""])[0]),
        "hourly": hourly_out,
        "daily": daily_out,
        "updated": now,
    }
    _cache[key] = (now, card)
    return card


def _weekday(date_str: str) -> str:
    try:
        return date.fromisoformat(date_str).strftime("%a")
    except Exception:
        return date_str


_NOT_A_PLACE = {
    "today", "tomorrow", "tonight", "now", "right now", "outside", "this week", "this weekend", "the weekend",
    "this morning", "this afternoon", "this evening", "the morning", "the afternoon", "the evening", "next week",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
}


def day_wanted(spoken: str, today: date) -> tuple[date, str] | None:
    """The date a spoken day means, and how to say it; None when it is not a day."""
    s = " ".join(spoken.lower().replace("\u2019", "'").split())
    s = re.sub(r"^(?:on |this |next |the )+", "", s)
    if s in {"today", "tonight"}:
        return today, "Today"
    if s == "tomorrow":
        return today + timedelta(days=1), "Tomorrow"
    if s in _WEEKDAYS:
        when = today + timedelta(days=(_WEEKDAYS.index(s) - today.weekday()) % 7)
        return when, s.title()
    if s in _HOLIDAYS:
        month, day = _HOLIDAYS[s]
        when = date(today.year, month, day)
        name = "Christmas Day" if s == "christmas" else s.title().replace("'S", "'s")
        return (when if when >= today else when.replace(year=today.year + 1)), name
    try:
        when = date.fromisoformat(s)
    except ValueError:
        return None
    return when, f"{when.strftime('%A, %B')} {when.day}"


def _wet_word(d: dict[str, Any]) -> str:
    """What would fall that day. The daily icon can say overcast while the chance is high, so go by the temperature too."""
    if d["icon"] == "snow" or d["high"] <= 33:
        return "snow"
    return "rain or snow" if d["low"] <= 32 and d["high"] <= 42 else "rain"


def _say_day(name: str, d: dict[str, Any]) -> str:
    rain = f", {d['precip']} percent chance of {_wet_word(d)}" if d["precip"] >= 20 else ""
    return f"{name}: {d['condition'].lower()}, high {d['high']}, low {d['low']}{rain}."


def _snow_answer(name: str, d: dict[str, Any]) -> str:
    inches = float(d.get("snow_inches") or 0)
    if inches >= 0.1:
        amount = "under an inch" if inches < 1 else f"about {round(inches)} inch{'' if round(inches) == 1 else 'es'}"
        return f"It looks like it. {name} has {amount} of snow in the forecast, high {d['high']}, low {d['low']}."
    if d["icon"] == "snow" or (d["precip"] >= 40 and d["low"] <= 32):
        return f"Maybe. {name} has a {d['precip']} percent chance of {_wet_word(d)}, high {d['high']}, low {d['low']}."
    return f"No fresh snow in the forecast. {_say_day(name, d)}"


def _advice(ask: str, name: str, d: dict[str, Any], card: dict[str, Any]) -> str:
    """ "Do I need an umbrella / a jacket", "will it rain": yes, maybe or no first, then the day."""
    wet = _wet_word(d)
    if ask == "jacket":
        # Evenings and mornings are what a jacket is for, so the day's low counts, but less than the high.
        cold = card.get("temperature") if name == "Today" else None
        coolest = d["high"] if cold is None else min(d["high"], cold)
        lead = "Yes, take one." if coolest <= 60 else "Maybe for the evening." if d["low"] <= 52 else "You won't need one."
        if d["precip"] >= 50 and coolest > 60:
            lead = f"Take something for the {wet}."
        return f"{lead} {_say_day(name, d)}"
    if ask == "uv" and name == "Today" and d.get("sunset") and datetime.fromisoformat(str(d["sunset"])) < datetime.now():
        return f"The sun is down, so no sunscreen needed. The UV index peaked at {d['uv']} today."
    if ask == "uv":
        uv = d["uv"]
        need = "low, so you won't need sunscreen" if uv < 3 else "moderate, so sunscreen is a good idea" if uv < 6 else "high, so wear sunscreen"
        return f"The UV index peaks at {uv} {name.lower() if name in {'Today', 'Tomorrow'} else 'on ' + name}, which is {need}."
    if ask == "wind":
        lead = "Yes" if d["wind"] >= 20 else "A little" if d["wind"] >= 12 else "No"
        return f"{lead}, winds up to {d['wind']} miles an hour{'' if name == 'Today' else ' ' + name.lower() if name == 'Tomorrow' else ' on ' + name}."
    if ask == "snow":
        return _snow_answer(name, d)
    if d["precip"] >= 50:
        return f"{'Yes, take an umbrella.' if ask == 'umbrella' else 'Probably, yes.'} {_say_day(name, d)}"
    if d["precip"] >= 25:
        return f"Maybe. {_say_day(name, d)}"
    chance = f" Only a {d['precip']} percent chance of {wet}" if d["precip"] else f" No {wet} in the forecast"
    return f"{'No, you can leave it.' if ask == 'umbrella' else 'It does not look like it.'}{chance} {name.lower() if name in {'Today', 'Tomorrow'} else 'on ' + name}."


def _sun_answer(ask: str, name: str, d: dict[str, Any], tomorrow: dict[str, Any] | None) -> str:
    """"When is sunset": the time, in the past tense once it has happened. A sunrise that is over means the next one."""
    when = str(d.get(ask) or "")
    if not when:
        return f"The forecast doesn't say when {ask} is."
    over = name == "Today" and datetime.fromisoformat(when) < datetime.now()
    if ask == "sunrise":
        if over and tomorrow and tomorrow.get(ask):
            when, name = str(tomorrow[ask]), "Tomorrow"
        return f"The sun comes up at {_clock(when)}{'' if name == 'Today' else ' tomorrow'}."
    return f"The sun {'set' if over else 'sets'} at {_clock(when)}{'' if name == 'Today' else ' tomorrow'}."


def forecast_summary(card: dict[str, Any], args: dict[str, Any], today: date) -> str | None:
    """Words for one later day or a run of days; None when neither was asked for."""
    daily = card.get("daily") or []
    if not daily:
        return None
    ask = str(args.get("ask") or "")
    if re.fullmatch(r"(?:this |the )?weekend", str(args.get("day") or "").strip().lower()):
        ahead = [(date.fromisoformat(d["date"]), d) for d in daily[: 7 - today.weekday()]]  # on a Sunday only today is left
        named = [("Today" if when == today else when.strftime("%A"), d) for when, d in ahead if when.weekday() >= 5]
        if ask and named:
            return _advice(ask, *max(named, key=lambda n: n[1]["precip"]), card)
        return " ".join(_say_day(n, d) for n, d in named) or None
    wanted = day_wanted(str(args.get("day") or ""), today)
    if wanted is not None:
        when, name = wanted
        found = next((d for d in daily if d.get("date") == when.isoformat()), None)
        if found is None:
            last = date.fromisoformat(daily[-1]["date"])
            return f"The forecast only reaches {last.strftime('%A, %B')} {last.day}, so I can't see {name} yet."
        if ask in {"sunset", "sunrise"}:
            return _sun_answer(ask, name, found, daily[1] if len(daily) > 1 else None)
        if ask:
            return _advice(str(args["ask"]), name, found, card)
        return _snow_answer(name, found) if args.get("snow") else _say_day(name, found)
    try:
        days = max(0, min(FORECAST_DAYS, int(args.get("days") or 0)))
    except (TypeError, ValueError):
        days = 0
    if not days:
        return None
    names = ["Today", "Tomorrow"] + [date.fromisoformat(d["date"]).strftime("%A") for d in daily[2:]]
    if days <= 3:
        return " ".join(_say_day(n, d) for n, d in list(zip(names, daily))[:days])
    span = daily[:days]  # a whole week read out day by day is a lecture: the range, then what stands out
    wet = [(n if n[-3:] == "day" and n != "Today" else n.lower(), _wet_word(d)) for n, d in zip(names, span) if d["precip"] >= 40]
    text = f"Over the next {len(span)} days, highs from {min(d['high'] for d in span)} to {max(d['high'] for d in span)}, lows down to {min(d['low'] for d in span)}."
    if wet:
        kinds = {kind for _n, kind in wet}
        kind = kinds.pop() if len(kinds) == 1 else "rain or snow"
        days_named = [n for n, _kind in wet]
        when = ", ".join(days_named[:-1]) + " and " + days_named[-1] if len(wet) > 1 else days_named[0]
        return f"{text} {kind.capitalize()} is likely {when}."
    return f"{text} No rain or snow to speak of."


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Execute weather lookup and return summary + rich card."""
    location = str(args.get("location") or "")
    if location.strip().lower() in _NOT_A_PLACE:
        location = ""  # "weather for tomorrow" would otherwise geocode "tomorrow" to some town
    try:
        card = await fetch_weather(location)
    except Exception as exc:
        reason = (
            f"{exc}."
            if isinstance(exc, LocationNotSet)
            else f"I couldn't find a place called {location}."
            if isinstance(exc, ValueError)
            else "I could not reach the weather service."
        )
        return {
            "summary": reason,
            "telemetry": {
                "title": "Weather",
                "subtitle": "Unavailable",
                "status": "offline",
                "metrics": [{"label": "Error", "value": str(exc)[:48]}],
            },
            "card": {
                "type": "weather",
                "location": location or "Home",
                "condition": "Unavailable",
                "icon": "cloudy",
                "temperature": None,
                "unit": "F",
                "daily": [],
                "hourly": [],
                "error": str(exc),
            },
        }

    air = ""
    if args.get("ask") == "air":
        try:
            air = await _air_answer(location)
            if str(args.get("day") or "today") not in {"today", "now", "tonight"}:
                air = f"I can only check the air as it is now. {air}"
        except httpx.HTTPError as exc:
            logger.warning("Air quality lookup failed: %r", exc)
            air = "I could not reach the air quality service."
    # The days are the place's own days; the card's first entry is always its today.
    today = date.fromisoformat(card["daily"][0]["date"]) if card.get("daily") else date.today()
    asked = forecast_summary(card, args, today)
    if asked is not None or args.get("action") == "forecast":
        card = {**card, "view": "days"}
    forecast_bit = ""
    if len(card.get("daily") or []) >= 2:
        tomorrow = card["daily"][1]
        forecast_bit = f" Tomorrow: {tomorrow['condition']}, high {tomorrow['high']}, low {tomorrow['low']}."
    summary = (
        f"It's {card['temperature']} degrees and {card['condition'].lower()} in {card['location']}. "
        f"Today's high is {card['high']} with a low of {card['low']} and a {card['precip_chance']} percent chance of precipitation."
        f"{forecast_bit}"
    )
    return {
        "summary": air or asked or summary,
        "card": card,
        "data": card,
        "telemetry": {
            "title": "Weather",
            "subtitle": card["location"],
            "status": "ok",
            "metrics": [
                {"label": "Now", "value": f"{card['temperature']}{card['unit']}"},
                {"label": "High / Low", "value": f"{card['high']} / {card['low']}"},
                {"label": "Condition", "value": card["condition"]},
            ],
        },
    }

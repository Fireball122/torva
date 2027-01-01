"""Persistent timers and alarms tool (SQLite + in-memory, synced with Android)."""

from __future__ import annotations

import logging
import re
import time
from datetime import date, datetime
from datetime import time as dtime
from typing import Any

import httpx

from server import jellyfin_media
from server.config import Settings, config_data_dir
from server.timers import (
    DAYS_SCHEMA,
    MAX_TIMER_SECONDS,
    TimerManager,
    alarms_spoken,
    day_numbers,
    format_duration,
    named_entry,
    repeat_words,
    timer_card,
)

logger = logging.getLogger("torva.timers")

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "timers",
        "description": (
            "Manage countdown timers and alarm-clock alarms. Actions: list, list_alarms (times of every alarm), "
            "set_timer, cancel, extend (seconds, negative takes time off), pause, resume, restart (a timer; label or "
            "cancel_id when there are several), "
            "set_alarm, cancel_alarm (hour and minute of the one meant, or all), "
            "skip_alarm (a repeating alarm sits out its next ring), snooze (cancel_id, seconds), dismiss (cancel_id), "
            "missed (alarms or timers that went off while the server was down). "
            "An alarm with a song plays it and then keeps playing similar music until turned off (media_query "
            "\"music\" when no song was named). While an alarm rings, saying stop snoozes it and saying cancel or turn it "
            "off ends it: both are built in, so never create a routine or cancel an alarm to set that up. "
            "set_alarm supports hour, minute, repeat_daily, days (repeat on some days), date (one named day), and rich "
            "alarm settings in one call: "
            "volume_level (1-10), ascending (bool), ascending_start, ascending_max, ascending_step_sec, "
            "media_type (tone|jellyfin_item|jellyfin_playlist), media_item_id (exact Jellyfin item_id from "
            "media_grabber or music search), media_title, media_query (resolved to best Jellyfin match immediately), "
            "and optional label. To change an alarm that is already set (time, AM to PM, volume or song) use "
            "update_alarm with only the new values; do not set a second one."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "list",
                        "list_alarms",
                        "set_timer",
                        "cancel",
                        "extend",
                        "pause",
                        "resume",
                        "restart",
                        "set_alarm",
                        "update_alarm",
                        "cancel_alarm",
                        "skip_alarm",
                        "snooze",
                        "dismiss",
                        "missed",
                    ],
                },
                "duration_seconds": {"type": "integer", "description": "Timer duration in seconds."},
                "label": {"type": "string", "description": "Timer or alarm label."},
                "cancel_id": {"type": "string", "description": "Timer/alarm ID to cancel, snooze, or dismiss."},
                "hour": {"type": "integer", "description": "Alarm hour (0-23)."},
                "minute": {"type": "integer", "description": "Alarm minute (0-59)."},
                "repeat_daily": {"type": "boolean", "description": "Repeat alarm every day."},
                "days": {**DAYS_SCHEMA, "description": "Days a repeating alarm rings."},
                "date": {"type": "string", "description": "YYYY-MM-DD for an alarm on one later day."},
                "all": {"type": "boolean", "description": "cancel_alarm: true only when every alarm should go."},
                "seconds": {"type": "integer", "description": "Snooze duration, or time to add to a timer, in seconds."},
                "volume_level": {"type": "integer", "minimum": 1, "maximum": 10, "description": "Per-alarm volume level 1-10."},
                "ascending": {"type": "boolean", "description": "Ramp alarm volume up gradually."},
                "ascending_start": {"type": "integer", "minimum": 1, "maximum": 10, "description": "Starting volume level 1-10 for ascending alarm (default 2)."},
                "ascending_max": {"type": "integer", "minimum": 1, "maximum": 10, "description": "Maximum volume level 1-10 for ascending alarm (default 9)."},
                "ascending_step_sec": {"type": "integer", "description": "Seconds between ascending volume steps (default 60)."},
                "media_type": {
                    "type": "string",
                    "enum": ["tone", "jellyfin_item", "jellyfin_playlist"],
                    "description": "Alarm sound source: local tone or a Jellyfin track/playlist.",
                },
                "media_item_id": {"type": "string", "description": "Exact Jellyfin audio item_id (from media_grabber or music)."},
                "media_title": {"type": "string", "description": "Track title for display."},
                "media_query": {"type": "string", "description": "Song/artist query; Torva resolves the best Jellyfin item_id immediately."},
                "playlist_name": {"type": "string", "description": "Optional Jellyfin playlist name for media_query."},
            },
            "additionalProperties": False,
        },
    },
}

_manager: TimerManager | None = None
_snooze_tasks: dict[str, Any] = {}


def _as_int(value: Any, default: int) -> int:
    """Int from a model-supplied argument ("10", 10.0, None); the default when it is not a usable number."""
    if isinstance(value, bool) or value is None or value == "":
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default


def register_manager(manager: TimerManager) -> None:
    """Bind the shared runtime TimerManager so tool calls and WS sessions share state."""
    global _manager
    _manager = manager


def get_manager(settings: Settings | None = None) -> TimerManager:
    """Return the registered manager, or lazily create a persistent fallback."""
    global _manager
    if _manager is None:
        import sys

        db_path = None
        if settings is not None and "pytest" not in sys.modules:
            db_path = config_data_dir() / "timers.db"
        _manager = TimerManager(db_path=db_path)
    return _manager


# "Wake me with music" names no song: any track will do, the display keeps playing more after it.
_ANY_MUSIC_RE = re.compile(r"(?:(?:play )?(?:some |my |any |random )?(?:music|songs?)|something(?: random)?|anything|random)", re.I)


async def _random_track(settings: Settings) -> dict[str, str]:
    from server.tools import music

    base, key = music._cfg(settings)
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            for item in await jellyfin_media.default_mix(client, base, music._headers(key)):
                track = jellyfin_media.playable(item)
                return {"item_id": track["id"], "title": track["title"], "artist": track["artist"]}
    except httpx.HTTPError as exc:
        logger.warning("random alarm track failed: %r", exc)
    return {}


async def _build_media(args: dict[str, Any], settings: Settings) -> dict[str, Any] | None:
    """Resolve alarm media arguments into a media dict with cache_url when possible."""
    media_type = str(args.get("media_type") or "").strip().lower()
    item_id = str(args.get("media_item_id") or args.get("item_id") or "").strip()
    query = str(args.get("media_query") or args.get("track") or args.get("song") or "").strip()
    title = str(args.get("media_title") or "").strip()
    if not media_type and not item_id and not query:
        return None
    if media_type not in {"tone", "jellyfin_item", "jellyfin_playlist"}:
        media_type = "jellyfin_item" if (query or item_id) else "tone"
    if media_type == "tone":
        return {"type": "tone"}
    media: dict[str, Any] = {"type": media_type}
    if item_id:
        media["item_id"] = item_id
    if title:
        media["title"] = title
    if query:
        media["query"] = query
    if not item_id and (_ANY_MUSIC_RE.fullmatch(query) if query else not title):
        if track := await _random_track(settings):
            media.update(track)
    elif not item_id and query:
        try:
            from server.tools.media_grabber import resolve_jellyfin_track

            resolved = await resolve_jellyfin_track(query, settings)
            if resolved and resolved.get("item_id"):
                media["item_id"] = str(resolved["item_id"])
                media["title"] = str(resolved.get("title") or title or query)
                media["artist"] = str(resolved.get("artist") or "")
        except Exception as exc:
            logger.warning("could not look up alarm music %r: %r", query, exc)
    if media.get("item_id"):
        media["cache_url"] = f"/api/music/cache/{media['item_id']}"
    return media


def _media_summary(media: dict[str, Any] | None) -> str:
    if not isinstance(media, dict) or media.get("type") == "tone":
        return ""
    label = str(media.get("title") or media.get("query") or "").strip()
    if not media.get("item_id"):
        return ", playing the alarm tone because I couldn't find that music"
    if label:
        return f", playing {label}"
    return ""


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Execute a timers/alarms action and return summary plus rich card."""
    mgr = get_manager(settings)
    action = str(args.get("action") or "list")

    if action == "set_timer":
        duration = _as_int(args.get("duration_seconds"), 0)
        if duration <= 0:
            return {
                "summary": "How long should the timer be for?",
                "card": timer_card(mgr),
            }
        if duration > MAX_TIMER_SECONDS:
            return {
                "summary": f"That's too long for a timer. I can do up to {MAX_TIMER_SECONDS // 86400} days.",
                "card": timer_card(mgr),
            }
        label = str(args.get("label") or "Timer").strip() or "Timer"
        entry = await mgr.add_timer(duration, label=label)
        prefix = f"{entry.label} timer" if entry.label != "Timer" else "Timer"
        summary = f"{prefix} set for {format_duration(duration)}."
        return {
            "summary": summary,
            "card": timer_card(mgr),
            "telemetry": _telemetry(mgr),
            "data": {"timer": entry.to_dict()},
        }

    if action == "set_alarm":
        hour = _as_int(args.get("hour"), -1)
        minute = _as_int(args.get("minute"), 0)
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return {"summary": "What time should I set the alarm for?"}
        on = None
        if args.get("date"):
            try:
                on = date.fromisoformat(str(args["date"])[:10])
            except ValueError:
                return {"summary": "Which day should the alarm be for?"}
            if datetime.combine(on, dtime(hour, minute), tzinfo=mgr.tz).timestamp() <= time.time():
                return {"summary": "That time has already passed. When should the alarm go off?"}
        raw_days = args.get("days")
        days = [d for d in (_as_int(x, -1) for x in day_numbers(raw_days)) if 0 <= d <= 6] if isinstance(raw_days, list) else None
        media = await _build_media(args, settings)
        volume_level = args.get("volume_level")
        if volume_level is not None:
            try:
                volume_level = max(1, min(10, int(volume_level)))
            except (TypeError, ValueError):
                volume_level = None
        entry = await mgr.add_alarm(
            hour,
            minute,
            label=str(args.get("label") or ""),
            repeat_daily=bool(args.get("repeat_daily")),
            volume_level=volume_level,
            ascending=bool(args.get("ascending")),
            ascending_start=_as_int(args.get("ascending_start"), 2) or 2,
            ascending_max=_as_int(args.get("ascending_max"), 9) or 9,
            ascending_step_sec=_as_int(args.get("ascending_step_sec"), 60) or 60,
            media=media,
            days=days or None,
            on=on,
        )
        display_h = hour % 12 or 12
        suffix = "PM" if hour >= 12 else "AM"
        when = f" {repeat_words(entry)}" if entry.repeat_daily else f" on {on:%A, %B} {on.day}" if on else ""
        bits = [f"Alarm set for {display_h}:{minute:02d} {suffix}{when}"]
        if entry.ascending:
            bits.append(f"with volume ascending from {entry.ascending_start} to {entry.ascending_max}")
        elif entry.volume_level is not None:
            bits.append(f"at volume {entry.volume_level}")
        media_text = _media_summary(entry.media)
        if media_text:
            bits.append(media_text.lstrip(", "))
        summary = ", ".join(bits).replace(", with ", " with ").replace(", at ", " at ").replace(", playing ", " playing ") + "."
        if entry.media and entry.media.get("query") and not entry.media.get("item_id"):
            summary += f" I couldn't find \u201c{entry.media['query']}\u201d in your music, so it will play the alarm tone."
        return {
            "summary": summary,
            "data": {"alarm": entry.to_dict()},
        }

    if action == "update_alarm":
        hour = args.get("hour")
        volume_level = args.get("volume_level")
        media = await _build_media(args, settings)
        entry = await mgr.update_alarm(
            str(args.get("cancel_id") or "") or None,
            hour=None if hour is None else _as_int(hour, 0),
            minute=_as_int(args.get("minute"), 0),
            volume_level=None if volume_level is None else _as_int(volume_level, 5),
            media=media,
        )
        if entry is None:
            return {"summary": "You don't have an alarm to change."}
        wall = entry.wall_hhmm or ""
        at = f"{int(wall[:2]) % 12 or 12}:{wall[3:]} {'PM' if int(wall[:2]) >= 12 else 'AM'} " if wall else ""
        volume = f" at volume {entry.volume_level} of 10" if entry.volume_level is not None else ""
        song = _media_summary(entry.media).replace(",", " and", 1) if entry.media else ""
        return {"summary": f"Your {at}alarm is now set{volume}{song}.", "data": {"alarm": entry.to_dict()}}

    if action == "cancel":
        cancel_id = str(args.get("cancel_id") or "")
        if cancel_id:
            # An id that no longer exists must not fall back to "the newest timer": that cancels the wrong one.
            removed = await mgr.cancel_by_id(cancel_id)
        else:
            label_q = str(args.get("label") or "").strip() or None
            matches = await mgr.cancel_matching(kind=None, label_query=label_q)
            removed = matches[0] if matches else None
        if removed is None:
            return {"summary": "I could not find that timer.", "card": timer_card(mgr)}
        return {
            "summary": f"Cancelled your {named_entry(removed)}.",
            "card": timer_card(mgr),
            "telemetry": _telemetry(mgr),
        }

    if action == "cancel_alarm":
        label_q = str(args.get("label") or "").strip() or None
        cancel_id = str(args.get("cancel_id") or "")
        # "Cancel the alarm" while one is ringing means that one, never tomorrow's copy of a repeating alarm.
        if args.get("hour") is None and not args.get("all") and not label_q and mgr.ringing("alarm", cancel_id or None):
            await mgr.dismiss_ringing("alarm", cancel_id or None)
            return {"summary": "Alarm off."}
        if cancel_id:
            count = 1 if await mgr.cancel_by_id(cancel_id) else 0
        elif args.get("hour") is not None:
            matches = mgr.alarms_at(_as_int(args["hour"], -1), _as_int(args.get("minute"), 0))
            for entry in matches:
                await mgr.cancel_by_id(entry.id)
            count = len(matches)
        elif label_q or args.get("all") or len(mgr.list_active("alarm")) == 1:
            count = len(await mgr.cancel_matching(kind="alarm", label_query=label_q, cancel_all=not label_q))
        elif mgr.list_active("alarm"):  # several, and none was named: wiping them all is never the safe guess
            return {"summary": f"{alarms_spoken(mgr)} Which one should I cancel?"}
        else:
            count = 0
        if count:
            return {"summary": f"Cancelled {count} alarm{'s' if count != 1 else ''}."}
        return {"summary": f"I don't see that alarm. {alarms_spoken(mgr)}" if mgr.list_active("alarm") else "You have no alarms set."}

    if action == "skip_alarm":
        cancel_id, alarms = str(args.get("cancel_id") or ""), mgr.list_active("alarm")
        if args.get("hour") is not None:
            alarms = [e.to_dict() for e in mgr.alarms_at(_as_int(args["hour"], -1), _as_int(args.get("minute"), 0))]
        target = next((a for a in alarms if a["id"] == cancel_id), None) if cancel_id else (alarms[0] if len(alarms) == 1 else None)
        if target is None:
            return {"summary": f"{alarms_spoken(mgr)}{' Which one should I skip?' if alarms else ''}"}
        entry = await mgr.skip_next(target["id"])
        if entry is None:
            return {"summary": "That alarm only rings once, so there is nothing to skip. I can cancel it."}
        back = datetime.fromtimestamp(entry.fire_at, mgr.tz)
        return {"summary": f"Skipping it once. It's back on {back:%A}.", "data": {"alarm": entry.to_dict()}}

    if action in {"extend", "pause", "resume", "restart"}:
        cancel_id, label_q = str(args.get("cancel_id") or ""), str(args.get("label") or "").strip().lower()
        pool = [t for t in mgr.list_active("timer") if (t["id"] == cancel_id if cancel_id else label_q in str(t["label"]).lower())]
        if action == "resume" and not cancel_id:
            pool = [t for t in pool if t["paused"]] or pool
        if not pool:
            return {"summary": "I could not find that timer.", "card": timer_card(mgr)}
        try:
            timer_id = str(pool[0]["id"])
            entry = await (mgr.extend(timer_id, _as_int(args.get("seconds"), 60)) if action == "extend" else getattr(mgr, action)(timer_id))
        except ValueError as exc:
            return {"summary": str(exc), "card": timer_card(mgr)}
        if entry is None:
            return {"summary": "That timer just finished.", "card": timer_card(mgr)}
        left = format_duration(entry.remaining_seconds())
        state = {"extend": f"{left} left.", "pause": f"Paused with {left} left.", "resume": f"Running again, {left} left.",
                 "restart": f"Started over, {left} left."}[action]
        return {"summary": state, "card": timer_card(mgr), "telemetry": _telemetry(mgr), "data": {"timer": entry.to_dict()}}

    if action == "snooze":
        seconds = min(max(_as_int(args.get("seconds"), 300), 1), MAX_TIMER_SECONDS)
        cancel_id = str(args.get("cancel_id") or "")
        if cancel_id:
            await mgr.cancel_by_id(cancel_id)
        ringing_id = cancel_id if cancel_id and mgr.ringing(entry_id=cancel_id) else None
        entry = await mgr.snooze_ringing(seconds, ringing_id) or await mgr.add_timer(seconds, label="Snooze")
        return {
            "summary": f"Snoozed for {format_duration(seconds)}.",
            "card": timer_card(mgr),
            "telemetry": _telemetry(mgr),
            "data": {"timer": entry.to_dict(), "replaced": cancel_id or None},
        }

    if action == "dismiss":
        cancel_id = str(args.get("cancel_id") or "")
        removed = await mgr.cancel_by_id(cancel_id) if cancel_id else None
        if not (cancel_id and await mgr.dismiss_ringing(entry_id=cancel_id)):
            await mgr.dismiss_ringing()
        return {
            "summary": "Dismissed." if not removed else f"Dismissed your {removed.label} {removed.kind}.",
            "card": timer_card(mgr),
            "telemetry": _telemetry(mgr),
        }

    if action == "list_alarms":
        result: dict[str, Any] = {"summary": alarms_spoken(mgr, others=bool(args.get("others")))}
        if args.get("show"):
            result["card"] = timer_card(mgr)
        return result

    if action == "missed":
        items = mgr.recent_missed()
        return {
            "summary": mgr.describe_missed(items) if items else "Nothing missed. I was on the job the whole time.",
            "card": timer_card(mgr),
            "telemetry": _telemetry(mgr),
            "data": {"missed": items},
        }

    active = mgr.list_active()
    if not active:
        summary = "You have no active timers or alarms."
    else:
        first = active[0]
        summary = (
            f"You have {len(active)} active. The next is your {first['label']} "
            f"{first['kind']} with {format_duration(first['remaining_seconds'])} left."
        )
    return {"summary": summary, "card": timer_card(mgr), "telemetry": _telemetry(mgr)}


def _telemetry(mgr: TimerManager) -> dict[str, Any]:
    active = mgr.list_active()
    return {
        "title": "Timers and Alarms",
        "subtitle": f"{len(active)} active",
        "status": "ok" if active else "idle",
        "metrics": [
            {"label": t["label"], "value": format_duration(t["remaining_seconds"])}
            for t in active[:5]
        ]
        or [{"label": "Active", "value": "None"}],
    }

"""On-device playback: the Echo Show plays Jellyfin media itself.

Jellyfin's remote-control API can only drive *other* Jellyfin players, and none of them are always
on. Here the server owns the queue and tells the display's WebView what to load; the WebView
reports its state back (`player_state`) and says when an item ended so the next one can start.
Frames to the display are `{"type": "player", "op": ..., ...}`.
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Any, Awaitable, Callable

from server.ui_bus import CURRENT_DEVICE

logger = logging.getLogger("torva.player")

Sender = Callable[[dict[str, Any]], Awaitable[None]]
# (event, data, device_id): event is a player op sent to the display ("load", "pause", "stop", ...) or "state" for
# a report from it; device_id is the display the frame is about, None when unknown.
Observer = Callable[[str, dict[str, Any], "str | None"], None]

# Restart the current track instead of going back when more than this far in.
_RESTART_AFTER_S = 5.0
# Most items one "add to the queue" request may append, so a runaway artist expansion cannot flood it.
MAX_QUEUE_ITEMS = 500
REPEAT_MODES = ("off", "one", "all")


class LocalPlayer:
    """Queue + transport state for the display's built-in player."""

    def __init__(self) -> None:
        self._send: Sender | None = None
        self.queue: list[dict[str, Any]] = []
        self.index = -1
        self.status = "idle"  # idle | loading | playing | paused
        self.position = 0.0
        self.duration = 0.0
        self.error = ""
        self.updated = 0.0
        self._stopped_at = 0.0
        # The last item that started, kept across stop so "play it again" has something to mean.
        self.last_item: dict[str, Any] | None = None
        self.volume = 1.0  # last level sent to the display (its own ducking is on top of this)
        self.repeat = "off"  # off | one (the current track again) | all (wrap to the first when the queue ends)
        self.observers: dict[str, Observer] = {}  # keyed so a re-created app replaces, not stacks, its observer

    # -- wiring ---------------------------------------------------------------------------------
    def attach(self, sender: Sender) -> None:
        self._send = sender

    def _notify(self, event: str, data: dict[str, Any], device_id: Any = None) -> None:
        if device_id is None:
            device_id = CURRENT_DEVICE.get()
        device = device_id if isinstance(device_id, str) and device_id else None
        for name, observer in list(self.observers.items()):
            try:
                observer(event, data, device)
            except Exception:
                logger.exception("player observer %s failed on %s", name, event)

    async def _emit(self, op: str, **payload: Any) -> bool:
        if self._send is None:
            return False
        self._notify(op, payload)
        await self._send({"type": "player", "op": op, **payload})
        return True

    # -- state ----------------------------------------------------------------------------------
    @property
    def current(self) -> dict[str, Any] | None:
        if 0 <= self.index < len(self.queue):
            return self.queue[self.index]
        return None

    @property
    def active(self) -> bool:
        """True while something is loaded (playing, paused, or starting)."""
        return self.current is not None and self.status != "idle"

    def snapshot(self) -> dict[str, Any]:
        item = self.current
        return {
            "status": self.status,
            "title": (item or {}).get("title", ""),
            "kind": (item or {}).get("kind", ""),
            "index": self.index,
            "queue_len": len(self.queue),
            "position": self.position,
            "duration": self.duration,
        }

    def card(self) -> dict[str, Any]:
        """A `music` card (the UI's existing now-playing renderer) for the current item."""
        item = self.current
        if not item:
            return {
                "type": "music", "source": "Jellyfin", "online": True, "playing": False, "paused": False,
                "title": "Nothing playing", "artist": "This display", "album": "", "progress": 0.0,
                "position_seconds": 0, "duration_seconds": 0, "art_url": "", "queue": [], "updated": time.time(),
            }
        if item.get("kind") == "sound":
            from server import sounds

            return sounds.card()
        duration = self.duration or float(item.get("duration") or 0)
        return {
            "type": "music",
            "source": "Jellyfin",
            "online": True,
            "playing": True,
            "paused": self.status == "paused",
            "title": item.get("title") or "Unknown",
            "artist": item.get("artist") or ("Video" if item.get("kind") == "video" else ""),
            "album": item.get("album") or "",
            "item_id": item.get("id"),
            "device": "this display",
            "progress": round(self.position / duration, 3) if duration > 0 else 0.0,
            "position_seconds": round(self.position, 1),
            "duration_seconds": round(duration, 1),
            "art_url": item.get("art_url") or "",
            "queue": [
                {"id": q.get("id"), "title": q.get("title") or "Unknown", "artist": q.get("artist") or ""}
                for q in self.queue[self.index : self.index + 8]
            ],
            "updated": time.time(),
        }

    # -- queue ----------------------------------------------------------------------------------
    def upcoming(self, limit: int = 5) -> list[dict[str, Any]]:
        """The items after the current one, in play order."""
        if self.current is None:
            return []
        return self.queue[self.index + 1 : self.index + 1 + max(0, limit)]

    def enqueue(self, items: list[dict[str, Any]], play_next: bool = False) -> int:
        """Add items after the current one (`play_next`) or at the end. Returns how many were added, 0 when idle."""
        if self.current is None or not items:
            return 0
        room = MAX_QUEUE_ITEMS - len(self.queue)
        added = list(items)[: max(0, room)]
        if not added:
            return 0
        at = self.index + 1 if play_next else len(self.queue)
        self.queue[at:at] = added
        self.updated = time.time()
        return len(added)

    def shuffle_upcoming(self) -> int:
        """Shuffle everything after the current item. Returns how many items were shuffled."""
        if self.current is None:
            return 0
        rest = self.queue[self.index + 1 :]
        random.shuffle(rest)
        self.queue[self.index + 1 :] = rest
        self.updated = time.time()
        return len(rest)

    def set_repeat(self, mode: str) -> bool:
        """Set repeat to off, one or all. False for any other value (left unchanged)."""
        if mode not in REPEAT_MODES:
            return False
        self.repeat = mode
        return True

    async def _after_end(self) -> None:
        """The current item finished: repeat it, wrap the queue, or move on."""
        if self.repeat == "one" and self.current is not None:
            await self._load()
        elif self.repeat == "all" and self.queue and self.index + 1 >= len(self.queue):
            self.index = 0
            await self._load()
        else:
            await self.next()

    # -- transport ------------------------------------------------------------------------------
    async def play(self, items: list[dict[str, Any]], index: int = 0, start: float = 0.0) -> bool:
        """Replace the queue and start at `index`, `start` seconds in. False when no display is connected."""
        if not items:
            return False
        self.repeat = "off"  # a new request is not a repeat of the old one
        self.queue = list(items)
        self.index = max(0, min(index, len(items) - 1))
        return await self._load(start)

    async def _load(self, start: float = 0.0) -> bool:
        item = self.current
        if item is None:
            return False
        self.status = "loading"
        self.last_item = item
        self.position = 0.0
        self.duration = float(item.get("duration") or 0)
        self.error = ""
        self.updated = time.time()
        return await self._emit("load", item=item, autoplay=True, **({"start": float(start)} if start > 0 else {}))

    async def next(self) -> bool:
        if self.index + 1 < len(self.queue):
            self.index += 1
            return await self._load()
        await self.stop()
        return False

    async def previous(self) -> bool:
        if self.position > _RESTART_AFTER_S or self.index <= 0:
            return await self.seek(0.0)
        self.index -= 1
        return await self._load()

    async def pause(self) -> bool:
        sent = await self._emit("pause")
        if sent:
            self.status = "paused"  # the display confirms shortly; the card is built before it does
        return sent

    async def resume(self) -> bool:
        sent = await self._emit("resume")
        if sent:
            self.status = "playing"
        return sent

    async def stop(self) -> bool:
        self._stopped_at = time.time()
        self.status = "idle"
        self.repeat = "off"
        self.queue = []
        self.index = -1
        self.position = 0.0
        self.duration = 0.0
        return await self._emit("stop")

    async def seek(self, seconds: float) -> bool:
        return await self._emit("seek", position=max(0.0, float(seconds)))

    async def skip(self, delta: float) -> bool:
        return await self.seek(self.position + delta)

    async def set_volume(self, level: float) -> bool:
        level = max(0.0, min(1.0, float(level)))
        self.volume = level
        return await self._emit("volume", level=level)

    # -- reports from the display ---------------------------------------------------------------
    def on_ui_state(self, msg: dict[str, Any], device_id: str | None = None) -> None:
        """Handle a `player_state` frame. Stale frames about a previous item are ignored."""
        self._notify("state", msg, device_id)
        item = self.current
        reported = msg.get("item_id")
        if (
            item is None
            and reported
            and msg.get("status") in {"playing", "paused", "loading"}
            and not msg.get("ended")
            and time.time() - self._stopped_at > 4.0  # late timeupdates after a stop must not resurrect it
        ):
            # The display is playing something the server has forgotten (a server restart wipes the queue but
            # not the display's audio element). Adopt it so voice and touch can still pause or stop it.
            logger.info("adopting playback already running on the display: %s", msg.get("title") or reported)
            self.queue = [
                {
                    "id": str(reported),
                    "title": str(msg.get("title") or "Current track"),
                    "artist": str(msg.get("artist") or ""),
                    "kind": str(msg.get("kind") or "audio"),
                    "url": "",
                }
            ]
            self.index = 0
            item = self.current
        if item is not None and reported and str(reported) != str(item.get("id")):
            return
        status = str(msg.get("status") or "")
        if status in {"playing", "paused", "loading", "idle"}:
            if status == "idle" and item is not None and not msg.get("ended") and not msg.get("error"):
                # An idle report for the current item that is neither an end nor an error: keep state.
                status = self.status
            self.status = status
        if msg.get("position") is not None:
            self.position = float(msg["position"] or 0.0)
        if msg.get("duration"):
            self.duration = float(msg["duration"])
        self.updated = time.time()
        if msg.get("error"):
            self.error = str(msg["error"])
            logger.warning("display player error for %s: %s", (item or {}).get("title"), self.error)
            self.status = "idle"
            asyncio.get_running_loop().create_task(self.next())
        elif msg.get("ended") and item is not None:
            asyncio.get_running_loop().create_task(self._after_end())


PLAYER = LocalPlayer()

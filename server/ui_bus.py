"""Push a frame to the display's WebView from anywhere (tools, background jobs).

Tools return results into a turn's reply stream, but some effects belong to the screen itself (open the
camera, change theme, start playback). The runtime attaches the hub broadcaster at startup.
"""
from __future__ import annotations

import contextvars
from typing import Any, Awaitable, Callable

Sender = Callable[[dict[str, Any]], Awaitable[None]]

# Which display a frame is meant for. ALL_DEVICES (default) = everyone, the legacy behaviour. A turn sets this to its
# originating socket's device_id (a string) or None for an untagged socket such as a browser preview, so music,
# cards and state frames reach the display that asked instead of every connected socket.
ALL_DEVICES: Any = object()
CURRENT_DEVICE: contextvars.ContextVar[Any] = contextvars.ContextVar("torva_current_device", default=ALL_DEVICES)


def on_fixed_display() -> bool:
    """True when this turn came from a named non-phone display (the Echo). Untagged and global contexts are not."""
    device = CURRENT_DEVICE.get()
    return isinstance(device, str) and bool(device) and not device.startswith("phone-")


# (latitude, longitude, label) of the phone that started this turn, when it shared one; None for fixed displays.
CURRENT_LOCATION: contextvars.ContextVar[tuple[float, float, str] | None] = contextvars.ContextVar(
    "torva_current_location", default=None
)

# Who is talking, when their voice is known; None for typed requests and unknown voices. Never a permission.
CURRENT_SPEAKER: contextvars.ContextVar[str | None] = contextvars.ContextVar("torva_current_speaker", default=None)


class UiBus:
    def __init__(self) -> None:
        self._send: Sender | None = None

    def attach(self, sender: Sender) -> None:
        self._send = sender

    async def send(self, frame: dict[str, Any]) -> bool:
        """True when a sender is attached (a display may still be disconnected; broadcast is best-effort)."""
        if self._send is None:
            return False
        await self._send(frame)
        return True


UI_BUS = UiBus()

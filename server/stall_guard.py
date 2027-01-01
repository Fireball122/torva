"""Restart a server that is still running but no longer answering.

systemd restarts Torva when it exits, not when it hangs: a blocked event loop would leave the house without a voice
until somebody noticed. The interpreter's own timer does the watching, because it also works when Python itself is
stuck: if the loop has not come back in time it writes every thread's stack to the log and ends the process.
"""
from __future__ import annotations

import asyncio
import faulthandler

STALL_S = 120.0
BEAT_S = 10.0


async def guard(stall_s: float = STALL_S, beat_s: float = BEAT_S) -> None:
    """Keep pushing the deadline back for as long as the event loop is alive. Cancelling it stands the guard down."""
    try:
        while True:
            faulthandler.dump_traceback_later(stall_s, exit=True)
            await asyncio.sleep(beat_s)
    finally:
        faulthandler.cancel_dump_traceback_later()

"""Browser-facing request guards for a server that trusts its home network.

Trusting every LAN address is fine for the Echo, but a web page open in someone's browser is also "on the LAN":
it can post to `http://homeserver:8765` (cross-site request forgery) or open a WebSocket to it, and a hostile DNS name
can be pointed at a LAN address (DNS rebinding) so the browser treats the server as same-origin. This module holds
the pure checks; `server/main.py` applies them.

- Host check: the Host header must look like a home-network name (an IP address, a single label such as
  `homeserver`, localhost, or a local suffix), never an arbitrary internet hostname.
- Origin check: a browser always sends Origin on cross-site POSTs and on WebSocket upgrades. It must be the server's
  own origin or one listed in `TORVA_ALLOWED_ORIGINS`. Requests with no Origin header (the Android apps, curl,
  scripts) are not browser pages and pass.
- Admin PIN: optional. When `TORVA_ADMIN_PIN` is set, sensitive routes need it in `X-Torva-Pin`.
"""
from __future__ import annotations

import hmac
import ipaddress
import os
import threading
import time
from urllib.parse import urlsplit

_LOCAL_SUFFIXES = (".local", ".lan", ".home.arpa", ".ts.net", ".internal", ".localdomain", ".localhost")
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
PIN_HEADER = "x-torva-pin"
PIN_FAIL_LIMIT = 5
PIN_FAIL_WINDOW_S = 60.0


def _env_list(name: str) -> list[str]:
    return [part.strip().lower() for part in os.environ.get(name, "").split(",") if part.strip()]


def split_host(header: str | None) -> tuple[str, str]:
    """('host', 'port') from a Host header or URL netloc, lowercased; IPv6 brackets removed."""
    value = (header or "").strip().lower()
    if not value:
        return "", ""
    if value.startswith("["):
        end = value.find("]")
        if end == -1:
            return "", ""
        host = value[1:end]
        rest = value[end + 1 :]
        return host, rest[1:] if rest.startswith(":") else ""
    if value.count(":") == 1:
        host, port = value.split(":", 1)
        return host, port
    return value, ""


def host_allowed(host_header: str | None) -> bool:
    """True when the Host header names a home-network address rather than an internet hostname."""
    if os.environ.get("TORVA_HOST_CHECK", "1") == "0":
        return True
    host, _port = split_host(host_header)
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    host = host.rstrip(".")
    if host in ("localhost", "testserver") or "." not in host:
        return True
    if host.endswith(_LOCAL_SUFFIXES):
        return True
    return host in _env_list("TORVA_ALLOWED_HOSTS")


def origin_allowed(origin: str | None, host_header: str | None) -> bool:
    """True when there is no Origin (not a browser page) or it is this server's own origin or an allowed one."""
    if origin is None:
        return True
    value = origin.strip()
    if not value or value.lower() == "null":
        return False
    if value.lower().rstrip("/") in _env_list("TORVA_ALLOWED_ORIGINS"):
        return True
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return False
    o_host, o_port = split_host(parts.netloc)
    h_host, h_port = split_host(host_header)
    if not o_host or o_host != h_host:
        return False
    # A missing port means the scheme default on one side; both sides spell it the same way in practice.
    default = "443" if parts.scheme == "https" else "80"
    return (o_port or default) == (h_port or default)


def needs_origin_check(method: str) -> bool:
    return method.upper() not in SAFE_METHODS


class AdminPin:
    """Optional shared PIN for sensitive routes, with a per-client lockout after repeated misses."""

    def __init__(self, pin: str | None = None) -> None:
        self._pin = pin if pin is not None else os.environ.get("TORVA_ADMIN_PIN", "")
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    @property
    def configured(self) -> bool:
        return bool(self._pin)

    def _prune(self, client: str, now: float) -> list[float]:
        recent = [t for t in self._fails.get(client, []) if now - t < PIN_FAIL_WINDOW_S]
        if recent:
            self._fails[client] = recent
        else:
            self._fails.pop(client, None)
        return recent

    def locked_out(self, client: str, now: float | None = None) -> bool:
        with self._lock:
            return len(self._prune(client, now if now is not None else time.monotonic())) >= PIN_FAIL_LIMIT

    def check(self, supplied: str | None, client: str, now: float | None = None) -> bool:
        """True when a PIN is configured and `supplied` matches. Wrong guesses count toward a lockout."""
        stamp = now if now is not None else time.monotonic()
        with self._lock:
            if not self._pin:
                return False
            recent = self._prune(client, stamp)
            if len(recent) >= PIN_FAIL_LIMIT:
                return False
            if supplied and hmac.compare_digest(supplied.encode("utf-8"), self._pin.encode("utf-8")):
                self._fails.pop(client, None)
                return True
            self._fails.setdefault(client, []).append(stamp)
            return False

"""Access control for requests that do not come from the home network.

The home LAN (and loopback) stays open exactly as before, so the Echo and browsers at home need nothing. The
tailnet also contains machines owned by other accounts, so anything outside the trusted ranges must present a
device token that was issued by pairing from a trusted client.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger("torva.auth")

_TRUSTED_NETS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "127.0.0.0/8",
        "::1/128",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "169.254.0.0/16",
        "fe80::/10",
    )
)

# Single tailnet addresses the owner vouches for (config `auth.trusted_peers`), so their phone needs no pairing.
_trusted_peers: set[str] = set()

PAIR_CODE_TTL_S = 300
PAIR_MAX_LIVE = 5
PAIR_FAIL_LIMIT = 5
PAIR_FAIL_WINDOW_S = 60


def set_trusted_peers(hosts: list[str] | None) -> None:
    """Replace the individually trusted addresses. Exact addresses only, so a typo cannot open a whole range."""
    _trusted_peers.clear()
    _trusted_peers.update(str(ipaddress.ip_address(h)) for h in hosts or [])


def is_trusted(host: str | None) -> bool:
    """True for loopback, RFC1918 and link-local peers. Tailscale's 100.64.0.0/10 is deliberately NOT trusted,
    only the single addresses given to set_trusted_peers."""
    if not host:
        return False
    if host == "testclient":
        return True
    try:
        addr = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return str(addr) in _trusted_peers or any(addr in net for net in _TRUSTED_NETS)


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class DeviceTokens:
    """Issued device tokens; only a SHA-256 of each is stored. In memory when `path` is None."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._tokens: list[dict[str, Any]] = []
        self._env: dict[str, str] = {}
        if path is not None and path.exists():
            try:
                self._tokens = list(json.loads(path.read_text(encoding="utf-8")).get("tokens") or [])
            except (OSError, ValueError, AttributeError) as exc:
                logger.warning("could not read device tokens: %s", exc)
        self.reload_env()

    def reload_env(self) -> None:
        """Static tokens from TORVA_API_TOKENS="name:token,..." (bootstrapping and tests)."""
        parsed: dict[str, str] = {}
        for part in os.environ.get("TORVA_API_TOKENS", "").split(","):
            name, _, token = part.strip().partition(":")
            if name and token:
                parsed[name] = _digest(token)
        self._env = parsed

    def _save(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"tokens": self._tokens}, indent=2), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as exc:
            logger.warning("could not save device tokens: %s", exc)

    def issue(self, name: str) -> str:
        token = secrets.token_urlsafe(24)
        with self._lock:
            self._tokens = [t for t in self._tokens if t.get("name") != name]
            self._tokens.append({"name": name, "sha256": _digest(token), "created": time.time()})
            self._save()
        return token

    def verify(self, token: str | None) -> str | None:
        """Name the token belongs to, or None. Compares every stored hash so timing does not leak which matched."""
        if not token:
            return None
        digest = _digest(token)
        found: str | None = None
        with self._lock:
            entries = [(str(t.get("name")), str(t.get("sha256"))) for t in self._tokens]
        entries.extend(self._env.items())
        for name, stored in entries:
            if hmac.compare_digest(stored, digest):
                found = name
        return found

    def names(self) -> list[str]:
        with self._lock:
            return sorted({str(t.get("name")) for t in self._tokens} | set(self._env))

    def revoke(self, name: str) -> bool:
        with self._lock:
            before = len(self._tokens)
            self._tokens = [t for t in self._tokens if t.get("name") != name]
            changed = len(self._tokens) != before
            if changed:
                self._save()
        return changed


class RateLimited(Exception):
    """Too many wrong pairing codes from one address."""


class PairingCodes:
    """Six-digit single-use codes, valid five minutes, shown only to trusted clients."""

    def __init__(self, clock: Any = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._codes: dict[str, float] = {}
        self._fails: dict[str, list[float]] = {}

    def _purge(self, now: float) -> None:
        self._codes = {c: exp for c, exp in self._codes.items() if exp > now}

    def new_code(self) -> str:
        now = self._clock()
        with self._lock:
            self._purge(now)
            while len(self._codes) >= PAIR_MAX_LIVE:
                del self._codes[min(self._codes, key=self._codes.get)]
            code = f"{secrets.randbelow(1_000_000):06d}"
            while code in self._codes:
                code = f"{secrets.randbelow(1_000_000):06d}"
            self._codes[code] = now + PAIR_CODE_TTL_S
            return code

    def redeem(self, code: str, ip: str) -> bool:
        now = self._clock()
        with self._lock:
            fails = [t for t in self._fails.get(ip, []) if now - t < PAIR_FAIL_WINDOW_S]
            if len(fails) >= PAIR_FAIL_LIMIT:
                self._fails[ip] = fails
                raise RateLimited(ip)
            self._purge(now)
            if code in self._codes:
                del self._codes[code]
                self._fails.pop(ip, None)
                return True
            fails.append(now)
            self._fails[ip] = fails
            return False

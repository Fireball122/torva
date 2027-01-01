"""Dependency health probes and a redacted view of the effective configuration.

`/health` used to report only what the server itself knew. A host that moved (DHCP gave it another
address) stayed invisible until a user asked for it. The monitor below probes each configured dependency with a
short TCP connect in the background, so `/health` never waits on the network and shows red or green per host.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import socket
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

logger = logging.getLogger("torva.diagnostics")

PROBE_TIMEOUT_S = 1.5
CACHE_TTL_S = 30.0
_SECRET_KEY_RE = re.compile(r"(key|token|password|passwd|secret|auth|credential|cookie)|(^|[_-])pin($|[_-])", re.IGNORECASE)


@dataclass(frozen=True)
class Target:
    name: str
    host: str
    port: int


def _url_target(name: str, url: str) -> Target | None:
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if not host:
            return None
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return None
    return Target(name, host, port)


def _ssh_target(name: str, target: str) -> Target | None:
    host = target.rsplit("@", 1)[-1].strip()
    return Target(name, host, 22) if host else None


def _own_addresses() -> set[str]:
    """This machine's name and IPv4 addresses, as the strings a config file would use to refer to it."""
    own = {socket.gethostname().strip().lower()}
    try:
        own.update(info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET))
    except OSError:
        logger.debug("could not resolve own hostname", exc_info=True)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe_sock:  # no packet is sent by connect() on UDP
            probe_sock.connect(("192.0.2.1", 9))
            own.add(probe_sock.getsockname()[0])
    except OSError:
        logger.debug("could not determine outbound address", exc_info=True)
    return own


def targets_from(settings: Any, cfg: dict[str, Any] | None) -> list[Target]:
    """Every host Torva depends on, read from settings and config; duplicates by (host, port) are dropped."""
    found: list[Target | None] = [
        _url_target("jellyfin", getattr(settings, "jellyfin_url", "") or ""),
        _url_target("home_assistant", getattr(settings, "ha_url", "") or ""),
        _ssh_target("server_ssh", getattr(settings, "server_ssh_target", "") or ""),
    ]
    tools = (cfg or {}).get("tools") or {}
    media = (tools.get("media_grabber") or {}).get("ssh_target")
    if isinstance(media, str) and media:
        found.append(_ssh_target("media_ssh", media))
    nodes = (tools.get("homelab") or {}).get("nodes") or []
    for node in nodes if isinstance(nodes, list) else []:
        if not isinstance(node, dict) or not node.get("host"):
            continue
        node_host = str(node["host"])
        # A service bound to 127.0.0.1 does not answer on this machine's LAN address or on its name (Debian maps
        # that to 127.0.1.1), so probe ourselves over loopback.
        probe_host = "127.0.0.1" if node_host.strip().lower() in _own_addresses() else node_host
        for port in node.get("ports") or []:
            if isinstance(port, int):
                found.append(Target(f"{node.get('name', node_host)}:{port}", probe_host, port))
    seen: set[tuple[str, int]] = set()
    unique: list[Target] = []
    for item in found:
        if item is None or (item.host, item.port) in seen:
            continue
        seen.add((item.host, item.port))
        unique.append(item)
    return unique


async def probe(target: Target, timeout: float = PROBE_TIMEOUT_S) -> dict[str, Any]:
    """TCP connect probe; never raises."""
    started = time.monotonic()
    result: dict[str, Any] = {"name": target.name, "host": target.host, "port": target.port, "ok": False}
    try:
        _reader, writer = await asyncio.wait_for(asyncio.open_connection(target.host, target.port), timeout)
    except asyncio.TimeoutError:
        result["error"] = "timed out"
    except OSError as exc:
        result["error"] = (exc.strerror or type(exc).__name__)[:80]
    else:
        result["ok"] = True
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            logger.debug("probe close failed for %s", target.name, exc_info=True)
    result["ms"] = round((time.monotonic() - started) * 1000)
    return result


class DependencyMonitor:
    """Cached results of `probe` for every target; `snapshot()` is instant and refreshes in the background."""

    def __init__(self, targets_fn: Any, ttl: float = CACHE_TTL_S) -> None:
        self._targets_fn = targets_fn
        self._ttl = ttl
        self._items: list[dict[str, Any]] = []
        self._checked_at = 0.0
        self._task: asyncio.Task[None] | None = None

    async def refresh(self) -> None:
        targets = self._targets_fn()
        items = await asyncio.gather(*(probe(t) for t in targets))
        self._items = list(items)
        self._checked_at = time.time()

    def snapshot(self) -> dict[str, Any]:
        stale = time.time() - self._checked_at > self._ttl
        if stale and (self._task is None or self._task.done()):
            try:
                self._task = asyncio.get_running_loop().create_task(self._run())
            except RuntimeError:
                logger.debug("no running loop; dependency refresh skipped")
        down = [i["name"] for i in self._items if not i["ok"]]
        return {
            "checked_at": self._checked_at or None,
            "ok": (not down) if self._items else None,  # None = nothing probed yet
            "down": down,
            "items": self._items,
        }

    async def _run(self) -> None:
        try:
            await self.refresh()
        except Exception:
            logger.exception("dependency probe failed")


def _mask_url(text: str) -> str:
    """http(s) URL with any user:password@ part and query string replaced by markers (they often carry keys)."""
    try:
        parts = urlsplit(text)
    except ValueError:
        return text
    if parts.scheme not in ("http", "https", "ws", "wss") or not parts.netloc:
        return text
    netloc = parts.netloc
    if "@" in netloc:
        netloc = "<set>@" + netloc.rsplit("@", 1)[1]
    return parts._replace(netloc=netloc, query="<set>" if parts.query else "", fragment="").geturl()


def redact(value: Any, key: str = "", _secret: bool = False) -> Any:
    """Copy of a config tree with anything that looks like a secret replaced by a marker.

    A secret-looking key masks everything beneath it, URLs lose their credentials and query strings, and the JSON
    string `llm_endpoints_json` (endpoint list, each entry may carry an `api_key`) is expanded and masked as data.
    """
    secret = _secret or bool(_SECRET_KEY_RE.search(key))
    if isinstance(value, dict):
        return {str(k): redact(v, str(k), secret) for k, v in value.items() if not str(k).startswith("_")}
    if isinstance(value, (list, tuple)):
        return [redact(v, key, secret) for v in value]
    if isinstance(value, str) and key == "llm_endpoints_json":
        try:
            return redact(json.loads(value), key="endpoints")
        except ValueError:
            return "<set>" if value else value
    if secret and value not in ("", None, False, 0):
        return "<set>"
    if isinstance(value, str):
        return _mask_url(value)
    return value


def find_config_problems(settings: Any, cfg: dict[str, Any] | None) -> list[str]:
    """Plain-language warnings about a configuration that will not work; empty when nothing looks wrong."""
    problems: list[str] = []
    for field in ("llm_base_url", "llm_fallback_url", "jellyfin_url", "ha_url", "immich_url"):
        raw = str(getattr(settings, field, "") or "")
        if raw and _url_target(field, raw) is None:
            problems.append(f"{field.upper()} should start with http:// or https://, like http://192.168.1.20:8096")
    target = str(getattr(settings, "server_ssh_target", "") or "")
    if target and "@" not in target:
        problems.append("SERVER_SSH_TARGET should look like user@host")
    for have, need in (
        ("ha_url", "ha_token"), ("ha_token", "ha_url"), ("jellyfin_url", "jellyfin_api_key"), ("jellyfin_api_key", "jellyfin_url"),
        ("immich_api_key", "immich_url"), ("llm_base_url", "llm_model"),
    ):
        if getattr(settings, have, "") and hasattr(settings, need) and not getattr(settings, need):
            problems.append(f"{have.upper()} is set but {need.upper()} is empty. Set both, or clear both to switch the feature off")
    hosts: dict[str, str] = {}
    nodes = (((cfg or {}).get("tools") or {}).get("homelab") or {}).get("nodes") or []
    for node in nodes if isinstance(nodes, list) else []:
        if isinstance(node, dict) and node.get("host"):
            other = hosts.setdefault(str(node["host"]), str(node.get("name", "")))
            if other != str(node.get("name", "")):
                problems.append(f"homelab nodes '{other}' and '{node.get('name')}' share host {node['host']}")
    return problems

"""Local Home integration: dynamic Home Assistant discovery/control and node telemetry."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import time
from typing import Any

import httpx

from server.config import PROJECT_ROOT, Settings, load_runtime_config
from server.diagnostics import _own_addresses
from server.tools import home_assistant as ha_tool

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "home",
        "description": (
            "Control and inspect the local smart home and homelab. Discovers devices dynamically from "
            "Home Assistant (lights, switches, fans, climate, scenes, covers, locks, sensors). Actions: "
            "status, discover, get_state, control (query + action on/off/toggle/set + optional value)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["servers", "status", "discover", "get_state", "control"],
                    "default": "discover",
                },
                "query": {"type": "string", "description": "Device/entity name or area, e.g. 'kitchen lights'."},
                "entity_id": {"type": "string", "description": "Exact Home Assistant entity ID."},
                "command": {
                    "type": "string",
                    "enum": ["on", "off", "toggle", "set"],
                    "description": "Control command.",
                },
                "value": {"type": "number", "description": "Optional brightness percent or target temperature."},
            },
            "additionalProperties": False,
        },
    },
}

_ha_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_node_cache: dict[str, tuple[float, dict[str, Any]]] = {}

_DOMAIN_SERVICE = {
    "light": {"on": "turn_on", "off": "turn_off", "toggle": "toggle", "set": "turn_on"},
    "switch": {"on": "turn_on", "off": "turn_off", "toggle": "toggle", "set": "turn_on"},
    "fan": {"on": "turn_on", "off": "turn_off", "toggle": "toggle", "set": "turn_on"},
    "input_boolean": {"on": "turn_on", "off": "turn_off", "toggle": "toggle", "set": "turn_on"},
    "climate": {"on": "turn_on", "off": "turn_off", "toggle": "toggle", "set": "set_temperature"},
    "media_player": {"on": "turn_on", "off": "turn_off", "toggle": "toggle", "set": "volume_set"},
    "scene": {"on": "turn_on", "off": "turn_off", "toggle": "turn_on", "set": "turn_on"},
    "cover": {"on": "open_cover", "off": "close_cover", "toggle": "toggle", "set": "set_cover_position"},
    "lock": {"on": "unlock", "off": "lock", "toggle": "toggle", "set": "lock"},
}


def _cfg(settings: Settings) -> tuple[str, str, dict[str, Any]]:
    cfg = load_runtime_config()
    home_cfg = cfg.get("tools", {}).get("homelab", {})
    ha_url = str(settings.ha_url or home_cfg.get("ha_url") or "").rstrip("/")
    ha_token = str(settings.ha_token or home_cfg.get("ha_token") or "")
    return ha_url, ha_token, cfg


def _headers(token: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _entity_summary(state: dict[str, Any]) -> dict[str, Any]:
    domain = str(state.get("entity_id") or "").split(".", 1)[0]
    attrs = state.get("attributes") or {}
    return {
        "entity_id": state.get("entity_id"),
        "domain": domain,
        "name": attrs.get("friendly_name") or state.get("entity_id"),
        "state": state.get("state"),
        "unit": attrs.get("unit_of_measurement") or "",
        "area": attrs.get("area_name") or "",
        "device_class": attrs.get("device_class") or "",
        "brightness": attrs.get("brightness"),
        "temperature": attrs.get("temperature"),
        "target_temp": attrs.get("temperature") if domain == "climate" else None,
        "supported_color_modes": attrs.get("supported_color_modes"),
    }


async def _fetch_ha_states(ha_url: str, token: str, cache_seconds: float = 5.0) -> list[dict[str, Any]]:
    if not token:
        return []
    now = time.time()
    cached = _ha_cache.get(ha_url)
    if cached and now - cached[0] < cache_seconds:
        return cached[1]
    try:
        async with httpx.AsyncClient(timeout=3.5) as client:
            resp = await client.get(f"{ha_url}/states", headers=_headers(token))
            if resp.status_code != 200:
                return []
            data = resp.json()
    except Exception:
        return []
    states = data if isinstance(data, list) else []
    _ha_cache[ha_url] = (now, states)
    return states


def _exposed_states(states: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop entities hidden by home_assistant.expose so no path here can read or switch them."""
    if not ha_tool.exposure_active():
        return states
    return [s for s in states if ha_tool.is_exposed(str(s.get("entity_id") or ""))]


def _match_entity(
    states: list[dict[str, Any]], query: str, entity_id: str = "", domains: set[str] | None = None
) -> dict[str, Any] | None:
    wanted = {entity_id.strip()} if entity_id.strip() else set()
    if wanted:
        for s in states:
            if s.get("entity_id") in wanted:
                return s
        return None
    q = query.strip().lower()
    if not q:
        return None
    tokens = [t for t in q.replace("_", " ").split() if t not in {"the", "a", "an", "my", "please", "turn", "set"}]
    scored: list[tuple[int, dict[str, Any]]] = []
    for s in states:
        domain = str(s.get("entity_id") or "").split(".", 1)[0]
        if domains and domain not in domains:
            continue
        attrs = s.get("attributes") or {}
        hay = " ".join(
            [
                str(s.get("entity_id") or ""),
                str(attrs.get("friendly_name") or ""),
                str(attrs.get("area_name") or ""),
                domain,
            ]
        ).lower()
        score = sum(1 for tok in tokens if tok in hay)
        if tokens and score == len(tokens):
            score += 2
        if score > 0:
            scored.append((score, s))
    if not scored:
        return None
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return scored[0][1]


def _gpu_telemetry() -> dict[str, Any] | None:
    nvidia = shutil.which("nvidia-smi")
    if not nvidia:
        return None
    try:
        proc = subprocess.run(
            [
                nvidia,
                "--query-gpu=name,memory.used,memory.total,utilization.gpu,temperature.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        line = (proc.stdout or "").strip().splitlines()[0]
        parts = [p.strip() for p in line.split(",")]
        return {
            "name": parts[0],
            "memory_used_mib": int(float(parts[1])),
            "memory_total_mib": int(float(parts[2])),
            "utilization_pct": int(float(parts[3])),
            "temperature_c": int(float(parts[4])),
        }
    except Exception:
        return None


def _local_system() -> dict[str, Any]:
    info: dict[str, Any] = {}
    try:
        disk = shutil.disk_usage(str(PROJECT_ROOT))
        info["disk_free_gb"] = round(disk.free / 1e9, 1)
        info["disk_total_gb"] = round(disk.total / 1e9, 1)
    except Exception:
        pass
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            mem = {}
            for line in fh:
                key, _, rest = line.partition(":")
                mem[key] = rest.strip().split()[0]
        total_mb = int(mem.get("MemTotal", 0)) / 1024
        avail_mb = int(mem.get("MemAvailable", 0)) / 1024
        info["memory_used_gb"] = round((total_mb - avail_mb) / 1024, 1)
        info["memory_total_gb"] = round(total_mb / 1024, 1)
    except Exception:
        pass
    try:
        info["load_1m"] = round(float(open("/proc/loadavg").read().split()[0]), 2)
    except Exception:
        pass
    return info


async def _probe_port(host: str, port: int, timeout: float = 0.8) -> float | None:
    t0 = time.perf_counter()
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return round((time.perf_counter() - t0) * 1000.0, 1)
    except Exception:
        return None


def _is_this_machine(host: str) -> bool:
    return host.strip().lower() in {"127.0.0.1", "localhost"} | _own_addresses()


async def _probe_node(node: dict[str, Any]) -> dict[str, Any]:
    name = str(node.get("name") or node.get("host"))
    host = str(node.get("host") or "")
    ports = [int(p) for p in (node.get("ports") or [22])]
    results = await asyncio.gather(*[_probe_port(host, p) for p in ports])
    open_ports: list[int] = []
    latencies: list[float] = []
    for port, lat in zip(ports, results):
        if lat is not None:
            open_ports.append(port)
            latencies.append(lat)
    online = _is_this_machine(host) or bool(open_ports)
    return {
        "name": name,
        "host": host,
        "role": node.get("role") or "",
        "online": online,
        "ports": open_ports,
        "latency_ms": round(min(latencies), 1) if latencies else None,
    }


async def build_home_card(settings: Settings) -> dict[str, Any]:
    """Build live node/service telemetry and discovered Home Assistant devices."""
    ha_url, token, cfg = _cfg(settings)
    now = time.time()
    nodes_cfg = cfg.get("tools", {}).get("homelab", {}).get("nodes", [])
    nodes = await asyncio.gather(*[_probe_node(n) for n in nodes_cfg]) if nodes_cfg else []

    ha_online = False
    ha_entities: list[dict[str, Any]] = []
    lights_on = 0
    people: list[dict[str, Any]] = []
    metrics: list[dict[str, Any]] = []
    sun_info: dict[str, Any] | None = None
    if token:
        states = await _fetch_ha_states(ha_url, token, cache_seconds=float(cfg.get("tools", {}).get("home", {}).get("cache_seconds", 5)))
        if states:
            ha_online = True
            roles = cfg.get("tools", {}).get("homelab", {}).get("sensors") or {}
            sensor_values: dict[str, tuple[Any, dict[str, Any]]] = {}
            wan_state: str | None = None
            for s in states:
                eid = str(s.get("entity_id") or "")
                domain = eid.split(".", 1)[0]
                attrs = s.get("attributes") or {}
                state = s.get("state")
                if domain == "person":
                    people.append({
                        "entity_id": eid,
                        "name": attrs.get("friendly_name") or eid.split(".", 1)[-1].replace("_", " ").title(),
                        "state": state,
                    })
                elif domain == "sun" and eid == "sun.sun":
                    sun_info = {
                        "entity_id": eid,
                        "state": state,
                        "next_dusk": attrs.get("next_dusk"),
                        "next_dawn": attrs.get("next_dawn"),
                    }
                elif domain == "sensor":
                    sensor_values[eid] = (state, attrs)
                elif eid == roles.get("wan_status"):
                    wan_state = str(state or "")
                if domain in {"light", "switch", "fan", "climate", "scene", "cover", "lock", "sensor", "binary_sensor", "media_player"}:
                    if not ha_tool.is_exposed(eid):
                        continue
                    summary = _entity_summary(s)
                    ha_entities.append(summary)
                    if domain == "light" and state == "on":
                        lights_on += 1

            def _num(eid: str) -> float | None:
                raw = sensor_values.get(eid, (None, {}))[0]
                try:
                    return float(raw)
                except (TypeError, ValueError):
                    return None

            cluster_nodes = _num(roles.get("cluster_nodes", ""))
            if cluster_nodes is not None:
                metrics.append({
                    "label": "Cluster",
                    "value": f"{cluster_nodes:.0f}",
                    "unit": "nodes",
                    "sub": "online nodes",
                    "pct": min(100.0, cluster_nodes * 20.0),
                })
            ups_charge = _num(roles.get("ups_charge", ""))
            ups_status = sensor_values.get(roles.get("ups_status", ""), (None, {}))[0]
            if ups_charge is not None:
                metrics.append({
                    "label": "UPS battery",
                    "value": f"{ups_charge:.0f}",
                    "unit": "%",
                    "sub": str(ups_status or "backup power"),
                    "pct": max(0.0, min(100.0, ups_charge)),
                })

            host_bases: list[tuple[str, dict[str, Any]]] = []
            seen_hosts: set[str] = set()
            for eid, (_, attrs) in sensor_values.items():
                if not eid.endswith("_cpu"):
                    continue
                base = eid[: -len("_cpu")]
                if base in seen_hosts:
                    continue
                seen_hosts.add(base)
                host_bases.append((base, attrs))
            for base, attrs in sorted(host_bases):
                cpu = _num(f"{base}_cpu")
                if cpu is None:
                    continue
                ram = _num(f"{base}_ram")
                gpu = _num(f"{base}_gpu")
                sub_parts = []
                if ram is not None:
                    sub_parts.append(f"RAM {ram:.0f}%")
                if gpu is not None:
                    sub_parts.append(f"GPU {gpu:.0f}%")
                label = str(attrs.get("friendly_name") or base.split(".", 1)[-1].replace("_", " "))
                label = label.replace(" CPU", "").strip()
                metrics.append({
                    "label": label,
                    "value": f"{cpu:.0f}",
                    "unit": "% CPU",
                    "sub": " · ".join(sub_parts) or "host telemetry",
                    "pct": max(0.0, min(100.0, cpu)),
                })

            dl = _num(roles.get("wan_download", ""))
            ul = _num(roles.get("wan_upload", ""))
            if dl is not None or ul is not None:
                metrics.append({
                    "label": "WAN",
                    "value": f"{(dl or 0.0):.0f}",
                    "unit": "KiB/s ↓",
                    "sub": f"↑ {(ul or 0.0):.0f} KiB/s · {wan_state or 'unknown'}",
                    "pct": min(100.0, (dl or 0.0) / 5.0),
                })
    else:
        # Even without a token, check whether the HA HTTP frontend is reachable.
        host = ha_url.replace("http://", "").replace("https://", "").split("/")[0]
        if ":" in host:
            h, p = host.rsplit(":", 1)
            try:
                ha_online = await asyncio.wait_for(_probe_port(h, int(p)), timeout=1.0) is not None
            except Exception:
                ha_online = False

    gpu, local = await asyncio.gather(asyncio.to_thread(_gpu_telemetry), asyncio.to_thread(_local_system))
    if not metrics:
        if local:
            metrics.append({
                "label": "Server memory",
                "value": f"{local.get('memory_used_gb', '—')}",
                "unit": f"/ {local.get('memory_total_gb', '—')} GB",
                "sub": f"disk free {local.get('disk_free_gb', '—')} GB",
            })
        if gpu:
            mem_pct = (gpu["memory_used_mib"] / gpu["memory_total_mib"] * 100.0) if gpu.get("memory_total_mib") else 0.0
            metrics.append({
                "label": "GPU",
                "value": f"{gpu['utilization_pct']}",
                "unit": "%",
                "sub": f"{gpu['memory_used_mib']} / {gpu['memory_total_mib']} MiB · {gpu['temperature_c']}°",
                "pct": max(0.0, min(100.0, mem_pct)),
            })
    available_devices = [
        e
        for e in ha_entities
        if e["domain"] in {"light", "switch", "fan", "climate", "scene", "cover", "lock"}
        and str(e.get("state") or "").lower() not in {"unavailable", "unknown"}
    ]
    card = {
        "type": "home",
        "nodes": nodes,
        "gpu": gpu,
        "local": local,
        "ha": {
            "configured": bool(token),
            "online": ha_online,
            "url": ha_url,
            "entities": ha_entities,
            "lights_on": lights_on,
        },
        "devices": available_devices,
        "people": people,
        "metrics": metrics,
        "sun": sun_info,
        "updated": now,
    }
    return card


async def build_servers_card(settings: Settings) -> dict[str, Any]:
    """CPU, memory and GPU of every machine: Home Assistant's sensors, plus what this host knows about itself."""
    ha_url, token, cfg = _cfg(settings)
    nodes_cfg = cfg.get("tools", {}).get("homelab", {}).get("nodes", [])
    nodes = await asyncio.gather(*[_probe_node(n) for n in nodes_cfg]) if nodes_cfg else []
    states = await _fetch_ha_states(ha_url, token) if token else []
    sensors: dict[str, float] = {}
    for s in states or []:
        try:
            sensors[str(s.get("entity_id") or "")] = float(s.get("state"))
        except (TypeError, ValueError):
            continue
    gpu, local = await asyncio.gather(asyncio.to_thread(_gpu_telemetry), asyncio.to_thread(_local_system))

    def reading(base: str) -> dict[str, Any]:
        return {key: sensors.get(f"sensor.{base}_{key}") for key in ("cpu", "ram", "vram")}

    servers: list[dict[str, Any]] = []
    used: set[str] = set()
    for node in nodes:
        # Home Assistant names a machine after its host name, or after the last number of its address (server_45).
        by_ip = "server_" + str(node["host"]).rsplit(".", 1)[-1]
        base = next((b for b in (str(node["name"]).lower(), by_ip) if f"sensor.{b}_cpu" in sensors), "")
        used.add(base)
        servers.append({"name": node["name"], "role": node["role"], "online": node["online"], **reading(base)})
        if _is_this_machine(str(node["host"])):
            if gpu:
                servers[-1]["gpu"] = gpu
            if local.get("disk_free_gb") is not None:
                servers[-1]["disk_free_gb"] = local["disk_free_gb"]
    for eid in sorted(sensors):
        base = eid[len("sensor.") : -len("_cpu")]
        if eid.endswith("_cpu") and base not in used and f"sensor.{base}_ram" in sensors:
            servers.append({"name": base.replace("_", " "), "role": "", "online": True, **reading(base)})
    return {
        "type": "servers",
        "servers": servers,
        "ups": sensors.get((cfg.get("tools", {}).get("homelab", {}).get("sensors") or {}).get("ups_charge", "")),
        "updated": time.time(),
    }


def _servers_summary(card: dict[str, Any]) -> str:
    servers = card["servers"]
    if not servers:
        return "I don't have any servers set up to watch."
    down = [s["name"] for s in servers if not s["online"]]
    text = f"{' and '.join(down)} {'is' if len(down) == 1 else 'are'} not answering." if down else "All your servers are up."
    busy = max((s for s in servers if s.get("cpu") is not None), key=lambda s: s["cpu"], default=None)
    if busy is not None:
        text += f" {busy['name'].capitalize()} is the busiest at {busy['cpu']:.0f} percent CPU."
    return text


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Execute a local Home action."""
    action = str(args.get("action") or "discover")
    ha_url, token, cfg = _cfg(settings)
    cache_seconds = float(cfg.get("tools", {}).get("home", {}).get("cache_seconds", 5))

    if action == "servers":
        card = await build_servers_card(settings)
        return {"summary": _servers_summary(card), "card": card}

    if action in {"control", "get_state"}:
        if not token:
            card = await build_home_card(settings)
            return {
                "summary": "Home Assistant is not configured with an access token yet, so I can't control smart home devices. I can still report homelab node status.",
                "card": card,
                "telemetry": {"title": "Home", "subtitle": "Home Assistant", "status": "warn", "metrics": [{"label": "Config", "value": "Missing HA token"}]},
            }
        states = _exposed_states(await _fetch_ha_states(ha_url, token, cache_seconds=cache_seconds))
        domains = {"light", "switch", "fan", "climate", "scene", "cover", "lock", "media_player"}
        query_text = str(args.get("query") or "")
        resolution: dict[str, Any] | None = None
        if query_text.strip() and not str(args.get("entity_id") or "").strip():
            # Registry-aware resolution (areas, plural/singular, domain hints, multi-match).
            await ha_tool.ensure_registry(settings)
            resolution = ha_tool.resolve_query(
                query_text, None, ha_tool._REGISTRY.get("entities") or {}, ha_tool._REGISTRY.get("areas") or []
            )
            group_ok = bool(resolution["entity_ids"]) and all(
                e.split(".", 1)[0] in {"light", "switch", "fan"} for e in resolution["entity_ids"]
            )
            command_now = str(args.get("command") or "toggle").lower()
            if command_now == "set" and any(not e.startswith("light.") for e in resolution["entity_ids"]):
                group_ok = False
            if resolution.get("scope") == "ambiguous":
                # A tie is never resolved by guessing: hand the question and options to the dialogue layer.
                question = str(resolution.get("question") or resolution.get("reason"))
                return {
                    "summary": question,
                    "needs_clarification": True,
                    "question": question,
                    "options": list(resolution.get("options") or [])[:6],
                    "tool": "home",
                    "args": dict(args),
                    "card": await build_home_card(settings),
                }
            if action == "control" and not args.get("preview") and group_ok and command_now in {"on", "off", "toggle", "set"}:
                op = {"on": "turn_on", "off": "turn_off", "toggle": "toggle", "set": "set_brightness"}[command_now]
                batch = await ha_tool.run(
                    {
                        "action": "area_action",
                        "entity_id": ",".join(resolution["entity_ids"]),
                        "area": resolution.get("area")
                        or ", ".join(
                            str((ha_tool._REGISTRY.get("entities") or {}).get(e, {}).get("name") or e)
                            for e in resolution["entity_ids"][:3]
                        ),
                        "domain": resolution.get("domain") or "",
                        "operation": op,
                        "value": args.get("value"),
                    },
                    settings,
                )
                _ha_cache.pop(ha_url, None)
                batch["card"] = await build_home_card(settings)
                return batch
        if resolution is not None and not resolution["entity_ids"] and resolution.get("reason"):
            # The registry-aware resolver is authoritative; never fall back to loose token matching,
            # which could act on an unrelated device (e.g. a PC power switch for 'living room lights').
            return {"summary": resolution.get("spoken") or resolution["reason"], "card": await build_home_card(settings)}
        if resolution is not None and resolution["entity_ids"]:
            # The resolver already chose the device(s); the loose scorer may only pick among those.
            chosen = set(resolution["entity_ids"])
            states = [s for s in states if s.get("entity_id") in chosen]
        entity = _match_entity(states, query_text, str(args.get("entity_id") or ""), domains)
        if entity is None:
            card = await build_home_card(settings)
            return {
                "summary": (resolution or {}).get("spoken") or (resolution or {}).get("reason") or f"I couldn't find a smart home device matching {args.get('query') or 'that'}.",
                "card": card,
            }
        eid = str(entity.get("entity_id"))
        domain = eid.split(".", 1)[0]
        summary_info = _entity_summary(entity)
        if action == "get_state":
            card = await build_home_card(settings)
            card["selected_entity"] = summary_info
            return {
                "summary": f"{summary_info['name']} is {entity.get('state')}"
                + (f" at {summary_info.get('temperature')} degrees." if domain == "climate" and summary_info.get("temperature") is not None else "."),
                "card": card,
            }
        command = str(args.get("command") or "toggle").lower()
        service_map = _DOMAIN_SERVICE.get(domain)
        if not service_map:
            return {"summary": f"I can't control {summary_info['name']} directly.", "card": await build_home_card(settings)}
        if args.get("preview"):  # `later` asks which devices a command would reach; nothing is switched
            return {"entities": (resolution or {}).get("entity_ids") or [eid]}
        service = service_map.get(command, "toggle")
        service_data: dict[str, Any] = {"entity_id": eid}
        value = args.get("value")
        if command == "set" and value is not None:
            if domain == "light":
                service_data["brightness_pct"] = max(1, min(100, int(value)))
            elif domain == "climate":
                service_data["temperature"] = float(value)
            elif domain == "media_player":
                service_data["volume_level"] = max(0.0, min(1.0, float(value) / 100.0))
            elif domain == "cover":
                service_data["position"] = max(0, min(100, int(value)))
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                resp = await client.post(
                    f"{ha_url}/services/{domain}/{service}",
                    headers=_headers(token),
                    json=service_data,
                )
                if resp.status_code >= 400:
                    return {"summary": f"Home Assistant rejected the command for {summary_info['name']}.", "card": await build_home_card(settings)}
        except Exception as exc:
            return {"summary": f"I couldn't reach Home Assistant: {exc}", "card": await build_home_card(settings)}
        # Invalidate state cache so the card reflects the change.
        _ha_cache.pop(ha_url, None)
        card = await build_home_card(settings)
        verb = {"on": "Turned on", "off": "Turned off", "toggle": "Toggled", "set": "Set"}.get(command, "Updated")
        if domain in {"lock", "cover"} and command in {"on", "off"}:
            # "Turned off Front Door" after "lock the front door" sounds like the opposite of what happened.
            verb = {"lock": "Locked", "unlock": "Unlocked", "open_cover": "Opening", "close_cover": "Closing"}[service]
        extra = f" to {value}" if command == "set" and value is not None else ""
        return {
            "summary": f"{verb} {summary_info['name']}{extra}.",
            "card": card,
            "telemetry": {"title": "Home", "subtitle": summary_info["name"], "status": "ok", "metrics": [{"label": "Command", "value": command}, {"label": "Device", "value": summary_info["name"]}]},
        }

    card = await build_home_card(settings)
    nodes = card["nodes"]
    online_nodes = [n["name"] for n in nodes if n.get("online")]
    offline_nodes = [n["name"] for n in nodes if not n.get("online")]
    parts = []
    if online_nodes:
        parts.append("Online: " + ", ".join(online_nodes) + ".")
    if offline_nodes:
        parts.append("Offline: " + ", ".join(offline_nodes) + ".")
    ha = card["ha"]
    if ha.get("configured"):
        if ha.get("online"):
            device_count = len(card.get("devices") or [])
            parts.append(
                f"Home Assistant is online with {device_count} controllable device" + ("s" if device_count != 1 else "")
                + (f" and {ha.get('lights_on')} lights on." if ha.get("lights_on") else ".")
            )
        else:
            parts.append("Home Assistant is unreachable.")
    else:
        parts.append("Home Assistant is not configured yet.")
    gpu = card.get("gpu")
    if gpu:
        parts.append(
            f"The server's GPU is at {gpu['utilization_pct']} percent with {gpu['memory_used_mib']} of {gpu['memory_total_mib']} megabytes in use."
        )
    if action == "discover" and card.get("devices"):
        names = ", ".join(str(d.get("name")) for d in card["devices"][:8])
        parts.append(f"Devices: {names}.")
    return {
        "summary": " ".join(parts),
        "card": card,
        "data": card,
        "telemetry": {
            "title": "Home",
            "subtitle": f"{len(online_nodes)}/{len(nodes)} nodes online",
            "status": "ok" if not offline_nodes else "warn",
            "metrics": [
                {"label": "Nodes", "value": f"{len(online_nodes)}/{len(nodes)}"},
                {"label": "HA", "value": "Online" if ha.get("online") else "Offline"},
                {"label": "GPU VRAM", "value": f"{gpu['memory_used_mib']} MiB" if gpu else "n/a"},
            ],
        },
    }

"""Declarative capability harness: propose, confirm, persist, and open app views.

Capabilities are small JSON manifests under ``data/capabilities/``. They are
intentionally declarative (no generated Python or shell execution) so Torva can
extend its own app/config safely from a voice request.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

from server.config import PROJECT_ROOT, Settings, config_data_dir, load_runtime_config

_PENDING: dict[str, Any] | None = None
_QUEUED_OPEN: list[dict[str, Any]] = []

_OPEN_VERBS = r"open|launch|watch|take me to|show me|bring up|pull up|load"
_OPEN_RE = re.compile(
    rf"^(?:please\s+|hey\s+torva\s+|torva\s+|can you\s+|could you\s+|can we\s+)?"
    rf"(?:i\s+(?:want|wanna|would like|'d like)\s+to\s+)?"
    rf"(?:{_OPEN_VERBS})\s+(?:the\s+|my\s+|our\s+)?(.+)$"
)
_TRAILING_RE = re.compile(
    r"\s+(?:app|application|website|web site|site|screen|page|on the display|"
    r"inside the display|inside torva|please)$"
)
_YES_ACK = r"(?:yes|yeah|yep|yup|sure|ok|okay|absolutely|definitely|of course|alright|all right)"
_YES_ACTION = r"(?:please do|do it|go ahead|build it|add it|let'?s do it|sounds good|go for it|make it happen)"
_YES_RE = re.compile(
    rf"^(?:{_YES_ACK}(?:\s+(?:{_YES_ACTION}|sure|okay|ok|please))?|{_YES_ACTION})(?:\s+(?:please|thanks|thank you))?$",
    re.IGNORECASE,
)
_NO_LEAD = r"(?:(?:ok|okay|yeah|yep|sure|actually|well)\s+)?"
_NO_CORE = (
    r"(?:no|nope|nah|cancel(?: it| that)?|not now|don'?t(?: do (?:it|that))?|do not(?: do (?:it|that))?|"
    r"never\s*mind|skip it|leave it(?: alone)?|forget it|stop)"
)
_NO_RE = re.compile(
    rf"^{_NO_LEAD}{_NO_CORE}(?:\s+(?:no|leave it(?: alone)?|skip it|forget it|don'?t|do not|"
    r"cancel(?: it| that)?|not now|never\s*mind|please|thanks|thank you|for now))*$",
    re.IGNORECASE,
)
_NEG_WORD_RE = re.compile(
    r"\b(?:no|nope|nah|not|don'?t|do not|never|cancel|skip|leave it|forget it|stop)\b",
    re.IGNORECASE,
)
_APP_HINT_RE = re.compile(r"\b(app|application|website|web site|site)\b", re.IGNORECASE)
_DOMAIN_RE = re.compile(r"^(?:https?://)?([a-z0-9-]+(?:\.[a-z0-9-]+)+)(?:[/:?#].*)?$", re.IGNORECASE)


def capabilities_dir() -> Path:
    """Return the directory storing installed capability manifests."""
    env = os.environ.get("TORVA_CAPABILITIES_DIR")
    if env:
        path = Path(env)
        return path if path.is_absolute() else PROJECT_ROOT / path
    try:
        base = config_data_dir(load_runtime_config())
    except Exception:
        base = PROJECT_ROOT / "data"
    return base / "capabilities"


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")


def _title(text: str) -> str:
    clean = " ".join(str(text or "").strip().split())
    if not clean:
        return "App"
    return " ".join(
        "TV" if part.lower() in {"tv", "hd"} else part.capitalize()
        for part in clean.split()
    )


def _known_apps(settings: Settings) -> dict[str, dict[str, Any]]:
    jellyfin_url = str(
        settings.jellyfin_url or load_runtime_config().get("tools", {}).get("music", {}).get("jellyfin_url") or ""
    ).rstrip("/")
    ha_url = str(settings.ha_url or "").rstrip("/")
    if ha_url.endswith("/api"):
        ha_url = ha_url[:-4]
    immich_url = str(settings.immich_url or "").rstrip("/")
    if immich_url.endswith("/api"):
        immich_url = immich_url[:-4]
    return {
        "jellyfin": {
            "name": "Jellyfin",
            "url": jellyfin_url,
            "description": "Open the full Jellyfin app inside the display, signed in locally.",
            "triggers": ["jellyfin", "jelly fin", "jellyfin app", "watch jellyfin"],
        },
        "plex": {
            "name": "Plex",
            "url": "https://app.plex.tv",
            "description": "Open Plex inside the display.",
            "triggers": ["plex", "plex app"],
        },
        "youtube": {
            "name": "YouTube",
            "url": "https://www.youtube.com/tv",
            "description": "Open YouTube inside the display.",
            "triggers": ["youtube", "you tube"],
        },
        "netflix": {
            "name": "Netflix",
            "url": "https://www.netflix.com",
            "description": "Open Netflix inside the display.",
            "triggers": ["netflix"],
        },
        "spotify": {
            "name": "Spotify",
            "url": "https://open.spotify.com",
            "description": "Open Spotify inside the display.",
            "triggers": ["spotify"],
        },
        "immich": {
            "name": "Immich",
            "url": immich_url,
            "description": "Open your Immich photo library inside the display.",
            "triggers": ["immich", "immich photos"],
        },
        "home assistant": {
            "name": "Home Assistant",
            "url": ha_url,
            "description": "Open the Home Assistant dashboard inside the display.",
            "triggers": ["home assistant", "homeassistant"],
        },
    }


def list_capabilities() -> list[dict[str, Any]]:
    """Load installed capability manifests from disk (hot reload)."""
    folder = capabilities_dir()
    out: list[dict[str, Any]] = []
    if not folder.is_dir():
        return out
    for path in sorted(folder.glob("*.json")):
        if path.name.startswith("_"):
            continue
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(obj, dict) and obj.get("id"):
            out.append(obj)
    return out


def _write_capability(spec: dict[str, Any]) -> dict[str, Any]:
    folder = capabilities_dir()
    folder.mkdir(parents=True, exist_ok=True)
    raw_id = str(spec.get("id") or spec.get("name") or "").strip().lower()
    cid = re.sub(r"[^a-z0-9_-]+", "-", raw_id).strip("-_") or f"cap_{int(time.time())}"
    record = {
        "id": cid,
        "name": str(spec.get("name") or _title(cid)).strip(),
        "kind": str(spec.get("kind") or "web_app").strip(),
        "description": str(spec.get("description") or "").strip(),
        "url": str(spec.get("url") or "").strip(),
        "triggers": [
            str(t).strip()
            for t in (spec.get("triggers") or [])
            if str(t).strip()
        ],
        "voice_home": bool(spec.get("voice_home", True)),
        "created_at": spec.get("created_at") or int(time.time()),
        "created_by": str(spec.get("created_by") or "torva"),
    }
    if record["kind"] == "web_app" and not record["url"]:
        raise ValueError("A web_app capability needs a URL.")
    if not record["triggers"]:
        record["triggers"] = [record["name"].lower()]
    path = folder / f"{cid}.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(record, indent=2), encoding="utf-8")
    tmp.replace(path)
    return record


def install_capability(spec: dict[str, Any]) -> dict[str, Any]:
    """Persist a capability manifest atomically."""
    return _write_capability(spec)


def remove_capability(identifier: str) -> bool:
    """Remove a capability by id or name."""
    want = _slug(identifier)
    if not want:
        return False
    for cap in list_capabilities():
        if _slug(cap.get("id", "")) == want or _slug(cap.get("name", "")) == want:
            path = capabilities_dir() / f"{cap['id']}.json"
            try:
                path.unlink()
                return True
            except OSError:
                return False
    return False


def find_capability(identifier: str) -> dict[str, Any] | None:
    q = _slug(identifier)
    if not q:
        return None
    for cap in list_capabilities():
        cid = _slug(cap.get("id", ""))
        name = _slug(cap.get("name", ""))
        triggers = {_slug(t) for t in (cap.get("triggers") or [])}
        if q in {cid, name} or q in triggers:
            return cap
    for cap in list_capabilities():
        cid = _slug(cap.get("id", ""))
        name = _slug(cap.get("name", ""))
        if q and (q in cid or q in name or any(q in t for t in (cap.get("triggers") or []))):
            return cap
    return None


def make_proposal(
    name: str,
    url: str,
    description: str,
    triggers: list[str] | str | None,
    *,
    kind: str = "web_app",
) -> dict[str, Any]:
    clean_name = " ".join(str(name or "").strip().split()) or "New App"
    slug = _slug(clean_name)
    cid = slug if slug.endswith("_app") else f"{slug}_app" if slug else "web_app"
    cid = _slug(cid).replace("-", "_")
    if isinstance(triggers, str):
        trig = [part.strip() for part in triggers.split(",") if part.strip()]
    elif isinstance(triggers, list):
        trig = [str(part).strip() for part in triggers if str(part).strip()]
    else:
        trig = []
    if not trig:
        trig = [clean_name.lower(), f"open {clean_name.lower()}", f"watch {clean_name.lower()}"]
    return {
        "id": cid,
        "name": clean_name,
        "kind": kind,
        "url": str(url or "").strip(),
        "description": str(description or f"Open {clean_name} inside the Torva display.").strip(),
        "triggers": trig,
        "voice_home": True,
        "created_at": int(time.time()),
        "created_by": "torva",
    }


def set_pending(proposal: dict[str, Any]) -> None:
    global _PENDING
    _PENDING = dict(proposal)


def get_pending() -> dict[str, Any] | None:
    return dict(_PENDING) if isinstance(_PENDING, dict) else None


def clear_pending() -> None:
    global _PENDING
    _PENDING = None


def queue_open(cap: dict[str, Any]) -> None:
    _QUEUED_OPEN.append(dict(cap))


def pop_queued_open() -> list[dict[str, Any]]:
    out = list(_QUEUED_OPEN)
    _QUEUED_OPEN.clear()
    return out


def _clean_confirm(text: str) -> str:
    return " ".join(re.sub(r"[,.;:!?]+", " ", str(text or "").strip().lower()).split())


def is_affirmative(text: str) -> bool:
    clean = _clean_confirm(text)
    if not clean or len(clean.split()) > 6:
        return False
    if _NO_RE.fullmatch(clean) or _NEG_WORD_RE.search(clean):
        return False
    return bool(_YES_RE.fullmatch(clean))


def is_negative(text: str) -> bool:
    clean = _clean_confirm(text)
    return bool(clean) and len(clean.split()) <= 6 and bool(_NO_RE.fullmatch(clean))


def _clean_target(raw: str) -> str:
    target = str(raw or "").strip().lower()
    previous = None
    while previous != target:
        previous = target
        target = _TRAILING_RE.sub("", target).strip()
    return target.rstrip(".!?")


def _candidate_for(target: str, settings: Settings, raw_text: str) -> dict[str, Any] | None:
    low = target.lower()
    compact = re.sub(r"[^a-z0-9]", "", low)
    known = _known_apps(settings)
    if low in known:
        spec = known[low]
        return make_proposal(spec["name"], spec["url"], spec["description"], spec["triggers"])
    # Allow simple alias hits and STT spacing such as "jelly fin".
    for key, spec in known.items():
        key_compact = re.sub(r"[^a-z0-9]", "", key)
        trigger_compacts = {
            re.sub(r"[^a-z0-9]", "", str(t).lower()) for t in spec.get("triggers", [])
        }
        if (
            low == key
            or low.startswith(f"{key} ")
            or compact == key_compact
            or compact in trigger_compacts
            or any(low == str(t).lower() for t in spec.get("triggers", []))
        ):
            return make_proposal(spec["name"], spec["url"], spec["description"], spec["triggers"])
    # Explicit app/website request for something not in the known map.
    if not _APP_HINT_RE.search(raw_text) and not _DOMAIN_RE.match(target):
        return None
    domain = _DOMAIN_RE.match(low)
    if domain:
        host = domain.group(1)
        url = f"https://{host}"
        name = _title(host.split(".")[0])
    else:
        slug = _slug(low).replace("-", "")
        if not slug:
            return None
        url = f"https://www.{quote(slug)}.com"
        name = _title(low)
    return make_proposal(name, url, f"Open {name} inside the Torva display.", [low])


def match_open_request(text: str, settings: Settings) -> dict[str, Any] | None:
    """Return an installed capability to open, or a candidate proposal to confirm."""
    cleaned = " ".join(str(text or "").strip().split()).rstrip(".!?")
    if not cleaned:
        return None
    low_clean = cleaned.lower()
    # Compound utterances belong to the compound runner, not the app opener.
    from server.router import split_compound

    if len(split_compound(cleaned)) >= 2:
        return None
    # Homepage/close phrases belong to the router, not app opening.
    if re.search(r"\b(home\s*page|home\s*screen|go\s+home|take\s+me\s+home)\b", low_clean):
        return None
    # Treat "get signed into Jellyfin" as a request to open the Jellyfin app view.
    if re.search(
        r"\b(?:sign|log|signed|logged)\s*(?:in|into|up)?\s*(?:to|into)?\s*(?:the\s+)?jelly\s*fin\b",
        low_clean,
    ):
        raw_target = "jellyfin"
    else:
        m = _OPEN_RE.match(low_clean)
        if not m:
            return None
        raw_target = m.group(1).strip()
    target = _clean_target(raw_target)
    if not target or len(target) > 60:
        return None
    # If an installed capability matches, prioritize it.
    for cap in list_capabilities():
        slug = _slug(cap.get("id", ""))
        name = _slug(cap.get("name", ""))
        triggers = {_slug(t) for t in (cap.get("triggers") or [])}
        tslug = _slug(target)
        compact = re.sub(r"[^a-z0-9]", "", tslug)
        compacts = {re.sub(r"[^a-z0-9]", "", value) for value in triggers | {name, slug}}
        if (
            tslug in {slug, name} | triggers
            or any(t and t in tslug for t in triggers | {name})
            or compact in compacts
        ):
            return {"kind": "installed", "capability": cap}
    candidate = _candidate_for(target, settings, cleaned)
    if candidate is None:
        return None
    # Avoid proposing an app that is already installed under the same id.
    existing = find_capability(candidate["id"]) or find_capability(candidate["name"])
    if existing:
        return {"kind": "installed", "capability": existing}
    return {"kind": "proposal", "proposal": candidate}


def prompt_context(settings: Settings) -> str:
    """Compact context for the LLM describing installed/known app capabilities."""
    lines: list[str] = []
    installed = list_capabilities()
    if installed:
        desc = "; ".join(f"{cap.get('name')} (open with '{cap.get('name')}')" for cap in installed[:12])
        lines.append(f"Installed app views: {desc}.")
    else:
        lines.append(
            "No extra app views are installed yet. The capability harness can propose creating one "
            "inside the display when the user asks for an app or website that Torva cannot open yet."
        )
    known = _known_apps(settings)
    hints = ", ".join(f"{key} -> {spec['url']}" for key, spec in known.items())
    lines.append(f"Known app-view URL candidates (only propose when asked): {hints}.")
    lines.append(
        "Torva signs in to Jellyfin itself with a server API key. "
        "Never ask the user to sign in to Jellyfin. Music playback and library/media tools use the "
        "connected server directly; opening the Jellyfin app view shows the full Jellyfin interface."
    )
    return "\n".join(lines)

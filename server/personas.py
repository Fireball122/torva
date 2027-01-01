"""Selectable, editable personalities (Straight, Relaxed, Wild) with a per-device choice.

Built-in definitions ship in server/personas/<id>.yaml; edits made from the web page are stored as partial
overrides in <data_dir>/personas/<id>.yaml so an upgrade never loses them and "reset" is just deleting a file.
"""
from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

import yaml

from server.ui_bus import ALL_DEVICES

logger = logging.getLogger("torva.personas")

PERSONA_IDS = ("straight", "relaxed", "wild")
DEFAULT_ID = "relaxed"
BUILTIN_DIR = Path(__file__).resolve().parent / "personas"

KOKORO_VOICES = (
    "af_alloy", "af_aoede", "af_bella", "af_heart", "af_jessica", "af_kore", "af_nicole", "af_nova", "af_river",
    "af_sarah", "af_sky", "am_adam", "am_echo", "am_eric", "am_fenrir", "am_liam", "am_michael", "am_onyx",
    "am_puck", "am_santa", "bf_alice", "bf_emma", "bf_isabella", "bf_lily", "bm_daniel", "bm_fable", "bm_george",
    "bm_lewis",
)

PROFANITY_LINES = {
    "none": "Do not use profanity.",
    "mild": (
        "Mild profanity (damn, hell, crap, bullshit) is allowed, sparingly. "
        "Never slurs, never insults aimed at the user or any person or group."
    ),
}
CAR_LINE = (
    "The user is driving and hears you through a car speaker: at most two short sentences, no jokes unless asked, "
    "nothing that needs looking at a screen."
)
_LINE_FIELDS = ("filler_lines", "ack_lines", "degraded_lines", "switch_line")
_EDITABLE = (
    "name", "voice", "speed", "max_tokens", "max_sentences", "profanity", "prompt",
    "switch_line", "filler_lines", "ack_lines", "degraded_lines",
)


@dataclass(frozen=True)
class Persona:
    id: str
    name: str
    voice: str
    speed: float
    max_tokens: int
    max_sentences: int
    profanity: str
    prompt: str
    switch_line: str
    filler_lines: tuple[str, ...]
    ack_lines: tuple[str, ...]
    degraded_lines: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {f.name: getattr(self, f.name) for f in fields(self)}
        for key in ("filler_lines", "ack_lines", "degraded_lines"):
            out[key] = list(out[key])
        return out


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        logger.warning("could not read persona file %s: %s", path, exc)
        return {}
    return data if isinstance(data, dict) else {}


def parse_voice_spec(spec: str) -> list[tuple[str, float]]:
    """"bm_george" or a blend like "bm_george:0.35+am_michael:0.65" as [(voice, weight)]. Raises ValueError."""
    parts: list[tuple[str, float]] = []
    for raw in spec.split("+"):
        name, _, weight_raw = raw.strip().partition(":")
        try:
            weight = float(weight_raw) if weight_raw else 1.0
        except ValueError:
            raise ValueError(f"bad weight for {name}") from None
        if not name or weight <= 0:
            raise ValueError("voice weights must be greater than 0")
        parts.append((name, weight))
    if not parts or len(parts) > 3:
        raise ValueError("a blend takes one to three voices")
    return parts


def validate_fields(d: dict[str, Any]) -> list[str]:
    """Return human-readable problems with the given (possibly partial) persona fields."""
    from server.llm import _EMOJI_RE  # lazy: server.llm imports this module

    errors: list[str] = []

    def has_emoji(text: str) -> bool:
        return bool(_EMOJI_RE.search(text))

    if "voice" in d:
        # A single Kokoro voice or a blend of up to three ("bm_george:0.35+am_michael:0.65").
        try:
            unknown = [n for n, _w in parse_voice_spec(str(d["voice"])) if n not in KOKORO_VOICES]
        except ValueError as exc:
            errors.append(f"voice: {exc}")
        else:
            if unknown:
                errors.append(f"voice must be one of the installed Kokoro voices, got {d['voice']!r}")
    if "speed" in d:
        try:
            if not 0.7 <= float(d["speed"]) <= 1.3:
                errors.append("speed must be between 0.7 and 1.3")
        except (TypeError, ValueError):
            errors.append("speed must be a number")
    for key, lo, hi in (("max_tokens", 60, 600), ("max_sentences", 1, 8)):
        if key in d:
            try:
                if not lo <= int(d[key]) <= hi:
                    errors.append(f"{key} must be between {lo} and {hi}")
            except (TypeError, ValueError):
                errors.append(f"{key} must be a whole number")
    if "profanity" in d and d["profanity"] not in PROFANITY_LINES:
        errors.append("profanity must be none or mild")
    if "name" in d:
        name = str(d["name"])
        if not name.strip() or len(name) > 40 or has_emoji(name):
            errors.append("name must be 1 to 40 characters without emoji")
    if "prompt" in d:
        prompt = str(d["prompt"])
        if not prompt.strip():
            errors.append("prompt must not be empty")
        elif len(prompt) > 2500:
            errors.append("prompt must be at most 2500 characters")
        if has_emoji(prompt):
            errors.append("prompt must not contain emoji")
    for key in _LINE_FIELDS:
        if key not in d:
            continue
        value = d[key]
        lines = [value] if key == "switch_line" else value
        if not isinstance(lines, (list, tuple)):
            errors.append(f"{key} must be a list")
            continue
        if len(lines) > 12:
            errors.append(f"{key} may have at most 12 lines")
        for line in lines:
            text = str(line).strip()
            if not text:
                errors.append(f"{key} must not contain empty lines")
            elif len(text) > 120:
                errors.append(f"{key} lines must be at most 120 characters")
            elif has_emoji(text):
                errors.append(f"{key} must not contain emoji")
    return errors


def _build(pid: str, merged: dict[str, Any]) -> Persona:
    return Persona(
        id=pid,
        name=str(merged["name"]),
        voice=str(merged["voice"]),
        speed=float(merged["speed"]),
        max_tokens=int(merged["max_tokens"]),
        max_sentences=int(merged["max_sentences"]),
        profanity=str(merged["profanity"]),
        prompt=str(merged["prompt"]).strip(),
        switch_line=str(merged["switch_line"]),
        filler_lines=tuple(str(x) for x in merged["filler_lines"]),
        ack_lines=tuple(str(x) for x in merged["ack_lines"]),
        degraded_lines=tuple(str(x) for x in merged["degraded_lines"]),
    )


def load_all(data_dir: Path | None) -> dict[str, Persona]:
    out: dict[str, Persona] = {}
    for pid in PERSONA_IDS:
        merged = _read_yaml(BUILTIN_DIR / f"{pid}.yaml")
        if data_dir is not None:
            override = {k: v for k, v in _read_yaml(Path(data_dir) / "personas" / f"{pid}.yaml").items() if k in _EDITABLE}
            if override and not validate_fields(override):
                merged.update(override)
            elif override:
                logger.warning("ignoring invalid persona override for %s", pid)
        out[pid] = _build(pid, merged)
    return out


class PersonaState:
    """Active persona per device plus the default; mirrors ThemeState (file-backed, in-memory under tests)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._path: Path | None = None
        self._data_dir: Path | None = None
        self._personas: dict[str, Persona] = load_all(None)
        self.default = DEFAULT_ID
        self.devices: dict[str, str] = {}
        self._modes: dict[str, str] = {}
        self._rotation: dict[tuple[str, str], int] = {}

    def attach(self, path: Path | None, data_dir: Path | None) -> None:
        self._path = path
        self._data_dir = Path(data_dir) if data_dir else None
        self.default = DEFAULT_ID
        self.devices = {}
        self._personas = load_all(self._data_dir)
        if path is not None and path.exists():
            try:
                saved = json.loads(path.read_text(encoding="utf-8"))
                if saved.get("default") in PERSONA_IDS:
                    self.default = saved["default"]
                for dev, pid in (saved.get("devices") or {}).items():
                    if pid in PERSONA_IDS:
                        self.devices[str(dev)] = pid
            except (OSError, ValueError, AttributeError) as exc:
                logger.warning("could not read saved persona choice %s: %s", path, exc)

    def reload(self) -> None:
        self._personas = load_all(self._data_dir)

    def _save(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps({"default": self.default, "devices": self.devices}, indent=2), encoding="utf-8")
        except OSError as exc:
            logger.warning("could not save persona choice: %s", exc)

    # -- lookup ----------------------------------------------------------------------------------------
    def all(self) -> list[Persona]:
        return [self._personas[pid] for pid in PERSONA_IDS]

    def get(self, pid: str) -> Persona | None:
        return self._personas.get(pid)

    @staticmethod
    def _device_key(device: object) -> str | None:
        if device is ALL_DEVICES or not isinstance(device, str) or not device.strip():
            return None
        return device

    def active_id(self, device: object) -> str:
        key = self._device_key(device)
        return self.devices.get(key, self.default) if key else self.default

    def for_device(self, device: object) -> Persona:
        return self._personas[self.active_id(device)]

    # -- changes ---------------------------------------------------------------------------------------
    def set_default(self, pid: str) -> None:
        if pid not in PERSONA_IDS:
            raise ValueError(f"unknown persona {pid}")
        self.default = pid
        self._save()

    def set_device(self, device_id: str, pid: str) -> None:
        if pid not in PERSONA_IDS:
            raise ValueError(f"unknown persona {pid}")
        key = self._device_key(device_id)
        if key is None:
            self.set_default(pid)
            return
        self.devices[key] = pid
        self._save()

    def set_mode(self, device_id: str, mode: str) -> None:
        key = self._device_key(device_id)
        if key is not None:
            self._modes[key] = "car" if mode == "car" else "home"

    def mode_of(self, device_id: object) -> str:
        key = self._device_key(device_id)
        return self._modes.get(key, "home") if key else "home"

    def compose(self, device: object) -> str:
        persona = self.for_device(device)
        text = "PERSONALITY (style only, every rule above still wins):\n" + persona.prompt
        text += "\n" + PROFANITY_LINES.get(persona.profanity, PROFANITY_LINES["none"])
        if self.mode_of(device) == "car":
            text += "\n" + CAR_LINE
        return text

    def _rotate(self, kind: str, persona: Persona, lines: tuple[str, ...]) -> str:
        if not lines:
            return ""
        with self._lock:
            key = (persona.id, kind)
            idx = (self._rotation.get(key, -1) + 1) % len(lines)
            self._rotation[key] = idx
        return lines[idx]

    def pick_filler(self, device: object) -> str:
        p = self.for_device(device)
        return self._rotate("filler", p, p.filler_lines)

    def pick_ack(self, device: object) -> str:
        p = self.for_device(device)
        return self._rotate("ack", p, p.ack_lines)

    def degraded_line(self, device: object = ALL_DEVICES) -> str:
        p = self.for_device(device)
        return self._rotate("degraded", p, p.degraded_lines)

    # -- editing ---------------------------------------------------------------------------------------
    def save_override(self, pid: str, fields_in: dict[str, Any]) -> Persona:
        if pid not in PERSONA_IDS:
            raise ValueError(f"unknown persona {pid}")
        clean = {k: v for k, v in fields_in.items() if k in _EDITABLE}
        errors = validate_fields(clean)
        if errors:
            raise ValueError("; ".join(errors))
        if self._data_dir is None:
            raise ValueError("no data directory to save to")
        path = self._data_dir / "personas" / f"{pid}.yaml"
        current = _read_yaml(path)
        current.update(clean)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(current, sort_keys=False, allow_unicode=True), encoding="utf-8")
        self.reload()
        return self._personas[pid]

    def reset_override(self, pid: str) -> Persona:
        if pid not in PERSONA_IDS:
            raise ValueError(f"unknown persona {pid}")
        if self._data_dir is not None:
            (self._data_dir / "personas" / f"{pid}.yaml").unlink(missing_ok=True)
        self.reload()
        return self._personas[pid]


PERSONA = PersonaState()

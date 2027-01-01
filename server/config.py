"""Application configuration: your values from .env, tuning from config.yaml.

Everything about one home (addresses, keys, location) belongs in .env and nowhere else. A blank value switches that
feature off. `python -m server.config_check` explains what is missing or wrong.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger("torva.config")

SERVER_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SERVER_DIR.parent
STATIC_DIR = SERVER_DIR / "static"
TOOLS_DIR = SERVER_DIR / "tools"
CONFIG_YAML_PATH = SERVER_DIR / "config.yaml"
# "Torva", trained on synthetic voices only (scripts/train_default_wakeword.py). Your own enrollment replaces it.
DEFAULT_WAKE_MODEL = SERVER_DIR / "assets" / "wakeword" / "torva.onnx"
# TORVA_ENV_FILE picks another file. Real environment variables (docker compose, systemd) win over it.
ENV_PATH = Path(os.environ.get("TORVA_ENV_FILE") or PROJECT_ROOT / ".env")
load_dotenv(ENV_PATH, override=False)


def with_api_path(url: str) -> str:
    """The address as people copy it from the browser, plus the /api that Home Assistant and Immich calls need."""
    url = url.strip().rstrip("/")
    return url if not url or url.endswith("/api") else f"{url}/api"


class Settings(BaseSettings):
    """Runtime settings for Torva server (environment/.env compatible)."""

    model_config = SettingsConfigDict(
        env_ignore_empty=True,  # "KEY=" in .env means "not set", not an empty number
        extra="ignore",
    )

    server_host: str = Field(default="0.0.0.0")
    server_port: int = Field(default=8765)

    # Any OpenAI-compatible endpoint (Ollama, llama.cpp, vLLM, LiteLLM, a cloud provider)
    llm_base_url: str = Field(default="")
    llm_fallback_url: str = Field(default="")
    llm_api_key: str = Field(default="")
    llm_endpoints_json: str = Field(default="")
    llm_model: str = Field(default="")
    llm_fallback_model: str = Field(default="")
    llm_timeout_seconds: float = Field(default=25.0)
    # For a small model or a computer without a graphics card: a short prompt and the most useful tools only.
    llm_compact: bool = Field(default=False)
    llm_max_tokens: int = Field(default=180)
    llm_temperature: float = Field(default=0.4)
    cloud_fallback_enabled: bool = Field(default=False)
    gemini_api_key: str = Field(default="")
    groq_api_key: str = Field(default="")

    # CPU Speech-to-Text (Faster-Whisper)
    whisper_model: str = Field(default="distil-small.en")
    whisper_device: str = Field(default="cpu")
    whisper_compute_type: str = Field(default="int8")
    # parakeet = NVIDIA Parakeet TDT 0.6b v2 (int8, CPU), with Whisper as the fallback when it cannot run.
    stt_engine: str = Field(default="whisper")
    whisper_cpu_threads: int = Field(default=4)
    # Recognition quality. The same keys under audio.stt in config.yaml override these (see server/stt.py).
    whisper_beam_size: int = Field(default=5)
    # Normalize the (very quiet) far-field mic before Whisper: server/audio_dsp.py.
    whisper_condition_audio: bool = Field(default=True)
    # "prompt" feeds the vocabulary glossary as initial_prompt, "hotwords" as hotwords, "off" neither.
    whisper_prompt_mode: str = Field(default="prompt")
    # Keep it short: a 300 character glossary made distil-small.en loop (see server/stt.py MAX_PROMPT_CHARS).
    whisper_prompt_chars: int = Field(default=120)
    # Rewrite transcript spans that sound like a vocabulary entry (server/vocab.py).
    whisper_correct_vocab: bool = Field(default=True)
    whisper_no_speech_threshold: float = Field(default=0.6)
    whisper_log_prob_threshold: float = Field(default=-1.0)

    # CPU Text-to-Speech (Kokoro-FastAPI primary, Piper / Wyoming-Piper fallback)
    kokoro_base_url: str = Field(default="")
    kokoro_voice: str = Field(default="bm_george")
    kokoro_speed: float = Field(default=0.96)
    kokoro_onnx_model: str = Field(default="")
    kokoro_onnx_voices: str = Field(default="")
    piper_bin: str = Field(default="piper")
    piper_model_path: str = Field(default="")
    wyoming_piper_host: str = Field(default="")
    wyoming_piper_port: int = Field(default=10200)
    wyoming_piper_voice: str = Field(default="en_US-amy-medium")
    # Comma-separated, first available wins. Names: kokoro-onnx, kokoro, piper, wyoming-piper.
    # Kokoro ONNX sounds best (0.26-0.40 RTF on 6 CPU threads); Wyoming-Piper is about ten times faster.
    tts_backend_order: str = Field(default="kokoro-onnx,kokoro,piper,wyoming-piper")

    # Tool endpoints: blank means the feature is off (TOOL_NEEDS below)
    desktop_pc_ip: str = Field(default="")
    desktop_pc_mac: str = Field(default="")
    desktop_pc_broadcast: str = Field(default="255.255.255.255")
    server_ssh_target: str = Field(default="")
    ha_url: str = Field(default="")
    ha_token: str = Field(default="")
    jellyfin_url: str = Field(default="")
    jellyfin_api_key: str = Field(default="")
    immich_url: str = Field(default="")
    immich_api_key: str = Field(default="")

    # New tool/runtime endpoints
    osrm_url: str = Field(default="https://router.project-osrm.org")
    nominatim_url: str = Field(default="https://nominatim.openstreetmap.org")
    data_dir: str = Field(default="data")

    # Display timings
    idle_wallpaper_seconds: int = Field(default=90)
    wallpaper_rotate_seconds: int = Field(default=45)

    @field_validator("ha_url", "immich_url")
    @classmethod
    def _with_api_path(cls, value: str) -> str:
        return with_api_path(value)


def get_settings() -> Settings:
    """Return a freshly constructed Settings instance."""
    return Settings()


# What a tool cannot work without: spoken name, then (Settings field, .env variable) pairs.
TOOL_NEEDS: dict[str, tuple[str, tuple[tuple[str, str], ...]]] = {
    "desktop_pc": ("Your desktop PC", (("desktop_pc_ip", "DESKTOP_PC_IP"),)),
    "server_disk": ("The disk check", (("server_ssh_target", "SERVER_SSH_TARGET"),)),
    "home_assistant": ("Home Assistant", (("ha_url", "HA_URL"), ("ha_token", "HA_TOKEN"))),
    "media_jellyfin": ("Jellyfin", (("jellyfin_url", "JELLYFIN_URL"), ("jellyfin_api_key", "JELLYFIN_API_KEY"))),
    "media_grabber": ("Jellyfin", (("jellyfin_url", "JELLYFIN_URL"), ("jellyfin_api_key", "JELLYFIN_API_KEY"))),
}


def not_set_up(tool: str, settings: Settings) -> dict[str, Any] | None:
    """The reply for a tool whose settings are blank, or None when it has what it needs."""
    label, needs = TOOL_NEEDS.get(tool, ("", ()))
    missing = [env for field, env in needs if not getattr(settings, field, "")]
    if not missing:
        return None
    return {
        "summary": f"{label} isn't set up yet. Add it to Torva's settings file and restart me.",
        "not_set_up": missing,
        "telemetry": {
            "title": label,
            "subtitle": "Not set up",
            "status": "warn",
            "metrics": [{"label": "Add to .env", "value": ", ".join(missing)}],
        },
    }


def place_search(place: str, cfg: dict[str, Any], near_home: bool = False) -> dict[str, Any]:
    """Nominatim search parameters: limited to your country when one is set, preferring what is close when asked."""
    params: dict[str, Any] = {"q": place, "format": "json", "limit": 1}
    loc = cfg.get("location") or {}
    if loc.get("country"):
        params["countrycodes"] = str(loc["country"]).lower()
    if near_home and loc.get("latitude") not in (None, "") and loc.get("longitude") not in (None, ""):
        lat, lon = float(loc["latitude"]), float(loc["longitude"])
        params["viewbox"] = f"{lon - 1:.3f},{lat + 1:.3f},{lon + 1:.3f},{lat - 1:.3f}"
    return params


class LocationNotSet(ValueError):
    """No home location in .env; the message is fit to read aloud."""

    def __init__(self) -> None:
        super().__init__("I don't know where home is yet. Set the location in Torva's settings file, or name a place")


def home_location(cfg: dict[str, Any]) -> tuple[float, float, str]:
    """(latitude, longitude, name) of home."""
    loc = cfg.get("location") or {}
    if loc.get("latitude") in (None, "") or loc.get("longitude") in (None, ""):
        raise LocationNotSet
    return float(loc["latitude"]), float(loc["longitude"]), str(loc.get("name") or "Home")


def _split(raw: str, sep: str = ",") -> list[str]:
    return [part.strip() for part in raw.split(sep) if part.strip()]


def parse_nodes(raw: str) -> list[dict[str, Any]]:
    """HOMELAB_NODES: "nas=192.168.1.20:22,media=192.168.1.21:8096/22" (several ports are split by a slash)."""
    nodes = []
    for part in _split(raw):
        name, eq, address = part.partition("=")
        host, _, ports = address.strip().partition(":")
        numbers = [p.strip() for p in ports.split("/") if p.strip()]
        if not eq or not name.strip() or not host or not all(p.isdigit() for p in numbers):
            raise ValueError(f"HOMELAB_NODES: {part!r} should look like name=192.168.1.20:22")
        nodes.append({"name": name.strip(), "host": host, "role": "", "ports": [int(p) for p in numbers] or [22]})
    return nodes


def parse_sensors(raw: str) -> dict[str, str]:
    """HOMELAB_SENSORS: "ups_charge=sensor.ups_battery,wan_status=binary_sensor.wan"."""
    found = {}
    for part in _split(raw):
        key, eq, entity = part.partition("=")
        if not eq or key.strip() not in SENSOR_ROLES or "." not in entity:
            raise ValueError(f"HOMELAB_SENSORS: {part!r} should look like ups_charge=sensor.name ({', '.join(SENSOR_ROLES)})")
        found[key.strip()] = entity.strip()
    return found


def parse_feed(raw: str) -> list[str]:
    """NEWS_LOCAL_FEED: "Name of the paper=https://example.com/rss"."""
    name, eq, url = raw.partition("=")
    if not eq or not url.strip().startswith(("http://", "https://")):
        raise ValueError("NEWS_LOCAL_FEED should look like Name=https://example.com/rss")
    return [name.strip(), url.strip()]


SENSOR_ROLES = ("cluster_nodes", "ups_charge", "ups_status", "wan_status", "wan_download", "wan_upload")

# .env variable -> (path in the runtime config, how to read it). Set variables win over config.yaml.
ENV_OVERRIDES: dict[str, tuple[tuple[str, ...], Any]] = {
    "TORVA_LOCATION": (("location", "name"), str),
    "TORVA_LATITUDE": (("location", "latitude"), float),
    "TORVA_LONGITUDE": (("location", "longitude"), float),
    "TORVA_TIMEZONE": (("location", "timezone"), str),
    "TORVA_COUNTRY": (("location", "country"), str),
    "TORVA_TRUSTED_PEERS": (("auth", "trusted_peers"), _split),
    "LLM_API_KEY": (("llm", "api_key"), str),
    "JELLYFIN_URL": (("tools", "music", "jellyfin_url"), str),
    "JELLYFIN_API_KEY": (("tools", "music", "api_key"), str),
    "JELLYFIN_MUSIC_DIR": (("tools", "media_grabber", "jellyfin_music_dir"), str),
    "JELLYFIN_SSH_TARGET": (("tools", "media_grabber", "ssh_target"), str),
    "MUSIC_DOWNLOAD_DIR": (("tools", "media_grabber", "local_music_dir"), str),
    "HA_URL": (("tools", "homelab", "ha_url"), with_api_path),
    "HA_TOKEN": (("tools", "homelab", "ha_token"), str),
    "HOMELAB_NODES": (("tools", "homelab", "nodes"), parse_nodes),
    "HOMELAB_SENSORS": (("tools", "homelab", "sensors"), parse_sensors),
    "NEWS_LOCAL_FEED": (("tools", "news", "feeds", "local"), parse_feed),
    "PROTECTED_ENTITIES": (("safety", "protected_entities"), _split),
    "IMMICH_URL": (("slideshow", "immich_url"), with_api_path),
    "IMMICH_API_KEY": (("slideshow", "immich_api_key"), str),
    "IMMICH_ALBUM": (("slideshow", "immich_album"), str),
    "MUSIC_PROVIDER": (("tools", "music", "provider"), str.lower),
    "SLIDESHOW_SOURCE": (("slideshow", "source"), str),
}


_yaml_cache: dict[str, Any] | None = None
_yaml_mtime: float = 0.0
_yaml_lock = threading.Lock()
_wake_state_cache: dict[str, Any] | None = None
_wake_state_mtime: float = 0.0


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def wake_state_path() -> Path:
    """Return the active wake-word state file path."""
    base = os.environ.get("TORVA_WAKEWORD_DIR", "data/wakeword")
    p = Path(base)
    if not p.is_absolute():
        p = PROJECT_ROOT / p
    return p / "active.json"


def _default_wake_state() -> dict[str, Any]:
    try:
        info = json.loads(DEFAULT_WAKE_MODEL.with_suffix(".json").read_text(encoding="utf-8"))
    except OSError:
        return {}
    return {"phrase": info["phrase"], "slug": info["phrase"], "active_model": str(DEFAULT_WAKE_MODEL), "threshold": info["threshold"]}


def read_wake_state() -> dict[str, Any]:
    """The enrolled phrase and its model (data/wakeword/active.json), or the wake word that ships with Torva."""
    global _wake_state_cache, _wake_state_mtime
    path = wake_state_path()
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return _default_wake_state()
    if _wake_state_cache is not None and mtime == _wake_state_mtime:
        return dict(_wake_state_cache)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    _wake_state_cache = data if isinstance(data, dict) else {}
    _wake_state_mtime = mtime
    return dict(_wake_state_cache)


def write_wake_state(state: dict[str, Any]) -> None:
    """Persist active wake-word state atomically."""
    global _wake_state_cache, _wake_state_mtime
    path = wake_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(path)
    _wake_state_cache = dict(state)
    try:
        _wake_state_mtime = path.stat().st_mtime
    except OSError:
        _wake_state_mtime = 0.0


def load_runtime_config() -> dict[str, Any]:
    """Load server/config.yaml, applying env secret overrides and active wake state."""
    global _yaml_cache, _yaml_mtime
    with _yaml_lock:
        try:
            mtime = CONFIG_YAML_PATH.stat().st_mtime
        except OSError:
            mtime = 0.0
        if _yaml_cache is None or mtime != _yaml_mtime:
            data: dict[str, Any] = {}
            if CONFIG_YAML_PATH.exists():
                loaded = yaml.safe_load(CONFIG_YAML_PATH.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            _yaml_cache = data
            _yaml_mtime = mtime

    cfg = json.loads(json.dumps(_yaml_cache or {}))

    def _set(path: tuple[str, ...], value: Any) -> None:
        node = cfg
        for key in path[:-1]:
            node = node.setdefault(key, {})
        node[path[-1]] = value

    for env_key, (path, read) in ENV_OVERRIDES.items():
        raw = os.environ.get(env_key, "").strip()
        if not raw:
            continue
        try:
            _set(path, read(raw))
        except ValueError as exc:  # reported in full by config_check; one typo must not stop the rest
            logger.warning("ignoring %s: %s", env_key, exc)

    base_dir = cfg.setdefault("data", {}).get("data_dir", "data")
    if env_dir := os.environ.get("TORVA_DATA_DIR"):
        cfg["data"]["data_dir"] = env_dir
        base_dir = env_dir
    if env_ww := os.environ.get("TORVA_WAKEWORD_DIR"):
        cfg.setdefault("wakeword", {})["data_dir"] = env_ww
    cfg["_project_root"] = str(PROJECT_ROOT)
    cfg["_data_dir_abs"] = str((PROJECT_ROOT / base_dir).resolve())
    ww_dir = cfg.get("wakeword", {}).get("data_dir", "data/wakeword")
    ww_path = Path(ww_dir)
    if not ww_path.is_absolute():
        ww_path = PROJECT_ROOT / ww_path
    cfg["_wakeword_dir_abs"] = str(ww_path.resolve())

    # Active wake-word enrollment state takes precedence over YAML defaults.
    state = read_wake_state()
    if state:
        ww = cfg.setdefault("wakeword", {})
        for key in ("phrase", "active_model", "slug", "threshold", "trained_at"):
            if state.get(key) not in (None, ""):
                ww[key] = state[key]
    return cfg


def config_data_dir(cfg: dict[str, Any] | None = None) -> Path:
    """Return the absolute data directory from runtime config."""
    cfg = cfg or load_runtime_config()
    return Path(cfg.get("_data_dir_abs") or (PROJECT_ROOT / "data"))


def wake_feedback_dir() -> Path:
    """Clips you flagged as missed or false wakes; the trainer reads them."""
    override = os.environ.get("TORVA_WAKE_FEEDBACK_DIR", "").strip()
    return Path(override) if override else config_wakeword_dir() / "feedback"


def config_wakeword_dir(cfg: dict[str, Any] | None = None) -> Path:
    """Return the absolute wake-word data directory."""
    if env_ww := os.environ.get("TORVA_WAKEWORD_DIR"):
        p = Path(env_ww)
        return p if p.is_absolute() else (PROJECT_ROOT / p)
    cfg = cfg or load_runtime_config()
    return Path(cfg.get("_wakeword_dir_abs") or (PROJECT_ROOT / "data/wakeword"))

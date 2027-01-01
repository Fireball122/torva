"""Asks a few questions and writes the answers to .env: `python -m server.setup_wizard`.

Every question can be skipped with Enter, and running it again keeps what is already there. setup.sh and setup.ps1
start it inside the container, so nothing but Docker is needed on the host.
"""
from __future__ import annotations

import argparse
import getpass
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
from dotenv import dotenv_values

from server.config import PROJECT_ROOT, with_api_path

BUNDLED_URL = "http://ollama:11434/v1"
BUNDLED_MODEL = "granite4:3b"
_GEOCODER = "https://geocoding-api.open-meteo.com/v1/search"
_PLAIN = re.compile(r"[\w.:/@,=+-]*")


def set_values(text: str, values: dict[str, str]) -> str:
    """`text` (an .env file) with these keys set in place, comments and order untouched."""
    for key, value in values.items():
        if "'" in value or "\n" in value:
            raise ValueError(f"{key} cannot contain a quote or a line break")
        line = f"{key}={value}" if _PLAIN.fullmatch(value) else f"{key}='{value}'"
        # The live line first; only without one is a commented-out example taken over.
        for pattern in (rf"^{key}=.*$", rf"^# {key}=.*$"):
            text, hits = re.subn(pattern, lambda _m, line=line: line, text, count=1, flags=re.M)
            if hits:
                break
        else:
            text = f"{text.rstrip()}\n{line}\n"
    return text


def reachable_from_here(url: str, in_docker: bool) -> str:
    """A complete address. "localhost" means the container itself in Docker, so it becomes the host's name there."""
    url = url.strip().rstrip("/")
    if "://" not in url:
        url = f"http://{url}"
    parts = urlsplit(url)
    if in_docker and parts.hostname in {"localhost", "127.0.0.1"}:
        port = f":{parts.port}" if parts.port else ""
        parts = parts._replace(netloc=f"host.docker.internal{port}")
    return urlunsplit(parts)


def llm_address(url: str) -> str:
    """OpenAI-compatible servers answer under /v1, which people leave out."""
    return url if urlsplit(url).path.strip("/") else f"{url}/v1"


def find_places(city: str) -> list[dict[str, Any]]:
    name, _, region = (part.strip() for part in city.partition(","))
    reply = httpx.get(_GEOCODER, params={"name": name, "count": 10 if region else 5}, timeout=15)
    reply.raise_for_status()
    found = reply.json().get("results") or []
    wanted = region.lower()
    near = [p for p in found if wanted in {str(p.get(k, "")).lower() for k in ("admin1", "country", "country_code")}]
    return (near or found)[:5]


def place_values(place: dict[str, Any]) -> dict[str, str]:
    return {
        "TORVA_LOCATION": str(place["name"]).replace("'", ""),
        "TORVA_LATITUDE": f"{place['latitude']:.4f}",
        "TORVA_LONGITUDE": f"{place['longitude']:.4f}",
        "TORVA_TIMEZONE": str(place.get("timezone") or "UTC"),
        "TORVA_COUNTRY": str(place.get("country_code") or "").lower(),
    }


def _ask(question: str, secret: bool = False) -> str:
    return (getpass.getpass if secret else input)(f"  {question}: ").strip()


def _choose(options: list[str]) -> int:
    for number, option in enumerate(options, 1):
        print(f"    {number}  {option}")
    while True:
        answer = _ask(f"Number (Enter = 1, of {len(options)})") or "1"
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return int(answer) - 1
        print("  Please type one of the numbers.")


def _title(number: int, text: str, current: str = "") -> None:
    print(f"\n{number}. {text}")
    if current:
        print(f"  Now: {current}. Enter keeps it.")


def _failure(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return "the key was refused" if code in {401, 403} else f"it answered with error {code}"
    return "nothing answered there"


def ask_home(now: dict[str, Any]) -> dict[str, str]:
    _title(1, "Where do you live? For weather, time and directions. Example: Denver, Colorado", now.get("TORVA_LOCATION") or "")
    while city := _ask("City (Enter = skip)"):
        try:
            places = find_places(city)
        except (httpx.HTTPError, ValueError) as exc:
            print(f"  Could not look that up ({_failure(exc)}). You can fill in TORVA_LATITUDE and the others in .env later.")
            return {}
        if not places:
            print("  No such place. Try the nearest larger town.")
            continue
        labels = [", ".join(str(p[k]) for k in ("name", "admin1", "country") if p.get(k)) for p in places]
        return place_values(places[_choose(labels) if len(places) > 1 else 0])
    return {}


def ask_model(now: dict[str, Any], in_docker: bool) -> dict[str, str]:
    current = now.get("LLM_BASE_URL") or ""
    _title(2, "The language model answers everything that is not a simple command.", current)
    if in_docker and not current:
        print("  Enter uses a small free model that runs right here (about 2 GB, plus the Ollama image on first run; 8 GB of memory advised).")
    print("  Already running Ollama, LM Studio, llama.cpp or similar? Type its address, like http://192.168.1.20:11434")
    while address := _ask("Address"):
        url = llm_address(reachable_from_here(address, in_docker))
        key = _ask("Key (Enter = none)", secret=True)
        try:
            reply = httpx.get(f"{url}/models", headers={"Authorization": f"Bearer {key}"} if key else {}, timeout=10)
            reply.raise_for_status()
            models = [str(m["id"]) for m in reply.json()["data"]]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            print(f"  {url}: {_failure(exc)}.")
            if "host.docker.internal" in url:
                print("  Ollama only listens to its own computer by default. Set OLLAMA_HOST=0.0.0.0 for it and restart it.")
            continue
        if not models:
            print("  That server has no model yet. Load one there and try again.")
            continue
        print("  Which model? It must support tool calling.")
        model = models[_choose(models[:20]) if len(models) > 1 else 0]
        return {"LLM_BASE_URL": url, "LLM_MODEL": model, "LLM_API_KEY": key, "LLM_COMPACT": "", "COMPOSE_PROFILES": ""}
    if current or not in_docker:
        return {}
    return {"LLM_BASE_URL": BUNDLED_URL, "LLM_MODEL": BUNDLED_MODEL, "LLM_API_KEY": "", "LLM_COMPACT": "1", "COMPOSE_PROFILES": "llm"}


def _ask_service(prefix: str, key_name: str, example: str, path: str, header: str, in_docker: bool) -> dict[str, str]:
    while address := _ask(f"Address, like {example} (Enter = skip)"):
        url = reachable_from_here(address, in_docker)
        key = _ask("Key or token", secret=True)
        try:
            base = with_api_path(url) if prefix == "HA" else url
            httpx.get(f"{base}{path}", headers={header: f"Bearer {key}" if header == "Authorization" else key}, timeout=10).raise_for_status()
        except (httpx.HTTPError, ValueError) as exc:
            print(f"  {url}: {_failure(exc)}. Try again, or press Enter to skip.")
            continue
        print("  Connected.")
        return {f"{prefix}_URL": url, key_name: key}
    return {}


def run(env_file: Path, example: Path, in_docker: bool) -> None:
    text = (env_file if env_file.is_file() else example).read_text(encoding="utf-8")
    now = dotenv_values(env_file) if env_file.is_file() else {}
    print("Torva setup. Four questions; Enter skips any of them. You can run this again at any time.")
    answers = ask_home(now)
    answers |= ask_model(now, in_docker)
    _title(3, "Home Assistant, for lights and switches. Token: your profile, Security, Long-lived access tokens", now.get("HA_URL") or "")
    answers |= _ask_service("HA", "HA_TOKEN", "http://192.168.1.20:8123", "/", "Authorization", in_docker)
    _title(4, "Jellyfin, for your music and movies. Key: Dashboard, API Keys", now.get("JELLYFIN_URL") or "")
    answers |= _ask_service("JELLYFIN", "JELLYFIN_API_KEY", "http://192.168.1.20:8096", "/System/Info", "X-Emby-Token", in_docker)
    env_file.write_text(set_values(text, answers), encoding="utf-8", newline="\n")
    print(f"\nSaved to {'.env' if in_docker else env_file}. More settings are explained inside that file.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", type=Path, default=PROJECT_ROOT, help="folder that holds .env and .env.example")
    parser.add_argument("--docker", action="store_true", help="the answers are for the Docker setup")
    args = parser.parse_args()
    try:
        run(args.dir / ".env", args.dir / ".env.example", args.docker)
    except (EOFError, KeyboardInterrupt):
        print("\nStopped. Nothing was saved.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

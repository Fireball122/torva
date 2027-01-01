"""Shared test setup."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# A made-up home, set before the server is imported. Your own .env is never read by a test.
os.environ.update(
    TORVA_ENV_FILE=os.devnull,
    TORVA_LOCATION="Denver, CO", TORVA_LATITUDE="39.7392", TORVA_LONGITUDE="-104.9903",
    TORVA_TIMEZONE="America/Denver", TORVA_COUNTRY="us",
    LLM_BASE_URL="http://127.0.0.1:8097/v1", LLM_MODEL="test-model",
    LLM_FALLBACK_URL="http://127.0.0.1:4005/v1", LLM_FALLBACK_MODEL="test-fallback",
    JELLYFIN_URL="http://192.168.50.20:8096", HA_URL="http://192.168.50.30:8123", IMMICH_URL="http://192.168.50.30:2283",
    DESKTOP_PC_IP="192.168.50.50", DESKTOP_PC_MAC="00-00-5E-00-53-01", SERVER_SSH_TARGET="user@server",
    HOMELAB_NODES="homeserver=192.168.50.10:8765/22,nas=192.168.50.30:22", PROTECTED_ENTITIES="switch.main_pc_desktop",
    TORVA_TRUSTED_PEERS="100.64.0.7", NEWS_LOCAL_FEED="Denver Post=https://www.example.com/feed",
)

from server.speakers import SPEAKERS
from server.speech_models import MODELS


@pytest.fixture(autouse=True)
def _no_real_parakeet(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the real Parakeet model out of tests. Where onnx-asr is installed (the production host), every test
    server would load its own copy: that reached 19 GB and deadlocked the run."""
    monkeypatch.setitem(sys.modules, "onnx_asr", None)


@pytest.fixture(autouse=True)
def _no_speech_models(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No test server downloads the small speech models or touches the household's voices."""
    monkeypatch.setattr(MODELS, "preload", lambda *_: True)
    monkeypatch.setattr(MODELS, "_ready", {})
    monkeypatch.setattr(SPEAKERS, "_path", tmp_path / "speakers.json")
    monkeypatch.setattr(SPEAKERS, "_voices", None)

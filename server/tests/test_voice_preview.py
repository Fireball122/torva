"""Voice audition: Kokoro preview parsing, the preview routes and the dev console proxy and picks."""
from __future__ import annotations

from typing import Any

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

import server.main as main_mod
from server.config import Settings
from server.tts import StreamingTTS


class _StubKokoro:
    def __init__(self) -> None:
        self.voice_arg: Any = None

    def get_voices(self) -> list[str]:
        return ["bm_george", "bf_emma"]

    def get_voice_style(self, name: str) -> np.ndarray:
        return np.ones((510, 1, 256), dtype=np.float32) * (1 if name == "bm_george" else 3)

    def create(self, text: str, voice: Any, speed: float, lang: str) -> tuple[np.ndarray, int]:
        self.voice_arg = voice
        return np.zeros(2400, dtype=np.float32), 24000


@pytest.fixture
def stub(monkeypatch: pytest.MonkeyPatch) -> _StubKokoro:
    kokoro = _StubKokoro()
    monkeypatch.setattr(StreamingTTS, "_load_kokoro_locked", lambda self: kokoro)
    return kokoro


@pytest.fixture
def tts() -> StreamingTTS:
    return StreamingTTS(Settings())


def test_single_voice_passes_plain_name(tts: StreamingTTS, stub: _StubKokoro) -> None:
    wav = tts._preview_sync("hello", "bm_george", 1.0)
    assert wav and wav[:4] == b"RIFF"
    assert stub.voice_arg == "bm_george"


def test_blend_passes_weighted_style(tts: StreamingTTS, stub: _StubKokoro) -> None:
    tts._preview_sync("hello", "bm_george:0.5+bf_emma:0.5", 1.0)
    assert isinstance(stub.voice_arg, np.ndarray)
    assert stub.voice_arg.dtype == np.float32
    assert np.allclose(stub.voice_arg, 2.0)


def test_unknown_voice_and_too_many_parts_raise(tts: StreamingTTS, stub: _StubKokoro) -> None:
    with pytest.raises(ValueError, match="unknown voice"):
        tts._preview_sync("hello", "zz_nobody", 1.0)
    with pytest.raises(ValueError):
        tts._preview_sync("hello", "bm_george+bm_george+bf_emma+bf_emma", 1.0)
    with pytest.raises(ValueError):
        tts._preview_sync("hello", "bm_george:0+bf_emma:1", 1.0)


def test_voice_list_shape(tts: StreamingTTS, stub: _StubKokoro) -> None:
    assert tts.voice_list() == [
        {"id": "bf_emma", "accent": "british", "gender": "female"},
        {"id": "bm_george", "accent": "british", "gender": "male"},
    ]


@pytest.fixture
def client(stub: _StubKokoro):
    with TestClient(main_mod.create_app(preload_stt=False)) as c:
        yield c


def test_preview_route(client: TestClient) -> None:
    ok = client.post("/api/tts/preview", json={"text": "hello", "voice": "bm_george", "speed": 1.0})
    assert ok.status_code == 200 and ok.content[:4] == b"RIFF"
    assert client.post("/api/tts/preview", json={"text": "", "voice": "bm_george", "speed": 1.0}).status_code == 422
    assert client.post("/api/tts/preview", json={"text": "x" * 301, "voice": "bm_george", "speed": 1.0}).status_code == 422
    assert client.post("/api/tts/preview", json={"text": "hello", "voice": "bm_george", "speed": 2.0}).status_code == 422
    assert client.post("/api/tts/preview", json={"text": "hello", "voice": "nope", "speed": 1.0}).status_code == 422


def test_voices_route(client: TestClient) -> None:
    body = client.get("/api/tts/voices").json()
    assert [v["id"] for v in body["voices"]] == ["bf_emma", "bm_george"]
    assert "default" in body


@pytest.fixture
def dev_client(monkeypatch: pytest.MonkeyPatch, tmp_path, stub: _StubKokoro):
    monkeypatch.setattr(main_mod, "DEV_MODE", True)
    with TestClient(main_mod.create_app(preload_stt=False)) as c:
        c.app.state.runtime.cfg["_data_dir_abs"] = str(tmp_path)
        yield c


def test_dev_proxy_returns_502_when_upstream_is_down(dev_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    class _Down:
        def __init__(self, *a: Any, **k: Any) -> None: ...

        async def __aenter__(self) -> "_Down":
            return self

        async def __aexit__(self, *a: Any) -> None:
            return None

        async def get(self, *a: Any, **k: Any) -> Any:
            raise httpx.ConnectError("down")

        post = get

    monkeypatch.setattr("server.dev_console.httpx.AsyncClient", _Down)
    r = dev_client.get("/api/dev/voice/voices")
    assert r.status_code == 502 and r.json() == {"detail": "Torva server unreachable"}
    r = dev_client.post("/api/dev/voice/preview", json={"text": "hi", "voice": "bm_george", "speed": 1.0})
    assert r.status_code == 502


def test_picks_round_trip_and_validation(dev_client: TestClient) -> None:
    assert dev_client.get("/api/dev/voice/picks").json() == {"favorites": [], "personas": {}}
    body = {"favorites": ["bm_lewis"], "personas": {"wild": {"voice": "bm_lewis", "speed": 1.04}}}
    assert dev_client.post("/api/dev/voice/picks", json=body).status_code == 200
    assert dev_client.get("/api/dev/voice/picks").json() == body
    bad = {"favorites": [], "personas": {"bogus": {"voice": "bm_lewis", "speed": 1.0}}}
    assert dev_client.post("/api/dev/voice/picks", json=bad).status_code == 422
    fast = {"favorites": [], "personas": {"wild": {"voice": "bm_lewis", "speed": 2.0}}}
    assert dev_client.post("/api/dev/voice/picks", json=fast).status_code == 422

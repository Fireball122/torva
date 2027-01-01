"""Personalities: built-ins, overrides, validation, per-device state, prompt composition, router and REST."""
from __future__ import annotations

import asyncio
import re

import pytest
import yaml
from fastapi.testclient import TestClient

import server.main as main_mod
from server import personas as pm
from server.config import Settings
from server.llm import LLMBrain, _EMOJI_RE
from server.personas import KOKORO_VOICES, PERSONA, PERSONA_IDS, PersonaState, load_all, validate_fields
from server.router import try_route
from server.timers import TimerManager
from server.tool_loader import ToolRegistry
from server.tts import StreamingTTS
from server.ui_bus import ALL_DEVICES, CURRENT_DEVICE


def test_builtins_load_with_valid_fields() -> None:
    loaded = load_all(None)
    assert set(loaded) == set(PERSONA_IDS)
    for p in loaded.values():
        assert p.voice in KOKORO_VOICES
        assert 0.7 <= p.speed <= 1.3
        assert p.prompt and p.switch_line and p.filler_lines and p.ack_lines and p.degraded_lines
        assert validate_fields(p.to_dict() | {"id": p.id}) == []
        for text in (p.prompt, p.switch_line, *p.filler_lines, *p.ack_lines, *p.degraded_lines):
            assert not _EMOJI_RE.search(text)
    assert loaded["wild"].profanity == "mild" and loaded["straight"].profanity == "none"


def test_override_merges_partial_fields(tmp_path) -> None:
    (tmp_path / "personas").mkdir()
    (tmp_path / "personas" / "wild.yaml").write_text(yaml.safe_dump({"speed": 1.1}), encoding="utf-8")
    wild = load_all(tmp_path)["wild"]
    assert wild.speed == 1.1 and wild.voice == "bm_lewis" and wild.profanity == "mild"


@pytest.mark.parametrize(
    "bad",
    [
        {"voice": "zz_nobody"},
        {"speed": 2.0},
        {"prompt": "Be nice \U0001F600"},
        {"prompt": "x" * 3000},
        {"prompt": "   "},
        {"max_sentences": 12},
        {"max_tokens": 10},
        {"profanity": "heavy"},
        {"filler_lines": ["ok"] * 13},
        {"ack_lines": ["x" * 121]},
        {"ack_lines": [""]},
    ],
)
def test_validate_rejects(bad) -> None:
    assert validate_fields(bad)


def test_state_round_trip_and_sentinel(tmp_path) -> None:
    path = tmp_path / "persona.json"
    state = PersonaState()
    state.attach(path, None)
    state.set_device("phone-pixel", "wild")
    state.set_default("straight")
    again = PersonaState()
    again.attach(path, None)
    assert again.default == "straight"
    assert again.for_device("phone-pixel").id == "wild"
    assert again.for_device("echo-show-5").id == "straight"
    assert again.for_device(ALL_DEVICES).id == "straight"
    assert again.for_device(None).id == "straight"
    with pytest.raises(ValueError):
        again.set_default("bogus")


def test_compose_lines() -> None:
    state = PersonaState()
    state.set_default("relaxed")
    state.set_device("phone-x", "wild")
    wild = state.compose("phone-x")
    assert "every rule above still wins" in wild and "Mild profanity" in wild and "hears you through a car speaker" not in wild
    relaxed = state.compose("echo")
    assert "Do not use profanity." in relaxed and "Mild profanity" not in relaxed
    state.set_mode("phone-x", "car")
    assert "hears you through a car speaker" in state.compose("phone-x")
    assert "hears you through a car speaker" not in state.compose("echo")


def test_filler_rotation_never_repeats() -> None:
    state = PersonaState()
    picks = [state.pick_filler("d") for _ in range(8)]
    assert all(a != b for a, b in zip(picks, picks[1:]))


def test_system_prompt_ends_with_persona_block() -> None:
    brain = LLMBrain(Settings(), ToolRegistry(Settings()))
    PERSONA.set_device("phone-w", "wild")
    token = CURRENT_DEVICE.set("phone-w")
    try:
        prompt = asyncio.run(brain._system_prompt())
    finally:
        CURRENT_DEVICE.reset(token)
        PERSONA.devices.pop("phone-w", None)
    assert "PERSONALITY (style only" in prompt and "Mild profanity" in prompt
    assert prompt.index("PERSONALITY") > prompt.index("Your tools cover")
    assert re.search(r"Today is .*local time\)\.$", prompt)


def test_tts_cache_path_differs_by_voice_and_speed(tmp_path) -> None:
    tts = StreamingTTS(Settings(), cache_dir=tmp_path)
    a = tts._disk_path("Done.", "kokoro-onnx", False, "bm_george", 1.0)
    assert a != tts._disk_path("Done.", "kokoro-onnx", False, "bm_lewis", 1.0)
    assert a != tts._disk_path("Done.", "kokoro-onnx", False, "bm_george", 1.1)
    assert a == tts._disk_path("Done.", "kokoro-onnx", False, "bm_george", 1.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text,persona,scope",
    [
        ("go wild", "wild", "device"),
        ("be straight with me", "straight", "device"),
        ("switch to relaxed mode", "relaxed", "device"),
        ("make wild the default", "wild", "default"),
        ("always be straight", "straight", "default"),
    ],
)
async def test_router_persona(text, persona, scope) -> None:
    routed = await try_route(text, TimerManager())
    assert routed is not None and routed.intent == "persona"
    assert routed.tool_call["args"] == {"action": "set", "persona": persona, "scope": scope}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    ["turn on the wild lights", "set the thermostat to normal", "set a timer for 5 minutes", "what time is it"],
)
async def test_router_persona_negatives(text) -> None:
    routed = await try_route(text, TimerManager())
    assert routed is None or routed.intent != "persona"


@pytest.mark.asyncio
async def test_router_persona_describe() -> None:
    routed = await try_route("what mode are you on", TimerManager())
    assert routed is not None and routed.tool_call["args"] == {"action": "describe"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    with TestClient(main_mod.create_app(preload_stt=False)) as c:
        monkeypatch.setattr(PERSONA, "_data_dir", tmp_path)
        yield c
        PERSONA.attach(None, None)


def test_rest_get_post(client: TestClient) -> None:
    body = client.get("/api/persona").json()
    assert body["active"] == "relaxed" and [p["id"] for p in body["personas"]] == list(PERSONA_IDS)
    out = client.post("/api/persona", json={"persona": "wild", "scope": "default"}).json()
    assert out["default"] == "wild"
    out = client.post("/api/persona", json={"persona": "straight", "scope": "device", "device_id": "phone-a"}).json()
    assert out["active"] == "straight" and out["devices"]["phone-a"] == "straight"
    assert client.get("/api/persona?device_id=other").json()["active"] == "wild"
    assert client.post("/api/persona", json={"persona": "nope"}).status_code == 422


def test_rest_edit_and_reset(client: TestClient, tmp_path) -> None:
    assert client.put("/api/personas/wild", json={"speed": 2.0}).status_code == 422
    assert client.put("/api/personas/wild", json={"voice": "nope"}).json()["errors"]
    ok = client.put("/api/personas/wild", json={"speed": 1.1, "ack_lines": ["Yep."]})
    assert ok.status_code == 200 and ok.json()["speed"] == 1.1
    assert (tmp_path / "personas" / "wild.yaml").exists()
    assert client.post("/api/personas/wild/reset").json()["speed"] == 1.03
    assert not (tmp_path / "personas" / "wild.yaml").exists()
    assert client.put("/api/personas/bogus", json={}).status_code == 404


def test_persona_page_served_without_emoji(client: TestClient) -> None:
    res = client.get("/personas")
    assert res.status_code == 200 and "Personalities" in res.text
    assert not _EMOJI_RE.search(res.text)


def test_persona_module_exports() -> None:
    assert pm.DEFAULT_ID == "relaxed" and len(KOKORO_VOICES) == 28


def test_blend_voices_validate_and_reach_kokoro() -> None:
    import numpy as np

    from server import tts as tts_mod

    assert validate_fields({"voice": "bm_george:0.35+am_michael:0.65"}) == []
    assert validate_fields({"voice": "bm_george+nobody"}) != []
    assert validate_fields({"voice": "bm_george:abc"}) != []
    assert validate_fields({"voice": "a+b+c+d"}) != []

    class FakeKokoro:
        def get_voices(self) -> list[str]:
            return ["bm_george", "am_michael"]

        def get_voice_style(self, name: str) -> object:
            return np.full((2,), 1.0 if name == "bm_george" else 3.0, dtype=np.float32)

    assert tts_mod.kokoro_voice_arg(FakeKokoro(), "bm_george") == "bm_george"
    blended = tts_mod.kokoro_voice_arg(FakeKokoro(), "bm_george:0.35+am_michael:0.65")
    assert np.allclose(blended, 0.35 * 1.0 + 0.65 * 3.0)
    assert tts_mod.http_voice("bm_george:0.35+am_michael:0.65") == "bm_george(0.35)+am_michael(0.65)"
    with pytest.raises(ValueError):
        tts_mod.kokoro_voice_arg(FakeKokoro(), "bm_george+nobody")

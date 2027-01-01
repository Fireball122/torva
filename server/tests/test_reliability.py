"""Failures other voice assistants are known for: deaf microphones, hung recognition, outages passed off as answers."""
from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

import server.main as main_mod
from server.config import Settings
from server.router import try_route
from server.stt import WhisperSTT
from server.tests.test_audit_conversation import _device
from server.timers import TimerManager
from server.tools import search
from server.tts import _BACKEND_METHODS, StreamingTTS, TTSResult

ECHO = "echo"
SOUND = np.full(320, 40, dtype=np.int16).tobytes()
ZEROS = bytes(640)


@pytest.fixture()
def runtime():
    app = main_mod.create_app(preload_stt=False)
    with TestClient(app):
        yield app.state.runtime


# ------------------------------------------------------------------------------------------- the microphone goes deaf
class _Screen:
    """Records what one device's display is told."""

    def __init__(self, runtime: Any) -> None:
        self.frames: list[dict[str, Any]] = []

        async def broadcast(payload: dict[str, Any], kinds: Any = (), device_id: Any = None) -> None:
            if "ui" in kinds and payload["type"] == "mic_health":
                self.frames.append({"device": device_id, "problem": payload["problem"]})

        runtime.hub.broadcast = broadcast


def _connected(runtime: Any) -> tuple[Any, _Screen]:
    session = _device(runtime)
    runtime.voice_sessions[ECHO] = session
    return session, _Screen(runtime)


def _age(session: Any, seconds: float, *, sound_only: bool = False) -> None:
    session._last_sound_at -= seconds
    if not sound_only:
        session._last_pcm_at -= seconds


def _restarts(session: Any) -> int:
    return [p["type"] for p in session.handle.sent].count("restart_mic")


@pytest.mark.asyncio
async def test_the_loudest_sound_of_the_last_minute_is_kept(runtime) -> None:
    session, _screen = _connected(runtime)
    assert session.mic_level == 0.0
    await session.on_pcm(SOUND)
    loud = session.mic_level
    assert loud > 0.0
    await session.on_pcm(bytes(len(SOUND)))
    assert session.mic_level == loud
    session._loudest = (loud, session._loudest[1] - 61)
    await session.on_pcm(bytes(len(SOUND)))
    assert session.mic_level == 0.0


@pytest.mark.asyncio
async def test_a_connected_echo_without_audio_is_noticed_shown_and_restarted(runtime) -> None:
    session, screen = _connected(runtime)
    await runtime.mic_watch_step()
    assert screen.frames == [] and _restarts(session) == 0  # just connected

    _age(session, main_mod.MIC_GONE_S + 1)
    await runtime.mic_watch_step()
    await runtime.mic_watch_step()
    assert screen.frames == [{"device": ECHO, "problem": "no audio"}]  # said once
    assert runtime.mic_problems == {ECHO: "no audio"}
    assert _restarts(session) == 1  # and not asked again ten seconds later

    session._mic_restart_at -= main_mod.MIC_RESTART_EVERY_S
    await runtime.mic_watch_step()
    assert _restarts(session) == 2  # still deaf: another try

    await session.on_pcm(SOUND)
    await runtime.mic_watch_step()
    assert screen.frames[-1] == {"device": ECHO, "problem": None}
    assert runtime.mic_problems == {}


@pytest.mark.asyncio
async def test_a_stream_of_nothing_but_zeros_counts_as_deaf(runtime) -> None:
    session, screen = _connected(runtime)
    _age(session, main_mod.MIC_FLAT_S + 1, sound_only=True)
    await session.on_pcm(ZEROS)
    await runtime.mic_watch_step()
    assert screen.frames == [{"device": ECHO, "problem": "only silence"}]


@pytest.mark.asyncio
async def test_a_quiet_room_is_not_a_broken_microphone(runtime) -> None:
    session, screen = _connected(runtime)
    _age(session, 3600)
    await session.on_pcm(ZEROS[:-2] + b"\x01\x00")  # one unit of noise
    await runtime.mic_watch_step()
    assert screen.frames == []


@pytest.mark.asyncio
async def test_a_muted_microphone_and_a_phone_are_allowed_to_be_silent(runtime) -> None:
    session, screen = _connected(runtime)
    runtime.muted_devices.add(ECHO)
    _age(session, 3600)
    await runtime.mic_watch_step()
    runtime.muted_devices.discard(ECHO)
    await runtime.mic_watch_step()  # judged afresh from the moment it is unmuted
    assert screen.frames == []

    session.caps = ["nav", "call"]
    _age(session, 3600)
    await runtime.mic_watch_step()
    assert screen.frames == [] and _restarts(session) == 0


@pytest.mark.asyncio
async def test_a_disconnected_device_leaves_no_stale_problem(runtime) -> None:
    session, _screen = _connected(runtime)
    _age(session, main_mod.MIC_GONE_S + 1)
    await runtime.mic_watch_step()
    del runtime.voice_sessions[ECHO]
    await runtime.mic_watch_step()
    assert runtime.mic_problems == {}


# --------------------------------------------------------------------------------------- speech recognition gets stuck
class _Segment:
    text = "turn on the lights"


class _Model:
    def __init__(self, block: threading.Event | None = None) -> None:
        self.block = block

    def transcribe(self, *_a: Any, **_k: Any) -> tuple[list[_Segment], None]:
        if self.block is not None:
            self.block.wait(10)
        return [_Segment()], None


@pytest.mark.asyncio
async def test_a_stuck_gpu_is_given_up_and_the_sentence_is_still_understood(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()
    stt = WhisperSTT(Settings(whisper_device="cuda"))
    stt._model = _Model(release)

    def use_cpu(reason: str) -> None:
        stt._device, stt._fallback_reason, stt._model = "cpu", reason, _Model()
        stt._fallback_at = time.monotonic()

    monkeypatch.setattr(stt, "_use_cpu_locked", use_cpu)
    monkeypatch.setattr("server.stt.TRANSCRIBE_LIMIT_S", 0.2)
    try:
        assert await stt.transcribe(SOUND * 50) == "turn on the lights"
    finally:
        release.set()
    assert "no answer from cuda" in str(stt.status["fallback_reason"])


@pytest.mark.asyncio
async def test_recognition_that_never_answers_ends_with_an_error_instead_of_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()
    stt = WhisperSTT(Settings(whisper_device="cpu"))
    stt._model = _Model(release)
    monkeypatch.setattr("server.stt.TRANSCRIBE_LIMIT_S", 0.2)
    try:
        with pytest.raises(asyncio.TimeoutError):
            await stt.transcribe(SOUND * 50)
    finally:
        release.set()


@pytest.mark.asyncio
async def test_failed_recognition_is_said_out_loud(runtime, monkeypatch: pytest.MonkeyPatch) -> None:
    session = _device(runtime)
    said: list[tuple[str, Any]] = []

    async def say(text: str, device_id: Any = None) -> None:
        said.append((text, device_id))

    async def broken(*_a: Any, **_k: Any) -> str:
        raise RuntimeError("CUDA out of memory")

    monkeypatch.setattr(runtime, "say", say)
    monkeypatch.setattr(runtime.stt, "transcribe", broken)
    await session._finish_capture(SOUND * 50)
    assert said == [(main_mod.STT_FAILED_LINE, ECHO)]
    assert session.handle.sent[-1]["phase"] == "idle"


# ---------------------------------------------------------------------------------------------------- the server hangs
def test_a_blocked_event_loop_ends_the_process_and_says_where() -> None:
    code = (
        "import asyncio, time\n"
        "from server.stall_guard import guard\n"
        "async def main():\n"
        "    task = asyncio.create_task(guard(stall_s=0.5, beat_s=0.1))\n"
        "    await asyncio.sleep({alive})\n"
        "    {then}\n"
        "    task.cancel()\n"
        "asyncio.run(main())\n"
        "time.sleep(1)\n"
        "print('finished')\n"
    )
    root = Path(main_mod.__file__).resolve().parents[1]

    def run(alive: float, then: str) -> subprocess.CompletedProcess[str]:
        script = code.format(alive=alive, then=then)
        return subprocess.run([sys.executable, "-c", script], cwd=root, capture_output=True, text=True, timeout=30)

    stuck = run(0.1, "time.sleep(5)")
    assert stuck.returncode != 0 and "finished" not in stuck.stdout
    assert "Timeout" in stuck.stderr and "in main" in stuck.stderr

    healthy = run(1.0, "pass")  # twice the limit, but the loop keeps answering; standing down leaves no timer behind
    assert healthy.returncode == 0 and "finished" in healthy.stdout


# -------------------------------------------------------------------------------------------- outages told as they are
@pytest.mark.asyncio
async def test_no_internet_is_not_reported_as_nothing_found(monkeypatch: pytest.MonkeyPatch) -> None:
    async def offline(*_a: Any, **_k: Any) -> httpx.Response:
        raise httpx.ConnectError("no route")

    async def online(self: Any, request: httpx.Request, **_k: Any) -> httpx.Response:
        return httpx.Response(200, json={}, request=request)

    search._cache.clear()
    monkeypatch.setattr(httpx.AsyncClient, "send", offline)
    out = await search.run({"query": "best pizza"}, Settings())
    assert "can't reach the internet" in out["summary"]

    monkeypatch.setattr(httpx.AsyncClient, "send", online)  # back again: asked anew, not answered from the outage
    out = await search.run({"query": "best pizza"}, Settings())
    assert "couldn't find a clear answer" in out["summary"]
    search._cache.clear()


@pytest.mark.parametrize(
    ("module", "args"), [("music", {"action": "play", "query": "Fleetwood Mac"}), ("media_jellyfin", {"action": "status"})]
)
@pytest.mark.asyncio
async def test_no_web_address_is_read_aloud_when_jellyfin_is_down(
    module: str, args: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from importlib import import_module

    async def offline(*_a: Any, **_k: Any) -> httpx.Response:
        raise httpx.ConnectError("no route")

    monkeypatch.setattr(httpx.AsyncClient, "send", offline)
    settings = Settings(jellyfin_url="http://192.168.50.20:8096", jellyfin_api_key="k")
    out = await import_module(f"server.tools.{module}").run(args, settings)
    assert "http" not in out["summary"] and "isn't answering" in out["summary"]


@pytest.mark.asyncio
async def test_home_assistant_down_is_not_reported_as_a_missing_light(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.tools import home_assistant, homelab

    async def offline(*_a: Any, **_k: Any) -> Any:
        raise httpx.ConnectError("no route")

    def refused(*_a: Any, **_k: Any) -> Any:
        raise OSError("refused")

    async def no_card(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {"type": "home", "nodes": []}

    monkeypatch.setattr(httpx.AsyncClient, "send", offline)
    monkeypatch.setattr("websockets.connect", refused)
    monkeypatch.setattr(homelab, "build_home_card", no_card)
    monkeypatch.setattr(home_assistant, "_REGISTRY", {"areas": [], "entities": {}, "area_entities": {}, "updated_at": 0.0, "error": None})
    homelab._ha_cache.clear()
    out = await homelab.run({"action": "control", "query": "bedroom light", "command": "off"}, Settings(ha_token="x"))
    assert out["summary"] == "I can't reach Home Assistant right now."


@pytest.mark.asyncio
async def test_with_the_model_down_too_the_tool_still_explains_itself(runtime, monkeypatch: pytest.MonkeyPatch) -> None:
    async def offline(*_a: Any, **_k: Any) -> httpx.Response:
        raise httpx.ConnectError("no route")

    async def execute(name: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"summary": "I can't reach Home Assistant right now."}

    async def no_voice(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(httpx.AsyncClient, "send", offline)
    monkeypatch.setattr(runtime.registry, "execute", execute)
    monkeypatch.setattr(runtime.audio, "synthesize", no_voice)
    session = _device(runtime)
    session.start_turn("turn off the bedroom light")
    await asyncio.wait_for(session.active_task, 30)
    assert [p["text"] for p in session.handle.sent if p["type"] == "tts_chunk"] == ["I can't reach Home Assistant right now."]


@pytest.mark.asyncio
async def test_a_crash_in_a_turn_is_spoken_and_keeps_its_details_to_the_log(runtime, monkeypatch: pytest.MonkeyPatch) -> None:
    async def crash(*_a: Any, **_k: Any) -> str:
        raise RuntimeError("secret internals")

    async def no_voice(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(runtime.llm, "run_turn", crash)
    monkeypatch.setattr(runtime.audio, "synthesize", no_voice)
    session = _device(runtime)
    session.start_turn("why is the sky blue")
    await asyncio.wait_for(session.active_task, 30)
    spoken = " ".join(p["text"] for p in session.handle.sent if p["type"] == "tts_chunk")
    assert spoken == main_mod.TURN_FAILED_LINE
    assert "secret internals" not in str(session.handle.sent)
    assert session.handle.sent[-1]["type"] == "tts_done"


# ------------------------------------------------------------------------------------------------- timers and the voice
@pytest.mark.asyncio
async def test_every_running_timer_is_named() -> None:
    timers = TimerManager(db_path=None)
    await timers.add_timer(240, label="Pasta")
    one = await try_route("how much time is left", timers)
    assert one is not None and one.reply.endswith("left on your Pasta timer.")

    await timers.add_timer(600)
    await timers.add_timer(3600, label="Bread")
    route = await try_route("how much time is left", timers)
    assert route is not None
    for part in ("You have 3 timers running.", "Pasta has ", "the 10 minute timer has ", "and Bread has "):
        assert part in route.reply

    for n in range(4):
        await timers.add_timer(4000 + n)
    route = await try_route("how much time is left", timers)
    assert route is not None and route.reply.endswith("and 3 more after that.")


@pytest.mark.asyncio
async def test_the_voice_gets_words_and_the_cache_keeps_working(monkeypatch: pytest.MonkeyPatch) -> None:
    tts = StreamingTTS(Settings())
    read: list[str] = []

    async def fake(text: str, *_a: Any, **_k: Any) -> TTSResult:
        read.append(text)
        return TTSResult(wav_bytes=b"RIFF", backend="fake", sample_rate=24000)

    for method in _BACKEND_METHODS.values():
        monkeypatch.setattr(tts, method, fake)
    await tts.synthesize("It costs $5.50.")
    await tts.synthesize("It costs $5.50.")
    assert read == ["It costs 5 dollars and 50 cents."]


# --------------------------------------------------------------------------------------- a device on poor Wi-Fi


def test_a_device_that_keeps_reconnecting_is_reported(runtime, caplog) -> None:
    for _ in range(main_mod.LINK_DROPS_WARN - 1):
        runtime.note_connect(ECHO)
    assert "dropping" not in caplog.text
    runtime.note_connect(ECHO)
    assert f"{ECHO} connected {main_mod.LINK_DROPS_WARN} times" in caplog.text
    assert runtime.connects_last_hour() == {ECHO: main_mod.LINK_DROPS_WARN}
    runtime._connects[ECHO] = main_mod.deque([main_mod.time.time() - 4000])
    assert runtime.connects_last_hour() == {}


# --------------------------------------------------------------------------------------- the weather service drops out
FORECAST = {
    "current": {"temperature_2m": 40, "weather_code": 0, "time": "2026-12-29T14:45"},
    "hourly": {"time": ["2026-12-29T14:00"], "temperature_2m": [40], "precipitation_probability": [0], "weather_code": [0]},
    "daily": {"time": ["2026-12-29"], "weather_code": [0], "temperature_2m_max": [45], "temperature_2m_min": [30],
              "sunrise": ["2026-12-29T07:50"], "sunset": ["2026-12-29T17:05"], "precipitation_probability_max": [0],
              "wind_speed_10m_max": [5], "snowfall_sum": [0]},
}


@pytest.mark.asyncio
async def test_the_weather_survives_a_service_that_drops_requests(monkeypatch) -> None:
    from server.tools import weather

    fail: list[bool] = []
    asked: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(1)
        if fail and fail.pop(0):
            raise httpx.ConnectTimeout("")
        return httpx.Response(200, json=FORECAST)

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(weather, "_cache", {})
    monkeypatch.setattr(weather.asyncio, "sleep", AsyncMock())
    noon = datetime.now().replace(hour=12).timestamp()  # just after midnight a half-hour-old forecast is yesterday's
    monkeypatch.setattr(weather.time, "time", lambda: noon)

    fail[:] = [True]
    card = await weather.fetch_weather("", {})  # one dropped request is asked again
    assert card["temperature"] == 40 and len(asked) == 2

    key, (at, _card) = next(iter(weather._cache.items()))
    weather._cache[key] = (at - 1800, card)
    fail[:] = [True, True]
    assert await weather.fetch_weather("", {}) is card  # still down: the half-hour-old forecast

    weather._cache[key] = (at - 7200, card)
    fail[:] = [True, True]
    with pytest.raises(httpx.HTTPError):  # too old to pass off as now
        await weather.fetch_weather("", {})

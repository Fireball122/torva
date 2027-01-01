"""False triggers and misheard requests: the strict wake gate, phone wake checks, Parakeet and background training."""
from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from server import main, wake_background
from server.config import Settings
from server.router import _parse_alarm_time
from server.stt import WhisperSTT, resolve_options
from server.tests.test_audit_conversation import _device, _ringing_manager
from server.tests.test_wake_and_silence import runtime  # noqa: F401  (fixture)
from server.vocab import Vocabulary
from server.wake_verify import decide_wake
from server.wakeword_enroller import VadSlicer
from server.wakeword_trainer import gate_candidate
from server.tools import media_jellyfin, music


@pytest.mark.parametrize("heard, score", [("minutes.", 0.91), ("Don't worry.", 0.98), ("", 0.99)])
def test_without_lenient_only_the_name_opens_the_microphone(heard: str, score: float) -> None:
    assert decide_wake(heard, "torva", score, lenient=False, seconds_since_reject=3.0) == (False, "phrase not heard")
    assert decide_wake("Torva.", "torva", score, lenient=False) == (True, "phrase heard")


def test_an_everyday_request_is_not_renamed_to_a_library_artist() -> None:
    vocab = Vocabulary()
    vocab.register("artist", ["\u00dcPlayMusic", "Toto", "Laufey"])
    for text in ("Play music.", "I want you to play music."):
        assert vocab.correct(text) == text
    assert vocab.correct("I want you to do the dishes and play it") == "I want you to do the dishes and play it"
    assert vocab.correct("Play lowfey.") == "Play laufey."  # the case the word was heard in


def test_a_time_written_with_a_dot_is_a_time() -> None:
    assert _parse_alarm_time("9.13pm tonight") == (21, 13, False)


class _Parakeet:
    def __init__(self, text: str | None) -> None:
        self.text = text

    def recognize(self, samples: np.ndarray, *, sample_rate: int) -> str:
        if self.text is None:
            raise RuntimeError("broken")
        return self.text


class _Whisper:
    def transcribe(self, samples: np.ndarray, **_kw: Any) -> tuple[list, None]:
        return [type("Segment", (), {"text": "from whisper"})()], None


@pytest.mark.parametrize("parakeet, expected", [("Pause.", "Pause."), (None, "from whisper")])
def test_parakeet_answers_and_whisper_covers_for_it(parakeet: str | None, expected: str) -> None:
    stt = WhisperSTT(Settings())
    stt.options = resolve_options(Settings(), {"engine": "parakeet", "condition_audio": False})
    stt._parakeet = _Parakeet(parakeet)
    stt._ensure_model = lambda: _Whisper()  # type: ignore[method-assign]
    pcm = np.zeros(16000, dtype=np.int16).tobytes()
    assert asyncio.run(stt.transcribe(pcm)) == expected


def test_an_unknown_engine_is_refused() -> None:
    with pytest.raises(ValueError, match="engine"):
        resolve_options(Settings(), {"engine": "other"})


def _phone_wake(runtime: Any, monkeypatch: pytest.MonkeyPatch, said: str, seconds: float):  # noqa: F811
    async def transcribe(_clip: bytes, *, wake: bool = False) -> str:
        return said

    monkeypatch.setattr(runtime.stt, "transcribe", transcribe)
    monkeypatch.setattr(runtime.enroller, "record_feedback", lambda *a: None)

    async def go():
        s = _device(runtime)
        pre = base64.b64encode(bytes(int(16000 * 2 * seconds))).decode()
        await s.handle_json({"type": "wake_local", "score": 0.97, "pre_roll_b64": pre})
        if s._verifying:
            assert not s.handle.types(), "no chime before the word is checked"
            await s._verify_then_capture(s._verify_score)
        return s

    return asyncio.run(go())


def test_a_phone_wake_without_the_name_is_sent_back_to_idle(runtime, monkeypatch) -> None:  # noqa: F811
    s = _phone_wake(runtime, monkeypatch, "and then we went home after that", 2.0)
    assert not s.collecting and s.handle.types() == ["state"] and s.handle.sent[-1]["phase"] == "idle"


@pytest.mark.parametrize("said, seconds", [("Torva.", 2.0), ("noise", 0.6)])
def test_a_phone_wake_with_the_name_or_from_an_old_app_chimes(runtime, monkeypatch, said, seconds) -> None:  # noqa: F811
    s = _phone_wake(runtime, monkeypatch, said, seconds)
    assert s.collecting and s.handle.types()[0] == "wake"


def test_a_phone_command_said_straight_after_the_name_is_kept(runtime, monkeypatch) -> None:  # noqa: F811
    async def transcribe(_clip: bytes, *, wake: bool = False) -> str:
        return "Torva."

    kept: list[bytes] = []

    async def capture(**kw: Any) -> None:
        kept.append(kw["pre_roll"])

    monkeypatch.setattr(runtime.stt, "transcribe", transcribe)

    async def go() -> None:
        s = _device(runtime)
        monkeypatch.setattr(s, "_begin_capture", capture)
        pre = bytes(64000)
        await s.handle_json({"type": "wake_local", "score": 0.97, "pre_roll_b64": base64.b64encode(pre).decode()})
        s._verify_buf.extend(b"\x01\x00" * 4000)
        await s._verify_then_capture(s._verify_score)
        assert kept == [pre + b"\x01\x00" * 4000]

    asyncio.run(go())


def test_a_phone_that_stops_streaming_does_not_block_the_next_wake(runtime, monkeypatch) -> None:  # noqa: F811
    async def transcribe(_clip: bytes, *, wake: bool = False) -> str:
        return "and then we went home after that"

    monkeypatch.setattr(runtime.stt, "transcribe", transcribe)
    monkeypatch.setattr(runtime.enroller, "record_feedback", lambda *a: None)
    monkeypatch.setattr(main, "PHONE_VERIFY_DEADLINE_S", 0.0)

    async def go() -> None:
        s = _device(runtime)
        await s.handle_json({"type": "wake_local", "score": 0.97, "pre_roll_b64": base64.b64encode(bytes(64000)).decode()})
        await asyncio.sleep(0.01)
        assert s._verify_task is not None
        await s._verify_task
        assert not s._verifying

    asyncio.run(go())


def test_two_silent_models_get_no_extra_miss_allowance() -> None:
    live = {"miss_rate": 0.0, "false_accept_rate": 0.0, "false_per_hour": 0.0}
    passed, reasons = gate_candidate({**live, "miss_rate": 0.1}, live)
    assert not passed and any("miss rate" in r for r in reasons)


def test_a_clip_counts_only_as_high_as_it_holds_for_two_frames() -> None:
    assert wake_background.patient_peak([0.1, 0.99, 0.2, 0.7, 0.8]) == 0.7
    assert wake_background.patient_peak([0.99]) == 0.0


def test_a_quiet_room_does_not_pile_up_audio_while_an_alarm_rings(runtime, monkeypatch) -> None:  # noqa: F811
    async def go() -> None:
        mgr, _dismissed = await _ringing_manager()
        monkeypatch.setattr(runtime, "timers", mgr)
        s = _device(runtime)
        for _ in range(100):
            s._hear_bare_command(bytes(3200))
        assert s._ring_ear is not None and s._ring_ear.pop_quiet_segments() == []

    asyncio.run(go())


def test_false_accepts_count_one_per_cooldown_and_pick_the_lowest_quiet_threshold() -> None:
    scores = np.zeros(1000, dtype=np.float32)
    scores[100:110] = 0.75  # one burst
    scores[500:502] = 0.96
    scores[700] = 0.99  # one hot frame alone never wakes the live detector
    assert wake_background.false_accepts_per_hour(scores, 0.7, hours=2.0) == 1.0
    assert wake_background.pick_threshold(scores, hours=2.0) == (0.97, 0.0)  # 0.5 an hour is over the target
    assert wake_background.pick_threshold(scores, hours=10.0) == (0.5, 0.2)


def test_background_is_only_used_when_both_files_are_there(tmp_path: Path) -> None:
    assert wake_background.load_background(tmp_path) is None
    (tmp_path / "background").mkdir()
    np.save(tmp_path / "background" / "negatives.npy", np.zeros((3, 16, 96), dtype=np.float16))
    assert wake_background.load_background(tmp_path) is None
    np.save(tmp_path / "background" / "validation.npy", np.zeros((20, 96), dtype=np.float32))
    background = wake_background.load_background(tmp_path)
    assert background is not None and background.windows.shape == (5, 16, 96)


def test_a_much_quieter_candidate_may_miss_a_little_more() -> None:
    live = {"miss_rate": 0.0, "false_accept_rate": 0.1, "false_per_hour": 40.0}
    quiet = {"miss_rate": 0.1, "false_accept_rate": 0.05, "false_per_hour": 0.3}
    assert gate_candidate(quiet, live) == (True, [])
    passed, reasons = gate_candidate({**quiet, "false_per_hour": 41.0}, live)
    assert not passed and any("per hour" in r for r in reasons)


def test_the_wake_word_has_to_stay_hot_for_two_frames(runtime, monkeypatch) -> None:  # noqa: F811
    runner = runtime.audio.get_runner("echo")
    scores = iter([0.9, 0.1, 0.9, 0.9])
    monkeypatch.setattr(type(runner.wake), "loaded", True, raising=False)
    monkeypatch.setattr(runner.wake, "predict", lambda _frame: next(scores))
    monkeypatch.setattr(runner.wake, "reset", lambda: None)
    runner.wake.threshold = 0.5
    frame = bytes(2560)
    assert [runner.feed(frame) is not None for _ in range(4)] == [False, False, False, True]


@pytest.mark.parametrize("heard, answered", [("Stop.", True), ("and that is the news", False)])
def test_a_ringing_alarm_listens_for_stop_without_the_wake_word(runtime, monkeypatch, heard, answered) -> None:  # noqa: F811
    async def transcribe(_clip: bytes, *, wake: bool = False) -> str:
        return heard

    monkeypatch.setattr(runtime.stt, "transcribe", transcribe)
    monkeypatch.setattr(VadSlicer, "_is_speech", lambda _self, frame: any(frame))  # a tone stands in for a voice
    started: list[str] = []

    async def go() -> None:
        mgr, _dismissed = await _ringing_manager()
        monkeypatch.setattr(runtime, "timers", mgr)
        s = _device(runtime)
        monkeypatch.setattr(s, "start_turn", started.append)
        for chunk in (b"\x40\x10" * 16000, bytes(32000)):
            for i in range(0, len(chunk), 640):
                s._hear_bare_command(chunk[i : i + 640])
                if s._ring_task is not None:
                    await s._ring_task
                    return

    asyncio.run(go())
    assert started == ([heard] if answered else [])


def test_nothing_is_transcribed_when_no_alarm_is_ringing(runtime) -> None:  # noqa: F811
    s = _device(runtime)
    s._hear_bare_command(bytes(range(256)) * 250)
    assert s._ring_ear is None and s._ring_task is None


def test_a_film_plays_on_the_display_when_no_other_jellyfin_client_is_open(monkeypatch) -> None:
    async def nothing(*_a: Any, **_kw: Any) -> list:
        return []

    async def search(*_a: Any, **_kw: Any) -> list:
        return [{"id": "1", "title": "The Emperor's New Groove", "type": "Movie"}]

    async def on_display(_client: Any, _base: str, _key: str, item_id: str) -> dict:
        return {"summary": f"Playing item {item_id}."}

    class _Info:
        def raise_for_status(self) -> None: ...

        def json(self) -> dict:
            return {"ServerName": "mediaserver"}

    async def info(*_a: Any, **_kw: Any) -> _Info:
        return _Info()

    monkeypatch.setattr(media_jellyfin.httpx.AsyncClient, "get", info)
    monkeypatch.setattr(media_jellyfin, "_sessions", nothing)
    monkeypatch.setattr(media_jellyfin, "_search_items", search)
    monkeypatch.setattr(music, "play_item_on_display", on_display)
    result = asyncio.run(media_jellyfin.run({"action": "play", "query": "emperors new groove"}, Settings(jellyfin_api_key="k")))
    assert result["summary"] == "Playing item 1."

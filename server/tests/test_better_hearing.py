"""Knowing when a request is over, what the speaker is doing, who is talking, and what was really said."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import time
import wave
from pathlib import Path
from typing import Any

import numpy as np
import pytest

import server.main as main_mod
from server import speakers, speech_models
from server.aec import AecConfig, AecManager, TtsSource
from server.audio_pipeline import UtteranceCollector
from server.barge_in import is_own_name, is_own_voice, wants_quiet
from server.main import _strip_wake_phrase
from server.phrases import COMMANDS, nearest_command, right_artist
from server.speakers import SPEAKERS, SpeakerBook, spoken_name, voice_request
from server.speech_models import MODELS, ModelFile, SpeechModels
from server.tests.test_audit_conversation import _device, _ringing_manager
from server.tests.test_wake_and_silence import runtime  # noqa: F401  (fixture)
from server.timers import TimerManager
from server.wakeword_enroller import VadSlicer


# ---------------------------------------------------------------- what the speaker is playing
def _wav_b64(seconds: float, rate: int = 16000) -> str:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x10\x10" * int(rate * seconds))
    return base64.b64encode(buf.getvalue()).decode()


def _say(aec: AecManager, seconds: float, t: float) -> int:
    frame: dict[str, Any] = {"type": "tts_chunk", "audio_b64": _wav_b64(seconds)}
    aec.on_outgoing("echo", frame, t)
    return frame["clip"]


@pytest.mark.parametrize("enabled", [True, False])
def test_the_follow_up_waits_for_the_device_to_say_it_is_done(enabled: bool) -> None:
    aec = AecManager(AecConfig(enabled=enabled))
    first, second = _say(aec, 2.0, 100.0), _say(aec, 2.0, 100.0)
    assert second == first + 1
    aec.on_playback("echo", {"type": "playback_start", "clip": first, "ago_ms": 0}, 101.0)
    assert aec.playback_remaining("echo", 101.0) == pytest.approx(4.0, abs=0.1)
    aec.on_playback("echo", {"type": "playback_done", "clip": first}, 103.0)
    aec.on_playback("echo", {"type": "playback_start", "clip": second, "gap_ms": 500}, 103.5)
    assert aec.playback_remaining("echo", 103.5) == pytest.approx(2.0, abs=0.1)
    assert aec.playback_remaining("echo", 106.0) == 0.2, "it should be over, but the device has not said so"
    aec.on_playback("echo", {"type": "playback_done", "clip": second}, 106.1)
    assert aec.playback_remaining("echo", 106.1) == 0.0


def test_a_device_that_stops_reporting_does_not_talk_forever() -> None:
    aec = AecManager(AecConfig())
    clip = _say(aec, 1.0, 100.0)
    aec.on_playback("echo", {"type": "playback_start", "clip": clip, "ago_ms": 0}, 100.0)
    assert aec.playback_remaining("echo", 104.0) == 0.2
    assert aec.playback_remaining("echo", 107.0) == 0.0


def test_clip_numbers_go_on_rising_after_a_restart() -> None:
    before = _say(AecManager(AecConfig()), 1.0, 100.0)
    assert before > 1_700_000_000, "an app that lived through the restart ignores lower numbers"
    assert before < 2**31, "and reads them as 32-bit integers"


def test_a_cancel_ends_what_was_queued_and_the_next_reply_counts_again() -> None:
    aec = AecManager(AecConfig())
    clip = _say(aec, 5.0, 100.0)
    aec.on_playback("echo", {"type": "playback_start", "clip": clip, "ago_ms": 0}, 100.1)
    aec.on_outgoing("echo", {"type": "cancelled"}, 101.0)
    assert aec.playback_remaining("echo", 101.0) == 0.0
    _say(aec, 1.0, 101.0)
    assert aec.playback_remaining("echo", 101.0) == pytest.approx(1.0, abs=0.05)


@pytest.mark.parametrize(
    "report",
    [
        {"clip": None}, {"clip": "x", "ago_ms": 1}, {"clip": 999, "gap_ms": 5}, {"clip": -1}, {"clip": [1]},
        {}, {"gap_ms": -5}, {"ago_ms": 1e9}, {"ago_ms": float("nan")}, {"ago_ms": None}, {"gap_ms": "soon"},
    ],
)
def test_a_senseless_playback_report_changes_nothing(report: dict[str, Any]) -> None:
    aec = AecManager(AecConfig())
    clip = _say(aec, 2.0, 100.0)
    aec.on_playback("echo", {"type": "playback_start", "clip": clip, **report}, 100.5)
    assert aec.playback_remaining("echo", 100.5) == pytest.approx(1.5, abs=0.05)


def test_a_late_start_moves_that_clip_and_the_ones_after_it() -> None:
    tts = TtsSource()
    for clip_id in (1, 2):
        tts.add(np.full(1600, 0.5, np.float32), 10.0, clip_id=clip_id)
    assert tts.started(1, 10.3, None) == pytest.approx(0.3)
    assert tts.at(10.0, 1600).max() == 0.0 and tts.at(10.3, 3200).min() == 0.5
    assert tts.started(2, None, 0.2) == pytest.approx(0.2)
    assert tts.at(10.4, 3200).max() == 0.0 and tts.at(10.6, 1600).min() == 0.5
    assert tts.started(7, 1.0, None) is None


# ---------------------------------------------------------------- when a request is over
VOICE, QUIET = b"\x40\x10" * 480, bytes(960)  # 30 ms each


@pytest.fixture()
def tone_vad(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(VadSlicer, "_is_speech", lambda _self, frame: any(frame))


def _silence_until_done(collector: UtteranceCollector, verdict: float | None) -> int:
    """Milliseconds of silence before the collector gives up its clip."""
    for i in range(1, 100):
        if collector.feed(QUIET) is not None:
            return i * 30
        pause = collector.pause_to_judge()
        if pause is not None and verdict is not None:
            collector.judged(pause[1], verdict)
    raise AssertionError("never finished")


@pytest.mark.parametrize(
    ("speech_ms", "verdict", "waited"),
    [
        (2000, None, 750), (2000, 0.6, 750), (2000, 0.05, 1320),
        (2000, 0.99, 750),  # "Set an alarm" is a whole sentence too, and "for 9:12" may still come
        (1200, 0.05, 750),  # a short order sounds unfinished to the model
    ],
)
def test_the_wait_after_a_request_follows_how_finished_it_sounds(tone_vad, speech_ms, verdict, waited) -> None:
    collector = UtteranceCollector(silence_ms=750)
    for _ in range(speech_ms // 30):
        assert collector.feed(VOICE) is None
    assert _silence_until_done(collector, verdict) == waited
    assert len(collector.clip) / 32 == pytest.approx(speech_ms + 150 + 150, abs=60)  # the words and a short tail


def test_a_verdict_on_an_earlier_pause_is_ignored(tone_vad) -> None:
    collector = UtteranceCollector(silence_ms=750)
    for _ in range(60):
        collector.feed(VOICE)
    for _ in range(11):
        collector.feed(QUIET)
    pause = collector.pause_to_judge()
    assert pause is not None and collector.pause_to_judge() is None, "one question per pause"
    collector.feed(VOICE)
    collector.judged(pause[1], 0.05)
    assert _silence_until_done(collector, None) == 750


def test_a_verdict_does_not_outlive_its_pause(tone_vad) -> None:
    collector = UtteranceCollector(silence_ms=750)
    for _ in range(60):
        collector.feed(VOICE)
    for _ in range(12):
        collector.feed(QUIET)
        pause = collector.pause_to_judge()
        if pause is not None:
            collector.judged(pause[1], 0.05)
    collector.feed(VOICE)
    assert _silence_until_done(collector, None) == 750


def test_a_tap_that_ends_listening_keeps_the_last_word(tone_vad) -> None:
    collector = UtteranceCollector(silence_ms=750)
    for _ in range(50):
        collector.feed(VOICE)
    assert len(collector.finish()) == 50 * len(VOICE)


class _FakeVad:
    FRAME = 512

    def __init__(self, chances: list[float]) -> None:
        self.chances = chances

    def new_state(self) -> list[int]:
        return [0]

    def probability(self, frame: np.ndarray, state: list[int]) -> float:
        assert frame.shape == (512,) and np.abs(frame).max() <= 1.0
        state[0] += 1
        return self.chances[min(state[0], len(self.chances)) - 1]


def _clip_ms(chances: list[float], webrtc: list[bool], monkeypatch: pytest.MonkeyPatch) -> int:
    """How much audio went by before the clip ended."""
    old = iter(webrtc)
    monkeypatch.setattr(VadSlicer, "_is_speech", lambda _self, _frame: next(old))
    ear = VadSlicer(vad=_FakeVad(chances), trailing_silence_ms=750, max_speech_ms=12000)  # type: ignore[arg-type]
    for i in range(len(webrtc)):
        if ear.process(b"\x10\x10" * 480):
            return (i + 1) * 30
    raise AssertionError("never ended")


def test_a_voice_silero_cannot_hear_is_still_heard(monkeypatch) -> None:
    assert _clip_ms([0.1], [True] * 60 + [False] * 40, monkeypatch) == 60 * 30 + 750


def test_a_noisy_room_does_not_keep_the_microphone_open(monkeypatch) -> None:
    quiet = _clip_ms([0.9] * 60 + [0.1], [True] * 60 + [False] * 300, monkeypatch)
    noisy = _clip_ms([0.9] * 60 + [0.1], [True] * 360, monkeypatch)
    assert quiet == pytest.approx(60 * 30 + 750, abs=150) and quiet + 500 < noisy <= 60 * 30 + 2100


@pytest.mark.parametrize("leftover", ["Yeah.", "Mm-hmm.", "Okay.", "Orva.", ""])
def test_the_tail_of_the_wake_word_is_not_a_request(runtime, monkeypatch, leftover) -> None:  # noqa: F811
    async def transcribe(_clip: bytes, *, wake: bool = False) -> str:
        return leftover

    monkeypatch.setattr(runtime.stt, "transcribe", transcribe)

    async def go() -> None:
        s = _device(runtime)
        turns: list[str] = []
        monkeypatch.setattr(s, "start_turn", lambda text, **_kw: turns.append(text))
        await s._begin_capture(mode="wake")
        await s._finish_capture(VOICE * 40)
        assert turns == [] and s.collecting

    asyncio.run(go())


def test_listening_works_without_the_models() -> None:
    assert MODELS.vad() is None and MODELS.turn() is None
    assert UtteranceCollector().slicer.frame_ms == 30


def test_a_model_file_that_was_tampered_with_is_not_used(tmp_path: Path, monkeypatch) -> None:
    good, bad = tmp_path / "good.onnx", tmp_path / "bad.onnx"
    good.write_bytes(b"model")
    bad.write_bytes(b"other")
    digest = hashlib.sha256(b"model").hexdigest()
    folder = tmp_path / "models"
    assert speech_models.fetch(ModelFile("a.onnx", good.as_uri(), digest), folder).read_bytes() == b"model"
    (folder / "a.onnx").write_bytes(b"half")  # a full disk, a power cut
    assert speech_models.fetch(ModelFile("a.onnx", good.as_uri(), digest), folder).read_bytes() == b"model"
    with pytest.raises(ValueError):
        speech_models.fetch(ModelFile("b.onnx", bad.as_uri(), digest), folder)
    assert sorted(p.name for p in folder.iterdir()) == ["a.onnx"]
    monkeypatch.setitem(speech_models.FILES, "vad", ModelFile("b.onnx", bad.as_uri(), digest))
    models = SpeechModels(folder)
    assert not models.preload(("vad",))
    assert models.vad() is None and "expected sha256" in models.status["vad"]


# ---------------------------------------------------------------- "stop" while Torva talks
REPLY = "Tomorrow looks cloudy with rain in the afternoon. Bring a jacket."


@pytest.mark.parametrize(
    ("heard", "expected"),
    [
        ("Stop.", True), ("Torva, stop.", True), ("okay stop talking", True), ("Shut up!", True), ("Never mind.", True),
        ("be quiet please", True), ("rain in the afternoon stop", True), ("Stop with rain in the afternoon", True),
        ("Rain in the afternoon.", False), ("the bus stop is over there", False), ("we should stop", False),
        ("did you cancel the order", False), ("I told him to stop", False), ("", False),
    ],
)
def test_only_a_wish_for_quiet_cuts_a_reply_off(heard: str, expected: bool) -> None:
    assert wants_quiet(heard, REPLY) is expected


def test_a_reply_that_says_stop_itself_does_not_cut_itself_off() -> None:
    assert not wants_quiet("stop", "Say stop to stop the alarm.")
    assert not wants_quiet("Cancel.", "Say cancel the alarm to turn it off.")
    assert wants_quiet("Shut up.", "Say cancel the alarm to turn it off.")


@pytest.mark.parametrize(("heard", "stopped"), [("Stop.", True), ("and that is the news", False)])
def test_stop_needs_no_wake_word_while_torva_talks(runtime, monkeypatch, tone_vad, heard, stopped) -> None:  # noqa: F811
    async def transcribe(_clip: bytes, *, wake: bool = False) -> str:
        return heard

    monkeypatch.setattr(runtime.stt, "transcribe", transcribe)
    calls: list[str] = []

    async def go() -> None:
        monkeypatch.setattr(runtime, "timers", TimerManager())
        s = _device(runtime)
        s._spoken.append(REPLY)
        monkeypatch.setattr(s, "_playback_remaining", lambda: 3.0)

        async def cancel(next_phase: str = "idle", send_state: bool = True) -> None:
            calls.append(next_phase)

        monkeypatch.setattr(s, "cancel_inflight", cancel)
        for chunk in (VOICE * 20, QUIET * 20):
            for i in range(0, len(chunk), 640):
                s._hear_bare_command(chunk[i : i + 640])
                if s._ring_task is not None:
                    await s._ring_task
                    return
        raise AssertionError("nothing was transcribed")

    asyncio.run(go())
    assert calls == (["idle"] if stopped else [])


def test_an_alarm_keeps_its_own_ear_when_torva_talks_over_it(runtime, monkeypatch) -> None:  # noqa: F811
    async def go() -> None:
        mgr, _ = await _ringing_manager()
        monkeypatch.setattr(runtime, "timers", mgr)
        s = _device(runtime)
        monkeypatch.setattr(s, "_playback_remaining", lambda: 3.0)
        s._hear_bare_command(bytes(640))
        assert s._ring_ear_for == "alarm"
        monkeypatch.setattr(runtime, "timers", TimerManager())
        s._hear_bare_command(bytes(640))
        assert s._ring_ear_for == "speech" and s._ring_ear.trailing_silence_ms == 300

    asyncio.run(go())


# ---------------------------------------------------------------- Torva hearing itself
@pytest.mark.parametrize(
    ("heard", "spoken", "own"),
    [
        ("Let me read any of these in full. Torva?", "Here are three stories. Want me to read any of these in full?", True),
        ("Read the second one in full.", "Here are three stories. Want me to read any of these in full?", False),
        ("yes read any of these", "Want me to read any of these in full?", False),
        ("Yes please.", "Want me to read any of these in full?", False),
        ("Clarify.", "Can you clarify?", False),
        ("what's the weather like tomorrow in Lehi", "", False),
    ],
)
def test_torvas_own_question_is_not_an_answer_to_it(heard: str, spoken: str, own: bool) -> None:
    assert is_own_voice(heard, spoken) is own


@pytest.mark.parametrize(
    ("heard", "spoken", "own"),
    [
        ("I'm Torva, your lover.", "I'm Torva, your local household assistant.", True),
        ("I'm Torva.", "I'm Torva, your local household assistant.", True),
        ("Torva?", "I'm Torva, your local household assistant.", False),
        ("Torva, stop.", "I'm Torva, your local household assistant.", False),
        ("I'm Torva, your", "It is seven degrees outside.", False),
        ("household assistant. Torva, what time is it", "I'm Torva, your local household assistant.", False),
    ],
)
def test_its_own_name_does_not_wake_it(heard: str, spoken: str, own: bool) -> None:
    assert is_own_name(heard, spoken, "torva") is own


@pytest.mark.parametrize(("heard", "listens"), [("I'm Torva, your lover.", False), ("Torva?", True)])
def test_introducing_itself_does_not_cut_it_off(runtime, monkeypatch, heard: str, listens: bool) -> None:  # noqa: F811
    async def transcribe(_clip: bytes, *, wake: bool = False) -> str:
        return heard

    async def go() -> list[str]:
        monkeypatch.setattr(runtime.stt, "transcribe", transcribe)
        s = _device(runtime)
        s._spoken.append("I'm Torva, your local household assistant.")
        monkeypatch.setattr(s, "_playback_remaining", lambda: 2.0)
        began: list[str] = []

        async def capture(**kw) -> None:
            began.append(kw["mode"])

        monkeypatch.setattr(s, "_begin_capture", capture)
        s._verify_buf = bytearray(640)
        await s._verify_then_capture(0.986)
        return began

    assert bool(asyncio.run(go())) is listens


def test_after_hearing_itself_torva_keeps_listening(runtime, monkeypatch) -> None:  # noqa: F811
    async def transcribe(_clip: bytes, *, wake: bool = False) -> str:
        return "Let me read any of these in full."

    monkeypatch.setattr(runtime.stt, "transcribe", transcribe)

    async def go() -> None:
        s = _device(runtime)
        turns: list[str] = []
        monkeypatch.setattr(s, "start_turn", lambda text, **_kw: turns.append(text))
        s._spoken.append("Want me to read any of these in full?")
        await s._begin_capture(mode="followup")
        await s._finish_capture(VOICE * 40)
        assert turns == [] and s.collecting and s.capture_mode == "followup" and s.capture_timeout < 6.0
        s._capture_t0 -= 6.0
        await s._finish_capture(VOICE * 40)
        assert turns == [] and not s.collecting
        monkeypatch.setattr(s.aec, "reports_playback", lambda _device: True)
        await s._begin_capture(mode="followup")
        await s._finish_capture(VOICE * 40)
        assert turns, "the microphone opened after Torva was done, so this is a person"

    asyncio.run(go())


def test_only_the_current_reply_can_keep_stop_from_working(runtime) -> None:  # noqa: F811
    s = _device(runtime)
    for gen, text in ((1, "Say stop to stop the alarm."), (2, "Here is the news."), (2, "It rained.")):
        s._observe_outgoing({"type": "tts_chunk", "text": text, "generation_id": gen})
    assert list(s._spoken) == ["Here is the news.", "It rained."]


# ---------------------------------------------------------------- the name, heard wrong
@pytest.mark.parametrize(
    ("heard", "rest"),
    [
        ("Orva, play some music.", "play some music."), ("Morva play some music", "play some music"),
        ("Dorva, what time is it?", "what time is it?"), ("Corba, stop.", "stop."), ("Farba, skip.", "skip."),
        ("Hey Torba, pause.", "pause."), ("Orva.", ""), ("Torva, pause", "pause"),
    ],
)
def test_a_misheard_name_in_front_is_taken_off(heard: str, rest: str) -> None:
    assert _strip_wake_phrase(heard, "torva") == (rest, True)


@pytest.mark.parametrize(
    "text",
    [
        "Turn off the lights.", "Tomorrow, wake me at 8.", "Tour the house", "Forward ten seconds.", "Volume, fifty.",
        "Over the rainbow", "Order more coffee", "Torah reading times", "Stop, please.", "Nova, the show", "Cover me",
        "Overture by Rush", "Norway weather", "Laufey, please", "Trivia night", "Terraria", "Movie, please.", "",
    ],
)
def test_ordinary_first_words_stay(text: str) -> None:
    assert _strip_wake_phrase(text, "torva") == (text, False)


# ---------------------------------------------------------------- known requests
@pytest.mark.parametrize(
    ("heard", "meant"),
    [
        ("Gotta my home page.", "Go to my home page."), ("Show me the whether.", "Show me the weather."),
        ("Pawz the music", "Pause the music."), ("Can you snooz the alarm?", "Can you snooze the alarm?"),
    ],
)
def test_a_request_one_slip_away_is_put_right(heard: str, meant: str) -> None:
    fixed = nearest_command(heard)
    assert fixed is not None and fixed[0] == meant


@pytest.mark.parametrize(
    "text",
    [
        *COMMANDS, "Set the alarm.", "Play the weekend.", "Why did you cancel the alarm?", "Turn on the kitchen lights",
        "Play the Muse", "Show me the leather jackets", "Stop the car", "Play Mozart", "Show me the server",
        "Turn the heater on", "Cancel my order", "Go to my homework", "Pause", "What time is sunset?", "",
    ],
)
def test_other_requests_are_left_alone(text: str) -> None:
    assert nearest_command(text) is None


TRACKS = ("Laufey - From The Start (Official Audio)", "Good Kid - From The Start (Official Lyric Video)", "AJR - Bang! (Official Video)", "Maps", "The Beatles - Yesterday", "Mumford & Sons - Little Lion Man")


@pytest.mark.parametrize("who", ["Loughy", "Lufti", "Lalfi", "Lauchi"])
def test_the_singer_is_worked_out_from_the_song(who: str) -> None:
    fixed = right_artist(f"Play From the Start by {who} and set the volume to 50.", TRACKS)
    assert fixed is not None and fixed[0] == "Play From the Start by Laufey and set the volume to 50."


@pytest.mark.parametrize(
    "text",
    [
        "Play From the Start by Laufey.", "Play from the start by good kid", "Play Maps by Lufti", "Play from the start",
        "start from the start by pressing play", "play yesterday by ray charles", "play yesterday by the carpenters",
        "Play yesterday from my playlist", "play little lion man by mumford and sons", "turn off the lights",
    ],
)
def test_a_right_or_unknown_singer_is_left_alone(text: str) -> None:
    assert right_artist(text, TRACKS) is None


# ---------------------------------------------------------------- who is talking
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Remember my voice, I'm Alex.", ("learn", "Alex")), ("Can you learn my voice? My name is Sam.", ("learn", "Sam")),
        ("Learn my voice", ("learn", None)), ("Who am I?", ("who", None)), ("Do you recognize my voice?", ("who", None)),
        ("Forget my voice.", ("forget", None)), ("forget Sam's voice", ("forget", "Sam")),
        ("Who is this song by?", None), ("Don't remember my voice", None), ("Don't forget my voice", None), ("Who is this?", None),
        ("Delete my voice memo", None), ("Delete mom's voice memo", None), ("play The Voice", None), ("who is the president", None),
    ],
)
def test_requests_about_voices(text: str, expected: tuple[str, str | None] | None) -> None:
    assert voice_request(text) == expected


def test_a_name_given_on_its_own() -> None:
    assert spoken_name("Alex.", alone=True) == "Alex" and spoken_name("It's Sam", alone=True) == "Sam"
    assert spoken_name("no", alone=True) is None and spoken_name("Alex.") is None


def _unit(*values: float) -> np.ndarray:
    v = np.asarray(values, dtype=np.float32)
    return v / np.linalg.norm(v)


def test_a_voice_is_only_named_when_it_is_clear_whose_it_is(tmp_path: Path) -> None:
    book = SpeakerBook(tmp_path / "speakers.json")
    book.learn("Alex", [_unit(1, 0, 0), _unit(1, 0.2, 0)])
    book.learn("Sam", [_unit(0, 1, 0)])
    again = SpeakerBook(tmp_path / "speakers.json")
    assert again.names == ["Alex", "Sam"]
    assert again.who(_unit(1, 0.1, 0.3)) == "Alex"
    assert again.who(_unit(0, 0, 1)) is None, "a stranger"
    assert again.who(_unit(1, 1.1, 0)) is None, "between two people"
    assert again.who(np.ones(5, np.float32)) is None, "a print from another model"
    assert again.forget("Sam") and not again.forget("Sam")
    assert SpeakerBook(tmp_path / "speakers.json").names == ["Alex"]


def test_a_broken_voice_file_does_not_stop_torva(tmp_path: Path) -> None:
    (tmp_path / "speakers.json").write_text("[oops", encoding="utf-8")
    assert SpeakerBook(tmp_path / "speakers.json").names == []


class _FakeSpeaker:
    def __init__(self) -> None:
        self.next = _unit(1, 0, 0)

    def embed(self, _audio: np.ndarray) -> np.ndarray:
        return self.next


def _voice_session(runtime: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, _FakeSpeaker, list[str], Any]:  # noqa: F811
    net = _FakeSpeaker()
    monkeypatch.setitem(MODELS._ready, "speaker", net)
    s = _device(runtime)
    said: list[str] = []

    async def speak(line: str, *_a: Any, **_kw: Any) -> None:
        said.append(line)

    async def listen(*_a: Any) -> None:
        said.append("(listens)")

    monkeypatch.setattr(s, "_speak_single", speak)
    monkeypatch.setattr(s, "_begin_follow_up_listen", listen)

    async def turn(text: str, mode: str = "followup", seconds: float = 2.0) -> bool:
        s._turn_mode, s._last_clip = mode, bytes(int(seconds * 32000))
        return await s._maybe_learn_voice(text, 1, False)

    return s, net, said, turn


def test_teaching_torva_a_voice(runtime, monkeypatch) -> None:  # noqa: F811
    s, net, said, turn = _voice_session(runtime, monkeypatch)

    async def go() -> None:
        assert await turn("Remember my voice.", mode="wake")
        assert said == ["Sure. What's your name?", "(listens)"]
        assert await turn("Alex.", seconds=0.8)  # too short to learn from, but the name counts
        assert said[2].startswith("Nice to meet you, Alex. ") and SPEAKERS.names == []
        assert await turn("I went to work and then I went home.")
        net.next = _unit(0, 1, 0)
        assert await turn("Turn that down please, I'm on the phone.")  # somebody else: not mixed in
        assert SPEAKERS.names == []
        net.next = _unit(1, 0.1, 0)
        assert await turn("I'd like pasta for dinner.")
        assert said[-1] == "Thanks, Alex. I'll know your voice from now on." and SPEAKERS.names == ["Alex"]
        assert await s._whose_voice(bytes(64000)) == "Alex"
        assert not await turn("what's the weather", mode="wake")

    asyncio.run(go())


def test_a_lesson_ends_when_something_else_is_asked(runtime, monkeypatch) -> None:  # noqa: F811
    s, _net, said, turn = _voice_session(runtime, monkeypatch)

    async def go() -> None:
        await turn("Remember my voice, I'm Alex", mode="wake")
        assert not await turn("Play some music", mode="wake") and s._lesson is None
        await turn("Remember my voice, I'm Alex", mode="wake")
        assert await turn("Never mind.") and said[-1] == "Okay, I won't." and s._lesson is None
        assert SPEAKERS.names == []

    asyncio.run(go())


def test_a_lesson_does_not_ask_forever(runtime, monkeypatch) -> None:  # noqa: F811
    s, _net, said, turn = _voice_session(runtime, monkeypatch)

    async def go() -> None:
        await turn("Remember my voice.", mode="wake")
        for _ in range(speakers.MAX_TRIES - 1):
            assert s._lesson is not None and await turn("and then the other three people")
        assert s._lesson is None and said[-1].startswith("I couldn't hear you well enough")
        await turn("Remember my voice.", mode="wake")
        s._lesson.asked_at -= speakers.LESSON_S + 1
        assert not await turn("Alex.") and s._lesson is None, "an old question, long forgotten"

    asyncio.run(go())


def test_the_model_is_told_who_is_talking(runtime, monkeypatch) -> None:  # noqa: F811
    from server.ui_bus import CURRENT_SPEAKER

    async def go() -> None:
        s = _device(runtime)
        seen: list[Any] = []

        async def impl(*_a: Any) -> None:
            seen.append((CURRENT_SPEAKER.get(), "You are talking to Alex" in await runtime.llm._system_prompt()))

        monkeypatch.setattr(s, "_run_turn_impl", impl)
        for meta in ({"source": "voice", "speaker": "Alex"}, None):  # then a typed one
            s._next_turn_meta = meta
            await s._run_turn("hello", 1)
        assert seen == [("Alex", True), (None, False)]

    asyncio.run(go())


def test_smart_turn_runs_beside_the_microphone(runtime, monkeypatch, tone_vad) -> None:  # noqa: F811
    class Turn:
        def finished(self, audio: np.ndarray) -> float:
            assert audio.dtype == np.float32 and len(audio) > 16000
            time.sleep(0.05)
            return 0.05

    monkeypatch.setitem(MODELS._ready, "turn", Turn())
    monkeypatch.setattr(main_mod.DeviceSession, "_whose_voice", lambda _s, _c: asyncio.sleep(0))

    async def go() -> None:
        s = _device(runtime)
        clips: list[bytes] = []

        async def finish(clip: bytes, final: bool = False) -> None:
            clips.append(clip)
            s.collecting = False

        monkeypatch.setattr(s, "_finish_capture", finish)
        await s._begin_capture(mode="ptt")
        for _ in range(60):
            await s.on_pcm(VOICE)
        silent = 0
        while not clips and silent < 2000:
            await s.on_pcm(QUIET)
            silent += 30
            await asyncio.sleep(0.03)
        assert 1300 <= silent <= 1350

    asyncio.run(go())

"""Echo canceller: simulated rooms (synthetic music and speech through a decaying-noise impulse response).

These prove the algorithm and its fail-safes. They say nothing about the Echo Show 5's real speaker and microphone.
"""
from __future__ import annotations

import io
import logging
import time
import wave

import numpy as np
import pytest

from server.aec import (
    BLOCK,
    SR,
    AecConfig,
    AecManager,
    EchoFilter,
    EchoReference,
    EchoStream,
    MusicSource,
    SampleRing,
    TtsSource,
    decode_track_16k,
    decode_wav_16k,
    gcc_phat,
)
from server.tests.aec_sim import erle_db, make_scene, music_like, room_ir, run_music_stream, speech_like, to_pcm

NOISE = 0.0003  # about -70 dBFS mic noise: ERLE is capped by echo-to-noise, so keep the echo well above it

ROOMS = [
    pytest.param(0.5, 80.0, 250.0, id="gain0.5-bulk80-tail250"),
    pytest.param(0.25, 40.0, 150.0, id="gain0.25-bulk40-tail150"),
    pytest.param(1.0, 120.0, 300.0, id="gain1.0-bulk120-tail300"),
]


def wav_bytes(samples: np.ndarray, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(to_pcm(samples).tobytes())
    return buf.getvalue()


# -- convergence ------------------------------------------------------------------------------------
@pytest.mark.parametrize("gain,bulk,tail", ROOMS)
def test_erle_reaches_15_db_on_music_only(gain: float, bulk: float, tail: float) -> None:
    scene = make_scene(16.0, bulk_ms=bulk, tail_ms=tail, echo_gain=gain, noise=NOISE)
    out, stream = run_music_stream(scene)
    assert erle_db(scene["mic"], out, scene["echo"], 8.0, 16.0) >= 15.0
    assert stream.status()["delay_ms"] == pytest.approx(bulk + 20.0, abs=10.0)
    assert stream.status()["converged"] is True
    assert stream.status()["errors"] == 0


def test_cancels_within_a_few_seconds() -> None:
    scene = make_scene(8.0, noise=NOISE)
    out, _ = run_music_stream(scene)
    assert erle_db(scene["mic"], out, scene["echo"], 3.0, 5.0) >= 10.0


def test_tonal_music_still_converges() -> None:
    """The hard case for any NLMS filter: harmonics and nothing broadband."""
    scene = make_scene(20.0, ref=music_like(20.0, broadband=0.0), noise=NOISE)
    out, _ = run_music_stream(scene)
    assert erle_db(scene["mic"], out, scene["echo"], 12.0, 20.0) >= 12.0


# -- delay estimation ---------------------------------------------------------------------------------
@pytest.mark.parametrize("delay_ms", [20, 100, 400, 900, 1400])
@pytest.mark.parametrize("scale", [0.2, 1.0])
def test_gcc_phat_finds_the_delay_regardless_of_level(delay_ms: int, scale: float) -> None:
    ref = music_like(5.0, seed=5)
    win, max_lag = int(1.6 * SR), int(1.5 * SR)
    d = int(delay_ms * SR / 1000)
    mic = np.zeros_like(ref)
    mic[d:] = ref[: len(ref) - d] * 0.15 * scale
    mic += 0.002 * np.random.default_rng(3).standard_normal(len(mic)).astype(np.float32)
    end = len(ref) - 1000
    lag, conf, rho2, gain = gcc_phat(mic[end - win : end], ref[end - win - max_lag : end], max_lag)
    assert abs(lag - d) <= 0.010 * SR
    assert conf > 6.0
    assert rho2 > 0.1
    assert gain == pytest.approx(0.15 * scale, rel=0.25)


def test_reference_that_lags_the_echo_is_left_alone() -> None:
    """A position report so late that the reference trails the echo (negative delay) is outside the model:
    the canceller must stay out of the way rather than subtract something misaligned."""
    scene = make_scene(10.0, bulk_ms=80.0, noise=NOISE)
    out, stream = run_music_stream(scene, report_offset=0.4)
    assert float(np.sum(out**2)) <= float(np.sum(scene["mic"] ** 2)) * 1.05
    assert stream.status()["errors"] == 0


def test_delay_estimate_survives_a_reference_that_leads_by_a_second() -> None:
    scene = make_scene(12.0, bulk_ms=80.0, noise=NOISE)
    # report the position as if playback had started a second *earlier*: the echo lags the reference by 1.1 s
    out, stream = run_music_stream(scene, report_offset=-1.0)
    assert stream.status()["delay_ms"] == pytest.approx(1100.0, abs=10.0)
    assert erle_db(scene["mic"], out, scene["echo"], 8.0, 12.0) >= 12.0


def _tts_reply(seed: int, secs: float = 5.0) -> np.ndarray:
    """A speech-like reply: voiced harmonics with a pitch contour, plus a breathy broadband bed."""
    speech = speech_like(secs, seed=seed, f0=110 + 12 * seed) * 1.5
    rng = np.random.default_rng(seed)
    spec = np.fft.rfft(rng.standard_normal(len(speech))) / np.sqrt(np.fft.rfftfreq(len(speech), 1 / SR) / 200 + 1)
    pink = np.fft.irfft(spec, n=len(speech))
    gate = np.sin(2 * np.pi * 3.7 * np.arange(len(speech)) / SR) > -0.2
    return (speech + 0.08 * pink / np.std(pink) * gate).astype(np.float32)


def test_later_replies_cancel_from_the_first_seconds_despite_start_jitter() -> None:
    """The device starts each reply 0 to 30 ms after it was sent. The speaker-to-mic path is the same, so what the
    filter learned on the first reply must carry over once the new reply's timing is confirmed."""
    ir = room_ir(np.random.default_rng(30), 220, 100)
    stream = EchoStream("sim", EchoReference(None), AecConfig())
    results = []
    for k, seed in enumerate([1, 2, 3]):
        reply = _tts_reply(seed)
        n = len(reply) + SR
        jitter = int(np.random.default_rng(50 + k).integers(0, 480))
        echo = np.convolve(np.concatenate((reply, np.zeros(n - len(reply), np.float32))), ir)[:n] * 0.5
        echo = np.concatenate((np.zeros(jitter, np.float32), echo))[:n]
        mic = (echo + NOISE * np.random.default_rng(k).standard_normal(n)).astype(np.float32)
        t0 = 1000.0 if k == 0 else stream.t0 + stream.n_total / SR - 0.02  # the mic stream is continuous
        for j in range(0, len(reply), int(1.7 * SR)):  # the server sends a reply as sentence-sized chunks at once
            stream.ref.tts.add(reply[j : j + int(1.7 * SR)], t0)
        pcm = to_pcm(mic)
        out = []
        for i in range(0, n - BLOCK + 1, BLOCK):
            out.append(np.frombuffer(stream.process(pcm[i : i + BLOCK].tobytes(), t0 + (i + BLOCK) / SR + 0.02), dtype=np.int16))
        cleaned = np.concatenate(out).astype(np.float32) / 32768.0
        results.append(erle_db(mic, cleaned, echo, 2.0, 4.0))
        quiet = to_pcm(NOISE * np.random.default_rng(99).standard_normal(5 * SR))
        for i in range(0, len(quiet), BLOCK):  # the gap between replies, fed through the same stream
            stream.process(quiet[i : i + BLOCK].tobytes(), stream.t0 + (stream.n_total + BLOCK) / SR + 0.02)
    assert results[0] >= 8.0  # learning from scratch
    assert results[1] >= 20.0 and results[2] >= 20.0
    assert stream.filter.resets == 0 and stream.errors == 0


class _Mic:
    """A device's microphone: real time passes whether or not audio reaches the server."""

    def __init__(self) -> None:
        self.stream = EchoStream("sim", EchoReference(None), AecConfig())
        self.now = 1000.0
        self._ir = room_ir(np.random.default_rng(30), 220, 100)

    def silence(self, seconds: float) -> None:
        noise = to_pcm(NOISE * np.random.default_rng(99).standard_normal(int(seconds * SR)))
        self._send(noise)

    def reply(self, seed: int) -> float:
        """Torva speaks and the mic hears it; returns the echo reduction between 2 and 4 s in."""
        reply = _tts_reply(seed)
        echo = np.convolve(reply, self._ir)[: len(reply)] * 0.5
        mic = (echo + NOISE * np.random.default_rng(seed).standard_normal(len(echo))).astype(np.float32)
        self.stream.ref.tts.add(reply, self.now)
        return erle_db(mic, self._send(to_pcm(mic)), echo, 2.0, 4.0)

    def _send(self, pcm: np.ndarray, stall: tuple[float, float] = (0.0, 0.0)) -> np.ndarray:
        out = []
        started = self.now
        for i in range(0, len(pcm) - BLOCK + 1, BLOCK):
            captured = started + (i + BLOCK) / SR
            arrives = max(captured, started + stall[1]) if captured >= started + stall[0] else captured
            out.append(np.frombuffer(self.stream.process(pcm[i : i + BLOCK].tobytes(), arrives + 0.02), dtype=np.int16))
        self.now = started + len(pcm) / SR
        return np.concatenate(out).astype(np.float32) / 32768.0


@pytest.mark.parametrize("gap_s", [0.4, 0.9, 3.0, 170.0])
def test_a_gap_in_the_mic_audio_does_not_shift_every_later_reply(gap_s: float) -> None:
    """Muting, a reconnect or a phone that only streams after its wake: no audio arrives while time passes. The clock
    used to stay behind by the length of the gap until the server restarted, so replies were cancelled minutes late."""
    mic = _Mic()
    mic.silence(2.0)
    mic.reply(1)
    mic.now += gap_s
    mic.silence(2.0)
    assert mic.stream.t0 + mic.stream.n_total / SR == pytest.approx(mic.now, abs=0.05)
    mic.reply(2)
    mic.silence(5.0)
    assert mic.reply(3) >= 15.0
    assert mic.stream.errors == 0


def test_a_gap_right_before_a_reply_is_noticed_at_once() -> None:
    mic = _Mic()
    mic.silence(2.0)
    mic.now += 60.0
    assert mic.reply(1) >= 8.0


@pytest.mark.parametrize("stall_s", [0.5, 2.5])
def test_late_audio_that_arrives_in_a_burst_does_not_move_the_clock(stall_s: float) -> None:
    mic = _Mic()
    mic.silence(3.0)
    before = mic.stream.t0
    mic._send(to_pcm(NOISE * np.random.default_rng(5).standard_normal(6 * SR)), stall=(1.0, 1.0 + stall_s))
    assert mic.stream.t0 == pytest.approx(before, abs=0.005)


# -- double talk --------------------------------------------------------------------------------------
@pytest.mark.parametrize("level", [0.1, 0.25, 0.5])
def test_near_end_speech_survives_double_talk(level: float) -> None:
    scene = make_scene(22.0, near=(10.0, 15.0), near_level=level, noise=NOISE)
    out, _ = run_music_stream(scene)
    a, b = 10 * SR, 15 * SR
    speech, cleaned = scene["speech"][a:b], out[a:b]
    corr = float(np.dot(speech, cleaned) / np.sqrt(np.dot(speech, speech) * np.dot(cleaned, cleaned)))
    gain_db = 10 * np.log10(np.sum(cleaned**2) / np.sum(speech**2))
    assert corr > 0.95
    assert abs(gain_db) < 3.0
    # the echo is still gone before and after the speech
    assert erle_db(scene["mic"], out, scene["echo"], 7.0, 10.0) >= 15.0
    assert erle_db(scene["mic"], out, scene["echo"], 17.0, 22.0) >= 15.0


def test_speech_that_starts_before_convergence_is_not_damaged() -> None:
    scene = make_scene(14.0, near=(2.0, 6.0), near_level=0.25, noise=NOISE)
    out, _ = run_music_stream(scene)
    a, b = 2 * SR, 6 * SR
    gain_db = 10 * np.log10(np.sum(out[a:b] ** 2) / np.sum(scene["speech"][a:b] ** 2))
    assert gain_db < 3.0  # never louder than the speech plus its echo would be
    assert float(np.sum(out[a:b] ** 2)) < float(np.sum(scene["mic"][a:b] ** 2)) * 1.01


# -- fail-safes ---------------------------------------------------------------------------------------
def test_idle_stream_returns_the_same_bytes_untouched() -> None:
    stream = EchoStream("d", EchoReference(MusicSource()), AecConfig())
    pcm = to_pcm(np.random.default_rng(0).standard_normal(BLOCK) * 0.05).tobytes()
    assert stream.process(pcm, 1000.0) is pcm
    assert stream.engaged is False


def test_missing_reference_track_means_pass_through() -> None:
    """Music is 'playing' per the display but the server has no audio for it (undecodable format)."""
    music = MusicSource()
    music.on_load("x")
    music.on_state({"status": "playing", "position": 1.0, "item_id": "x"}, 1000.0)
    stream = EchoStream("d", EchoReference(music), AecConfig())
    pcm = to_pcm(np.random.default_rng(0).standard_normal(1280) * 0.05).tobytes()
    assert stream.process(pcm, 1000.1) is pcm
    assert stream.engaged is False


def test_unrelated_reference_never_makes_the_mic_louder() -> None:
    """The reference is wrong (a different song): the filter must not add energy."""
    scene = make_scene(12.0, noise=NOISE)
    wrong = dict(scene, ref=music_like(12.0, seed=99))
    out, stream = run_music_stream(wrong)
    assert float(np.sum(out**2)) <= float(np.sum(scene["mic"] ** 2)) * 1.05
    assert stream.status()["errors"] == 0


def test_nan_reference_returns_the_mic_block_and_resets() -> None:
    f = EchoFilter(8, BLOCK, 0.8)
    d = (np.random.default_rng(1).standard_normal(BLOCK) * 0.05).astype(np.float32)
    x = np.full(BLOCK, np.nan, dtype=np.float32)
    f.process(d, d.copy())
    out, info = f.process(d, x)
    assert np.array_equal(out, d)
    assert info["failsafe"] is True
    assert np.isfinite(f.Wf.real).all()


def test_sustained_divergence_resets_the_filter(caplog: pytest.LogCaptureFixture) -> None:
    f = EchoFilter(8, BLOCK, 0.8)
    rng = np.random.default_rng(1)
    f.seed(0, 1.0)
    for _ in range(40):
        d = (rng.standard_normal(BLOCK) * 0.05).astype(np.float32)
        x = (rng.standard_normal(BLOCK) * 0.5).astype(np.float32)  # a loud reference the mic does not contain
        out, _info = f.process(d, x)
        assert float(out @ out) <= 1.25 * float(d @ d) + 1e-9  # never louder than the mic
    assert f.resets >= 1


def test_internal_error_passes_audio_through_and_backs_off(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    music = MusicSource()
    music.on_load("t")
    music.set_track("t", to_pcm(music_like(4.0)))
    music.on_state({"status": "playing", "position": 0.0, "item_id": "t"}, 1000.0)
    stream = EchoStream("d", EchoReference(music), AecConfig())

    def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(stream, "_process_block", boom)
    pcm = to_pcm(np.random.default_rng(0).standard_normal(1280) * 0.05)
    with caplog.at_level(logging.ERROR, logger="torva.aec"):
        out = stream.process(pcm.tobytes(), 1000.1)
    assert out == pcm.tobytes()
    assert stream.errors == 1
    assert "aec failed" in caplog.text
    assert stream.process(pcm.tobytes(), 1000.2) == pcm.tobytes()  # backed off: untouched, no second attempt
    assert stream.errors == 1


def test_disabled_config_never_touches_audio() -> None:
    manager = AecManager(AecConfig(enabled=False))
    manager.on_outgoing("d", {"type": "tts_chunk", "audio_b64": "AAAA"})
    pcm = b"\x01\x00" * 1280
    assert manager.process("d", pcm) is pcm


# -- chunk sizes --------------------------------------------------------------------------------------
@pytest.mark.parametrize("chunk", [320, 1280, 640])
def test_frame_sizes_give_identical_output(chunk: int) -> None:
    scene = make_scene(6.0, noise=NOISE)
    ref_out, _ = run_music_stream(scene, chunk=320, jitter=0.0)
    out, _ = run_music_stream(scene, chunk=chunk, jitter=0.0)
    n = min(len(out), len(ref_out))
    assert n >= 6 * SR - 1280
    assert np.array_equal(out[:n], ref_out[:n])


def test_odd_chunk_sizes_lose_no_samples() -> None:
    scene = make_scene(5.0, noise=NOISE)
    out, _ = run_music_stream(scene, chunk=200, jitter=0.0)
    mic_len = (len(scene["mic"]) // 200) * 200
    assert mic_len - BLOCK < len(out) <= mic_len
    ref_out, _ = run_music_stream(scene, chunk=320, jitter=0.0)
    n = min(len(out), len(ref_out)) - 2 * BLOCK
    assert np.allclose(out[:n], ref_out[:n], atol=1e-3)


# -- cost ---------------------------------------------------------------------------------------------
def test_cost_per_20ms_frame_is_well_under_3ms() -> None:
    scene = make_scene(10.0, noise=NOISE)
    start = time.perf_counter()
    _out, stream = run_music_stream(scene)
    per_frame = (time.perf_counter() - start) / (len(scene["mic"]) / BLOCK)
    assert stream.engaged
    assert per_frame < 0.003, f"{per_frame * 1000:.2f} ms per 20 ms frame"


# -- reference sources ---------------------------------------------------------------------------------
def test_music_source_renders_contiguous_samples_and_follows_pause() -> None:
    track = to_pcm(np.sin(2 * np.pi * 440 * np.arange(10 * SR) / SR) * 0.5)
    m = MusicSource()
    m.on_load("t")
    m.set_track("t", track)
    assert not m.ready
    m.on_state({"status": "playing", "position": 2.0, "item_id": "t"}, 100.0)
    a = m.render(100.0, BLOCK)
    b = m.render(100.0 + BLOCK / SR, BLOCK)
    expect = track[2 * SR : 2 * SR + 2 * BLOCK].astype(np.float32) / 32768.0
    assert np.allclose(np.concatenate((a, b)), expect, atol=1e-6)
    m.on_state({"status": "paused", "position": 2.04, "item_id": "t"}, 100.04)
    assert not m.active(100.05)
    assert not m.render(100.05, BLOCK).any()


def test_music_source_ignores_reports_about_a_previous_track() -> None:
    m = MusicSource()
    m.on_load("new")
    m.on_state({"status": "playing", "position": 30.0, "item_id": "old"}, 5.0)
    assert not m.playing
    m.on_state({"status": "playing", "position": 0.5, "item_id": "new"}, 6.0)
    assert m.playing and m.offset == pytest.approx(5.5)


def test_music_source_keeps_the_least_delayed_report_and_resyncs_on_seek() -> None:
    m = MusicSource()
    m.on_load("t")
    m.on_state({"status": "playing", "position": 1.0, "item_id": "t"}, 10.00)
    m.on_state({"status": "playing", "position": 2.0, "item_id": "t"}, 11.08)  # a late report
    assert m.offset == pytest.approx(9.0, abs=0.001)
    m.on_state({"status": "playing", "position": 3.0, "item_id": "t"}, 11.99)  # on time again
    assert m.offset == pytest.approx(8.99, abs=0.001)
    m.on_state({"status": "playing", "position": 40.0, "item_id": "t"}, 13.0)  # a seek
    assert m.offset == pytest.approx(-27.0)


def test_duck_mirrors_the_display_player() -> None:
    track = to_pcm(np.full(10 * SR, 0.5))
    m = MusicSource(duck_level=0.2, unduck_delay_s=0.7)
    m.on_load("t")
    m.set_track("t", track)
    m.on_state({"status": "playing", "position": 0.0, "item_id": "t"}, 0.0)
    assert m.render(0.0, BLOCK)[-1] == pytest.approx(0.5, abs=1e-3)
    m.set_duck(True, 1.0)
    assert m.render(1.1, BLOCK)[-1] == pytest.approx(0.1, abs=1e-3)
    m.set_duck(False, 2.0)  # the display waits 700 ms before restoring
    assert m.render(2.3, BLOCK)[-1] == pytest.approx(0.1, abs=1e-3)
    assert m.render(2.8, BLOCK)[-1] == pytest.approx(0.5, abs=1e-3)
    m.set_volume(0.1)  # already quieter than the duck level: ducking changes nothing
    m.set_duck(True, 4.0)
    assert m._gain_to == pytest.approx(1.0)


def test_tts_clips_play_back_to_back_and_cancel_stops_them() -> None:
    t = TtsSource()
    one = np.full(SR, 0.25, dtype=np.float32)  # 1 s
    t.add(one, 50.0)
    t.add(one, 50.0)  # sent at once: queued behind the first
    assert t.active(50.5) and t.active(51.5) and not t.active(52.1)
    assert t.render(51.5, BLOCK).max() == pytest.approx(0.25)
    t.cancel(51.0)
    t.render(51.0 - BLOCK / SR, BLOCK)
    assert not t.render(51.2, BLOCK).any()
    assert not t.active(51.2)


def test_wav_chunks_are_decoded_and_resampled_to_16k() -> None:
    tone = np.sin(2 * np.pi * 300 * np.arange(24000) / 24000).astype(np.float32) * 0.4
    out = decode_wav_16k(wav_bytes(tone, 24000))
    assert out is not None and len(out) == SR
    assert float(np.max(np.abs(out))) == pytest.approx(0.4, abs=0.02)
    assert decode_wav_16k(b"not a wav") is None
    track = decode_track_16k(wav_bytes(tone, 24000), 600.0)
    assert track is not None and track.dtype == np.int16 and len(track) == SR


def test_sample_ring_tail_pads_with_zeros_and_wraps() -> None:
    ring = SampleRing(10)
    ring.append(np.arange(1, 6, dtype=np.float32))
    assert ring.tail(8).tolist() == [0, 0, 0, 1, 2, 3, 4, 5]
    assert ring.tail(2, offset=2).tolist() == [2, 3]
    for k in range(20):
        ring.append(np.full(3, 100 + k, dtype=np.float32))
    assert ring.tail(3).tolist() == [119, 119, 119]
    assert ring.tail(6).tolist() == [118, 118, 118, 119, 119, 119]


# -- manager: TTS, mixing, music loading ---------------------------------------------------------------
def test_tts_chunks_sent_to_the_device_become_the_reference() -> None:
    manager = AecManager(AecConfig())
    speech = speech_like(3.0, seed=8) * 1.5
    chunk = {"type": "tts_chunk", "audio_b64": __import__("base64").b64encode(wav_bytes(speech, 24000)).decode(), "volume_scale": 0.5}
    manager.on_outgoing("echo", chunk, now=500.0)
    ref = manager._refs["echo"]
    assert ref.tts.active(500.5)
    assert float(np.max(np.abs(ref.tts.render(500.0, 8000)))) == pytest.approx(float(np.max(np.abs(speech))) * 0.5, rel=0.1)
    manager.on_outgoing("echo", {"type": "cancelled"}, now=500.6)
    assert not ref.tts.active(500.7)


def test_tts_over_music_is_cancelled_and_music_alone_afterwards() -> None:
    """Music ducked under a reply: both are subtracted at their own levels; the filter finds the gains."""
    secs = 30.0
    n = int(secs * SR)
    rng = np.random.default_rng(21)
    music = music_like(secs, seed=4)
    t_duck, t_unduck = 12.0, 22.7
    env = np.ones(n, dtype=np.float32)
    a, b = int(t_duck * SR), int(t_unduck * SR)
    ramp = int(0.04 * SR)
    env[a:b] = 0.2
    env[a : a + ramp] = np.linspace(1, 0.2, ramp)
    env[b : b + ramp] = np.linspace(0.2, 1, ramp)
    speech = speech_like(10.0, seed=5, f0=140) * 1.5
    tts_ref = np.zeros(n, dtype=np.float32)
    s0 = int(12.0 * SR)
    tts_ref[s0 : s0 + len(speech)] = speech
    echo = (
        np.convolve(music * env, room_ir(np.random.default_rng(30), 250, 80))[:n] * 0.5
        + np.convolve(tts_ref, room_ir(np.random.default_rng(30), 250, 120))[:n] * 0.6
    )
    mic = (echo + NOISE * rng.standard_normal(n)).astype(np.float32)

    cfg = AecConfig()
    manager = AecManager(cfg)
    manager.music_target = None
    m = manager.music
    m.on_load("t")
    m.set_track("t", to_pcm(music))
    stream = manager.stream("echo")
    stream.ref.music = m
    start = 1000.0
    m.on_state({"status": "playing", "position": 0.0, "item_id": "t"}, start)
    pcm = to_pcm(mic)
    out = []
    for i in range(0, n - BLOCK + 1, BLOCK):
        now = start + (i + BLOCK) / SR + 0.02
        if i == int(t_duck * SR) // BLOCK * BLOCK:
            manager.on_outgoing("echo", {"type": "state", "phase": "speaking"}, now=start + t_duck)
            for j in range(0, len(speech), int(3 * SR)):
                chunk = speech[j : j + int(3 * SR)]
                manager.on_outgoing(
                    "echo", {"type": "tts_chunk", "audio_b64": __import__("base64").b64encode(wav_bytes(chunk, 16000)).decode()}, now=start + 12.0
                )
        if i == int(22.0 * SR) // BLOCK * BLOCK:
            manager.on_outgoing("echo", {"type": "state", "phase": "idle"}, now=start + 22.0)
        out.append(np.frombuffer(manager.process("echo", pcm[i : i + BLOCK].tobytes(), now), dtype=np.int16))
    cleaned = np.concatenate(out).astype(np.float32) / 32768.0
    assert stream.errors == 0
    assert erle_db(mic, cleaned, echo, 8.0, 12.0) >= 15.0  # music alone
    assert erle_db(mic, cleaned, echo, 16.0, 22.0) >= 15.0  # music (ducked) plus the reply, both subtracted
    assert erle_db(mic, cleaned, echo, 24.0, 30.0) >= 15.0  # music alone again after unducking
    assert stream.status()["delays_ms"]["tts"] == pytest.approx(140.0, abs=10.0)


def test_player_events_load_the_track_and_follow_the_display() -> None:
    import asyncio

    track = np.sin(2 * np.pi * 220 * np.arange(8 * SR) / SR).astype(np.float32) * 0.3
    fetched: list[str] = []

    async def fetch(item_id: str) -> bytes | None:
        fetched.append(item_id)
        return wav_bytes(track, 16000)

    async def scenario() -> AecManager:
        manager = AecManager(AecConfig(), fetch_track=fetch)
        manager.on_player_event("load", {"item": {"id": "abc", "kind": "audio", "url": "/api/music/cache/abc"}}, "echo", now=10.0)
        for _ in range(50):
            if manager.music.track is not None:
                break
            await asyncio.sleep(0.01)
        manager.on_player_event("state", {"item_id": "abc", "status": "playing", "position": 1.0}, "echo", now=11.0)
        return manager

    manager = asyncio.run(scenario())
    assert fetched == ["abc"]
    assert manager.music.track is not None and len(manager.music.track) == 8 * SR
    assert manager.music_playing("echo") and not manager.music_playing("phone-x")
    manager.on_player_event("pause", {}, "echo", now=12.0)
    assert not manager.music_playing("echo")
    manager.on_player_event("stop", {}, "echo", now=13.0)
    # a late timeupdate after stop must not resurrect the track
    manager.on_player_event("state", {"item_id": "abc", "status": "playing", "position": 5.0, "kind": "audio"}, "echo", now=14.0)
    assert manager.music.item_id is None and not manager.music.playing


def test_video_and_undecodable_tracks_degrade_to_no_reference() -> None:
    import asyncio

    async def fetch(_item: str) -> bytes | None:
        return b"\x00garbage that no decoder knows"

    async def scenario() -> AecManager:
        manager = AecManager(AecConfig(), fetch_track=fetch)
        manager.on_player_event("load", {"item": {"id": "v1", "kind": "video"}}, "echo", now=1.0)
        assert manager.music.item_id is None
        manager.on_player_event("load", {"item": {"id": "a1", "kind": "audio"}}, "echo", now=2.0)
        await asyncio.sleep(0.2)
        manager.on_player_event("state", {"item_id": "a1", "status": "playing", "position": 0.0}, "echo", now=3.0)
        return manager

    manager = asyncio.run(scenario())
    assert manager.music.track is None
    assert not manager.music.ready
    pcm = b"\x05\x00" * 1280
    assert manager.process("echo", pcm, 3.1) is pcm


# -- config and logging --------------------------------------------------------------------------------
def test_config_defaults_and_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TORVA_AEC_ENABLED", raising=False)
    cfg = AecConfig.from_config({"audio": {"aec": {"tail_ms": 500, "mu": 0.5, "early_duck": True}}})
    assert cfg.enabled and cfg.tail_ms == 500 and cfg.partitions == 25 and cfg.mu == 0.5 and cfg.early_duck
    assert AecConfig.from_config({}).enabled is True
    monkeypatch.setenv("TORVA_AEC_ENABLED", "0")
    assert AecConfig.from_config({"audio": {"aec": {"enabled": True}}}).enabled is False
    monkeypatch.setenv("TORVA_AEC_ENABLED", "true")
    assert AecConfig.from_config({"audio": {"aec": {"enabled": False}}}).enabled is True
    with pytest.raises(ValueError):
        AecConfig.from_config({"audio": {"aec": {"tail_ms": 200}}})


def test_shipped_config_has_the_aec_block() -> None:
    from server.config import load_runtime_config

    cfg = AecConfig.from_config(load_runtime_config())
    assert cfg.tail_ms >= 250 and cfg.max_delay_ms >= 1500


def test_one_info_line_per_playback_session(caplog: pytest.LogCaptureFixture) -> None:
    scene = make_scene(10.0, noise=NOISE)
    with caplog.at_level(logging.INFO, logger="torva.aec"):
        out, stream = run_music_stream(scene)
        # the display stops reporting playing: the session ends once the echo tail has died away
        stream.ref.music.playing = False
        quiet = to_pcm(np.zeros(BLOCK, dtype=np.float32)).tobytes()
        for k in range(100):
            stream.process(quiet, 1000.0 + 10.2 + k * 0.02 + 0.02)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("aec session")]
    assert len(lines) == 1
    line = lines[0]
    for key in ("device=sim", "sources=music", "duration=", "erle_avg=", "erle_end=", "delay_ms=", "converge_s=", "double_talk=", "failsafe_blocks="):
        assert key in line
    assert stream.last_session is not None and stream.last_session["erle_avg_db"] >= 10.0
    assert stream.engaged is False


def test_status_reports_active_erle_converged_delay() -> None:
    scene = make_scene(12.0, noise=NOISE)
    _out, stream = run_music_stream(scene)
    st = stream.status()
    assert set(st) >= {"enabled", "active", "erle_db", "converged", "delay_ms"}
    assert st["active"] is True and st["converged"] is True and st["erle_db"] >= 10.0
    assert st["delay_ms"] == pytest.approx(100.0, abs=10.0)

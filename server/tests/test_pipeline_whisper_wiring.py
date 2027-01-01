"""AudioPipeline keeps one speaking-level baseline per device and forwards playback state to the detector."""
import numpy as np

from server.audio_pipeline import AudioPipeline


def _pipeline() -> AudioPipeline:
    pipe = AudioPipeline.__new__(AudioPipeline)
    pipe.sample_rate = 16000
    pipe._baselines = {}
    return pipe


def test_whisper_detection_is_per_device_and_playback_aware() -> None:
    pipe = _pipeline()
    rng = np.random.default_rng(1)
    pcm = (rng.standard_normal(16000) * 600).astype(np.int16).tobytes()
    a = pipe.detect_whisper(pcm, device_id="echo", playback_active=True)
    b = pipe.detect_whisper(pcm, device_id="phone")
    assert set(pipe._baselines) == {"echo", "phone"}
    assert a["playback_active"] is True and b["playback_active"] is False


def test_empty_audio_is_not_a_whisper() -> None:
    assert _pipeline().detect_whisper(b"", device_id="echo")["is_whisper"] is False


def test_music_playing_never_reports_whisper_for_noise_like_audio() -> None:
    """Music looks flat-spectrum and unvoiced to the detector; with playback active it must not read as a whisper."""
    pipe = _pipeline()
    rng = np.random.default_rng(7)
    noise = (rng.standard_normal(32000) * 300).astype(np.int16).tobytes()
    assert pipe.detect_whisper(noise, device_id="echo", playback_active=True)["is_whisper"] is False


def test_the_usual_speaking_level_survives_a_restart(tmp_path) -> None:
    pipe = _pipeline()
    pipe._levels_path = tmp_path / "levels.json"
    t = np.arange(16000) / 16000
    voice = (np.sign(np.sin(2 * np.pi * 130 * t)) * 900).astype(np.int16).tobytes()
    for _ in range(6):
        assert pipe.detect_whisper(voice, device_id="echo")["is_whisper"] is False
    again = _pipeline()
    again._levels_path = pipe._levels_path
    again._baselines = again._load_levels()
    assert again._baselines["echo"].count == 6
    assert abs(again._baselines["echo"].value - pipe._baselines["echo"].value) < 1e-4
    again._levels_path.write_text("[1, 2]", encoding="utf-8")
    assert again._load_levels() == {}


def test_after_speak_up_nothing_is_a_whisper_on_that_device() -> None:
    pipe = _pipeline()
    pipe._speak_up_until = {}
    rng = np.random.default_rng(1)
    pcm = (rng.standard_normal(16000) * 120).astype(np.int16).tobytes()
    assert pipe.detect_whisper(pcm, device_id="echo")["is_whisper"] is True
    pipe.speak_up("echo")
    assert pipe.detect_whisper(pcm, device_id="echo")["is_whisper"] is False
    assert pipe.detect_whisper(pcm, device_id="phone")["is_whisper"] is True

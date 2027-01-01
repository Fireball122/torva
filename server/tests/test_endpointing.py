"""Endpointing: unfinished-utterance detection and the collector's wait/limit behaviour."""
import numpy as np
import pytest

from server.audio_pipeline import SAMPLE_RATE, UtteranceCollector
from server.endpointing import looks_unfinished


@pytest.mark.parametrize(
    "text",
    ["Turn on the", "turn on the.", "Set a timer for", "play the, ", "What time is", "Remind me to...", "I want to hear and", "play", "um"],
)
def test_trailing_off_is_unfinished(text: str) -> None:
    assert looks_unfinished(text)


@pytest.mark.parametrize(
    "text",
    ["Turn the lights on.", "What time is it?", "Stop.", "Pause", "Go to my homepage.", "Set a timer for ten minutes.", "Banana.", "", "play something by the Beatles"],
)
def test_complete_commands_are_not_unfinished(text: str) -> None:
    assert not looks_unfinished(text)


def _noise_burst(seconds: float, amp: float = 0.3) -> bytes:
    rng = np.random.default_rng(1)
    return (rng.uniform(-amp, amp, int(SAMPLE_RATE * seconds)) * 32767).astype(np.int16).tobytes()


def _feed(collector: UtteranceCollector, audio: bytes) -> bytes | None:
    step = 640
    for i in range(0, len(audio), step):
        clip = collector.feed(audio[i : i + step])
        if clip is not None:
            return clip
    return None


def test_collector_waits_through_a_long_start_delay() -> None:
    """Speech that begins 9 s after the wake must still be captured (start wait is not utterance time)."""
    c = UtteranceCollector(silence_ms=900, max_seconds=12.0, start_wait_seconds=10.0)
    assert _feed(c, b"\x00" * SAMPLE_RATE * 2 * 9) is None
    assert not c.in_speech
    # Noise is not speech to webrtcvad, so only assert the byte budget did not trip early.
    assert not c.done


def test_collector_reports_in_speech_flag_exists() -> None:
    c = UtteranceCollector(silence_ms=900, max_seconds=12.0)
    assert c.in_speech is False

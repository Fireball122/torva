"""WhisperSTT wiring: beam size, vocabulary prompt, input conditioning and transcript correction (fake model)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pytest

from server.config import Settings
from server.stt import WhisperSTT, resolve_options
from server.vocab import Vocabulary


@dataclass
class Seg:
    text: str


class FakeModel:
    def __init__(self, text: str = "pet dye recipe") -> None:
        self.text = text
        self.calls: list[tuple[np.ndarray, dict[str, Any]]] = []

    def transcribe(self, samples: np.ndarray, **kwargs: Any):
        self.calls.append((samples, kwargs))
        return iter([Seg(self.text)]), None


def _pcm(rms: float, sec: float = 1.0) -> bytes:
    t = np.arange(int(16000 * sec)) / 16000
    x = np.sin(2 * np.pi * 220 * t) * (0.6 + 0.4 * np.sin(2 * np.pi * 3 * t) ** 2)
    x = x / np.sqrt(np.mean(x**2)) * rms
    return (x * 32768).astype(np.int16).tobytes()


def _stt(model: FakeModel, **settings: Any) -> WhisperSTT:
    stt = WhisperSTT(Settings(**settings))
    stt._ensure_model = lambda: model  # type: ignore[method-assign]
    stt.vocab = Vocabulary()
    stt.vocab.register("artist", ["Laufey"])
    return stt


def test_defaults_use_beam_five_prompt_conditioning_and_correction() -> None:
    opts = resolve_options(Settings())
    assert opts.beam_size == 5
    assert opts.condition is True
    assert opts.prompt_mode == "prompt"
    assert opts.correct is True
    assert opts.no_speech_threshold == pytest.approx(0.6)
    assert opts.log_prob_threshold == pytest.approx(-1.0)


def test_yaml_section_overrides_settings() -> None:
    opts = resolve_options(Settings(), {"beam_size": 2, "prompt_mode": "off", "condition_audio": False, "correct_vocab": False})
    assert (opts.beam_size, opts.prompt_mode, opts.condition, opts.correct) == (2, "off", False, False)


def test_env_style_setting_is_respected_without_yaml() -> None:
    assert resolve_options(Settings(whisper_beam_size=3)).beam_size == 3


@pytest.mark.parametrize(
    "bad", [{"beam_size": 0}, {"beam_size": 11}, {"prompt_mode": "loud"}, {"prompt_chars": 300}, {"prompt_chars": -1}]
)
def test_invalid_options_raise(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        resolve_options(Settings(), bad)


@pytest.mark.asyncio
async def test_transcribe_passes_beam_prompt_and_thresholds() -> None:
    model = FakeModel()
    stt = _stt(model)
    await stt.transcribe(_pcm(0.01))
    _, kwargs = model.calls[0]
    assert kwargs["beam_size"] == 5
    assert "Torva" in kwargs["initial_prompt"] and "Laufey" in kwargs["initial_prompt"]
    assert kwargs["no_speech_threshold"] == pytest.approx(0.6)
    assert kwargs["log_prob_threshold"] == pytest.approx(-1.0)
    assert kwargs["language"] == "en" and kwargs["vad_filter"] is True and kwargs["condition_on_previous_text"] is False


@pytest.mark.asyncio
async def test_quiet_audio_is_conditioned_before_whisper() -> None:
    model = FakeModel()
    stt = _stt(model)
    await stt.transcribe(_pcm(0.004))
    samples, _ = model.calls[0]
    assert float(np.sqrt(np.mean(samples**2))) > 0.05  # was 0.004
    assert float(np.max(np.abs(samples))) < 1.0

    raw_model = FakeModel()
    raw_stt = _stt(raw_model)
    raw_stt.options = resolve_options(Settings(), {"condition_audio": False})
    await raw_stt.transcribe(_pcm(0.004))
    assert float(np.sqrt(np.mean(raw_model.calls[0][0] ** 2))) == pytest.approx(0.004, rel=0.05)


@pytest.mark.asyncio
async def test_transcript_is_corrected_and_raw_text_is_kept() -> None:
    stt = _stt(FakeModel("what is the pet dye recipe"))
    result = await stt.transcribe_detailed(_pcm(0.01))
    assert result.text == "what is the pad thai recipe"
    assert result.raw == "what is the pet dye recipe"
    assert [(c.original, c.replacement) for c in result.corrections] == [("pet dye", "pad thai")]
    assert result.gain_db > 0 and result.input_rms > 0
    assert await stt.transcribe(_pcm(0.01)) == "what is the pad thai recipe"


@pytest.mark.asyncio
async def test_correction_can_be_switched_off() -> None:
    stt = _stt(FakeModel("pet dye recipe"))
    stt.options = resolve_options(Settings(), {"correct_vocab": False})
    assert await stt.transcribe(_pcm(0.01)) == "pet dye recipe"


@pytest.mark.asyncio
async def test_wake_clips_are_conditioned_but_get_no_prompt_and_no_correction() -> None:
    model = FakeModel("pet dye recipe")
    stt = _stt(model)
    assert await stt.transcribe(_pcm(0.004), wake=True) == "pet dye recipe"
    samples, kwargs = model.calls[0]
    assert "initial_prompt" not in kwargs and "hotwords" not in kwargs
    assert float(np.sqrt(np.mean(samples**2))) > 0.05


@pytest.mark.asyncio
async def test_hotwords_and_off_modes() -> None:
    model = FakeModel("hello")
    stt = _stt(model)
    stt.options = resolve_options(Settings(), {"prompt_mode": "hotwords"})
    await stt.transcribe(_pcm(0.01))
    assert model.calls[0][1]["hotwords"].startswith("Torva")
    assert "initial_prompt" not in model.calls[0][1]
    stt.options = resolve_options(Settings(), {"prompt_mode": "off"})
    await stt.transcribe(_pcm(0.01))
    assert "initial_prompt" not in model.calls[1][1] and "hotwords" not in model.calls[1][1]


@pytest.mark.asyncio
async def test_short_clip_returns_empty_without_calling_the_model() -> None:
    model = FakeModel()
    stt = _stt(model)
    assert await stt.transcribe(b"\x00\x01" * 100) == ""
    assert model.calls == []


class LoopingModel(FakeModel):
    """Loops when given a prompt, like distil-small.en with a long glossary; sane without one."""

    def transcribe(self, samples: np.ndarray, **kwargs: Any):
        self.calls.append((samples, kwargs))
        if "initial_prompt" in kwargs:
            return iter([Seg("Loughby, " * 60)]), None
        return iter([Seg("play something by laufey")]), None


@pytest.mark.asyncio
async def test_runaway_prompt_output_is_retried_without_the_prompt() -> None:
    model = LoopingModel()
    stt = _stt(model)
    assert await stt.transcribe(_pcm(0.01, sec=1.0)) == "play something by laufey"
    assert "initial_prompt" in model.calls[0][1]
    assert "initial_prompt" not in model.calls[1][1]


@pytest.mark.asyncio
async def test_normal_long_sentence_is_not_mistaken_for_a_loop() -> None:
    model = FakeModel("please tell me what the weather will be like tomorrow morning and in the evening")
    stt = _stt(model)
    await stt.transcribe(_pcm(0.01, sec=4.0))
    assert len(model.calls) == 1


def test_default_prompt_is_short_enough_for_distil_small() -> None:
    assert resolve_options(Settings()).prompt_chars <= 120
    assert len(_stt(FakeModel()).vocab.current_prompt(resolve_options(Settings()).prompt_chars)) <= 120


def test_status_reports_the_recognition_options() -> None:
    status = _stt(FakeModel()).status
    assert status["beam_size"] == 5 and status["condition_audio"] is True and status["prompt_mode"] == "prompt"

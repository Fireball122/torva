"""Downloads the speech models that are not here yet: `python -m server.fetch_models`.

`python -m server` runs this at every start; once the files are there it takes a second. Faster-Whisper (speech to
text) goes to the Hugging Face cache, everything else under data/models with a pinned SHA-256.
"""
from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

from server.config import PROJECT_ROOT, Settings, config_data_dir
from server.speech_models import FILES, ModelFile, fetch

_KOKORO = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0"
KOKORO_FILES = (
    ModelFile("kokoro-v1.0.onnx", f"{_KOKORO}/kokoro-v1.0.onnx", "7d5df8ecf7d4b1878015a32686053fd0eebe2bc377234608764cc0ef3636a6c5"),
    ModelFile("voices-v1.0.bin", f"{_KOKORO}/voices-v1.0.bin", "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d"),
)


def kokoro_dir() -> Path:
    """Where the voice is looked for when KOKORO_ONNX_MODEL and KOKORO_ONNX_VOICES are blank."""
    return PROJECT_ROOT / "data" / "models" / "kokoro"


def _whisper(name: str) -> None:
    if Path(name).is_dir():  # WHISPER_MODEL may point at a folder of your own
        return
    from faster_whisper import download_model

    download_model(name)


def fetch_all(settings: Settings) -> list[str]:
    """Fetch what is missing and return what could not be had, in words a person can act on."""
    steps: list[tuple[str, Callable[[], object]]] = [
        (f"speech to text (Faster-Whisper {settings.whisper_model})", lambda: _whisper(settings.whisper_model)),
    ]
    if not (settings.kokoro_onnx_model and settings.kokoro_onnx_voices):
        steps += [(f"voice (Kokoro {f.name})", lambda f=f: fetch(f, kokoro_dir())) for f in KOKORO_FILES]
    speech = config_data_dir() / "models" / "speech"
    steps += [(f"listening helper ({f.name})", lambda f=f: fetch(f, speech)) for f in FILES.values()]

    failed = []
    for label, step in steps:
        print(f"  model  {label} ...", flush=True)
        try:
            step()
        except Exception as exc:
            failed.append(f"{label}: {exc}")
    return failed


def main() -> int:
    print("Checking the speech models. The first time this downloads about 700 MB.", flush=True)
    failed = fetch_all(Settings())
    for line in failed:
        print(f"  PROBLEM  could not get {line}", flush=True)
    if failed:
        print("Check the internet connection and start again; finished files are kept.", flush=True)
        return 1
    print("All speech models are here.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

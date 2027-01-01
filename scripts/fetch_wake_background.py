"""Download the background speech features wake-word training uses (see server/wake_background.py).

openWakeWord publishes them as davidscripka/openwakeword_features on Hugging Face. The training file is 17 GB, so
only its first --gigabytes are fetched. Run on the machine that trains:

    python scripts/fetch_wake_background.py
"""
from __future__ import annotations

import argparse
import io
import sys
from pathlib import Path

import httpx
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server.config import config_wakeword_dir  # noqa: E402
from server.wake_background import BACKGROUND_DIR, NEGATIVES_FILE, VALIDATION_FILE  # noqa: E402

BASE = "https://huggingface.co/datasets/davidscripka/openwakeword_features/resolve/main/"
TRAIN_SOURCE = "openwakeword_features_ACAV100M_2000_hrs_16bit.npy"  # float16, (rows, 16, 96)
VALIDATION_SOURCE = "validation_set_features.npy"  # float32, (frames, 96)


def _download(client: httpx.Client, name: str, target: Path, header: bytes = b"", span: str = "") -> None:
    """Write `header` then the file (or its `span` of bytes) to `target`, which only appears when complete."""
    part = target.with_suffix(".part")
    with client.stream("GET", BASE + name, headers={"Range": span} if span else {}) as response:
        response.raise_for_status()
        if span and response.status_code != 206:
            raise RuntimeError(f"{name}: the server ignored the byte range")
        with part.open("wb") as out:
            out.write(header)
            for chunk in response.iter_bytes(1 << 20):
                out.write(chunk)
    part.replace(target)


def _fetch_negatives(client: httpx.Client, target: Path, max_bytes: int) -> None:
    head = client.get(BASE + TRAIN_SOURCE, headers={"Range": "bytes=0-4095"})
    head.raise_for_status()
    source = io.BytesIO(head.content)
    if np.lib.format.read_magic(source) != (1, 0):
        raise RuntimeError(f"{TRAIN_SOURCE}: unexpected npy version")
    shape, fortran, dtype = np.lib.format.read_array_header_1_0(source)
    if fortran:
        raise RuntimeError(f"{TRAIN_SOURCE}: unexpected array order")
    row = int(np.prod(shape[1:])) * dtype.itemsize
    rows = min(shape[0], max_bytes // row)
    header = io.BytesIO()
    np.lib.format.write_array_header_1_0(
        header, {"descr": np.lib.format.dtype_to_descr(dtype), "fortran_order": False, "shape": (rows, *shape[1:])}
    )
    start = source.tell()
    _download(client, TRAIN_SOURCE, target, header.getvalue(), f"bytes={start}-{start + rows * row - 1}")
    print(f"{target}: {rows} windows")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--wakeword-dir", type=Path, default=None, help="defaults to the configured wake-word folder")
    parser.add_argument("--gigabytes", type=float, default=1.0, help="how much of the training file to fetch")
    args = parser.parse_args()
    root = (args.wakeword_dir or config_wakeword_dir()) / BACKGROUND_DIR
    root.mkdir(parents=True, exist_ok=True)
    with httpx.Client(follow_redirects=True, timeout=120.0) as client:
        _fetch_negatives(client, root / NEGATIVES_FILE, int(args.gigabytes * 1e9))
        _download(client, VALIDATION_SOURCE, root / VALIDATION_FILE)
    print(f"{root / VALIDATION_FILE}: done")


if __name__ == "__main__":
    main()

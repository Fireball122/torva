"""interactions.jsonl rotation, retention and failure handling."""
from __future__ import annotations

import gzip
import json
import logging
import math
import os
import threading
import time
from pathlib import Path

import pytest

from server import interaction_log
from server.interaction_log import (
    DEFAULT_KEEP,
    DEFAULT_MAX_MB,
    InteractionLog,
    fold,
    prune_dir,
    rotate_file,
    rotated_generations,
    rotation_limits,
)


@pytest.fixture(autouse=True)
def _no_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TORVA_LOG_MAX_MB", raising=False)
    monkeypatch.delenv("TORVA_LOG_KEEP", raising=False)


def _gz_events(path: Path) -> list[dict]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def _all_seqs(log: InteractionLog) -> list[int]:
    """Every seq on disk, oldest first: the archives read directly, then the live file."""
    seqs: list[int] = []
    for gen in reversed(rotated_generations(log.path)):
        seqs += [e["seq"] for e in _gz_events(gen)]
    if log.path.exists():
        seqs += [json.loads(line)["seq"] for line in log.path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return seqs


def _age(path: Path, days: float) -> None:
    stamp = time.time() - days * 86400
    os.utime(path, (stamp, stamp))


# ------------------------------------------------------------------ limits


def test_defaults_are_20mb_and_five_generations() -> None:
    assert rotation_limits() == (int(DEFAULT_MAX_MB * 1024 * 1024), DEFAULT_KEEP) == (20 * 1024 * 1024, 5)


def test_env_overrides_and_junk_falls_back(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("TORVA_LOG_MAX_MB", "0.5")
    monkeypatch.setenv("TORVA_LOG_KEEP", "2")
    assert rotation_limits() == (524288, 2)
    monkeypatch.setenv("TORVA_LOG_KEEP", "0")
    assert rotation_limits()[1] == 0
    with caplog.at_level(logging.WARNING, logger="torva.interactions"):
        for bad_mb in ("banana", "-3", "0", "nan", "inf"):
            monkeypatch.setenv("TORVA_LOG_MAX_MB", bad_mb)
            assert rotation_limits()[0] == 20 * 1024 * 1024
        for bad_keep in ("many", "-1", "1.5", "99999"):
            monkeypatch.setenv("TORVA_LOG_KEEP", bad_keep)
            assert rotation_limits()[1] == DEFAULT_KEEP
    assert "TORVA_LOG_MAX_MB" in caplog.text and "TORVA_LOG_KEEP" in caplog.text


def test_env_limits_drive_rotation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TORVA_LOG_MAX_MB", "0.002")  # about 2 KB
    monkeypatch.setenv("TORVA_LOG_KEEP", "2")
    log = InteractionLog(tmp_path / "interactions.jsonl")
    for i in range(300):
        log.write({"ev": "note", "seq": i, "text": "x" * 40})
    gens = rotated_generations(log.path)
    assert len(gens) == 2 and [g.name for g in gens] == ["interactions.jsonl.1.gz", "interactions.jsonl.2.gz"]
    assert log.path.stat().st_size < 4096


# ------------------------------------------------------------------ rotation


def test_rotation_archives_to_gz_and_keeps_every_event(tmp_path: Path) -> None:
    log = InteractionLog(tmp_path / "interactions.jsonl", max_bytes=2000, keep=1000)
    for i in range(200):
        log.write({"ev": "note", "seq": i, "text": "y" * 30})
    gens = rotated_generations(log.path)
    assert gens and all(g.name.endswith(".gz") for g in gens)
    assert log.path.stat().st_size < 2000 + 200
    assert _all_seqs(log) == list(range(200))  # nothing lost, nothing duplicated, in order
    assert [e["seq"] for e in log.read_events(max_bytes=10**9)] == list(range(200))  # the API reads across the boundary
    assert not list(tmp_path.glob("*.tmp"))


def test_oldest_generation_is_deleted_beyond_keep(tmp_path: Path) -> None:
    log = InteractionLog(tmp_path / "interactions.jsonl", max_bytes=1500, keep=3)
    for i in range(600):
        log.write({"ev": "note", "seq": i, "text": "z" * 30})
    names = sorted(p.name for p in tmp_path.iterdir())
    assert names == ["interactions.jsonl", "interactions.jsonl.1.gz", "interactions.jsonl.2.gz", "interactions.jsonl.3.gz"]
    seqs = _all_seqs(log)
    assert seqs == sorted(seqs) and seqs[-1] == 599 and seqs[0] > 0  # the newest survive, the oldest are gone


def test_lowering_keep_prunes_the_extra_generations(tmp_path: Path) -> None:
    path = tmp_path / "interactions.jsonl"
    for n in range(1, 6):
        with gzip.open(tmp_path / f"interactions.jsonl.{n}.gz", "wb") as fh:
            fh.write(b"{}\n")
    path.write_text("{}\n", encoding="utf-8")
    rotate_file(path, keep=2)
    assert [g.name for g in rotated_generations(path)] == ["interactions.jsonl.1.gz", "interactions.jsonl.2.gz"]
    assert not path.exists()


def test_keep_zero_just_empties_the_file(tmp_path: Path) -> None:
    log = InteractionLog(tmp_path / "interactions.jsonl", max_bytes=1000, keep=0)
    for i in range(100):
        log.write({"ev": "note", "seq": i, "text": "q" * 30})
    assert rotated_generations(log.path) == [] and log.path.stat().st_size < 1200


def test_reading_works_right_after_a_rotation(tmp_path: Path) -> None:
    log = InteractionLog(tmp_path / "interactions.jsonl", max_bytes=100_000, keep=5)
    for i in range(5):
        t = log.begin(f"question {i}", source="ui")
        t.reply("answer")
        t.end()
    before = [t["text"] for t in fold(log.read_events())]
    rotate_file(log.path, 5)  # the live file is now empty
    assert not log.path.exists()
    after = [t["text"] for t in fold(log.read_events())]
    assert after == before == [f"question {i}" for i in range(5)]
    log.begin("fresh", source="ui").end()
    assert [t["text"] for t in fold(log.read_events())][-2:] == ["question 4", "fresh"]
    assert [t["text"] for t in log.turns(limit=3)] == ["fresh", "question 4", "question 3"]


def test_read_budget_limits_how_much_archive_is_read(tmp_path: Path) -> None:
    log = InteractionLog(tmp_path / "interactions.jsonl", max_bytes=1500, keep=50)
    for i in range(400):
        log.write({"ev": "note", "seq": i, "text": "w" * 30})
    tail = log.read_events(max_bytes=5000)
    assert 20 < len(tail) < 80 and tail[-1]["seq"] == 399


def test_concurrent_writers_across_rotations_lose_nothing(tmp_path: Path) -> None:
    log = InteractionLog(tmp_path / "interactions.jsonl", max_bytes=3000, keep=10_000)
    errors: list[BaseException] = []
    threads_n, per = 8, 120

    def worker(k: int) -> None:
        try:
            for j in range(per):
                log.write({"ev": "note", "seq": k * per + j, "text": "c" * 25})
                if j % 20 == 0:
                    log.read_events(max_bytes=20_000)  # readers racing the rotations
        except BaseException as exc:  # noqa: BLE001 - the test reports any failure from a thread
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(k,)) for k in range(threads_n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert not errors and log.write_errors == 0
    assert sorted(_all_seqs(log)) == list(range(threads_n * per))
    assert len(rotated_generations(log.path)) >= 3
    assert not list(tmp_path.glob("*.tmp"))


# ------------------------------------------------------------------ damaged data


def test_a_torn_last_line_does_not_swallow_the_next_event(tmp_path: Path) -> None:
    path = tmp_path / "interactions.jsonl"
    path.write_text(json.dumps({"t": 1.0, "ev": "note", "seq": 1}) + '\n{"t": 2.0, "ev": "no', encoding="utf-8")  # crash mid-write
    log = InteractionLog(path)
    log.write({"ev": "note", "seq": 3})
    log.write({"ev": "note", "seq": 4})
    assert [e["seq"] for e in log.read_events()] == [1, 3, 4]


def test_corrupt_and_non_object_lines_are_skipped(tmp_path: Path) -> None:
    path = tmp_path / "interactions.jsonl"
    good = json.dumps({"t": 5.0, "ev": "start", "turn": "a", "text": "hi", "source": "ui"})
    path.write_bytes(
        b"123\n[1, 2]\n\"str\"\nnull\n{not json\n" + b'{"ev": "start"}\n' + b'{"t": "x", "ev": "start"}\n\xff\xfe\n' + good.encode() + b"\n"
    )
    events = InteractionLog(path).read_events()
    assert [e["turn"] for e in events] == ["a"]
    assert [t["text"] for t in fold(events)] == ["hi"]


def test_a_damaged_archive_does_not_break_reading(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    log = InteractionLog(tmp_path / "interactions.jsonl", max_bytes=10_000_000)
    log.write({"ev": "note", "seq": 1})
    (tmp_path / "interactions.jsonl.1.gz").write_bytes(b"this is not gzip at all")
    with gzip.open(tmp_path / "interactions.jsonl.2.gz", "wb") as fh:
        fh.write(json.dumps({"t": 1.0, "ev": "note", "seq": 0}).encode() + b"\n")
    with caplog.at_level(logging.WARNING, logger="torva.interactions"):
        seqs = [e["seq"] for e in log.read_events()]
    assert seqs == [0, 1]
    assert "Could not fully read" in caplog.text


def test_a_truncated_archive_still_yields_the_lines_before_the_damage(tmp_path: Path) -> None:
    gz = tmp_path / "interactions.jsonl.1.gz"
    with gzip.open(gz, "wb") as fh:
        for i in range(2000):
            fh.write(json.dumps({"t": 1.0, "ev": "note", "seq": i, "pad": "p" * 20}).encode() + b"\n")
    gz.write_bytes(gz.read_bytes()[:-200])
    log = InteractionLog(tmp_path / "interactions.jsonl")
    seqs = [e["seq"] for e in log.read_events(max_bytes=10**9)]
    assert seqs and seqs == list(range(len(seqs)))


# ------------------------------------------------------------------ failure surfacing


def test_a_disk_write_failure_logs_an_error_and_never_raises(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    blocker = tmp_path / "data"
    blocker.write_text("i am a file, not a directory", encoding="utf-8")
    log = InteractionLog(blocker / "interactions.jsonl")
    with caplog.at_level(logging.ERROR, logger="torva.interactions"):
        turn = log.begin("hello", source="ui")
        turn.route("router:x")
        turn.reply("hi")
        turn.end()  # a whole turn runs through a dead disk without raising
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1  # throttled: one line, not one per event
    assert "write failed" in errors[0].getMessage()
    assert log.write_errors >= 4 and "write" in log.last_error
    assert log.read_events() == []


def test_a_failing_open_is_reported_too(tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    log = InteractionLog(tmp_path / "interactions.jsonl")
    real_open = Path.open

    def flaky(self: Path, mode: str = "r", *a, **kw):
        if self == log.path and "a" in mode:
            raise OSError(28, "No space left on device")
        return real_open(self, mode, *a, **kw)

    monkeypatch.setattr(Path, "open", flaky)
    with caplog.at_level(logging.ERROR, logger="torva.interactions"):
        log.write({"ev": "note", "seq": 1})
    assert "No space left on device" in caplog.text


def test_failed_rotation_keeps_the_live_file_and_backs_off(tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    log = InteractionLog(tmp_path / "interactions.jsonl", max_bytes=1000, keep=3)
    calls: list[int] = []

    def broken(path: Path, keep: int = 5) -> None:
        calls.append(1)
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(interaction_log, "rotate_file", broken)
    with caplog.at_level(logging.ERROR, logger="torva.interactions"):
        for i in range(100):
            log.write({"ev": "note", "seq": i, "text": "r" * 30})
    assert len(calls) == 1  # no retry storm on every write
    assert [e["seq"] for e in log.read_events(max_bytes=10**9)] == list(range(100))  # events still land
    assert "rotation failed" in caplog.text


def test_rotate_file_leaves_live_data_alone_when_compression_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "interactions.jsonl"
    path.write_text('{"t": 1, "ev": "note"}\n', encoding="utf-8")

    def boom(*a, **kw):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as m:
        m.setattr(interaction_log.gzip, "open", boom)
        with pytest.raises(OSError):
            rotate_file(path, 5)
    assert path.read_text(encoding="utf-8") == '{"t": 1, "ev": "note"}\n'
    assert sorted(p.name for p in tmp_path.iterdir()) == ["interactions.jsonl"]  # no half-written archive left behind


# ------------------------------------------------------------------ retention


def test_prune_old_removes_aged_generations_but_never_the_live_log(tmp_path: Path) -> None:
    log = InteractionLog(tmp_path / "interactions.jsonl")
    log.write({"ev": "note", "seq": 1})
    for n in (1, 2, 3):
        with gzip.open(tmp_path / f"interactions.jsonl.{n}.gz", "wb") as fh:
            fh.write(b"{}\n")
    legacy = tmp_path / "interactions.1.jsonl"
    legacy.write_text("{}\n", encoding="utf-8")
    other = tmp_path / "timers.db"
    other.write_text("keep me", encoding="utf-8")
    for old in (tmp_path / "interactions.jsonl.2.gz", tmp_path / "interactions.jsonl.3.gz", legacy, log.path, other):
        _age(old, 90)
    removed = {p.name for p in log.prune_old(30)}
    assert removed == {"interactions.jsonl.2.gz", "interactions.jsonl.3.gz", "interactions.1.jsonl"}
    assert log.path.exists() and other.exists() and (tmp_path / "interactions.jsonl.1.gz").exists()


def test_prune_old_extra_dirs_for_clips(tmp_path: Path) -> None:
    clips = tmp_path / "clips"
    clips.mkdir()
    old, fresh, keepme = clips / "old.wav", clips / "fresh.wav", clips / "old.txt"
    for f in (old, fresh, keepme):
        f.write_bytes(b"RIFF")
    _age(old, 40)
    _age(keepme, 40)
    (clips / "sub").mkdir()
    log = InteractionLog(tmp_path / "interactions.jsonl")
    removed = log.prune_old(30, extra_dirs=[clips, tmp_path / "does-not-exist"], patterns=["*.wav", "sub"])
    assert removed == [old]
    assert fresh.exists() and keepme.exists() and (clips / "sub").exists()


def test_prune_never_deletes_the_live_log_even_if_it_sits_in_an_extra_dir(tmp_path: Path) -> None:
    log = InteractionLog(tmp_path / "interactions.jsonl")
    log.write({"ev": "note", "seq": 1})
    _age(log.path, 365)
    assert log.prune_old(1, extra_dirs=[tmp_path]) == []
    assert log.path.exists()


@pytest.mark.parametrize("bad", [0, -5, math.nan, math.inf * -1, "soon", None])
def test_prune_with_a_nonsense_age_deletes_nothing(tmp_path: Path, bad) -> None:
    f = tmp_path / "interactions.jsonl.1.gz"
    f.write_bytes(b"x")
    _age(f, 1000)
    log = InteractionLog(tmp_path / "interactions.jsonl")
    assert log.prune_old(bad, extra_dirs=[tmp_path]) == []
    assert prune_dir(tmp_path, bad) == []
    assert f.exists()


def test_prune_handles_odd_names_and_missing_dirs(tmp_path: Path) -> None:
    odd = tmp_path / "logs [v2]"
    odd.mkdir()
    log = InteractionLog(odd / "interactions.jsonl")
    log.write({"ev": "note", "seq": 1})
    gz = odd / "interactions.jsonl.1.gz"
    gz.write_bytes(b"x")
    _age(gz, 60)
    assert [p.name for p in log.prune_old(30)] == ["interactions.jsonl.1.gz"]
    assert InteractionLog(None).prune_old(30) == []
    assert prune_dir(tmp_path / "nope", 30) == []


def test_module_level_prune_old_uses_the_runtime_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gz = tmp_path / "interactions.jsonl.1.gz"
    gz.write_bytes(b"x")
    _age(gz, 60)
    monkeypatch.setattr(interaction_log.LOG, "path", tmp_path / "interactions.jsonl")
    assert [p.name for p in interaction_log.prune_old(30)] == ["interactions.jsonl.1.gz"]

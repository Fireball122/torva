"""Encrypted backups: contents, encryption round trip, refusal without a key, pruning and upload."""
from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
import sys
import tarfile
from pathlib import Path

import pytest

from server import backup

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl not installed")


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "root"
    data = root / "data"
    (data / "tts_cache").mkdir(parents=True)
    (data / "personas").mkdir()
    (data / "wakeword" / "models").mkdir(parents=True)
    (data / "wakeword" / "feedback").mkdir()
    (data / "models").mkdir()
    (root / "server").mkdir()
    db = sqlite3.connect(data / "memory.db")
    db.execute("CREATE TABLE memory (k TEXT, v TEXT)")
    db.execute("INSERT INTO memory VALUES ('colour', 'green')")
    db.commit()
    db.close()
    (data / "persona.json").write_text('{"default": "wild"}', encoding="utf-8")
    (data / "personas" / "wild.yaml").write_text("speed: 1.1\n", encoding="utf-8")
    (data / "wakeword" / "active.json").write_text("{}", encoding="utf-8")
    (data / "wakeword" / "models" / "torva.onnx").write_bytes(b"model")
    (data / "wakeword" / "models" / "other.onnx").write_bytes(b"other")
    (data / "wakeword" / "feedback" / "clip.wav").write_bytes(b"audio")
    (data / "tts_cache" / "a.wav").write_bytes(b"cache")
    (data / "models" / "big.bin").write_bytes(b"big")
    (data / "interactions.jsonl").write_text("{}\n", encoding="utf-8")
    (root / "server" / "config.yaml").write_text("backup: {}\n", encoding="utf-8")
    (root / ".env").write_text("SECRET=1\n", encoding="utf-8")
    monkeypatch.setenv(backup.KEY_ENV, "test-passphrase")
    monkeypatch.setenv(backup.KEY_FILE_ENV, str(tmp_path / "no-such-key"))
    cfg = {"_data_dir_abs": str(data), "backup": {"dir": str(tmp_path / "out"), "keep": 14}}
    return root, cfg, tmp_path


def test_archive_contains_state_and_excludes_bulk(world) -> None:
    root, cfg, tmp = world
    archive = backup.build_archive(cfg, tmp / "plain", root)
    with tarfile.open(archive) as tar:
        names = set(tar.getnames())
    assert {
        "data/memory.db", "data/persona.json", "data/personas", "data/personas/wild.yaml", "data/wakeword/active.json",
        "data/wakeword/models/torva.onnx", "server/config.yaml", ".env",
    } <= names
    assert not any(n.startswith(("data/tts_cache", "data/models", "data/wakeword/feedback")) for n in names)
    assert "data/interactions.jsonl" not in names and "data/wakeword/models/other.onnx" not in names


def test_encrypt_restore_round_trip_keeps_database_bytes_meaningful(world) -> None:
    root, cfg, tmp = world
    enc = backup.encrypt(backup.build_archive(cfg, tmp / "out", root))
    assert enc.name.endswith(".tar.gz.enc") and not list((tmp / "out").glob("*.tar.gz"))  # plaintext removed
    assert b"SECRET" not in enc.read_bytes()
    dest = tmp / "restored"
    names = backup.restore(enc, dest)
    assert ".env" in names
    assert (dest / ".env").read_text(encoding="utf-8") == "SECRET=1\n"
    assert (dest / "data" / "persona.json").read_bytes() == (root / "data" / "persona.json").read_bytes()
    restored = sqlite3.connect(dest / "data" / "memory.db")
    assert restored.execute("SELECT v FROM memory WHERE k='colour'").fetchone() == ("green",)
    restored.close()


def test_wrong_key_cannot_decrypt(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, cfg, tmp = world
    enc = backup.encrypt(backup.build_archive(cfg, tmp / "out", root))
    monkeypatch.setenv(backup.KEY_ENV, "another-passphrase")
    with pytest.raises(backup.BackupRefused):
        backup.restore(enc, tmp / "restored")


def test_refuses_without_a_key_and_writes_nothing(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, cfg, tmp = world
    monkeypatch.delenv(backup.KEY_ENV)
    with pytest.raises(backup.BackupRefused, match="no backup key"):
        backup.run_backup(cfg, root)
    assert not (tmp / "out").exists() or not list((tmp / "out").iterdir())
    assert backup.STATUS["ok"] is False


def test_key_file_is_used_and_init_key_never_overwrites(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, cfg, tmp = world
    monkeypatch.delenv(backup.KEY_ENV)
    keyfile = tmp / "keys" / "backup.key"
    monkeypatch.setenv(backup.KEY_FILE_ENV, str(keyfile))
    assert backup.init_key() == keyfile
    before = keyfile.read_text(encoding="utf-8")
    assert backup.init_key() == keyfile and keyfile.read_text(encoding="utf-8") == before
    if sys.platform != "win32":
        assert oct(keyfile.stat().st_mode & 0o777) == "0o600"
    enc = backup.run_backup(cfg, root)
    assert enc.exists() and backup.STATUS["ok"] is True


def test_prune_keeps_the_newest(tmp_path: Path) -> None:
    for i in range(20):
        f = tmp_path / f"{backup.PREFIX}202601{i + 1:02d}-0330.tar.gz.enc"
        f.write_bytes(b"x")
        os.utime(f, (1000 + i, 1000 + i))
    removed = backup.prune(tmp_path, keep=14)
    assert len(removed) == 6
    left = sorted(p.name for p in tmp_path.glob("*.enc"))
    assert len(left) == 14 and left[0].endswith("20260107-0330.tar.gz.enc")


def test_upload_substitutes_file_and_failure_does_not_raise(tmp_path: Path) -> None:
    target = tmp_path / "enc.bin"
    target.write_bytes(b"payload")
    copy = tmp_path / "copy.bin"
    ok = asyncio.run(backup.upload(target, [sys.executable, "-c", "import shutil,sys; shutil.copy(sys.argv[1], sys.argv[2])", "{file}", str(copy)]))
    assert ok and copy.read_bytes() == b"payload"
    assert asyncio.run(backup.upload(target, [sys.executable, "-c", "import sys; sys.exit(3)"])) is False
    assert asyncio.run(backup.upload(target, ["/definitely/not/a/command", "{file}"])) is False
    assert asyncio.run(backup.upload(target, [])) is False


def test_backup_route_is_409_without_a_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    import server.main as main_mod

    monkeypatch.delenv(backup.KEY_ENV, raising=False)
    monkeypatch.setenv(backup.KEY_FILE_ENV, str(tmp_path / "missing.key"))
    with TestClient(main_mod.create_app(preload_stt=False)) as client:
        res = client.post("/api/backup/run")
        assert res.status_code == 409 and "no backup key" in res.json()["detail"]
        health = client.get("/health").json()
        assert health["backup"]["ok"] is False

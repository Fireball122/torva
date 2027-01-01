"""Encrypted backups of Torva's own state (databases, settings, personas, wake model, secrets).

An archive always contains `.env`, so it is only ever written encrypted: no key, no backup. Encryption is
`openssl enc -aes-256-cbc -pbkdf2`; the passphrase comes from env TORVA_BACKUP_KEY or ~/.config/torva/backup.key.

    python -m server.backup init-key             create the key file (prints only its path)
    python -m server.backup run                  back up now
    python -m server.backup restore FILE DEST    decrypt and extract into DEST (never touches live data)
"""
from __future__ import annotations

import asyncio
import logging
import os
import secrets
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from server.config import PROJECT_ROOT, config_data_dir, load_runtime_config

logger = logging.getLogger("torva.backup")

KEY_ENV = "TORVA_BACKUP_KEY"
KEY_FILE_ENV = "TORVA_BACKUP_KEY_FILE"
DEFAULT_KEY_FILE = Path.home() / ".config" / "torva" / "backup.key"
PBKDF2_ITERATIONS = "200000"
PREFIX = "torva-backup-"

# What the last run did, for /health.
STATUS: dict[str, Any] = {"last": None, "ok": None, "error": ""}


class BackupRefused(RuntimeError):
    """The backup was not made, for a reason worth telling the user."""


def key_file() -> Path:
    return Path(os.environ.get(KEY_FILE_ENV) or DEFAULT_KEY_FILE)


def _pass_args() -> list[str]:
    if os.environ.get(KEY_ENV):
        return ["-pass", f"env:{KEY_ENV}"]
    path = key_file()
    if path.is_file():
        return ["-pass", f"file:{path}"]
    raise BackupRefused(
        f"no backup key: set {KEY_ENV} or run 'python -m server.backup init-key' (an unencrypted backup is never written)"
    )


def init_key() -> Path:
    """Create the key file if it does not exist yet. Never prints or returns the key itself."""
    path = key_file()
    if path.exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(secrets.token_urlsafe(32) + "\n")
    return path


def _openssl(decrypt: bool, src: Path, dst: Path) -> None:
    cmd = ["openssl", "enc", "-d" if decrypt else "-e", "-aes-256-cbc", "-pbkdf2", "-iter", PBKDF2_ITERATIONS]
    if not decrypt:
        cmd.append("-salt")
    cmd += _pass_args() + ["-in", str(src), "-out", str(dst)]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)  # noqa: S603 (fixed argv, no shell)
    if proc.returncode != 0:
        dst.unlink(missing_ok=True)
        raise BackupRefused(f"openssl failed: {proc.stderr.strip()[:200] or proc.returncode}")


def build_archive(cfg: dict[str, Any], dest_dir: Path, project_root: Path = PROJECT_ROOT) -> Path:
    """Plain tar.gz of the state worth keeping. Databases are copied with SQLite's online backup, so a write in
    progress cannot tear them. The caller must encrypt it (see run_backup) and delete this file."""
    data = config_data_dir(cfg)
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    archive = dest_dir / f"{PREFIX}{stamp}.tar.gz"
    with tempfile.TemporaryDirectory(prefix="torva-backup-") as tmp, tarfile.open(archive, "w:gz") as tar:
        for db in sorted(data.glob("*.db")):
            copy = Path(tmp) / db.name
            src = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                dst = sqlite3.connect(copy)
                try:
                    src.backup(dst)
                finally:
                    dst.close()
            finally:
                src.close()
            tar.add(copy, arcname=f"data/{db.name}")
        for path in sorted(data.glob("*.json")):
            tar.add(path, arcname=f"data/{path.name}")
        if (data / "personas").is_dir():
            tar.add(data / "personas", arcname="data/personas")
        for rel in ("wakeword/active.json", "wakeword/models/torva.onnx"):
            if (data / rel).is_file():
                tar.add(data / rel, arcname=f"data/{rel}")
        for rel in ("server/config.yaml", ".env"):
            if (project_root / rel).is_file():
                tar.add(project_root / rel, arcname=rel)
    return archive


def encrypt(path: Path) -> Path:
    """Encrypt `path` to `path`.enc and delete the plaintext, even when encryption fails."""
    out = path.with_name(path.name + ".enc")
    try:
        _openssl(False, path, out)
    finally:
        path.unlink(missing_ok=True)
    return out


def prune(dest_dir: Path, keep: int = 14) -> list[Path]:
    """Delete all but the newest `keep` encrypted backups; returns what was removed."""
    files = sorted(dest_dir.glob(f"{PREFIX}*.tar.gz.enc"), key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    removed = files[max(0, keep):]
    for f in removed:
        f.unlink(missing_ok=True)
    return removed


async def upload(path: Path, cmd_template: list[str]) -> bool:
    """Run the configured copy command (argv list, `{file}` substituted, no shell). Failure is logged, never raised."""
    if not cmd_template:
        return False
    argv = [str(part).replace("{file}", str(path)) for part in cmd_template]
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
        )
        _out, err = await asyncio.wait_for(proc.communicate(), timeout=900)
        if proc.returncode != 0:
            logger.warning("backup upload failed (%s): %s", proc.returncode, (err or b"").decode(errors="replace")[:200])
            return False
        return True
    except Exception as exc:
        logger.warning("backup upload failed: %r", exc)
        return False


def backup_dir(cfg: dict[str, Any]) -> Path:
    raw = Path(str((cfg.get("backup") or {}).get("dir") or "data/backups"))
    return raw if raw.is_absolute() else PROJECT_ROOT / raw


def run_backup(cfg: dict[str, Any], project_root: Path = PROJECT_ROOT) -> Path:
    """Archive, encrypt, prune. Raises BackupRefused (and records STATUS) when it cannot be done safely."""
    settings = cfg.get("backup") or {}
    try:
        _pass_args()  # refuse before any plaintext exists
        dest = backup_dir(cfg)
        enc = encrypt(build_archive(cfg, dest, project_root))
        prune(dest, int(settings.get("keep", 14)))
    except Exception as exc:
        STATUS.update(last=datetime.now().isoformat(timespec="seconds"), ok=False, error=str(exc))
        logger.warning("backup failed: %s", exc)
        raise
    STATUS.update(last=datetime.now().isoformat(timespec="seconds"), ok=True, error="")
    return enc


def restore(enc_file: Path, dest_dir: Path) -> list[str]:
    """Decrypt and extract into `dest_dir`; returns the member names. Live data is never touched."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="torva-restore-") as tmp:
        plain = Path(tmp) / "backup.tar.gz"
        _openssl(True, enc_file, plain)
        with tarfile.open(plain, "r:gz") as tar:
            names = tar.getnames()
            try:
                tar.extractall(dest_dir, filter="data")
            except TypeError:  # Python without extraction filters
                tar.extractall(dest_dir)
    return names


async def daily_loop(cfg: dict[str, Any]) -> None:
    """Run the backup every day at backup.time (local time), then copy it with backup.upload_command."""
    settings = cfg.get("backup") or {}
    hour, minute = (int(x) for x in str(settings.get("time") or "03:30").split(":"))
    while True:
        now = datetime.now()
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep(max(1.0, (target - datetime.now()).total_seconds()))
        try:
            enc = await asyncio.to_thread(run_backup, cfg)
            await upload(enc, list(settings.get("upload_command") or []))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("scheduled backup failed")


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in {"run", "restore", "init-key"}:
        print(__doc__)
        return 2
    cmd = argv[0]
    if cmd == "init-key":
        print(init_key())
        return 0
    cfg = load_runtime_config()
    if cmd == "run":
        try:
            enc = run_backup(cfg)
        except BackupRefused as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
        print(f"{enc} ({enc.stat().st_size} bytes)")
        settings = cfg.get("backup") or {}
        if settings.get("upload_command"):
            ok = asyncio.run(upload(enc, list(settings["upload_command"])))
            print("uploaded" if ok else "upload failed (backup kept locally)")
        return 0
    if len(argv) != 3:
        print("usage: python -m server.backup restore FILE.enc DEST_DIR", file=sys.stderr)
        return 2
    try:
        for name in restore(Path(argv[1]), Path(argv[2])):
            print(name)
    except BackupRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

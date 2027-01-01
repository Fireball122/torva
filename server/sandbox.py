"""Locked-down child-process runner for generated code, plus confirmed promotion into the live tree.

run_sandboxed() starts a fresh `python -I` (no shell) in a throwaway temp dir with a scrubbed environment,
resource limits, a wall-clock kill of the whole process group, capped output and no network. It only runs on
Linux; anywhere else it refuses with a clear error and never runs the code unsandboxed.

No network: `unshare -rn` (new user + net namespace) when the host allows it, otherwise an audit hook in the
child that makes socket creation fail. The same audit hook also denies writes outside the temp dir, spawning
processes and ctypes, as defence in depth next to the rlimits (a fork bomb dies on the hook and on RLIMIT_NPROC).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

DEFAULT_TIMEOUT = 10.0
DEFAULT_CPU_SECONDS = 10
DEFAULT_MEMORY_BYTES = 512 * 1024 * 1024
DEFAULT_FILE_BYTES = 1024 * 1024
DEFAULT_OPEN_FILES = 32
DEFAULT_PROCESSES = 16
DEFAULT_OUTPUT_BYTES = 64 * 1024

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,40}$")

# Runs inside the child before the candidate. argv[1] is a JSON config; argv[2] is the script path.
_LAUNCHER = r'''
import json, os, resource, runpy, sys
cfg = json.loads(sys.argv[1])
script = sys.argv[2]
root = os.path.realpath(os.getcwd())
sys.dont_write_bytecode = True
for name, value in cfg["limits"].items():
    res = getattr(resource, name)
    resource.setrlimit(res, (value, value))
block_net = cfg["block_net"]
_WRITE = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
_PATH_EVENTS = {"os.remove", "os.rmdir", "os.mkdir", "os.truncate", "os.chmod", "os.chown", "os.rename",
                "os.symlink", "os.link", "shutil.copyfile", "shutil.move", "shutil.rmtree"}
_DENIED = {"os.fork", "os.forkpty", "os.system", "os.exec", "os.posix_spawn", "os.spawn",
           "subprocess.Popen", "ctypes.dlopen", "ctypes.dlsym"}

def _inside(path):
    if isinstance(path, int):
        return True
    try:
        real = os.path.realpath(os.fsdecode(path))
    except (TypeError, ValueError):
        return False
    return real == root or real.startswith(root + os.sep)

def _hook(event, args):
    if event in _DENIED:
        raise PermissionError("sandbox: " + event + " is not allowed")
    if block_net and (event.startswith("socket.") and event not in ("socket.gethostname",)):
        raise OSError("sandbox: network is disabled")
    if event == "open":
        flags = args[2] if len(args) > 2 and isinstance(args[2], int) else 0
        mode = args[1] if len(args) > 1 and isinstance(args[1], str) else "r"
        writing = bool(flags & _WRITE) or any(c in mode for c in "wax+")
        if writing and not _inside(args[0]):
            raise PermissionError("sandbox: writes outside the work dir are not allowed")
    elif event in _PATH_EVENTS:
        for a in args:
            if isinstance(a, (str, bytes, os.PathLike)) and not _inside(a):
                raise PermissionError("sandbox: writes outside the work dir are not allowed")

sys.addaudithook(_hook)
sys.argv = [script]
runpy.run_path(script, run_name="__main__")
'''


@dataclass
class SandboxResult:
    ok: bool
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    truncated: bool = False
    error: str = ""
    network: str = "none"  # "unshare" | "hook" | "unavailable"
    elapsed: float = 0.0
    details: dict[str, Any] = field(default_factory=dict)


def sandbox_supported() -> bool:
    return sys.platform.startswith("linux")


@lru_cache(maxsize=1)
def unshare_available() -> bool:
    """True when `unshare -rn` can create an unprivileged user+net namespace on this host."""
    exe = shutil.which("unshare")
    if not exe or not sandbox_supported():
        return False
    try:
        proc = subprocess.run([exe, "-rn", "true"], capture_output=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _scrubbed_env(workdir: str) -> dict[str, str]:
    return {
        "PATH": "/usr/bin:/bin",
        "HOME": workdir,
        "TMPDIR": workdir,
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def _pump(stream: Any, sink: bytearray, cap: int, over: threading.Event) -> None:
    while True:
        chunk = stream.read(4096)
        if not chunk:
            return
        room = cap - len(sink)
        if room > 0:
            sink.extend(chunk[:room])
        if len(chunk) > room:
            over.set()


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def run_sandboxed(
    code: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    cpu_seconds: int = DEFAULT_CPU_SECONDS,
    memory_bytes: int = DEFAULT_MEMORY_BYTES,
    file_bytes: int = DEFAULT_FILE_BYTES,
    open_files: int = DEFAULT_OPEN_FILES,
    processes: int = DEFAULT_PROCESSES,
    max_output: int = DEFAULT_OUTPUT_BYTES,
    use_unshare: bool | None = None,
) -> SandboxResult:
    """Run `code` as a script in an isolated child. Never raises for bad code; never runs unsandboxed."""
    if not sandbox_supported():
        return SandboxResult(
            ok=False, network="unavailable",
            error=f"The sandbox only runs on Linux (this is {sys.platform}); refusing to run generated code.",
        )
    unshare = unshare_available() if use_unshare is None else bool(use_unshare)
    if unshare and not unshare_available():
        return SandboxResult(ok=False, network="unavailable", error="unshare -rn is not available on this host.")

    workdir = tempfile.mkdtemp(prefix="torva-sandbox-")
    started = time.monotonic()
    try:
        script = Path(workdir) / "candidate.py"
        script.write_text(code, encoding="utf-8")
        cfg = {
            "block_net": not unshare,
            "limits": {
                "RLIMIT_CPU": int(cpu_seconds),
                "RLIMIT_AS": int(memory_bytes),
                "RLIMIT_FSIZE": int(file_bytes),
                "RLIMIT_NOFILE": int(open_files),
                "RLIMIT_NPROC": int(processes),
                "RLIMIT_CORE": 0,
            },
        }
        cmd = [sys.executable, "-I", "-c", _LAUNCHER, json.dumps(cfg), str(script)]
        if unshare:
            cmd = [shutil.which("unshare") or "unshare", "-rn", *cmd]
        try:
            proc = subprocess.Popen(  # noqa: S603 - argv list, no shell
                cmd, cwd=workdir, env=_scrubbed_env(workdir), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False, start_new_session=True,
            )
        except OSError as exc:
            return SandboxResult(ok=False, error=f"could not start the sandbox: {exc}")
        out: bytearray = bytearray()
        err: bytearray = bytearray()
        over = threading.Event()
        threads = [
            threading.Thread(target=_pump, args=(proc.stdout, out, max_output, over), daemon=True),
            threading.Thread(target=_pump, args=(proc.stderr, err, max_output, over), daemon=True),
        ]
        for t in threads:
            t.start()
        timed_out = False
        deadline = started + timeout
        while proc.poll() is None:
            if over.is_set():
                break
            if time.monotonic() >= deadline:
                timed_out = True
                break
            time.sleep(0.02)
        truncated = over.is_set()
        # Always sweep the group: a child may have exited leaving stragglers behind.
        _kill_group(proc)
        proc.wait()
        for t in threads:
            t.join(timeout=2)
        code_rc = proc.returncode
        ok = code_rc == 0 and not timed_out and not truncated
        error = ""
        if timed_out:
            error = f"timed out after {timeout:g} seconds and was killed"
        elif truncated:
            error = f"output exceeded {max_output} bytes and the run was killed"
        elif code_rc != 0:
            error = f"exited with status {code_rc}"
        return SandboxResult(
            ok=ok, returncode=code_rc, stdout=out.decode("utf-8", "replace"), stderr=err.decode("utf-8", "replace"),
            timed_out=timed_out, truncated=truncated, error=error,
            network="unshare" if unshare else "hook", elapsed=time.monotonic() - started,
        )
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def promote(
    source: Path,
    name: str,
    *,
    live_dir: Path,
    confirm: bool = False,
    backup_dir: Path | None = None,
) -> dict[str, Any]:
    """Copy a reviewed candidate into live_dir/<name>.py. Refuses unless confirm is exactly True.

    Any file it overwrites is first copied to backup_dir with a timestamp. The result records the confirmation.
    """
    if confirm is not True:
        return {"ok": False, "refused": True, "promoted": False, "reason": "promotion needs an explicit confirmation"}
    if not _NAME_RE.fullmatch(name or ""):
        return {"ok": False, "refused": True, "promoted": False, "reason": f"bad tool name: {name!r}"}
    source = Path(source)
    if not source.is_file():
        return {"ok": False, "refused": True, "promoted": False, "reason": "candidate file not found"}
    live_dir = Path(live_dir)
    dest = live_dir / f"{name}.py"
    if dest.resolve().parent != live_dir.resolve():
        return {"ok": False, "refused": True, "promoted": False, "reason": "destination escapes the live tree"}
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup: Path | None = None
    live_dir.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        bdir = Path(backup_dir) if backup_dir else live_dir / ".promote_backups"
        bdir.mkdir(parents=True, exist_ok=True)
        backup = bdir / f"{name}.py.{stamp}.bak"
        shutil.copy2(dest, backup)
    shutil.copyfile(source, dest)
    return {
        "ok": True, "promoted": True, "confirmed": True, "confirmed_at": datetime.now().isoformat(timespec="seconds"),
        "name": name, "destination": str(dest), "backup": str(backup) if backup else None,
    }

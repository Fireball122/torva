from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

from server import sandbox

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="sandbox runs on Linux only")

MODES = [pytest.param(False, id="hook"), pytest.param(True, id="unshare")]


def _run(code: str, mode: bool, **kw):
    if mode and not (sys.platform.startswith("linux") and sandbox.unshare_available()):
        pytest.skip("unshare -rn not usable on this host")
    return sandbox.run_sandboxed(code, use_unshare=mode, **kw)


def test_refuses_off_linux(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    res = sandbox.run_sandboxed("print(1)")
    assert not res.ok and "Linux" in res.error and res.returncode is None and res.stdout == ""


@linux_only
@pytest.mark.parametrize("mode", MODES)
def test_hello(mode):
    res = _run("print('hi')", mode)
    assert res.ok and res.stdout.strip() == "hi"


@linux_only
def test_infinite_loop_killed_within_timeout():
    start = time.monotonic()
    res = sandbox.run_sandboxed("while True:\n    pass\n", timeout=1.0, use_unshare=False)
    assert res.timed_out and not res.ok
    assert time.monotonic() - start < 5


@linux_only
def test_memory_bomb_fails_cleanly():
    res = sandbox.run_sandboxed("x = bytearray(2 * 1024**3)\nprint('alive')\n", memory_bytes=256 * 1024**2, use_unshare=False)
    assert not res.ok and "alive" not in res.stdout and "MemoryError" in res.stderr


@linux_only
@pytest.mark.parametrize("mode", MODES)
def test_socket_fails(mode):
    code = (
        "import socket\n"
        "try:\n"
        "    s = socket.create_connection(('1.1.1.1', 80), timeout=2)\n"
        "    print('CONNECTED')\n"
        "except OSError as e:\n"
        "    print('blocked')\n"
    )
    res = _run(code, mode)
    assert "CONNECTED" not in res.stdout and "blocked" in res.stdout


@linux_only
def test_environment_has_no_secrets(monkeypatch):
    monkeypatch.setenv("TORVA_SECRET_TOKEN", "hunter2")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    res = sandbox.run_sandboxed("import os\nprint(sorted(os.environ))\n", use_unshare=False)
    assert res.ok and "TORVA" not in res.stdout and "API_KEY" not in res.stdout and "hunter2" not in res.stdout


@linux_only
def test_write_outside_workdir_denied(tmp_path):
    target = tmp_path / "escape.txt"
    code = (
        f"try:\n    open({str(target)!r}, 'w').write('x')\n    print('WROTE')\n"
        "except OSError:\n    print('denied')\n"
        "open('inside.txt', 'w').write('ok')\nprint('inside ok')\n"
    )
    res = sandbox.run_sandboxed(code, use_unshare=False)
    assert "denied" in res.stdout and "inside ok" in res.stdout
    assert not target.exists()


@linux_only
def test_workdir_deleted_afterwards():
    res = sandbox.run_sandboxed("import os\nprint(os.getcwd())\n", use_unshare=False)
    assert res.ok and not Path(res.stdout.strip()).exists()


@linux_only
def test_fork_bomb_contained():
    code = "import os\nwhile True:\n    os.fork()\n"
    start = time.monotonic()
    res = sandbox.run_sandboxed(code, timeout=3.0, use_unshare=False)
    assert not res.ok
    assert time.monotonic() - start < 8


@linux_only
def test_output_cap_holds():
    res = sandbox.run_sandboxed("while True:\n    print('x' * 1000)\n", max_output=2048, timeout=5, use_unshare=False)
    assert res.truncated and not res.ok
    assert len(res.stdout) <= 2048 and not res.timed_out


def test_promote_refused_without_confirmation(tmp_path):
    src = tmp_path / "cand.py"
    src.write_text("X = 1\n")
    live = tmp_path / "live"
    for confirm in (False, None, "yes", 1):
        res = sandbox.promote(src, "demo_tool", live_dir=live, confirm=confirm)  # type: ignore[arg-type]
        assert res["ok"] is False and res["refused"] is True
    assert not (live / "demo_tool.py").exists()


def test_promote_confirmed_backs_up_overwritten(tmp_path):
    src = tmp_path / "cand.py"
    src.write_text("X = 2\n")
    live = tmp_path / "live"
    live.mkdir()
    (live / "demo_tool.py").write_text("X = 1\n")
    res = sandbox.promote(src, "demo_tool", live_dir=live, confirm=True)
    assert res["ok"] and res["confirmed"] is True and res["confirmed_at"]
    assert (live / "demo_tool.py").read_text() == "X = 2\n"
    assert Path(res["backup"]).read_text() == "X = 1\n"


def test_promote_rejects_bad_name(tmp_path):
    src = tmp_path / "cand.py"
    src.write_text("X = 1\n")
    res = sandbox.promote(src, "../evil", live_dir=tmp_path / "live", confirm=True)
    assert res["ok"] is False and not os.path.exists(tmp_path / "evil.py")

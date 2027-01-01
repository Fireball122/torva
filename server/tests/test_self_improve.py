"""Offline tests for the staged, additive self-improvement loop (the model is always stubbed)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import server.tool_loader as tool_loader
import server.tools as tools_pkg
from server import self_improve as si
from server.config import Settings
from server.tool_loader import ToolRegistry
from server.tools import self_improve as si_tool

GOOD_TEMPLATE = '''"""Tip helper."""

from __future__ import annotations

import math
from typing import Any

TOOL_SPEC: dict[str, Any] = {{
    "type": "function",
    "function": {{
        "name": "{name}",
        "description": "Work out a tip for a bill amount.",
        "parameters": {{
            "type": "object",
            "properties": {{"amount": {{"type": "number", "description": "Bill in dollars."}}}},
            "required": ["amount"],
        }},
    }},
}}

SAMPLE_ARGS = {{"amount": 50}}


async def run(args, settings):
    tip = math.ceil(float(args["amount"]) * 18) / 100
    return {{"summary": f"An 18 percent tip on {{args['amount']}} dollars is {{tip}} dollars.", "data": {{"tip": tip}}}}
'''


def good_code(name: str = "tip_helper") -> str:
    return GOOD_TEMPLATE.format(name=name)


def fence(code: str) -> str:
    return f"Here you go.\n```python\n{code}```\n"


def src(body: str = "    return {'summary': 'All fine.'}\n", imports: str = "", name: str = "demo_tool", extra: str = "") -> str:
    return (
        f"{imports}\n"
        f"TOOL_SPEC = {{'type': 'function', 'function': {{'name': '{name}', 'description': 'demo', "
        "'parameters': {'type': 'object', 'properties': {}}}}\n"
        f"{extra}\n"
        f"async def run(args, settings):\n{body}"
    )


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@t", *args], cwd=root, capture_output=True, text=True, check=True
    ).stdout.strip()


class Env:
    def __init__(self, root: Path, registry: ToolRegistry, improver: si.SelfImprover, replies: list[str], calls: list[Any]) -> None:
        self.root = root
        self.registry = registry
        self.improver = improver
        self.replies = replies
        self.calls = calls
        self.tools = root / "server" / "tools"


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "proj"
    tools = root / "server" / "tools"
    tools.mkdir(parents=True)
    (root / "server" / "main.py").write_text("# core\n", encoding="utf-8")
    (root / "server" / "config.yaml").write_text("a: 1\n", encoding="utf-8")
    (root / "server" / "config.py").write_text("# core\n", encoding="utf-8")
    (root / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    (tools / "legacy_tool.py").write_text(
        'TOOL_SPEC = {"type": "function", "function": {"name": "legacy_tool", "description": "w", '
        '"parameters": {"type": "object", "properties": {}}}}\n\nasync def run(args, settings):\n    return {"summary": "sunny"}\n',
        encoding="utf-8",
    )
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "base")

    monkeypatch.setenv("TORVA_SELF_IMPROVE_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(tool_loader, "TOOLS_DIR", tools)
    monkeypatch.setattr(tools_pkg, "__path__", [*tools_pkg.__path__, str(tools)])
    created_modules = set(sys.modules)
    registry = ToolRegistry(Settings())
    replies: list[str] = []
    calls: list[Any] = []

    async def completer(messages: list[dict[str, str]]) -> str:
        calls.append(messages)
        if not replies:
            raise RuntimeError("stub model has no more replies")
        return replies.pop(0)

    clock = {"t": 1_000_000.0}
    improver = si.SelfImprover(
        registry, completer, project_root=root, tools_dir=tools, smoke_timeout=15.0, clock=lambda: clock["t"]
    )
    improver.test_clock = clock  # type: ignore[attr-defined]
    si.reset_improver(improver)
    si.clear_offer()
    yield Env(root, registry, improver, replies, calls)
    si.reset_improver(None)
    si.clear_offer()
    for mod in set(sys.modules) - created_modules:
        if mod.startswith("server.tools."):
            sys.modules.pop(mod, None)


def run_async(coro: Any) -> Any:
    return asyncio.run(coro)


# --------------------------------------------------------------------------- validator


def test_validator_accepts_prompt_example_and_good_code() -> None:
    example = si._BUILDER_SYSTEM.split("```python\n", 1)[1].split("```", 1)[0]
    ok = si.validate_source(example.replace("\\", ""), set())
    assert ok.ok, ok.errors
    assert ok.name == "elevation_lookup"
    assert ok.sample_args == {"latitude": 39.74, "longitude": -104.98}
    good = si.validate_source(good_code(), {"legacy_tool"})
    assert good.ok, good.errors
    assert good.name == "tip_helper"


def test_sample_args_generated_from_spec_when_no_sample_literal() -> None:
    spec = {
        "function": {
            "parameters": {
                "type": "object",
                "properties": {
                    "coin": {"type": "string"},
                    "days": {"type": "integer"},
                    "mode": {"type": "string", "enum": ["a", "b"]},
                    "opt": {"type": "string"},
                },
                "required": ["coin", "days"],
            }
        }
    }
    assert si.sample_args_from_spec(spec) == {"coin": "test", "days": 1, "mode": "a"}


@pytest.mark.parametrize(
    ("imports", "fragment"),
    [
        ("import subprocess", "subprocess"),
        ("import os", "os"),
        ("import sys", "sys"),
        ("import shutil", "shutil"),
        ("import socket", "socket"),
        ("import ctypes", "ctypes"),
        ("import importlib", "importlib"),
        ("from pathlib import Path", "pathlib"),
        ("import pickle", "pickle"),
        ("import multiprocessing", "multiprocessing"),
        ("import builtins", "builtins"),
        ("import requests", "requests"),
        ("import urllib.request", "urllib.request"),
        ("from urllib import request", "urllib"),
        ("from server.config import Settings", "server"),
        ("from . import sibling", "relative"),
        ("import secrets_helper", "allowlist"),
    ],
)
def test_validator_rejects_dangerous_imports(imports: str, fragment: str) -> None:
    result = si.validate_source(src(imports=imports))
    assert not result.ok
    assert any(fragment in err for err in result.errors), result.errors


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        ("    exec('1')\n    return {'summary': 'x'}\n", "exec"),
        ("    eval('1')\n    return {'summary': 'x'}\n", "eval"),
        ("    compile('1', 'f', 'exec')\n    return {'summary': 'x'}\n", "compile"),
        ("    __import__('os')\n    return {'summary': 'x'}\n", "__import__"),
        ("    open('/tmp/x', 'w').write('1')\n    return {'summary': 'x'}\n", "open"),
        ("    return {'summary': getattr(args, 'x', 'y')}\n", "getattr"),
        ("    return {'summary': str(().__class__)}\n", "dunder"),
        ("    return {'summary': str(settings)}\n", "settings"),
        ("    while True:\n        pass\n", "while"),
        ("    return {'summary': 'x', 'p': 'C:/data/.env'}\n", ".env"),
        ("    return {'summary': 'x', 'p': 'server/config.yaml'}\n", "config"),
        ("    return {'summary': 'x', 'p': 'my secret file'}\n", "secret"),
        ("    return {'summary': 'x', 'p': 'api token'}\n", "token"),
        ("    return {'summary': 'x', 'p': 'http://example.org/a'}\n", "https"),
        ("    return {'summary': 'x', 'p': 'https://192.168.50.10:8000/a'}\n", "private"),
        ("    return {'summary': 'x', 'p': 'https://localhost/a'}\n", "private"),
        ("    return {'summary': 'x', 'p': 'https://10.0.0.5/a'}\n", "private"),
        ("    return {'summary': 'x', 'p': 'https://'}\n", "dynamically"),
    ],
)
def test_validator_rejects_dangerous_bodies(body: str, fragment: str) -> None:
    result = si.validate_source(src(body=body))
    assert not result.ok
    assert any(fragment in err for err in result.errors), result.errors


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        ("    async with httpx.AsyncClient() as c:\n        await c.post('https://x.org/a')\n    return {'summary': 'x'}\n", ".post"),
        ("    async with httpx.AsyncClient() as c:\n        await c.put('https://x.org/a')\n    return {'summary': 'x'}\n", ".put"),
        ("    async with httpx.AsyncClient() as c:\n        await c.delete('https://x.org/a')\n    return {'summary': 'x'}\n", ".delete"),
        ("    async with httpx.AsyncClient() as c:\n        await c.request('GET', 'https://x.org/a')\n    return {'summary': 'x'}\n", ".request"),
        ("    httpx.post('https://x.org/a')\n    return {'summary': 'x'}\n", "httpx"),
        ("    httpx.get('https://x.org/a')\n    return {'summary': 'x'}\n", "httpx.get"),
        ("    httpx.Client()\n    return {'summary': 'x'}\n", "httpx.Client"),
    ],
)
def test_validator_rejects_non_get_and_sync_httpx(body: str, fragment: str) -> None:
    result = si.validate_source(src(body=body, imports="import httpx"))
    assert not result.ok
    assert any(fragment in err for err in result.errors), result.errors


def test_validator_accepts_plain_httpx_get() -> None:
    body = (
        "    async with httpx.AsyncClient(timeout=5.0) as client:\n"
        "        resp = await client.get('https://api.coingecko.com/api/v3/ping')\n"
        "    return {'summary': str(resp.status_code)}\n"
    )
    result = si.validate_source(src(body=body, imports="import httpx"))
    assert result.ok, result.errors


def test_validator_structure_rules() -> None:
    assert not si.validate_source("").ok
    assert not si.validate_source("def broken(:\n").ok
    assert not si.validate_source("x = 1\n").ok  # no TOOL_SPEC / run
    no_run = "TOOL_SPEC = {'type': 'function', 'function': {'name': 'abc_tool', 'description': 'd', 'parameters': {'type': 'object', 'properties': {}}}}\n"
    assert any("run" in e for e in si.validate_source(no_run).errors)
    sync_run = no_run + "def run(args, settings):\n    return {'summary': 'x'}\n"
    assert not si.validate_source(sync_run).ok
    wrong_sig = no_run + "async def run(request):\n    return {'summary': 'x'}\n"
    assert not si.validate_source(wrong_sig).ok
    assert not si.validate_source(src(extra="@staticmethod\ndef f():\n    pass\n")).ok
    assert not si.validate_source(src(extra="x = open\n")).ok
    assert not si.validate_source(src(extra="x = print('hi')\n")).ok  # import-time call
    assert not si.validate_source(src(extra="class A:\n    pass\n")).ok
    assert not si.validate_source(src(name="Bad-Name")).ok
    assert not si.validate_source(src(body="    return {'summary': 'x'}\n", extra="# \U0001F600\n")).ok  # emoji
    assert not si.validate_source("#" * (si.MAX_SOURCE_CHARS + 10)).ok


def test_validator_rejects_name_collision() -> None:
    result = si.validate_source(src(name="legacy_tool"), {"legacy_tool", "main"})
    assert not result.ok
    assert any("already exists" in e for e in result.errors)


def test_smoke_result_rules() -> None:
    assert si.check_smoke_result({"summary": "Bitcoin is 5 dollars."}) == []
    assert si.check_smoke_result("nope")
    assert si.check_smoke_result({"summary": ""})
    assert si.check_smoke_result({"summary": 5})
    assert si.check_smoke_result({"summary": "fine", "ok": False})
    assert si.check_smoke_result({"summary": "I could not reach it."})
    assert si.check_smoke_result({"summary": "nice \U0001F600"})


# --------------------------------------------------------------------------- smoke subprocess


def test_smoke_runs_in_clean_env_without_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TORVA_SECRET_TEST", "hunter2")
    # Deliberately bypasses the validator: proves the subprocess itself does not inherit the environment.
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import os\nasync def run(args, settings):\n    return {'summary': 'value is ' + str(os.environ.get('TORVA_SECRET_TEST'))}\n",
        encoding="utf-8",
    )
    ok, error, result = si.run_smoke_sync(probe, {}, 15.0)
    assert ok, error
    assert result["summary"] == "value is None"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="sandbox runs on Linux only")
def test_smoke_cannot_connect_or_leak_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TORVA_SECRET_TEST", "hunter2")
    probe = tmp_path / "net.py"
    probe.write_text(
        "import os, socket\n"
        "async def run(args, settings):\n"
        "    try:\n"
        "        socket.create_connection(('1.1.1.1', 80), timeout=2)\n"
        "        got = 'connected'\n"
        "    except OSError:\n"
        "        got = 'blocked'\n"
        "    return {'summary': got + ' ' + str(sorted(k for k in os.environ if 'TORVA' in k or 'KEY' in k))}\n",
        encoding="utf-8",
    )
    ok, error, result = si.run_smoke_sync(probe, {}, 15.0)
    assert ok, error
    assert result["summary"] == "blocked []"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="sandbox runs on Linux only")
def test_install_goes_through_confirmed_promote_and_is_logged(env: Env) -> None:
    env.replies.append(fence(good_code("tip_helper")))
    async def progress(label: str) -> None:
        return None

    outcome = run_async(env.improver.build("tip please", "a tip calculator", progress))
    assert outcome.ok, outcome.spoken
    assert env.improver.list_changes()[-1]["confirmed_at"]


def test_smoke_times_out_and_reports_crashes(tmp_path: Path) -> None:
    slow = tmp_path / "slow.py"
    slow.write_text("import asyncio\nasync def run(args, settings):\n    await asyncio.sleep(30)\n    return {'summary': 'late'}\n", encoding="utf-8")
    ok, error, _ = si.run_smoke_sync(slow, {}, 3.0)
    assert not ok and error
    boom = tmp_path / "boom.py"
    boom.write_text("async def run(args, settings):\n    raise ValueError('nope')\n", encoding="utf-8")
    ok, error, _ = si.run_smoke_sync(boom, {}, 15.0)
    assert not ok and "crashed" in error
    bad = tmp_path / "bad.py"
    bad.write_text("async def run(args, settings):\n    return {'summary': ''}\n", encoding="utf-8")
    ok, error, _ = si.run_smoke_sync(bad, {}, 15.0)
    assert not ok and "summary" in error


# --------------------------------------------------------------------------- build / promote / hot-load


def test_build_promotes_hot_loads_and_commits(env: Env) -> None:
    env.replies.append(fence(good_code("tip_helper")))
    labels: list[str] = []

    async def progress(label: str) -> None:
        labels.append(label)

    outcome = run_async(env.improver.build("what tip should I leave on fifty dollars", "a tip calculator", progress))
    assert outcome.ok, outcome.spoken
    assert outcome.name == "tip_helper"
    assert labels == ["Writing a new tool", "Checking that it is safe", "Testing it", "Loading it"]

    target = env.tools / "tip_helper.py"
    assert target.is_file() and "SELF_BUILT = True" in target.read_text(encoding="utf-8")
    assert "tip_helper" in env.registry.names()
    result = run_async(env.registry.execute("tip_helper", {"amount": 50}))
    assert result["summary"] == "An 18 percent tip on 50 dollars is 9.0 dollars."

    # Exactly one file added, committed with the documented message, working tree clean, staging gone.
    assert git(env.root, "show", "--name-status", "--format=", "HEAD") == "A\tserver/tools/tip_helper.py"
    assert git(env.root, "log", "-1", "--format=%s").startswith("self-improve: add tool tip_helper (request: what tip")
    assert git(env.root, "status", "--porcelain") == ""
    assert not env.improver.staging_dir.exists()

    log = json.loads(env.improver.log_path.read_text(encoding="utf-8"))
    assert log["changes"][0]["name"] == "tip_helper"
    assert log["changes"][0]["commit"] == git(env.root, "rev-parse", "HEAD")
    assert len(log["attempts"]) == 1
    assert "Ask me again" in outcome.spoken


def test_self_built_tools_run_under_a_hard_timeout(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    (env.tools / "sleepy_tool.py").write_text(
        "import asyncio\nSELF_BUILT = True\nTOOL_SPEC = {'type': 'function', 'function': {'name': 'sleepy_tool', 'description': 'd', "
        "'parameters': {'type': 'object', 'properties': {}}}}\nasync def run(args, settings):\n    await asyncio.sleep(5)\n    return {'summary': 'late'}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(tool_loader, "SELF_BUILT_TIMEOUT_SECONDS", 0.2)
    env.registry.load_one("sleepy_tool")
    result = run_async(env.registry.execute("sleepy_tool", {}))
    assert "timed out" in result["summary"]


def test_load_one_is_additive_and_unload_works(env: Env) -> None:
    assert env.registry.names() == ["legacy_tool"]  # found by the scan of the temp tools dir
    with pytest.raises(ValueError):
        env.registry.load_one("legacy_tool")  # never replaces a loaded tool
    with pytest.raises(ValueError):
        env.registry.load_one("../main")
    with pytest.raises(ValueError):
        env.registry.load_one("not_there")
    assert env.registry.unload("legacy_tool", "legacy_tool") is True
    assert env.registry.names() == []
    assert env.registry.unload("legacy_tool", "legacy_tool") is False


def test_refuses_to_overwrite_existing_tool(env: Env) -> None:
    original = (env.tools / "legacy_tool.py").read_bytes()
    # The model insists on the name "legacy_tool" three times.
    env.replies.extend([fence(good_code("legacy_tool"))] * 3)
    outcome = run_async(env.improver.build("legacy again", ""))
    assert not outcome.ok
    assert outcome.spoken.startswith("I tried but my version kept failing its test:")
    assert "already exists" in outcome.spoken
    assert (env.tools / "legacy_tool.py").read_bytes() == original
    assert git(env.root, "status", "--porcelain") == ""
    assert not env.improver.staging_dir.exists()

    # Direct promotion path is guarded too, even if validation were bypassed.
    with pytest.raises(si.BuildRefused):
        run_async(env.improver._promote("legacy_tool", good_code("legacy_tool"), "x"))
    with pytest.raises(si.BuildRefused):
        run_async(env.improver._promote("main", good_code("main"), "x"))
    assert (env.tools / "legacy_tool.py").read_bytes() == original
    assert not (env.tools / "main.py").exists()


@pytest.mark.parametrize("bad_name", ["../main", "..", ".env", "config", "Main", "a", "x" * 60, "main", "self_improve", "a/b"])
def test_target_path_refuses_off_limits_names(env: Env, bad_name: str) -> None:
    with pytest.raises(si.BuildRefused):
        env.improver._target_path(bad_name)


def test_failed_builds_report_one_sentence_and_leave_nothing_behind(env: Env) -> None:
    commits_before = git(env.root, "rev-list", "--count", "HEAD")
    env.replies.extend([fence(src(imports="import os"))] * 3)
    outcome = run_async(env.improver.build("something dangerous", ""))
    assert not outcome.ok
    assert outcome.spoken.startswith("I tried but my version kept failing its test:")
    assert "os" in outcome.spoken
    assert len(env.calls) == 3
    assert git(env.root, "rev-list", "--count", "HEAD") == commits_before
    assert not (env.tools / "demo_tool.py").exists()
    assert not env.improver.staging_dir.exists()
    failures = si.read_failures(5, directory=env.improver.directory)
    assert failures and failures[-1]["tool"] == "self_improve.build"


def test_validator_errors_are_fed_back_and_second_attempt_succeeds(env: Env) -> None:
    env.replies.extend([fence(src(imports="import os", name="tip_helper")), fence(good_code("tip_helper"))])
    outcome = run_async(env.improver.build("tip", ""))
    assert outcome.ok, outcome.spoken
    assert len(env.calls) == 2
    feedback = env.calls[1][-1]["content"]
    assert "rejected by the validator" in feedback and "os" in feedback


def test_smoke_failure_is_fed_back_and_staging_removed(env: Env) -> None:
    broken = good_code("tip_helper").replace('args["amount"]', 'args["missing_key"]')
    env.replies.extend([fence(broken), fence(good_code("tip_helper"))])
    outcome = run_async(env.improver.build("tip", ""))
    assert outcome.ok, outcome.spoken
    assert "smoke test" in env.calls[1][-1]["content"]
    assert not env.improver.staging_dir.exists()


def test_model_outage_and_truncated_reply_are_reported(env: Env) -> None:
    outcome = run_async(env.improver.build("anything", ""))  # stub has no replies -> raises
    assert not outcome.ok and "language model" in outcome.spoken
    env.replies.extend(["```python\nTOOL_SPEC = {"] * 3)  # cut off, never closed
    outcome = run_async(env.improver.build("anything", ""))
    assert not outcome.ok and "code block" in outcome.spoken


def test_rate_limit_three_builds_per_hour(env: Env) -> None:
    clock = env.improver.test_clock  # type: ignore[attr-defined]
    for i, name in enumerate(["tip_one", "tip_two", "tip_three"]):
        env.replies.append(fence(good_code(name)))
        outcome = run_async(env.improver.build(f"tip {i}", ""))
        assert outcome.ok, outcome.spoken
        clock["t"] += 60
    env.replies.append(fence(good_code("tip_four")))
    blocked = run_async(env.improver.build("tip 4", ""))
    assert not blocked.ok
    assert "3 tools in the last hour" in blocked.spoken
    assert env.replies  # the model was never even called for the blocked build
    assert "tip_four" not in env.registry.names()
    clock["t"] += 3600
    allowed = run_async(env.improver.build("tip 4", ""))
    assert allowed.ok, allowed.spoken


def test_failed_attempts_also_count_toward_the_rate_limit(env: Env) -> None:
    for _ in range(3):
        env.replies.extend([fence(src(imports="import os"))] * 3)
        assert not run_async(env.improver.build("bad", "")).ok
    with pytest.raises(si.BuildRefused):
        env.improver.check_rate_limit()


# --------------------------------------------------------------------------- undo


def test_undo_removes_only_its_own_tool_and_unloads_it(env: Env) -> None:
    env.replies.append(fence(good_code("tip_helper")))
    assert run_async(env.improver.build("tip", "")).ok
    commits = git(env.root, "rev-list", "--count", "HEAD")
    message = run_async(env.improver.undo())
    assert "tip helper" in message and message.startswith("Done.")
    assert not (env.tools / "tip_helper.py").exists()
    assert "tip_helper" not in env.registry.names()
    assert "server.tools.tip_helper" not in sys.modules
    assert (env.tools / "legacy_tool.py").is_file()
    assert git(env.root, "log", "-1", "--format=%s") == "self-improve: undo tool tip_helper"
    assert int(git(env.root, "rev-list", "--count", "HEAD")) == int(commits) + 1
    assert git(env.root, "status", "--porcelain") == ""
    assert env.improver.last_change() is None
    assert "haven't built anything" in run_async(env.improver.undo())
    assert json.loads(env.improver.log_path.read_text(encoding="utf-8"))["changes"][0]["undone"] is True


def test_undo_is_a_stack_and_never_touches_foreign_files(env: Env) -> None:
    env.replies.extend([fence(good_code("tip_one")), fence(good_code("tip_two"))])
    assert run_async(env.improver.build("one", "")).ok
    assert run_async(env.improver.build("two", "")).ok
    assert "tip two" in run_async(env.improver.undo())
    assert (env.tools / "tip_one.py").is_file()

    # A tampered log pointing at a pre-existing file must be refused: the commit is not a plain addition of it.
    log = json.loads(env.improver.log_path.read_text(encoding="utf-8"))
    log["changes"].append(
        {"name": "legacy_tool", "file": "server/tools/legacy_tool.py", "request": "x", "commit": git(env.root, "rev-parse", "HEAD~3"), "undone": False}
    )
    env.improver.log_path.write_text(json.dumps(log), encoding="utf-8")
    message = run_async(env.improver.undo())
    assert message.startswith("I couldn't undo that")
    assert (env.tools / "legacy_tool.py").is_file()
    assert git(env.root, "status", "--porcelain") == ""


def test_undo_refuses_when_file_was_modified_since(env: Env) -> None:
    env.replies.append(fence(good_code("tip_helper")))
    assert run_async(env.improver.build("tip", "")).ok
    target = env.tools / "tip_helper.py"
    target.write_text(target.read_text(encoding="utf-8") + "# edited by a human\n", encoding="utf-8")
    message = run_async(env.improver.undo())
    assert message.startswith("I couldn't undo that")
    assert target.is_file()


# --------------------------------------------------------------------------- failure log


def test_failure_log_records_json_lines(env: Env) -> None:
    directory = env.improver.directory
    assert si.record_failure("what is the price of bitcoin", "gap", "no price tool", directory=directory)
    lines = (directory / "failures.jsonl").read_text(encoding="utf-8").splitlines()
    entry = json.loads(lines[0])
    assert set(entry) == {"ts", "utterance", "tool", "reason"}
    assert entry["utterance"] == "what is the price of bitcoin" and entry["tool"] == "gap"
    assert si.read_failures(5, directory=directory)[0]["reason"] == "no price tool"


def test_registry_hook_logs_failed_tools_with_the_current_utterance(env: Env) -> None:
    si.note_utterance("is it raining on mars")
    # A failing result, an unsupported summary, an unknown tool, and a healthy result.
    si.note_tool_result("legacy_tool", {}, {"summary": "Sorry, I can't do forecasts for Mars."})
    si.note_tool_result("legacy_tool", {}, {"ok": False, "error": "timeout", "summary": "x"})
    si.note_tool_result("legacy_tool", {}, {"summary": "It is sunny."})
    si.note_tool_result("self_improve", {}, {"ok": False, "error": "ignored"})
    run_async(env.registry.execute("no_such_tool", {}))
    entries = si.read_failures(10)
    tools = [(e["tool"], e["utterance"]) for e in entries]
    assert tools == [
        ("legacy_tool", "is it raining on mars"),
        ("legacy_tool", "is it raining on mars"),
        ("no_such_tool", "is it raining on mars"),
    ]


# --------------------------------------------------------------------------- turn handling and jobs


def test_handle_turn_requires_an_explicit_yes(env: Env) -> None:
    started: list[tuple[str, str]] = []

    class FakeJob:
        job_id = "job12345"

    def start(request: str, missing: str) -> Any:
        started.append((request, missing))
        return FakeJob()

    # Nothing pending: "yes" does nothing and nothing is built.
    assert run_async(si.handle_turn("yes", start)) is None
    assert started == []

    # An unrelated reply drops the offer instead of building.
    si.set_offer("price of bitcoin", "a crypto price tool")
    assert run_async(si.handle_turn("what's the weather", start)) is None
    assert si.get_offer() is None and started == []

    # "no" declines.
    si.set_offer("price of bitcoin", "a crypto price tool")
    reply = run_async(si.handle_turn("no thanks", start))
    assert reply is not None and "No problem" in reply.text and started == []

    # "yes" starts the job exactly once.
    si.set_offer("price of bitcoin", "a crypto price tool")
    reply = run_async(si.handle_turn("yes please", start))
    assert reply is not None and reply.job_id == "job12345"
    assert started == [("price of bitcoin", "a crypto price tool")]
    assert si.get_offer() is None

    # Offers expire.
    si.set_offer("old", "old", now=0.0)
    assert si.get_offer() is None


def test_handle_turn_recovers_an_offer_from_history_and_logs_cant_replies(env: Env) -> None:
    started: list[tuple[str, str]] = []

    class FakeJob:
        job_id = "job99"

    def start(request: str, missing: str) -> Any:
        started.append((request, missing))
        return FakeJob()

    history = [
        {"role": "user", "content": "what is the price of bitcoin"},
        {"role": "assistant", "content": "I don't have a tool for live prices. Want me to build that?"},
    ]
    reply = run_async(si.handle_turn("yes", start, history=history))
    assert reply is not None and reply.job_id == "job99"
    assert started == [("what is the price of bitcoin", "I don't have a tool for live prices. Want me to build that?")]
    logged = si.read_failures(5)
    assert logged[-1]["tool"] == "reply" and logged[-1]["utterance"] == "what is the price of bitcoin"
    # Scanning the same exchange again does not double-log.
    run_async(si.handle_turn("hello", start, history=history))
    assert len(si.read_failures(10)) == 1

    # Ordinary offers and the app-view harness offer must never be hijacked into a code build.
    for said in ["Want me to add milk to the list?", "I can't open Plex yet. Want me to build that out?"]:
        started.clear()
        hist = [{"role": "user", "content": "x"}, {"role": "assistant", "content": said}]
        assert run_async(si.handle_turn("yes", start, history=hist)) is None
        assert started == []
    from server import capabilities as caps

    caps.set_pending({"id": "plex_app", "name": "Plex"})
    try:
        assert run_async(si.handle_turn("yes", start, history=history)) is None
    finally:
        caps.clear_pending()
    assert started == []


@pytest.mark.parametrize("phrase", ["undo that", "Undo that.", "please undo that", "remove what you just built", "undo what you just built", "revert that"])
def test_handle_turn_undo_phrases_reach_undo(env: Env, phrase: str) -> None:
    assert run_async(si.handle_turn(phrase, lambda *_: None)) is None  # nothing to undo yet: normal pipeline
    env.replies.append(fence(good_code("tip_helper")))
    assert run_async(env.improver.build("tip", "")).ok
    reply = run_async(si.handle_turn(phrase, lambda *_: None))
    assert reply is not None and reply.text.startswith("Done. I removed the tip helper tool")
    assert not (env.tools / "tip_helper.py").exists()


def test_handle_turn_ignores_unrelated_text(env: Env) -> None:
    env.replies.append(fence(good_code("tip_helper")))
    assert run_async(env.improver.build("tip", "")).ok
    assert run_async(si.handle_turn("undo the alarm", lambda *_: None)) is None
    assert (env.tools / "tip_helper.py").is_file()


def test_build_job_emits_agent_frames_and_speaks_the_result(env: Env) -> None:
    env.replies.append(fence(good_code("tip_helper")))
    frames: list[dict[str, Any]] = []
    spoken: list[tuple[str, bool, bool, str]] = []

    class Manager:
        _jobs: dict[str, Any] = {}

    async def broadcast(payload: dict[str, Any]) -> None:
        frames.append(payload)

    async def speak(text: str, whisper: bool, follow_up: bool, job_id: str) -> None:
        spoken.append((text, whisper, follow_up, job_id))

    async def scenario() -> Any:
        job = si.start_build_job(
            "tip on fifty", "a tip tool", broadcast=broadcast, speak=speak, manager=Manager(), generation_id=7
        )
        await job.task
        return job

    job = run_async(scenario())
    kinds = [f["type"] for f in frames]
    assert kinds[0] == "agent_job" and kinds[-1] == "agent_done"
    assert kinds.count("agent_step") == 4
    assert frames[-1]["status"] == "done" and frames[-1]["job_id"] == job.job_id
    assert [f["label"] for f in frames if f["type"] == "agent_step"][-1] == "Loading it"
    assert spoken and spoken[0][3] == job.job_id and spoken[0][0].startswith("Done. I built a tool called tip helper")
    assert job.job_id in Manager._jobs
    assert "tip_helper" in env.registry.names()


# --------------------------------------------------------------------------- the LLM-facing tool


def test_tool_report_gap_sets_offer_but_never_builds(env: Env) -> None:
    result = run_async(si_tool.run({"action": "report_gap", "request": "price of bitcoin", "what_is_missing": "a crypto price tool"}, Settings()))
    assert result["ok"] is True and result["data"]["offered"] is True
    offer = si.get_offer()
    assert offer and offer["request"] == "price of bitcoin"
    # build only queues the offer as well: nothing is written without a spoken yes.
    result = run_async(si_tool.run({"action": "build", "request": "price of ethereum"}, Settings()))
    assert result["data"]["offered"] is True
    assert env.calls == [] and list(env.tools.glob("*.py")) == [env.tools / "legacy_tool.py"]
    gaps = [f for f in si.read_failures(10) if f["tool"] == "gap"]
    assert len(gaps) == 2


def test_tool_list_undo_and_failures_actions(env: Env) -> None:
    assert "haven't built" in run_async(si_tool.run({"action": "list_changes"}, Settings()))["summary"]
    env.replies.append(fence(good_code("tip_helper")))
    assert run_async(env.improver.build("tip", "")).ok
    listed = run_async(si_tool.run({"action": "list_changes"}, Settings()))
    assert "tip_helper" in listed["summary"] and listed["data"]["changes"][0]["name"] == "tip_helper"
    undone = run_async(si_tool.run({"action": "undo"}, Settings()))
    assert undone["summary"].startswith("Done. I removed")
    assert "Nothing has failed" in run_async(si_tool.run({"action": "failures"}, Settings()))["summary"]
    si.record_failure("x", "legacy_tool", "boom")
    assert "boom" in run_async(si_tool.run({"action": "failures"}, Settings()))["summary"]
    assert run_async(si_tool.run({"action": "bogus"}, Settings()))["ok"] is False
    si.reset_improver(None)
    assert run_async(si_tool.run({"action": "undo"}, Settings()))["ok"] is False


def test_tool_spec_shape() -> None:
    fn = si_tool.TOOL_SPEC["function"]
    assert fn["name"] == "self_improve"
    assert set(fn["parameters"]["properties"]["action"]["enum"]) == {"report_gap", "build", "undo", "list_changes", "failures", "promote"}

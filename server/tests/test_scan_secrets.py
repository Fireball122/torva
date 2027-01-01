"""scripts/scan_secrets.py against a throwaway git repo. Fake secrets are assembled from pieces
so this file itself never matches a scanner rule."""
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "scan_secrets.py"
pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")

spec = importlib.util.spec_from_file_location("scan_secrets", SCRIPT)
scan = importlib.util.module_from_spec(spec)
sys.modules["scan_secrets"] = scan
spec.loader.exec_module(scan)


def _anthropic():
    return "sk" + "-ant-" + "api03" + "A1b2C3d4E5f6G7h8I9j0"


def _aws():
    return "AKIA" + "IOSFODNN7" + "ZXAMPLQ"


def _jwt():
    return ".".join(["eyJ" + "hbGciOiJIUzI1NiJ9", "eyJ" + "pc3MiOiJ0b3J2YSJ9", "abcDEF123456_-xyz789"])


def _hexkey():
    return "9f3a" + "c7e1b2d84f60" + "a1c5e39b7d02" + "48ef"


def _pem():
    return "-----BEGIN " + "RSA PRIVATE" + " KEY-----"


def _urlcred():
    return "postgres://admin:" + "Zq8" + "xV2mK9pL4@db.local/app"


def run(cwd, *args):
    return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=str(cwd), capture_output=True, text=True)


def g(cwd, *args):
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    g(tmp_path, "init", "-q")
    g(tmp_path, "config", "user.email", "t@example.invalid")
    g(tmp_path, "config", "user.name", "t")
    return tmp_path


def commit(repo, files):
    for name, body in files.items():
        p = repo / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    g(repo, "add", "-A")
    g(repo, "commit", "-q", "-m", "c")


def rules(res):
    return {line.split(" ", 1)[1] for line in res.stdout.splitlines()}


def test_detects_each_rule(repo):
    commit(repo, {
        "a.py": f'K = "{_anthropic()}"\nAWS = "{_aws()}"\n',
        "b.txt": f"{_jwt()}\n{_pem()}\n{_urlcred()}\n",
        "c.env.txt": "jellyfin_api_key = " + _hexkey() + "\n",
        ".env": "X=1\n",
        "deploy/id_rsa": "x\n",
    })
    res = run(repo, "--root", str(repo))
    assert res.returncode == 1
    assert rules(res) >= {"anthropic-key", "aws-access-key", "jwt-token", "private-key-block",
                          "url-credentials", "generic-secret-assignment",
                          "env-file-tracked", "key-file-tracked"}
    assert "a.py:1 anthropic-key" in res.stdout
    assert _anthropic() not in res.stdout and _hexkey() not in res.stdout


def test_placeholders_ignored(repo):
    commit(repo, {
        "a.py": "\n".join([
            'password = "changeme"',
            'api_key = "<set>"',
            'token = ""',
            'secret = os.environ["X"]',
            'password = "${DB_PASSWORD}"',
            'token = "secret-token"',
            'password = "SECRET123"',
            'api_key = get_key_from_store()',
            'url = "http://user:' + "pass" + '@host"',
        ]) + "\n",
        ".env.example": "API_KEY=" + _hexkey() + "\n",
    })
    res = run(repo, "--root", str(repo))
    assert res.returncode == 0, res.stdout


def test_addresses_of_a_real_home_are_found_and_examples_are_not(repo):
    commit(repo, {"a.py": "\n".join(["host = '192.168." + "7.33'", "vpn = '100." + "99.1.2'", "mac = '3C-52-82-" + "0A-1B-2C'",
                                     "name = 'nas.tail" + "9f8e7d.ts.net'"]) + "\n"})
    res = run(repo, "--root", str(repo))
    assert res.stdout.count("home-address") == 4, res.stdout
    commit(repo, {"a.py": "a = '192.168.50.10'\nb = '100.64.0.7'\nc = '192.168.1.20'\nd = '1.10.0.0'\n"})
    assert run(repo, "--root", str(repo)).returncode == 0


def test_clean_repo_exit_zero(repo):
    commit(repo, {"a.py": "print('hi')\n"})
    assert run(repo, "--root", str(repo)).returncode == 0


def test_json_shape(repo):
    commit(repo, {"a.py": f'K = "{_anthropic()}"\n'})
    res = run(repo, "--root", str(repo), "--json")
    data = json.loads(res.stdout)
    assert data["count"] == 1
    f = data["findings"][0]
    assert set(f) == {"path", "line", "rule", "fingerprint"}
    assert (f["path"], f["line"], f["rule"]) == ("a.py", 1, "anthropic-key")
    assert _anthropic() not in res.stdout


def test_allowlist_rule_and_fingerprint(repo):
    commit(repo, {"a.py": f'K = "{_anthropic()}"\n', "b.py": f'K = "{_anthropic()}"\n'})
    fp = json.loads(run(repo, "--root", str(repo), "--json").stdout)["findings"][0]["fingerprint"]
    (repo / ".secretsignore").write_text(
        "# accepted: test fixture\na.py:anthropic-key\nb.py:anthropic-key:" + fp.rsplit(":", 1)[1] + "\n",
        encoding="utf-8")
    assert run(repo, "--root", str(repo)).returncode == 0
    (repo / ".secretsignore").write_text("b.py:anthropic-key:000000000000\n", encoding="utf-8")
    res = run(repo, "--root", str(repo))
    assert res.returncode == 1 and "b.py:1" in res.stdout


def test_allowlist_glob(repo):
    commit(repo, {"fx/a.py": f'K = "{_anthropic()}"\n'})
    (repo / ".secretsignore").write_text("fx/*:*\n", encoding="utf-8")
    assert run(repo, "--root", str(repo)).returncode == 0


def test_staged_mode_only_sees_index(repo):
    commit(repo, {"old.py": f'K = "{_anthropic()}"\n'})
    (repo / "new.py").write_text("x = 1\ny = '" + _aws() + "'\n", encoding="utf-8")
    g(repo, "add", "new.py")
    res = run(repo, "--root", str(repo), "--staged")
    assert res.returncode == 1
    assert res.stdout.strip() == "new.py:2 aws-access-key"


def test_staged_clean(repo):
    commit(repo, {"old.py": f'K = "{_anthropic()}"\n'})
    (repo / "ok.py").write_text("x = 1\n", encoding="utf-8")
    g(repo, "add", "ok.py")
    assert run(repo, "--root", str(repo), "--staged").returncode == 0


def test_history_finds_removed_secret(repo):
    commit(repo, {"a.py": f'K = "{_anthropic()}"\n'})
    commit(repo, {"a.py": "K = None\n"})
    assert run(repo, "--root", str(repo)).returncode == 0
    res = run(repo, "--root", str(repo), "--history")
    assert res.returncode == 1
    assert "a.py:1 anthropic-key" in res.stdout


def test_history_bounded(repo):
    commit(repo, {"a.py": f'K = "{_anthropic()}"\n'})
    commit(repo, {"a.py": "K = None\n"})
    assert run(repo, "--root", str(repo), "--history", "--max-commits", "1").returncode == 0


def test_error_exit_two(tmp_path):
    res = run(tmp_path, "--root", str(tmp_path))
    assert res.returncode == 2
    assert "error" in res.stderr


def test_binary_and_large_skipped(repo):
    (repo / "bin.dat").write_bytes(b"\0\0" + _anthropic().encode())
    commit(repo, {"a.py": "x=1\n"})
    assert run(repo, "--root", str(repo)).returncode == 0


def test_repo_own_files_not_flagged():
    root = SCRIPT.parents[1]
    for rel in ("server/tests/test_scan_secrets.py", "scripts/scan_secrets.py", "docs/privacy.md"):
        p = root / rel
        if p.is_file():
            assert scan.scan_text(rel, p.read_text(encoding="utf-8")) == [], rel

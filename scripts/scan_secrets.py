#!/usr/bin/env python3
"""Dependency-free secret scanner for git-tracked files, the staged diff and history.

    scripts/scan_secrets.py                 # tracked files in the working tree
    scripts/scan_secrets.py --staged        # only lines added in the index (pre-commit)
    scripts/scan_secrets.py --history       # lines added in past commits (bounded)
    scripts/scan_secrets.py --json          # machine-readable output

Output never contains the matched text: only `path:line rule` (and a fingerprint in JSON).
Exit codes: 0 clean, 1 findings, 2 scanner error.

Allowlist (`.secretsignore` at the repo root, `#` comments, one entry per line):
    path/or/glob:rule            accept every hit of that rule in that path
    path/or/glob:rule:linehash   accept one specific line (hash printed by --json / --show-fingerprint)
`rule` may be `*`. Keep Python 3.9 compatible (runs on the KVM boards).
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import math
import re
import subprocess
import sys
from pathlib import Path

MAX_FILE_BYTES = 1_000_000
MAX_LINE_CHARS = 2000
DEFAULT_MAX_COMMITS = 2000
ALLOWLIST_NAME = ".secretsignore"

# (rule name, compiled regex). Matches on a single line.
LINE_RULES = [
    ("private-key-block", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")),
    ("aws-access-key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})\b")),
    ("slack-token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("stripe-key", re.compile(r"\b[sr]k_(?:live|test)_[A-Za-z0-9]{16,}\b")),
    ("anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("openai-key", re.compile(r"\bsk-(?!ant-)(?:proj-)?[A-Za-z0-9_-]{32,}")),
    ("jwt-token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("url-credentials", re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s/:@'\"]+:([^\s/@'\"]+)@[^\s/'\"]+", re.I)),
]

GENERIC = re.compile(
    r"""(?ix)
    (?:api[_-]?key|token|secret|passwd|password)\w*["']?   # name
    \s*[:=]\s*
    ["']?([^\s"'#,;]{8,})["']?                              # value
    """
)

# Addresses of somebody's home. Examples in code, tests and docs use 192.168.50.x, 100.64.0.x and the few listed here.
HOME_ADDRESS = re.compile(
    r"""(?x)
    (?<![\d.]) (?: 192\.168 | 10\.\d{1,3} | 172\.(?:1[6-9]|2\d|3[01]) | 100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]) )
        \.\d{1,3}\.\d{1,3} (?![\d.])
    | \b (?:[0-9A-Fa-f]{2}[:-]){5} [0-9A-Fa-f]{2} \b
    | \b tail[0-9a-f]{4,}\.ts\.net
    """
)
EXAMPLE_ADDRESS = re.compile(
    r"192\.168\.50\.\d+|100\.64\.0\.\d+|192\.168\.1\.(?:20|21|60)|192\.168\.0\.0|10\.0\.0\.[05]|10\.1\.2\.3|172\.16\.0\.[09]"
    r"|00-00-5E-00-53-[0-9A-F]{2}|tail1a2b3\.ts\.net"
)

PLACEHOLDER_WORDS = (
    "changeme", "change-me", "xxx", "example", "dummy", "fake", "placeholder", "your",
    "replace", "redacted", "secret123", "secret-token", "not-a-secret", "todo", "sample",
    "password123", "<", "...",
)
VALUE_REJECT_CHARS = set("()[]{}$`\\")

KEY_FILE_NAMES = {"id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"}
KEY_FILE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore")


def entropy(value: str) -> float:
    if not value:
        return 0.0
    counts = {}
    for ch in value:
        counts[ch] = counts.get(ch, 0) + 1
    n = len(value)
    return -sum(c / n * math.log2(c / n) for c in counts.values())


def _generic_value_is_secret(value: str) -> bool:
    low = value.lower()
    if any(w in low for w in PLACEHOLDER_WORDS):
        return False
    if any(ch in VALUE_REJECT_CHARS for ch in value):
        return False
    if low.startswith(("os.environ", "getenv", "env.", "process.env")):
        return False
    has_digit = any(c.isdigit() for c in value)
    has_alpha = any(c.isalpha() for c in value)
    if not (has_digit and has_alpha):
        return False
    return entropy(value) >= 3.2 or len(value) >= 24


def path_rule(path: str):
    name = path.rsplit("/", 1)[-1]
    if name == ".env" or (name.startswith(".env.") and not name.endswith((".example", ".sample", ".template"))):
        return "env-file-tracked"
    if name in KEY_FILE_NAMES or name.lower().endswith(KEY_FILE_SUFFIXES):
        return "key-file-tracked"
    return None


def is_template(path: str) -> bool:
    return path.endswith((".example", ".sample", ".template"))


def line_hash(line: str) -> str:
    return hashlib.sha256(line.strip().encode("utf-8", "replace")).hexdigest()[:12]


def scan_line(line: str):
    """Return the rule names that hit this line."""
    if len(line) > MAX_LINE_CHARS:
        line = line[:MAX_LINE_CHARS]
    hits = []
    for rule, rx in LINE_RULES:
        m = rx.search(line)
        if not m:
            continue
        if rule == "url-credentials":
            pw = m.group(1)
            if any(w in pw.lower() for w in PLACEHOLDER_WORDS) or any(c in pw for c in "${<") or pw.isalpha() and len(pw) < 6:
                continue
        hits.append(rule)
    for m in GENERIC.finditer(line):
        if _generic_value_is_secret(m.group(1)):
            hits.append("generic-secret-assignment")
            break
    if any(not EXAMPLE_ADDRESS.fullmatch(address) for address in HOME_ADDRESS.findall(line)):
        hits.append("home-address")
    return hits


def scan_text(path: str, text: str, start_line: int = 1):
    out = []
    for i, line in enumerate(text.splitlines(), start_line):
        for rule in scan_line(line):
            out.append({"path": path, "line": i, "rule": rule, "fingerprint": f"{path}:{rule}:{line_hash(line)}"})
    return out


class Allowlist:
    def __init__(self, entries):
        self.entries = entries

    @classmethod
    def load(cls, root: Path):
        f = root / ALLOWLIST_NAME
        entries = []
        if f.is_file():
            for raw in f.read_text(encoding="utf-8").splitlines():
                raw = raw.strip()
                if not raw or raw.startswith("#"):
                    continue
                raw = raw.split(" #", 1)[0].strip()
                parts = raw.split(":")
                if len(parts) == 2:
                    entries.append((parts[0], parts[1], None))
                elif len(parts) == 3:
                    entries.append((parts[0], parts[1], parts[2]))
        return cls(entries)

    def allows(self, finding) -> bool:
        lh = finding["fingerprint"].rsplit(":", 1)[-1]
        for pat, rule, h in self.entries:
            if rule not in ("*", finding["rule"]):
                continue
            if not (fnmatch.fnmatchcase(finding["path"], pat) or pat == finding["path"]):
                continue
            if h is None or h == lh:
                return True
        return False


def git(root: Path, *args: str) -> bytes:
    try:
        r = subprocess.run(["git", "-C", str(root), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    except OSError as e:
        raise RuntimeError(f"cannot run git: {e}") from e
    if r.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {r.stderr.decode('utf-8', 'replace').strip()[:200]}")
    return r.stdout


def scan_tracked(root: Path):
    findings = []
    for rel in git(root, "ls-files", "-z").decode("utf-8", "replace").split("\0"):
        if not rel or is_template(rel):
            continue
        pr = path_rule(rel)
        if pr:
            findings.append({"path": rel, "line": 0, "rule": pr, "fingerprint": f"{rel}:{pr}:0"})
        p = root / rel
        try:
            if not p.is_file() or p.stat().st_size > MAX_FILE_BYTES:
                continue
            data = p.read_bytes()
        except OSError as e:
            raise RuntimeError(f"cannot read {rel}: {e}") from e
        if b"\0" in data[:8192]:
            continue
        findings.extend(scan_text(rel, data.decode("utf-8", "replace")))
    return findings


HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def scan_diff(diff: str):
    """Scan only added lines of a unified diff (works for `git diff` and `git log -p`)."""
    findings = []
    path = None
    lineno = 0
    for raw in diff.splitlines():
        if raw.startswith("diff --git "):
            path = None
        elif raw.startswith("+++ "):
            tgt = raw[4:]
            path = tgt[2:] if tgt.startswith("b/") else None
            if path and is_template(path):
                path = None
            if path:
                pr = path_rule(path)
                if pr:
                    findings.append({"path": path, "line": 0, "rule": pr, "fingerprint": f"{path}:{pr}:0"})
        elif raw.startswith("@@"):
            m = HUNK.match(raw)
            lineno = int(m.group(1)) if m else 0
        elif path and raw.startswith("+") and not raw.startswith("+++"):
            body = raw[1:]
            for rule in scan_line(body):
                findings.append({"path": path, "line": lineno, "rule": rule,
                                 "fingerprint": f"{path}:{rule}:{line_hash(body)}"})
            lineno += 1
        elif path and raw.startswith(" "):
            lineno += 1
    return findings


def scan_staged(root: Path):
    out = git(root, "diff", "--cached", "-U0", "--no-color", "--no-ext-diff", "--diff-filter=ACMR")
    return scan_diff(out.decode("utf-8", "replace"))


def scan_history(root: Path, max_commits: int):
    out = git(root, "log", "-p", "-U0", "--no-color", "--no-ext-diff", f"--max-count={max_commits}", "--all",
              "--format=")
    return scan_diff(out.decode("utf-8", "replace"))


def dedupe(findings):
    seen = set()
    out = []
    for f in findings:
        key = (f["path"], f["line"], f["rule"], f["fingerprint"])
        if key not in seen:
            seen.add(key)
            out.append(f)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--root", default=".", help="repository root (default: cwd)")
    ap.add_argument("--staged", action="store_true", help="scan only the staged diff")
    ap.add_argument("--history", action="store_true", help="also scan added lines in git history")
    ap.add_argument("--max-commits", type=int, default=DEFAULT_MAX_COMMITS, help="history bound")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--show-fingerprint", action="store_true", help="append fingerprint to human lines")
    args = ap.parse_args(argv)
    try:
        root = Path(git(Path(args.root), "rev-parse", "--show-toplevel").decode().strip())
        findings = []
        if args.staged:
            findings += scan_staged(root)
        else:
            findings += scan_tracked(root)
        if args.history:
            findings += scan_history(root, args.max_commits)
        allow = Allowlist.load(root)
        findings = [f for f in dedupe(findings) if not allow.allows(f)]
    except (RuntimeError, OSError) as e:
        print(f"scan_secrets: error: {e}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({"findings": findings, "count": len(findings)}, indent=2))
    else:
        for f in findings:
            suffix = f"  {f['fingerprint']}" if args.show_fingerprint else ""
            print(f"{f['path']}:{f['line']} {f['rule']}{suffix}")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())

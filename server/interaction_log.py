"""Record every request Torva handles so failures and slow spots can be found and fixed.

Storage is an append-only JSONL of small *events* keyed by turn id (start, route, tool, reply, error, end, plus
wake/stt events). Events rather than one row per turn, because a turn can outlive its request: a background agent
job keeps calling tools after Torva has said "on it". `fold()` rebuilds turns from events for the API and the page.

Nothing here can break a turn: every public call swallows its own errors.
"""
from __future__ import annotations

import collections
import contextvars
import gzip
import json
import logging
import math
import os
import re
import shutil
import threading
import time
import uuid
import zlib
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger("torva.interactions")

# Size-based rotation: when the live file passes DEFAULT_MAX_MB it is compressed to <name>.1.gz, older generations
# shift up (.2.gz ...) and anything beyond DEFAULT_KEEP is deleted. TORVA_LOG_MAX_MB / TORVA_LOG_KEEP override.
DEFAULT_MAX_MB = 20.0
DEFAULT_KEEP = 5
ROTATE_RETRY_SECONDS = 60.0  # after a failed rotation (disk full, locked file) do not retry on every single write
ERROR_LOG_INTERVAL_SECONDS = 60.0  # a dead disk logs once a minute, not once per event
SLOW_FIRST_AUDIO_MS = 3500
_FAILURE_WORDS = re.compile(
    r"\b(couldn'?t|could not|can'?t|cannot|unable|isn'?t connected|not available|no active|failed|failure|sorry|"
    r"don'?t have|doesn'?t|unreachable|not found|nothing matched|i'?m afraid|timed out|error)\b",
    re.I,
)

# Torva saying it has no way to do what was asked (as opposed to trying and failing): these are the feature requests.
_CANT_DO = re.compile(
    r"(\bi can'?t (?:actually |really |currently )?(?:display|show|browse|train|shut|close|see|access|control|open|check|"
    r"do that|help with|change|edit|record|call|text|message|send|read|play video)\b"
    r"|\bi (?:don'?t|do not) have (?:a |the |any )?(?:tool|way|ability|capability|access|permission|integration|"
    r"(?:\w+ ){1,3}(?:installed|set up|connected))\b"
    r"|\b(?:i'?m|i am) not able to\b|\bi'?m unable to\b|\bnot something i can\b|\bno (?:tool|way) (?:to|for)\b"
    r"|\bi don'?t (?:yet )?support\b|\bdon'?t have .{0,40}\byet\b|\bnot (?:yet )?(?:installed|built|supported)\b)",
    re.I,
)
_NOT_FOUND = re.compile(r"\b(couldn'?t find|could not find|nothing matched|not found|no match|didn'?t find)\b", re.I)
RETRY_WINDOW_S = 40.0
OUTCOME_OK = "ok"

CURRENT_TURN: contextvars.ContextVar["Turn | None"] = contextvars.ContextVar("torva_current_turn", default=None)


def looks_like_failure(text: str) -> bool:
    return bool(text) and bool(_FAILURE_WORDS.search(text))


def looks_unsupported(text: str) -> bool:
    return bool(text) and bool(_CANT_DO.search(text))


_STOP = {"the", "a", "an", "to", "my", "me", "is", "it", "on", "of", "and", "for", "in", "please", "can", "you", "i", "that", "this", "what", "play"}


def _content_words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9']+", (text or "").lower()) if w not in _STOP and len(w) > 1}


def similar_request(a: str, b: str) -> bool:
    """True when `b` reads like a second try at `a` (same device, soon after; the caller checks that)."""
    wa, wb = _content_words(a), _content_words(b)
    if not wa or not wb:
        return False
    shared = len(wa & wb)
    return shared >= 2 or (shared >= 1 and shared / max(1, min(len(wa), len(wb))) >= 0.67)


def classify(turn: dict[str, Any]) -> str:
    """One word for how a turn went: ok, cancelled, error, unsupported, not_found, failed or no_reply."""
    if turn.get("cancelled"):
        return "cancelled"
    tools = turn.get("tools") or []
    if any(t.get("ok") is False for t in tools) or turn.get("errors"):
        return "error"
    summaries = [str(t.get("summary") or "") for t in tools]
    if any(s.lower().startswith("capabilities:") or looks_unsupported(s) for s in summaries):
        return "unsupported"
    if looks_unsupported(turn.get("reply") or "") and not any(t.get("ok") for t in tools):
        return "unsupported"
    if any(_NOT_FOUND.search(s) for s in summaries):
        return "not_found"
    if any("reasoning leaked" in str(n) for n in turn.get("notes") or []):
        return "failed"
    if any(looks_like_failure(s) for s in summaries) or looks_like_failure(turn.get("reply") or ""):
        return "failed"
    if not turn.get("reply") and turn.get("total_ms") is not None and turn.get("route") not in ("noop", "abort"):
        return "no_reply"
    return OUTCOME_OK


def rotation_limits() -> tuple[int, int]:
    """(max_bytes, keep) from TORVA_LOG_MAX_MB / TORVA_LOG_KEEP; junk or out-of-range values fall back to the defaults."""
    max_mb, keep = DEFAULT_MAX_MB, DEFAULT_KEEP
    raw_mb = os.environ.get("TORVA_LOG_MAX_MB", "").strip()
    if raw_mb:
        try:
            value = float(raw_mb)
        except ValueError:
            value = math.nan
        if math.isfinite(value) and value > 0:
            max_mb = value
        else:
            logger.warning("Ignoring TORVA_LOG_MAX_MB=%r: expected a positive number", raw_mb)
    raw_keep = os.environ.get("TORVA_LOG_KEEP", "").strip()
    if raw_keep:
        try:
            value_keep = int(raw_keep)
        except ValueError:
            value_keep = -1
        if 0 <= value_keep <= 1000:
            keep = value_keep
        else:
            logger.warning("Ignoring TORVA_LOG_KEEP=%r: expected a whole number from 0 to 1000", raw_keep)
    return max(1, int(max_mb * 1024 * 1024)), keep


def generation_path(path: Path, n: int) -> Path:
    return path.with_name(f"{path.name}.{n}.gz")


def rotated_generations(path: Path) -> list[Path]:
    """Existing compressed generations of `path`, newest (.1.gz) first."""
    found: list[tuple[int, Path]] = []
    try:
        candidates = list(path.parent.glob(f"{glob_escape(path.name)}.*.gz"))
    except OSError:
        return []
    for p in candidates:
        middle = p.name[len(path.name) + 1 : -3]
        if middle.isdigit():
            found.append((int(middle), p))
    return [p for _, p in sorted(found)]


def glob_escape(name: str) -> str:
    return re.sub(r"([\[\]*?])", r"[\1]", name)


def rotate_file(path: Path, keep: int = DEFAULT_KEEP) -> None:
    """Archive `path` as `<path>.1.gz`, shifting older generations up and deleting those past `keep`.

    The archive is written to a temp file and moved into place atomically, and the live file is only removed after
    that, so a failure part-way never loses the live data. Raises OSError on failure (the live file is left alone).
    The caller must hold the writer lock. Reusable for any append-only log (for example failures.jsonl).
    """
    keep = max(0, int(keep))
    tmp = path.with_name(path.name + ".rotating.tmp")
    try:
        with path.open("rb") as src, gzip.open(tmp, "wb", compresslevel=3) as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)
        if keep == 0:
            tmp.unlink()
        else:
            for old in rotated_generations(path):
                n = int(old.name[len(path.name) + 1 : -3])
                if n >= keep:
                    old.unlink()
            for n in range(keep - 1, 0, -1):
                src_gen = generation_path(path, n)
                if src_gen.exists():
                    os.replace(src_gen, generation_path(path, n + 1))
            os.replace(tmp, generation_path(path, 1))
    except (OSError, EOFError, zlib.error):
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not remove the partial archive %s", tmp, exc_info=True)
        raise
    try:
        path.unlink()
    except OSError:
        # A handle held open elsewhere (Windows): truncating still empties it; if that fails too the caller backs off.
        with path.open("wb"):
            pass


def prune_dir(directory: Path, max_age_days: float, patterns: Iterable[str] = ("*",), keep: Iterable[Path] = ()) -> list[Path]:
    """Delete files in `directory` (not recursive) matching `patterns` whose mtime is older than `max_age_days`.

    A missing directory is fine. A non-positive or non-numeric age deletes nothing (a bad setting must never wipe a folder).
    """
    try:
        age = float(max_age_days)
    except (TypeError, ValueError):
        age = math.nan
    if not math.isfinite(age) or age <= 0:
        logger.warning("Not pruning %s: max_age_days=%r is not a positive number", directory, max_age_days)
        return []
    protected = set()
    for p in keep:
        try:
            protected.add(Path(p).resolve())
        except OSError:
            continue
    cutoff = time.time() - age * 86400
    removed: list[Path] = []
    try:
        names = sorted({p for pattern in patterns for p in directory.glob(pattern)})
    except OSError:
        logger.warning("Could not list %s for pruning", directory, exc_info=True)
        return []
    for p in names:
        try:
            if not p.is_file() or p.resolve() in protected or p.stat().st_mtime >= cutoff:
                continue
            p.unlink()
            removed.append(p)
        except FileNotFoundError:
            continue  # someone else pruned it first
        except OSError:
            logger.warning("Could not prune %s", p, exc_info=True)
    return removed


class Turn:
    """Handle for one in-flight request; methods append events to the log."""

    def __init__(self, log: "InteractionLog", turn_id: str, started: float) -> None:
        self._log = log
        self.id = turn_id
        self.started = started
        self.first_audio_at: float | None = None

    def route(self, route: str) -> None:
        self._log.write({"ev": "route", "turn": self.id, "route": route})

    def tool(self, name: str, args: Any, ms: float, ok: bool, summary: str) -> None:
        self._log.write(
            {"ev": "tool", "turn": self.id, "tool": name, "args": _clip(args, 400), "ms": round(ms), "ok": ok, "summary": _clip(summary, 300)}
        )

    def reply(self, text: str) -> None:
        if self.first_audio_at is None:
            self.first_audio_at = time.time()
            self._log.write({"ev": "latency", "turn": self.id, "first_audio_ms": round((self.first_audio_at - self.started) * 1000)})
        self._log.write({"ev": "reply", "turn": self.id, "text": _clip(text, 600)})

    def stage(self, name: str) -> None:
        """Milestone timing (routed, first_token, first_sentence, tts_ready) in ms since the turn began."""
        self._log.write({"ev": "stage", "turn": self.id, "name": name, "ms": round((time.time() - self.started) * 1000)})

    def error(self, message: str) -> None:
        self._log.write({"ev": "error", "turn": self.id, "message": _clip(message, 300)})

    def note(self, text: str) -> None:
        """A non-failure remark about how the turn was handled (for example why the planner took over)."""
        self._log.write({"ev": "note", "turn": self.id, "text": _clip(text, 300)})

    def replan(self, decision: str, tool: str = "", args: Any = None, detail: str = "") -> None:
        """One planner decision: escalated / allowed / blocked / confirmed / declined / expired, with the call involved."""
        self._log.write(
            {"ev": "replan", "turn": self.id, "decision": decision, "tool": tool, "args": _clip(args, 300), "detail": _clip(detail, 300)}
        )

    def end(self, cancelled: bool = False) -> None:
        self._log.write({"ev": "end", "turn": self.id, "total_ms": round((time.time() - self.started) * 1000), "cancelled": cancelled})


def _clip(value: Any, limit: int) -> Any:
    if isinstance(value, str):
        return value if len(value) <= limit else value[: limit - 1] + "\u2026"
    try:
        text = json.dumps(value, default=str)
    except (TypeError, ValueError):
        text = str(value)
    if len(text) <= limit:
        try:
            return json.loads(text)
        except ValueError:
            return text
    return text[: limit - 1] + "\u2026"


class InteractionLog:
    def __init__(self, path: Path | None, *, max_bytes: int | None = None, keep: int | None = None) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._max_bytes = max_bytes  # None: TORVA_LOG_MAX_MB or the default, read on each write
        self._keep = keep
        self._rotate_retry_at = 0.0
        self._tail_checked: Path | None = None  # the file whose last byte is known to be a newline
        self._err_lock = threading.Lock()
        self._err_logged_at = -ERROR_LOG_INTERVAL_SECONDS
        self._err_suppressed = 0
        self.write_errors = 0
        self.last_error = ""

    def _limits(self) -> tuple[int, int]:
        env_max, env_keep = rotation_limits()
        return (self._max_bytes if self._max_bytes is not None else env_max, self._keep if self._keep is not None else env_keep)

    def _record_error(self, what: str, exc: BaseException) -> None:
        """A log that cannot be written is surfaced (ERROR, at most once a minute) but never raised into a turn."""
        with self._err_lock:
            self.write_errors += 1
            self.last_error = f"{what}: {exc}"
            now = time.monotonic()
            if now - self._err_logged_at < ERROR_LOG_INTERVAL_SECONDS:
                self._err_suppressed += 1
                return
            suppressed, self._err_suppressed, self._err_logged_at = self._err_suppressed, 0, now
        extra = f" ({suppressed} similar failures suppressed)" if suppressed else ""
        logger.error("Interaction log %s failed for %s: %s%s", what, self.path, exc, extra, exc_info=exc)

    # -- writing --------------------------------------------------------------------------------
    def write(self, event: dict[str, Any]) -> None:
        path = self.path
        if path is None:
            return
        try:
            event = {"t": round(time.time(), 3), **event}
            line = json.dumps(event, ensure_ascii=False, default=str) + "\n"
        except (TypeError, ValueError, OverflowError) as exc:
            self._record_error("serialising an event", exc)
            return
        try:
            with self._lock:
                path.parent.mkdir(parents=True, exist_ok=True)
                self._rotate_if_needed(path)
                prefix = "\n" if self._tail_checked != path and _lacks_trailing_newline(path) else ""
                with path.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(prefix + line)
                self._tail_checked = path
        except Exception as exc:  # logging must never break a turn
            self._record_error("write", exc)

    def _rotate_if_needed(self, path: Path) -> None:
        max_bytes, keep = self._limits()
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            return
        if size < max_bytes or time.monotonic() < self._rotate_retry_at:
            return
        try:
            rotate_file(path, keep)
        except (OSError, EOFError, zlib.error) as exc:
            self._rotate_retry_at = time.monotonic() + ROTATE_RETRY_SECONDS
            self._record_error("rotation", exc)
        else:
            self._tail_checked = None

    def begin(self, text: str, *, source: str, device: str = "", raw: str | None = None, stt_ms: float | None = None, whisper: bool = False, audio: str | None = None) -> Turn:
        turn = Turn(self, uuid.uuid4().hex[:10], time.time())
        self.write(
            {
                "ev": "start", "turn": turn.id, "source": source, "device": device, "text": _clip(text, 500),
                "raw": _clip(raw, 500) if raw is not None and raw != text else None,
                "stt_ms": None if stt_ms is None else round(stt_ms), "whisper": whisper, "audio": audio,
            }
        )
        return turn

    def wake(self, ok: bool, heard: str, score: float, ms: float, why: str = "") -> None:
        self.write({"ev": "wake", "ok": ok, "heard": _clip(heard, 120), "score": round(score, 3), "ms": round(ms), "why": why})

    # -- reading --------------------------------------------------------------------------------
    def read_events(self, max_bytes: int = 2 * 1024 * 1024) -> list[dict[str, Any]]:
        """Newest events (tail of the file), oldest first.

        Just after a rotation the live file is short, so the tail is topped up from the newest compressed generations.
        """
        path = self.path
        if path is None:
            return []
        with self._lock:  # a rotation cannot swap files under us, so nothing is read twice or skipped
            lines, size = _read_tail_lines(path, max_bytes)
            if size < max_bytes:
                older: list[str] = []
                budget = max_bytes - size
                for gen in rotated_generations(path):
                    if budget <= 0:
                        break
                    got = _read_gz_tail_lines(gen, budget)
                    older = got + older
                    budget -= sum(len(x) + 1 for x in got)
                lines = older + lines
        out: list[dict[str, Any]] = []
        for line in lines:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and isinstance(event.get("ev"), str) and isinstance(event.get("t"), (int, float)):
                out.append(event)
        return out

    def prune_old(self, max_age_days: float, extra_dirs: Iterable[Path] = (), patterns: Iterable[str] = ("*",)) -> list[Path]:
        """Delete rotated generations (and the legacy .1.jsonl) older than `max_age_days`, plus aged files in `extra_dirs`.

        `extra_dirs` is for clips and other artefacts kept beside the log; the live log file is never touched.
        """
        path = self.path
        removed: list[Path] = []
        with self._lock:
            if path is not None:
                legacy = path.with_suffix(".1.jsonl")
                stale = [*rotated_generations(path), legacy, path.with_name(path.name + ".rotating.tmp")]
                removed += prune_dir(path.parent, max_age_days, [glob_escape(p.name) for p in stale], keep=[path])
            for directory in extra_dirs:
                removed += prune_dir(Path(directory), max_age_days, patterns, keep=[path] if path is not None else [])
        return removed

    def turns(self, limit: int = 100, flt: str = "all", query: str = "", since: float = 0.0) -> list[dict[str, Any]]:
        return query_turns(fold(self.read_events()), limit=limit, flt=flt, query=query, since=since)

    def wakes(self, limit: int = 50) -> list[dict[str, Any]]:
        return [e for e in self.read_events() if e.get("ev") == "wake"][-limit:][::-1]


def _lacks_trailing_newline(path: Path) -> bool:
    """True when the file ends mid-line (a crash during a write), so the next event must not be glued onto it."""
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            if fh.tell() == 0:
                return False
            fh.seek(-1, 2)
            return fh.read(1) != b"\n"
    except FileNotFoundError:
        return False


def _read_tail_lines(path: Path, max_bytes: int) -> tuple[list[str], int]:
    """(whole lines from the last `max_bytes` of the file, file size); ([], 0) when it cannot be read."""
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            data = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return [], 0
    lines = data.splitlines()
    if size > max_bytes and lines:
        lines = lines[1:]  # first line is probably cut in half
    return lines, size


def _read_gz_tail_lines(path: Path, max_bytes: int) -> list[str]:
    """Whole lines from the end of a compressed generation, at most about `max_bytes` of them.

    A damaged or truncated archive yields the lines read before the damage rather than an error.
    """
    tail: collections.deque[bytes] = collections.deque()
    total = 0
    try:
        with gzip.open(path, "rb") as fh:
            for raw in fh:
                tail.append(raw)
                total += len(raw)
                while total > max_bytes and len(tail) > 1:
                    total -= len(tail.popleft())
    except (OSError, EOFError, zlib.error):
        logger.warning("Could not fully read rotated log %s", path, exc_info=True)
    return [raw.decode("utf-8", errors="replace").rstrip("\r\n") for raw in tail]


def fold(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rebuild turns (oldest first) from events and derive ok / failure reasons / slow."""
    turns: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for e in events:
        tid = e.get("turn")
        if not tid:
            continue
        if e["ev"] == "start":
            turns[tid] = {
                "id": tid, "t": e["t"], "source": e.get("source", ""), "device": e.get("device", ""), "text": e.get("text", ""),
                "raw": e.get("raw"), "stt_ms": e.get("stt_ms"), "whisper": bool(e.get("whisper")), "route": "",
                "audio": e.get("audio"),
                "tools": [], "reply": "", "errors": [], "notes": [], "replans": [], "first_audio_ms": None, "total_ms": None,
                "cancelled": False, "stages": {},
            }
            order.append(tid)
            continue
        turn = turns.get(tid)
        if turn is None:
            continue
        ev = e["ev"]
        if ev == "route":
            turn["route"] = e.get("route", "")
        elif ev == "tool":
            turn["tools"].append({k: e.get(k) for k in ("tool", "args", "ms", "ok", "summary")})
        elif ev == "reply":
            turn["reply"] = (turn["reply"] + " " + e.get("text", "")).strip()
        elif ev == "latency":
            turn["first_audio_ms"] = e.get("first_audio_ms")
        elif ev == "stage":
            turn["stages"].setdefault(str(e.get("name") or ""), e.get("ms"))
        elif ev == "error":
            turn["errors"].append(e.get("message", ""))
        elif ev == "note":
            turn["notes"].append(e.get("text", ""))
        elif ev == "replan":
            turn["replans"].append({k: e.get(k) for k in ("decision", "tool", "args", "detail")})
            label = f"replan {e.get('decision')}: {e.get('tool') or ''} {e.get('detail') or ''}".strip()
            turn["notes"].append(label)
        elif ev == "end":
            turn["total_ms"] = e.get("total_ms")
            turn["cancelled"] = bool(e.get("cancelled"))
    result = []
    for tid in order:
        t = turns[tid]
        reasons: list[str] = []
        for tool in t["tools"]:
            if tool["ok"] is False:
                reasons.append(f"{tool['tool']} raised an error")
            elif looks_like_failure(tool.get("summary") or ""):
                reasons.append(f"{tool['tool']}: {tool['summary']}")
        reasons += [f"error: {m}" for m in t["errors"]]
        if not t["cancelled"] and not t["reply"] and t["total_ms"] is not None and t["route"] not in ("noop", "abort"):
            reasons.append("no spoken reply")
        if not reasons and looks_like_failure(t["reply"]):
            reasons.append("reply says it could not do it")
        t["failed"] = bool(reasons)
        t["failure_reasons"] = reasons
        t["slow"] = bool(t["first_audio_ms"] and t["first_audio_ms"] > SLOW_FIRST_AUDIO_MS)
        t["outcome"] = classify(t)
        t["retried"] = False
        result.append(t)
    # Asking again within seconds is the strongest sign the first answer was wrong, even when nothing errored.
    last_by_device: dict[str, dict[str, Any]] = {}
    for t in result:
        prev = last_by_device.get(t["device"])
        if prev is not None and t["t"] - prev["t"] <= RETRY_WINDOW_S and similar_request(prev["text"], t["text"]):
            prev["retried"] = True
            if prev["outcome"] == OUTCOME_OK:
                prev["outcome"] = "retried"
        last_by_device[t["device"]] = t
    return result


def query_turns(turns: list[dict[str, Any]], *, limit: int, flt: str, query: str, since: float) -> list[dict[str, Any]]:
    q = query.lower().strip()
    out = []
    for t in reversed(turns):  # newest first
        if since and t["t"] < since:
            continue
        if flt == "failed" and not t["failed"]:
            continue
        if flt == "slow" and not t["slow"]:
            continue
        if flt == "tools" and not t["tools"]:
            continue
        if flt == "llm" and not t["route"].startswith("llm"):
            continue
        if q and q not in json.dumps(t, default=str).lower():
            continue
        out.append(t)
        if len(out) >= limit:
            break
    return out


def summarize(turns: list[dict[str, Any]], wakes: list[dict[str, Any]], since: float = 0.0) -> dict[str, Any]:
    rows = [t for t in turns if not since or t["t"] >= since]
    tool_stats: dict[str, dict[str, Any]] = {}
    for t in rows:
        for tool in t["tools"]:
            s = tool_stats.setdefault(tool["tool"], {"tool": tool["tool"], "calls": 0, "failed": 0, "ms": 0})
            s["calls"] += 1
            s["ms"] += tool.get("ms") or 0
            if tool["ok"] is False or looks_like_failure(tool.get("summary") or ""):
                s["failed"] += 1
    for s in tool_stats.values():
        s["avg_ms"] = round(s["ms"] / s["calls"]) if s["calls"] else 0
        del s["ms"]
    firsts = sorted(t["first_audio_ms"] for t in rows if t["first_audio_ms"])
    routes: dict[str, int] = {}
    for t in rows:
        key = (t["route"] or "unknown").split(":")[0]
        routes[key] = routes.get(key, 0) + 1
    recent_wakes = [w for w in wakes if not since or w["t"] >= since]
    stage_values: dict[str, list[float]] = {}
    for t in rows:
        for name, ms in (t.get("stages") or {}).items():
            if isinstance(ms, (int, float)):
                stage_values.setdefault(name, []).append(ms)
    stage_p50 = {n: sorted(v)[len(v) // 2] for n, v in stage_values.items()}
    stage_p90 = {n: sorted(v)[int(len(v) * 0.9)] for n, v in stage_values.items()}
    return {
        "stage_p50": stage_p50,
        "stage_p90": stage_p90,
        "turns": len(rows),
        "failed": sum(1 for t in rows if t["failed"]),
        "slow": sum(1 for t in rows if t["slow"]),
        "median_first_audio_ms": firsts[len(firsts) // 2] if firsts else None,
        "p90_first_audio_ms": firsts[int(len(firsts) * 0.9)] if firsts else None,
        "routes": routes,
        "tools": sorted(tool_stats.values(), key=lambda s: -s["calls"]),
        "wake_accepted": sum(1 for w in recent_wakes if w.get("ok")),
        "wake_rejected": sum(1 for w in recent_wakes if not w.get("ok")),
    }


def report(turns: list[dict[str, Any]], wakes: list[dict[str, Any]], *, since: float = 0.0, source: str = "", now: float | None = None) -> dict[str, Any]:
    """Success rates and the things Torva could not do, for the report page.

    `source` ("voice", "ui") narrows to one way of asking; empty counts everything. Cancelled turns are the user
    interrupting, so they are shown but left out of the success rate.
    """
    now = time.time() if now is None else now
    rows = [t for t in turns if (not since or t["t"] >= since) and (not source or t["source"] == source)]
    counted = [t for t in rows if t["outcome"] != "cancelled" and t["route"] not in ("noop",)]
    ok = [t for t in counted if t["outcome"] == OUTCOME_OK]
    outcomes: dict[str, int] = {}
    for t in rows:
        outcomes[t["outcome"]] = outcomes.get(t["outcome"], 0) + 1

    def rate(sub: list[dict[str, Any]]) -> float | None:
        return round(100.0 * sum(1 for t in sub if t["outcome"] == OUTCOME_OK) / len(sub), 1) if sub else None

    def group(rows_: list[dict[str, Any]], key: Any) -> list[dict[str, Any]]:
        buckets: dict[str, list[dict[str, Any]]] = {}
        for t in rows_:
            buckets.setdefault(key(t), []).append(t)
        return [{"key": k, "turns": len(v), "success_rate": rate(v)} for k, v in sorted(buckets.items(), key=lambda kv: -len(kv[1]))]

    def gaps(kind: str) -> list[dict[str, Any]]:
        buckets: dict[str, dict[str, Any]] = {}
        for t in counted:
            if t["outcome"] != kind:
                continue
            key = " ".join(sorted(_content_words(t["text"]))) or t["text"].lower()
            b = buckets.setdefault(key, {"text": t["text"], "count": 0, "last": 0.0, "reply": "", "why": "", "audio": None, "examples": []})
            b["count"] += 1
            if t["t"] >= b["last"]:
                b.update(last=t["t"], text=t["text"], reply=(t["reply"] or "")[:220], audio=t.get("audio"))
                b["why"] = (t["failure_reasons"] or [""])[0][:200]
            if len(b["examples"]) < 3 and t["text"] not in b["examples"]:
                b["examples"].append(t["text"])
        return sorted(buckets.values(), key=lambda b: (-b["count"], -b["last"]))[:40]

    days: dict[str, list[dict[str, Any]]] = {}
    for t in counted:
        days.setdefault(time.strftime("%Y-%m-%d", time.localtime(t["t"])), []).append(t)
    wk = [w for w in wakes if not since or w["t"] >= since]
    firsts = sorted(t["first_audio_ms"] for t in counted if t["first_audio_ms"])
    return {
        "since": since,
        "source": source,
        "turns": len(rows),
        "counted": len(counted),
        "success": len(ok),
        "success_rate": rate(counted),
        "outcomes": outcomes,
        "retried": sum(1 for t in counted if t["retried"]),
        "by_day": [{"day": d, "turns": len(v), "success_rate": rate(v)} for d, v in sorted(days.items())][-30:],
        "by_route": group(counted, lambda t: (t["route"] or "unknown").split(":")[0]),
        "by_source": group(rows, lambda t: t["source"] or "unknown"),
        "cant_do": gaps("unsupported"),
        "not_found": gaps("not_found"),
        "errors": gaps("error"),
        "retries": gaps("retried"),
        "wake": {"accepted": sum(1 for w in wk if w.get("ok")), "rejected": sum(1 for w in wk if not w.get("ok"))},
        "median_first_audio_ms": firsts[len(firsts) // 2] if firsts else None,
        "p90_first_audio_ms": firsts[int(len(firsts) * 0.9)] if firsts else None,
        "now": now,
    }


LOG = InteractionLog(None)  # attached by the runtime; stays a no-op under tests unless a path is given


def prune_old(max_age_days: float, extra_dirs: Iterable[Path] = (), patterns: Iterable[str] = ("*",)) -> list[Path]:
    """Retention for the runtime log (see InteractionLog.prune_old); call it periodically from the server."""
    return LOG.prune_old(max_age_days, extra_dirs, patterns)

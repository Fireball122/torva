"""Durable household memory backed by SQLite (data/memory.db)."""

from __future__ import annotations

import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from server.config import config_data_dir

_LOCK = threading.Lock()
_DB_OVERRIDE: Path | None = None
MAX_KEY_CHARS = 80
MAX_VALUE_CHARS = 500
MAX_FORGET_MATCHES = 3


def _like(text: str) -> str:
    """A LIKE pattern for "contains text". Without escaping, "forget %" or "forget _" matched (and deleted) every fact."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def memory_db_path() -> Path:
    """Resolve the memory database path (env override wins)."""
    env = os.environ.get("TORVA_MEMORY_DB")
    if env:
        return Path(env)
    if _DB_OVERRIDE is not None:
        return _DB_OVERRIDE
    return config_data_dir() / "memory.db"


def set_db_path(path: str | Path | None) -> None:
    """Override the memory database path (used by tests)."""
    global _DB_OVERRIDE
    _DB_OVERRIDE = Path(path) if path is not None else None


def _connect() -> sqlite3.Connection:
    path = memory_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """Create the memory table if needed."""
    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS memory (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key TEXT NOT NULL UNIQUE,
                value TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'general',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        conn.commit()


def remember(key: str, value: str, category: str = "general") -> dict[str, Any]:
    """Insert or update a durable fact."""
    clean_key = " ".join(str(key or "").strip().lower().split())
    clean_value = " ".join(str(value or "").strip().split())
    clean_category = " ".join(str(category or "general").strip().lower().split()) or "general"
    if not clean_key or not clean_value:
        raise ValueError("Both key and value are required.")
    if len(clean_key) > MAX_KEY_CHARS or len(clean_value) > MAX_VALUE_CHARS:
        raise ValueError(f"That is too long to remember: keys up to {MAX_KEY_CHARS} characters, values up to {MAX_VALUE_CHARS}.")
    now = time.time()
    with _LOCK:
        init_db()
        with _connect() as conn:
            row = conn.execute("SELECT id, created_at FROM memory WHERE key = ?", (clean_key,)).fetchone()
            if row:
                conn.execute(
                    "UPDATE memory SET value = ?, category = ?, updated_at = ? WHERE key = ?",
                    (clean_value, clean_category, now, clean_key),
                )
                fact_id = int(row["id"])
            else:
                cur = conn.execute(
                    "INSERT INTO memory (key, value, category, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (clean_key, clean_value, clean_category, now, now),
                )
                fact_id = int(cur.lastrowid)
            conn.commit()
    return {
        "id": fact_id,
        "key": clean_key,
        "value": clean_value,
        "category": clean_category,
        "updated_at": now,
    }


def recall(query: str | None = None, category: str | None = None, limit: int = 25) -> list[dict[str, Any]]:
    """Return matching memories, newest first."""
    lim = max(1, min(100, int(limit or 25)))
    clauses: list[str] = []
    params: list[Any] = []
    if query:
        like = _like(str(query).strip().lower())
        clauses.append(
            "(lower(key) LIKE ? ESCAPE '\\' OR lower(value) LIKE ? ESCAPE '\\' OR lower(category) LIKE ? ESCAPE '\\')"
        )
        params.extend([like, like, like])
    if category:
        clauses.append("lower(category) = ?")
        params.append(str(category).strip().lower())
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = f"SELECT id, key, value, category, created_at, updated_at FROM memory{where} ORDER BY updated_at DESC LIMIT ?"
    params.append(lim)
    with _LOCK:
        init_db()
        with _connect() as conn:
            rows = conn.execute(sql, params).fetchall()
    return [dict(row) for row in rows]


def forget(query: str) -> int:
    """Delete a fact by exact key first, then fall back to substring match.

    A substring that matches more than MAX_FORGET_MATCHES facts is refused (ValueError) instead of deleting them all.
    """
    q = " ".join(str(query or "").strip().lower().split())
    if not q:
        return 0
    with _LOCK:
        init_db()
        with _connect() as conn:
            cur = conn.execute("DELETE FROM memory WHERE key = ?", (q,))
            count = int(cur.rowcount or 0)
            if count == 0:
                like = _like(q)
                where = "lower(key) LIKE ? ESCAPE '\\' OR lower(value) LIKE ? ESCAPE '\\'"
                matches = int(conn.execute(f"SELECT count(*) FROM memory WHERE {where}", (like, like)).fetchone()[0])
                if matches > MAX_FORGET_MATCHES:
                    raise ValueError(f"That matches {matches} saved preferences. Tell me which one to forget.")
                cur = conn.execute(f"DELETE FROM memory WHERE {where}", (like, like))
                count = int(cur.rowcount or 0)
            if count == 0 and len(words := re.findall(r"[a-z0-9']+", q)) > 1:
                # "car parked level 3" for the fact car: "parked on level 3". Every word, and only when one fact has them all.
                has_all = [
                    row[0] for row in conn.execute("SELECT key, value FROM memory").fetchall()
                    if set(words) <= set(re.findall(r"[a-z0-9']+", f"{row[0]} {row[1]}".lower().replace("_", " ")))
                ]
                if len(has_all) == 1:
                    count = int(conn.execute("DELETE FROM memory WHERE key = ?", (has_all[0],)).rowcount or 0)
            conn.commit()
    return count


def prompt_context(limit: int = 25) -> str:
    """Compact durable preferences block injected into the LLM system prompt."""
    try:
        facts = recall(limit=limit)
    except Exception:
        return ""
    if not facts:
        return ""
    lines = ["Durable household preferences (use naturally; update with memory tool when asked):"]
    for fact in facts:
        lines.append(f"- {fact['key']}: {fact['value']}")
    return "\n".join(lines)

"""Append-only history log (plan §2 schema: history(id, ts, kind, summary, detail_json)).

Thread-safety: every public helper serializes access to the supplied SQLite connection through a
module-level re-entrant lock, so housekeeping/transfer callbacks running on worker threads can
call `add()` concurrently without interleaving statements on one connection. In the app
(`ui/context.py`) history gets its OWN SQLite connection to the jobs database (WAL), separate from
the connection the TransferService worker writes jobs on, so no two threads ever share one
sqlite3 connection in production. Callers/tests may pass any connection; the table is created
lazily (`no such table` -> ensure_schema -> retry) and eagerly by `ensure_schema()`.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

_LOCK = threading.RLock()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY,
    ts TEXT,
    kind TEXT,
    summary TEXT,
    detail_json TEXT
)
"""


def ensure_schema(conn: sqlite3.Connection) -> sqlite3.Connection:
    """Create the `history` table on `conn` if it does not exist (idempotent)."""
    with _LOCK:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute(_SCHEMA)
        conn.commit()
    return conn


def connect(path) -> sqlite3.Connection:
    """Open a dedicated history connection (WAL + busy_timeout) and ensure the schema."""
    from pathlib import Path

    db_path = Path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=5.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        ensure_schema(conn)
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def _is_missing_table(exc: BaseException) -> bool:
    return "no such table" in str(exc).lower()


def add(conn: sqlite3.Connection, kind: str, summary: str, detail: Any = None) -> int:
    """Append one history row; returns its id. `detail` is stored as JSON in detail_json."""
    ts = datetime.now(timezone.utc).isoformat()
    detail_json = None if detail is None else json.dumps(detail, ensure_ascii=False, default=str)
    with _LOCK:
        for attempt in (0, 1):
            try:
                cur = conn.execute(
                    "INSERT INTO history(ts, kind, summary, detail_json) VALUES(?,?,?,?)",
                    (ts, str(kind), str(summary), detail_json),
                )
                conn.commit()
                return int(cur.lastrowid or 0)
            except sqlite3.OperationalError as exc:
                if attempt == 0 and _is_missing_table(exc):
                    ensure_schema(conn)
                    continue
                raise
    raise RuntimeError("unreachable")


def _row_to_dict(row) -> dict:
    if isinstance(row, sqlite3.Row):
        data = {key: row[key] for key in row.keys()}
    elif isinstance(row, dict):
        data = dict(row)
    else:
        data = {"id": row[0], "ts": row[1], "kind": row[2], "summary": row[3], "detail_json": row[4]}
    raw = data.get("detail_json")
    try:
        data["detail"] = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        data["detail"] = None
    return data


def recent(conn: sqlite3.Connection, limit: int = 50) -> list[dict]:
    """Return up to `limit` most recent rows, newest first (ORDER BY id DESC)."""
    sql = "SELECT id, ts, kind, summary, detail_json FROM history ORDER BY id DESC LIMIT ?"
    with _LOCK:
        for attempt in (0, 1):
            try:
                rows = conn.execute(sql, (int(limit),)).fetchall()
                break
            except sqlite3.OperationalError as exc:
                if attempt == 0 and _is_missing_table(exc):
                    ensure_schema(conn)
                    continue
                raise
    return [_row_to_dict(row) for row in rows]

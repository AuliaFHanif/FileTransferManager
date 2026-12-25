"""Persistent SQLite job queue (plan §2 and §4b E3/E15)."""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from filetransfermanager.core.errors import FileTransferManagerError


JOB_STATES = frozenset({
    "queued", "running", "verifying", "done", "failed", "cancelled",
    "paused", "waiting_device", "skip_present",
})

_ALLOWED = {
    "queued": {"running", "cancelled", "paused", "failed", "waiting_device", "done"},
    "running": {"verifying", "done", "failed", "cancelled", "waiting_device", "paused", "queued"},
    "verifying": {"done", "failed", "cancelled", "waiting_device", "queued", "paused"},
    "waiting_device": {"queued", "cancelled", "failed"},
    "paused": {"queued", "cancelled", "running"},
    "failed": {"queued", "running", "cancelled"},
    "cancelled": {"queued"},
    "done": {"queued"},
    "skip_present": {"queued"},
}


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _init_job_schema(conn):
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS job (
            id INTEGER PRIMARY KEY, direction TEXT, src TEXT, dst TEXT,
            size INTEGER, name TEXT, state TEXT, bytes INTEGER,
            attempts INTEGER, error TEXT, created TEXT, updated TEXT
        )
    """)
    conn.commit()


def connect(path: str | os.PathLike[str]) -> sqlite3.Connection:
    db_path = Path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = None
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0, check_same_thread=False)
        _init_job_schema(conn)
    except sqlite3.DatabaseError as exc:
        if conn:
            conn.close()
        text = str(exc).lower()
        if "locked" in text or "busy" in text:
            raise FileTransferManagerError("db_locked", str(exc), True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        corrupt = db_path.with_name(db_path.name + f".corrupt-{stamp}")
        try:
            db_path.rename(corrupt)
        except OSError:
            pass
        conn = sqlite3.connect(str(db_path), timeout=5.0, check_same_thread=False)
        _init_job_schema(conn)
        raise FileTransferManagerError("db_corrupt", str(exc), True)
    return conn


def enqueue(conn, direction, src, dst, size, name) -> int:
    now = _utcnow()
    cur = conn.execute("""
        INSERT INTO job(direction,src,dst,size,name,state,bytes,attempts,error,created,updated)
        VALUES(?,?,?,?,?,'queued',0,0,'',?,?)
    """, (direction, str(src), str(dst), int(size), str(name), now, now))
    conn.commit()
    return int(cur.lastrowid)


def claim_next(conn):
    """Claim the oldest queued row atomically enough for a single worker."""
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM job WHERE state='queued' ORDER BY id LIMIT 1"
        ).fetchone()
        if row is None:
            conn.commit()
            return None
        now = _utcnow()
        conn.execute("UPDATE job SET state='running',bytes=0,updated=? WHERE id=?",
                     (now, row["id"]))
        conn.commit()
        return conn.execute("SELECT * FROM job WHERE id=?", (row["id"],)).fetchone()
    except sqlite3.OperationalError as exc:
        conn.rollback()
        if "locked" in str(exc).lower():
            raise FileTransferManagerError("db_locked", str(exc), True)
        raise FileTransferManagerError("db_corrupt", str(exc), True)


def set_state(conn, job_id, state, *, bytes=None, error=None, attempts=None, force=False):
    if state not in JOB_STATES:
        raise ValueError(f"unknown job state: {state}")
    row = conn.execute("SELECT state FROM job WHERE id=?", (job_id,)).fetchone()
    if row is None:
        raise KeyError(job_id)
    if not force:
        allowed = _ALLOWED.get(row["state"], set())
        if state not in allowed:
            raise FileTransferManagerError("unknown", f"illegal job transition {row['state']} -> {state}", False)
    parts = ["state=?", "updated=?"]
    values = [state, _utcnow()]
    if bytes is not None:
        parts.append("bytes=?")
        values.append(int(bytes))
    if error is not None:
        parts.append("error=?")
        values.append(str(error))
    if attempts is not None:
        parts.append("attempts=?")
        values.append(int(attempts))
    values.append(job_id)
    conn.execute(f"UPDATE job SET {','.join(parts)} WHERE id=?", values)
    conn.commit()


def retry_job(conn, job_id: int) -> bool:
    row = conn.execute("SELECT state FROM job WHERE id=?", (job_id,)).fetchone()
    if row is None:
        return False
    if row["state"] not in ("failed", "cancelled", "skip_present", "done"):
        return False
    set_state(conn, job_id, "queued", bytes=0, attempts=0, error="", force=True)
    return True


def retry_jobs(conn, ids: Iterable[int]) -> int:
    return sum(1 for job_id in ids if retry_job(conn, job_id))

def requeue(conn, job_ids: Iterable[int] | None = None) -> int:
    ids = list(job_ids) if job_ids is not None else None
    now = _utcnow()
    if ids is None:
        cur = conn.execute("UPDATE job SET state='queued',bytes=0,attempts=0,error='',updated=? WHERE state IN ('paused','waiting_device')", (now,))
        count = cur.rowcount
    else:
        count = 0
        for job_id in ids:
            row = conn.execute("SELECT state FROM job WHERE id=?", (job_id,)).fetchone()
            if row and row["state"] in ("paused", "waiting_device"):
                conn.execute("UPDATE job SET state='queued',bytes=0,attempts=0,error='',updated=? WHERE id=?", (now, job_id))
                count += 1
    conn.commit()
    return count


def pause_all(conn) -> int:
    cur = conn.execute("UPDATE job SET state='paused',updated=? WHERE state='queued'", (_utcnow(),))
    conn.commit()
    return cur.rowcount


def resume_all(conn) -> int:
    cur = conn.execute("UPDATE job SET state='queued',updated=? WHERE state='paused'", (_utcnow(),))
    conn.commit()
    return cur.rowcount


def list_jobs(conn, states=None):
    if states:
        placeholders = ",".join("?" for _ in states)
        return conn.execute(f"SELECT * FROM job WHERE state IN ({placeholders}) ORDER BY id", tuple(states)).fetchall()
    return conn.execute("SELECT * FROM job ORDER BY id").fetchall()


def clear_finished(conn) -> int:
    cur = conn.execute("DELETE FROM job WHERE state IN ('done','failed','cancelled','skip_present')")
    conn.commit()
    return cur.rowcount


def recover(conn, provider=None) -> dict:
    """Crash recovery: promote complete phone→PC staging, clean partials, requeue interrupted jobs."""
    summary = {"promoted": 0, "deleted": 0, "requeued": 0, "kept_waiting": 0}
    rows = conn.execute("SELECT * FROM job WHERE state IN ('running','verifying')").fetchall()
    for row in rows:
        dst = Path(row["dst"])
        staging_root = dst.parent / ".filetransfermanager-tmp"
        candidates = []
        if staging_root.is_dir():
            candidates = list(staging_root.glob("**/*"))
        complete_staging = next((p for p in candidates if p.is_file() and p.name == dst.name and p.stat().st_size == row["size"]), None)
        if row["direction"] == "phone_to_pc" and complete_staging is not None:
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                os.replace(complete_staging, dst)
                summary["promoted"] += 1
                set_state(conn, row["id"], "done", bytes=row["size"], error="recovered_complete_staging", force=True)
            except OSError:
                pass
        elif row["direction"] == "phone_to_pc" and dst.exists():
            try:
                if dst.is_file() and dst.stat().st_size != row["size"]:
                    dst.unlink(); summary["deleted"] += 1
            except OSError:
                pass
        elif row["direction"] == "pc_to_phone" and provider is not None:
            try:
                phone_dir = str(row["dst"])
                name = Path(row["src"]).name
                entries = provider.list_dir(phone_dir)
                found = next((e for e in entries if e.name.casefold() == name.casefold()), None)
                if found and int(found.size) != int(row["size"]):
                    try:
                        provider.delete_on_phone((phone_dir + "\\" if phone_dir else "") + name)
                        summary["deleted"] += 1
                    except FileTransferManagerError:
                        set_state(conn, row["id"], "failed", error="needs_cleanup", force=True)
                        continue
            except FileTransferManagerError:
                pass
        if conn.execute("SELECT state FROM job WHERE id=?", (row["id"],)).fetchone()["state"] != "done":
            set_state(conn, row["id"], "queued", bytes=0, force=True)
            summary["requeued"] += 1
    # Remove orphan staging files/directories after all promoted files are handled.
    seen_roots = set()
    for row in conn.execute("SELECT dst FROM job").fetchall():
        root = Path(row["dst"]).parent / ".filetransfermanager-tmp"
        seen_roots.add(root)
    for root in seen_roots:
        if root.is_dir():
            for child in sorted(root.rglob("*"), reverse=True):
                try:
                    if child.is_file() or child.is_symlink():
                        child.unlink()
                        summary["deleted"] += 1
                    elif child.is_dir():
                        child.rmdir()
                except OSError:
                    pass
            try:
                root.rmdir()
            except OSError:
                pass
    summary["kept_waiting"] = conn.execute("SELECT COUNT(*) FROM job WHERE state='waiting_device'").fetchone()[0]
    conn.commit()
    return summary

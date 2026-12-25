"""SQLite phone inventory and provider scan (plan §2 and §4 rules)."""
from __future__ import annotations

import os
import sqlite3
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

from filetransfermanager.core.errors import FileTransferManagerError
from filetransfermanager.core.models import Class
from filetransfermanager.core.rules import classify, classify_kind, is_n_variant, folder_allowed

_last_conn: sqlite3.Connection | None = None


def init_db(conn: sqlite3.Connection) -> sqlite3.Connection:
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS phone_node (
            rel TEXT PRIMARY KEY, parent TEXT, name TEXT, is_dir INTEGER,
            size INTEGER, mtime TEXT, ext TEXT, kind TEXT, cls TEXT, scan_id INTEGER
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS scan_run (
            id INTEGER PRIMARY KEY, started TEXT, finished TEXT, device TEXT,
            folders INT, files INT, complete INT
        )
    """)
    conn.commit()
    return conn


def connect(path: str | os.PathLike[str]) -> sqlite3.Connection:
    global _last_conn
    db_path = Path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        init_db(conn)
    except sqlite3.DatabaseError as exc:
        if conn is not None:
            conn.close()
        try:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            corrupt = db_path.with_name(db_path.name + f".corrupt-{stamp}")
            db_path.rename(corrupt)
        except OSError:
            pass
        conn = sqlite3.connect(str(db_path), timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            init_db(conn)
        except sqlite3.DatabaseError:
            raise FileTransferManagerError("db_corrupt", str(exc))
    _last_conn = conn
    return conn


def save_scan(conn: sqlite3.Connection, device: str, entries: Iterable,
              *, started: str = "", finished: str = "", complete: bool = True,
              folders: int | None = None, files: int | None = None,
              scan_id: int | None = None) -> int:
    """Replace prior inventory rows and write exactly one scan_run row."""
    now = datetime.now(timezone.utc).isoformat()
    cur = conn.execute("INSERT INTO scan_run(started, finished, device, folders, files, complete) VALUES(?,?,?,?,?,?)",
                       (started or now, finished or now, device,
                        folders if folders is not None else 0,
                        files if files is not None else 0,
                        1 if complete else 0))
    sid = cur.lastrowid if scan_id is None else scan_id
    if scan_id is not None:
        conn.execute("UPDATE scan_run SET finished=?, folders=?, files=?, complete=? WHERE id=?",
                     (finished or now, folders or 0, files or 0, 1 if complete else 0, sid))
    conn.execute("DELETE FROM phone_node")
    folder_count = 0
    file_count = 0
    for entry in entries:
        rel = unicodedata.normalize("NFC", entry[0].replace("/", "\\").strip("\\"))
        parent = rel.rsplit("\\", 1)[0] if "\\" in rel else ""
        name = rel.rsplit("\\", 1)[-1]
        is_dir = int(entry[1])
        size = int(entry[2])
        mtime = str(entry[3] or "")
        ext = str(entry[4] or "")
        kind = str(entry[5] or "")
        cls = str(entry[6])
        conn.execute("INSERT OR REPLACE INTO phone_node(rel,parent,name,is_dir,size,mtime,ext,kind,cls,scan_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                     (rel, parent, name, is_dir, size, mtime, ext, kind, cls, sid))
        if is_dir:
            folder_count += 1
        else:
            file_count += 1
    conn.execute("UPDATE scan_run SET folders=?, files=? WHERE id=?",
                 (folder_count if folders is None else folders,
                  file_count if files is None else files, sid))
    conn.commit()
    return sid


def scan_phone(provider, conn: sqlite3.Connection, device: str,
               progress: Callable[[int, int], None] | None = None,
               cancel=None, scan_subpath: str | None = None) -> int:
    """Walk every directory, classify every node; never gate traversal by class."""
    started_dt = datetime.now(timezone.utc)
    cur = conn.execute("INSERT INTO scan_run(started,finished,device,folders,files,complete) VALUES(?,?,?,?,?,?)",
                       (started_dt.isoformat(), "", device, 0, 0, 0))
    sid = cur.lastrowid
    conn.execute("DELETE FROM phone_node")
    conn.commit()

    entries: list[tuple] = []
    folders = 0
    files = 0
    seen = 0

    def cancelled() -> bool:
        if cancel is None:
            return False
        if hasattr(cancel, "is_set"):
            return bool(cancel.is_set())
        return bool(cancel)

    def walk(rel: str) -> None:
        nonlocal folders, files, seen
        if cancelled():
            return
        # A single retry for transient folder-listing failures (COM timeout / worker reset);
        # fatal device errors propagate immediately. Still unreachable -> UNREADABLE (E17).
        rows = None
        for attempt in range(2):
            try:
                rows = provider.list_dir(rel)
                break
            except FileTransferManagerError as exc:
                if exc.code in ("device_gone", "device_locked", "not_found"):
                    raise
            except Exception:
                pass
            if attempt == 0:
                if cancelled():
                    return
                time.sleep(0.2)
        if rows is None:
            entries.append((rel, 1, 0, "", "", "other", Class.UNREADABLE.value))
            return

        siblings = [(row.name, row.size) for row in rows if not row.is_dir]
        siblings_nfc = [(unicodedata.normalize("NFC", n), s) for n, s in siblings]
        for row in rows:
            if cancelled():
                return
            name = unicodedata.normalize("NFC", row.name)
            child = unicodedata.normalize("NFC", (rel + "\\" if rel else "") + name).replace("/", "\\")
            cls = classify(child, name, row.size, row.is_dir, row.is_hidden)
            if row.is_dir:
                folders += 1
                entries.append((child, 1, 0, row.mtime, "", "other", cls.value))
                walk(child)
            else:
                files += 1
                ext = name.rsplit(".", 1)[-1].lower() if "." in name and not name.startswith(".") else ""
                kind = "other" if not ext else classify_kind(ext)
                if cls == Class.KEEP and is_n_variant(name, siblings_nfc, row.size):
                    cls = Class.DUP_N
                entries.append((child, 0, row.size, row.mtime, ext, kind, cls.value))
            seen += 1
            if progress is not None and seen % 20 == 0:
                progress(seen, 0)

    if hasattr(provider, "begin_scan"):
        provider.begin_scan()
    try:
        subpath = (unicodedata.normalize("NFC", scan_subpath.replace("/", "\\").strip("\\"))
                   if scan_subpath else "")
        walk(subpath)
    except Exception as exc:
        if hasattr(provider, "end_scan"):
            provider.end_scan()
        if isinstance(exc, FileTransferManagerError):
            raise
        raise FileTransferManagerError("unknown", repr(exc), True)
    if hasattr(provider, "end_scan"):
        provider.end_scan()

    if cancelled():
        finished = datetime.now(timezone.utc).isoformat()
        conn.execute("UPDATE scan_run SET finished=?,folders=?,files=?,complete=0 WHERE id=?",
                     (finished, folders, files, sid))
        conn.commit()
        raise FileTransferManagerError("cancelled", "inventory scan cancelled")

    save_scan(conn, device, entries, started=started_dt.isoformat(),
              finished=datetime.now(timezone.utc).isoformat(), complete=True,
              folders=folders, files=files, scan_id=sid)
    if progress is not None:
        progress(seen, seen)
    return sid


def _conn(conn: sqlite3.Connection | None = None) -> sqlite3.Connection:
    if conn is not None:
        return conn
    if _last_conn is None:
        raise FileTransferManagerError("db_corrupt", "no SQLite connection")
    return _last_conn


def children(rel: str = "", conn: sqlite3.Connection | None = None) -> list[sqlite3.Row]:
    rel = unicodedata.normalize("NFC", rel.replace("/", "\\").strip("\\"))
    c = _conn(conn)
    if not rel:
        rows = c.execute("SELECT * FROM phone_node WHERE parent='' ORDER BY is_dir DESC,name COLLATE NOCASE").fetchall()
    else:
        rows = c.execute("SELECT * FROM phone_node WHERE parent=? ORDER BY is_dir DESC,name COLLATE NOCASE", (rel,)).fetchall()
    return rows


def counts_by_cls(conn: sqlite3.Connection | None = None) -> dict[str, int]:
    c = _conn(conn)
    return {r["cls"]: r["n"] for r in c.execute("SELECT cls,COUNT(*) n FROM phone_node GROUP BY cls")}


def keep_stats(conn: sqlite3.Connection | None = None) -> dict[str, int]:
    c = _conn(conn)
    row = c.execute("SELECT COUNT(*) AS folders FROM phone_node WHERE is_dir=1").fetchone()
    row2 = c.execute("SELECT COUNT(*) AS files FROM phone_node WHERE is_dir=0").fetchone()
    return {"folders": int(row["folders"]), "files": int(row2["files"])}


def search(text: str, conn: sqlite3.Connection | None = None) -> list[sqlite3.Row]:
    c = _conn(conn)
    normalized = unicodedata.normalize("NFC", str(text))
    escaped = normalized.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    needle = f"%{escaped}%"
    return c.execute(
        "SELECT * FROM phone_node WHERE name LIKE ? ESCAPE '\\' COLLATE NOCASE "
        "OR ext LIKE ? ESCAPE '\\' COLLATE NOCASE ORDER BY name LIMIT 500",
        (needle, needle),
    ).fetchall()


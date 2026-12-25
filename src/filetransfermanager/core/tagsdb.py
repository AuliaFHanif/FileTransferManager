"""SQLite tag store for AI image tagging: `state_dir\\tags.db` (plan §4, stage T2).

Qt-free. Schema (WAL, one connection per thread — never share a connection between a worker
and the GUI thread):

- ``media_file``       one row per image file in the mirror (identity = NFC phone-relative rel)
- ``content_analysis`` one row per unique image content (keyed by sha256, so identical files
                       are analysed once — D-T9)
- ``user_tag``         user edits layered on top (kind='tag' add/remove, kind='category' add as
                       the single category override); never touched by ``save_analysis`` (D-T6)
- ``tag_skip``         "Don't tag this" rows; ``media_file.status`` is left untouched so
                       un-skipping restores the file's state
- ``tag_run``          one row per tagging run
- ``meta``             schema_version

Effective view: ``effective(conn, rel)`` merges the model analysis linked via
``media_file.sha256`` with the user overrides:
    tags     = model tags + user 'tag' adds - user 'tag' removes (dedupe, model order first)
    category = user category override if present else model category
Only analyses with status 'ok' or 'stale' contribute model fields ('stale' keeps showing old
tags until re-analysed; 'failed' rows contribute nothing).  ``query_images`` / ``search`` /
``counts`` are built on the same merged view; 'gone' files are always hidden.
"""
from __future__ import annotations

import json
import os
import sqlite3
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

from filetransfermanager.core.errors import FileTransferManagerError
from filetransfermanager.core.taxonomy import (
    Analysis,
    CAPTION_MAX_CHARS,
    CATEGORY_KEYS,
    TAG_MAX_COUNT,
    TAXONOMY_VERSION,
    normalize_category,
    normalize_tag,
)

SCHEMA_VERSION = 1

FILE_STATUSES = ("new", "analyzed", "skipped", "failed", "gone")
ANALYSIS_STATUSES = ("ok", "failed", "stale")
RUN_STATES = ("running", "done", "cancelled", "failed", "interrupted")
_RUN_FINISHED_STATES = frozenset({"done", "cancelled", "failed", "interrupted"})
_RUN_FIELDS = frozenset({
    "model", "prompt_version", "options_json", "total", "done", "skipped", "failed",
    "cancelled", "bytes_read", "state", "finished",
})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS media_file (
    rel TEXT PRIMARY KEY,
    size INTEGER,
    mtime REAL,
    ext TEXT,
    width INTEGER,
    height INTEGER,
    sha256 TEXT,
    status TEXT,
    reason TEXT,
    indexed_at TEXT,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS media_file_sha ON media_file(sha256);
CREATE INDEX IF NOT EXISTS media_file_status ON media_file(status);

CREATE TABLE IF NOT EXISTS content_analysis (
    sha256 TEXT PRIMARY KEY,
    category TEXT,
    tags_json TEXT,
    caption TEXT,
    contains_text INTEGER,
    text_kind TEXT,
    confidence REAL,
    model TEXT,
    model_digest TEXT,
    prompt_version INTEGER,
    taxonomy_version INTEGER,
    input_px INTEGER,
    elapsed_ms INTEGER,
    status TEXT,
    error TEXT,
    analyzed_at TEXT,
    last_error TEXT
);

CREATE TABLE IF NOT EXISTS user_tag (
    rel TEXT,
    tag TEXT,
    kind TEXT CHECK(kind IN ('category','tag')),
    op TEXT CHECK(op IN ('add','remove')),
    created TEXT,
    PRIMARY KEY (rel, tag, kind)
);

CREATE TABLE IF NOT EXISTS tag_skip (
    rel TEXT PRIMARY KEY,
    reason TEXT,
    created TEXT
);

CREATE TABLE IF NOT EXISTS tag_run (
    id INTEGER PRIMARY KEY,
    started TEXT,
    finished TEXT,
    state TEXT,
    model TEXT,
    prompt_version INTEGER,
    options_json TEXT,
    total INTEGER,
    done INTEGER,
    skipped INTEGER,
    failed INTEGER,
    cancelled INTEGER,
    bytes_read INTEGER
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


# ---------------------------------------------------------------------------
# Connection / schema
# ---------------------------------------------------------------------------
def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _norm_rel(rel: Any) -> str:
    return unicodedata.normalize("NFC", str(rel or "").replace("/", "\\")).strip("\\")


def _ensure_columns(conn: sqlite3.Connection) -> None:
    """Additive migrations for databases created by an earlier schema revision."""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(content_analysis)")}
    if "last_error" not in columns:
        conn.execute("ALTER TABLE content_analysis ADD COLUMN last_error TEXT")


def init_db(conn: sqlite3.Connection) -> sqlite3.Connection:
    """Create the tag schema (idempotent). WAL + busy_timeout + Row factory."""
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_SCHEMA)
    _ensure_columns(conn)
    conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)", (str(SCHEMA_VERSION),))
    conn.commit()
    return conn


def connect(path: str | os.PathLike[str]) -> sqlite3.Connection:
    """Open tags.db (WAL, busy_timeout, check_same_thread=False).

    A corrupt file is renamed to ``<name>.corrupt-<yyyymmdd-HHMMSS>`` (stale -wal/-shm siblings
    removed), a fresh schema is created, then ``FileTransferManagerError('db_corrupt')`` is raised —
    same pattern as ``jobstore.connect``. A locked database raises ``db_locked``. A path that is
    an existing directory raises ``db_invalid`` and is left untouched (never renamed).
    """
    db_path = Path(path)
    if db_path.is_dir():
        raise FileTransferManagerError("db_invalid", f"tags db path is a directory: {db_path}", False)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0, check_same_thread=False)
        init_db(conn)
    except sqlite3.DatabaseError as exc:
        if conn is not None:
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
        for suffix in ("-wal", "-shm"):
            sidecar = db_path.with_name(db_path.name + suffix)
            try:
                sidecar.unlink()
            except OSError:
                pass
        conn = sqlite3.connect(str(db_path), timeout=5.0, check_same_thread=False)
        try:
            init_db(conn)
            conn.close()
        except sqlite3.DatabaseError:
            pass
        raise FileTransferManagerError("db_corrupt", str(exc), True)
    return conn


# ---------------------------------------------------------------------------
# media_file rows
# ---------------------------------------------------------------------------
def upsert_file(conn, rel, *, size, mtime, ext, width=None, height=None, sha256=None,
                status="new", reason=None, commit: bool = True) -> None:
    """Insert or update one media_file row by NFC rel.

    All mutable fields are written as given (None clears width/height/sha256/reason) so the
    indexer can describe the file's current state; ``indexed_at`` is preserved on update and
    ``updated_at`` is refreshed. ``commit=False`` lets a batch caller commit once per N files
    (the row write itself is still a single atomic statement). Analysis linkage is by sha256
    into ``content_analysis`` and is never touched here.
    """
    key = _norm_rel(rel)
    if not key:
        raise ValueError("rel is required")
    now = _utcnow()
    conn.execute(
        """
        INSERT INTO media_file(rel, size, mtime, ext, width, height, sha256, status, reason,
                               indexed_at, updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(rel) DO UPDATE SET
            size=excluded.size, mtime=excluded.mtime, ext=excluded.ext,
            width=excluded.width, height=excluded.height, sha256=excluded.sha256,
            status=excluded.status, reason=excluded.reason, updated_at=excluded.updated_at
        """,
        (key, int(size), float(mtime), str(ext or "").lower(), width, height,
         sha256 or None, status, reason, now, now),
    )
    if commit:
        conn.commit()


def set_file_status(conn, rel, status, *, reason=None, sha256=None, width=None,
                    height=None, commit: bool = True) -> None:
    """Change a file's status (and optionally dimensions/hash). Raises KeyError if unknown."""
    key = _norm_rel(rel)
    parts = ["status=?", "reason=?", "updated_at=?"]
    values: list[Any] = [status, reason, _utcnow()]
    if sha256 is not None:
        parts.append("sha256=?")
        values.append(sha256)
    if width is not None:
        parts.append("width=?")
        values.append(int(width))
    if height is not None:
        parts.append("height=?")
        values.append(int(height))
    cur = conn.execute(f"UPDATE media_file SET {', '.join(parts)} WHERE rel=?", (*values, key))
    if cur.rowcount == 0:
        raise KeyError(key)
    if commit:
        conn.commit()


def file_row(conn, rel) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM media_file WHERE rel=?", (_norm_rel(rel),)).fetchone()


def files_by_status(conn, status: str) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM media_file WHERE status=? ORDER BY rel", (status,)).fetchall()


def mark_gone_except(conn, rels: Iterable[str]) -> int:
    """Mark every media_file row not in ``rels`` as status='gone' (rows kept). Returns newly gone."""
    keep = {_norm_rel(rel) for rel in rels}
    keep.discard("")
    now = _utcnow()
    with conn:
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS _seen_rel(rel TEXT PRIMARY KEY)")
        conn.execute("DELETE FROM _seen_rel")
        conn.executemany("INSERT OR IGNORE INTO _seen_rel(rel) VALUES(?)", ((rel,) for rel in keep))
        cur = conn.execute(
            "UPDATE media_file SET status='gone', updated_at=? "
            "WHERE status != 'gone' AND rel NOT IN (SELECT rel FROM _seen_rel)",
            (now,),
        )
        gone = cur.rowcount
        conn.execute("DROP TABLE IF EXISTS _seen_rel")
    conn.commit()
    return int(gone)


# ---------------------------------------------------------------------------
# content_analysis (keyed by sha256)
# ---------------------------------------------------------------------------
def analysis_for_sha(conn, sha256) -> sqlite3.Row | None:
    if not sha256:
        return None
    return conn.execute("SELECT * FROM content_analysis WHERE sha256=?", (str(sha256),)).fetchone()


def has_ok_analysis(conn, sha256) -> bool:
    row = analysis_for_sha(conn, sha256)
    return bool(row is not None and row["status"] == "ok")


def has_usable_analysis(conn, sha256) -> bool:
    """True when ``sha256`` has an analysis whose model fields are usable in the effective view:
    status 'ok', or 'stale' (old prompt/model, tags still shown) with a category."""
    return _usable_analysis(analysis_for_sha(conn, sha256)) is not None


def _analysis_fields(analysis: Analysis | dict | None) -> dict[str, Any]:
    """Normalize an Analysis (or dict) into the stored column values.

    Both entry points go through ``Analysis.from_dict(...).to_dict()`` so an ``Analysis``
    instance built by hand is normalized exactly like a parsed one: category key, tags
    (NFC/lower/<=3 words/<=40 chars/dedup/<=12), whitespace-collapsed caption, known
    text_kind, confidence clamped to 0..1.
    """
    if analysis is None:
        return {
            "category": None, "tags_json": "[]", "caption": "",
            "contains_text": None, "text_kind": None, "confidence": 0.0,
        }
    if isinstance(analysis, Analysis):
        data: dict[str, Any] = analysis.to_dict()
    elif isinstance(analysis, dict):
        data = analysis
    else:
        raise TypeError("analysis must be an Analysis, a dict or None")
    normalized = Analysis.from_dict(data).to_dict()
    return {
        "category": normalize_category(normalized["category"]),
        "tags_json": json.dumps([str(tag) for tag in normalized["tags"]], ensure_ascii=False),
        "caption": str(normalized.get("caption") or "")[:CAPTION_MAX_CHARS],
        "contains_text": 1 if normalized.get("contains_text") else 0,
        "text_kind": normalized.get("text_kind") or "none",
        "confidence": float(normalized.get("confidence") or 0.0),
    }


def save_analysis(conn, sha256, analysis: Analysis | dict | None, *, model: str,
                  model_digest: str = "", prompt_version: int, input_px: int | None = None,
                  elapsed_ms: int | None = None, status: str = "ok", error: str | None = None) -> int:
    """Upsert one content_analysis row and (same transaction) relink its files.

    - status='ok': writes the normalized analysis, clears error/last_error, and every
      media_file row with this sha256 whose status is 'new' or 'failed' becomes 'analyzed'
      (reason cleared); already 'analyzed'/'skipped' rows are untouched.
    - status='failed' with a **usable** existing analysis (status ok/stale + category): the
      usable analysis is never destroyed — every analysis column and the ok/stale status stay
      as they are, only ``last_error`` records the failure (strings such as 'timeout'); no
      media_file row changes. Returns 0.
    - status='failed' with no usable existing analysis: writes the blank failed row (error in
      ``error``) and marks 'new'/'failed' files as 'failed' with reason=error. Returns count.
    - status='stale' with analysis=None: keeps every existing column and only flips the status
      to 'stale' (no row is created if the sha has no row yet). With analysis given: full upsert
      with status 'stale'; no file status changes.
    ``user_tag`` / ``tag_skip`` rows are never touched. Returns the number of relinked files.
    """
    sha = str(sha256 or "").strip()
    if not sha:
        raise ValueError("sha256 is required")
    if status not in ANALYSIS_STATUSES:
        raise ValueError(f"unknown analysis status: {status}")
    if analysis is None and status == "ok":
        raise ValueError("analysis is required for status='ok'")
    existing = analysis_for_sha(conn, sha)
    existing_usable = _usable_analysis(existing) is not None
    now = _utcnow()
    linked = 0
    with conn:
        if status == "failed" and existing_usable:
            conn.execute(
                "UPDATE content_analysis SET last_error=? WHERE sha256=?",
                (str(error or "failed"), sha),
            )
            return 0
        if status == "stale" and analysis is None:
            if existing is None:
                return 0
            conn.execute("UPDATE content_analysis SET status='stale' WHERE sha256=?", (sha,))
            return 0
        fields = _analysis_fields(analysis)
        conn.execute(
            """
            INSERT INTO content_analysis(
                sha256, category, tags_json, caption, contains_text, text_kind, confidence,
                model, model_digest, prompt_version, taxonomy_version, input_px, elapsed_ms,
                status, error, analyzed_at, last_error)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)
            ON CONFLICT(sha256) DO UPDATE SET
                category=excluded.category, tags_json=excluded.tags_json,
                caption=excluded.caption, contains_text=excluded.contains_text,
                text_kind=excluded.text_kind, confidence=excluded.confidence,
                model=excluded.model, model_digest=excluded.model_digest,
                prompt_version=excluded.prompt_version, taxonomy_version=excluded.taxonomy_version,
                input_px=excluded.input_px, elapsed_ms=excluded.elapsed_ms,
                status=excluded.status, error=excluded.error, analyzed_at=excluded.analyzed_at,
                last_error=NULL
            """,
            (
                sha, fields["category"], fields["tags_json"], fields["caption"],
                fields["contains_text"], fields["text_kind"], fields["confidence"],
                str(model), str(model_digest or ""), int(prompt_version), int(TAXONOMY_VERSION),
                input_px, elapsed_ms, status, error, now,
            ),
        )
        if status == "ok":
            cur = conn.execute(
                "UPDATE media_file SET status='analyzed', reason=NULL, updated_at=? "
                "WHERE sha256=? AND status IN ('new','failed')",
                (now, sha),
            )
            linked = cur.rowcount
        elif status == "failed":
            cur = conn.execute(
                "UPDATE media_file SET status='failed', reason=?, updated_at=? "
                "WHERE sha256=? AND status IN ('new','failed')",
                (error or "failed", now, sha),
            )
            linked = cur.rowcount
    return int(linked)


def mark_stale(conn, *, model: str | None = None, prompt_version: int | None = None,
               taxonomy_version: int | None = None) -> int:
    """Bump content_analysis rows to status='stale' (invalidation after a prompt/taxonomy/model
    change, plan §4). Rows match when they equal **every** provided filter value (no filter =
    every status='ok' row); already 'stale' and 'failed' rows are left alone and not counted.
    Tags/caption/category are kept, so the effective view keeps showing old tags until the row
    is re-analysed. Returns the number of rows newly marked stale."""
    clauses = ["status='ok'"]
    params: list[Any] = []
    if model is not None:
        clauses.append("model = ?")
        params.append(str(model))
    if prompt_version is not None:
        clauses.append("prompt_version = ?")
        params.append(int(prompt_version))
    if taxonomy_version is not None:
        clauses.append("taxonomy_version = ?")
        params.append(int(taxonomy_version))
    cur = conn.execute(
        f"UPDATE content_analysis SET status='stale' WHERE {' AND '.join(clauses)}", params
    )
    conn.commit()
    return int(cur.rowcount)


def files_needing_analysis(conn, *, include_failed: bool = False) -> list[dict[str, Any]]:
    """Queue for the tagger: one entry per unique content sha256 among media_file rows with
    status='new' (plus 'failed' when ``include_failed``), excluding tag_skip rows.

    Ordering: representative files starting with ``DCIM\\Camera\\`` first, then
    ``DCIM\\Screenshots\\``, then remaining paths, ties by rel (all case-insensitive on the
    folder prefix, rel compared as-is). Each entry is a dict::

        {"sha256", "rel", "files", "size", "mtime", "width", "height", "ext", "status"}

    where ``rel`` is the first file in the order above and ``files`` lists every queued rel of
    that content in the same order. Rows without a sha256 are queued individually keyed by rel.
    """
    statuses = ("new", "failed") if include_failed else ("new",)
    marks = ",".join("?" for _ in statuses)
    rows = conn.execute(
        f"SELECT m.rel, m.sha256, m.size, m.mtime, m.width, m.height, m.ext, m.status "
        f"FROM media_file m WHERE m.status IN ({marks}) "
        f"AND m.rel NOT IN (SELECT rel FROM tag_skip)",
        statuses,
    ).fetchall()
    ordered = sorted(rows, key=lambda r: (_queue_rank(r["rel"]), r["rel"]))
    queue: list[dict[str, Any]] = []
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for row in ordered:
        sha = row["sha256"] or ""
        key = ("sha", sha) if sha else ("rel", row["rel"])
        entry = by_key.get(key)
        if entry is None:
            entry = {
                "sha256": sha,
                "rel": row["rel"],
                "files": [],
                "size": row["size"],
                "mtime": row["mtime"],
                "width": row["width"],
                "height": row["height"],
                "ext": row["ext"],
                "status": row["status"],
            }
            by_key[key] = entry
            queue.append(entry)
        entry["files"].append(row["rel"])
    return queue


def _queue_rank(rel: str) -> int:
    low = str(rel).lower()
    if low.startswith("dcim\\camera\\"):
        return 0
    if low.startswith("dcim\\screenshots\\"):
        return 1
    return 2


def link_files_for_sha(conn, sha256) -> int:
    """Mark 'new'/'failed' files of ``sha256`` as 'analyzed' when an ok analysis exists."""
    sha = str(sha256 or "").strip()
    if not sha or not has_ok_analysis(conn, sha):
        return 0
    cur = conn.execute(
        "UPDATE media_file SET status='analyzed', reason=NULL, updated_at=? "
        "WHERE sha256=? AND status IN ('new','failed')",
        (_utcnow(), sha),
    )
    conn.commit()
    return int(cur.rowcount)


def failed_analysis(conn) -> list[sqlite3.Row]:
    """content_analysis rows whose last attempt failed (for Retry failed / diagnostics)."""
    return conn.execute(
        "SELECT * FROM content_analysis WHERE status='failed' ORDER BY sha256"
    ).fetchall()


# ---------------------------------------------------------------------------
# User edits: user_tag / tag_skip
# ---------------------------------------------------------------------------
def set_user_tag(conn, rel, tag, kind: str = "tag", op: str = "add") -> None:
    """Record one user tag edit (kind='tag', op='add'|'remove') or a category override.

    Tags are normalized with ``taxonomy.normalize_tag`` (invalid tags raise ValueError).
    kind='category' delegates to :func:`set_user_category` (op='add' sets the override,
    op='remove' clears it).
    """
    if kind not in ("tag", "category"):
        raise ValueError(f"unknown user_tag kind: {kind}")
    if op not in ("add", "remove"):
        raise ValueError(f"unknown user_tag op: {op}")
    key = _norm_rel(rel)
    if not key:
        raise ValueError("rel is required")
    if kind == "category":
        set_user_category(conn, key, tag if op == "add" else None)
        return
    norm = normalize_tag(tag)
    if norm is None:
        raise ValueError(f"invalid tag: {tag!r}")
    with conn:
        conn.execute(
            "INSERT INTO user_tag(rel, tag, kind, op, created) VALUES(?,?,?,?,?) "
            "ON CONFLICT(rel, tag, kind) DO UPDATE SET op=excluded.op, created=excluded.created",
            (key, norm, "tag", op, _utcnow()),
        )


def clear_user_tags(conn, rel, kind: str | None = None) -> int:
    """Delete user_tag rows for ``rel`` (optionally only one kind). Returns rows deleted."""
    key = _norm_rel(rel)
    if kind is not None and kind not in ("tag", "category"):
        raise ValueError(f"unknown user_tag kind: {kind}")
    if kind is None:
        cur = conn.execute("DELETE FROM user_tag WHERE rel=?", (key,))
    else:
        cur = conn.execute("DELETE FROM user_tag WHERE rel=? AND kind=?", (key, kind))
    conn.commit()
    return int(cur.rowcount)


def set_user_category(conn, rel, category) -> None:
    """Replace the category override for ``rel`` (normalized via normalize_category); None clears."""
    key = _norm_rel(rel)
    if not key:
        raise ValueError("rel is required")
    with conn:
        conn.execute("DELETE FROM user_tag WHERE rel=? AND kind='category'", (key,))
        if category is not None and str(category).strip() != "":
            conn.execute(
                "INSERT INTO user_tag(rel, tag, kind, op, created) VALUES(?,?, 'category', 'add', ?)",
                (key, normalize_category(str(category)), _utcnow()),
            )


def skip_file(conn, rel, reason: str = "user") -> None:
    """Mark a file "Don't tag" (tag_skip row). media_file.status is deliberately untouched."""
    key = _norm_rel(rel)
    if not key:
        raise ValueError("rel is required")
    conn.execute(
        "INSERT OR REPLACE INTO tag_skip(rel, reason, created) VALUES(?,?,?)",
        (key, str(reason or "user"), _utcnow()),
    )
    conn.commit()


def unskip_file(conn, rel) -> bool:
    cur = conn.execute("DELETE FROM tag_skip WHERE rel=?", (_norm_rel(rel),))
    conn.commit()
    return cur.rowcount > 0


# ---------------------------------------------------------------------------
# Effective view (model analysis + user overrides)
# ---------------------------------------------------------------------------
def _chunks(seq: list, size: int) -> Iterator[list]:
    for start in range(0, len(seq), size):
        yield seq[start:start + size]


def _placeholders(count: int) -> str:
    return ",".join("?" * count)


def _usable_analysis(analysis_row: sqlite3.Row | None) -> sqlite3.Row | None:
    if analysis_row is None:
        return None
    if analysis_row["status"] not in ("ok", "stale"):
        return None
    if not analysis_row["category"]:
        return None
    return analysis_row


def _model_tags(analysis_row: sqlite3.Row | None) -> list[str]:
    if analysis_row is None:
        return []
    try:
        raw = json.loads(analysis_row["tags_json"] or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    tags: list[str] = []
    seen: set[str] = set()
    for item in raw:
        tag = normalize_tag(item)
        if tag and tag not in seen:
            seen.add(tag)
            tags.append(tag)
    return tags[:TAG_MAX_COUNT]


def _build_effective(row: sqlite3.Row, analysis_row: sqlite3.Row | None,
                     user_rows: Iterable[sqlite3.Row], skipped: bool) -> dict[str, Any]:
    usable = _usable_analysis(analysis_row)
    tags_add: list[str] = []
    tags_remove: set[str] = set()
    category_override: str | None = None
    for u in user_rows:
        if u["kind"] == "tag":
            if u["op"] == "add":
                tag = normalize_tag(u["tag"])
                if tag:
                    tags_add.append(tag)
            else:
                tags_remove.add(u["tag"])
        elif u["kind"] == "category" and u["op"] == "add":
            if category_override is None:
                category_override = normalize_category(u["tag"])

    tags: list[str] = []
    seen: set[str] = set()
    for tag in _model_tags(usable):
        if tag not in tags_remove and tag not in seen:
            seen.add(tag)
            tags.append(tag)
    for tag in tags_add:
        if tag not in tags_remove and tag not in seen:
            seen.add(tag)
            tags.append(tag)

    model_category = usable["category"] if usable is not None else None
    category = category_override if category_override else model_category
    rel = row["rel"]
    return {
        "rel": rel,
        "name": rel.rsplit("\\", 1)[-1],
        "size": row["size"],
        "mtime": row["mtime"],
        "ext": row["ext"],
        "width": row["width"],
        "height": row["height"],
        "sha256": row["sha256"],
        "status": row["status"],
        "reason": row["reason"],
        "category": category,
        "model_category": model_category,
        "tags": tags,
        "caption": (usable["caption"] or "") if usable is not None else "",
        "contains_text": bool(usable["contains_text"]) if usable is not None else None,
        "text_kind": (usable["text_kind"] or "none") if usable is not None else None,
        "confidence": float(usable["confidence"] or 0.0) if usable is not None else None,
        "model": analysis_row["model"] if analysis_row is not None else None,
        "prompt_version": analysis_row["prompt_version"] if analysis_row is not None else None,
        "analysis_status": analysis_row["status"] if analysis_row is not None else None,
        "last_error": analysis_row["last_error"] if analysis_row is not None else None,
        "tag_skipped": bool(skipped),
    }


def _effective_rows(conn, rels: Iterable[str] | None = None) -> list[dict[str, Any]]:
    """Effective dicts ordered by rel. ``rels=None`` = all non-gone files; a rel list looks up
    exactly those rels (including 'gone' rows)."""
    if rels is None:
        file_rows = conn.execute(
            "SELECT * FROM media_file WHERE status != 'gone' ORDER BY rel"
        ).fetchall()
    else:
        wanted = sorted({rel for rel in (_norm_rel(w) for w in rels) if rel})
        file_rows = []
        for chunk in _chunks(wanted, 400):
            file_rows.extend(conn.execute(
                f"SELECT * FROM media_file WHERE rel IN ({_placeholders(len(chunk))}) ORDER BY rel",
                chunk,
            ).fetchall())
        file_rows.sort(key=lambda r: r["rel"])
    if not file_rows:
        return []

    shas = sorted({r["sha256"] for r in file_rows if r["sha256"]})
    analyses: dict[str, sqlite3.Row] = {}
    for chunk in _chunks(shas, 400):
        for row in conn.execute(
            f"SELECT * FROM content_analysis WHERE sha256 IN ({_placeholders(len(chunk))})", chunk
        ):
            analyses[row["sha256"]] = row

    rel_order = sorted(r["rel"] for r in file_rows)
    user_map: dict[str, list[sqlite3.Row]] = {}
    skipped: set[str] = set()
    for chunk in _chunks(rel_order, 400):
        for row in conn.execute(
            f"SELECT rel, tag, kind, op FROM user_tag WHERE rel IN ({_placeholders(len(chunk))}) ORDER BY rel, kind, tag",
            chunk,
        ):
            user_map.setdefault(row["rel"], []).append(row)
        for row in conn.execute(
            f"SELECT rel FROM tag_skip WHERE rel IN ({_placeholders(len(chunk))})", chunk
        ):
            skipped.add(row["rel"])

    out: list[dict[str, Any]] = []
    for row in file_rows:
        analysis_row = analyses.get(row["sha256"]) if row["sha256"] else None
        out.append(_build_effective(row, analysis_row, user_map.get(row["rel"], ()),
                                    row["rel"] in skipped))
    return out


def effective(conn, rel) -> dict[str, Any] | None:
    """Merged view for one file, or None when the rel is not indexed."""
    key = _norm_rel(rel)
    if not key:
        return None
    rows = _effective_rows(conn, [key])
    return rows[0] if rows else None


# ---------------------------------------------------------------------------
# Queries / counts for the UI
# ---------------------------------------------------------------------------
def _matches_text(item: dict[str, Any], needle_cf: str) -> bool:
    """Literal (LIKE-wildcard-safe) NFC-normalized, case-folded substring match on
    name / effective tags / caption / effective category."""
    haystack = [item["name"] or "", item["category"] or "", item["caption"] or ""]
    haystack.extend(item["tags"] or [])
    return any(needle_cf in unicodedata.normalize("NFC", text or "").casefold() for text in haystack)


def query_images(conn, *, status: str | None = None, category: str | None = None,
                 tag: str | None = None, text: str | None = None,
                 include_skipped: bool = False, limit: int | None = None) -> list[dict[str, Any]]:
    """Effective rows for the Library grid, ordered by rel.

    - status: media_file.status filter ('new'|'analyzed'|'skipped'|'failed')
    - category: effective category; accepts a key, alias or display name (normalized via
      ``taxonomy.normalize_category``, so 'Food & Drink' == 'food'; unknown values behave like
      'other')
    - tag: effective tag (normalized); invalid tag matches nothing
    - text: literal, NFC-normalized, case-folded substring on name / effective tags / caption /
      category (wildcards '%' '_' are ordinary characters; Unicode case folding applies here)
    - include_skipped: include files marked "Don't tag" (tag_skip). Rule-skipped files
      (status='skipped') are controlled by the status filter instead.
    'gone' rows are always excluded. Deterministic order: rel.
    """
    if limit is not None and limit <= 0:
        return []
    cat_filter = (normalize_category(category)
                  if isinstance(category, str) and category.strip() else None)
    tag_filter: str | None = None
    if tag is not None:
        tag_filter = normalize_tag(tag)
        if tag_filter is None:
            return []
    needle_cf = (unicodedata.normalize("NFC", str(text)).strip().casefold()
                 if text is not None and str(text).strip() else None)

    out: list[dict[str, Any]] = []
    for item in _effective_rows(conn):
        if status is not None and item["status"] != status:
            continue
        if not include_skipped and item["tag_skipped"]:
            continue
        if cat_filter is not None and (item["category"] or "") != cat_filter:
            continue
        if tag_filter is not None and tag_filter not in item["tags"]:
            continue
        if needle_cf is not None and not _matches_text(item, needle_cf):
            continue
        out.append(item)
        if limit is not None and len(out) >= limit:
            break
    return out


def like_escape(text: str) -> str:
    """Escape LIKE wildcards (\\ % _) with backslash — same convention as inventory.search."""
    normalized = unicodedata.normalize("NFC", str(text))
    return normalized.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# Effective tags as a SQL derived table (model tags UNION user adds EXCEPT user removes).
# The json_each argument is guarded with json_valid/json_type so a malformed tags_json row
# (external corruption / hand-migrated row) can never raise "malformed JSON" inside search();
# only JSON text values count as tags (non-string array entries are ignored, like _model_tags).
_EFFECTIVE_TAGS_SQL = """
    SELECT m2.rel AS rel, je.value AS tag
      FROM media_file m2
      JOIN content_analysis a2 ON a2.sha256 = m2.sha256
      JOIN json_each(CASE WHEN json_valid(a2.tags_json) AND json_type(a2.tags_json) = 'array'
                          THEN a2.tags_json ELSE '[]' END) je
     WHERE a2.status IN ('ok','stale') AND a2.category IS NOT NULL AND a2.category != ''
       AND json_valid(a2.tags_json) AND json_type(a2.tags_json) = 'array'
       AND je.type = 'text'
    UNION
    SELECT rel, tag FROM user_tag WHERE kind = 'tag' AND op = 'add'
    EXCEPT
    SELECT rel, tag FROM user_tag WHERE kind = 'tag' AND op = 'remove'
"""

# Effective category: user category override if present, else usable model category.
_EFFECTIVE_CATEGORY_SQL = """
    COALESCE(
        (SELECT u.tag FROM user_tag u
          WHERE u.rel = m.rel AND u.kind = 'category' AND u.op = 'add' LIMIT 1),
        CASE WHEN a.status IN ('ok','stale') AND a.category IS NOT NULL AND a.category != ''
             THEN a.category ELSE NULL END
    )
"""


def search(conn, text: str, *, tag: str | None = None, cat: str | None = None,
           limit: int = 100) -> list[dict[str, Any]]:
    """Free-text search over the effective view using SQL LIKE ... ESCAPE '\\' (wildcards in
    the query are literal), matching file name (basename), effective tags, caption and
    effective category. Optional exact ``tag`` (normalized) and ``cat`` (key / alias / display
    name via ``normalize_category``) filters. Non-gone rows only (tag_skip rows are included
    here — searching should still find "Don't tag" files). Returns effective dicts ordered by
    rel, capped at ``limit``.

    Known limit: SQLite's LIKE folds case for ASCII characters only, so a non-ASCII case
    difference (e.g. 'CAFÉ' vs 'café') does not match here; ``query_images(text=...)`` does
    Unicode case folding in Python.
    """
    if limit is not None and limit <= 0:
        return []
    needle = f"%{like_escape(text or '')}%"
    where = ["m.status != 'gone'"]
    params: list[Any] = []
    basename_expr = "substr(m.rel, length(rtrim(m.rel, replace(m.rel, '\\', ''))) + 1)"
    where.append(
        "("
        f"{basename_expr} LIKE ? ESCAPE '\\'"
        " OR COALESCE(a.caption, '') LIKE ? ESCAPE '\\'"
        f" OR COALESCE({_EFFECTIVE_CATEGORY_SQL}, '') LIKE ? ESCAPE '\\'"
        f" OR EXISTS (SELECT 1 FROM ({_EFFECTIVE_TAGS_SQL}) et WHERE et.rel = m.rel AND et.tag LIKE ? ESCAPE '\\')"
        ")"
    )
    params.extend([needle, needle, needle, needle])
    if tag is not None:
        tag_filter = normalize_tag(tag)
        if tag_filter is None:
            return []
        where.append(
            f"EXISTS (SELECT 1 FROM ({_EFFECTIVE_TAGS_SQL}) et WHERE et.rel = m.rel AND et.tag = ?)"
        )
        params.append(tag_filter)
    if cat is not None and str(cat).strip():
        where.append(f"({_EFFECTIVE_CATEGORY_SQL}) = ?")
        params.append(normalize_category(str(cat)))
    sql = (
        "SELECT m.rel AS rel FROM media_file m "
        "LEFT JOIN content_analysis a ON a.sha256 = m.sha256 "
        f"WHERE {' AND '.join(where)} ORDER BY m.rel"
    )
    if limit is not None:
        sql += " LIMIT ?"
        params.append(int(limit))
    rels = [row["rel"] for row in conn.execute(sql, params).fetchall()]
    by_rel = {item["rel"]: item for item in _effective_rows(conn, rels)}
    return [by_rel[rel] for rel in rels if rel in by_rel]


def counts(conn) -> dict[str, Any]:
    """Sidebar counts over non-gone files. "Don't tag" (tag_skip) rows are separated out so
    the sidebar does not double-count them:

    - files_total: every indexed image file not 'gone' (includes rule-skipped rows)
    - images: eligible images = non-gone, status != 'skipped' (rule-skipped excluded)
    - tag_skip_count: eligible images marked "Don't tag" (tag_skip); never in tagged/untagged
    - tagged: eligible analyzed images NOT tag-skipped (status='analyzed')
    - untagged: eligible new/failed images NOT tag-skipped (status in ('new','failed'))
    - skipped: rule-skipped rows (status='skipped')
    - by_category: effective category (user override else model) over eligible, non-tag_skip
      rows that have a category (untagged rows without an override are not counted)

    Invariants: images == tagged + untagged + tag_skip_count; files_total == images + skipped.
    """
    rows = conn.execute("SELECT rel, status, sha256 FROM media_file WHERE status != 'gone'").fetchall()
    analyses: dict[str, sqlite3.Row] = {}
    for row in conn.execute("SELECT * FROM content_analysis"):
        analyses[row["sha256"]] = row
    overrides = {
        row["rel"]: row["tag"]
        for row in conn.execute("SELECT rel, tag FROM user_tag WHERE kind='category' AND op='add'")
    }
    tag_skipped = {row["rel"] for row in conn.execute("SELECT rel FROM tag_skip")}
    files_total = len(rows)
    tagged = untagged = skipped = tag_skip_count = 0
    by_category: dict[str, int] = {}
    for row in rows:
        status = row["status"]
        if status == "skipped":
            skipped += 1
            continue
        if row["rel"] in tag_skipped:
            tag_skip_count += 1
            continue
        if status == "analyzed":
            tagged += 1
        elif status in ("new", "failed"):
            untagged += 1
        category = overrides.get(row["rel"])
        if category is None:
            usable = _usable_analysis(analyses.get(row["sha256"]))
            category = usable["category"] if usable is not None else None
        if category:
            by_category[category] = by_category.get(category, 0) + 1
    ordered = {key: by_category[key] for key in CATEGORY_KEYS if key in by_category}
    for key in sorted(set(by_category) - set(ordered)):
        ordered[key] = by_category[key]
    return {
        "files_total": files_total,
        "images": tagged + untagged + tag_skip_count,
        "tagged": tagged,
        "untagged": untagged,
        "skipped": skipped,
        "by_category": ordered,
        "tag_skip_count": tag_skip_count,
    }


# ---------------------------------------------------------------------------
# Runs (tag_run)
# ---------------------------------------------------------------------------
def start_run(conn, *, model: str, prompt_version: int, options_json: str = "{}", total: int = 0) -> int:
    cur = conn.execute(
        "INSERT INTO tag_run(started, finished, state, model, prompt_version, options_json, "
        "total, done, skipped, failed, cancelled, bytes_read) "
        "VALUES(?, NULL, 'running', ?, ?, ?, ?, 0, 0, 0, 0, 0)",
        (_utcnow(), str(model), int(prompt_version), options_json, int(total)),
    )
    conn.commit()
    return int(cur.lastrowid)


def update_run(conn, run_id, **fields) -> None:
    """Update whitelisted tag_run columns (done/skipped/failed/cancelled/bytes_read/state/
    total/finished/model/prompt_version/options_json). Unknown columns raise ValueError."""
    if not fields:
        return
    unknown = sorted(set(fields) - _RUN_FIELDS)
    if unknown:
        raise ValueError(f"unknown tag_run field(s): {unknown}")
    parts = [f"{name}=?" for name in fields]
    values = list(fields.values())
    cur = conn.execute(f"UPDATE tag_run SET {', '.join(parts)} WHERE id=?", (*values, int(run_id)))
    if cur.rowcount == 0:
        raise KeyError(run_id)
    conn.commit()


def finish_run(conn, run_id, state: str) -> None:
    if state not in _RUN_FINISHED_STATES:
        raise ValueError(f"unknown finished run state: {state}")
    cur = conn.execute(
        "UPDATE tag_run SET state=?, finished=? WHERE id=?", (state, _utcnow(), int(run_id))
    )
    if cur.rowcount == 0:
        raise KeyError(run_id)
    conn.commit()


def run_row(conn, run_id) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM tag_run WHERE id=?", (int(run_id),)).fetchone()


def mark_interrupted_runs(conn) -> int:
    """Promote every tag_run row still marked 'running' to 'interrupted' (called on startup)."""
    cur = conn.execute(
        "UPDATE tag_run SET state='interrupted', finished=? WHERE state='running'", (_utcnow(),)
    )
    conn.commit()
    return int(cur.rowcount)

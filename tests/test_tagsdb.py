"""Stage T2: tags.db schema, media_file/content_analysis CRUD, effective view with user
overrides, sidebar counts, query/search (LIKE escaping), runs, corrupt-DB recovery."""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

import pytest

from filetransfermanager.core import tagsdb
from filetransfermanager.core.errors import FileTransferManagerError
from filetransfermanager.core.taxonomy import Analysis

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def conn(tmp_path):
    connection = tagsdb.connect(tmp_path / "tags.db")
    yield connection
    connection.close()


def add_file(conn, rel, *, size=1000, mtime=1700000000.0, ext="jpg", sha256=None,
             status="new", reason=None, width=640, height=480):
    tagsdb.upsert_file(conn, rel, size=size, mtime=mtime, ext=ext, width=width,
                       height=height, sha256=sha256, status=status, reason=reason)


def make_analysis(category="documents", tags=("id", "ktp"), caption="Indonesian ID card",
                  contains_text=True, text_kind="id", confidence=0.9):
    return Analysis(category=category, tags=tuple(tags), caption=caption,
                    contains_text=contains_text, text_kind=text_kind, confidence=confidence)


def add_analyzed(conn, rel, sha, *, model="qwen3vl-4b", **analysis_kw):
    add_file(conn, rel, sha256=sha)
    tagsdb.save_analysis(conn, sha, make_analysis(**analysis_kw), model=model,
                         prompt_version=1, input_px=640, elapsed_ms=1000)


def _is_iso_z(value: str) -> bool:
    return isinstance(value, str) and value.endswith("Z") and "T" in value


# ---------------------------------------------------------------------------
# Schema / connection
# ---------------------------------------------------------------------------
def test_connect_creates_schema_indexes_wal_and_is_cross_thread_usable(tmp_path):
    path = tmp_path / "tags.db"
    conn = tagsdb.connect(path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"media_file", "content_analysis", "user_tag", "tag_skip", "tag_run", "meta"} <= tables
        indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert {"media_file_sha", "media_file_status"} <= indexes
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert int(conn.execute("PRAGMA busy_timeout").fetchone()[0]) == 5000
        assert conn.row_factory is sqlite3.Row
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "1"
        # columns per plan §4
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(media_file)")]
        assert cols == ["rel", "size", "mtime", "ext", "width", "height", "sha256", "status", "reason",
                        "indexed_at", "updated_at"]
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(content_analysis)")]
        assert cols == ["sha256", "category", "tags_json", "caption", "contains_text", "text_kind",
                        "confidence", "model", "model_digest", "prompt_version", "taxonomy_version",
                        "input_px", "elapsed_ms", "status", "error", "analyzed_at", "last_error"]
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(user_tag)")]
        assert cols == ["rel", "tag", "kind", "op", "created"]
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(tag_skip)")]
        assert cols == ["rel", "reason", "created"]
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(tag_run)")]
        assert cols == ["id", "started", "finished", "state", "model", "prompt_version",
                        "options_json", "total", "done", "skipped", "failed", "cancelled",
                        "bytes_read"]
        # connecting again is idempotent (IF NOT EXISTS) and does not wipe rows
        add_file(conn, "DCIM\\Camera\\a.jpg", sha256="s1")
    finally:
        conn.close()
    again = tagsdb.connect(path)
    try:
        assert tagsdb.file_row(again, "DCIM\\Camera\\a.jpg")["sha256"] == "s1"
        # check_same_thread=False: the same connection works from another thread
        result = {}

        def worker():
            result["n"] = again.execute("SELECT COUNT(*) FROM media_file").fetchone()[0]

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(5)
        assert result["n"] == 1
    finally:
        again.close()


def test_corrupt_db_is_renamed_then_recreated(tmp_path):
    path = tmp_path / "tags.db"
    path.write_bytes(b"not sqlite\x00garbage")
    with pytest.raises(FileTransferManagerError) as exc:
        tagsdb.connect(path)
    assert exc.value.code == "db_corrupt"
    corrupt = list(tmp_path.glob("tags.db.corrupt-*"))
    assert len(corrupt) == 1
    assert corrupt[0].read_bytes() == b"not sqlite\x00garbage"
    # a fresh, usable database exists at the original path
    fresh = tagsdb.connect(path)
    try:
        assert fresh.execute("SELECT COUNT(*) FROM media_file").fetchone()[0] == 0
        assert fresh.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "1"
    finally:
        fresh.close()


# ---------------------------------------------------------------------------
# media_file
# ---------------------------------------------------------------------------
def test_upsert_file_insert_update_idempotent_and_preserves_indexed_at(conn):
    add_file(conn, "DCIM\\Camera\\a.jpg", size=100, mtime=1700000000.5, sha256="aa", width=10, height=20)
    row = tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")
    assert row["size"] == 100 and row["mtime"] == 1700000000.5
    assert row["ext"] == "jpg" and row["width"] == 10 and row["height"] == 20
    assert row["sha256"] == "aa" and row["status"] == "new" and row["reason"] is None
    assert _is_iso_z(row["indexed_at"]) and _is_iso_z(row["updated_at"])
    first_indexed = row["indexed_at"]

    # upsert again with changed fields -> one row, fields updated, indexed_at preserved
    add_file(conn, "DCIM\\Camera\\a.jpg", size=200, mtime=1700000100.0, sha256="bb", width=30, height=40)
    assert conn.execute("SELECT COUNT(*) FROM media_file").fetchone()[0] == 1
    row = tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")
    assert row["size"] == 200 and row["mtime"] == 1700000100.0
    assert row["sha256"] == "bb" and row["width"] == 30 and row["height"] == 40
    assert row["indexed_at"] == first_indexed

    # identical upsert is idempotent
    add_file(conn, "DCIM\\Camera\\a.jpg", size=200, mtime=1700000100.0, sha256="bb", width=30, height=40)
    assert conn.execute("SELECT COUNT(*) FROM media_file").fetchone()[0] == 1

    # rel is NFC-normalized and slashes become backslashes; ext is lowercased
    tagsdb.upsert_file(conn, "DCIM/Camera/cafe\u0301.JPG", size=1, mtime=1.0, ext="JPG")
    assert tagsdb.file_row(conn, "DCIM\\Camera\\caf\u00e9.JPG")["ext"] == "jpg"
    assert tagsdb.file_row(conn, "DCIM/Camera/cafe\u0301.JPG") is not None
    assert tagsdb.file_row(conn, "DCIM\\Camera\\caf\u00e9.jpg") is None  # test's plain 'e' differs from é


def test_upsert_file_rejects_empty_rel_and_none_clears_optional_fields(conn):
    with pytest.raises(ValueError):
        add_file(conn, "")
    add_file(conn, "DCIM\\Camera\\a.jpg", sha256="aa", width=10, height=20)
    # explicit None clears sha/width/height (used when a file becomes skipped)
    tagsdb.upsert_file(conn, "DCIM\\Camera\\a.jpg", size=10, mtime=1.0, ext="jpg",
                       status="skipped", reason="small")
    row = tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")
    assert row["sha256"] is None and row["width"] is None and row["height"] is None
    assert row["status"] == "skipped" and row["reason"] == "small"


def test_set_file_status_file_row_and_files_by_status(conn):
    add_file(conn, "DCIM\\Camera\\b.jpg", status="new")
    add_file(conn, "DCIM\\Camera\\a.jpg", status="new")
    assert tagsdb.file_row(conn, "DCIM\\Camera\\missing.jpg") is None
    tagsdb.set_file_status(conn, "DCIM\\Camera\\a.jpg", "failed", reason="invalid_json",
                           sha256="abc", width=11, height=22)
    row = tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")
    assert row["status"] == "failed" and row["reason"] == "invalid_json"
    assert row["sha256"] == "abc" and row["width"] == 11 and row["height"] == 22
    # reason is written as given (None clears it)
    tagsdb.set_file_status(conn, "DCIM\\Camera\\a.jpg", "analyzed")
    row = tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")
    assert row["status"] == "analyzed" and row["reason"] is None
    assert row["sha256"] == "abc" and row["width"] == 11 and row["height"] == 22
    assert [r["rel"] for r in tagsdb.files_by_status(conn, "new")] == ["DCIM\\Camera\\b.jpg"]
    assert [r["rel"] for r in tagsdb.files_by_status(conn, "analyzed")] == ["DCIM\\Camera\\a.jpg"]
    assert tagsdb.files_by_status(conn, "gone") == []
    with pytest.raises(KeyError):
        tagsdb.set_file_status(conn, "DCIM\\Camera\\missing.jpg", "analyzed")


def test_mark_gone_except(conn):
    add_file(conn, "DCIM\\A.jpg")
    add_file(conn, "DCIM\\B.jpg")
    add_file(conn, "DCIM\\C.jpg", status="gone")
    assert tagsdb.mark_gone_except(conn, ["DCIM\\A.jpg"]) == 1
    assert tagsdb.file_row(conn, "DCIM\\A.jpg")["status"] == "new"
    assert tagsdb.file_row(conn, "DCIM\\B.jpg")["status"] == "gone"
    assert tagsdb.file_row(conn, "DCIM\\C.jpg")["status"] == "gone"  # already gone: not re-counted
    # rows are kept, not deleted
    assert conn.execute("SELECT COUNT(*) FROM media_file").fetchone()[0] == 3
    # empty keep-list marks everything gone; only the change is counted
    assert tagsdb.mark_gone_except(conn, []) == 1
    assert {r["status"] for r in conn.execute("SELECT status FROM media_file")} == {"gone"}
    assert tagsdb.mark_gone_except(conn, []) == 0
    # NFC-normalized matching
    add_file(conn, "DCIM\\Caf\u00e9.jpg")
    assert tagsdb.mark_gone_except(conn, ["DCIM\\Cafe\u0301.jpg"]) == 0
    assert tagsdb.file_row(conn, "DCIM\\Caf\u00e9.jpg")["status"] == "new"


# ---------------------------------------------------------------------------
# content_analysis
# ---------------------------------------------------------------------------
def test_save_analysis_fields_and_links_all_same_sha_files(conn):
    add_file(conn, "DCIM\\Camera\\a.jpg", sha256="shaA", status="new")
    add_file(conn, "DCIM\\Camera\\a_copy.jpg", sha256="shaA", status="failed", reason="timeout")
    add_file(conn, "DCIM\\Camera\\skip.jpg", sha256="shaA", status="skipped", reason="small")
    add_file(conn, "Pictures\\Screenshots\\b.png", sha256="shaB", status="new")

    assert tagsdb.analysis_for_sha(conn, "shaA") is None
    assert tagsdb.analysis_for_sha(conn, "") is None
    assert tagsdb.analysis_for_sha(conn, None) is None

    analysis = make_analysis(category="documents", tags=("id", "ktp", "indonesia"),
                             caption="Indonesian ID card", contains_text=True, text_kind="id",
                             confidence=0.98)
    linked = tagsdb.save_analysis(conn, "shaA", analysis, model="qwen3vl-4b",
                                  model_digest="digest123", prompt_version=1, input_px=640,
                                  elapsed_ms=1050)
    assert linked == 2  # 'new' + 'failed' rows; skipped untouched

    row = tagsdb.analysis_for_sha(conn, "shaA")
    assert row["category"] == "documents"
    assert json.loads(row["tags_json"]) == ["id", "ktp", "indonesia"]
    assert row["caption"] == "Indonesian ID card"
    assert row["contains_text"] == 1
    assert row["text_kind"] == "id"
    assert row["confidence"] == 0.98
    assert row["model"] == "qwen3vl-4b" and row["model_digest"] == "digest123"
    assert row["prompt_version"] == 1 and row["taxonomy_version"] == 1
    assert row["input_px"] == 640 and row["elapsed_ms"] == 1050
    assert row["status"] == "ok" and row["error"] is None
    assert _is_iso_z(row["analyzed_at"])

    assert tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["status"] == "analyzed"
    a_copy = tagsdb.file_row(conn, "DCIM\\Camera\\a_copy.jpg")
    assert a_copy["status"] == "analyzed" and a_copy["reason"] is None
    skip = tagsdb.file_row(conn, "DCIM\\Camera\\skip.jpg")
    assert skip["status"] == "skipped" and skip["reason"] == "small"
    assert tagsdb.file_row(conn, "Pictures\\Screenshots\\b.png")["status"] == "new"
    assert tagsdb.analysis_for_sha(conn, "shaB") is None


def test_save_analysis_failed_then_ok_and_validation(conn):
    add_file(conn, "DCIM\\Camera\\bad.jpg", sha256="shaF", status="new")
    linked = tagsdb.save_analysis(conn, "shaF", None, model="qwen3vl-4b", prompt_version=1,
                                  input_px=640, elapsed_ms=120, status="failed", error="invalid_json")
    assert linked == 1
    row = tagsdb.file_row(conn, "DCIM\\Camera\\bad.jpg")
    assert row["status"] == "failed" and row["reason"] == "invalid_json"
    arow = tagsdb.analysis_for_sha(conn, "shaF")
    assert arow["status"] == "failed" and arow["error"] == "invalid_json"
    assert arow["category"] is None
    assert [r["sha256"] for r in tagsdb.failed_analysis(conn)] == ["shaF"]
    assert not tagsdb.has_ok_analysis(conn, "shaF")
    eff = tagsdb.effective(conn, "DCIM\\Camera\\bad.jpg")
    assert eff["category"] is None and eff["model_category"] is None
    assert eff["tags"] == [] and eff["caption"] == ""
    assert eff["contains_text"] is None and eff["text_kind"] is None and eff["confidence"] is None
    assert eff["analysis_status"] == "failed" and eff["model"] == "qwen3vl-4b"

    # retry succeeds -> file becomes analyzed, reason cleared, failed list empty
    linked = tagsdb.save_analysis(conn, "shaF", make_analysis(category="receipts", tags=("invoice",),
                                                              caption="A receipt", contains_text=True,
                                                              text_kind="receipt", confidence=0.8),
                                  model="qwen3vl-4b", prompt_version=1, input_px=640, elapsed_ms=900)
    assert linked == 1
    row = tagsdb.file_row(conn, "DCIM\\Camera\\bad.jpg")
    assert row["status"] == "analyzed" and row["reason"] is None
    assert tagsdb.failed_analysis(conn) == []
    assert tagsdb.has_ok_analysis(conn, "shaF")
    assert tagsdb.effective(conn, "DCIM\\Camera\\bad.jpg")["tags"] == ["invoice"]

    with pytest.raises(ValueError):
        tagsdb.save_analysis(conn, "", make_analysis(), model="m", prompt_version=1)
    with pytest.raises(ValueError):
        tagsdb.save_analysis(conn, "shaF", None, model="m", prompt_version=1, status="ok")
    with pytest.raises(ValueError):
        tagsdb.save_analysis(conn, "shaF", make_analysis(), model="m", prompt_version=1, status="bogus")


def test_failed_reanalysis_keeps_usable_analysis_and_counts_unchanged(conn):
    """H1: an ok (or stale) analysis must survive a failed re-analysis untouched; only the
    failure is recorded (last_error) and the effective view / sidebar counts stay intact."""
    add_analyzed(conn, "DCIM\\Camera\\a.jpg", "shaA", category="documents", tags=("id", "ktp"),
                 caption="Indonesian ID card", contains_text=True, text_kind="id", confidence=0.98)
    add_analyzed(conn, "DCIM\\Camera\\b.jpg", "shaB", category="food", tags=("burger",))
    tagsdb.save_analysis(conn, "shaB", None, model="m2", prompt_version=2, status="stale")
    before_counts = tagsdb.counts(conn)
    assert before_counts["tagged"] == 2 and before_counts["by_category"] == {"documents": 1, "food": 1}
    before_a = tagsdb.effective(conn, "DCIM\\Camera\\a.jpg")
    before_b = tagsdb.effective(conn, "DCIM\\Camera\\b.jpg")

    # ok -> failed re-analysis (e.g. a re-analyze click that times out)
    linked = tagsdb.save_analysis(conn, "shaA", None, model="qwen3vl-4b", prompt_version=1,
                                  elapsed_ms=120000, status="failed", error="timeout")
    assert linked == 0
    row = tagsdb.analysis_for_sha(conn, "shaA")
    assert row["status"] == "ok"
    assert row["category"] == "documents"
    assert json.loads(row["tags_json"]) == ["id", "ktp"]
    assert row["caption"] == "Indonesian ID card"
    assert row["contains_text"] == 1 and row["text_kind"] == "id" and row["confidence"] == 0.98
    assert row["model"] == "qwen3vl-4b" and row["prompt_version"] == 1 and row["analyzed_at"]
    assert row["error"] is None and row["last_error"] == "timeout"
    assert tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["status"] == "analyzed"

    eff = tagsdb.effective(conn, "DCIM\\Camera\\a.jpg")
    assert eff["category"] == "documents" and eff["tags"] == ["id", "ktp"]
    assert eff["caption"] == "Indonesian ID card" and eff["analysis_status"] == "ok"
    assert eff["last_error"] == "timeout"
    assert eff["confidence"] == 0.98 and eff["text_kind"] == "id"
    assert tagsdb.counts(conn) == before_counts
    assert tagsdb.counts(conn)["by_category"] == {"documents": 1, "food": 1}
    assert tagsdb.failed_analysis(conn) == []      # the ok row is not a failed analysis
    # the effective view before/after differs only in last_error
    assert {k: v for k, v in eff.items() if k != "last_error"} == {
        k: v for k, v in before_a.items() if k != "last_error"}

    # stale -> failed re-analysis keeps the stale analysis (old tags still visible)
    assert tagsdb.save_analysis(conn, "shaB", None, model="m2", prompt_version=2,
                                status="failed", error="invalid_json") == 0
    row_b = tagsdb.analysis_for_sha(conn, "shaB")
    assert row_b["status"] == "stale" and json.loads(row_b["tags_json"]) == ["burger"]
    assert row_b["category"] == "food" and row_b["last_error"] == "invalid_json"
    eff_b = tagsdb.effective(conn, "DCIM\\Camera\\b.jpg")
    assert eff_b["category"] == "food" and eff_b["tags"] == ["burger"]
    assert tagsdb.counts(conn) == before_counts

    # a later successful analysis clears last_error
    tagsdb.save_analysis(conn, "shaA", make_analysis(category="receipts", tags=("receipt",)),
                         model="qwen3vl-4b", prompt_version=1)
    row = tagsdb.analysis_for_sha(conn, "shaA")
    assert row["status"] == "ok" and row["last_error"] is None
    assert row["category"] == "receipts" and row["error"] is None


def test_failed_analysis_without_usable_analysis_still_marks_files_failed(conn):
    """A failed analysis for a sha with no usable analysis is written as a blank failed row and
    the new/failed files are marked failed (unchanged behaviour)."""
    add_file(conn, "DCIM\\Camera\\a.jpg", sha256="shaF", status="new")
    assert tagsdb.save_analysis(conn, "shaF", None, model="m", prompt_version=1,
                                status="failed", error="timeout") == 1
    row = tagsdb.analysis_for_sha(conn, "shaF")
    assert row["status"] == "failed" and row["category"] is None
    assert json.loads(row["tags_json"]) == [] and row["error"] == "timeout"
    assert tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["status"] == "failed"
    assert tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["reason"] == "timeout"
    # a blank row whose category was cleared externally is not "usable": a failed attempt
    # then overwrites it, and a stale-without-category row does not protect the failure either
    conn.execute("UPDATE content_analysis SET status='stale', category=NULL WHERE sha256='shaF'")
    conn.commit()
    tagsdb.save_analysis(conn, "shaF", None, model="m", prompt_version=1,
                         status="failed", error="invalid_json")
    row = tagsdb.analysis_for_sha(conn, "shaF")
    assert row["status"] == "failed" and row["error"] == "invalid_json"


def test_save_analysis_accepts_dict_and_updates_existing_row(conn):
    add_analyzed(conn, "DCIM\\Camera\\a.jpg", "shaA", category="food", tags=("burger",))
    tagsdb.save_analysis(conn, "shaA", {"category": "Food & Drink", "tags": ["Burger", "fries"],
                                        "caption": "Burger  and\nfries", "contains_text": "yes",
                                        "text_kind": "document", "confidence": "0.75"},
                         model="qwen3vl-4b", prompt_version=1, input_px=640, elapsed_ms=5)
    assert conn.execute("SELECT COUNT(*) FROM content_analysis WHERE sha256='shaA'").fetchone()[0] == 1
    row = tagsdb.analysis_for_sha(conn, "shaA")
    assert row["category"] == "food"
    assert json.loads(row["tags_json"]) == ["burger", "fries"]
    assert row["caption"] == "Burger and fries"
    assert row["contains_text"] == 1 and row["confidence"] == 0.75


def test_stale_analysis_keeps_showing_tags_but_no_file_status_change(conn):
    add_analyzed(conn, "DCIM\\Camera\\a.jpg", "shaA", category="food", tags=("burger",))
    tagsdb.save_analysis(conn, "shaA", make_analysis(category="food", tags=("burger",)),
                         model="m2", prompt_version=2, status="stale")
    assert tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["status"] == "analyzed"
    assert not tagsdb.has_ok_analysis(conn, "shaA")
    eff = tagsdb.effective(conn, "DCIM\\Camera\\a.jpg")
    assert eff["tags"] == ["burger"]
    assert eff["category"] == "food"
    assert eff["analysis_status"] == "stale"
    assert eff["prompt_version"] == 2


def test_link_files_for_sha(conn):
    add_file(conn, "DCIM\\Camera\\skip.jpg", sha256="shaL", status="skipped", reason="small")
    tagsdb.save_analysis(conn, "shaL", make_analysis(), model="qwen3vl-4b", prompt_version=1)
    assert tagsdb.file_row(conn, "DCIM\\Camera\\skip.jpg")["status"] == "skipped"
    add_file(conn, "DCIM\\Camera\\new1.jpg", sha256="shaL", status="new")
    add_file(conn, "DCIM\\Camera\\new2.jpg", sha256="shaL", status="failed")
    add_file(conn, "DCIM\\Camera\\other.jpg", sha256="shaOther", status="new")
    assert tagsdb.link_files_for_sha(conn, "shaL") == 2
    assert tagsdb.file_row(conn, "DCIM\\Camera\\new1.jpg")["status"] == "analyzed"
    assert tagsdb.file_row(conn, "DCIM\\Camera\\new2.jpg")["status"] == "analyzed"
    assert tagsdb.file_row(conn, "DCIM\\Camera\\new2.jpg")["reason"] is None
    assert tagsdb.file_row(conn, "DCIM\\Camera\\other.jpg")["status"] == "new"
    assert tagsdb.link_files_for_sha(conn, "shaOther") == 0   # no ok analysis
    assert tagsdb.link_files_for_sha(conn, "") == 0


# ---------------------------------------------------------------------------
# user edits + effective view
# ---------------------------------------------------------------------------
def test_effective_model_tags_plus_adds_minus_removes(conn):
    add_analyzed(conn, "DCIM\\Camera\\a.jpg", "shaA", category="food", tags=("a", "b"),
                 caption="Model caption", contains_text=True, text_kind="document", confidence=0.6)
    tagsdb.set_user_tag(conn, "DCIM\\Camera\\a.jpg", "#Food", op="add")
    tagsdb.set_user_tag(conn, "DCIM\\Camera\\a.jpg", "c", op="add")
    tagsdb.set_user_tag(conn, "DCIM\\Camera\\a.jpg", "a", op="add")      # already a model tag
    tagsdb.set_user_tag(conn, "DCIM\\Camera\\a.jpg", "b", op="remove")
    tagsdb.set_user_tag(conn, "DCIM\\Camera\\a.jpg", "zzz", op="remove")  # not present
    eff = tagsdb.effective(conn, "DCIM\\Camera\\a.jpg")
    assert eff["tags"] == ["a", "c", "food"]          # model order first, deduped, then adds (tag order)
    assert eff["category"] == "food" and eff["model_category"] == "food"
    assert eff["caption"] == "Model caption"
    assert eff["contains_text"] is True and eff["text_kind"] == "document"
    assert eff["confidence"] == 0.6
    assert eff["model"] == "qwen3vl-4b" and eff["prompt_version"] == 1
    assert eff["status"] == "analyzed" and eff["tag_skipped"] is False
    assert eff["rel"] == "DCIM\\Camera\\a.jpg" and eff["name"] == "a.jpg"
    assert eff["sha256"] == "shaA" and eff["width"] == 640 and eff["height"] == 480
    assert eff["size"] == 1000 and eff["ext"] == "jpg"
    # removing a model tag hides it
    tagsdb.set_user_tag(conn, "DCIM\\Camera\\a.jpg", "a", op="remove")
    assert tagsdb.effective(conn, "DCIM\\Camera\\a.jpg")["tags"] == ["c", "food"]

    with pytest.raises(ValueError):
        tagsdb.set_user_tag(conn, "DCIM\\Camera\\a.jpg", "!!!")
    with pytest.raises(ValueError):
        tagsdb.set_user_tag(conn, "DCIM\\Camera\\a.jpg", "ok", kind="bogus")
    with pytest.raises(ValueError):
        tagsdb.set_user_tag(conn, "DCIM\\Camera\\a.jpg", "ok", op="bogus")


def test_effective_for_unanalyzed_and_unknown_rel(conn):
    add_file(conn, "DCIM\\Camera\\u.jpg", status="new")
    eff = tagsdb.effective(conn, "DCIM\\Camera\\u.jpg")
    assert eff["category"] is None and eff["model_category"] is None
    assert eff["tags"] == [] and eff["caption"] == ""
    assert eff["contains_text"] is None and eff["text_kind"] is None and eff["confidence"] is None
    assert eff["model"] is None and eff["prompt_version"] is None and eff["analysis_status"] is None
    assert eff["status"] == "new" and eff["tag_skipped"] is False
    # user overrides apply even without a model analysis
    tagsdb.set_user_tag(conn, "DCIM\\Camera\\u.jpg", "manual")
    tagsdb.set_user_category(conn, "DCIM\\Camera\\u.jpg", "Travel & Places")
    eff = tagsdb.effective(conn, "DCIM\\Camera\\u.jpg")
    assert eff["tags"] == ["manual"] and eff["category"] == "travel" and eff["model_category"] is None
    assert tagsdb.effective(conn, "DCIM\\Camera\\nope.jpg") is None
    assert tagsdb.effective(conn, "") is None


def test_category_override_replaces_and_clears(conn):
    add_analyzed(conn, "DCIM\\Camera\\a.jpg", "shaA", category="documents", tags=("id",))
    tagsdb.set_user_category(conn, "DCIM\\Camera\\a.jpg", "receipts")
    rows = conn.execute("SELECT tag, kind, op FROM user_tag WHERE rel=? AND kind='category'",
                        ("DCIM\\Camera\\a.jpg",)).fetchall()
    assert [(r["tag"], r["kind"], r["op"]) for r in rows] == [("receipts", "category", "add")]
    eff = tagsdb.effective(conn, "DCIM\\Camera\\a.jpg")
    assert eff["category"] == "receipts" and eff["model_category"] == "documents"

    # replacing the override keeps exactly one category row (normalized via alias/display name)
    tagsdb.set_user_category(conn, "DCIM\\Camera\\a.jpg", "Food & Drink")
    rows = conn.execute("SELECT tag FROM user_tag WHERE rel=? AND kind='category'",
                        ("DCIM\\Camera\\a.jpg",)).fetchall()
    assert [r["tag"] for r in rows] == ["food"]
    assert tagsdb.effective(conn, "DCIM\\Camera\\a.jpg")["category"] == "food"

    # clearing restores the model category
    tagsdb.set_user_category(conn, "DCIM\\Camera\\a.jpg", None)
    assert conn.execute("SELECT COUNT(*) FROM user_tag WHERE rel=? AND kind='category'",
                        ("DCIM\\Camera\\a.jpg",)).fetchone()[0] == 0
    eff = tagsdb.effective(conn, "DCIM\\Camera\\a.jpg")
    assert eff["category"] == "documents" and eff["model_category"] == "documents"

    # set_user_tag(kind='category') delegates: op='add' sets/replaces, op='remove' clears
    tagsdb.set_user_tag(conn, "DCIM\\Camera\\a.jpg", "Receipts & Bills", kind="category", op="add")
    assert tagsdb.effective(conn, "DCIM\\Camera\\a.jpg")["category"] == "receipts"
    tagsdb.set_user_tag(conn, "DCIM\\Camera\\a.jpg", "anything", kind="category", op="remove")
    assert tagsdb.effective(conn, "DCIM\\Camera\\a.jpg")["category"] == "documents"
    # unknown category value normalizes to 'other' (validated via normalize_category)
    tagsdb.set_user_category(conn, "DCIM\\Camera\\a.jpg", "banana")
    assert tagsdb.effective(conn, "DCIM\\Camera\\a.jpg")["category"] == "other"


def test_clear_user_tags_by_kind_and_all(conn):
    add_analyzed(conn, "DCIM\\Camera\\a.jpg", "shaA")
    add_analyzed(conn, "DCIM\\Camera\\b.jpg", "shaB")
    tagsdb.set_user_tag(conn, "DCIM\\Camera\\a.jpg", "x")
    tagsdb.set_user_tag(conn, "DCIM\\Camera\\a.jpg", "y")
    tagsdb.set_user_category(conn, "DCIM\\Camera\\a.jpg", "food")
    tagsdb.set_user_tag(conn, "DCIM\\Camera\\b.jpg", "keep")
    assert tagsdb.clear_user_tags(conn, "DCIM\\Camera\\a.jpg", kind="tag") == 2
    eff = tagsdb.effective(conn, "DCIM\\Camera\\a.jpg")
    assert eff["category"] == "food"            # category override untouched
    assert eff["tags"] == ["id", "ktp"]         # model tags remain
    assert tagsdb.clear_user_tags(conn, "DCIM\\Camera\\a.jpg") == 1
    assert tagsdb.effective(conn, "DCIM\\Camera\\a.jpg")["category"] == "documents"
    assert tagsdb.effective(conn, "DCIM\\Camera\\b.jpg")["tags"] == ["id", "ktp", "keep"]
    assert tagsdb.clear_user_tags(conn, "DCIM\\Camera\\missing.jpg") == 0
    with pytest.raises(ValueError):
        tagsdb.clear_user_tags(conn, "DCIM\\Camera\\a.jpg", kind="bogus")


def test_skip_file_and_unskip(conn):
    add_analyzed(conn, "DCIM\\Camera\\a.jpg", "shaA")
    tagsdb.skip_file(conn, "DCIM\\Camera\\a.jpg")
    assert tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["status"] == "analyzed"  # untouched
    eff = tagsdb.effective(conn, "DCIM\\Camera\\a.jpg")
    assert eff["tag_skipped"] is True
    row = conn.execute("SELECT reason, created FROM tag_skip WHERE rel='DCIM\\Camera\\a.jpg'").fetchone()
    assert row["reason"] == "user" and _is_iso_z(row["created"])
    # default query hides it, include_skipped reveals it
    assert tagsdb.query_images(conn) == []
    assert [i["rel"] for i in tagsdb.query_images(conn, include_skipped=True)] == ["DCIM\\Camera\\a.jpg"]
    # status filter is independent of tag_skip
    assert [i["rel"] for i in tagsdb.query_images(conn, status="analyzed", include_skipped=True)] == [
        "DCIM\\Camera\\a.jpg"]
    assert tagsdb.unskip_file(conn, "DCIM\\Camera\\a.jpg") is True
    assert tagsdb.unskip_file(conn, "DCIM\\Camera\\a.jpg") is False
    assert tagsdb.effective(conn, "DCIM\\Camera\\a.jpg")["tag_skipped"] is False
    assert tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["status"] == "analyzed"
    assert [i["rel"] for i in tagsdb.query_images(conn)] == ["DCIM\\Camera\\a.jpg"]
    # reason is stored as passed
    tagsdb.skip_file(conn, "DCIM\\Camera\\a.jpg", reason="low_value")
    assert conn.execute("SELECT reason FROM tag_skip WHERE rel='DCIM\\Camera\\a.jpg'").fetchone()[0] == "low_value"


def test_user_edits_survive_resave_of_model_analysis(conn):
    add_analyzed(conn, "DCIM\\Camera\\a.jpg", "shaA", category="documents", tags=("id", "ktp"))
    tagsdb.set_user_tag(conn, "DCIM\\Camera\\a.jpg", "manual")
    tagsdb.set_user_tag(conn, "DCIM\\Camera\\a.jpg", "id", op="remove")
    tagsdb.set_user_category(conn, "DCIM\\Camera\\a.jpg", "receipts")
    tagsdb.skip_file(conn, "DCIM\\Camera\\a.jpg")
    snapshot_ut = [tuple(r) for r in conn.execute("SELECT rel, tag, kind, op FROM user_tag ORDER BY rel, tag, kind")]
    snapshot_skip = [tuple(r) for r in conn.execute("SELECT rel, reason FROM tag_skip ORDER BY rel")]

    tagsdb.save_analysis(conn, "shaA", make_analysis(category="food", tags=("burger", "fries", "ktp"),
                                                     caption="New caption"),
                         model="qwen3vl-4b-v2", prompt_version=1, input_px=640, elapsed_ms=800)

    assert [tuple(r) for r in conn.execute("SELECT rel, tag, kind, op FROM user_tag ORDER BY rel, tag, kind")] == snapshot_ut
    assert [tuple(r) for r in conn.execute("SELECT rel, reason FROM tag_skip ORDER BY rel")] == snapshot_skip
    eff = tagsdb.effective(conn, "DCIM\\Camera\\a.jpg")
    assert eff["tags"] == ["burger", "fries", "ktp", "manual"]   # new model tags + add; 'id' remove is a no-op now
    assert eff["category"] == "receipts" and eff["model_category"] == "food"
    assert eff["caption"] == "New caption" and eff["model"] == "qwen3vl-4b-v2"
    assert eff["tag_skipped"] is True


# ---------------------------------------------------------------------------
# counts
# ---------------------------------------------------------------------------
def test_counts_exact_sidebar_numbers(conn):
    add_analyzed(conn, "DCIM\\Camera\\f1.jpg", "s1", category="documents", tags=("id",))
    add_analyzed(conn, "DCIM\\Camera\\f2.jpg", "s2", category="food", tags=("burger",))
    add_file(conn, "DCIM\\Camera\\f3.jpg", sha256="s3", status="new")
    add_file(conn, "DCIM\\Camera\\f4.jpg", sha256="s4", status="new")
    tagsdb.save_analysis(conn, "s4", None, model="m", prompt_version=1, status="failed", error="invalid_json")
    add_file(conn, "DCIM\\Camera\\f5.jpg", status="skipped", reason="small")
    add_file(conn, "Pictures\\.thumbnails\\f6.jpg", status="skipped", reason="thumb_dir")
    add_analyzed(conn, "DCIM\\Camera\\f7.jpg", "s7", category="documents")
    tagsdb.set_file_status(conn, "DCIM\\Camera\\f7.jpg", "gone")
    add_analyzed(conn, "DCIM\\Camera\\f8.jpg", "s2", category="food")       # same sha as f2
    tagsdb.set_user_category(conn, "DCIM\\Camera\\f8.jpg", "receipts")
    add_file(conn, "DCIM\\Camera\\f9.jpg", status="new")                     # untagged + override
    tagsdb.set_user_category(conn, "DCIM\\Camera\\f9.jpg", "travel")
    tagsdb.skip_file(conn, "DCIM\\Camera\\f1.jpg")

    counts = tagsdb.counts(conn)
    # tag-skip rows are separated out: f1 (analyzed + "Don't tag") is only in tag_skip_count
    assert counts == {
        "files_total": 8,          # f7 (gone) excluded
        "images": 6,               # eligible = non-gone, non-rule-skipped (f1,f2,f3,f4,f8,f9)
        "tagged": 2,               # f2, f8 (f1 is tag-skipped)
        "untagged": 3,             # f3, f4 (failed), f9
        "skipped": 2,              # f5, f6
        "by_category": {"receipts": 1, "food": 1, "travel": 1},   # f1 excluded (tag-skipped)
        "tag_skip_count": 1,       # f1
    }
    assert counts["images"] == counts["tagged"] + counts["untagged"] + counts["tag_skip_count"]
    assert counts["files_total"] == counts["images"] + counts["skipped"]

    # tag_skip for a gone file or a rule-skipped file is NOT counted as a tag-skip image
    tagsdb.skip_file(conn, "DCIM\\Camera\\f7.jpg")
    tagsdb.skip_file(conn, "DCIM\\Camera\\f5.jpg")
    assert tagsdb.counts(conn) == counts
    # tag-skipping an eligible untagged image moves it from untagged to tag_skip_count
    tagsdb.skip_file(conn, "DCIM\\Camera\\f3.jpg")
    moved = tagsdb.counts(conn)
    assert moved["untagged"] == 2 and moved["tag_skip_count"] == 2 and moved["images"] == 6
    assert moved["tagged"] == 2 and moved["images"] == moved["tagged"] + moved["untagged"] + moved["tag_skip_count"]
    assert moved["by_category"] == counts["by_category"]
    tagsdb.unskip_file(conn, "DCIM\\Camera\\f3.jpg")
    assert tagsdb.counts(conn) == counts


def test_counts_empty_db(conn):
    assert tagsdb.counts(conn) == {
        "files_total": 0, "images": 0, "tagged": 0, "untagged": 0, "skipped": 0,
        "by_category": {}, "tag_skip_count": 0,
    }


# ---------------------------------------------------------------------------
# query_images / search
# ---------------------------------------------------------------------------
def _seed_query_fixture(conn):
    add_analyzed(conn, "DCIM\\Camera\\ktp.jpg", "q1", category="documents", tags=("id", "ktp"),
                 caption="Indonesian ID card")
    add_analyzed(conn, "DCIM\\Camera\\lunch.jpg", "q2", category="food", tags=("burger", "fries"),
                 caption="A burger with fries", contains_text=False, text_kind="none")
    add_analyzed(conn, "DCIM\\Camera\\over.jpg", "q3", category="documents", tags=("id", "ktp"),
                 caption="A receipt photo")
    tagsdb.set_user_category(conn, "DCIM\\Camera\\over.jpg", "receipts")
    add_analyzed(conn, "DCIM\\Screenshots\\shot.png", "q4", category="screenshots", tags=("chat",),
                 caption="A chat screenshot")
    add_file(conn, "DCIM\\Camera\\pending.jpg", status="new")
    add_file(conn, "DCIM\\Camera\\tiny.jpg", status="skipped", reason="small")
    add_analyzed(conn, "DCIM\\Camera\\gone.jpg", "q5", category="food", tags=("pizza",))
    tagsdb.set_file_status(conn, "DCIM\\Camera\\gone.jpg", "gone")


def test_query_images_filters_and_deterministic_order(conn):
    _seed_query_fixture(conn)
    # default: all non-gone rows ordered by rel
    all_rows = tagsdb.query_images(conn)
    assert [r["rel"] for r in all_rows] == sorted(r["rel"] for r in all_rows)
    assert "DCIM\\Camera\\gone.jpg" not in [r["rel"] for r in all_rows]
    assert len(all_rows) == 6
    # effective view fields present
    row = next(r for r in all_rows if r["rel"] == "DCIM\\Camera\\over.jpg")
    assert row["category"] == "receipts" and row["model_category"] == "documents"
    assert row["tags"] == ["id", "ktp"] and row["name"] == "over.jpg"
    assert row["mtime"] == 1700000000.0

    assert [r["rel"] for r in tagsdb.query_images(conn, status="analyzed")] == [
        "DCIM\\Camera\\ktp.jpg", "DCIM\\Camera\\lunch.jpg", "DCIM\\Camera\\over.jpg",
        "DCIM\\Screenshots\\shot.png",
    ]
    assert [r["rel"] for r in tagsdb.query_images(conn, status="skipped")] == ["DCIM\\Camera\\tiny.jpg"]
    assert [r["rel"] for r in tagsdb.query_images(conn, status="new")] == ["DCIM\\Camera\\pending.jpg"]
    assert tagsdb.query_images(conn, status="failed") == []
    assert tagsdb.query_images(conn, status="gone") == []

    # category matches the EFFECTIVE category (override wins)
    assert [r["rel"] for r in tagsdb.query_images(conn, category="receipts")] == ["DCIM\\Camera\\over.jpg"]
    assert [r["rel"] for r in tagsdb.query_images(conn, category="documents")] == ["DCIM\\Camera\\ktp.jpg"]
    assert [r["rel"] for r in tagsdb.query_images(conn, category="food")] == ["DCIM\\Camera\\lunch.jpg"]

    # tag matches effective tags (normalized query); over.jpg keeps its model tags
    assert [r["rel"] for r in tagsdb.query_images(conn, tag="ktp")] == ["DCIM\\Camera\\ktp.jpg", "DCIM\\Camera\\over.jpg"]
    assert [r["rel"] for r in tagsdb.query_images(conn, tag="#KTP")] == ["DCIM\\Camera\\ktp.jpg", "DCIM\\Camera\\over.jpg"]
    assert [r["rel"] for r in tagsdb.query_images(conn, tag="burger")] == ["DCIM\\Camera\\lunch.jpg"]
    assert tagsdb.query_images(conn, tag="nope") == []
    assert tagsdb.query_images(conn, tag="!!!") == []
    tagsdb.set_user_tag(conn, "DCIM\\Camera\\lunch.jpg", "cheap", op="add")
    tagsdb.set_user_tag(conn, "DCIM\\Camera\\lunch.jpg", "burger", op="remove")
    assert [r["rel"] for r in tagsdb.query_images(conn, tag="cheap")] == ["DCIM\\Camera\\lunch.jpg"]
    assert tagsdb.query_images(conn, tag="burger") == []

    # text: name / tag / caption / effective category (case-insensitive, literal)
    assert [r["rel"] for r in tagsdb.query_images(conn, text="SHOT")] == ["DCIM\\Screenshots\\shot.png"]
    assert [r["rel"] for r in tagsdb.query_images(conn, text="KTP")] == ["DCIM\\Camera\\ktp.jpg", "DCIM\\Camera\\over.jpg"]
    assert [r["rel"] for r in tagsdb.query_images(conn, text="chat screenshot")] == ["DCIM\\Screenshots\\shot.png"]
    assert [r["rel"] for r in tagsdb.query_images(conn, text="receipts")] == ["DCIM\\Camera\\over.jpg"]
    assert [r["rel"] for r in tagsdb.query_images(conn, text="A receipt photo")] == ["DCIM\\Camera\\over.jpg"]

    # combined filters, limit, include_skipped
    assert [r["rel"] for r in tagsdb.query_images(conn, category="documents", tag="ktp", text="indonesian")] == [
        "DCIM\\Camera\\ktp.jpg"]
    assert [r["rel"] for r in tagsdb.query_images(conn, limit=2)] == [
        "DCIM\\Camera\\ktp.jpg", "DCIM\\Camera\\lunch.jpg"]
    assert tagsdb.query_images(conn, limit=0) == []
    tagsdb.skip_file(conn, "DCIM\\Camera\\ktp.jpg")
    assert [r["rel"] for r in tagsdb.query_images(conn)] == [
        "DCIM\\Camera\\lunch.jpg", "DCIM\\Camera\\over.jpg", "DCIM\\Camera\\pending.jpg",
        "DCIM\\Camera\\tiny.jpg", "DCIM\\Screenshots\\shot.png",
    ]
    assert len(tagsdb.query_images(conn, include_skipped=True)) == 6


def test_query_images_text_treats_wildcards_literally(conn):
    add_analyzed(conn, "DCIM\\Camera\\100%_real.jpg", "w1", category="other", tags=("misc",),
                 caption="Percent sign in name")
    add_analyzed(conn, "DCIM\\Camera\\normal.jpg", "w2", category="other", tags=("other",),
                 caption="Nothing special")
    add_analyzed(conn, "DCIM\\Camera\\a_b.jpg", "w3", category="other", tags=("x",),
                 caption="Underscore name")
    assert [r["rel"] for r in tagsdb.query_images(conn, text="%")] == ["DCIM\\Camera\\100%_real.jpg"]
    assert [r["rel"] for r in tagsdb.query_images(conn, text="_")] == [
        "DCIM\\Camera\\100%_real.jpg", "DCIM\\Camera\\a_b.jpg"]
    assert [r["rel"] for r in tagsdb.query_images(conn, text="100%_real")] == ["DCIM\\Camera\\100%_real.jpg"]
    assert tagsdb.query_images(conn, text="100Xreal") == []


def test_search_like_escaping_filters_and_limit(conn):
    add_analyzed(conn, "DCIM\\Camera\\100%_real.jpg", "w1", category="food", tags=("burger",),
                 caption="Lunch time")
    add_analyzed(conn, "DCIM\\Camera\\normal.jpg", "w2", category="documents", tags=("id", "ktp"),
                 caption="Identity card")
    add_analyzed(conn, "DCIM\\Camera\\a_b.jpg", "w3", category="other", tags=("misc",),
                 caption="Random")
    add_analyzed(conn, "DCIM\\Camera\\override.jpg", "w4", category="food", tags=("burger",),
                 caption="Model labelled this dish")
    tagsdb.set_user_category(conn, "DCIM\\Camera\\override.jpg", "receipts")
    add_analyzed(conn, "DCIM\\Camera\\gone.jpg", "w5", category="food", tags=("burger",),
                 caption="Lunch gone")
    tagsdb.set_file_status(conn, "DCIM\\Camera\\gone.jpg", "gone")

    # wildcards are literal: '%' matches only the file whose name has '%'
    assert [r["rel"] for r in tagsdb.search(conn, "%")] == ["DCIM\\Camera\\100%_real.jpg"]
    assert [r["rel"] for r in tagsdb.search(conn, "_")] == [
        "DCIM\\Camera\\100%_real.jpg", "DCIM\\Camera\\a_b.jpg"]
    assert [r["rel"] for r in tagsdb.search(conn, "100%_real")] == ["DCIM\\Camera\\100%_real.jpg"]
    assert tagsdb.search(conn, "100Xreal") == []

    # name / tag / caption / effective category, case-insensitive
    assert [r["rel"] for r in tagsdb.search(conn, "NORMAL")] == ["DCIM\\Camera\\normal.jpg"]
    assert [r["rel"] for r in tagsdb.search(conn, "KTP")] == ["DCIM\\Camera\\normal.jpg"]
    assert [r["rel"] for r in tagsdb.search(conn, "lunch")] == ["DCIM\\Camera\\100%_real.jpg"]
    assert [r["rel"] for r in tagsdb.search(conn, "receipts")] == ["DCIM\\Camera\\override.jpg"]
    # a category override hides the old model category from free text (matches the visible view)
    assert [r["rel"] for r in tagsdb.search(conn, "food")] == ["DCIM\\Camera\\100%_real.jpg"]
    # tag and cat filters are exact matches on the effective view
    assert [r["rel"] for r in tagsdb.search(conn, "", tag="burger")] == [
        "DCIM\\Camera\\100%_real.jpg", "DCIM\\Camera\\override.jpg"]
    assert [r["rel"] for r in tagsdb.search(conn, "o", tag="#BURGER")] == [
        "DCIM\\Camera\\100%_real.jpg", "DCIM\\Camera\\override.jpg"]
    assert tagsdb.search(conn, "", tag="!!!") == []
    assert [r["rel"] for r in tagsdb.search(conn, "", cat="receipts")] == ["DCIM\\Camera\\override.jpg"]
    assert [r["rel"] for r in tagsdb.search(conn, "lunch", cat="documents")] == []
    # gone rows never appear; limit and ordering by rel
    assert [r["rel"] for r in tagsdb.search(conn, "lunch")] == ["DCIM\\Camera\\100%_real.jpg"]
    everything = tagsdb.search(conn, "", limit=100)
    assert [r["rel"] for r in everything] == sorted(r["rel"] for r in everything)
    assert len(everything) == 4
    assert len(tagsdb.search(conn, "", limit=2)) == 2
    assert tagsdb.search(conn, "", limit=0) == []
    # results are effective dicts
    row = next(r for r in everything if r["rel"] == "DCIM\\Camera\\override.jpg")
    assert row["category"] == "receipts" and row["model_category"] == "food"
    assert row["tags"] == ["burger"]


def test_search_includes_tag_skipped_files(conn):
    add_analyzed(conn, "DCIM\\Camera\\a.jpg", "s1", category="food", tags=("burger",))
    tagsdb.skip_file(conn, "DCIM\\Camera\\a.jpg")
    assert [r["rel"] for r in tagsdb.search(conn, "burger")] == ["DCIM\\Camera\\a.jpg"]
    assert tagsdb.search(conn, "burger")[0]["tag_skipped"] is True


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------
def test_run_lifecycle(conn):
    run_id = tagsdb.start_run(conn, model="qwen3vl-4b", prompt_version=1, options_json='{"px":640}', total=10)
    assert isinstance(run_id, int) and run_id > 0
    row = tagsdb.run_row(conn, run_id)
    assert row["state"] == "running" and row["model"] == "qwen3vl-4b" and row["prompt_version"] == 1
    assert row["options_json"] == '{"px":640}' and row["total"] == 10
    assert row["done"] == 0 and row["skipped"] == 0 and row["failed"] == 0
    assert row["cancelled"] == 0 and row["bytes_read"] == 0
    assert _is_iso_z(row["started"]) and row["finished"] is None

    tagsdb.update_run(conn, run_id, done=5, skipped=1, failed=2, cancelled=0, bytes_read=4096, total=11)
    row = tagsdb.run_row(conn, run_id)
    assert (row["done"], row["skipped"], row["failed"], row["cancelled"], row["bytes_read"], row["total"]) == (
        5, 1, 2, 0, 4096, 11)
    assert row["state"] == "running" and row["finished"] is None

    tagsdb.finish_run(conn, run_id, "done")
    row = tagsdb.run_row(conn, run_id)
    assert row["state"] == "done" and _is_iso_z(row["finished"])
    # history of runs is kept: a second run gets a new id
    second = tagsdb.start_run(conn, model="qwen3vl-4b", prompt_version=1)
    assert second != run_id
    assert tagsdb.run_row(conn, second)["options_json"] == "{}"
    assert tagsdb.run_row(conn, 999999) is None

    with pytest.raises(ValueError):
        tagsdb.update_run(conn, run_id, bogus=1)
    with pytest.raises(KeyError):
        tagsdb.update_run(conn, 999999, done=1)
    with pytest.raises(ValueError):
        tagsdb.finish_run(conn, run_id, "running")
    with pytest.raises(KeyError):
        tagsdb.finish_run(conn, 999999, "done")
    tagsdb.finish_run(conn, second, "cancelled")
    assert tagsdb.run_row(conn, second)["state"] == "cancelled"
    assert tagsdb.update_run(conn, second) is None  # no-op


def test_mark_interrupted_runs(conn):
    r1 = tagsdb.start_run(conn, model="m", prompt_version=1, total=5)
    r2 = tagsdb.start_run(conn, model="m", prompt_version=1, total=5)
    r3 = tagsdb.start_run(conn, model="m", prompt_version=1, total=5)
    tagsdb.finish_run(conn, r2, "done")
    assert tagsdb.mark_interrupted_runs(conn) == 2
    for rid in (r1, r3):
        row = tagsdb.run_row(conn, rid)
        assert row["state"] == "interrupted" and _is_iso_z(row["finished"])
    assert tagsdb.run_row(conn, r2)["state"] == "done"
    assert tagsdb.mark_interrupted_runs(conn) == 0


# ---------------------------------------------------------------------------
# Review round 1: connect edges, migrations, normalization parity, malformed JSON, L10, queue/stale
# ---------------------------------------------------------------------------
def test_connect_on_directory_path_raises_db_invalid_and_renames_nothing(tmp_path):
    target = tmp_path / "dir.db"
    target.mkdir()
    (target / "marker.txt").write_text("keep me")
    with pytest.raises(FileTransferManagerError) as exc:
        tagsdb.connect(target)
    assert exc.value.code == "db_invalid"
    assert target.is_dir() and (target / "marker.txt").read_text() == "keep me"
    assert list(tmp_path.glob("dir.db.corrupt-*")) == []
    assert list(target.iterdir()) == [target / "marker.txt"]
    # a normal path in the same directory still connects fine
    ok = tagsdb.connect(tmp_path / "ok.db")
    try:
        assert ok.execute("SELECT COUNT(*) FROM media_file").fetchone()[0] == 0
    finally:
        ok.close()


def test_connect_migrates_a_db_without_last_error_column(tmp_path):
    old_schema = """
    CREATE TABLE content_analysis (
        sha256 TEXT PRIMARY KEY, category TEXT, tags_json TEXT, caption TEXT,
        contains_text INTEGER, text_kind TEXT, confidence REAL, model TEXT, model_digest TEXT,
        prompt_version INTEGER, taxonomy_version INTEGER, input_px INTEGER, elapsed_ms INTEGER,
        status TEXT, error TEXT, analyzed_at TEXT
    );
    """
    path = tmp_path / "legacy.db"
    raw = sqlite3.connect(str(path))
    raw.executescript(old_schema)
    raw.execute(
        "INSERT INTO content_analysis(sha256, category, tags_json, caption, contains_text, "
        "text_kind, confidence, model, prompt_version, status) "
        "VALUES('shaOld', 'food', '[\"burger\"]', 'Old', 0, 'none', 0.9, 'm', 1, 'ok')"
    )
    raw.commit()
    raw.close()
    probe = sqlite3.connect(str(path))
    try:
        assert "last_error" not in [r[1] for r in probe.execute("PRAGMA table_info(content_analysis)")]
    finally:
        probe.close()

    conn = tagsdb.connect(path)
    try:
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(content_analysis)")]
        assert cols[-1] == "last_error"
        # old rows survive the additive migration and stay usable
        row = tagsdb.analysis_for_sha(conn, "shaOld")
        assert row["category"] == "food" and row["last_error"] is None
        # and the new failure path writes last_error on the migrated table
        tagsdb.save_analysis(conn, "shaOld", None, model="m", prompt_version=1,
                             status="failed", error="timeout")
        row = tagsdb.analysis_for_sha(conn, "shaOld")
        assert row["status"] == "ok" and row["last_error"] == "timeout"
    finally:
        conn.close()


def test_save_analysis_normalizes_analysis_instance_like_dict_and_search_matches_query(conn):
    """M2: an Analysis instance is normalized exactly like the equivalent dict, so stored rows
    are valid and SQL search(tag=...) agrees with query_images(tag=...)."""
    messy = Analysis(
        category="Food & Drink",
        tags=("#Food", "FOOD", "Hot Dog", "one two three four", "!!!", "x" * 50, "  #Fries "),
        caption="  spaced   out\ncaption  ",
        contains_text=True,
        text_kind="bogus",
        confidence=7.5,
    )
    clean_dict = {
        "category": "food",
        "tags": ["food", "hot dog", "fries"],
        "caption": "spaced out caption",
        "contains_text": True,
        "text_kind": "none",
        "confidence": 1.0,
    }
    add_file(conn, "DCIM\\Camera\\inst.jpg", sha256="shaInst")
    add_file(conn, "DCIM\\Camera\\dict.jpg", sha256="shaDict")
    tagsdb.save_analysis(conn, "shaInst", messy, model="qwen3vl-4b", prompt_version=1)
    tagsdb.save_analysis(conn, "shaDict", clean_dict, model="qwen3vl-4b", prompt_version=1)

    inst_row = tagsdb.analysis_for_sha(conn, "shaInst")
    dict_row = tagsdb.analysis_for_sha(conn, "shaDict")
    for column in ("category", "tags_json", "caption", "contains_text", "text_kind", "confidence"):
        assert inst_row[column] == dict_row[column], column
    assert inst_row["category"] == "food"
    assert json.loads(inst_row["tags_json"]) == ["food", "hot dog", "fries"]
    assert inst_row["caption"] == "spaced out caption"
    assert inst_row["text_kind"] == "none"
    assert inst_row["confidence"] == 1.0

    eff = tagsdb.effective(conn, "DCIM\\Camera\\inst.jpg")
    assert eff["tags"] == ["food", "hot dog", "fries"]
    assert eff["confidence"] == 1.0 and eff["text_kind"] == "none"

    # SQL tag search and the Python effective query agree for both rows and every tag
    for tag in ("food", "hot dog", "fries"):
        assert [r["rel"] for r in tagsdb.search(conn, "", tag=tag)] == [
            r["rel"] for r in tagsdb.query_images(conn, tag=tag)]
        assert [r["rel"] for r in tagsdb.search(conn, "", tag=tag)] == [
            "DCIM\\Camera\\dict.jpg", "DCIM\\Camera\\inst.jpg"]
    for junk in ("one two three four", "x" * 50, "!!!"):
        assert tagsdb.search(conn, "", tag=junk) == []
        assert tagsdb.query_images(conn, tag=junk) == []


def test_search_and_effective_survive_malformed_tags_json_rows(conn):
    """M3: malformed/non-array tags_json rows cannot raise 'malformed JSON' inside search()."""
    add_analyzed(conn, "DCIM\\Camera\\healthy.jpg", "shaHealthy", category="food",
                 tags=("burger",), caption="Lunch")
    bad_rows = [
        ("shaNotJson", "not json"),
        ("shaEmpty", ""),
        ("shaObject", json.dumps({"a": 1})),
        ("shaNumbers", json.dumps([1, 2])),
        ("shaNull", None),
        ("shaMixed", json.dumps(["burger", 5, {"x": 1}, None])),
    ]
    for sha, tags_json in bad_rows:
        add_file(conn, f"DCIM\\Camera\\{sha}.jpg", sha256=sha, status="analyzed")
        conn.execute(
            "INSERT INTO content_analysis(sha256, category, tags_json, caption, contains_text, "
            "text_kind, confidence, model, prompt_version, taxonomy_version, status, analyzed_at) "
            "VALUES(?, 'food', ?, 'bad row', 0, 'none', 0.5, 'm', 1, 1, 'ok', '2026-01-01T00:00:00Z')",
            (sha, tags_json),
        )
    conn.commit()

    # search keeps working: healthy rows match text and tags, malformed rows never crash
    assert [r["rel"] for r in tagsdb.search(conn, "burger")] == [
        "DCIM\\Camera\\healthy.jpg", "DCIM\\Camera\\shaMixed.jpg"]
    assert [r["rel"] for r in tagsdb.search(conn, "Lunch")] == ["DCIM\\Camera\\healthy.jpg"]
    assert [r["rel"] for r in tagsdb.search(conn, "", tag="burger")] == [
        "DCIM\\Camera\\healthy.jpg", "DCIM\\Camera\\shaMixed.jpg"]
    assert tagsdb.search(conn, "", tag="1") == []
    assert [r["rel"] for r in tagsdb.search(conn, "", cat="food")] == sorted(
        ["DCIM\\Camera\\healthy.jpg"] + [f"DCIM\\Camera\\{sha}.jpg" for sha, _ in bad_rows])
    # effective/query/counts already tolerated malformed tags_json
    assert tagsdb.effective(conn, "DCIM\\Camera\\shaNotJson.jpg")["tags"] == []
    assert tagsdb.effective(conn, "DCIM\\Camera\\shaMixed.jpg")["tags"] == ["burger"]
    assert len(tagsdb.query_images(conn)) == 1 + len(bad_rows)
    assert tagsdb.counts(conn)["tagged"] == 1 + len(bad_rows)


def test_query_and_search_unicode_nfd_and_category_names_aliases(conn):
    """L10: NFC on both sides in the Python text path, display names/aliases in category/cat
    filters, and the documented ASCII-only LIKE case-folding limit of search()."""
    add_analyzed(conn, "DCIM\\Camera\\cafe.jpg", "shaCafe", category="food", tags=("coffee",),
                 caption="Caf\u00e9 latte")
    add_analyzed(conn, "DCIM\\Camera\\doc.jpg", "shaDoc", category="documents", tags=("id",),
                 caption="A document")
    tagsdb.set_user_category(conn, "DCIM\\Camera\\doc.jpg", "Receipts & Bills")

    # Python text path: NFD input and non-ASCII case folding both match
    assert [r["rel"] for r in tagsdb.query_images(conn, text="cafe\u0301")] == ["DCIM\\Camera\\cafe.jpg"]
    assert [r["rel"] for r in tagsdb.query_images(conn, text="CAF\u00c9")] == ["DCIM\\Camera\\cafe.jpg"]
    assert [r["rel"] for r in tagsdb.query_images(conn, text="CAFE\u0301")] == ["DCIM\\Camera\\cafe.jpg"]
    # SQL LIKE path: NFC-normalized needle matches, ASCII case folds, non-ASCII case does not
    assert [r["rel"] for r in tagsdb.search(conn, "cafe\u0301")] == ["DCIM\\Camera\\cafe.jpg"]
    assert [r["rel"] for r in tagsdb.search(conn, "CAF")] == ["DCIM\\Camera\\cafe.jpg"]
    assert tagsdb.search(conn, "CAF\u00c9") == []     # documented ASCII-only LIKE limit

    # category filters accept display names and aliases via normalize_category
    assert [r["rel"] for r in tagsdb.query_images(conn, category="Food & Drink")] == [
        "DCIM\\Camera\\cafe.jpg"]
    assert tagsdb.query_images(conn, category="FOOD") == tagsdb.query_images(conn, category="food")
    assert [r["rel"] for r in tagsdb.query_images(conn, category="Receipts & Bills")] == [
        "DCIM\\Camera\\doc.jpg"]
    assert [r["rel"] for r in tagsdb.query_images(conn, category="receipt")] == [
        "DCIM\\Camera\\doc.jpg"]
    assert [r["rel"] for r in tagsdb.search(conn, "", cat="Food & Drink")] == [
        "DCIM\\Camera\\cafe.jpg"]
    assert tagsdb.search(conn, "", cat="Food & Drink") == tagsdb.search(conn, "", cat="food")
    assert [r["rel"] for r in tagsdb.search(conn, "", cat="Receipts & Bills")] == [
        "DCIM\\Camera\\doc.jpg"]
    # unknown category names behave like 'other' (normalize_category fallback)
    add_analyzed(conn, "DCIM\\Camera\\misc.jpg", "shaMisc", category="other", tags=("x",))
    assert [r["rel"] for r in tagsdb.query_images(conn, category="banana")] == ["DCIM\\Camera\\misc.jpg"]
    assert [r["rel"] for r in tagsdb.search(conn, "", cat="banana")] == ["DCIM\\Camera\\misc.jpg"]


def test_files_needing_analysis_queue_dedupe_order_and_exclusions(conn, tmp_path):
    add_file(conn, "Pictures\\b.jpg", sha256="shaY")
    add_file(conn, "Android\\media\\z.jpg", sha256="shaY")
    add_file(conn, "DCIM\\Screenshots\\s1.jpg", sha256="shaX")
    add_file(conn, "DCIM\\Camera\\c1.jpg", sha256="shaX")
    add_file(conn, "DCIM\\Camera\\c2.jpg", sha256="shaX")
    add_file(conn, "DCIM\\Camera\\skipped_by_tag.jpg", sha256="shaZ")
    tagsdb.skip_file(conn, "DCIM\\Camera\\skipped_by_tag.jpg")
    add_file(conn, "DCIM\\Camera\\rule_skipped.jpg", status="skipped", reason="small")
    add_analyzed(conn, "DCIM\\Camera\\analyzed.jpg", "shaA")
    add_file(conn, "DCIM\\Camera\\failed.jpg", sha256="shaFail", status="new")
    tagsdb.save_analysis(conn, "shaFail", None, model="m", prompt_version=1, status="failed",
                         error="invalid_json")
    add_file(conn, "DCIM\\Camera\\nosha.jpg")

    queue = tagsdb.files_needing_analysis(conn)
    # queue order = order of each entry's first (representative) file
    assert [entry["sha256"] for entry in queue] == ["shaX", "", "shaY"]
    # priority: DCIM\Camera first, then DCIM\Screenshots, then remaining paths by rel
    assert queue[0]["rel"] == "DCIM\\Camera\\c1.jpg"
    assert queue[0]["files"] == ["DCIM\\Camera\\c1.jpg", "DCIM\\Camera\\c2.jpg",
                                 "DCIM\\Screenshots\\s1.jpg"]
    assert queue[0]["size"] == 1000 and queue[0]["ext"] == "jpg" and queue[0]["status"] == "new"
    assert queue[1]["sha256"] == "" and queue[1]["rel"] == "DCIM\\Camera\\nosha.jpg"
    assert queue[1]["files"] == ["DCIM\\Camera\\nosha.jpg"]           # no sha -> own entry
    assert queue[2]["rel"] == "Android\\media\\z.jpg"
    assert queue[2]["files"] == ["Android\\media\\z.jpg", "Pictures\\b.jpg"]
    # tag_skip, rule-skipped, analyzed and failed rows are not in the default queue
    all_rels = [rel for entry in queue for rel in entry["files"]]
    assert "DCIM\\Camera\\skipped_by_tag.jpg" not in all_rels
    assert "DCIM\\Camera\\rule_skipped.jpg" not in all_rels
    assert "DCIM\\Camera\\analyzed.jpg" not in all_rels
    assert "DCIM\\Camera\\failed.jpg" not in all_rels

    # include_failed adds the failed row
    with_failed = tagsdb.files_needing_analysis(conn, include_failed=True)
    failed_entry = next(e for e in with_failed if e["sha256"] == "shaFail")
    assert failed_entry["rel"] == "DCIM\\Camera\\failed.jpg" and failed_entry["status"] == "failed"
    assert len(with_failed) == len(queue) + 1
    empty = tagsdb.connect(tmp_path / "empty_queue.db")
    try:
        assert tagsdb.files_needing_analysis(empty) == []
    finally:
        empty.close()


def test_mark_stale_and_stale_save_preserve_columns_and_effective_tags(conn, tmp_path):
    add_analyzed(conn, "DCIM\\Camera\\a.jpg", "shaA", category="documents", tags=("id", "ktp"),
                 caption="Doc A", model="m1")
    conn.execute("UPDATE content_analysis SET prompt_version=1, taxonomy_version=1, model='m1' "
                 "WHERE sha256='shaA'")
    add_analyzed(conn, "DCIM\\Camera\\b.jpg", "shaB", category="food", tags=("burger",),
                 caption="Food B", model="m2")
    conn.execute("UPDATE content_analysis SET prompt_version=2, taxonomy_version=1, model='m2' "
                 "WHERE sha256='shaB'")
    add_file(conn, "DCIM\\Camera\\c.jpg", sha256="shaC", status="new")
    tagsdb.save_analysis(conn, "shaC", None, model="m1", prompt_version=1, status="failed",
                         error="timeout")
    conn.execute("UPDATE content_analysis SET prompt_version=1 WHERE sha256='shaC'")
    conn.commit()
    before_counts = tagsdb.counts(conn)

    # filter semantics: rows equal to every provided value are marked stale (observed count)
    assert tagsdb.mark_stale(conn, prompt_version=1) == 1
    row_a = tagsdb.analysis_for_sha(conn, "shaA")
    assert row_a["status"] == "stale"
    # columns / tags are kept and the effective view still shows them
    assert row_a["category"] == "documents"
    assert json.loads(row_a["tags_json"]) == ["id", "ktp"]
    assert row_a["caption"] == "Doc A" and row_a["confidence"] == 0.9
    assert tagsdb.analysis_for_sha(conn, "shaB")["status"] == "ok"
    assert tagsdb.analysis_for_sha(conn, "shaC")["status"] == "failed"     # failed rows untouched
    eff = tagsdb.effective(conn, "DCIM\\Camera\\a.jpg")
    assert eff["category"] == "documents" and eff["tags"] == ["id", "ktp"]
    assert eff["analysis_status"] == "stale"
    assert tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["status"] == "analyzed"
    assert tagsdb.mark_stale(conn, prompt_version=1) == 0                  # already stale: not recounted
    assert tagsdb.counts(conn) == before_counts
    # model filter + combined filters
    assert tagsdb.mark_stale(conn, model="m1") == 0                        # shaA is already stale
    assert tagsdb.mark_stale(conn, model="m2", prompt_version=2, taxonomy_version=1) == 1
    assert tagsdb.analysis_for_sha(conn, "shaB")["status"] == "stale"
    assert tagsdb.counts(conn) == before_counts
    # no filters -> every ok row (none left); new ok row gets marked with no filter
    add_analyzed(conn, "DCIM\\Camera\\d.jpg", "shaD", category="pets", tags=("cat",))
    connected = tagsdb.connect(tmp_path / "mark_stale_empty.db")
    try:
        assert tagsdb.mark_stale(connected) == 0
    finally:
        connected.close()
    assert tagsdb.mark_stale(conn) == 1
    assert tagsdb.analysis_for_sha(conn, "shaD")["status"] == "stale"

    # save_analysis(status='stale', analysis=None) keeps old columns, only flips the status
    add_analyzed(conn, "DCIM\\Camera\\e.jpg", "shaE", category="travel", tags=("beach",),
                 caption="Beach", model="m1")
    before_e = dict(tagsdb.analysis_for_sha(conn, "shaE"))
    assert tagsdb.save_analysis(conn, "shaE", None, model="other-model", prompt_version=9,
                                status="stale") == 0
    after_e = dict(tagsdb.analysis_for_sha(conn, "shaE"))
    assert after_e["status"] == "stale"
    assert {k: v for k, v in after_e.items() if k != "status"} == {
        k: v for k, v in before_e.items() if k != "status"}
    eff_e = tagsdb.effective(conn, "DCIM\\Camera\\e.jpg")
    assert eff_e["category"] == "travel" and eff_e["tags"] == ["beach"]
    assert tagsdb.file_row(conn, "DCIM\\Camera\\e.jpg")["status"] == "analyzed"
    # unknown sha: stale-with-None creates nothing
    assert tagsdb.save_analysis(conn, "shaMissing", None, model="m", prompt_version=1,
                                status="stale") == 0
    assert tagsdb.analysis_for_sha(conn, "shaMissing") is None


# ---------------------------------------------------------------------------
# Qt-free contract
# ---------------------------------------------------------------------------
def test_core_tag_modules_are_qt_free():
    for rel in ("src/filetransfermanager/core/taxonomy.py", "src/filetransfermanager/core/tagsdb.py",
                "src/filetransfermanager/services/media_index.py"):
        source = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "PySide6" not in source, rel
        assert "from PyQt" not in source, rel

"""Offline SQLite inventory and FakeProvider contract tests."""
from __future__ import annotations

from pathlib import Path
from threading import Event

from filetransfermanager.core.errors import FileTransferManagerError
from filetransfermanager.core.inventory import (
    connect, scan_phone, children, counts_by_cls, keep_stats, search,
)
from filetransfermanager.core.models import Class
from filetransfermanager.mtp.fake import FakeProvider


def test_fake_inventory_rows_classes_children_and_queries(tmp_path):
    provider = FakeProvider([
        ("Download\\photo.jpg", 100),
        ("Download\\photo (1).jpg", 100),
        ("Download\\notes.txt", 20),
        ("Download\\zero.bin", 0),
        ("DCIM\\Camera\\IMGP0001.JPG", 500),
        (r"android\data\us.zoom.video\bad.bin", 9),
        (r"android\data\cn.wps.moffice_eng\.cache\kingsoftoffice\file\download\report.pdf", 30),
        ("Documents\\日本語.docx", 40),
    ])
    conn = connect(tmp_path / "state.db")
    progress_calls = []
    sid = scan_phone(provider, conn, "A34 milik Farhan",
                     progress=lambda done, total: progress_calls.append((done, total)))

    counts = counts_by_cls(conn)
    assert sid > 0
    assert counts["keep"] >= 5
    assert counts["zero"] == 1
    assert counts["skip_dir"] >= 1
    assert counts["dup_n"] == 1
    download = children("Download", conn)
    assert {row["name"] for row in download} == {"photo.jpg", "photo (1).jpg", "notes.txt", "zero.bin"}
    assert search("日本", conn)
    stats = keep_stats(conn)
    assert stats["folders"] >= 6
    assert stats["files"] >= 7
    assert progress_calls


def test_cancelled_scan_stops_and_records_complete_zero(tmp_path):
    provider = FakeProvider([(f"Download\\file{i}.jpg", i + 1) for i in range(45)])
    conn = connect(tmp_path / "cancel.db")
    cancel = Event()
    cancel.set()
    try:
        scan_phone(provider, conn, "A34 milik Farhan", cancel=cancel)
        assert False, "cancel must raise"
    except FileTransferManagerError as exc:
        assert exc.code == "cancelled"
    run = conn.execute("SELECT complete FROM scan_run WHERE id=(SELECT MAX(id) FROM scan_run)").fetchone()
    assert run["complete"] == 0


def test_fake_copy_stall_wrong_size_cancel_and_unicode(tmp_path):
    provider = FakeProvider([("Download\\slow.jpg", 100), ("Download\\bad.jpg", 200),
                             ("Documents\\日本語.docx", 40)])
    provider.stall("Download\\slow.jpg")
    provider.wrong_size("Download\\bad.jpg")
    cancel = Event()

    try:
        provider.copy_from_phone("Download\\slow.jpg", tmp_path / "slow.jpg",
                                 expected=100, progress=lambda a, b: None, cancel=cancel)
        assert False
    except FileTransferManagerError as exc:
        assert exc.code == "stalled"

    try:
        provider.copy_from_phone("Download\\bad.jpg", tmp_path / "bad.jpg",
                                 expected=200, progress=lambda a, b: None, cancel=cancel)
        assert False
    except FileTransferManagerError as exc:
        assert exc.code == "size_mismatch"

    cancel.set()
    try:
        provider.copy_from_phone("Documents\\日本語.docx", tmp_path / "docx",
                                 expected=40, progress=lambda a, b: None, cancel=cancel)
        assert False
    except FileTransferManagerError as exc:
        assert exc.code == "cancelled"


def test_allow_list_and_nfd_nfc_seed(tmp_path):
    provider = FakeProvider([
        ("android\\data\\cn.wps.moffice_eng\\.cache\\kingsoftoffice\\file\\download\\report.pdf", 10),
    ])
    conn = connect(tmp_path / "allow.db")
    scan_phone(provider, conn, "A34 milik Farhan")
    row = conn.execute("SELECT cls FROM phone_node WHERE rel LIKE '%report.pdf'").fetchone()
    assert row["cls"] == "keep"



def test_literal_search_wildcards(tmp_path):
    provider = FakeProvider([("Download\\100%_real.jpg", 10), ("Download\\normal.jpg", 10)])
    conn = connect(tmp_path / "search.db")
    scan_phone(provider, conn, "A34")
    assert len(search("%", conn)) == 1
    assert len(search("_", conn)) == 1


def test_fake_disconnect_nfd_and_rename(tmp_path):
    import unicodedata
    provider = FakeProvider([("Documents\\café.docx", 2048), ("Documents\\other.txt", 10)])
    provider.nfd_name("Documents\\café.docx")
    rows = provider.list_dir("Documents")
    assert any(unicodedata.is_normalized("NFD", r.name) for r in rows)

    provider.disconnect_at(500)
    try:
        provider.copy_from_phone("Documents\\café.docx", tmp_path / "copy.docx",
                                 expected=2048, progress=lambda a,b: None, cancel=Event())
        assert False
    except FileTransferManagerError as exc:
        assert exc.code == "device_gone"

    provider.connected = True
    assert not provider.shell_rename("Documents\\other.txt", "café.docx")


def test_fake_copy_to_phone_partial_cleanup(tmp_path):
    src = tmp_path / "upload.bin"
    src.write_bytes(b"x" * 4096)
    provider = FakeProvider([])
    cancel = Event()
    cancel.set()
    try:
        provider.copy_to_phone(src, "Download", lambda a,b: None, cancel)
        assert False
    except FileTransferManagerError as exc:
        assert exc.code == "cancelled"


def test_copy_policy_hard_cap_and_cancel_after_success():
    from filetransfermanager.mtp.base import CopyPolicy, copy_with_retries, hard_cap_seconds
    policy = CopyPolicy(no_growth_s=1, hard_base_s=2, per_mb_s=1, attempts=3)
    assert hard_cap_seconds(1024 * 1024, policy) == 3
    cancel = Event()
    attempts = []
    def attempt(): attempts.append(1)
    copy_with_retries(attempt, 100, cancel, lambda a,b: None, policy,
                      clock=lambda: 0.0, sleep=lambda s: None)
    assert len(attempts) == 1


def test_stall_retry_exact_three_and_cancel_after_success(tmp_path):
    from filetransfermanager.mtp.base import CopyPolicy, copy_with_retries
    provider = FakeProvider([("Download\\stall.jpg", 4096)], policy=CopyPolicy(no_growth_s=1, attempts=3))
    provider.stall("Download\\stall.jpg")
    try:
        provider.copy_from_phone("Download\\stall.jpg", tmp_path / "stall.jpg", expected=4096,
                                 progress=lambda a,b: None, cancel=Event())
        assert False
    except FileTransferManagerError as exc:
        assert exc.code == "stalled"
    assert provider._stall_attempt_count["Download\\stall.jpg"] == 3

    cancel = Event()
    progress_calls = []
    def successful_attempt():
        cancel.set()
    try:
        copy_with_retries(successful_attempt, 10, cancel, lambda a,b: progress_calls.append((a,b)),
                          CopyPolicy(attempts=3))
        assert False
    except FileTransferManagerError as exc:
        assert exc.code == "cancelled"
    assert progress_calls == []


def test_fake_partial_delete_available_unavailable_and_failure(tmp_path):
    src = tmp_path / "upload.bin"
    src.write_bytes(b"x" * 8192)

    provider = FakeProvider([])
    cancel = Event()
    def progress_cancel(a, b):
        cancel.set()
    try:
        provider.copy_to_phone(src, "Download", progress_cancel, cancel)
        assert False
    except FileTransferManagerError as exc:
        assert exc.code == "cancelled"
    assert "Download\\upload.bin" not in provider.tree

    provider = FakeProvider([])
    provider._delete_available = False
    cancel = Event()
    try:
        provider.copy_to_phone(src, "Download", progress_cancel, cancel)
        assert False
    except FileTransferManagerError as exc:
        assert exc.code == "needs_cleanup"
        assert exc.detail == "Download\\upload.bin"

    provider = FakeProvider([])
    provider._delete_fails = True
    cancel = Event()
    try:
        provider.copy_to_phone(src, "Download", progress_cancel, cancel)
        assert False
    except FileTransferManagerError as exc:
        assert exc.code == "needs_cleanup"


def test_unreadable_folder_stored_complete(tmp_path):
    class UnreadableProvider(FakeProvider):
        def list_dir(self, rel):
            rel = rel.replace("/", "\\").strip("\\")
            if rel == "Locked":
                raise FileTransferManagerError("io_error", "folder unreadable")
            return super().list_dir(rel)

    provider = UnreadableProvider([("Locked\\file.jpg", 10)])
    conn = connect(tmp_path / "unreadable.db")
    sid = scan_phone(provider, conn, "A34")
    row = conn.execute("SELECT cls FROM phone_node WHERE rel=?", ("Locked",)).fetchone()
    assert row["cls"] == Class.UNREADABLE.value
    run = conn.execute("SELECT complete FROM scan_run WHERE id=?", (sid,)).fetchone()
    assert run["complete"] == 1
    assert counts_by_cls(conn)["unreadable"] == 1


"""Phase 4b F1: phone housekeeping (new folder / rename / delete) + history tests (offline)."""
from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import QItemSelectionModel
from PySide6.QtWidgets import QDialog

from filetransfermanager.core import history, inventory, jobstore
from filetransfermanager.core.config import Config
from filetransfermanager.core.errors import FileTransferManagerError
from filetransfermanager.mtp.base import Entry, norm_rel
from filetransfermanager.mtp.fake import FakeProvider
from filetransfermanager.services.transfer import TransferService
from filetransfermanager.ui.context import AppContext, build_context
from filetransfermanager.ui.dialogs import DeleteConfirmDialog
from filetransfermanager.ui.pages import browse as browse_mod
from filetransfermanager.ui.pages.browse import BrowsePage
from filetransfermanager.ui.thumbs import ThumbnailStore, thumb_key
from conftest import seed_inventory


def make_page(qtbot, tmp_path, provider, *, seed=True):
    cfg = Config(device=provider.device, dest_root=str(tmp_path / "dest"))
    inv = inventory.connect(tmp_path / "inventory.db")
    jobs = jobstore.connect(tmp_path / "jobs.db")
    if seed:
        seed_inventory(inv, [
            ("Download", "", "Download", 1, 0, "", "other", "skip_dir"),
            ("Download\\a.txt", "Download", "a.txt", 0, 100, "txt", "document", "keep"),
            ("Download\\b.jpg", "Download", "b.jpg", 0, 2048, "jpg", "image", "keep"),
            ("Download\\dir", "Download", "dir", 1, 0, "", "other", "skip_dir"),
            ("Download\\dir\\c.txt", "Download\\dir", "c.txt", 0, 10, "txt", "document", "keep"),
        ])
    service = TransferService(provider, jobs, cfg, sleep=lambda s: None)
    ctx = AppContext(config=cfg, provider=provider, inventory_conn=inv, jobstore_conn=jobs,
                     transfer=service, state_dir=tmp_path, owns_provider=False)
    page = BrowsePage(ctx)
    qtbot.addWidget(page)
    return ctx, page


def open_download(qtbot, page):
    page._phone_rel = "Download"
    page.invalidate_phone_cache()
    page.refresh_phone()
    qtbot.waitUntil(lambda: page.phone_model.rowCount() == 3, timeout=3000)


def names(page):
    return [page.phone_model.row_at(r)["name"] for r in range(page.phone_model.rowCount())]


def row_by_name(page, name):
    for r in range(page.phone_model.rowCount()):
        if page.phone_model.row_at(r)["name"] == name:
            return r
    raise AssertionError(f"{name!r} not in {names(page)}")


def select_names(page, wanted):
    selection = page.phone_view.selectionModel()
    selection.clearSelection()
    for name in wanted:
        r = row_by_name(page, name)
        selection.select(page.phone_model.index(r, 0),
                         QItemSelectionModel.Select | QItemSelectionModel.Rows)


def provider_calls(provider, method):
    return [r for r in provider.records if r and r[0] == method]


def test_history_add_recent_order_limit_and_lazy_schema(tmp_path):
    conn = history.connect(tmp_path / "hist.db")
    try:
        ids = [history.add(conn, "housekeeping.delete", f"row {i}", {"i": i}) for i in range(3)]
        assert ids == sorted(ids) and len(set(ids)) == 3
        rows = history.recent(conn, 10)
        assert [r["summary"] for r in rows] == ["row 2", "row 1", "row 0"]  # newest first
        assert all(r["kind"] == "housekeeping.delete" for r in rows)
        assert rows[0]["detail"] == {"i": 2}
        assert [r["summary"] for r in history.recent(conn, 2)] == ["row 2", "row 1"]
        # A fresh connection (no table yet) creates it lazily inside add/recent.
        fresh = history.connect(tmp_path / "other.db")
        try:
            fresh.execute("DROP TABLE IF EXISTS history")
            fresh.commit()
            history.add(fresh, "k", "s", None)
            assert history.recent(fresh, 5)[0]["summary"] == "s"
        finally:
            fresh.close()
    finally:
        conn.close()


def test_history_thread_safe_writes(tmp_path):
    conn = history.connect(tmp_path / "hist.db")
    errors = []

    def writer(worker_idx):
        try:
            for j in range(20):
                history.add(conn, "housekeeping.delete", f"w{worker_idx}-{j}", {"w": worker_idx, "j": j})
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    rows = history.recent(conn, 1000)
    assert errors == []
    assert len(rows) == 120
    assert len({r["summary"] for r in rows}) == 120
    conn.close()


def test_new_folder_calls_provider_refreshes_inventory_and_history(qtbot, tmp_path, monkeypatch):
    provider = FakeProvider([("Download\\a.txt", 100), ("Download\\b.jpg", 2048),
                             ("Download\\dir\\c.txt", 10)])
    ctx, page = make_page(qtbot, tmp_path, provider)
    open_download(qtbot, page)
    monkeypatch.setattr(browse_mod.QInputDialog, "getText",
                        staticmethod(lambda *a, **k: ("NewFolder", True)))
    page.new_folder()
    qtbot.waitUntil(lambda: ("ensure_folder", "Download\\NewFolder")
                    in provider_calls(provider, "ensure_folder"), timeout=3000)
    assert provider_calls(provider, "ensure_folder")[-1] == ("ensure_folder", "Download\\NewFolder")
    qtbot.waitUntil(lambda: "Created folder 'NewFolder'" in page.status_label.text(), timeout=3000)
    qtbot.waitUntil(lambda: "NewFolder" in names(page), timeout=3000)
    # inventory row added
    row = ctx.inventory_conn.execute(
        "SELECT * FROM phone_node WHERE rel='Download\\NewFolder'").fetchone()
    assert row is not None and row["is_dir"] == 1 and row["parent"] == "Download"
    rows = history.recent(ctx.jobstore_conn, 10)
    assert rows[0]["kind"] == "housekeeping.new_folder"
    assert rows[0]["detail"]["action"] == "new_folder"
    assert rows[0]["detail"]["to"] == "Download\\NewFolder"
    assert rows[0]["detail"]["outcome"] == "ok"
    page.shutdown_thumbs()


def test_new_folder_duplicate_rejected_without_provider_call(qtbot, tmp_path, monkeypatch):
    provider = FakeProvider([("Download\\a.txt", 100), ("Download\\b.jpg", 2048),
                             ("Download\\dir\\c.txt", 10)])
    ctx, page = make_page(qtbot, tmp_path, provider)
    open_download(qtbot, page)
    before = len(provider.records)
    ensure_before = len(provider_calls(provider, "ensure_folder"))
    monkeypatch.setattr(browse_mod.QInputDialog, "getText",
                        staticmethod(lambda *a, **k: ("DIR", True)))  # casefold duplicate
    page.new_folder()
    assert page.status_label.text() == "A file with that name already exists"
    assert len(provider_calls(provider, "ensure_folder")) == ensure_before
    assert len(provider.records) == before
    assert [r for r in history.recent(ctx.jobstore_conn, 10)
            if r["kind"] == "housekeeping.new_folder"] == []
    # empty / invalid / cancelled prompts also do nothing
    monkeypatch.setattr(browse_mod.QInputDialog, "getText",
                        staticmethod(lambda *a, **k: ("   ", True)))
    page.new_folder()
    assert page.status_label.text() == "Enter a name"
    monkeypatch.setattr(browse_mod.QInputDialog, "getText",
                        staticmethod(lambda *a, **k: ("bad/name", True)))
    page.new_folder()
    assert "Invalid name" in page.status_label.text()
    monkeypatch.setattr(browse_mod.QInputDialog, "getText",
                        staticmethod(lambda *a, **k: ("Valid", False)))
    page.new_folder()
    assert len(provider_calls(provider, "ensure_folder")) == ensure_before
    page.shutdown_thumbs()


def test_rename_duplicate_rejected_without_provider_call(qtbot, tmp_path, monkeypatch):
    provider = FakeProvider([("Download\\a.txt", 100), ("Download\\b.jpg", 2048),
                             ("Download\\dir\\c.txt", 10)])
    ctx, page = make_page(qtbot, tmp_path, provider)
    open_download(qtbot, page)
    select_names(page, ["a.txt"])
    monkeypatch.setattr(browse_mod.QInputDialog, "getText",
                        staticmethod(lambda *a, **k: ("B.JPG", True)))
    page.rename_selected()
    assert page.status_label.text() == "A file with that name already exists"
    assert provider_calls(provider, "shell_rename") == []
    assert history.recent(ctx.jobstore_conn, 10) == []
    page.shutdown_thumbs()


def test_rename_success_updates_provider_inventory_history_and_thumbs(qtbot, tmp_path, monkeypatch):
    provider = FakeProvider([("Download\\a.txt", 100), ("Download\\b.jpg", 2048),
                             ("Download\\dir\\c.txt", 10)])
    ctx, page = make_page(qtbot, tmp_path, provider)
    open_download(qtbot, page)
    # Seed a cached thumbnail keyed on the old path to prove invalidation.
    old_key = thumb_key("Download\\a.txt", 100, "2025-01-01T00:00:00Z")
    from PySide6.QtGui import QImage
    img = QImage(40, 40, QImage.Format_RGB32)
    img.fill(0)
    page.thumbs.store.put(old_key, img)
    assert page.thumbs.store.has(old_key)
    select_names(page, ["a.txt"])
    monkeypatch.setattr(browse_mod.QInputDialog, "getText",
                        staticmethod(lambda *a, **k: ("renamed.txt", True)))
    page.rename_selected()
    qtbot.waitUntil(lambda: bool(provider_calls(provider, "shell_rename")), timeout=3000)
    assert provider_calls(provider, "shell_rename")[-1] == ("shell_rename", "Download\\a.txt", "renamed.txt")
    qtbot.waitUntil(lambda: "Renamed to 'renamed.txt'" in page.status_label.text(), timeout=3000)
    qtbot.waitUntil(lambda: "renamed.txt" in names(page), timeout=3000)
    assert "a.txt" not in names(page)
    assert "Download\\renamed.txt" in provider.tree
    assert "Download\\a.txt" not in provider.tree
    # inventory row updated
    new_row = ctx.inventory_conn.execute(
        "SELECT * FROM phone_node WHERE rel='Download\\renamed.txt'").fetchone()
    assert new_row is not None and new_row["parent"] == "Download"
    assert ctx.inventory_conn.execute(
        "SELECT 1 FROM phone_node WHERE rel='Download\\a.txt'").fetchone() is None
    # thumbnail cache invalidated
    assert not page.thumbs.store.has(old_key)
    rows = history.recent(ctx.jobstore_conn, 10)
    assert rows[0]["kind"] == "housekeeping.rename"
    detail = rows[0]["detail"]
    assert detail["from"] == "Download\\a.txt"
    assert detail["to"] == "Download\\renamed.txt"
    assert detail["outcome"] == "ok"
    page.shutdown_thumbs()


def test_rename_folder_updates_descendants_in_inventory(qtbot, tmp_path, monkeypatch):
    provider = FakeProvider([("Download\\a.txt", 100), ("Download\\b.jpg", 2048),
                             ("Download\\dir\\c.txt", 10)])
    ctx, page = make_page(qtbot, tmp_path, provider)
    open_download(qtbot, page)
    select_names(page, ["dir"])
    monkeypatch.setattr(browse_mod.QInputDialog, "getText",
                        staticmethod(lambda *a, **k: ("dir2", True)))
    page.rename_selected()
    qtbot.waitUntil(lambda: "Renamed to 'dir2'" in page.status_label.text(), timeout=3000)
    rels = {r["rel"] for r in ctx.inventory_conn.execute(
        "SELECT rel FROM phone_node WHERE rel LIKE 'Download\\dir%'").fetchall()}
    assert "Download\\dir2" in rels and "Download\\dir2\\c.txt" in rels
    assert "Download\\dir" not in rels and "Download\\dir\\c.txt" not in rels
    child = ctx.inventory_conn.execute(
        "SELECT * FROM phone_node WHERE rel='Download\\dir2\\c.txt'").fetchone()
    assert child is not None and child["parent"] == "Download\\dir2"
    page.shutdown_thumbs()


def test_rename_provider_refusal_reported_and_recorded(qtbot, tmp_path, monkeypatch):
    provider = FakeProvider([("Download\\a.txt", 100), ("Download\\b.jpg", 2048),
                             ("Download\\dir\\c.txt", 10)])
    ctx, page = make_page(qtbot, tmp_path, provider)
    open_download(qtbot, page)
    # Create a sibling directly in the provider (stale listing: model doesn't know it).
    provider.tree["Download\\hidden.txt"] = Entry(
        "hidden.txt", False, 5, "2025-01-01T00:00:00Z", False, "Download\\hidden.txt")
    select_names(page, ["a.txt"])
    monkeypatch.setattr(browse_mod.QInputDialog, "getText",
                        staticmethod(lambda *a, **k: ("hidden.txt", True)))
    page.rename_selected()
    qtbot.waitUntil(lambda: "Rename failed" in page.status_label.text(), timeout=3000)
    assert "already exists" in page.status_label.text()
    assert "Download\\a.txt" in provider.tree  # unchanged
    row = ctx.inventory_conn.execute(
        "SELECT 1 FROM phone_node WHERE rel='Download\\a.txt'").fetchone()
    assert row is not None
    detail = history.recent(ctx.jobstore_conn, 5)[0]["detail"]
    assert detail["action"] == "rename" and detail["outcome"] == "refused"
    assert detail["reason"] == "name_exists"
    page.shutdown_thumbs()


def test_rename_source_missing_diagnosed_separately(qtbot, tmp_path, monkeypatch):
    provider = FakeProvider([("Download\\a.txt", 100), ("Download\\b.jpg", 2048),
                             ("Download\\dir\\c.txt", 10)])
    ctx, page = make_page(qtbot, tmp_path, provider)
    open_download(qtbot, page)
    # Simulate the phone item vanishing after the listing was shown (stale UI).
    del provider.tree["Download\\a.txt"]
    select_names(page, ["a.txt"])
    monkeypatch.setattr(browse_mod.QInputDialog, "getText",
                        staticmethod(lambda *a, **k: ("fresh.txt", True)))
    page.rename_selected()
    qtbot.waitUntil(lambda: "Rename failed" in page.status_label.text(), timeout=3000)
    assert "no longer exists" in page.status_label.text()
    detail = history.recent(ctx.jobstore_conn, 5)[0]["detail"]
    assert detail["outcome"] == "refused" and detail["reason"] == "source_missing"
    page.shutdown_thumbs()


def test_rename_recomputes_ext_kind_cls_for_extension_and_hidden_folder(qtbot, tmp_path, monkeypatch):
    from filetransfermanager.core.rules import classify_kind
    provider = FakeProvider([("Download\\a.txt", 100), ("Download\\b.jpg", 2048),
                             ("Download\\dir\\c.txt", 10)])
    ctx, page = make_page(qtbot, tmp_path, provider)
    open_download(qtbot, page)
    select_names(page, ["a.txt"])
    monkeypatch.setattr(browse_mod.QInputDialog, "getText",
                        staticmethod(lambda *a, **k: ("a.png", True)))
    page.rename_selected()
    qtbot.waitUntil(lambda: "Renamed to 'a.png'" in page.status_label.text(), timeout=3000)
    row = ctx.inventory_conn.execute(
        "SELECT * FROM phone_node WHERE rel='Download\\a.png'").fetchone()
    assert row is not None
    assert row["ext"] == "png"
    assert row["kind"] == classify_kind("png") == "photos"
    assert row["cls"] == "keep"

    qtbot.waitUntil(lambda: "dir" in names(page), timeout=3000)
    select_names(page, ["dir"])
    monkeypatch.setattr(browse_mod.QInputDialog, "getText",
                        staticmethod(lambda *a, **k: (".Hidden", True)))
    page.rename_selected()
    qtbot.waitUntil(lambda: "Renamed to '.Hidden'" in page.status_label.text(), timeout=3000)
    folder_row = ctx.inventory_conn.execute(
        "SELECT * FROM phone_node WHERE rel='Download\\.Hidden'").fetchone()
    child_row = ctx.inventory_conn.execute(
        "SELECT * FROM phone_node WHERE rel='Download\\.Hidden\\c.txt'").fetchone()
    assert folder_row is not None and folder_row["is_dir"] == 1
    assert folder_row["cls"] == "skip_hidden"
    assert folder_row["ext"] == "" and folder_row["kind"] == "other"
    assert child_row is not None and child_row["cls"] == "skip_dir"
    assert child_row["ext"] == "txt" and child_row["kind"] == classify_kind("txt") == "docs"
    page.shutdown_thumbs()


class FakeConfirm:
    accepted = True
    seen = []

    def __init__(self, names, parent=None):
        FakeConfirm.seen.append(list(names))

    def exec(self):
        return QDialog.Accepted if FakeConfirm.accepted else QDialog.Rejected


def test_delete_multi_select_confirm_provider_calls_history_inventory(qtbot, tmp_path, monkeypatch):
    provider = FakeProvider([("Download\\a.txt", 100), ("Download\\b.jpg", 2048),
                             ("Download\\dir\\c.txt", 10)])
    ctx, page = make_page(qtbot, tmp_path, provider)
    open_download(qtbot, page)
    FakeConfirm.accepted = True
    FakeConfirm.seen = []
    monkeypatch.setattr(browse_mod, "DeleteConfirmDialog", FakeConfirm)
    select_names(page, ["a.txt", "b.jpg"])
    page.delete_selected()
    qtbot.waitUntil(lambda: len(provider_calls(provider, "delete_on_phone")) == 2, timeout=3000)
    qtbot.waitUntil(lambda: "Deleted 2 item(s)" in page.status_label.text(), timeout=3000)
    assert FakeConfirm.seen == [["a.txt", "b.jpg"]] or set(FakeConfirm.seen[0]) == {"a.txt", "b.jpg"}
    delete_rels = {r[1] for r in provider_calls(provider, "delete_on_phone")}
    assert delete_rels == {"Download\\a.txt", "Download\\b.jpg"}
    assert "a.txt" not in provider.tree and "b.jpg" not in provider.tree
    assert len(provider_calls(provider, "delete_on_phone")) == 2  # one call per selected item
    qtbot.waitUntil(lambda: "a.txt" not in names(page) and "b.jpg" not in names(page), timeout=3000)
    for rel in ("Download\\a.txt", "Download\\b.jpg"):
        assert ctx.inventory_conn.execute(
            "SELECT 1 FROM phone_node WHERE rel=?", (rel,)).fetchone() is None
    assert ctx.inventory_conn.execute(
        "SELECT 1 FROM phone_node WHERE rel='Download\\dir'").fetchone() is not None
    row = history.recent(ctx.jobstore_conn, 5)[0]
    assert row["kind"] == "housekeeping.delete"
    assert row["detail"]["action"] == "delete"
    assert row["detail"]["count"] == 2 and row["detail"]["deleted"] == 2
    assert row["detail"]["outcome"] == "ok"
    assert {i["rel"] for i in row["detail"]["items"]} == {"Download\\a.txt", "Download\\b.jpg"}
    page.shutdown_thumbs()


def test_delete_cancelled_in_confirm_changes_nothing(qtbot, tmp_path, monkeypatch):
    provider = FakeProvider([("Download\\a.txt", 100), ("Download\\b.jpg", 2048),
                             ("Download\\dir\\c.txt", 10)])
    ctx, page = make_page(qtbot, tmp_path, provider)
    open_download(qtbot, page)
    FakeConfirm.accepted = False
    monkeypatch.setattr(browse_mod, "DeleteConfirmDialog", FakeConfirm)
    select_names(page, ["a.txt"])
    page.delete_selected()
    qtbot.wait(100)
    assert provider_calls(provider, "delete_on_phone") == []
    assert "Download\\a.txt" in provider.tree
    assert history.recent(ctx.jobstore_conn, 5) == []
    page.shutdown_thumbs()


def test_delete_pending_reports_unconfirmed_and_refreshes_listing(qtbot, tmp_path, monkeypatch):
    class DeletePendingProvider(FakeProvider):
        def __init__(self, *a, actually_delete=False, **k):
            super().__init__(*a, **k)
            self.actually_delete = actually_delete

        def delete_on_phone(self, rel):
            rel = norm_rel(rel)
            self.records.append(("delete_on_phone", rel))
            if self.actually_delete:
                self.tree.pop(rel, None)  # the verb DID run, then timed out
            raise FileTransferManagerError("delete_pending", "delete verb may be blocked", True)

    provider = DeletePendingProvider([("Download\\a.txt", 100), ("Download\\b.jpg", 2048),
                                      ("Download\\dir\\c.txt", 10)])
    ctx, page = make_page(qtbot, tmp_path, provider)
    open_download(qtbot, page)
    FakeConfirm.accepted = True
    monkeypatch.setattr(browse_mod, "DeleteConfirmDialog", FakeConfirm)
    select_names(page, ["a.txt"])
    page.delete_selected()
    qtbot.waitUntil(lambda: "Phone did not confirm the delete" in page.status_label.text(),
                    timeout=3000)
    assert "nothing was deleted" not in page.status_label.text()
    # listing is refreshed/invalidated even with no confirmed deletion
    qtbot.waitUntil(lambda: bool([r for r in provider.records if r[0] == "list_dir"
                                  and r[1] == "Download"]), timeout=3000)
    qtbot.waitUntil(lambda: "a.txt" in names(page), timeout=3000)  # still there on the phone
    assert "Download\\a.txt" in provider.tree
    assert ctx.inventory_conn.execute(
        "SELECT 1 FROM phone_node WHERE rel='Download\\a.txt'").fetchone() is not None
    row = history.recent(ctx.jobstore_conn, 5)[0]
    assert row["kind"] == "housekeeping.delete"
    assert row["detail"]["outcome"] == "failed"
    assert row["detail"]["error"]["code"] == "delete_pending"
    assert row["detail"]["deleted"] == 0
    assert "did not confirm" in row["summary"]
    page.shutdown_thumbs()


def test_delete_pending_that_actually_deleted_reconciles_listing_and_inventory(
        qtbot, tmp_path, monkeypatch):
    class DeletePendingProvider(FakeProvider):
        def delete_on_phone(self, rel):
            rel = norm_rel(rel)
            self.records.append(("delete_on_phone", rel))
            self.tree.pop(rel, None)  # delete succeeded on the phone, then the call timed out
            raise FileTransferManagerError("delete_pending", "delete verb may be blocked", True)

    provider = DeletePendingProvider([("Download\\a.txt", 100), ("Download\\b.jpg", 2048),
                                      ("Download\\dir\\c.txt", 10)])
    ctx, page = make_page(qtbot, tmp_path, provider)
    open_download(qtbot, page)
    FakeConfirm.accepted = True
    monkeypatch.setattr(browse_mod, "DeleteConfirmDialog", FakeConfirm)
    select_names(page, ["a.txt"])
    page.delete_selected()
    qtbot.waitUntil(lambda: "Phone did not confirm the delete" in page.status_label.text(),
                    timeout=3000)
    # refresh shows it is gone -> model row and inventory row are reconciled away
    qtbot.waitUntil(lambda: ctx.inventory_conn.execute(
        "SELECT 1 FROM phone_node WHERE rel='Download\\a.txt'").fetchone() is None, timeout=3000)
    assert "a.txt" not in names(page)
    assert ctx.inventory_conn.execute(
        "SELECT 1 FROM phone_node WHERE rel='Download\\a.txt'").fetchone() is None
    page.shutdown_thumbs()


def test_delete_partial_failure_reports_deleted_and_rest(qtbot, tmp_path, monkeypatch):
    class FailSecondProvider(FakeProvider):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.calls = 0

        def delete_on_phone(self, rel):
            self.calls += 1
            self.records.append(("delete_on_phone", norm_rel(rel)))
            if self.calls >= 2:
                raise FileTransferManagerError("delete_pending", "blocked", True)
            del self.tree[norm_rel(rel)]

    provider = FailSecondProvider([("Download\\a.txt", 100), ("Download\\b.jpg", 2048),
                                   ("Download\\dir\\c.txt", 10)])
    ctx, page = make_page(qtbot, tmp_path, provider)
    open_download(qtbot, page)
    FakeConfirm.accepted = True
    monkeypatch.setattr(browse_mod, "DeleteConfirmDialog", FakeConfirm)
    select_names(page, ["a.txt", "b.jpg"])
    page.delete_selected()
    qtbot.waitUntil(lambda: "phone did not confirm the rest" in page.status_label.text(),
                    timeout=3000)
    assert "Deleted 1 item(s)" in page.status_label.text()
    assert "1 item(s) unconfirmed (delete_pending)" in page.status_label.text()
    detail = history.recent(ctx.jobstore_conn, 5)[0]["detail"]
    assert detail["outcome"] == "partial"
    assert detail["deleted"] == 1
    # exactly one row removed from inventory, one remains
    remaining = [rel for rel in ("Download\\a.txt", "Download\\b.jpg")
                 if ctx.inventory_conn.execute("SELECT 1 FROM phone_node WHERE rel=?", (rel,)).fetchone()]
    assert len(remaining) == 1
    page.shutdown_thumbs()


def test_delete_unsupported_disables_control_with_tooltip(qtbot, tmp_path, monkeypatch):
    class UnsupportedProvider(FakeProvider):
        def delete_on_phone(self, rel):
            self.records.append(("delete_on_phone", norm_rel(rel)))
            raise FileTransferManagerError("unsupported", "delete verb unavailable")

    provider = UnsupportedProvider([("Download\\a.txt", 100), ("Download\\b.jpg", 2048),
                                    ("Download\\dir\\c.txt", 10)])
    ctx, page = make_page(qtbot, tmp_path, provider)
    open_download(qtbot, page)
    FakeConfirm.accepted = True
    monkeypatch.setattr(browse_mod, "DeleteConfirmDialog", FakeConfirm)
    select_names(page, ["a.txt"])
    assert page.delete_btn.isEnabled()
    page.delete_selected()
    qtbot.waitUntil(lambda: not page.delete_btn.isEnabled(), timeout=3000)
    assert page.delete_btn.toolTip() != ""
    assert "Phone refused the delete \u2014 nothing was deleted" in page.status_label.text()
    assert "does not allow deleting" in page.status_label.text()
    assert "Download\\a.txt" in provider.tree
    page.shutdown_thumbs()


def test_delete_more_than_20_requires_typed_confirmation_flow(qtbot, tmp_path, monkeypatch):
    entries = [(f"Download\\f{i:02d}.txt", 10 + i) for i in range(21)]
    provider = FakeProvider(entries)
    ctx, page = make_page(qtbot, tmp_path, provider, seed=False)
    page._phone_rel = "Download"
    page.refresh_phone()
    qtbot.waitUntil(lambda: page.phone_model.rowCount() == 21, timeout=3000)
    page.phone_view.selectAll()
    seen = {}

    def drive_real_dialog(dialog_self):
        seen["requires_typed"] = dialog_self.requires_typed
        seen["initial_ok_enabled"] = dialog_self.ok_button.isEnabled()
        seen["names_count"] = len(dialog_self.names)
        dialog_self.accept()  # no phrase typed -> must not accept
        seen["after_empty_accept"] = dialog_self.result() == QDialog.Accepted
        dialog_self.confirm_edit.setText("delete")
        seen["wrong_case_ok_enabled"] = dialog_self.ok_button.isEnabled()
        dialog_self.accept()
        seen["after_wrong_accept"] = dialog_self.result() == QDialog.Accepted
        dialog_self.confirm_edit.setText("DELETE")
        seen["correct_ok_enabled"] = dialog_self.ok_button.isEnabled()
        dialog_self.accept()
        return dialog_self.result()

    monkeypatch.setattr(DeleteConfirmDialog, "exec", drive_real_dialog)
    page.delete_selected()
    qtbot.waitUntil(lambda: len(provider_calls(provider, "delete_on_phone")) == 21, timeout=8000)
    assert seen["requires_typed"] is True
    assert seen["initial_ok_enabled"] is False
    assert seen["after_empty_accept"] is False
    assert seen["wrong_case_ok_enabled"] is False
    assert seen["after_wrong_accept"] is False
    assert seen["correct_ok_enabled"] is True
    assert seen["names_count"] == 21
    qtbot.waitUntil(lambda: "Deleted 21 item(s)" in page.status_label.text(), timeout=5000)
    assert len(provider_calls(provider, "delete_on_phone")) == 21
    page.shutdown_thumbs()


def test_delete_confirm_dialog_widget_threshold(qtbot):
    small = DeleteConfirmDialog([f"file{i}.txt" for i in range(20)])
    qtbot.addWidget(small)
    assert small.requires_typed is False
    assert small.ok_button.isEnabled()
    assert not small.confirm_edit.isVisibleTo(small)
    assert not small.hint_label.isVisibleTo(small)
    assert "Delete 20 items from the phone?" == small.headline_label.text()

    big = DeleteConfirmDialog([f"file{i}.txt" for i in range(21)])
    qtbot.addWidget(big)
    assert big.requires_typed is True
    assert not big.ok_button.isEnabled()
    assert big.confirm_edit.isVisibleTo(big)
    assert big.hint_label.isVisibleTo(big)
    big.confirm_edit.setText("delete")
    assert not big.ok_button.isEnabled()
    big.confirm_edit.setText("DELETE")
    assert big.ok_button.isEnabled()
    big.ok_button.click()
    assert big.result() == QDialog.Accepted


def test_controls_disabled_with_tooltip_when_provider_lacks_capability(qtbot, tmp_path):
    class NoDeleteProvider(FakeProvider):
        delete_on_phone = None

    provider = NoDeleteProvider([("Download\\a.txt", 100), ("Download\\b.jpg", 2048),
                                 ("Download\\dir\\c.txt", 10)])
    ctx, page = make_page(qtbot, tmp_path, provider)
    open_download(qtbot, page)
    select_names(page, ["a.txt"])
    assert page.delete_btn.isEnabled() is False
    assert "does not support deleting" in page.delete_btn.toolTip()
    assert page.rename_btn.isEnabled() is True
    assert page.new_folder_btn.isEnabled() is True

    class NoEnsureProvider(FakeProvider):
        def __init__(self, entries=None):
            super().__init__(entries)
            self.ensure_folder = None

    provider2 = NoEnsureProvider([("Download\\a.txt", 100)])
    ctx2, page2 = make_page(qtbot, tmp_path / "two", provider2)
    page2._phone_rel = "Download"
    page2.refresh_phone()
    qtbot.waitUntil(lambda: page2.phone_model.rowCount() == 1, timeout=3000)
    assert page2.new_folder_btn.isEnabled() is False
    assert "does not support creating folders" in page2.new_folder_btn.toolTip()
    # Selecting nothing disables rename/delete, tooltips stay empty when supported.
    page2.phone_view.clearSelection()
    assert page2.rename_btn.isEnabled() is False
    assert page2.delete_btn.isEnabled() is False
    page.shutdown_thumbs()
    page2.shutdown_thumbs()


def test_rename_unsupported_disables_control(qtbot, tmp_path, monkeypatch):
    class NoRenameProvider(FakeProvider):
        def shell_rename(self, rel, new_name):
            raise FileTransferManagerError("unsupported", "rename verb unavailable")

    provider = NoRenameProvider([("Download\\a.txt", 100), ("Download\\b.jpg", 2048),
                                 ("Download\\dir\\c.txt", 10)])
    ctx, page = make_page(qtbot, tmp_path, provider)
    open_download(qtbot, page)
    select_names(page, ["a.txt"])
    monkeypatch.setattr(browse_mod.QInputDialog, "getText",
                        staticmethod(lambda *a, **k: ("renamed.txt", True)))
    page.rename_selected()
    qtbot.waitUntil(lambda: not page.rename_btn.isEnabled(), timeout=3000)
    assert page.rename_btn.toolTip() != ""
    assert page.status_label.text() == "This phone does not allow renaming."
    page.shutdown_thumbs()


def test_build_context_wires_history_connection_and_transfer_hook(tmp_path, fake_provider):
    cfg = Config(device=fake_provider.device, dest_root=str(tmp_path / "dest"))
    ctx = build_context(provider=fake_provider, config=cfg, state_dir=tmp_path / "state",
                        start_transfer=False)
    try:
        assert ctx.history_conn is not None
        ctx.record_history("housekeeping.new_folder", "Created folder 'X'", {"action": "new_folder"})
        rows = history.recent(ctx.history_conn, 5)
        assert rows[0]["kind"] == "housekeeping.new_folder"
        # The TransferService history hook is wired to the same history table.
        assert callable(ctx.transfer.history)
        ctx.transfer._history("transfer.resumed", "Resumed 1 waiting transfer(s) on A34", {"job_ids": [1]})
        rows = history.recent(ctx.history_conn, 5)
        assert rows[0]["kind"] == "transfer.resumed"
        assert rows[0]["detail"] == {"job_ids": [1]}
    finally:
        ctx.shutdown()


def test_transfer_history_hook_records_resume_and_abort(tmp_path):
    import time

    provider = FakeProvider([("Download\\gone.bin", 4096)])
    provider.disconnect_at(100)
    conn = jobstore.connect(tmp_path / "jobs.db")
    cfg = Config(device=provider.device, dest_root=str(tmp_path / "dest"))
    recorded = []
    service = TransferService(provider, conn, cfg, sleep=lambda s: None,
                              history=lambda kind, summary, detail=None: recorded.append((kind, summary, detail)))
    service.start()
    try:
        dest = tmp_path / "dest" / "gone.bin"
        dest.parent.mkdir(parents=True, exist_ok=True)
        service.enqueue_phone_to_pc("Download\\gone.bin", str(dest), size=4096)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and service.waiting_device is None:
            time.sleep(0.02)
        assert service.waiting_device == provider.device
        service.device_reconnected(provider.device)
        resumed = [r for r in recorded if r[0] == "transfer.resumed"]
        assert len(resumed) == 1 and resumed[0][2]["job_ids"]
    finally:
        service.stop()
        conn.close()

    class FailingProvider(FakeProvider):
        def copy_from_phone(self, rel, dest, *, expected, progress, cancel):
            raise FileTransferManagerError("source_gone", rel, False)

    failing = FailingProvider([(f"Download\\f{i}.bin", 10) for i in range(9)])
    conn2 = jobstore.connect(tmp_path / "jobs2.db")
    entries = []
    service2 = TransferService(failing, conn2, cfg, sleep=lambda s: None,
                               history=lambda kind, summary, detail=None: entries.append((kind, summary, detail)))
    service2.start()
    try:
        for i in range(8):
            service2.enqueue_phone_to_pc(f"Download\\f{i}.bin", str(tmp_path / "dest" / f"f{i}.bin"), size=10)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not service2.aborted:
            time.sleep(0.02)
        assert service2.aborted is True
        aborted = [r for r in entries if r[0] == "transfer.aborted"]
        assert len(aborted) == 1
        assert aborted[0][2]["consecutive_failures"] == 8
    finally:
        service2.stop()
        conn2.close()

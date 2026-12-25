"""Phase 5: Sync page + tray Sync now (offscreen pytest-qt, FakeProvider, temp dirs)."""
from __future__ import annotations

import threading
import time
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Signal

from filetransfermanager.core import inventory, jobstore
from filetransfermanager.core.config import Config
from filetransfermanager.mtp.fake import FakeProvider
from filetransfermanager.services.transfer import TransferService
from filetransfermanager.ui.context import AppContext
from filetransfermanager.ui.dedupe_dialog import DedupeDialog
from filetransfermanager.ui.main_window import MainWindow
from filetransfermanager.ui.pages.sync import (
    SyncPage, format_eta, format_run_label, format_scan_progress,
)


class FakeTray(QObject):
    messageClicked = Signal()
    activated = Signal(object)

    def __init__(self, *, supports_messages: bool = True) -> None:
        super().__init__()
        self.messages: list[tuple] = []
        self.menu = None
        self.icon = None
        self.tooltip = ""
        self.visible = False
        self._supports_messages = supports_messages

    def setIcon(self, icon):
        self.icon = icon

    def setToolTip(self, text):
        self.tooltip = text

    def setContextMenu(self, menu):
        self.menu = menu

    def supportsMessages(self):
        return self._supports_messages

    def showMessage(self, title, message, icon=None, ms=0):
        self.messages.append((title, message, icon, ms))

    def show(self):
        self.visible = True

    def hide(self):
        self.visible = False

    def isVisible(self):
        return self.visible


class RecordingProvider(FakeProvider):
    """Records which thread every provider I/O call ran on (GUI-thread guard)."""

    def __init__(self, entries, delay: float = 0.0):
        super().__init__(entries)
        self.delay = delay
        self.call_threads: list[tuple[str, int]] = []

    def list_dir(self, rel):
        self.call_threads.append(("list_dir", threading.get_ident()))
        if self.delay:
            time.sleep(self.delay)
        return super().list_dir(rel)

    def copy_from_phone(self, rel, dest, *, expected, progress, cancel):
        self.call_threads.append(("copy_from_phone", threading.get_ident()))
        if self.delay:
            time.sleep(self.delay)
        return super().copy_from_phone(rel, dest, expected=expected, progress=progress, cancel=cancel)


def make_ctx(tmp_path, provider, *, dest_root=None):
    cfg = Config(device=provider.device, dest_root=str(dest_root or (tmp_path / "dest")))
    inv = inventory.connect(tmp_path / "inventory.db")
    jobs = jobstore.connect(tmp_path / "jobs.db")
    service = TransferService(provider, jobs, cfg, sleep=lambda s: None)
    return AppContext(config=cfg, provider=provider, inventory_conn=inv, jobstore_conn=jobs,
                      transfer=service, state_dir=tmp_path / "state", owns_provider=False)


def teardown(page, ctx):
    try:
        page.stop()
    except Exception:
        pass
    try:
        ctx.transfer.stop()
    except Exception:
        pass


def wait_until(qtbot, predicate, timeout=8000):
    qtbot.waitUntil(predicate, timeout=timeout)


# -- formatting units ----------------------------------------------------------------------

def test_label_formatting_units():
    assert format_scan_progress(1204, 26311) == "Scanned 1,204 folders \u00b7 26,311 items"
    assert format_eta(102) == "1:42"
    assert format_eta(3725) == "1:02:05"
    assert format_eta(None) == "--:--"
    assert format_eta(-5) == "--:--"
    label = format_run_label(318, 1204, 432_537_548, 1_932_735_283, 14_900_000, 102)
    assert label.startswith("Copied 318/1,204 \u00b7 ")
    assert "412.5 MB of 1.8 GB" in label
    assert "14.2 MB/s" in label
    assert label.endswith("ETA 1:42")
    zero = format_run_label(0, 0, 0, 0, 0, None)
    assert zero == "Copied 0/0 \u00b7 0 B of 0 B \u00b7 0 B/s \u00b7 ETA --:--"


# -- page flow ------------------------------------------------------------------------------

def test_scan_populates_preview_counters_and_to_copy_list(qtbot, tmp_path):
    provider = RecordingProvider([
        ("Download\\new1.txt", 100),
        ("Download\\new2.jpg", 2048),
        ("Download\\present.jpg", 512),
        ("Download\\dup.jpg", 777),
        ("Download\\skip.exe", 10),
        ("Download\\.hidden", 5),
        ("Download\\zero.jpg", 0),
        ("Pictures\\new.jpg", 300),
    ])
    dest = tmp_path / "dest" / provider.device
    (dest / "Download").mkdir(parents=True)
    (dest / "Download" / "present.jpg").write_bytes(b"p" * 512)
    (dest / "Other").mkdir()
    (dest / "Other" / "dup.jpg").write_bytes(b"d" * 777)
    ctx = make_ctx(tmp_path, provider)
    page = SyncPage(ctx)
    qtbot.addWidget(page)
    try:
        page.start_scan()
        wait_until(qtbot, lambda: page._scan_worker is None and "plan ready" in page.scan_label.text())
        assert page.run_btn.isEnabled() is True
        assert page.scan_btn.isEnabled() is True
        assert page.cancel_btn.isEnabled() is False

        counters = {}
        for r in range(page.preview_table.rowCount()):
            counters[page.preview_table.item(r, 0).text()] = page.preview_table.item(r, 1).text()
        assert counters["Wanted on phone"] == "5"
        assert counters["Already present"] == "1"
        assert counters["To copy"].startswith("3 \u00b7 ")
        assert "duplicate 1" in counters["Duplicate-skipped"]
        assert "DUP_N 0" in counters["Duplicate-skipped"]
        assert counters["Folders to create"] == "1"
        reasons = {}
        for r in range(page.reasons_table.rowCount()):
            reasons[page.reasons_table.item(r, 0).text()] = page.reasons_table.item(r, 1).text()
        assert reasons.get("skip_ext") == "1"
        assert reasons.get("zero") == "1"
        assert reasons.get("skip_hidden") == "1"

        assert page.to_copy_table.rowCount() == 3
        rels = {page.to_copy_table.item(r, 0).text() for r in range(3)}
        assert rels == {"Download\\new1.txt", "Download\\new2.jpg", "Pictures\\new.jpg"}
        assert "3 files" in page.to_copy_label.text()
        assert "would copy=3" in page.summary_label.text()
        assert "=== Done in" in page.summary_label.text()
        assert "Scanned" in page.scan_label.text() and "plan ready" in page.scan_label.text()
        # manifest written in the state dir only; nothing copied
        assert (ctx.state_dir / "phone_manifest.csv").exists()
        assert not (dest / "Download" / "new1.txt").exists()
        assert "Destination:" in page.dest_label.text()
        assert str(dest) in page.dest_label.text()
        # no provider call happened on the GUI thread
        gui_thread = threading.get_ident()
        assert all(tid != gui_thread for _name, tid in provider.call_threads)
    finally:
        teardown(page, ctx)


def test_run_progress_is_determinate_and_label_uses_real_numbers(qtbot, tmp_path):
    entries = [(f"Download\\f{i}.txt", 1000 * (i + 1)) for i in range(5)]
    provider = RecordingProvider(entries, delay=0.06)
    ctx = make_ctx(tmp_path, provider)
    page = SyncPage(ctx)
    qtbot.addWidget(page)
    statuses: list[dict] = []
    page._relay.status_changed.connect(lambda s: statuses.append(s))
    try:
        page.start_scan()
        wait_until(qtbot, lambda: page._scan_worker is None and page.run_btn.isEnabled(), timeout=10000)
        page.start_run()
        wait_until(qtbot, lambda: page._run_worker is None and page.summary_label.text().startswith("=== Done"),
                   timeout=15000)
        assert page.run_btn.isEnabled() is False
        assert page.scan_btn.isEnabled() is True
        assert page.cancel_btn.isEnabled() is False

        running = [s for s in statuses if s.get("phase") == "running"]
        assert running, "no running status emitted"
        totals = {s["run"]["total"] for s in running}
        assert totals == {5}
        assert any(0 < s["run"]["processed"] < 5 for s in running), "no intermediate progress"
        assert any(s.get("current") for s in running)
        # label values come from the status numbers
        assert page.run_bar.maximum() == 5
        assert page.run_bar.value() == 5
        run = page.sync.status()["run"]
        final_label = format_run_label(run["copied"], run["total"], run["bytes_done"],
                                       run["bytes_total"], page.sync.status()["speed_bps"],
                                       page.sync.status()["eta_seconds"])
        assert page.run_label.text() == final_label
        assert "Copied 5/5" in page.run_label.text()
        assert "/s" in page.run_label.text() and "ETA" in page.run_label.text()
        assert "14.6 KB" in page.run_label.text()  # total bytes 15000 / 1024

        summary = page.summary_label.text()
        assert summary.startswith("=== Done in ")
        assert "on phone (wanted)=5" in summary
        assert "copied=5" in summary and "failed=0" in summary
        # all files copied with exact sizes
        root = tmp_path / "dest" / provider.device / "Download"
        for i in range(5):
            assert (root / f"f{i}.txt").stat().st_size == 1000 * (i + 1)
        # provider calls all happened off the GUI thread
        gui_thread = threading.get_ident()
        assert provider.call_threads
        assert all(tid != gui_thread for _name, tid in provider.call_threads)
        # last-run label eventually shows the history row
        page.refresh_last_run()
        wait_until(qtbot, lambda: "Last sync:" in page.last_run_label.text()
                   and "copied=5" in page.last_run_label.text())
        # a second run is not started from the same plan (button stays disabled)
        assert page.run_btn.isEnabled() is False
    finally:
        teardown(page, ctx)


def test_gui_event_loop_not_blocked_during_run(qtbot, tmp_path):
    entries = [(f"Download\\g{i}.txt", 2000) for i in range(6)]
    provider = RecordingProvider(entries, delay=0.08)
    ctx = make_ctx(tmp_path, provider)
    page = SyncPage(ctx)
    qtbot.addWidget(page)
    try:
        page.start_scan()
        wait_until(qtbot, lambda: page._scan_worker is None and page.run_btn.isEnabled(), timeout=10000)
        gaps: list[float] = []
        last = [time.monotonic()]
        timer = QTimer()
        timer.setInterval(10)
        timer.timeout.connect(lambda: (gaps.append(time.monotonic() - last[0]), last.__setitem__(0, time.monotonic())))
        timer.start()
        page.start_run()
        wait_until(qtbot, lambda: page._run_worker is None and page.summary_label.text().startswith("=== Done"),
                   timeout=15000)
        timer.stop()
        assert gaps
        assert max(gaps) < 0.5, f"GUI thread blocked for {max(gaps):.3f}s"
    finally:
        teardown(page, ctx)


def test_cancel_stops_run_and_summary_reports_deferred(qtbot, tmp_path):
    entries = [(f"Download\\c{i}.txt", 4096) for i in range(6)]
    provider = RecordingProvider(entries, delay=0.12)
    ctx = make_ctx(tmp_path, provider)
    page = SyncPage(ctx)
    qtbot.addWidget(page)
    try:
        page.start_scan()
        wait_until(qtbot, lambda: page._scan_worker is None and page.run_btn.isEnabled(), timeout=10000)
        page.start_run()
        wait_until(qtbot, lambda: page.sync.status()["run"].get("processed", 0) >= 1
                   or page.sync.status()["run"].get("bytes_done", 0) > 0, timeout=5000)
        page.cancel_btn.click()
        wait_until(qtbot, lambda: page._run_worker is None and page.summary_label.text().startswith("=== Done"),
                   timeout=15000)
        status = page.sync.status()
        assert status["phase"] == "cancelled"
        assert 1 <= status["run"]["copied"] < 6
        assert status["run"]["deferred"] >= 1
        assert "deferred=" in page.summary_label.text()
        assert page.banner.isHidden() is False
        assert "cancelled" in page.banner.text().lower()
        assert page.scan_btn.isEnabled() is True
        # no queued jobs left behind
        rows = jobstore.list_jobs(ctx.jobstore_conn)
        assert all(r["state"] in ("done", "cancelled", "failed", "skip_present") for r in rows)
    finally:
        teardown(page, ctx)


def test_cancel_scan_reports_cancelled_state(qtbot, tmp_path):
    provider = RecordingProvider([("Download\\a.txt", 100), ("DCIM\\Camera\\b.jpg", 200)],
                                 delay=0.08)
    ctx = make_ctx(tmp_path, provider)
    page = SyncPage(ctx)
    qtbot.addWidget(page)
    try:
        page.start_scan()
        wait_until(qtbot, lambda: page._scan_worker is not None and page.cancel_btn.isEnabled())
        page.cancel_btn.click()
        wait_until(qtbot, lambda: page._scan_worker is None and page.scan_label.text() == "Scan cancelled.",
                   timeout=10000)
        assert page.run_btn.isEnabled() is False
        assert page.scan_btn.isEnabled() is True
        assert page.banner.isHidden() is True
    finally:
        teardown(page, ctx)


def test_scan_error_shows_plain_banner_not_traceback(qtbot, tmp_path):
    provider = RecordingProvider([("Download\\a.txt", 100)])
    provider.connected = False
    ctx = make_ctx(tmp_path, provider)
    page = SyncPage(ctx)
    qtbot.addWidget(page)
    try:
        page.start_scan()
        wait_until(qtbot, lambda: page._scan_worker is None and not page.banner.isHidden(), timeout=8000)
        assert "Phone disconnected" in page.banner.text()
        assert "Traceback" not in page.banner.text()
        assert page.scan_label.text() == "Scan failed."
        assert page.scan_btn.isEnabled() is True
        assert page.run_btn.isEnabled() is False
    finally:
        teardown(page, ctx)


def test_dedupe_button_opens_dialog(qtbot, tmp_path):
    provider = RecordingProvider([("Download\\a.txt", 10)])
    ctx = make_ctx(tmp_path, provider)
    dest = tmp_path / "dest" / provider.device / "A"
    dest.mkdir(parents=True)
    payload = b"dup" * 20
    (dest / "f.jpg").write_bytes(payload)
    (dest / "f(1).jpg").write_bytes(payload)
    page = SyncPage(ctx)
    qtbot.addWidget(page)
    try:
        page.dedupe_btn.click()
        dialog = page._dedupe_dialog
        assert isinstance(dialog, DedupeDialog)
        assert dialog.isVisible() is True
        wait_until(qtbot, lambda: dialog.plan is not None, timeout=5000)
        assert dialog.plan.remove_count == 1
        dialog.close()
    finally:
        teardown(page, ctx)


def test_scope_combo_download_subpath_limits_plan(qtbot, tmp_path):
    provider = RecordingProvider([("Download\\a.txt", 100), ("DCIM\\Camera\\b.jpg", 200)])
    ctx = make_ctx(tmp_path, provider)
    page = SyncPage(ctx)
    qtbot.addWidget(page)
    try:
        assert page.scope_combo.count() == 2
        assert "Entire phone" in page.scope_combo.itemText(0)
        page.scope_combo.setCurrentIndex(1)
        page.start_scan()
        wait_until(qtbot, lambda: page._scan_worker is None and page.run_btn.isEnabled(), timeout=8000)
        assert page.sync.status()["scan_subpath"] == "Download"
        assert page.to_copy_table.rowCount() == 1
        assert page.to_copy_table.item(0, 0).text() == "Download\\a.txt"
    finally:
        teardown(page, ctx)


def test_resume_button_appears_for_leftover_jobs_and_resumes(qtbot, tmp_path):
    provider = RecordingProvider([("Download\\leftover.txt", 512)])
    ctx = make_ctx(tmp_path, provider)
    dest = tmp_path / "dest" / provider.device / "Download" / "leftover.txt"
    jobstore.enqueue(ctx.jobstore_conn, "phone_to_pc", "Download\\leftover.txt", str(dest), 512,
                     "leftover.txt")
    page = SyncPage(ctx)
    qtbot.addWidget(page)
    try:
        wait_until(qtbot, lambda: not page.resume_btn.isHidden()
                   and "Resume 1" in page.resume_btn.text(), timeout=5000)
        page.resume_btn.click()
        wait_until(qtbot, lambda: page._run_worker is None
                   and page.summary_label.text().startswith("=== Done"), timeout=10000)
        assert dest.exists() and dest.stat().st_size == 512
        assert "copied=1" in page.summary_label.text()
        assert page.run_btn.isEnabled() is False
    finally:
        teardown(page, ctx)


# -- nav + tray -----------------------------------------------------------------------------

def test_nav_includes_sync_and_tray_sync_now_runs(qtbot, tmp_path):
    provider = RecordingProvider([("Download\\t1.txt", 300), ("Download\\t2.jpg", 600)], delay=0.05)
    ctx = make_ctx(tmp_path, provider)
    tray = FakeTray()
    window = MainWindow(ctx, start_polling=False, tray_factory=lambda: tray)
    qtbot.addWidget(window)
    try:
        assert window.pages.count() == 4
        labels = [window._nav_buttons[name].text() for name in ("home", "sync", "browse", "transfers")]
        assert labels == ["Home", "Sync", "Browse", "Transfers"]
        assert window.sync_page is window.pages.widget(1)
        assert tray.menu.actions()[1].text() == "Sync now"
        assert window.tray.sync_action.isEnabled() is True

        window.hide()
        window.tray.sync_action.trigger()
        assert window.pages.currentIndex() == 1
        assert window.isVisible() is True
        # busy -> tray action disabled while the sync runs
        wait_until(qtbot, lambda: window.sync_page.is_busy(), timeout=3000)
        assert window.tray.sync_action.isEnabled() is False
        assert window.tray.sync_action.toolTip() == "A sync is already running"

        wait_until(qtbot, lambda: window.sync_page._run_worker is None
                   and window.sync_page.summary_label.text().startswith("=== Done"), timeout=15000)
        wait_until(qtbot, lambda: window.tray.sync_action.isEnabled() is True, timeout=3000)
        assert "copied=2" in window.sync_page.summary_label.text()
        assert any(title == "Sync finished" for title, *_rest in tray.messages)
        # sync now while already busy is ignored
        window.sync_page._mode = "scan"
        window.sync_now_from_tray()
        assert window.sync_page._mode == "scan"
        window.sync_page._mode = "idle"
    finally:
        window._allow_close = True
        window.close()
        try:
            ctx.transfer.stop()
        except Exception:
            pass


def test_tray_sync_now_shows_nothing_to_copy_message(qtbot, tmp_path):
    provider = RecordingProvider([("Download\\a.txt", 100)])
    dest = tmp_path / "dest" / provider.device / "Download"
    dest.mkdir(parents=True)
    (dest / "a.txt").write_bytes(b"x" * 100)
    ctx = make_ctx(tmp_path, provider)
    tray = FakeTray()
    window = MainWindow(ctx, start_polling=False, tray_factory=lambda: tray)
    qtbot.addWidget(window)
    try:
        window.tray.sync_action.trigger()
        wait_until(qtbot, lambda: not window.sync_page.is_busy()
                   and "Nothing new to copy" in window.sync_page.run_label.text(), timeout=10000)
        assert window.sync_page.run_btn.isEnabled() is False
        assert "would copy=0" in window.sync_page.summary_label.text()
        assert window.tray.sync_action.isEnabled() is True
    finally:
        window._allow_close = True
        window.close()
        try:
            ctx.transfer.stop()
        except Exception:
            pass

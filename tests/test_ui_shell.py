"""Phase 4a: MainWindow shell driven end-to-end with FakeProvider + tmp DBs."""
from __future__ import annotations

import threading
import time

from filetransfermanager.core.config import Config
from filetransfermanager.core import jobstore
from filetransfermanager.core.errors import FileTransferManagerError
from filetransfermanager.services.transfer import TransferService
from filetransfermanager.ui.context import AppContext
from filetransfermanager.ui.main_window import MainWindow
from filetransfermanager.ui.device_pill import DevicePollWorker, default_poll_fn
from filetransfermanager.ui.pages import browse as browse_mod
from filetransfermanager.mtp.fake import FakeProvider


def make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn, *, start_transfer=True):
    cfg = Config(device=fake_provider.device, dest_root=str(tmp_path / "dest"))
    service = TransferService(fake_provider, jobstore_conn, cfg, sleep=lambda s: None)
    if start_transfer:
        service.start()
    ctx = AppContext(config=cfg, provider=fake_provider, inventory_conn=inventory_conn,
                      jobstore_conn=jobstore_conn, transfer=service, state_dir=tmp_path,
                      owns_provider=False)
    return ctx


def teardown_window(window, ctx) -> None:
    """Every MainWindow spins up a TransfersPage.SnapshotWorker + (optionally) a device-poll
    worker; both must be stopped or they leak threads across tests."""
    window.stop_device_poll()
    window.transfers_page.stop()
    ctx.transfer.stop()


def wait_for_snapshot(qtbot, page, predicate, timeout=5000) -> None:
    qtbot.waitUntil(lambda: page.latest_snapshot() is not None and predicate(page.latest_snapshot()),
                     timeout=timeout)


def test_main_window_constructs_with_fakes(qtbot, tmp_path, fake_provider, inventory_conn, jobstore_conn):
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn)
    window = MainWindow(ctx, start_polling=False)
    qtbot.addWidget(window)
    assert window.windowTitle() == f"FileTransferManager — {ctx.config.device}"
    assert window.pages.count() == 4
    teardown_window(window, ctx)


def test_create_app_sets_identity(qapp):
    from filetransfermanager.ui.app import create_app

    app = create_app()
    assert app.applicationName() == "FileTransferManager"
    assert app.organizationName() == "FileTransferManager"
    assert app.applicationDisplayName() == "FileTransferManager"


def test_nav_switches_pages(qtbot, tmp_path, fake_provider, inventory_conn, jobstore_conn):
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn)
    window = MainWindow(ctx, start_polling=False)
    qtbot.addWidget(window)
    window._nav_buttons["sync"].click()
    assert window.pages.currentIndex() == 1
    window._nav_buttons["browse"].click()
    assert window.pages.currentIndex() == 2
    window._nav_buttons["transfers"].click()
    assert window.pages.currentIndex() == 3
    window._nav_buttons["home"].click()
    assert window.pages.currentIndex() == 0
    teardown_window(window, ctx)


def test_home_scan_updates_stats(qtbot, tmp_path, fake_provider, inventory_conn, jobstore_conn):
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn)
    window = MainWindow(ctx, start_polling=False)
    qtbot.addWidget(window)
    page = window.home_page
    page.start_scan()
    qtbot.waitUntil(lambda: page._scan_worker is not None and not page._scan_worker.isRunning(),
                     timeout=5000)
    qtbot.waitUntil(lambda: "No scan yet" not in page.stats_label.text(), timeout=2000)
    assert "files" in page.stats_label.text()
    teardown_window(window, ctx)


def test_home_scan_cancel_shows_cancelled_not_warning(qtbot, tmp_path, inventory_conn,
                                                       jobstore_conn, monkeypatch):
    """Regression for review finding 6: a user cancel must not be reported as a failure."""
    class SlowProvider(FakeProvider):
        def list_dir(self, rel):
            time.sleep(0.05)
            return super().list_dir(rel)

    provider = SlowProvider([
        ("Download\\a.txt", 100), ("Download\\b.jpg", 2048),
        ("DCIM\\Camera\\img1.jpg", 4096), ("DCIM\\Camera\\vid1.mp4", 8192),
    ])
    ctx = make_ctx(tmp_path, provider, inventory_conn, jobstore_conn)
    window = MainWindow(ctx, start_polling=False)
    qtbot.addWidget(window)
    page = window.home_page

    warned = []
    from filetransfermanager.ui.pages import home as home_mod
    monkeypatch.setattr(home_mod.QMessageBox, "warning",
                         lambda *a, **k: warned.append((a, k)))

    page.start_scan()
    qtbot.waitUntil(lambda: page._scan_worker is not None and page._scan_worker.isRunning(), timeout=2000)
    page.cancel_scan()
    qtbot.waitUntil(lambda: page._scan_worker is not None and not page._scan_worker.isRunning(),
                     timeout=5000)
    qtbot.waitUntil(lambda: page.scan_status.text() == "Scan cancelled.", timeout=2000)
    assert warned == []
    assert page.scan_btn.isEnabled()
    teardown_window(window, ctx)


def test_browse_copy_phone_to_pc_enqueues_one_job(qtbot, tmp_path, fake_provider, inventory_conn,
                                                   jobstore_conn):
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn, start_transfer=False)
    window = MainWindow(ctx, start_polling=False)
    qtbot.addWidget(window)
    page = window.browse_page
    qtbot.waitUntil(lambda: page.phone_model.rowCount() > 0, timeout=2000)
    page._phone_rel = "Download"
    page.refresh_phone()
    qtbot.waitUntil(lambda: page.phone_model.rowCount() > 0, timeout=2000)
    file_row = next(r for r in range(page.phone_model.rowCount())
                     if not page.phone_model.row_at(r)["is_dir"])
    page.phone_view.selectRow(file_row)
    before = len(ctx.jobstore_conn.execute("SELECT * FROM job").fetchall())
    records_before = len(fake_provider.records)
    page.copy_selected_to_pc()
    after = len(ctx.jobstore_conn.execute("SELECT * FROM job").fetchall())
    assert after - before == 1
    assert "Queued 1 file" in page.status_label.text()
    # Regression for review finding 2: the enqueue path must do zero provider I/O (service not
    # started, so nothing but the enqueue call itself could have touched the provider).
    assert len(fake_provider.records) == records_before
    row = jobstore.list_jobs(ctx.jobstore_conn)[-1]
    assert row["size"] == 100  # came from the already-listed model row, not a fresh list_dir()
    teardown_window(window, ctx)


def test_phone_nav_race_ignores_stale_listing(qtbot, tmp_path, inventory_conn, jobstore_conn):
    """Regression for review finding 3: navigating away before an in-flight list_dir() reply
    arrives must not render (or mis-cache) that reply under the new folder."""
    class SlowProvider(FakeProvider):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.gate = {"Download": None}

        def list_dir(self, rel):
            if rel == "Download" and self.gate.get("Download"):
                self.gate["Download"].wait(2)
            return super().list_dir(rel)

    import threading
    provider = SlowProvider([("Download\\a.txt", 10), ("DCIM\\img.jpg", 20)])
    provider.gate["Download"] = threading.Event()
    ctx = make_ctx(tmp_path, provider, inventory_conn, jobstore_conn, start_transfer=False)
    window = MainWindow(ctx, start_polling=False)
    qtbot.addWidget(window)
    page = window.browse_page
    qtbot.waitUntil(lambda: page.phone_model.rowCount() > 0, timeout=2000)  # initial root listing

    page._phone_rel = "Download"
    page.refresh_phone()  # this list_dir() call is now blocked on provider.gate["Download"]
    page._phone_rel = "DCIM"
    page.refresh_phone()
    qtbot.waitUntil(lambda: page.phone_model.rowCount() > 0, timeout=2000)
    assert {page.phone_model.row_at(r)["name"] for r in range(page.phone_model.rowCount())} == {"img.jpg"}

    provider.gate["Download"].set()  # release the stale Download listing
    qtbot.wait(300)
    # The late Download reply must not have overwritten the DCIM rows actually on screen.
    assert {page.phone_model.row_at(r)["name"] for r in range(page.phone_model.rowCount())} == {"img.jpg"}
    assert page._phone_cache.get("Download") is not None  # still cached for next visit
    teardown_window(window, ctx)


def test_pc_listing_runs_off_gui_thread_with_stale_protection(qtbot, tmp_path, fake_provider,
                                                               inventory_conn, jobstore_conn):
    """Regression for review finding 5."""
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn, start_transfer=False)
    window = MainWindow(ctx, start_polling=False)
    qtbot.addWidget(window)
    page = window.browse_page

    slow_dir = tmp_path / "slow"
    fast_dir = tmp_path / "fast"
    slow_dir.mkdir(); fast_dir.mkdir()
    (fast_dir / "f.txt").write_bytes(b"x")

    import threading
    gate = threading.Event()

    def gated_list(current):
        if current == slow_dir:
            gate.wait(2)
        return browse_mod.BrowsePage._list_pc_dir(current)

    import types
    page._list_pc_dir = types.MethodType(lambda self, current: gated_list(current), page)

    page._pc_root = slow_dir
    page._pc_rel = __import__("pathlib").Path(".")
    page.refresh_pc()  # blocked in a worker thread, GUI stays responsive
    page._pc_root = fast_dir
    page._pc_rel = __import__("pathlib").Path(".")
    page.refresh_pc()
    qtbot.waitUntil(lambda: page.pc_model.rowCount() > 0, timeout=2000)
    assert {page.pc_model.row_at(r)["name"] for r in range(page.pc_model.rowCount())} == {"f.txt"}

    gate.set()
    qtbot.wait(300)
    # The late "slow" listing must not have clobbered the "fast" rows now on screen.
    assert {page.pc_model.row_at(r)["name"] for r in range(page.pc_model.rowCount())} == {"f.txt"}
    teardown_window(window, ctx)


def test_transfers_page_reflects_snapshot(qtbot, tmp_path, fake_provider, inventory_conn, jobstore_conn):
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn)
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir(parents=True, exist_ok=True)
    job_id = ctx.transfer.enqueue_phone_to_pc("Download\\a.txt", str(dest_dir / "a.txt"), size=100)
    window = MainWindow(ctx, start_polling=False)
    qtbot.addWidget(window)
    page = window.transfers_page
    wait_for_snapshot(qtbot, page, lambda s: s["counts"].get("done") == 1, timeout=5000)
    qtbot.waitUntil(lambda: page.table.rowCount() == 1, timeout=3000)
    assert page.table.item(0, 3).text() == "done"
    teardown_window(window, ctx)


def test_transfers_snapshot_runs_off_gui_thread(qtbot, tmp_path, fake_provider, inventory_conn,
                                                 jobstore_conn):
    """Regression for review finding 4: snapshot() must be called from SnapshotWorker's thread,
    not from a GUI-thread timer."""
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn, start_transfer=False)
    window = MainWindow(ctx, start_polling=False)
    qtbot.addWidget(window)
    page = window.transfers_page

    calling_threads = []
    real_snapshot = ctx.transfer.snapshot

    def tracking_snapshot():
        import threading
        calling_threads.append(threading.current_thread().name)
        return real_snapshot()

    ctx.transfer.snapshot = tracking_snapshot
    qtbot.waitUntil(lambda: len(calling_threads) >= 2, timeout=3000)
    assert all(name != "MainThread" for name in calling_threads)
    teardown_window(window, ctx)


def test_transfers_pause_resume_cancel_retry_call_service(qtbot, tmp_path, fake_provider,
                                                           inventory_conn, jobstore_conn):
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn, start_transfer=False)
    window = MainWindow(ctx, start_polling=False)
    qtbot.addWidget(window)
    page = window.transfers_page

    calls = []
    ctx.transfer.pause = lambda: calls.append("pause")
    ctx.transfer.resume = lambda: calls.append("resume")
    page.pause_btn.click()
    page.resume_btn.click()
    assert calls == ["pause", "resume"]

    ctx.transfer.cancel_job = lambda jid: calls.append(("cancel", jid))
    ctx.transfer.retry_job = lambda jid: calls.append(("retry", jid))
    dest_dir = tmp_path / "dest"; dest_dir.mkdir(parents=True, exist_ok=True)
    job_id = jobstore.enqueue(jobstore_conn, "phone_to_pc", "Download\\a.txt",
                              str(dest_dir / "a.txt"), 100, "a.txt")
    wait_for_snapshot(qtbot, page, lambda s: len(s["jobs"]) == 1, timeout=3000)
    # Simulate the per-row Cancel/Retry buttons that index into service methods directly.
    ctx.transfer.cancel_job(job_id)
    ctx.transfer.retry_job(job_id)
    assert ("cancel", job_id) in calls
    assert ("retry", job_id) in calls
    teardown_window(window, ctx)


def test_conflict_dialog_decides_and_fires_once_per_pending_conflict(qtbot, tmp_path, fake_provider,
                                                                      inventory_conn, jobstore_conn,
                                                                      monkeypatch):
    """Regression for review finding 8: the real ConflictDialog path must call decide_conflict
    exactly once even if maybe_show_conflict is invoked again (e.g. a re-entrant tick) while the
    dialog for the same pending conflict is still open."""
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn, start_transfer=False)
    window = MainWindow(ctx, start_polling=False)
    qtbot.addWidget(window)
    page = window.browse_page

    decide_calls = []
    ctx.transfer.decide_conflict = lambda choice, apply_to_all=False: decide_calls.append((choice, apply_to_all))

    snapshot = {"pending_conflict": {"job_id": 1, "kind": "local_destination", "path": "a.txt"}}

    class FakeDialog:
        exec_calls = 0

        def __init__(self, path, parent=None):
            FakeDialog.exec_calls += 1

        def setCheckBox(self, checkbox):
            self._checkbox = checkbox

        def exec(self):
            # A re-entrant tick arriving while this "modal" dialog is conceptually open must be
            # swallowed by BrowsePage's _conflict_dialog_open guard, not forwarded to the dialog.
            page.maybe_show_conflict(snapshot)
            return None

        def choice(self):
            return "keep_both"

    monkeypatch.setattr(browse_mod, "ConflictDialog", FakeDialog)

    page.maybe_show_conflict(snapshot)

    assert FakeDialog.exec_calls == 1
    assert decide_calls == [("keep_both", False)]
    teardown_window(window, ctx)


def test_waiting_device_banner_and_reconnect(qtbot, tmp_path, inventory_conn, jobstore_conn):
    """Regression/new coverage for review finding 8: waiting_device banner shows, then clears on
    device_reconnected()."""
    provider = FakeProvider([("Download\\gone.bin", 4096)])
    provider.disconnect_at(100)
    ctx = make_ctx(tmp_path, provider, inventory_conn, jobstore_conn)
    dest_dir = tmp_path / "dest"; dest_dir.mkdir(parents=True, exist_ok=True)
    ctx.transfer.enqueue_phone_to_pc("Download\\gone.bin", str(dest_dir / "gone.bin"), size=4096)
    window = MainWindow(ctx, start_polling=False)
    qtbot.addWidget(window)
    window.show()
    window._go_to(3)  # QStackedWidget hides non-current pages regardless of window.show()
    page = window.transfers_page
    # predicate must yield a real bool: waitUntil rejects non-bool truthy values, and
    # `s["waiting_device"]` is the device name string (or None).
    wait_for_snapshot(qtbot, page, lambda s: bool(s.get("waiting_device")), timeout=5000)
    qtbot.waitUntil(lambda: page.waiting_banner.isVisible(), timeout=2000)
    assert provider.device in page.waiting_banner.text()

    ctx.transfer.device_reconnected(provider.device)
    wait_for_snapshot(qtbot, page, lambda s: not s.get("waiting_device"), timeout=5000)
    qtbot.waitUntil(lambda: not page.waiting_banner.isVisible(), timeout=2000)
    teardown_window(window, ctx)


def test_target_exists_error_surfaced_after_browse_copy(qtbot, tmp_path, inventory_conn, jobstore_conn):
    """Regression/new coverage for review finding 8: a provider-level target_exists failure (real
    ShellComProvider race) must show up as a visible job error, reachable from the Browse-driven
    copy action via the shared Transfers page."""
    class TargetExistsProvider(FakeProvider):
        def copy_to_phone(self, src, phone_dir_rel, progress, cancel, target_name=None):
            raise FileTransferManagerError("target_exists", target_name or src.name, False)

    provider = TargetExistsProvider([])
    ctx = make_ctx(tmp_path, provider, inventory_conn, jobstore_conn)
    window = MainWindow(ctx, start_polling=False)
    qtbot.addWidget(window)
    browse = window.browse_page
    transfers = window.transfers_page

    src = tmp_path / "up.txt"
    src.write_bytes(b"hello")
    browse._pc_root = tmp_path
    browse._pc_rel = __import__("pathlib").Path(".")
    browse.refresh_pc()
    qtbot.waitUntil(lambda: browse.pc_model.rowCount() > 0, timeout=2000)
    row = next(r for r in range(browse.pc_model.rowCount())
               if browse.pc_model.row_at(r)["name"] == "up.txt")
    browse.pc_view.selectRow(row)
    browse.copy_selected_to_phone()

    wait_for_snapshot(qtbot, transfers, lambda s: s["counts"].get("failed") == 1, timeout=5000)
    error_texts = [transfers.table.item(r, 4).text() for r in range(transfers.table.rowCount())]
    assert "target_exists" in error_texts
    teardown_window(window, ctx)


def test_sparkline_renders_without_error(qtbot):
    from filetransfermanager.ui.sparkline import Sparkline
    spark = Sparkline()
    qtbot.addWidget(spark)
    for v in (0, 100, 50, 2000, 0):
        spark.push(v)
    spark.resize(200, 50)
    spark.repaint()


def test_device_pill_state_transitions(qtbot):
    from filetransfermanager.ui.device_pill import DevicePill
    pill = DevicePill()
    qtbot.addWidget(pill)
    pill.set_state(True, "A34 milik Farhan", 19_100_000_000, 105_700_000_000)
    assert "A34 milik Farhan" in pill.text()
    assert "free of" in pill.text()
    pill.set_state(False, "", None, None)
    assert pill.text() == "\u25cf Phone not connected"


def test_device_poll_worker_emits_from_injected_fn(qtbot):
    calls = {"n": 0}

    def poll_fn():
        calls["n"] += 1
        if calls["n"] == 1:
            return (False, "", None, None)
        return (True, "A34 milik Farhan", 1000, 2000)

    worker = DevicePollWorker(poll_fn, interval_ms=10)
    results = []
    worker.polled.connect(lambda *a: results.append(a))
    worker.start()
    qtbot.waitUntil(lambda: len(results) >= 2, timeout=3000)
    worker.stop()
    worker.wait(1000)
    assert results[0][0] is False
    assert results[1][0] is True
    assert results[1][1] == "A34 milik Farhan"


def test_device_poll_worker_stops_promptly_mid_sleep(qtbot):
    """Regression for review finding 7: stop() must take effect quickly (chunked sleep), not wait
    out a whole interval_ms, so shutdown can join with a short bounded wait before closing the
    provider."""
    worker = DevicePollWorker(lambda: (False, "", None, None), interval_ms=3000)
    worker.start()
    qtbot.waitUntil(lambda: worker.isRunning(), timeout=1000)
    qtbot.wait(50)  # let it get into its sleep loop
    started = time.monotonic()
    worker.stop()
    assert worker.wait(1500)
    assert time.monotonic() - started < 1.5


def test_main_window_close_stops_pollers_before_provider_close(qtbot, tmp_path, fake_provider,
                                                                inventory_conn, jobstore_conn):
    """Regression for review finding 7: closeEvent must stop the device poll and the Transfers
    snapshot worker (and block new polls) before the provider/DB are closed."""
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn, start_transfer=False)
    polled_after_close = []

    def poll_fn():
        return (True, fake_provider.device, 1, 2)

    window = MainWindow(ctx, poll_fn=poll_fn, start_polling=True)
    qtbot.addWidget(window)
    qtbot.waitUntil(lambda: window._poll_worker is not None and window._poll_worker.isRunning(),
                     timeout=2000)

    window.close()
    assert window._poll_worker is None
    assert window._closing is True
    # start_device_poll must now be a no-op even if something still calls it post-close.
    window.start_device_poll(poll_fn)
    assert window._poll_worker is None
    ctx.transfer.stop()


def test_device_poll_does_not_unpause_user_pause(qtbot, tmp_path, fake_provider, inventory_conn,
                                                  jobstore_conn):
    """Regression (review round 2, finding 2): repeated connected device-poll ticks must not
    clear a user-initiated pause."""
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn)
    ticks = []

    def poll_fn():
        ticks.append(1)
        return (True, fake_provider.device, 1000, 2000)

    window = MainWindow(ctx, start_polling=False)
    qtbot.addWidget(window)
    window.start_device_poll(poll_fn, interval_ms=20)
    qtbot.waitUntil(lambda: len(ticks) >= 2, timeout=3000)
    ctx.transfer.pause()
    assert ctx.transfer.paused
    base = len(ticks)
    qtbot.waitUntil(lambda: len(ticks) >= base + 5, timeout=3000)
    assert ctx.transfer.paused
    # Service-level guarantee as well: a direct reconnect must not clear the user pause.
    ctx.transfer.device_reconnected(fake_provider.device)
    assert ctx.transfer.paused
    teardown_window(window, ctx)


def test_device_poll_disconnected_to_connected_still_resumes_waiting_job(
        qtbot, tmp_path, inventory_conn, jobstore_conn):
    """Regression (review round 2, finding 2): the poller must still call device_reconnected on
    a disconnected->connected transition so a waiting_device job resumes and completes."""
    provider = FakeProvider([("Download\\gone.bin", 4096)])
    provider.disconnect_at(100)
    ctx = make_ctx(tmp_path, provider, inventory_conn, jobstore_conn)
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir(parents=True, exist_ok=True)
    ctx.transfer.enqueue_phone_to_pc("Download\\gone.bin", str(dest_dir / "gone.bin"), size=4096)
    window = MainWindow(ctx, start_polling=False)
    qtbot.addWidget(window)
    qtbot.waitUntil(
        lambda: ctx.jobstore_conn.execute("SELECT state FROM job").fetchone()[0] == "waiting_device",
        timeout=5000)
    assert ctx.transfer.waiting_device == provider.device

    state = {"connected": False, "ticks": 0}

    def poll_fn():
        state["ticks"] += 1
        if state["connected"]:
            return (True, provider.device, 1000, 2000)
        return (False, "", None, None)

    window.start_device_poll(poll_fn, interval_ms=20)
    qtbot.waitUntil(lambda: state["ticks"] >= 2, timeout=3000)
    assert window._last_connected is False
    state["connected"] = True  # disconnected -> connected transition
    qtbot.waitUntil(
        lambda: ctx.jobstore_conn.execute("SELECT state FROM job").fetchone()[0] == "done",
        timeout=5000)
    assert ctx.transfer.paused is False
    teardown_window(window, ctx)


def test_waiting_for_decision_different_device_not_cleared_by_same_name_polls(
        qtbot, tmp_path, inventory_conn, jobstore_conn):
    """Regression (review round 2, finding 2): repeated polls reporting the *wrong* connected
    device must not clear waiting_for_decision / the waiting pause."""
    provider = FakeProvider([("Download\\gone.bin", 4096)])
    provider.disconnect_at(100)
    ctx = make_ctx(tmp_path, provider, inventory_conn, jobstore_conn)
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir(parents=True, exist_ok=True)
    ctx.transfer.enqueue_phone_to_pc("Download\\gone.bin", str(dest_dir / "gone.bin"), size=4096)
    window = MainWindow(ctx, start_polling=False)
    qtbot.addWidget(window)
    qtbot.waitUntil(
        lambda: ctx.jobstore_conn.execute("SELECT state FROM job").fetchone()[0] == "waiting_device",
        timeout=5000)
    ctx.transfer.device_reconnected("Other Phone")  # wrong device -> waiting for decision
    assert ctx.transfer.waiting_for_decision and ctx.transfer.paused
    expected = ctx.transfer.waiting_device

    ticks = []

    def poll_fn():
        ticks.append(1)
        return (True, "Other Phone", 1000, 2000)

    window.start_device_poll(poll_fn, interval_ms=20)
    base = len(ticks)
    qtbot.waitUntil(lambda: len(ticks) >= base + 5, timeout=3000)
    assert ctx.transfer.waiting_for_decision is True
    assert ctx.transfer.paused is True
    assert ctx.transfer.waiting_device == expected
    teardown_window(window, ctx)


def test_close_with_stuck_device_poller_no_crash_no_provider_close_during_poll(
        qtbot, tmp_path, fake_provider, inventory_conn, jobstore_conn, monkeypatch):
    """Regression (review round 2, finding 1): closing the window while the poll thread is blocked
    in a poll call must detach/retain the worker (never destroy a running child QThread, which
    aborts the process) and must not call provider.close() while the poll call is still live."""
    monkeypatch.setattr(MainWindow, "POLL_STOP_TIMEOUT_MS", 100)
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn, start_transfer=False)
    ctx.owns_provider = True  # production owns its provider
    poll_started = threading.Event()
    gate = threading.Event()
    live_poll_returned = []

    def slow_poll():
        poll_started.set()
        gate.wait(5)
        live_poll_returned.append(True)
        return (False, "", None, None)

    closes = []
    fake_provider.close = lambda: closes.append(gate.is_set())

    window = MainWindow(ctx, poll_fn=slow_poll, start_polling=True)
    assert poll_started.wait(2)
    worker = window._poll_worker
    t0 = time.monotonic()
    window.close()
    assert time.monotonic() - t0 < 2  # bounded join gave up; close did not hang on the 5 s gate
    assert window._closing is True
    assert window._poll_worker is None
    assert worker.isRunning()
    assert worker.parent() is None  # detached: not a child of the window
    assert window.findChildren(DevicePollWorker) == []
    qtbot.wait(50)
    assert closes == []  # provider not closed under a live poll call

    # Destroying the window while the worker is still blocked must be safe (no Qt abort).
    from PySide6.QtCore import QCoreApplication, QEvent
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    QCoreApplication.processEvents()
    assert worker.isRunning()
    assert closes == []

    gate.set()
    qtbot.waitUntil(lambda: not worker.isRunning(), timeout=3000)
    qtbot.waitUntil(lambda: len(closes) == 1, timeout=3000)
    assert live_poll_returned == [True]
    assert closes == [True]  # deferred close happened only after the poll call returned
    ctx.transfer.stop()


def test_transfers_stop_detaches_live_snapshot_worker(qtbot, tmp_path, fake_provider,
                                                       inventory_conn, jobstore_conn, monkeypatch):
    """Same safe handling as the device poller: a SnapshotWorker that outlives the bounded join is
    detached from its page and retained until it finishes (never destroyed while running)."""
    from filetransfermanager.ui.pages.transfers import TransfersPage

    monkeypatch.setattr(TransfersPage, "SNAPSHOT_STOP_TIMEOUT_MS", 100)
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn, start_transfer=False)
    entered = threading.Event()
    gate = threading.Event()
    real_snapshot = ctx.transfer.snapshot

    def blocking_snapshot():
        entered.set()
        gate.wait(5)
        return real_snapshot()

    ctx.transfer.snapshot = blocking_snapshot
    window = MainWindow(ctx, start_polling=False)
    qtbot.addWidget(window)
    page = window.transfers_page
    qtbot.waitUntil(lambda: entered.is_set(), timeout=2000)
    worker = page._snapshot_worker
    assert page.stop() is True
    assert worker.isRunning()
    assert worker.parent() is None
    gate.set()
    qtbot.waitUntil(lambda: not worker.isRunning(), timeout=3000)
    ctx.transfer.stop()


def test_default_poll_fn_creates_and_closes_dedicated_provider_on_poll_thread(qtbot):
    """Review round 2, finding 1(a): the default poller must use a dedicated provider instance
    created on the poll worker thread (not the shared ctx.provider) and closed on thread exit."""
    created = []
    closed = []

    class DedicatedProvider:
        def __init__(self):
            created.append(threading.current_thread().name)

        def devices(self):
            return ["A34 milik Farhan"]

        def storage_bytes(self):
            return (1000, 2000)

        def close(self):
            closed.append(threading.current_thread().name)

    fn = default_poll_fn(lambda: DedicatedProvider())
    assert created == []  # not constructed eagerly on the GUI thread
    assert fn.close is not None
    worker = DevicePollWorker(fn, interval_ms=10000)
    results = []
    worker.polled.connect(lambda *a: results.append(a))
    worker.start()
    qtbot.waitUntil(lambda: len(results) >= 1, timeout=3000)
    assert created and created[0] != "MainThread"
    assert results[0] == (True, "A34 milik Farhan", 1000, 2000)
    worker.stop()
    assert worker.wait(2000)
    assert closed == [created[0]]  # closed once, on the poll thread, after polling ended

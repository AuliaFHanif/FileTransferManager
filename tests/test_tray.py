"""Phase 4b F3: tray icon/menu, close-to-tray, toasts and config fields (offscreen pytest-qt)."""
from __future__ import annotations

import json

from PySide6.QtCore import QObject, Signal

from filetransfermanager.core import history
from filetransfermanager.core.config import Config, load as load_config, save as save_config
from filetransfermanager.services.transfer import TransferService
from filetransfermanager.ui.context import AppContext
from filetransfermanager.ui.main_window import MainWindow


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
        self.shown = 0
        self.hidden = 0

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
        self.shown += 1

    def hide(self):
        self.visible = False
        self.hidden += 1

    def isVisible(self):
        return self.visible


def make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn, *, close_to_tray=True,
             notifications=True):
    cfg = Config(device=fake_provider.device, dest_root=str(tmp_path / "dest"),
                 close_to_tray=close_to_tray, notifications=notifications)
    service = TransferService(fake_provider, jobstore_conn, cfg, sleep=lambda s: None)
    return AppContext(config=cfg, provider=fake_provider, inventory_conn=inventory_conn,
                      jobstore_conn=jobstore_conn, transfer=service, state_dir=tmp_path,
                      owns_provider=False)


def make_window(qtbot, ctx, tray=None, *, stop_snapshot=True):
    factory = (lambda: tray) if tray is not None else (lambda: None)
    window = MainWindow(ctx, start_polling=False, tray_factory=factory)
    qtbot.addWidget(window)
    if stop_snapshot:
        # Stop the page's background snapshot poller so synthetic snapshot() dicts fed to
        # _on_transfer_snapshot() in these tests are deterministic (no race with real snapshots).
        window.transfers_page.stop()
    return window


def spy_shutdown(ctx):
    calls = []
    original = ctx.shutdown

    def tracking(*args, **kwargs):
        calls.append((args, kwargs))
        return original(*args, **kwargs)

    ctx.shutdown = tracking
    return calls


def force_close(window):
    window._allow_close = True
    window.close()


def snapshot(jobs=(), counts=None, waiting_device=None, aborted=False, consecutive_failures=0):
    counts = dict(counts or {})
    if not counts and jobs:
        for job in jobs:
            counts[job["state"]] = counts.get(job["state"], 0) + 1
    return {"jobs": list(jobs), "counts": counts, "active": None,
            "paused": False, "waiting_device": waiting_device,
            "waiting_for_decision": False, "consecutive_failures": consecutive_failures,
            "aborted": aborted, "speed_bps": 0.0, "eta_seconds": None,
            "pending_conflict": None}


def job(job_id, state, name="f"):
    return {"id": job_id, "state": state, "name": name, "size": 10, "bytes": 0,
            "direction": "phone_to_pc", "src": "Download\\f", "dst": "C:\\x\\f", "error": ""}


# -- tray + menu ------------------------------------------------------------------------


def test_tray_menu_actions_exist_and_are_wired(qtbot, tmp_path, fake_provider, inventory_conn,
                                               jobstore_conn):
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn)
    tray = FakeTray()
    window = make_window(qtbot, ctx, tray)
    try:
        assert window.tray.active
        assert tray.visible is True
        assert tray.menu is window.tray.menu
        texts = [a.text() for a in tray.menu.actions()]
        assert texts[0] == "Open FileTransferManager"
        assert texts[1] == "Sync now"
        assert texts[-1] == "Quit"
        assert window.tray.status_action in tray.menu.actions()
        assert window.tray.sync_action.isEnabled() is True
        assert "not connected" in window.tray.status_action.text()
        assert tray.icon is not None and not tray.icon.isNull()

        # Open FileTransferManager shows/raises the hidden window.
        window.show()
        window.hide()
        window.tray.open_action.trigger()
        assert window.isVisible() is True
        # Status line updates from device polls.
        window._on_device_polled(True, fake_provider.device, None, None)
        assert fake_provider.device in window.tray.status_action.text()
        assert "\u25cf" in window.tray.status_action.text()
    finally:
        force_close(window)


def test_close_hides_to_tray_once_persists_flag_and_quit_really_closes(
        qtbot, tmp_path, fake_provider, inventory_conn, jobstore_conn):
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn)
    calls = spy_shutdown(ctx)
    tray = FakeTray()
    window = make_window(qtbot, ctx, tray)
    window.show()
    assert window.isVisible()

    window.close()
    assert window.isVisible() is False          # hidden to tray, not closed
    assert window._closing is False
    assert calls == []                          # ctx.shutdown NOT called
    hint = [m for m in tray.messages if "still running in the tray" in m[1]]
    assert len(hint) == 1 and hint[0][0] == "FileTransferManager"
    state = json.loads((tmp_path / "ui_state.json").read_text(encoding="utf-8"))
    assert state.get("tray_hint_shown") is True

    # Second hide does not repeat the first-time toast.
    window.show()
    window.close()
    assert len([m for m in tray.messages if "still running in the tray" in m[1]]) == 1
    assert calls == []

    # Tray Quit -> allow-close -> real shutdown and tray icon hidden.
    window.tray.quit_action.trigger()
    assert window._allow_close is True
    assert window._closing is True
    assert len(calls) == 1
    assert tray.hidden >= 1


def test_tray_quit_while_hidden_actually_exits_event_loop(qtbot, tmp_path, fake_provider,
                                                          inventory_conn, jobstore_conn):
    """H1 regression: hide to tray -> tray Quit must end app.exec(), not leave a zombie."""
    import time as _time
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn)
    tray = FakeTray()
    window = MainWindow(ctx, start_polling=False, tray_factory=lambda: tray)
    qtbot.addWidget(window)
    window.transfers_page.stop()
    app.aboutToQuit.connect(window.tray.shutdown)
    window.show()
    app.processEvents()
    window.close()  # hides to tray (closeEvent ignores + hides)
    app.processEvents()
    assert window.isVisible() is False
    assert window._closing is False
    state = {"watchdog": False, "quit_at": None}
    t0 = _time.monotonic()

    def fire_quit():
        state["quit_at"] = _time.monotonic() - t0
        window.tray.quit_action.trigger()

    def watchdog():
        state["watchdog"] = True
        app.quit()

    QTimer.singleShot(100, fire_quit)
    QTimer.singleShot(1500, watchdog)
    rc = app.exec()
    elapsed = _time.monotonic() - t0
    assert state["watchdog"] is False, "tray Quit did not end the event loop (zombie process)"
    assert elapsed < 1.5
    assert rc == 0
    assert window._closing is True
    assert tray.hidden >= 1


def test_batch_finish_toast_and_history_for_fast_jobs_with_real_poller(
        qtbot, tmp_path, inventory_conn, jobstore_conn):
    """M1 regression: fast jobs finishing between 250 ms polls still toast + write history."""
    from filetransfermanager.mtp.fake import FakeProvider

    provider = FakeProvider([("Download\\f0.bin", 100), ("Download\\f1.bin", 200),
                             ("Download\\f2.bin", 300)])
    ctx = make_ctx(tmp_path, provider, inventory_conn, jobstore_conn)
    ctx.history_conn = history.connect(tmp_path / "jobs.db")
    tray = FakeTray()
    window = make_window(qtbot, ctx, tray, stop_snapshot=False)
    try:
        ctx.transfer.start()
        dest = tmp_path / "dest"
        dest.mkdir(parents=True, exist_ok=True)
        qtbot.wait(450)  # baseline snapshots from the real 250 ms poller
        for i, size in enumerate((100, 200, 300)):
            ctx.transfer.enqueue_phone_to_pc(f"Download\\f{i}.bin", str(dest / f"f{i}.bin"),
                                             size=size)
        qtbot.waitUntil(lambda: any(m[0] == "Transfers finished" for m in tray.messages),
                        timeout=6000)
        finished = [m for m in tray.messages if m[0] == "Transfers finished"]
        assert len(finished) == 1
        assert finished[0][1] == "Transfers finished \u00b7 3 done \u00b7 0 failed"
        rows = [r for r in history.recent(ctx.history_conn, 20) if r["kind"] == "transfer.batch"]
        assert len(rows) == 1
        assert rows[0]["detail"]["counts"] == {"done": 3, "failed": 0}
        assert rows[0]["detail"]["job_ids"] == [1, 2, 3]
    finally:
        window._allow_close = True
        window.close()


def test_pause_mid_batch_no_false_finish_then_one_finish_after_resume(
        qtbot, tmp_path, inventory_conn, jobstore_conn):
    """M2 regression: paused jobs are not 'finished'; resume -> exactly one finish toast."""
    import threading
    from filetransfermanager.mtp.fake import FakeProvider

    class GatedProvider(FakeProvider):
        def __init__(self, entries):
            super().__init__(entries)
            self.gate = threading.Event()

        def copy_from_phone(self, rel, dest, *, expected, progress, cancel):
            self.gate.wait(8)
            return super().copy_from_phone(rel, dest, expected=expected, progress=progress,
                                           cancel=cancel)

    provider = GatedProvider([("Download\\f1.bin", 100), ("Download\\f2.bin", 200),
                              ("Download\\f3.bin", 300)])
    ctx = make_ctx(tmp_path, provider, inventory_conn, jobstore_conn)
    ctx.history_conn = history.connect(tmp_path / "jobs.db")
    tray = FakeTray()
    window = make_window(qtbot, ctx, tray, stop_snapshot=False)
    try:
        ctx.transfer.start()
        dest = tmp_path / "dest"
        dest.mkdir(parents=True, exist_ok=True)
        qtbot.wait(450)
        for i, size in enumerate((100, 200, 300), start=1):
            ctx.transfer.enqueue_phone_to_pc(f"Download\\f{i}.bin", str(dest / f"f{i}.bin"),
                                             size=size)
        qtbot.waitUntil(lambda: ctx.transfer.snapshot()["counts"].get("running") == 1, timeout=4000)
        ctx.transfer.pause()
        provider.gate.set()
        qtbot.waitUntil(lambda: (ctx.transfer.snapshot()["counts"].get("done") == 1
                                 and ctx.transfer.snapshot()["counts"].get("paused") == 2),
                        timeout=5000)
        qtbot.wait(900)  # several 250 ms polls while 2 jobs are paused
        assert not any(m[0] == "Transfers finished" for m in tray.messages)
        assert [r for r in history.recent(ctx.history_conn, 20)
                if r["kind"] == "transfer.batch"] == []

        ctx.transfer.resume()
        qtbot.waitUntil(lambda: ctx.transfer.snapshot()["counts"].get("done") == 3, timeout=6000)
        qtbot.waitUntil(lambda: any(m[0] == "Transfers finished" for m in tray.messages),
                        timeout=5000)
        finished = [m for m in tray.messages if m[0] == "Transfers finished"]
        assert len(finished) == 1
        assert finished[0][1] == "Transfers finished \u00b7 3 done \u00b7 0 failed"
        rows = [r for r in history.recent(ctx.history_conn, 20) if r["kind"] == "transfer.batch"]
        assert len(rows) == 1
        assert rows[0]["detail"]["counts"] == {"done": 3, "failed": 0}
        assert rows[0]["detail"]["job_ids"] == [1, 2, 3]
    finally:
        provider.gate.set()
        window._allow_close = True
        window.close()


def test_close_to_tray_false_closes_normally(qtbot, tmp_path, fake_provider, inventory_conn,
                                             jobstore_conn):
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn, close_to_tray=False)
    calls = spy_shutdown(ctx)
    tray = FakeTray()
    window = make_window(qtbot, ctx, tray)
    window.show()
    window.close()
    assert window._closing is True
    assert len(calls) == 1
    assert tray.messages == []


def test_no_tray_available_behaves_like_before(qtbot, tmp_path, fake_provider, inventory_conn,
                                               jobstore_conn):
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn)
    calls = spy_shutdown(ctx)
    window = make_window(qtbot, ctx, None)
    window.show()
    assert window.tray.active is False
    window.close()
    assert window._closing is True
    assert len(calls) == 1


def test_default_factory_is_safe_when_desktop_tray_unavailable(qtbot, tmp_path, fake_provider,
                                                               inventory_conn, jobstore_conn):
    """No tray_factory injection: offscreen has no system tray -> window still works."""
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn)
    calls = spy_shutdown(ctx)
    window = MainWindow(ctx, start_polling=False)
    qtbot.addWidget(window)
    assert window.tray.active is False
    window.show()
    window.close()
    assert window._closing is True and len(calls) == 1


# -- toast transitions ------------------------------------------------------------------


def test_toast_on_phone_connected_transition(qtbot, tmp_path, fake_provider, inventory_conn,
                                             jobstore_conn):
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn)
    tray = FakeTray()
    window = make_window(qtbot, ctx, tray)
    try:
        # First poll with the phone already connected is the baseline: no toast.
        window._on_device_polled(True, fake_provider.device, None, None)
        assert tray.messages == []
        # Disconnect then reconnect -> toast with the device name.
        window._on_device_polled(False, "", None, None)
        assert tray.messages == []
        window._on_device_polled(True, fake_provider.device, None, None)
        assert len(tray.messages) == 1
        title, message, _icon, _ms = tray.messages[0]
        assert title == "Phone connected"
        assert message == f"{fake_provider.device} connected"
        # Staying connected does not repeat the toast.
        window._on_device_polled(True, fake_provider.device, None, None)
        assert len(tray.messages) == 1
    finally:
        force_close(window)


def test_toast_on_transfer_batch_finish_with_real_counts(qtbot, tmp_path, fake_provider,
                                                         inventory_conn, jobstore_conn):
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn)
    tray = FakeTray()
    window = make_window(qtbot, ctx, tray)
    try:
        # Idle snapshot: no toast.
        window._on_transfer_snapshot(snapshot())
        assert tray.messages == []
        # Batch begins (active + queued).
        window._on_transfer_snapshot(snapshot([job(1, "running"), job(2, "queued"),
                                               job(3, "queued")]))
        assert tray.messages == []
        # Batch finishes: 2 done, 1 failed (counts come from the real job states).
        window._on_transfer_snapshot(snapshot([job(1, "done"), job(2, "done"),
                                               job(3, "failed")]))
        assert len(tray.messages) == 1
        title, message, _icon, _ms = tray.messages[0]
        assert title == "Transfers finished"
        assert message == "Transfers finished \u00b7 2 done \u00b7 1 failed"
        rows = history.recent(ctx.jobstore_conn, 5)
        assert rows[0]["kind"] == "transfer.batch"
        assert rows[0]["detail"]["counts"] == {"done": 2, "failed": 1}
        assert rows[0]["detail"]["job_ids"] == [1, 2, 3]

        # Another batch with skip/cancel counts.
        window._on_transfer_snapshot(snapshot([job(4, "verifying"), job(5, "queued"),
                                               job(6, "queued")]))
        window._on_transfer_snapshot(snapshot([job(4, "done"), job(5, "skip_present"),
                                               job(6, "cancelled")]))
        assert tray.messages[-1][1] == (
            "Transfers finished \u00b7 1 done \u00b7 0 failed \u00b7 1 skipped \u00b7 1 cancelled")
    finally:
        force_close(window)


def test_toast_on_phone_lost_mid_transfer_transition(qtbot, tmp_path, fake_provider,
                                                     inventory_conn, jobstore_conn):
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn)
    tray = FakeTray()
    window = make_window(qtbot, ctx, tray)
    try:
        waiting = snapshot([job(1, "waiting_device"), job(2, "waiting_device")],
                           waiting_device=fake_provider.device)
        window._on_transfer_snapshot(waiting)
        lost = [m for m in tray.messages if m[0] == "Phone disconnected"]
        assert len(lost) == 1
        assert fake_provider.device in lost[0][1]
        assert "2 transfers waiting" in lost[0][1]
        assert "queue paused (2 waiting)" in window.tray.status_action.text()
        # Same waiting state repeated: no duplicate toast.
        window._on_transfer_snapshot(waiting)
        assert len([m for m in tray.messages if m[0] == "Phone disconnected"]) == 1
        # Recovered, then lost again -> a new toast.
        window._on_transfer_snapshot(snapshot([job(1, "done"), job(2, "done")]))
        window._on_transfer_snapshot(waiting)
        assert len([m for m in tray.messages if m[0] == "Phone disconnected"]) == 2
    finally:
        force_close(window)


def test_toast_on_aborted_batch(qtbot, tmp_path, fake_provider, inventory_conn, jobstore_conn):
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn)
    tray = FakeTray()
    window = make_window(qtbot, ctx, tray)
    try:
        window._on_transfer_snapshot(snapshot([job(1, "failed")], aborted=True,
                                              consecutive_failures=8))
        stopped = [m for m in tray.messages if m[0] == "Transfers stopped"]
        assert len(stopped) == 1
        assert "8 failures" in stopped[0][1]
    finally:
        force_close(window)


def test_supports_messages_false_skips_toasts_without_error(qtbot, tmp_path, fake_provider,
                                                            inventory_conn, jobstore_conn):
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn)
    tray = FakeTray(supports_messages=False)
    window = make_window(qtbot, ctx, tray)
    try:
        assert window.tray.supports_messages() is False
        window._on_device_polled(False, "", None, None)
        window._on_device_polled(True, fake_provider.device, None, None)
        window._on_transfer_snapshot(snapshot([job(1, "running")]))
        window._on_transfer_snapshot(snapshot([job(1, "failed")], aborted=True,
                                              consecutive_failures=8))
        window._on_transfer_snapshot(snapshot([job(2, "waiting_device")],
                                              waiting_device=fake_provider.device))
        assert tray.messages == []  # E29: no toast, no crash
        # In-app status still reflects device + queue state.
        assert fake_provider.device in window.tray.status_action.text()
        # Close-to-tray still works (tray icon exists), hint toast also skipped.
        window.show()
        window.close()
        assert window.isVisible() is False
        assert tray.messages == []
    finally:
        force_close(window)


def test_notifications_disabled_in_config_skips_toasts(qtbot, tmp_path, fake_provider,
                                                        inventory_conn, jobstore_conn):
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn, notifications=False)
    tray = FakeTray()
    window = make_window(qtbot, ctx, tray)
    try:
        window._on_device_polled(False, "", None, None)
        window._on_device_polled(True, fake_provider.device, None, None)
        window._on_transfer_snapshot(snapshot([job(1, "running")]))
        window._on_transfer_snapshot(snapshot([job(1, "done")]))
        assert tray.messages == []
    finally:
        force_close(window)


def test_message_clicked_shows_window_and_navigates_to_relevant_page(
        qtbot, tmp_path, fake_provider, inventory_conn, jobstore_conn):
    ctx = make_ctx(tmp_path, fake_provider, inventory_conn, jobstore_conn)
    tray = FakeTray()
    window = make_window(qtbot, ctx, tray)
    try:
        # Batch-finished toast -> transfers page (index 2).
        window._on_transfer_snapshot(snapshot([job(1, "running")]))
        window._on_transfer_snapshot(snapshot([job(1, "done")]))
        window.show()
        window._go_to(0)
        window.hide()
        tray.messageClicked.emit()
        assert window.isVisible() is True
        assert window.pages.currentIndex() == 3

        # Phone-connected toast -> home page (index 0).
        window._on_device_polled(False, "", None, None)
        window._on_device_polled(True, fake_provider.device, None, None)
        window._go_to(1)
        window.hide()
        tray.messageClicked.emit()
        assert window.isVisible() is True
        assert window.pages.currentIndex() == 0

        # Phone-lost toast -> transfers page (index 3).
        window._on_transfer_snapshot(snapshot([job(2, "waiting_device")],
                                              waiting_device=fake_provider.device))
        window._go_to(0)
        window.hide()
        tray.messageClicked.emit()
        assert window.isVisible() is True
        assert window.pages.currentIndex() == 3
    finally:
        force_close(window)


# -- config -----------------------------------------------------------------------------


def test_config_close_to_tray_and_notifications_defaults_and_roundtrip(tmp_path):
    defaults = Config()
    assert defaults.close_to_tray is True
    assert defaults.notifications is True

    path = tmp_path / "settings.json"
    path.write_text(json.dumps({
        "close_to_tray": False,
        "notifications": False,
        "unknown_key": "ignored",
        "device": "A34 milik Farhan",
    }), encoding="utf-8")
    loaded = load_config(path)
    assert loaded.close_to_tray is False
    assert loaded.notifications is False

    save_config(loaded, path)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["close_to_tray"] is False and data["notifications"] is False
    assert "unknown_key" not in data
    again = load_config(path)
    assert again.close_to_tray is False and again.notifications is False

    # Wrong types fall back to defaults rather than breaking the app.
    path.write_text(json.dumps({"close_to_tray": "yes", "notifications": 3}), encoding="utf-8")
    fallback = load_config(path)
    assert fallback.close_to_tray is True
    assert fallback.notifications is True

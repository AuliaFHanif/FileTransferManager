"""Main window: nav sidebar (Home/Browse/Transfers), status bar pill, tray + toasts.

Phase 4b adds: tray icon/menu with close-to-tray + first-run hint, toast notifications for
transfer batch finish / phone connect / phone lost mid-transfer / aborted batches, and lazy
thumbnail teardown on real close.
"""
from __future__ import annotations

import logging

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QHBoxLayout, QPushButton, QStackedWidget, QStatusBar,
    QVBoxLayout, QWidget,
)

from .device_pill import DevicePill, DevicePollWorker, default_poll_fn
from .pages.browse import BrowsePage
from .pages.home import HomePage
from .pages.sync import SyncPage
from .pages.transfers import TransfersPage
from .tray import TrayController
from PySide6.QtWidgets import QMainWindow

logger = logging.getLogger(__name__)

PAGE_HOME = 0
PAGE_SYNC = 1
PAGE_BROWSE = 2
PAGE_TRANSFERS = 3
PAGE_NAMES = ("home", "sync", "browse", "transfers")

# QThread objects that outlived their bounded join on window close. They are detached from the
# window (a running child QThread destroyed with its parent aborts the process) and kept
# referenced here until their `finished` signal fires, so Python/Qt never destroys them while
# running.
_ORPHANED_WORKERS: set["DevicePollWorker"] = set()

_BUSY_STATES = ("queued", "running", "verifying")


def _release_orphaned_worker(worker: "DevicePollWorker") -> None:
    _ORPHANED_WORKERS.discard(worker)


class MainWindow(QMainWindow):
    POLL_STOP_TIMEOUT_MS = 5000

    def __init__(self, ctx, *, poll_fn=None, start_polling: bool = True, tray_factory=None,
                 parent=None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        device = getattr(getattr(ctx, "config", None), "device", "")
        self.setWindowTitle(f"FileTransferManager — {device}" if device else "FileTransferManager")
        self.resize(1280, 820)
        self.setMinimumSize(1000, 640)

        central = QWidget(self)
        layout = QHBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.setCentralWidget(central)

        nav = QWidget()
        nav.setObjectName("NavBar")
        nav.setFixedWidth(180)
        nav_layout = QVBoxLayout(nav)
        nav_layout.setContentsMargins(0, 12, 0, 12)
        nav_layout.addSpacing(8)

        self.pages = QStackedWidget()
        self.home_page = HomePage(ctx)
        self.sync_page = SyncPage(ctx)
        self.browse_page = BrowsePage(ctx)
        self.transfers_page = TransfersPage(ctx)
        self.pages.addWidget(self.home_page)
        self.pages.addWidget(self.sync_page)
        self.pages.addWidget(self.browse_page)
        self.pages.addWidget(self.transfers_page)

        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        self._nav_buttons = {}
        for index, label in enumerate(("Home", "Sync", "Browse", "Transfers")):
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.clicked.connect(lambda _=False, i=index: self._go_to(i))
            self.nav_group.addButton(btn, index)
            nav_layout.addWidget(btn)
            self._nav_buttons[label.lower()] = btn
        nav_layout.addStretch(1)
        self._nav_buttons["home"].setChecked(True)

        layout.addWidget(nav)
        layout.addWidget(self.pages, 1)

        self.home_page.browse_requested.connect(lambda: self._go_to(PAGE_BROWSE))
        self.home_page.transfers_requested.connect(lambda: self._go_to(PAGE_TRANSFERS))
        self.transfers_page.set_conflict_handler(self.browse_page.maybe_show_conflict)
        # Sync page: conflict dialog for sync-queued jobs uses the same site as Transfers.
        self.sync_page.busy_changed.connect(self._on_sync_busy)

        status = QStatusBar()
        self.device_pill = DevicePill()
        status.addPermanentWidget(self.device_pill)
        self.setStatusBar(status)

        self._poll_worker: DevicePollWorker | None = None
        self._closing = False
        self._allow_close = False
        self._last_connected = False
        self._last_device_name = ""
        self._ever_polled = False
        self._last_snapshot: dict | None = None
        self._batch_job_ids: set = set()
        self._last_completion_seq = 0
        self._prev_waiting = None
        self._prev_aborted = False

        # Tray + toasts (Phase 4b F3). tray_factory=None -> production factory (returns None when
        # the desktop has no system tray, e.g. offscreen/Qt tests unless injected).
        self.tray = TrayController(ctx, self, tray_factory=tray_factory)
        self.tray.open_requested.connect(self.show_from_tray)
        self.tray.sync_requested.connect(self.sync_now_from_tray)
        self.tray.quit_requested.connect(self.quit_from_tray)
        self.transfers_page.snapshot_updated.connect(self._on_transfer_snapshot)
        self.sync_page.run_finished.connect(self._on_sync_run_finished)
        self._update_tray_status()

        if start_polling:
            fn = poll_fn or self._default_poll_fn()
            self.start_device_poll(fn)

    def _default_poll_fn(self):
        """Poll via a dedicated ShellComProvider created (and closed) on the poll worker thread.

        The shared ctx.provider runs every call on its single STA worker, so a poll queued
        behind a long copy would block for the copy's duration; a dedicated provider keeps the
        device pill responsive and independent of transfers.
        """
        from filetransfermanager.mtp.shell_com import ShellComProvider

        device = self.ctx.config.device
        return default_poll_fn(lambda: ShellComProvider(device))

    def _go_to(self, index: int) -> None:
        self.pages.setCurrentIndex(index)
        button = self._nav_buttons[PAGE_NAMES[index]]
        if not button.isChecked():
            button.setChecked(True)

    # -- tray: Sync now + sync toasts -----------------------------------------------------
    def sync_now_from_tray(self) -> None:
        """Tray 'Sync now': show the window on the Sync page and scan->plan->run (whole phone)."""
        if self.sync_page.is_busy():
            return
        self.show_from_tray(PAGE_SYNC)
        self.sync_page.start_sync()

    def _on_sync_busy(self, busy: bool) -> None:
        self.tray.set_sync_enabled(not busy)

    def _on_sync_run_finished(self, summary: str) -> None:
        if self._closing:
            return
        try:
            from PySide6.QtWidgets import QSystemTrayIcon
            icon = QSystemTrayIcon.Information
        except Exception:
            icon = None
        self.tray.toast("Sync finished", summary, page=PAGE_SYNC, icon=icon)

    # -- tray window lifecycle ----------------------------------------------------------
    def show_from_tray(self, page: int | None = None) -> None:
        if page is not None:
            self._go_to(int(page))
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def quit_from_tray(self) -> None:
        self._allow_close = True
        self.tray.shutdown()
        self.close()
        # Closing an already-hidden window does not emit lastWindowClosed, so
        # quitOnLastWindowClosed never fires for the normal hide-to-tray -> Quit flow; ask the
        # application to exit explicitly (H1).
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _update_tray_status(self) -> None:
        if self._last_connected and self._last_device_name:
            text = f"\u25cf {self._last_device_name}"
        elif self._last_connected:
            text = "\u25cf Phone connected"
        else:
            text = "\u25cb Phone not connected"
        snap = self._last_snapshot
        if snap:
            counts = snap.get("counts", {}) or {}
            waiting = int(counts.get("waiting_device", 0) or 0)
            busy = sum(int(counts.get(state, 0) or 0) for state in _BUSY_STATES)
            if waiting:
                text += f" \u00b7 queue paused ({waiting} waiting)"
            elif busy:
                text += f" \u00b7 {busy} transfer{'s' if busy != 1 else ''}"
        self.tray.set_status(text)

    # -- toast transitions --------------------------------------------------------------
    def _on_transfer_snapshot(self, snap: dict) -> None:
        if self._closing:
            return
        self._last_snapshot = snap
        jobs = snap.get("jobs", ()) or ()
        counts = snap.get("counts", {}) or {}
        jobs_by_id: dict[int, dict] = {}
        for job_row in jobs:
            try:
                jobs_by_id[int(job_row["id"])] = job_row
            except (KeyError, TypeError, ValueError):
                continue
        busy_ids = {jid for jid, j in jobs_by_id.items() if j.get("state") in _BUSY_STATES}

        # Completion events recorded by TransferService catch jobs that finish (or are
        # skipped/cancelled) entirely between two snapshot polls (M1).
        new_completions: dict[int, str] = {}
        for entry in snap.get("recent_completions", ()) or ():
            try:
                ev_seq, ev_job, ev_state = entry
                ev_seq = int(ev_seq)
                ev_job = int(ev_job)
            except (TypeError, ValueError):
                continue
            if ev_seq > self._last_completion_seq:
                new_completions[ev_job] = str(ev_state)
        seq = snap.get("completion_seq")
        if seq is not None:
            try:
                self._last_completion_seq = max(self._last_completion_seq, int(seq))
            except (TypeError, ValueError):
                pass
        self._batch_job_ids |= busy_ids | set(new_completions)

        # Paused / waiting / conflict states mean the batch is NOT finished (M2).
        blocking_jobs = [j for j in jobs_by_id.values()
                         if j.get("state") in ("paused", "waiting_device")]
        blocking = (bool(blocking_jobs) or bool(snap.get("paused"))
                    or bool(snap.get("waiting_device"))
                    or bool(snap.get("waiting_for_decision"))
                    or bool(snap.get("pending_conflict")))
        if not busy_ids and not blocking and self._batch_job_ids:
            batch_ids = set(self._batch_job_ids)
            self._batch_job_ids.clear()
            by_state: dict[str, int] = {}
            for jid in batch_ids:
                job_row = jobs_by_id.get(jid)
                state = job_row.get("state") if job_row is not None else new_completions.get(jid)
                if state:
                    by_state[state] = by_state.get(state, 0) + 1
            done = by_state.get("done", 0)
            failed = by_state.get("failed", 0)
            skipped = by_state.get("skip_present", 0)
            cancelled = by_state.get("cancelled", 0)
            if done + failed + skipped + cancelled > 0:
                history_counts = {"done": done, "failed": failed}
                if skipped:
                    history_counts["skip_present"] = skipped
                if cancelled:
                    history_counts["cancelled"] = cancelled
                message = f"Transfers finished \u00b7 {done} done \u00b7 {failed} failed"
                if skipped:
                    message += f" \u00b7 {skipped} skipped"
                if cancelled:
                    message += f" \u00b7 {cancelled} cancelled"
                icon = None
                try:
                    from PySide6.QtWidgets import QSystemTrayIcon
                    icon = QSystemTrayIcon.Critical if failed else QSystemTrayIcon.Information
                except Exception:
                    icon = None
                self.tray.toast("Transfers finished", message, page=PAGE_TRANSFERS, icon=icon)
                self._record_history("transfer.batch", message,
                                     {"counts": history_counts, "job_ids": sorted(batch_ids)})
        waiting = snap.get("waiting_device")
        if waiting and not self._prev_waiting:
            waiting_count = int(counts.get("waiting_device", 0) or 0)
            waiting_count = max(waiting_count, len(busy_ids) or waiting_count)
            noun = "transfer" if waiting_count == 1 else "transfers"
            try:
                from PySide6.QtWidgets import QSystemTrayIcon
                icon = QSystemTrayIcon.Warning
            except Exception:
                icon = None
            self.tray.toast("Phone disconnected",
                            f"{waiting} lost mid-transfer \u2014 {waiting_count} {noun} waiting",
                            page=PAGE_TRANSFERS, icon=icon)
        self._prev_waiting = waiting
        aborted = bool(snap.get("aborted"))
        if aborted and not self._prev_aborted:
            try:
                from PySide6.QtWidgets import QSystemTrayIcon
                icon = QSystemTrayIcon.Critical
            except Exception:
                icon = None
            self.tray.toast("Transfers stopped",
                            f"{snap.get('consecutive_failures', 0)} failures in a row \u2014 open Transfers",
                            page=PAGE_TRANSFERS, icon=icon)
        self._prev_aborted = aborted
        self._update_tray_status()

    def _record_history(self, kind: str, summary: str, detail=None) -> None:
        try:
            record = getattr(self.ctx, "record_history", None)
            if callable(record):
                record(kind, summary, detail)
            else:
                from filetransfermanager.core import history as history_mod
                history_mod.add(self.ctx.jobstore_conn, kind, summary, detail)
        except Exception:
            logger.debug("could not record history", exc_info=True)

    # -- device polling -----------------------------------------------------------------
    def start_device_poll(self, poll_fn, interval_ms: int = 3000) -> None:
        if self._closing:
            return  # no new polls once shutdown has started
        self.stop_device_poll()
        # No parent: a running QThread must never be destroyed as a side effect of the window's
        # destruction (Qt aborts the process); stop_device_poll joins it and, on timeout,
        # detaches and retains it until it finishes.
        worker = DevicePollWorker(poll_fn, interval_ms)
        worker.polled.connect(self._on_device_polled)
        self._poll_worker = worker
        worker.start()

    def stop_device_poll(self) -> bool:
        """Stop the device-poll worker; returns True if its thread is still alive after the
        bounded join (caller must then not close a provider it may still be calling)."""
        worker = self._poll_worker
        if worker is None:
            return False
        self._poll_worker = None
        worker.stop()
        # Bounded but generous: the device-pill poll sleeps in 100 ms chunks (see
        # DevicePollWorker), so a real in-flight provider call is the only thing that can
        # still take a while; wait long enough that it normally finishes before we give up.
        if worker.wait(self.POLL_STOP_TIMEOUT_MS):
            return False
        logger.warning("Device poll worker did not stop within %dms of close()",
                       self.POLL_STOP_TIMEOUT_MS)
        # Never leave a running QThread parented to (or destroyed with) the window. Keep it
        # referenced until it finishes; its dedicated poll provider is closed by the worker
        # at the end of run() (after the live poll call returns). If this context owns the
        # shared provider too, defer that close until the poll thread has actually exited.
        try:
            worker.setParent(None)
        except RuntimeError:
            pass
        try:
            worker.polled.disconnect(self._on_device_polled)
        except (RuntimeError, TypeError):
            pass
        _ORPHANED_WORKERS.add(worker)
        worker.finished.connect(lambda w=worker: _release_orphaned_worker(w))
        if getattr(self.ctx, "owns_provider", False):
            worker.finished.connect(lambda: self._close_provider_deferred())
        if worker.isFinished():
            _release_orphaned_worker(worker)
            if getattr(self.ctx, "owns_provider", False):
                self._close_provider_deferred()
        return True

    def _close_provider_deferred(self) -> None:
        close = getattr(self.ctx, "close_provider_deferred", None)
        if callable(close):
            close()

    def _on_device_polled(self, connected: bool, name: str, free, total) -> None:
        if self._closing:
            return
        self.device_pill.set_state(connected, name, free, total)
        self.home_page.set_device_state(connected, name, free, total)
        prev_connected = self._last_connected
        prev_name = self._last_device_name
        self._last_connected = bool(connected)
        self._last_device_name = name or ""
        first_poll = not self._ever_polled
        self._ever_polled = True
        if connected and not prev_connected and not first_poll:
            self.tray.toast("Phone connected", f"{name or self.ctx.config.device} connected", page=0)
        self._update_tray_status()
        if not connected:
            return
        transfer = self.ctx.transfer
        waiting = bool(getattr(transfer, "waiting_device", None)
                       or getattr(transfer, "waiting_for_decision", False))
        # Only react to a real (re)connection or an outstanding waiting state: calling
        # device_reconnected() on every 3 s tick would clear user pauses (and disk-full or
        # waiting-for-decision pauses).
        if (not prev_connected) or prev_name != (name or "") or waiting:
            transfer.device_reconnected(name)

    def closeEvent(self, event) -> None:  # noqa: N802
        if (self.tray.active and not self._allow_close
                and bool(getattr(self.ctx.config, "close_to_tray", True))):
            event.ignore()
            self.hide()
            self.tray.notify_hidden_once()
            return
        self._closing = True
        self.tray.shutdown()
        try:
            self.browse_page.shutdown_thumbs()
        except Exception:
            pass
        poll_alive = self.stop_device_poll()
        snapshot_alive = bool(self.transfers_page.stop())
        try:
            sync_alive = bool(self.sync_page.stop())
        except Exception:
            sync_alive = False
        try:
            self.ctx.shutdown(skip_provider_close=poll_alive,
                              skip_db_close=snapshot_alive or sync_alive)
        except Exception:
            pass
        super().closeEvent(event)

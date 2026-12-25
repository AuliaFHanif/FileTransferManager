"""Sync page (plan §3 item 4, Phase 5): scan -> preview counters -> run with counted progress.

All provider/scan/plan/transfer work runs off the GUI thread (QThread workers + the shared
SyncService / TransferService); status updates arrive through a queued Qt signal. The live
progress bar is determinate: its range is the real number of queued jobs and its value is the
number of jobs that reached a terminal state — never a fake percentage.
"""
from __future__ import annotations

import logging
from threading import Event

from PySide6.QtCore import QObject, Qt, QThread, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QHBoxLayout, QHeaderView, QLabel, QProgressBar, QPushButton,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from filetransfermanager.core.errors import FileTransferManagerError
from filetransfermanager.services.sync import PREVIEW_LIMIT, SyncService, friendly_error
from ..context import HistorySink
from ..dedupe_dialog import DedupeDialog
from ..models import format_size
from ..workers import run_async

logger = logging.getLogger(__name__)

_ORPHANED_SYNC_WORKERS: set[QThread] = set()
_BUSY_PHONE_STATES = ("queued", "running", "verifying")


def format_scan_progress(folders: int, items: int) -> str:
    return f"Scanned {int(folders):,} folders \u00b7 {int(items):,} items"


def format_eta(seconds) -> str:
    if seconds is None:
        return "--:--"
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return "--:--"
    if value < 0:
        return "--:--"
    total = int(round(value))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def format_run_label(copied, total, bytes_done, bytes_total, speed_bps, eta_seconds) -> str:
    """`Copied 318/1,204 · 412.3 MB of 1.8 GB · 14.2 MB/s · ETA 1:42` from real numbers."""
    speed = float(speed_bps or 0.0)
    if speed > 0:
        speed_text = f"{format_size(int(speed))}/s"
    else:
        speed_text = "0 B/s"
    eta_text = format_eta(eta_seconds) if eta_seconds is not None else "--:--"
    return (f"Copied {int(copied):,}/{int(total):,} \u00b7 {format_size(int(bytes_done))} of "
            f"{format_size(int(bytes_total))} \u00b7 {speed_text} \u00b7 ETA {eta_text}")


class _StatusRelay(QObject):
    status_changed = Signal(dict)


class SyncScanWorker(QThread):
    """Runs scan->plan->preview (manifest only) through SyncService on a worker thread."""

    finished_ok = Signal(object)  # PlanResult | None (cancelled)
    failed = Signal(str, str)     # code, friendly message

    def __init__(self, sync, scan_subpath=None, parent=None) -> None:
        super().__init__(parent)
        self.sync = sync
        self.scan_subpath = scan_subpath
        self._cancel = Event()

    def cancel(self) -> None:
        self._cancel.set()
        try:
            self.sync.cancel()
        except Exception:  # noqa: BLE001
            pass

    def run(self) -> None:
        try:
            result = self.sync.preview(self.scan_subpath, cancel=self._cancel)
        except FileTransferManagerError as exc:
            code, message = friendly_error(exc)
            self.failed.emit(code, message)
        except Exception as exc:  # noqa: BLE001
            code, message = friendly_error(exc)
            self.failed.emit(code, message)
        else:
            self.finished_ok.emit(result)


class SyncRunWorker(QThread):
    """Runs SyncService.run (or resume_pending) through the shared TransferService."""

    finished_ok = Signal(object)  # status dict | None (nothing to resume)
    failed = Signal(str, str)

    def __init__(self, sync, *, resume: bool = False, parent=None) -> None:
        super().__init__(parent)
        self.sync = sync
        self.resume = resume
        self._cancel = Event()

    def cancel(self) -> None:
        self._cancel.set()
        try:
            self.sync.cancel()
        except Exception:  # noqa: BLE001
            pass

    def run(self) -> None:
        try:
            if self.resume:
                result = self.sync.resume_pending(cancel=self._cancel)
            else:
                result = self.sync.run(cancel=self._cancel)
        except FileTransferManagerError as exc:
            code, message = friendly_error(exc)
            self.failed.emit(code, message)
        except Exception as exc:  # noqa: BLE001
            code, message = friendly_error(exc)
            self.failed.emit(code, message)
        else:
            self.finished_ok.emit(result)


class SyncPage(QWidget):
    busy_changed = Signal(bool)
    run_finished = Signal(str)  # Done summary line (for the tray toast)

    COLUMNS = ("Path", "Size")

    def __init__(self, ctx, parent=None, *, recycle=None, sync_service=None,
                 auto_check_pending: bool = True) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._recycle = recycle
        self.history_sink = HistorySink(ctx)
        sync = sync_service if sync_service is not None else getattr(ctx, "sync", None)
        if sync is None:
            sync = SyncService(ctx.provider, ctx.inventory_conn, ctx.jobstore_conn, ctx.transfer,
                               ctx.config, ctx.state_dir, history=self.history_sink.add)
        self.sync = sync
        self._relay = _StatusRelay(self)
        self._relay.status_changed.connect(self._on_status)
        self.sync.on_status = self._relay.status_changed.emit

        self._scan_worker: SyncScanWorker | None = None
        self._run_worker: SyncRunWorker | None = None
        # Keep every live QThread referenced until its `finished` signal fires: the done
        # handlers run on the queued finished_ok signal *before* run() returns, and dropping
        # the last reference there would destroy a still-running QThread (process abort).
        self._running_workers: set[QThread] = set()
        self._mode = "idle"
        self._auto_run = False
        self._plan_ready = False
        self._last_status: dict | None = None
        self._last_preview_sig = None
        self._pending_count = 0
        self._closed = False
        self._pending_async = 0
        self._close_sink_when_idle = False

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(8)

        heading = QLabel("Sync")
        heading.setObjectName("Heading")
        root.addWidget(heading)

        controls = QHBoxLayout()
        controls.addWidget(QLabel("Source:"))
        self.scope_combo = QComboBox()
        self.scope_combo.addItem("Entire phone (same as CLI)", None)
        self.scope_combo.addItem("Download folder", "Download")
        controls.addWidget(self.scope_combo)
        self.dest_label = QLabel(f"Destination: {self.ctx.config.dest_dir_for(self.ctx.config.device)}")
        self.dest_label.setObjectName("SubHeading")
        controls.addWidget(self.dest_label)
        controls.addStretch(1)
        self.scan_btn = QPushButton("Scan phone")
        self.run_btn = QPushButton("Run sync")
        self.run_btn.setEnabled(False)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setObjectName("Secondary")
        self.cancel_btn.setEnabled(False)
        self.dedupe_btn = QPushButton("Dedupe\u2026")
        self.dedupe_btn.setObjectName("Secondary")
        controls.addWidget(self.scan_btn)
        controls.addWidget(self.run_btn)
        controls.addWidget(self.cancel_btn)
        controls.addWidget(self.dedupe_btn)
        root.addLayout(controls)

        self.resume_btn = QPushButton("Resume pending")
        self.resume_btn.setObjectName("Secondary")
        self.resume_btn.setVisible(False)
        resume_row = QHBoxLayout()
        resume_row.addWidget(self.resume_btn)
        resume_row.addStretch(1)
        root.addLayout(resume_row)

        self.banner = QLabel("")
        self.banner.setObjectName("Banner")
        self.banner.setWordWrap(True)
        self.banner.setVisible(False)
        root.addWidget(self.banner)

        self.scan_label = QLabel("No scan yet.")
        self.scan_label.setObjectName("SubHeading")
        root.addWidget(self.scan_label)

        # ---- preview / counters panel ----
        preview_row = QHBoxLayout()
        left = QVBoxLayout()
        preview_heading = QLabel("Plan counters")
        left.addWidget(preview_heading)
        self.preview_table = QTableWidget(0, 2)
        self.preview_table.setHorizontalHeaderLabels(("Counter", "Value"))
        self.preview_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Fixed)
        self.preview_table.setColumnWidth(0, 200)
        self.preview_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.preview_table.verticalHeader().setVisible(False)
        self.preview_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.preview_table.setMaximumHeight(275)
        left.addWidget(self.preview_table)
        right = QVBoxLayout()
        reasons_heading = QLabel("Filtered out by reason")
        right.addWidget(reasons_heading)
        self.reasons_table = QTableWidget(0, 2)
        self.reasons_table.setHorizontalHeaderLabels(("Class", "Count"))
        self.reasons_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.reasons_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.reasons_table.verticalHeader().setVisible(False)
        self.reasons_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.reasons_table.setMaximumHeight(190)
        right.addWidget(self.reasons_table)
        preview_row.addLayout(left, 3)
        preview_row.addLayout(right, 2)
        root.addLayout(preview_row)

        self.to_copy_label = QLabel("To copy: nothing planned yet")
        root.addWidget(self.to_copy_label)
        self.to_copy_table = QTableWidget(0, len(self.COLUMNS))
        self.to_copy_table.setHorizontalHeaderLabels(self.COLUMNS)
        self.to_copy_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.to_copy_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Fixed)
        self.to_copy_table.setColumnWidth(1, 96)
        self.to_copy_table.verticalHeader().setVisible(False)
        self.to_copy_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.to_copy_table.setMaximumHeight(150)
        root.addWidget(self.to_copy_table)

        # ---- live run panel ----
        run_heading = QLabel("Run")
        root.addWidget(run_heading)
        self.run_bar = QProgressBar()
        self.run_bar.setRange(0, 1)
        self.run_bar.setValue(0)
        self.run_bar.setTextVisible(False)
        root.addWidget(self.run_bar)
        self.run_label = QLabel("")
        self.run_label.setObjectName("SubHeading")
        root.addWidget(self.run_label)
        self.current_label = QLabel("")
        root.addWidget(self.current_label)
        self.summary_label = QLabel("")
        self.summary_label.setObjectName("Summary")
        self.summary_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.summary_label.setWordWrap(True)
        root.addWidget(self.summary_label)
        self.last_run_label = QLabel("")
        self.last_run_label.setObjectName("SubHeading")
        self.last_run_label.setWordWrap(True)
        root.addWidget(self.last_run_label)
        root.addStretch(1)

        self.scan_btn.clicked.connect(lambda: self.start_scan())
        self.run_btn.clicked.connect(self.start_run)
        self.cancel_btn.clicked.connect(self.cancel_current)
        self.dedupe_btn.clicked.connect(self.open_dedupe)
        self.resume_btn.clicked.connect(self.start_resume)

        self.refresh_last_run()
        if auto_check_pending:
            self.refresh_pending()

    # -- history ----------------------------------------------------------------------
    def _run_async_tracked(self, fn, on_done=None) -> None:
        """run_async that keeps count of in-flight thread-pool reads so stop() never closes
        the SQLite history connection under a thread that is still using it."""
        self._pending_async += 1

        def _done(result):
            try:
                if on_done is not None:
                    on_done(result)
            finally:
                self._async_finished()

        def _error(_msg):
            self._async_finished()

        run_async(fn, on_done=_done, on_error=_error)

    def _async_finished(self) -> None:
        self._pending_async = max(0, self._pending_async - 1)
        if self._pending_async == 0 and self._close_sink_when_idle:
            self._close_sink_when_idle = False
            self.history_sink.close()

    def refresh_last_run(self) -> None:
        if self._closed:
            return
        self._run_async_tracked(self._load_last_run, self._apply_last_run)

    def _load_last_run(self):
        for row in self.history_sink.recent(50):
            if row.get("kind") == "sync.run":
                return row
        return None

    def _apply_last_run(self, row) -> None:
        if self._closed or not row:
            return
        ts = str(row.get("ts") or "")[:16].replace("T", " ")
        self.last_run_label.setText(f"Last sync: {row.get('summary', '')} ({ts})")

    def refresh_pending(self) -> None:
        if self._closed:
            return
        self._run_async_tracked(self._count_pending, self._apply_pending)

    def _count_pending(self) -> int:
        try:
            return self.history_sink.count_pending_phone_to_pc()
        except Exception:  # noqa: BLE001
            return 0

    def _apply_pending(self, count: int) -> None:
        if self._closed:
            return
        self._pending_count = int(count or 0)
        self.resume_btn.setVisible(self._pending_count > 0 and self._mode == "idle")
        if self._pending_count > 0:
            self.resume_btn.setText(f"Resume {self._pending_count} pending transfer(s)")
        else:
            self.resume_btn.setText("Resume pending")

    # -- controls -----------------------------------------------------------------------
    def _current_scope(self):
        try:
            return self.scope_combo.currentData()
        except Exception:  # noqa: BLE001
            return None

    def _set_banner(self, text: str) -> None:
        self.banner.setText(text or "")
        self.banner.setVisible(bool(text))

    def _set_busy(self, busy: bool) -> None:
        self.scan_btn.setEnabled(not busy)
        self.cancel_btn.setEnabled(busy)
        self.dedupe_btn.setEnabled(not busy)
        if busy:
            self.run_btn.setEnabled(False)
            self.resume_btn.setVisible(False)
        else:
            self.run_btn.setEnabled(bool(self._plan_ready))
            self.resume_btn.setVisible(self._pending_count > 0)
        self.scope_combo.setEnabled(not busy)
        self.busy_changed.emit(busy)

    def is_busy(self) -> bool:
        return self._mode in ("scan", "run", "resume")

    def start_scan(self, *, auto_run: bool = False) -> None:
        if self.is_busy():
            return
        self._mode = "scan"
        self._auto_run = bool(auto_run)
        self._plan_ready = False
        self._set_banner("")
        self.run_label.setText("")
        self.summary_label.setText("")
        self.current_label.setText("")
        self.scan_label.setText("Scanning phone\u2026")
        self._set_busy(True)
        worker = SyncScanWorker(self.sync, self._current_scope(), parent=None)
        worker.finished_ok.connect(self._on_scan_done)
        worker.failed.connect(self._on_scan_failed)
        self._scan_worker = worker
        self._start_worker(worker)

    def _start_worker(self, worker: QThread) -> None:
        self._running_workers.add(worker)
        worker.finished.connect(lambda w=worker: self._running_workers.discard(w))
        worker.start()

    def cancel_current(self) -> None:
        if self._scan_worker is not None and self._scan_worker.isRunning():
            self._scan_worker.cancel()
            self.scan_label.setText("Cancelling scan\u2026")
        if self._run_worker is not None and self._run_worker.isRunning():
            self._run_worker.cancel()
            self.current_label.setText("Cancelling \u2014 stopping the current transfer\u2026")
        try:
            self.sync.cancel()
        except Exception:  # noqa: BLE001
            pass

    def start_run(self) -> None:
        if self.is_busy() or not self._plan_ready:
            return
        self._mode = "run"
        self._auto_run = False
        self._set_banner("")
        self.summary_label.setText("")
        self.run_label.setText("Starting\u2026")
        self.current_label.setText("")
        self.run_bar.setRange(0, 1)
        self.run_bar.setValue(0)
        self._set_busy(True)
        worker = SyncRunWorker(self.sync, resume=False, parent=None)
        worker.finished_ok.connect(self._on_run_done)
        worker.failed.connect(self._on_run_failed)
        self._run_worker = worker
        self._start_worker(worker)

    def start_resume(self) -> None:
        if self.is_busy():
            return
        self._mode = "resume"
        self._set_banner("")
        self.summary_label.setText("")
        self.run_label.setText("Resuming pending transfers\u2026")
        self.current_label.setText("")
        self._set_busy(True)
        worker = SyncRunWorker(self.sync, resume=True, parent=None)
        worker.finished_ok.connect(self._on_run_done)
        worker.failed.connect(self._on_run_failed)
        self._run_worker = worker
        self._start_worker(worker)

    def start_sync(self) -> None:
        """Tray 'Sync now': scan+plan then run automatically (entire phone, Copy-new-only)."""
        if self.is_busy():
            return
        try:
            self.scope_combo.setCurrentIndex(0)
        except Exception:  # noqa: BLE001
            pass
        self.start_scan(auto_run=True)

    def open_dedupe(self) -> DedupeDialog:
        existing = getattr(self, "_dedupe_dialog", None)
        if existing is not None and existing.isVisible():
            existing.raise_()
            existing.activateWindow()
            return existing
        dialog = DedupeDialog(self.ctx, self, recycle=self._recycle)
        dialog.setAttribute(Qt.WA_DeleteOnClose, False)
        self._dedupe_dialog = dialog
        dialog.show()
        dialog.start_scan()
        return dialog

    # -- status / results -----------------------------------------------------------------
    def _on_status(self, status: dict) -> None:
        if self._closed:
            return
        self._last_status = status
        phase = status.get("phase")
        scan = status.get("scan") or {}
        if phase in ("scanning", "planning"):
            self.scan_label.setText(format_scan_progress(scan.get("folders", 0), scan.get("items", 0)))
        plan = status.get("plan")
        if plan is not None:
            sig = (self._status_plan_signature(status))
            if sig != self._last_preview_sig:
                self._last_preview_sig = sig
                self._render_preview(status)
        if phase == "running":
            self._render_run(status)
        if status.get("waiting_device"):
            self._set_banner(
                f"Phone disconnected \u2014 waiting for {status.get('waiting_device')} to return. "
                "The remaining transfers stay queued; reconnect and unlock the phone.")
        elif status.get("paused") and phase == "running":
            self._set_banner("Transfers paused \u2014 press Resume all on the Transfers page or Cancel here.")

    @staticmethod
    def _status_plan_signature(status: dict):
        plan = status.get("plan") or {}
        return (plan.get("wanted"), plan.get("present"), plan.get("to_copy"),
                plan.get("duplicate"), plan.get("needed_bytes"),
                plan.get("folders_to_create"), tuple(sorted((plan.get("filtered_out_by_reason") or {}).items())),
                tuple(item.get("rel") for item in (status.get("to_copy") or ())[:PREVIEW_LIMIT]))

    def _render_preview(self, status: dict) -> None:
        plan = status.get("plan") or {}
        reasons = plan.get("filtered_out_by_reason") or {}
        filtered_total = sum(int(v) for v in reasons.values())
        rows = [
            ("Wanted on phone", f"{int(plan.get('wanted', 0)):,}"),
            ("Already present", f"{int(plan.get('present', 0)):,}"),
            ("To copy", f"{int(plan.get('to_copy', 0)):,} \u00b7 "
                        f"{format_size(int(plan.get('needed_bytes', 0)))}"),
            ("Duplicate-skipped", f"{int(plan.get('duplicate', 0)):,} "
                                  f"(DUP_N {int(plan.get('n_variant_skipped', 0)):,} + "
                                  f"duplicate {int(plan.get('duplicate', 0)):,})"),
            ("Filtered out", f"{filtered_total:,}"),
            ("Folders to create", f"{int(plan.get('folders_to_create', 0)):,}"),
        ]
        self.preview_table.setRowCount(len(rows))
        for r, (label, value) in enumerate(rows):
            self.preview_table.setItem(r, 0, QTableWidgetItem(label))
            self.preview_table.setItem(r, 1, QTableWidgetItem(value))
        items = sorted(reasons.items(), key=lambda kv: (-int(kv[1]), kv[0]))
        self.reasons_table.setRowCount(len(items))
        for r, (cls, count) in enumerate(items):
            self.reasons_table.setItem(r, 0, QTableWidgetItem(str(cls)))
            self.reasons_table.setItem(r, 1, QTableWidgetItem(f"{int(count):,}"))
        to_copy = status.get("to_copy") or []
        total = int(status.get("to_copy_total", plan.get("to_copy", 0)) or 0)
        if total > len(to_copy):
            self.to_copy_label.setText(
                f"To copy: {total:,} files (showing first {len(to_copy):,})")
        else:
            self.to_copy_label.setText(f"To copy: {total:,} files")
        self.to_copy_table.setRowCount(len(to_copy))
        for r, item in enumerate(to_copy):
            self.to_copy_table.setItem(r, 0, QTableWidgetItem(str(item.get("rel", ""))))
            self.to_copy_table.setItem(r, 1, QTableWidgetItem(format_size(int(item.get("size", 0)))))
        scan_line = status.get("scan_line") or ""
        if scan_line and self._mode != "scan":
            self.scan_label.setText(scan_line)

    def _render_run(self, status: dict) -> None:
        run = status.get("run") or {}
        total = int(run.get("total", 0) or 0)
        processed = int(run.get("processed", 0) or 0)
        self.run_bar.setRange(0, max(1, total))
        self.run_bar.setValue(max(0, min(total, processed)))
        self.run_label.setText(format_run_label(
            run.get("copied", 0), total, run.get("bytes_done", 0), run.get("bytes_total", 0),
            status.get("speed_bps", 0.0), status.get("eta_seconds")))
        current = status.get("current") or ""
        if current:
            self.current_label.setText(f"Current: {current}")

    def _on_scan_done(self, result) -> None:
        self._scan_worker = None
        if self._closed:
            return
        status = self.sync.status()
        if result is None:
            self._mode = "idle"
            self._auto_run = False
            self.scan_label.setText("Scan cancelled.")
            self._set_banner("")
            self._set_busy(False)
            return
        plan = status.get("plan") or {}
        self._last_preview_sig = None
        self._last_status = status
        self._render_preview(status)
        scan = status.get("scan") or {}
        self.scan_label.setText(
            f"{format_scan_progress(scan.get('folders', 0), scan.get('items', 0))} \u00b7 plan ready")
        unreadable = int(scan.get("unreadable", 0) or 0)
        if unreadable:
            self._set_banner(
                f"{unreadable} folder(s) on the phone could not be read \u2014 the preview may be "
                "incomplete. Unlock the phone and scan again.")
        self.summary_label.setText(status.get("summary") or "")
        self._plan_ready = int(plan.get("to_copy", 0) or 0) > 0
        self.refresh_last_run()
        if self._auto_run:
            # Tray 'Sync now': keep the busy state continuous into the run (no flicker where the
            # tray action briefly re-enables between scan and run).
            self._auto_run = False
            self._mode = "idle"
            if self._plan_ready:
                self.start_run()
            else:
                self.run_label.setText("Nothing new to copy \u2014 backup is up to date.")
                self._set_busy(False)
        else:
            self._mode = "idle"
            self._set_busy(False)

    def _on_scan_failed(self, code: str, message: str) -> None:
        self._scan_worker = None
        if self._closed:
            return
        self._mode = "idle"
        self._auto_run = False
        self.scan_label.setText("Scan failed.")
        self._set_banner(message)
        self._set_busy(False)

    def _on_run_done(self, status) -> None:
        self._run_worker = None
        if self._closed:
            return
        self._plan_ready = False
        self._mode = "idle"
        if status is None:
            self.run_label.setText("Nothing to resume.")
            self._set_busy(False)
            return
        run = status.get("run") or {}
        total = int(run.get("total", 0) or 0)
        self.run_bar.setRange(0, max(1, total))
        self.run_bar.setValue(total if status.get("phase") == "done" else int(run.get("processed", 0) or 0))
        self.run_label.setText(format_run_label(
            run.get("copied", 0), total, run.get("bytes_done", 0), run.get("bytes_total", 0),
            status.get("speed_bps", 0.0), status.get("eta_seconds")))
        self.current_label.setText("")
        summary = status.get("summary") or ""
        self.summary_label.setText(summary)
        phase = status.get("phase")
        if phase == "failed":
            self._set_banner(status.get("error") or "Sync failed.")
        elif phase == "cancelled":
            self._set_banner("Sync cancelled \u2014 remaining files are deferred; scan again to continue.")
        else:
            self._set_banner("")
        self._set_busy(False)
        self.refresh_last_run()
        self.refresh_pending()
        if summary:
            self.run_finished.emit(summary)

    def _on_run_failed(self, code: str, message: str) -> None:
        self._run_worker = None
        if self._closed:
            return
        self._mode = "idle"
        self._set_banner(message)
        self._set_busy(False)
        self.refresh_pending()

    # -- lifecycle ---------------------------------------------------------------------
    def stop(self) -> bool:
        """Stop workers on window close; returns True when a thread is still alive."""
        self._closed = True
        alive = False
        workers = list(self._running_workers)
        for worker in (self._scan_worker, self._run_worker):
            if worker is not None and worker not in workers:
                workers.append(worker)
        for worker in workers:
            if worker.isFinished():
                continue
            try:
                worker.cancel()
            except Exception:  # noqa: BLE001
                pass
            if not worker.wait(2000):
                alive = True
                try:
                    worker.setParent(None)
                except RuntimeError:
                    pass
                _ORPHANED_SYNC_WORKERS.add(worker)
        dialog = getattr(self, "_dedupe_dialog", None)
        if dialog is not None:
            try:
                dialog.stop()
            except Exception:  # noqa: BLE001
                pass
        if self._pending_async > 0:
            # A thread-pool read is still using the history connection: close it when the
            # last in-flight callback returns (closing under a live reader crashed SQLite).
            self._close_sink_when_idle = True
        else:
            self.history_sink.close()
        return alive

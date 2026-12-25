"""Home page (plan item 5): device card, inventory stats, scan/browse/transfers actions."""
from __future__ import annotations

from threading import Event

from PySide6.QtCore import QThread, Signal, Qt
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QMessageBox, QProgressBar, QPushButton, QVBoxLayout, QWidget,
)

from filetransfermanager.core import inventory
from filetransfermanager.core.errors import FileTransferManagerError
from ..models import format_size
from ..workers import run_async


class ScanWorker(QThread):
    """Runs inventory.scan_phone with a real per-item progress signal, cancellable.

    scan_phone's `cancel` arg must be an object with `.is_set()` (or a plain bool) — passing a
    bare callable makes `bool(cancel)` always truthy and cancels instantly, so we use an Event.
    """

    progress = Signal(int, int)
    finished_ok = Signal(int)
    cancelled = Signal()
    failed = Signal(str)

    def __init__(self, provider, conn, device: str, parent=None) -> None:
        super().__init__(parent)
        self.provider = provider
        self.conn = conn
        self.device = device
        self._cancel_event = Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def run(self) -> None:
        def progress(done, total):
            self.progress.emit(done, total)

        try:
            sid = inventory.scan_phone(self.provider, self.conn, self.device,
                                        progress=progress, cancel=self._cancel_event)
            self.finished_ok.emit(sid)
        except FileTransferManagerError as exc:
            if exc.code == "cancelled" or self._cancel_event.is_set():
                self.cancelled.emit()
            else:
                self.failed.emit(str(exc))
        except Exception as exc:  # noqa: BLE001
            if self._cancel_event.is_set():
                self.cancelled.emit()
            else:
                self.failed.emit(str(exc))


class HomePage(QWidget):
    browse_requested = Signal()
    transfers_requested = Signal()

    def __init__(self, ctx, parent=None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._scan_worker: ScanWorker | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(16)

        heading = QLabel("Home")
        heading.setObjectName("Heading")
        layout.addWidget(heading)

        # Device card
        self.device_card = QFrame()
        self.device_card.setObjectName("Card")
        dc = QVBoxLayout(self.device_card)
        self.device_label = QLabel("Phone not connected")
        self.device_label.setObjectName("SubHeading")
        self.last_scan_label = QLabel("No scan yet")
        dc.addWidget(self.device_label)
        dc.addWidget(self.last_scan_label)
        layout.addWidget(self.device_card)

        # Stats card
        self.stats_card = QFrame()
        self.stats_card.setObjectName("Card")
        sc = QVBoxLayout(self.stats_card)
        self.stats_label = QLabel("No scan yet")
        sc.addWidget(self.stats_label)
        layout.addWidget(self.stats_card)

        # Scan progress — the label below is the real counted-work readout (folders/files seen
        # so far); the bar stays indeterminate (no fake percentage: scan_phone doesn't know the
        # total ahead of time) but the count is the primary, trustworthy progress signal.
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(False)
        self.progress_bar.setTextVisible(False)
        layout.addWidget(self.progress_bar)
        self.scan_status = QLabel("")
        self.scan_status.setObjectName("SubHeading")
        font = self.scan_status.font()
        font.setBold(True)
        self.scan_status.setFont(font)
        layout.addWidget(self.scan_status)

        # Buttons
        btn_row = QHBoxLayout()
        self.browse_btn = QPushButton("Browse phone")
        self.scan_btn = QPushButton("Scan phone")
        self.cancel_scan_btn = QPushButton("Cancel")
        self.cancel_scan_btn.setObjectName("Secondary")
        self.cancel_scan_btn.setVisible(False)
        self.transfers_btn = QPushButton("Open Transfers")
        self.transfers_btn.setObjectName("Secondary")
        btn_row.addWidget(self.browse_btn)
        btn_row.addWidget(self.scan_btn)
        btn_row.addWidget(self.cancel_scan_btn)
        btn_row.addWidget(self.transfers_btn)
        btn_row.addStretch(1)
        layout.addLayout(btn_row)
        layout.addStretch(1)

        self.browse_btn.clicked.connect(self.browse_requested.emit)
        self.transfers_btn.clicked.connect(self.transfers_requested.emit)
        self.scan_btn.clicked.connect(self.start_scan)
        self.cancel_scan_btn.clicked.connect(self.cancel_scan)

        self.refresh_stats()

    # -- device state (kept in sync with the status-bar pill; see MainWindow) --------------
    def set_device_state(self, connected: bool, name: str, free, total) -> None:
        if connected and name:
            text = f"Connected: {name}"
            if free is not None and total is not None:
                text += f" \u00b7 {format_size(free)} free of {format_size(total)}"
            self.device_label.setText(text)
        else:
            self.device_label.setText("Phone not connected")

    # -- stats -----------------------------------------------------------------------
    def refresh_stats(self) -> None:
        run_async(self._load_stats, on_done=self._apply_stats, on_error=self._stats_error)

    def _load_stats(self):
        conn = self.ctx.inventory_conn
        row = conn.execute("SELECT * FROM scan_run ORDER BY id DESC LIMIT 1").fetchone()
        last_scan = dict(row) if row else None
        counts = inventory.counts_by_cls(conn)
        keep = inventory.keep_stats(conn)
        return last_scan, counts, keep

    def _apply_stats(self, result) -> None:
        last_scan, counts, keep = result
        if last_scan is None:
            self.last_scan_label.setText("No scan yet")
            self.stats_label.setText("No scan yet — run Scan phone to populate the inventory.")
            return
        when = last_scan.get("finished") or last_scan.get("started") or ""
        state = "complete" if last_scan.get("complete") else "incomplete"
        self.last_scan_label.setText(f"Last scan: {when} ({state})")
        total_files = keep.get("files", 0)
        total_folders = keep.get("folders", 0)
        by_cls = ", ".join(f"{k}: {v}" for k, v in sorted(counts.items())) or "none"
        self.stats_label.setText(
            f"{total_files} files / {total_folders} folders\nBy class: {by_cls}"
        )

    def _stats_error(self, message: str) -> None:
        self.stats_label.setText(f"Could not load stats: {message}")

    # -- scan --------------------------------------------------------------------------
    def start_scan(self) -> None:
        if self._scan_worker and self._scan_worker.isRunning():
            return
        self.progress_bar.setVisible(True)
        self.progress_bar.setRange(0, 0)
        self.scan_status.setText("Scanning\u2026")
        self.scan_btn.setEnabled(False)
        self.cancel_scan_btn.setVisible(True)
        worker = ScanWorker(self.ctx.provider, self.ctx.inventory_conn, self.ctx.config.device, self)
        worker.progress.connect(self._on_scan_progress)
        worker.finished_ok.connect(self._on_scan_done)
        worker.cancelled.connect(self._on_scan_cancelled)
        worker.failed.connect(self._on_scan_failed)
        self._scan_worker = worker
        worker.start()

    def cancel_scan(self) -> None:
        if self._scan_worker:
            self._scan_worker.cancel()
            self.scan_status.setText("Cancelling\u2026")

    def _on_scan_progress(self, done: int, total: int) -> None:
        self.progress_bar.setRange(0, 0)
        self.scan_status.setText(f"Scanning\u2026 {done} items scanned")

    def _reset_scan_ui(self) -> None:
        self.progress_bar.setVisible(False)
        self.scan_btn.setEnabled(True)
        self.cancel_scan_btn.setVisible(False)

    def _on_scan_done(self, scan_id: int) -> None:
        self._reset_scan_ui()
        self.scan_status.setText("Scan complete.")
        self.refresh_stats()

    def _on_scan_cancelled(self) -> None:
        """A user-requested cancel is a normal, expected outcome — status only, no warning."""
        self._reset_scan_ui()
        self.scan_status.setText("Scan cancelled.")

    def _on_scan_failed(self, message: str) -> None:
        self._reset_scan_ui()
        self.scan_status.setText(f"Scan failed: {message}")
        if self.isVisible():
            QMessageBox.warning(self, "Scan failed", message)

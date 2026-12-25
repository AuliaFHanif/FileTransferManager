"""Transfers page (plan item 7): determinate progress, sparkline, jobs table, controls.

snapshot() does a SQLite read (jobstore.list_jobs) under TransferService's lock, so it must never
run on the GUI thread (review finding 4): a SnapshotWorker QThread polls it off-GUI and emits a
cached dict via a queued signal; the GUI only ever renders the latest snapshot it was handed.
"""
from __future__ import annotations

import logging

from PySide6.QtCore import QThread, Signal, Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QHeaderView, QLabel, QProgressBar, QPushButton, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from ..models import format_size
from ..sparkline import Sparkline

logger = logging.getLogger(__name__)

COLUMNS = ("Name", "Direction", "Size", "State", "Error", "Actions")

# Snapshot workers that survived their bounded join on shutdown: detached from the page and kept
# referenced until they exit so Qt never destroys a running QThread.
_ORPHANED_SNAPSHOT_WORKERS: set["SnapshotWorker"] = set()


def _release_orphaned_snapshot_worker(worker: "SnapshotWorker") -> None:
    _ORPHANED_SNAPSHOT_WORKERS.discard(worker)


def _fmt_eta(seconds) -> str:
    if seconds is None:
        return "--"
    seconds = int(seconds)
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}h{m:02d}m"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


class SnapshotWorker(QThread):
    """Calls service.snapshot() off the GUI thread every `interval_ms` and emits the result."""

    snapshot_ready = Signal(dict)
    _SLEEP_STEP_MS = 50

    def __init__(self, service, interval_ms: int = 250, parent=None) -> None:
        super().__init__(parent)
        self.service = service
        self.interval_ms = interval_ms
        self._stop = False

    def stop(self) -> None:
        self._stop = True
        self.requestInterruption()

    def _stopping(self) -> bool:
        return self._stop or self.isInterruptionRequested()

    def run(self) -> None:
        while not self._stopping():
            try:
                snap = self.service.snapshot()
            except Exception:
                snap = None
            if self._stopping():
                break
            if snap is not None:
                self.snapshot_ready.emit(snap)
            slept = 0
            while slept < self.interval_ms and not self._stopping():
                self.msleep(min(self._SLEEP_STEP_MS, self.interval_ms - slept))
                slept += self._SLEEP_STEP_MS


class TransfersPage(QWidget):
    SNAPSHOT_STOP_TIMEOUT_MS = 2000
    snapshot_updated = Signal(dict)

    def __init__(self, ctx, parent=None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._conflict_cb = None
        self._latest_snapshot: dict | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        heading = QLabel("Transfers")
        heading.setObjectName("Heading")
        root.addWidget(heading)

        self.waiting_banner = QLabel("")
        self.waiting_banner.setObjectName("Banner")
        self.waiting_banner.setVisible(False)
        root.addWidget(self.waiting_banner)

        self.overall_bar = QProgressBar()
        self.overall_bar.setRange(0, 100)
        root.addWidget(self.overall_bar)

        self.active_label = QLabel("No active transfer")
        root.addWidget(self.active_label)

        self.sparkline = Sparkline()
        root.addWidget(self.sparkline)

        controls = QHBoxLayout()
        self.pause_btn = QPushButton("Pause all")
        self.resume_btn = QPushButton("Resume all")
        self.resume_btn.setObjectName("Secondary")
        controls.addWidget(self.pause_btn)
        controls.addWidget(self.resume_btn)
        controls.addStretch(1)
        root.addLayout(controls)

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(5, QHeaderView.Fixed)
        self.table.setColumnWidth(5, 150)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        root.addWidget(self.table)

        self.pause_btn.clicked.connect(lambda: self.ctx.transfer.pause())
        self.resume_btn.clicked.connect(lambda: self.ctx.transfer.resume())

        self._snapshot_worker = SnapshotWorker(self.ctx.transfer, interval_ms=250, parent=self)
        self._snapshot_worker.snapshot_ready.connect(self._on_snapshot)
        self._snapshot_worker.start()

    def set_conflict_handler(self, fn) -> None:
        self._conflict_cb = fn

    def stop(self) -> bool:
        """Stop the background snapshot poller (call before closing/tearing down the app).

        Returns True if the worker thread is still alive after the bounded join; in that case it
        is detached from this page and retained until it finishes (destroying a running QThread
        aborts the process) and the caller should defer closing the SQLite connections.
        """
        worker = self._snapshot_worker
        if worker is None:
            return False
        worker.stop()
        if worker.wait(self.SNAPSHOT_STOP_TIMEOUT_MS):
            return False
        logger.warning("Snapshot worker did not stop within %dms of close()",
                       self.SNAPSHOT_STOP_TIMEOUT_MS)
        try:
            worker.setParent(None)
        except RuntimeError:
            pass
        try:
            worker.snapshot_ready.disconnect(self._on_snapshot)
        except (RuntimeError, TypeError):
            pass
        _ORPHANED_SNAPSHOT_WORKERS.add(worker)
        worker.finished.connect(lambda w=worker: _release_orphaned_snapshot_worker(w))
        if worker.isFinished():
            _release_orphaned_snapshot_worker(worker)
        return True

    def latest_snapshot(self) -> dict | None:
        return self._latest_snapshot

    def refresh(self) -> None:
        """Force a render using the most recently received cached snapshot (tests/manual use)."""
        if self._latest_snapshot is not None:
            self._render(self._latest_snapshot)

    def _on_snapshot(self, snap: dict) -> None:
        self._latest_snapshot = snap
        self._render(snap)
        self.snapshot_updated.emit(snap)

    def _render(self, snap: dict) -> None:
        jobs = snap["jobs"]
        done_bytes = sum(int(j["bytes"]) for j in jobs if j["state"] in ("running", "verifying", "done"))
        total_bytes = sum(int(j["size"]) for j in jobs if j["state"] in
                           ("queued", "running", "verifying", "done", "paused"))
        pct = int(done_bytes * 100 / total_bytes) if total_bytes else 0
        self.overall_bar.setValue(min(100, pct))

        active = snap.get("active")
        if active:
            speed = snap.get("speed_bps") or 0.0
            eta = snap.get("eta_seconds")
            self.active_label.setText(
                f"{active['name']}: {format_size(active['bytes'])}/{format_size(active['size'])}"
                f" \u00b7 {format_size(int(speed))}/s \u00b7 ETA {_fmt_eta(eta)}"
            )
            self.sparkline.push(speed)
        else:
            self.active_label.setText("No active transfer")
            self.sparkline.push(0.0)

        waiting = snap.get("waiting_device")
        if waiting:
            self.waiting_banner.setText(f"Waiting for device: {waiting}")
            self.waiting_banner.setVisible(True)
        else:
            self.waiting_banner.setVisible(False)

        if snap.get("pending_conflict") and self._conflict_cb:
            self._conflict_cb(snap)

        self._render_jobs(jobs)

    def _render_jobs(self, jobs) -> None:
        self.table.setRowCount(len(jobs))
        for row, job in enumerate(jobs):
            self.table.setItem(row, 0, QTableWidgetItem(job["name"]))
            self.table.setItem(row, 1, QTableWidgetItem(job["direction"]))
            self.table.setItem(row, 2, QTableWidgetItem(format_size(job["size"])))
            self.table.setItem(row, 3, QTableWidgetItem(job["state"]))
            self.table.setItem(row, 4, QTableWidgetItem(job["error"] or ""))
            self.table.setRowHeight(row, 28)
            actions = QWidget()
            layout = QHBoxLayout(actions)
            layout.setContentsMargins(2, 2, 2, 2)
            layout.setSpacing(4)
            job_id = job["id"]
            cancel_btn = QPushButton("Cancel")
            cancel_btn.setMinimumWidth(0)
            cancel_btn.setStyleSheet("padding: 3px 8px; font-size: 11px;")
            cancel_btn.setEnabled(job["state"] in ("queued", "running", "verifying", "paused", "waiting_device"))
            cancel_btn.clicked.connect(lambda _=False, jid=job_id: self.ctx.transfer.cancel_job(jid))
            retry_btn = QPushButton("Retry")
            retry_btn.setObjectName("Secondary")
            retry_btn.setMinimumWidth(0)
            retry_btn.setStyleSheet("padding: 3px 8px; font-size: 11px;")
            retry_btn.setEnabled(job["state"] in ("failed", "cancelled", "skip_present"))
            retry_btn.clicked.connect(lambda _=False, jid=job_id: self.ctx.transfer.retry_job(jid))
            layout.addWidget(cancel_btn)
            layout.addWidget(retry_btn)
            self.table.setIndexWidget(self.table.model().index(row, 5), actions)

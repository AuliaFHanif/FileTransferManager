"""Dedupe dialog (plan §3 item 4, §4 dedupe rules, E21): preview groups, confirm, Recycle Bin delete."""
from __future__ import annotations

import logging
from pathlib import Path
from threading import Event

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QDialog, QHBoxLayout, QHeaderView, QLabel, QPushButton,
    QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from filetransfermanager.services import dedupe as dedupe_mod
from .context import HistorySink
from .models import format_size

logger = logging.getLogger(__name__)

_ORPHANED_WORKERS: set[QThread] = set()


class DedupeScanWorker(QThread):
    progress = Signal(int, int)
    finished_ok = Signal(object)
    failed = Signal(str)

    def __init__(self, root: str, *, hash_file=None, parent=None) -> None:
        super().__init__(parent)
        self.root = root
        self.hash_file = hash_file
        self._cancel = Event()

    def cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        try:
            plan = dedupe_mod.scan_destination(
                self.root, hash_file=self.hash_file,
                on_progress=lambda done, total: self.progress.emit(int(done), int(total)),
                cancel=self._cancel)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(f"{type(exc).__name__}: {exc}")
        else:
            self.finished_ok.emit(plan)


class DedupeDeleteWorker(QThread):
    finished_ok = Signal(object)
    failed = Signal(str)

    def __init__(self, plan, state_dir, selected, recycle, history, parent=None) -> None:
        super().__init__(parent)
        self.plan = plan
        self.state_dir = state_dir
        self.selected = list(selected)
        self.recycle = recycle
        self.history = history

    def run(self) -> None:
        try:
            result = dedupe_mod.apply_dedupe(
                self.plan, state_dir=self.state_dir, selected=self.selected,
                recycle=self.recycle, history=self.history)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(f"{type(exc).__name__}: {exc}")
        else:
            self.finished_ok.emit(result)


class DedupeConfirmDialog(QDialog):
    """Confirmation stating how many files and how many bytes go to the Recycle Bin."""

    def __init__(self, count: int, size: int, parent=None) -> None:
        super().__init__(parent)
        self.count = int(count)
        self.byte_size = int(size)
        self.setWindowTitle("Move duplicates to Recycle Bin")
        self.setMinimumWidth(420)
        root = QVBoxLayout(self)
        root.setSpacing(8)
        noun = "file" if self.count == 1 else "files"
        self.message_label = QLabel(
            f"Move {self.count:,} duplicate {noun} ({format_size(self.byte_size)}) to the Recycle Bin?")
        font = self.message_label.font()
        font.setBold(True)
        self.message_label.setFont(font)
        self.message_label.setWordWrap(True)
        root.addWidget(self.message_label)
        hint = QLabel("Files go to the Windows Recycle Bin and can be restored from there. "
                      "Keeper files are never touched.")
        hint.setWordWrap(True)
        hint.setObjectName("SubHeading")
        root.addWidget(hint)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setObjectName("Secondary")
        self.ok_button = QPushButton("Move to Recycle Bin")
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.ok_button)
        root.addLayout(buttons)
        self.cancel_button.clicked.connect(self.reject)
        self.ok_button.clicked.connect(self.accept)


class DedupeDialog(QDialog):
    """Scan the destination tree for R1/R2 duplicates, preview, then recycle the checked files."""

    COLUMNS = ("Delete", "Rule", "Size", "File", "Kept / note")

    def __init__(self, ctx, parent=None, *, recycle=None, hash_file=None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._recycle = recycle
        self._hash_file = hash_file
        self.history_sink = HistorySink(ctx)
        self.root = Path(ctx.config.dest_dir_for(ctx.config.device))
        self.plan = None
        self.delete_result = None
        self._checkboxes: list[tuple[QCheckBox, str, int]] = []  # (checkbox, rel, size)
        self._scan_worker: DedupeScanWorker | None = None
        self._delete_worker: DedupeDeleteWorker | None = None

        self.setWindowTitle("Dedupe destination")
        self.resize(920, 640)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(8)

        heading = QLabel("Duplicate files in the destination")
        heading.setObjectName("Heading")
        layout.addWidget(heading)
        self.root_label = QLabel(f"Destination: {self.root}")
        layout.addWidget(self.root_label)

        controls = QHBoxLayout()
        self.scan_btn = QPushButton("Scan for duplicates")
        self.confirm_btn = QPushButton("Move to Recycle Bin")
        self.confirm_btn.setEnabled(False)
        self.close_btn = QPushButton("Close")
        self.close_btn.setObjectName("Secondary")
        controls.addWidget(self.scan_btn)
        controls.addWidget(self.confirm_btn)
        controls.addStretch(1)
        controls.addWidget(self.close_btn)
        layout.addLayout(controls)

        self.progress_label = QLabel("Not scanned yet.")
        self.progress_label.setObjectName("SubHeading")
        layout.addWidget(self.progress_label)

        self.summary_label = QLabel("")
        layout.addWidget(self.summary_label)

        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Fixed)
        self.table.setColumnWidth(0, 64)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Fixed)
        self.table.setColumnWidth(1, 78)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Fixed)
        self.table.setColumnWidth(2, 84)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        layout.addWidget(self.table, 1)

        self.review_label = QLabel("")
        self.review_label.setWordWrap(True)
        self.review_label.setObjectName("SubHeading")
        layout.addWidget(self.review_label)

        self.result_label = QLabel("")
        font = self.result_label.font()
        font.setBold(True)
        self.result_label.setFont(font)
        self.result_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.result_label)

        self.failures_label = QLabel("")
        self.failures_label.setWordWrap(True)
        self.failures_label.setObjectName("SubHeading")
        layout.addWidget(self.failures_label)

        self.scan_btn.clicked.connect(self.start_scan)
        self.confirm_btn.clicked.connect(self.confirm_delete)
        self.close_btn.clicked.connect(self.close)

    # -- scan ---------------------------------------------------------------------------
    def start_scan(self) -> None:
        if self._scan_worker is not None and self._scan_worker.isRunning():
            return
        self.plan = None
        self._checkboxes = []
        self.table.setRowCount(0)
        self.confirm_btn.setEnabled(False)
        self.summary_label.setText("")
        self.result_label.setText("")
        self.failures_label.setText("")
        self.review_label.setText("")
        self.progress_label.setText("Scanning destination for same-size candidates…")
        self.scan_btn.setEnabled(False)
        worker = DedupeScanWorker(str(self.root), hash_file=self._hash_file, parent=None)
        worker.progress.connect(self._on_progress)
        worker.finished_ok.connect(self._on_plan)
        worker.failed.connect(self._on_scan_failed)
        self._scan_worker = worker
        worker.start()

    def _on_progress(self, done: int, total: int) -> None:
        self.progress_label.setText(f"Hashing {done:,} of {total:,} same-size files…")

    def _on_scan_failed(self, message: str) -> None:
        self.scan_btn.setEnabled(True)
        self.progress_label.setText(f"Scan failed: {message}")

    def _on_plan(self, plan) -> None:
        self.plan = plan
        self.scan_btn.setEnabled(True)
        self.progress_label.setText(
            f"Scanned {plan.files_scanned:,} files · {plan.candidate_files:,} same-size candidates · "
            f"{plan.hashed_files:,} hashed")
        self.summary_label.setText(
            f"{len(plan.groups)} duplicate group(s) · {plan.remove_count} file(s) removable · "
            f"{format_size(plan.remove_bytes)}")
        self._populate(plan)
        self.confirm_btn.setText(f"Move {plan.remove_count} to Recycle Bin")
        self.confirm_btn.setEnabled(plan.remove_count > 0)
        if plan.review_groups:
            count = len(plan.review_groups)
            files = sum(len(g.files) for g in plan.review_groups)
            self.review_label.setText(
                f"{count} review group(s) ({files} files): identical content with different "
                "names/folders — reported only, never deleted.")
        else:
            self.review_label.setText("No review-only groups.")

    def _populate(self, plan) -> None:
        rows: list[tuple] = []
        for group in plan.groups:
            for entry in group.removals:
                rows.append(("removable", group, entry))
        for group in plan.review_groups:
            rows.append(("review", group, None))
        self.table.setRowCount(sum(1 if kind == "removable" else len(group.files)
                                    for kind, group, _entry in rows))
        row = 0
        self._checkboxes = []
        for kind, group, entry in rows:
            if kind == "removable":
                rel = entry["path"]
                cb = QCheckBox()
                cb.setChecked(True)
                cb.setToolTip("Uncheck to keep this file")
                self._set_checkbox_cell(row, cb)
                self.table.setItem(row, 1, QTableWidgetItem(entry["rule"]))
                self.table.setItem(row, 2, QTableWidgetItem(format_size(entry["size"])))
                self.table.setItem(row, 3, QTableWidgetItem(rel))
                self.table.setItem(row, 4, QTableWidgetItem(f"kept: {entry['keeper']}"))
                self._checkboxes.append((cb, rel, int(entry["size"])))
                row += 1
            else:
                # review group: show keeper + every member, none removable
                cb = QCheckBox()
                cb.setChecked(False)
                cb.setEnabled(False)
                self._set_checkbox_cell(row, cb)
                self.table.setItem(row, 1, QTableWidgetItem("review"))
                self.table.setItem(row, 2, QTableWidgetItem(format_size(group.size)))
                self.table.setItem(row, 3, QTableWidgetItem(f"keeper: {group.keeper}"))
                self.table.setItem(row, 4, QTableWidgetItem(f"{len(group.files)} identical files — not deleted"))
                row += 1
                for rel in group.files:
                    if rel == group.keeper:
                        continue
                    cb2 = QCheckBox()
                    cb2.setChecked(False)
                    cb2.setEnabled(False)
                    self._set_checkbox_cell(row, cb2)
                    self.table.setItem(row, 1, QTableWidgetItem("review"))
                    self.table.setItem(row, 2, QTableWidgetItem(format_size(group.size)))
                    self.table.setItem(row, 3, QTableWidgetItem(rel))
                    self.table.setItem(row, 4, QTableWidgetItem("identical content, different name/folder"))
                    row += 1

    def _set_checkbox_cell(self, row: int, checkbox: QCheckBox) -> None:
        holder = QTableWidgetItem()
        self.table.setItem(row, 0, holder)
        self.table.setCellWidget(row, 0, checkbox)

    # -- delete -------------------------------------------------------------------------
    def selected_rels(self) -> list[str]:
        return [rel for cb, rel, _size in self._checkboxes if cb.isEnabled() and cb.isChecked()]

    def ask_confirm(self, count: int, size: int) -> bool:
        """Confirmation dialog seam (tests override this to avoid a modal exec)."""
        dialog = DedupeConfirmDialog(count, size, self)
        return dialog.exec() == QDialog.Accepted

    def confirm_delete(self) -> None:
        if self.plan is None:
            return
        selected = self.selected_rels()
        if not selected:
            self.result_label.setText("Nothing selected — nothing deleted.")
            return
        by_rel = {entry["path"]: int(entry["size"]) for entry in self.plan.removable_entries()}
        size = sum(by_rel.get(rel, 0) for rel in selected)
        if not self.ask_confirm(len(selected), size):
            return
        self.confirm_btn.setEnabled(False)
        self.scan_btn.setEnabled(False)
        self.result_label.setText(f"Moving {len(selected)} file(s) to the Recycle Bin…")
        worker = DedupeDeleteWorker(self.plan, self.ctx.state_dir, selected, self._recycle,
                                    self.history_sink.add, parent=None)
        worker.finished_ok.connect(self._on_deleted)
        worker.failed.connect(self._on_delete_failed)
        self._delete_worker = worker
        worker.start()

    def _on_delete_failed(self, message: str) -> None:
        self.scan_btn.setEnabled(True)
        self.result_label.setText(f"Delete failed: {message}")

    def _on_deleted(self, result) -> None:
        self.delete_result = result
        self.scan_btn.setEnabled(True)
        removed = len(result.removed)
        failed = len(result.failures)
        text = f"{removed} removed, {failed} failed" + (" (in use)" if failed else "")
        if removed:
            text += f" \u00b7 {format_size(result.removed_bytes)} freed"
        self.result_label.setText(text)
        if result.failures:
            lines = [f"{f['path']}  [{f['error']}]" for f in result.failures[:20]]
            if len(result.failures) > 20:
                lines.append(f"… and {len(result.failures) - 20} more")
            self.failures_label.setText("Failed (not removed):\n" + "\n".join(lines))
        else:
            self.failures_label.setText("")
        # Remaining proposed files can no longer be re-deleted from this plan.
        for cb, rel, _size in self._checkboxes:
            if any(r["removed"] == rel for r in result.removed):
                cb.setChecked(False)
                cb.setEnabled(False)
        remaining = self.selected_rels()
        self.confirm_btn.setText(f"Move {len(remaining)} to Recycle Bin")
        self.confirm_btn.setEnabled(bool(remaining))

    # -- lifecycle ---------------------------------------------------------------------
    def stop(self) -> None:
        still_running = False
        for worker in (self._scan_worker, self._delete_worker):
            if worker is None:
                continue
            if worker.isRunning():
                if isinstance(worker, DedupeScanWorker):
                    worker.cancel()
                if not worker.wait(2000):
                    still_running = True
                    try:
                        worker.setParent(None)
                    except RuntimeError:
                        pass
                    _ORPHANED_WORKERS.add(worker)
        if not still_running:
            self.history_sink.close()
        # else: a delete worker still holds the history connection; leaving it open is safer
        # than closing SQLite under a live thread (connection closes at process exit).

    def closeEvent(self, event) -> None:  # noqa: N802
        self.stop()
        super().closeEvent(event)

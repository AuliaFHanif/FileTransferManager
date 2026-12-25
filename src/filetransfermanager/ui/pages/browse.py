"""Browse page (plan items 6 + Phase 4b F1 housekeeping / F2 thumbnails + preview).

Dual-pane phone/PC file browser with copy actions, lazy thumbnails (48 px column + preview
pane), double-click open, and phone housekeeping (New folder / Rename / Delete) gated by the
provider's capabilities and always recorded in the `history` table.
"""
from __future__ import annotations

import logging
import os
import unicodedata
import uuid
from pathlib import Path
from threading import Event

from PySide6.QtCore import QSize, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QDialog, QFileDialog, QHBoxLayout, QInputDialog, QLabel,
    QLineEdit, QMenu, QMessageBox, QPushButton, QTableView, QVBoxLayout, QWidget,
)

from filetransfermanager.core import history as history_mod
from filetransfermanager.core.errors import FileTransferManagerError
from filetransfermanager.core.models import Class
from filetransfermanager.core.rules import classify as classify_rule, classify_kind, is_n_variant
from filetransfermanager.mtp.base import norm_rel
from ..dialogs import DeleteConfirmDialog
from ..models import SimpleFileTableModel, format_size
from ..preview import PreviewPane
from ..thumbs import ThumbnailProvider, ThumbnailStore, COLUMN_THUMB_PX, ext_of, thumb_key
from ..workers import run_async

logger = logging.getLogger(__name__)

_IMAGE_EXTS = {"jpg", "jpeg", "jfif", "png", "gif", "webp", "heic", "heif", "bmp", "tif", "tiff"}
_VIDEO_EXTS = {"mp4", "mov", "mkv", "avi", "3gp", "m4v", "webm", "wmv"}
_AUDIO_EXTS = {"mp3", "wav", "m4a", "ogg", "flac", "aac"}
_DOC_EXTS = {"pdf", "doc", "docx", "txt", "xls", "xlsx", "ppt", "pptx", "csv", "md", "epub"}
_ARCHIVE_EXTS = {"zip", "rar", "7z", "tar", "gz", "tgz", "bz2", "xz"}


def _classify_ext(ext: str) -> str:
    ext = (ext or "").lower()
    if ext in _IMAGE_EXTS:
        return "image"
    if ext in _VIDEO_EXTS:
        return "video"
    if ext in _AUDIO_EXTS:
        return "audio"
    if ext in _DOC_EXTS:
        return "document"
    if ext in _ARCHIVE_EXTS:
        return "archive"
    return "other"


def open_with_default_app(path) -> bool:
    """Open a local file/folder with the default Windows application."""
    try:
        return bool(QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))))
    except Exception:
        logger.debug("openUrl failed for %s", path, exc_info=True)
        return False


def _invoke(fn, *args, **kwargs):
    """Run a provider call and return a structured outcome tuple (no exception escapes a worker)."""
    try:
        return ("ok", fn(*args, **kwargs))
    except FileTransferManagerError as exc:
        return ("error", exc.code, exc.detail or str(exc))
    except Exception as exc:  # noqa: BLE001 - surfaced to the status line, never a crash
        return ("error", "unknown", f"{type(exc).__name__}: {exc}")


def _fetch_phone_file(provider, rel: str, size, dest: Path) -> dict:
    """Worker: download a full-size phone file into `dest` atomically (for open-with-default)."""
    tmp = dest.with_name(dest.name + f".{uuid.uuid4().hex}.part")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        provider.copy_from_phone(rel, tmp, expected=int(size or 0),
                                 progress=lambda done, total: None, cancel=Event())
        if not tmp.is_file():
            return {"ok": False, "code": "size_mismatch", "detail": "download produced no file"}
        os.replace(tmp, dest)
        return {"ok": True, "path": str(dest)}
    except FileTransferManagerError as exc:
        return {"ok": False, "code": exc.code, "detail": exc.detail or str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "code": "unknown", "detail": f"{type(exc).__name__}: {exc}"}
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _rename_worker(provider, old_rel: str, new_name: str):
    """Worker: shell_rename + diagnose the reason when the provider returns False (L5)."""
    try:
        ok = provider.shell_rename(old_rel, new_name)
    except FileTransferManagerError as exc:
        return ("error", exc.code, exc.detail or str(exc))
    except Exception as exc:  # noqa: BLE001
        return ("error", "unknown", f"{type(exc).__name__}: {exc}")
    if ok:
        return ("ok", True)
    parent = old_rel.rsplit("\\", 1)[0] if "\\" in old_rel else ""
    old_name = old_rel.rsplit("\\", 1)[-1]
    try:
        entries = provider.list_dir(parent)
    except Exception:
        return ("refused", "refused")
    present = {unicodedata.normalize("NFC", str(e.name)).casefold() for e in entries}
    source_present = unicodedata.normalize("NFC", old_name).casefold() in present
    target_present = unicodedata.normalize("NFC", new_name).casefold() in present
    if not source_present:
        reason = "source_missing"
    elif target_present:
        reason = "name_exists"
    else:
        reason = "refused"
    return ("refused", reason)


class ConflictDialog(QMessageBox):
    def __init__(self, path: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("File already exists")
        self.setText(f"'{path}' already exists at the destination.")
        self.keep_both_btn = self.addButton("Keep both", QMessageBox.AcceptRole)
        self.replace_btn = self.addButton("Replace", QMessageBox.DestructiveRole)
        self.skip_btn = self.addButton("Skip", QMessageBox.RejectRole)
        self.setDefaultButton(self.skip_btn)

    def choice(self) -> str:
        clicked = self.clickedButton()
        if clicked is self.keep_both_btn:
            return "keep_both"
        if clicked is self.replace_btn:
            return "replace"
        return "skip"


class BrowsePage(QWidget):
    # (button attribute, provider attribute, verb phrase for the disabled tooltip)
    HOUSEKEEPING = (
        ("new_folder_btn", "ensure_folder", "creating folders"),
        ("rename_btn", "shell_rename", "renaming"),
        ("delete_btn", "delete_on_phone", "deleting"),
    )

    def __init__(self, ctx, parent=None, *, thumbs: ThumbnailProvider | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._phone_rel = ""
        self._phone_cache: dict[str, list[dict]] = {}
        self._pc_root = Path(ctx.config.dest_dir_for(ctx.config.device))
        self._pc_rel = Path(".")
        self._conflict_dialog_open = False
        self._unsupported: set[str] = set()
        self._preview_pane: str | None = None
        self._unconfirmed_deletes: set[str] = set()

        if thumbs is None:
            store = ThumbnailStore(Path(ctx.state_dir) / "thumbs")
            thumbs = ThumbnailProvider(store, phone_provider=ctx.provider)
            self._owns_thumbs = True
        else:
            self._owns_thumbs = False
        self.thumbs = thumbs

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        heading = QLabel("Browse")
        heading.setObjectName("Heading")
        root.addWidget(heading)

        self.banner = QLabel("")
        self.banner.setObjectName("Banner")
        self.banner.setVisible(False)
        root.addWidget(self.banner)

        panes = QHBoxLayout()
        panes.addLayout(self._build_phone_pane(), 1)
        panes.addLayout(self._build_pc_pane(), 1)
        self.preview = PreviewPane(self.thumbs)
        panes.addWidget(self.preview, 0)
        root.addLayout(panes, 1)

        self.status_label = QLabel("")
        root.addWidget(self.status_label)

        self.phone_view.selectionModel().selectionChanged.connect(self._on_phone_selection)
        self.pc_view.selectionModel().selectionChanged.connect(self._on_pc_selection)
        self._refresh_housekeeping_controls()

        self.refresh_phone()
        self.refresh_pc()

    def _configure_file_view(self, view) -> None:
        from PySide6.QtWidgets import QHeaderView

        view.setSelectionBehavior(QAbstractItemView.SelectRows)
        view.setSelectionMode(QAbstractItemView.ExtendedSelection)
        view.setIconSize(QSize(COLUMN_THUMB_PX, COLUMN_THUMB_PX))
        view.verticalHeader().setDefaultSectionSize(56)
        view.verticalHeader().setVisible(False)
        header = view.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.Fixed)
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        header.setSectionResizeMode(2, QHeaderView.Fixed)
        header.setSectionResizeMode(3, QHeaderView.Fixed)
        view.setColumnWidth(0, 58)
        view.setColumnWidth(2, 74)
        view.setColumnWidth(3, 70)
        view.setWordWrap(False)
        view.setTextElideMode(Qt.ElideRight)
        view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

    # -- phone pane ----------------------------------------------------------------------
    def _build_phone_pane(self) -> QVBoxLayout:
        col = QVBoxLayout()
        bar = QHBoxLayout()
        self.phone_up_btn = QPushButton("Up")
        self.phone_breadcrumb = QLabel("Internal storage")
        bar.addWidget(self.phone_up_btn)
        bar.addWidget(self.phone_breadcrumb, 1)
        col.addLayout(bar)

        self.phone_model = SimpleFileTableModel(thumbs=self.thumbs, thumbs_phone=True)
        self.phone_view = QTableView()
        self.phone_view.setModel(self.phone_model)
        self._configure_file_view(self.phone_view)
        self.phone_view.doubleClicked.connect(self._phone_double_clicked)
        self.phone_view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.phone_view.customContextMenuRequested.connect(self._phone_context_menu)
        col.addWidget(self.phone_view)

        actions = QHBoxLayout()
        self.copy_to_pc_btn = QPushButton("Copy \u2192 PC")
        self.new_folder_btn = QPushButton("New folder")
        self.new_folder_btn.setObjectName("Secondary")
        self.rename_btn = QPushButton("Rename\u2026")
        self.rename_btn.setObjectName("Secondary")
        self.delete_btn = QPushButton("Delete\u2026")
        self.delete_btn.setObjectName("Secondary")
        actions.addWidget(self.copy_to_pc_btn)
        actions.addWidget(self.new_folder_btn)
        actions.addWidget(self.rename_btn)
        actions.addWidget(self.delete_btn)
        actions.addStretch(1)
        col.addLayout(actions)

        self.phone_up_btn.clicked.connect(self._phone_go_up)
        self.copy_to_pc_btn.clicked.connect(self.copy_selected_to_pc)
        self.new_folder_btn.clicked.connect(self.new_folder)
        self.rename_btn.clicked.connect(self.rename_selected)
        self.delete_btn.clicked.connect(self.delete_selected)
        return col

    def refresh_phone(self) -> None:
        self.phone_breadcrumb.setText(self._phone_rel or "Internal storage")
        requested_rel = self._phone_rel
        if self._preview_pane == "phone":
            self._preview_pane = None
            self.preview.clear()
        cached = self._phone_cache.get(requested_rel)
        if cached is not None:
            self.phone_model.set_rows(cached)
            self._refresh_housekeeping_controls()
            return
        self.phone_model.set_rows([])
        self._refresh_housekeeping_controls()
        run_async(self.ctx.provider.list_dir, requested_rel,
                  on_done=lambda entries: self._on_phone_listed(requested_rel, entries),
                  on_error=lambda msg: self._on_phone_error(requested_rel, msg))

    def _on_phone_listed(self, requested_rel: str, entries) -> None:
        rows = [{"name": e.name, "is_dir": e.is_dir, "size": e.size,
                 "mtime": getattr(e, "mtime", ""),
                 "kind": _classify_ext(ext_of(e.name)),
                 "rel": e.rel} for e in entries]
        self._phone_cache[requested_rel] = rows
        if requested_rel != self._phone_rel:
            return  # the user navigated elsewhere while this listing was in flight; cache only
        self._retry_failed_thumbnails()
        self.phone_model.set_rows(rows)
        if self._unconfirmed_deletes:
            self._reconcile_unconfirmed_deletes(requested_rel, rows)
        self._refresh_housekeeping_controls()
        self.set_banner(None)

    def _on_phone_error(self, requested_rel: str, message: str) -> None:
        if requested_rel != self._phone_rel:
            return  # stale: don't surface an error for a folder the user already left
        if "device_gone" in message:
            self.set_banner("Phone disconnected.")
        else:
            self.status_label.setText(f"Could not list phone folder: {message}")

    def _phone_go_up(self) -> None:
        if not self._phone_rel:
            return
        self._phone_rel = self._phone_rel.rsplit("\\", 1)[0] if "\\" in self._phone_rel else ""
        self.refresh_phone()

    def _phone_double_clicked(self, index) -> None:
        row = self.phone_model.row_at(index.row())
        if row.get("is_dir"):
            self._phone_rel = norm_rel(row["rel"])
            self.refresh_phone()
        else:
            self._open_phone_row(row)

    # -- open with default app / phone image cache open ---------------------------------
    def _phone_open_cache_dir(self) -> Path:
        return Path(self.ctx.state_dir) / "phone_open"

    def _phone_open_cache_path(self, row: dict) -> Path:
        key = thumb_key(row.get("rel", ""), row.get("size", 0), row.get("mtime", ""))
        ext = ext_of(row.get("rel", ""))
        suffix = f".{ext}" if ext else ""
        return self._phone_open_cache_dir() / f"{key}{suffix}"

    def _phone_backup_path(self, rel: str) -> Path:
        """Mirrored backup location for a phone rel: dest_dir_for(device) / <phone rel> (F2/M3)."""
        root = Path(self.ctx.config.dest_dir_for(self.ctx.config.device))
        parts = [p for p in unicodedata.normalize("NFC", norm_rel(rel)).split("\\") if p]
        return root.joinpath(*parts) if parts else root

    def _fetch_and_open_phone_row(self, row: dict, dest: Path) -> None:
        self.status_label.setText(f"Opening '{row['name']}' from phone\u2026")
        run_async(_fetch_phone_file, self.ctx.provider, row["rel"], row.get("size", 0), dest,
                  on_done=lambda res, row=row: self._on_phone_open_fetched(row, res),
                  on_error=lambda msg, row=row: self.status_label.setText(
                      f"Could not open '{row['name']}': {msg}"))

    def _open_phone_row(self, row: dict) -> None:
        dest = self._phone_open_cache_path(row)
        if row.get("kind") != "image":
            # Documents (and any other phone file): open the mirrored PC backup when present,
            # else copy the phone file to the open cache and open the downloaded copy (M3).
            backup = self._phone_backup_path(row.get("rel", ""))
            if backup.is_file():
                self.open_with_default_app(backup)
                return
        if dest.is_file() and dest.stat().st_size > 0:
            self.open_with_default_app(dest)
            return
        self._fetch_and_open_phone_row(row, dest)

    def _on_phone_open_fetched(self, row: dict, result: dict) -> None:
        if result.get("ok"):
            self.open_with_default_app(Path(result["path"]))
        else:
            self.status_label.setText(
                f"Could not open '{row['name']}': {result.get('code')}: {result.get('detail', '')}")

    def open_with_default_app(self, path) -> bool:
        return open_with_default_app(path)

    def _phone_selected_rows(self) -> list[dict]:
        rows = {i.row() for i in self.phone_view.selectionModel().selectedRows()}
        return [self.phone_model.row_at(r) for r in rows]

    def _phone_context_menu(self, pos) -> None:
        menu = QMenu(self)
        rows = self._phone_selected_rows()
        has_sel = bool(rows)
        act = menu.addAction("Copy \u2192 PC", self.copy_selected_to_pc)
        act.setEnabled(has_sel)
        menu.addSeparator()
        act = menu.addAction("New folder", self.new_folder)
        act.setEnabled(self.new_folder_btn.isEnabled())
        act = menu.addAction("Rename\u2026", self.rename_selected)
        act.setEnabled(self.rename_btn.isEnabled())
        act = menu.addAction("Delete\u2026", self.delete_selected)
        act.setEnabled(self.delete_btn.isEnabled())
        menu.addSeparator()
        act = menu.addAction("Copy path", self._copy_phone_path)
        act.setEnabled(has_sel)
        menu.exec(self.phone_view.viewport().mapToGlobal(pos))

    def _copy_phone_path(self) -> None:
        rows = self._phone_selected_rows()
        if rows:
            QApplication.clipboard().setText("\\".join(filter(None, [self._phone_rel, rows[0]["name"]])))

    def copy_selected_to_pc(self) -> None:
        rows = [r for r in self._phone_selected_rows() if not r.get("is_dir")]
        if not rows:
            return
        dest_dir = self._pc_root / self._pc_rel
        dest_dir.mkdir(parents=True, exist_ok=True)
        count = 0
        for row in rows:
            self.ctx.transfer.enqueue_phone_to_pc(row["rel"], str(dest_dir / row["name"]),
                                                   size=row.get("size"))
            count += 1
        self.status_label.setText(f"Queued {count} file(s)")

    # -- selection / preview -------------------------------------------------------------
    def _on_phone_selection(self, *_args) -> None:
        self._refresh_housekeeping_controls()
        rows = self._phone_selected_rows()
        if len(rows) == 1 and not rows[0].get("is_dir") and rows[0].get("kind") == "image":
            row = rows[0]
            self._preview_pane = "phone"
            self.preview.show_item(rel=row.get("rel", ""), is_phone=True, size=row.get("size"),
                                   mtime=row.get("mtime", ""), name=row["name"], kind="image")
        elif rows or self._preview_pane == "phone":
            # A non-image selection in this pane clears any preview (even one owned by the
            # other pane, L5); an empty selection only clears its own preview.
            self._preview_pane = None
            self.preview.clear()

    def _on_pc_selection(self, *_args) -> None:
        rows = self._pc_selected_rows()
        if len(rows) == 1 and not rows[0].get("is_dir") and rows[0].get("kind") == "image":
            row = rows[0]
            self._preview_pane = "pc"
            self.preview.show_item(rel=row.get("path", ""), is_phone=False, size=row.get("size"),
                                   mtime=row.get("mtime", ""), name=row["name"], kind="image")
        elif rows or self._preview_pane == "pc":
            self._preview_pane = None
            self.preview.clear()

    # -- provider capabilities / housekeeping controls -----------------------------------
    def _capability_ok(self, provider_attr: str) -> bool:
        if provider_attr in self._unsupported:
            return False
        return callable(getattr(self.ctx.provider, provider_attr, None))

    def _refresh_housekeeping_controls(self) -> None:
        selected = self._phone_selected_rows()
        for btn_attr, provider_attr, verb in self.HOUSEKEEPING:
            btn = getattr(self, btn_attr, None)
            if btn is None:
                continue
            if not self._capability_ok(provider_attr):
                btn.setEnabled(False)
                btn.setToolTip(f"This phone's file provider does not support {verb}.")
                continue
            btn.setToolTip("")
            if btn_attr == "rename_btn":
                btn.setEnabled(len(selected) == 1)
            elif btn_attr == "delete_btn":
                btn.setEnabled(len(selected) >= 1)
            else:
                btn.setEnabled(True)

    def _mark_unsupported(self, provider_attr: str) -> None:
        self._unsupported.add(provider_attr)
        self._refresh_housekeeping_controls()

    def _validate_new_name(self, name: str, exclude_rel: str | None = None) -> str | None:
        if not name:
            return "Enter a name"
        if name in (".", "..") or any(ch in name for ch in '\\/:*?"<>|'):
            return "Invalid name: a name cannot contain \\ / : * ? \" < > |"
        target_fold = unicodedata.normalize("NFC", name).casefold()
        for r in range(self.phone_model.rowCount()):
            row = self.phone_model.row_at(r)
            if exclude_rel is not None and row.get("rel") == exclude_rel:
                continue
            if unicodedata.normalize("NFC", row.get("name", "")).casefold() == target_fold:
                return "A file with that name already exists"
        return None

    def _record_history(self, kind: str, summary: str, detail: dict) -> None:
        try:
            record = getattr(self.ctx, "record_history", None)
            if callable(record):
                record(kind, summary, detail)
            else:
                history_mod.add(self.ctx.jobstore_conn, kind, summary, detail)
        except Exception:
            logger.exception("could not write history row (%s)", kind)

    # -- New folder ----------------------------------------------------------------------
    def new_folder(self) -> None:
        if not self._capability_ok("ensure_folder"):
            return
        name, ok = QInputDialog.getText(self, "New folder", "Folder name:", text="New folder")
        if not ok:
            return
        name = str(name).strip()
        error = self._validate_new_name(name)
        if error:
            self.status_label.setText(error)
            return
        parent_rel = self._phone_rel
        target_rel = norm_rel((parent_rel + "\\" if parent_rel else "") + name)
        self.status_label.setText(f"Creating folder '{name}'\u2026")
        run_async(_invoke, self.ctx.provider.ensure_folder, target_rel,
                  on_done=lambda result: self._on_new_folder_done(parent_rel, target_rel, name, result),
                  on_error=lambda msg: self._on_new_folder_done(
                      parent_rel, target_rel, name, ("error", "unknown", msg)))

    def _on_new_folder_done(self, parent_rel: str, target_rel: str, name: str, result) -> None:
        where = parent_rel or "Internal storage"
        detail = {"action": "new_folder", "from": None, "to": target_rel, "path": target_rel,
                  "name": name, "parent": parent_rel, "size": None, "count": 1}
        if result[0] == "ok":
            created = bool(result[1])
            if created:
                self._inventory_add_folder(target_rel)
                detail["outcome"] = "ok"
                self._record_history("housekeeping.new_folder",
                                     f"Created folder '{name}' in {where}", detail)
                self.status_label.setText(f"Created folder '{name}'")
                self.invalidate_phone_cache()
                self.refresh_phone()
            else:
                detail["outcome"] = "exists"
                self._record_history("housekeeping.new_folder",
                                     f"Folder '{name}' already exists in {where}", detail)
                self.status_label.setText("A folder with that name already exists")
            return
        code, message = result[1], result[2]
        detail["outcome"] = "failed"
        detail["error"] = {"code": code, "detail": message}
        self._record_history("housekeeping.new_folder",
                             f"Could not create folder '{name}' in {where} ({code})", detail)
        if code == "unsupported":
            self._mark_unsupported("ensure_folder")
            self.status_label.setText("This phone does not allow creating folders.")
        else:
            self.status_label.setText(f"New folder failed: {code}: {message}")

    # -- Rename --------------------------------------------------------------------------
    def rename_selected(self) -> None:
        if not self._capability_ok("shell_rename"):
            return
        rows = self._phone_selected_rows()
        if len(rows) != 1:
            self.status_label.setText("Select one item to rename")
            return
        row = rows[0]
        old_name = row["name"]
        old_rel = row["rel"]
        new_name, ok = QInputDialog.getText(self, "Rename", "New name:", text=old_name)
        if not ok:
            return
        new_name = str(new_name).strip()
        if new_name == old_name:
            self.status_label.setText("Name unchanged")
            return
        error = self._validate_new_name(new_name, exclude_rel=old_rel)
        if error:
            self.status_label.setText(error)
            return
        self.status_label.setText(f"Renaming '{old_name}'\u2026")
        run_async(_rename_worker, self.ctx.provider, old_rel, new_name,
                  on_done=lambda result: self._on_rename_done(row, old_rel, old_name, new_name, result),
                  on_error=lambda msg: self._on_rename_done(
                      row, old_rel, old_name, new_name, ("error", "unknown", msg)))

    def _on_rename_done(self, row: dict, old_rel: str, old_name: str, new_name: str, result) -> None:
        parent_rel = old_rel.rsplit("\\", 1)[0] if "\\" in old_rel else ""
        where = parent_rel or "Internal storage"
        new_rel = norm_rel((parent_rel + "\\" if parent_rel else "") + new_name)
        detail = {"action": "rename", "from": old_rel, "to": new_rel,
                  "from_name": old_name, "to_name": new_name, "path": old_rel,
                  "size": row.get("size"), "count": 1}
        if result[0] == "ok":
            if bool(result[1]):
                self._inventory_rename(old_rel, new_rel)
                try:
                    self.thumbs.invalidate(old_rel, row.get("size", 0), row.get("mtime", ""))
                    self.thumbs.invalidate_prefix(old_rel)
                except Exception:
                    logger.debug("thumbnail invalidation failed after rename", exc_info=True)
                detail["outcome"] = "ok"
                self._record_history("housekeeping.rename",
                                     f"Renamed '{old_name}' \u2192 '{new_name}' in {where}", detail)
                self.status_label.setText(f"Renamed to '{new_name}'")
                self.invalidate_phone_cache()
                self.refresh_phone()
            else:
                detail["outcome"] = "refused"
                self._record_history("housekeeping.rename",
                                     f"Rename refused for '{old_name}' \u2192 '{new_name}' in {where}",
                                     detail)
                self.status_label.setText("Rename failed \u2014 a file with that name already exists")
            return
        if result[0] == "refused":
            reason = result[1] if len(result) > 1 else "refused"
            if reason == "name_exists":
                message = "Rename failed \u2014 a file with that name already exists"
                summary = f"Rename refused (name exists): '{old_name}' \u2192 '{new_name}' in {where}"
            elif reason == "source_missing":
                message = "Rename failed \u2014 the item no longer exists on the phone"
                summary = f"Rename refused (item missing): '{old_name}' in {where}"
            else:
                message = "Rename failed \u2014 the phone refused the rename"
                summary = f"Rename refused (no reason given): '{old_name}' \u2192 '{new_name}' in {where}"
            detail["outcome"] = "refused"
            detail["reason"] = reason
            self._record_history("housekeeping.rename", summary, detail)
            self.status_label.setText(message)
            return
        code, message = result[1], result[2]
        detail["outcome"] = "failed"
        detail["error"] = {"code": code, "detail": message}
        self._record_history("housekeeping.rename",
                             f"Could not rename '{old_name}' to '{new_name}' ({code})", detail)
        if code == "unsupported":
            self._mark_unsupported("shell_rename")
            self.status_label.setText("This phone does not allow renaming.")
        else:
            self.status_label.setText(f"Rename failed: {code}: {message}")

    # -- Delete --------------------------------------------------------------------------
    def _confirm_delete(self, rows: list[dict]) -> bool:
        dialog = DeleteConfirmDialog([r["name"] for r in rows], self)
        return dialog.exec() == QDialog.Accepted

    def delete_selected(self) -> None:
        if not self._capability_ok("delete_on_phone"):
            return
        rows = self._phone_selected_rows()
        if not rows:
            return
        if not self._confirm_delete(rows):
            return
        rows = [dict(r) for r in rows]
        self.status_label.setText(f"Deleting {len(rows)} item(s) from the phone\u2026")
        run_async(self._delete_worker, rows, on_done=self._on_delete_done,
                  on_error=lambda msg: self._on_delete_done(
                      {"requested": rows, "deleted": [],
                       "failure": {"rel": rows[0].get("rel", ""), "name": rows[0].get("name", ""),
                                   "code": "unknown", "detail": msg}}))

    def _delete_worker(self, rows: list[dict]) -> dict:
        provider = self.ctx.provider
        deleted: list[dict] = []
        failure = None
        for row in rows:
            result = _invoke(provider.delete_on_phone, row["rel"])
            if result[0] == "ok":
                deleted.append(row)
            else:
                failure = {"rel": row["rel"], "name": row["name"],
                           "code": result[1], "detail": result[2]}
                break
        return {"requested": rows, "deleted": deleted, "failure": failure}

    def _on_delete_done(self, result: dict) -> None:
        rows = result.get("requested", [])
        deleted = result.get("deleted", [])
        failure = result.get("failure")
        for row in deleted:
            self._inventory_delete(row["rel"])
            try:
                self.thumbs.invalidate(row["rel"], row.get("size", 0), row.get("mtime", ""))
                self.thumbs.invalidate_prefix(row["rel"])
            except Exception:
                logger.debug("thumbnail invalidation failed after delete", exc_info=True)
        items = [{"rel": r.get("rel", ""), "name": r.get("name", ""), "size": r.get("size", 0)}
                 for r in rows]
        outcome = "ok" if failure is None else ("partial" if deleted else "failed")
        code = failure.get("code", "unknown") if failure is not None else None
        detail = {"action": "delete", "from": None, "to": None,
                  "path": rows[0]["rel"] if len(rows) == 1 else (self._phone_rel or ""),
                  "items": items, "count": len(rows), "deleted": len(deleted),
                  "outcome": outcome}
        if failure is not None:
            detail["error"] = failure
            verb = "did not confirm" if code == "delete_pending" else "refused"
            summary = (f"Deleted {len(deleted)} of {len(rows)} item(s); {verb}: {failure['name']} "
                       f"({code})")
        elif len(rows) == 1:
            summary = f"Deleted '{rows[0]['name']}' from the phone"
        else:
            summary = f"Deleted {len(deleted)} items from the phone"
        self._record_history("housekeeping.delete", summary, detail)

        if deleted:
            self.invalidate_phone_cache()
            self.refresh_phone()

        if failure is None:
            self.status_label.setText(f"Deleted {len(deleted)} item(s) from the phone")
            return
        if code == "unsupported":
            self._mark_unsupported("delete_on_phone")
        if code == "delete_pending":
            # A 45 s delete timeout cannot prove the verb did not run: refresh the listing and
            # reconcile the affected rows against what the phone actually shows (L5).
            failed_rel = failure.get("rel")
            if failed_rel:
                self._unconfirmed_deletes.add(failed_rel)
            if not deleted:
                self.invalidate_phone_cache()
                self.refresh_phone()
        if not deleted:
            if code == "delete_pending":
                self.status_label.setText(
                    "Phone did not confirm the delete \u2014 unlock the phone and check; "
                    "the item may still be there.")
            elif code == "unsupported":
                self.status_label.setText(
                    "Phone refused the delete \u2014 nothing was deleted. "
                    "This phone does not allow deleting.")
            else:
                self.status_label.setText(
                    f"Phone refused the delete \u2014 nothing was deleted ({code}: {failure.get('detail', '')})")
        else:
            remaining = len(rows) - len(deleted)
            if code == "delete_pending":
                self.status_label.setText(
                    f"Deleted {len(deleted)} item(s); phone did not confirm the rest \u2014 "
                    f"{remaining} item(s) unconfirmed (delete_pending).")
            else:
                self.status_label.setText(
                    f"Deleted {len(deleted)} item(s); phone refused the rest \u2014 "
                    f"{remaining} item(s) not deleted ({code}).")

    def _reconcile_unconfirmed_deletes(self, folder_rel: str, rows: list[dict]) -> None:
        """After a delete_pending timeout, drop rows whose file is confirmed gone on re-list."""
        names = {unicodedata.normalize("NFC", r["name"]).casefold() for r in rows}
        for rel in list(self._unconfirmed_deletes):
            parent = rel.rsplit("\\", 1)[0] if "\\" in rel else ""
            if parent != folder_rel:
                continue
            leaf = unicodedata.normalize("NFC", rel.rsplit("\\", 1)[-1]).casefold()
            self._unconfirmed_deletes.discard(rel)
            if leaf not in names:
                self._inventory_delete(rel)
                try:
                    self.thumbs.invalidate_prefix(rel)
                except Exception:
                    pass

    # -- inventory maintenance (phone_node rows) ----------------------------------------
    @staticmethod
    def _descendant_pattern(rel: str) -> str:
        escaped = rel.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return escaped + "\\\\%"

    def _inventory_add_folder(self, rel: str) -> None:
        conn = self.ctx.inventory_conn
        parent = rel.rsplit("\\", 1)[0] if "\\" in rel else ""
        name = rel.rsplit("\\", 1)[-1]
        try:
            cls = classify_rule(rel, name, 0, True, name.startswith(".")).value
            row = conn.execute("SELECT MAX(scan_id) AS sid FROM phone_node").fetchone()
            sid = row["sid"] if row is not None else None
            with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO phone_node(rel,parent,name,is_dir,size,mtime,ext,kind,cls,scan_id)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (rel, parent, name, 1, 0, "", "", "other", cls, sid))
        except Exception:
            logger.exception("inventory update failed after new folder %s", rel)

    def _inventory_delete(self, rel: str) -> None:
        conn = self.ctx.inventory_conn
        pattern = self._descendant_pattern(rel)
        try:
            with conn:
                conn.execute("DELETE FROM phone_node WHERE rel=? OR rel LIKE ? ESCAPE '\\'",
                             (rel, pattern))
        except Exception:
            logger.exception("inventory update failed after delete %s", rel)

    def _inventory_rename(self, old_rel: str, new_rel: str) -> None:
        conn = self.ctx.inventory_conn
        pattern = self._descendant_pattern(old_rel)
        try:
            rows = conn.execute(
                "SELECT * FROM phone_node WHERE rel=? OR rel LIKE ? ESCAPE '\\'",
                (old_rel, pattern)).fetchall()
            updated = []
            old_rels = set()
            for raw in rows:
                data = dict(raw)
                old_rels.add(data["rel"])
                suffix = data["rel"][len(old_rel):]
                new_child = new_rel + suffix
                data["rel"] = new_child
                data["parent"] = new_child.rsplit("\\", 1)[0] if "\\" in new_child else ""
                data["name"] = new_child.rsplit("\\", 1)[-1]
                updated.append(data)
            if not updated:
                return
            self._refresh_inventory_metadata(conn, updated, old_rels)
            with conn:
                conn.execute("DELETE FROM phone_node WHERE rel=? OR rel LIKE ? ESCAPE '\\'",
                             (old_rel, pattern))
                for data in updated:
                    conn.execute(
                        "INSERT OR REPLACE INTO phone_node(rel,parent,name,is_dir,size,mtime,ext,kind,cls,scan_id)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (data["rel"], data["parent"], data["name"], data["is_dir"], data["size"],
                         data["mtime"], data["ext"], data["kind"], data["cls"], data["scan_id"]))
        except Exception:
            logger.exception("inventory update failed after rename %s -> %s", old_rel, new_rel)

    @staticmethod
    def _refresh_inventory_metadata(conn, updated: list[dict], old_rels: set[str]) -> None:
        """Recompute ext/kind/cls for renamed rows with the scanner's classification (M4)."""
        parents = {d["parent"] for d in updated if not d["is_dir"]}
        siblings_by_parent: dict[str, list[tuple[str, int]]] = {}
        for parent in parents:
            existing = conn.execute(
                "SELECT rel, name, size FROM phone_node WHERE parent=? AND is_dir=0",
                (parent,)).fetchall()
            siblings = [(unicodedata.normalize("NFC", r["name"]), int(r["size"] or 0))
                        for r in existing if r["rel"] not in old_rels]
            siblings.extend(
                (unicodedata.normalize("NFC", d["name"]), int(d["size"] or 0))
                for d in updated if not d["is_dir"] and d["parent"] == parent)
            siblings_by_parent[parent] = siblings
        for data in updated:
            name = data["name"]
            is_dir = bool(data["is_dir"])
            rel = data["rel"]
            size = int(data["size"] or 0)
            hidden = name.startswith(".")
            if is_dir:
                ext = ""
                kind = "other"
            else:
                ext = (name.rsplit(".", 1)[-1].lower()
                       if "." in name and not name.startswith(".") else "")
                kind = "other" if not ext else classify_kind(ext)
            cls = classify_rule(rel, name, size, is_dir, hidden)
            if not is_dir and cls == Class.KEEP and size >= 0:
                if is_n_variant(name, siblings_by_parent.get(data["parent"], []), size):
                    cls = Class.DUP_N
            data["ext"] = ext
            data["kind"] = kind
            data["cls"] = cls.value

    # -- PC pane --------------------------------------------------------------------------
    def _build_pc_pane(self) -> QVBoxLayout:
        col = QVBoxLayout()
        bar = QHBoxLayout()
        self.pc_up_btn = QPushButton("Up")
        self.pc_choose_btn = QPushButton("Choose folder\u2026")
        self.pc_breadcrumb = QLineEdit(str(self._pc_root))
        self.pc_breadcrumb.setReadOnly(True)
        bar.addWidget(self.pc_up_btn)
        bar.addWidget(self.pc_breadcrumb, 1)
        bar.addWidget(self.pc_choose_btn)
        col.addLayout(bar)

        self.pc_model = SimpleFileTableModel(thumbs=self.thumbs, thumbs_phone=False)
        self.pc_view = QTableView()
        self.pc_view.setModel(self.pc_model)
        self._configure_file_view(self.pc_view)
        self.pc_view.doubleClicked.connect(self._pc_double_clicked)
        self.pc_view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.pc_view.customContextMenuRequested.connect(self._pc_context_menu)
        col.addWidget(self.pc_view)

        actions = QHBoxLayout()
        self.copy_to_phone_btn = QPushButton("Copy \u2192 Phone")
        self.reveal_btn = QPushButton("Reveal in Explorer")
        self.reveal_btn.setObjectName("Secondary")
        actions.addWidget(self.copy_to_phone_btn)
        actions.addWidget(self.reveal_btn)
        actions.addStretch(1)
        col.addLayout(actions)

        self.pc_up_btn.clicked.connect(self._pc_go_up)
        self.pc_choose_btn.clicked.connect(self._pc_choose_folder)
        self.copy_to_phone_btn.clicked.connect(self.copy_selected_to_phone)
        self.reveal_btn.clicked.connect(self.reveal_in_explorer)
        return col

    def _pc_current_dir(self) -> Path:
        return self._pc_root / self._pc_rel

    def refresh_pc(self) -> None:
        current = self._pc_current_dir()
        self.pc_breadcrumb.setText(str(current))
        if self._preview_pane == "pc":
            self._preview_pane = None
            self.preview.clear()
        run_async(self._list_pc_dir, current,
                  on_done=lambda rows: self._on_pc_listed(current, rows),
                  on_error=lambda msg: self._on_pc_error(current, msg))

    @staticmethod
    def _list_pc_dir(current: Path) -> list[dict]:
        """Runs off the GUI thread: iterdir/stat/sort can be slow on large/slow folders."""
        rows: list[dict] = []
        if current.is_dir():
            for p in sorted(current.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
                ext = p.suffix.lstrip(".").lower()
                try:
                    st = p.stat()
                except OSError:
                    continue
                rows.append({
                    "name": p.name, "is_dir": p.is_dir(),
                    "size": st.st_size if p.is_file() else 0,
                    "mtime": str(st.st_mtime),
                    "kind": "folder" if p.is_dir() else _classify_ext(ext),
                    "path": str(p),
                })
        return rows

    def _on_pc_listed(self, requested_dir: Path, rows: list[dict]) -> None:
        if requested_dir != self._pc_current_dir():
            return  # stale: the user navigated to a different PC folder meanwhile
        self._retry_failed_thumbnails()
        self.pc_model.set_rows(rows)

    def _retry_failed_thumbnails(self) -> None:
        """A fresh listing retries previously failed thumbnails (transient decode/COM errors)."""
        clear = getattr(self.thumbs, "clear_failed", None)
        if callable(clear):
            clear()

    def _on_pc_error(self, requested_dir: Path, message: str) -> None:
        if requested_dir != self._pc_current_dir():
            return
        self.status_label.setText(f"Could not list PC folder: {message}")
        self.pc_model.set_rows([])

    def _pc_go_up(self) -> None:
        if self._pc_rel != Path("."):
            self._pc_rel = self._pc_rel.parent
            self.refresh_pc()

    def _pc_choose_folder(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Choose folder", str(self._pc_root))
        if chosen:
            self._pc_root = Path(chosen)
            self._pc_rel = Path(".")
            self.refresh_pc()

    def _pc_double_clicked(self, index) -> None:
        row = self.pc_model.row_at(index.row())
        if row.get("is_dir"):
            self._pc_rel = self._pc_rel / row["name"]
            self.refresh_pc()
        else:
            self.open_with_default_app(Path(row["path"]))

    def _pc_selected_rows(self) -> list[dict]:
        rows = {i.row() for i in self.pc_view.selectionModel().selectedRows()}
        return [self.pc_model.row_at(r) for r in rows]

    def _pc_context_menu(self, pos) -> None:
        if not self.pc_view.selectionModel().hasSelection():
            return
        menu = QMenu(self)
        menu.addAction("Copy \u2192 Phone", self.copy_selected_to_phone)
        menu.addAction("Open", self._pc_open_selected)
        menu.addAction("Copy path", self._copy_pc_path)
        menu.addAction("Reveal in Explorer", self.reveal_in_explorer)
        menu.exec(self.pc_view.viewport().mapToGlobal(pos))

    def _pc_open_selected(self) -> None:
        rows = [r for r in self._pc_selected_rows() if not r.get("is_dir")]
        if rows:
            self.open_with_default_app(Path(rows[0]["path"]))

    def _copy_pc_path(self) -> None:
        rows = self._pc_selected_rows()
        if rows:
            QApplication.clipboard().setText(rows[0]["path"])

    def copy_selected_to_phone(self) -> None:
        rows = [r for r in self._pc_selected_rows() if not r.get("is_dir")]
        if not rows:
            return
        count = 0
        for row in rows:
            self.ctx.transfer.enqueue_pc_to_phone(row["path"], self._phone_rel)
            count += 1
        self.status_label.setText(f"Queued {count} file(s)")

    def reveal_in_explorer(self) -> None:
        import subprocess
        rows = self._pc_selected_rows()
        target = Path(rows[0]["path"]) if rows else self._pc_current_dir()
        try:
            subprocess.Popen(["explorer", "/select,", str(target)])
        except OSError:
            pass

    # -- banners / lifecycle -------------------------------------------------------------
    def set_banner(self, text: str | None) -> None:
        if text:
            self.banner.setText(text)
            self.banner.setVisible(True)
        else:
            self.banner.setVisible(False)

    def invalidate_phone_cache(self) -> None:
        self._phone_cache.clear()

    def shutdown_thumbs(self, timeout_ms: int = 2000) -> None:
        if getattr(self, "_owns_thumbs", False):
            try:
                self.thumbs.shutdown(timeout_ms)
            except Exception:
                pass

    # -- conflict / waiting-device handling (driven by MainWindow polling snapshot()) -----
    def maybe_show_conflict(self, snapshot: dict) -> None:
        pending = snapshot.get("pending_conflict")
        if not pending or self._conflict_dialog_open:
            return
        self._conflict_dialog_open = True
        try:
            dialog = ConflictDialog(pending.get("path", ""), self)
            apply_all_box = dialog.setCheckBox
            from PySide6.QtWidgets import QCheckBox
            checkbox = QCheckBox("Apply to all")
            dialog.setCheckBox(checkbox)
            dialog.exec()
            self.ctx.transfer.decide_conflict(dialog.choice(), checkbox.isChecked())
        finally:
            self._conflict_dialog_open = False

"""Models backing the UI tables (plan Phase 4a item 3/6)."""
from __future__ import annotations

import sqlite3
import unicodedata
from pathlib import Path
from typing import Any

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt

KIND_CHIPS = ("all", "photos", "videos", "audio", "docs", "archives", "other")
_KIND_MAP = {
    "photos": ("image",), "videos": ("video",), "audio": ("audio",),
    "docs": ("document", "doc", "text"), "archives": ("archive",),
}


def format_size(n: int | None) -> str:
    if n is None:
        return ""
    n = int(n)
    if n < 0:
        return ""
    units = ["B", "KB", "MB", "GB", "TB"]
    value = float(n)
    for unit in units:
        if value < 1024.0 or unit == units[-1]:
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TB"


class InventoryTableModel(QAbstractTableModel):
    """QAbstractTableModel over phone_node with lazy pagination, kind/class filter chips,
    and server-side (SQL) sorting so large folders stay smooth."""

    COLUMNS = ("Name", "Size", "Kind", "Class")
    PAGE = 200

    def __init__(self, conn: sqlite3.Connection, rel: str = "", parent=None) -> None:
        super().__init__(parent)
        self.conn = conn
        self._rel = rel
        self._kind_chip = "all"
        self._cls_filter: str | None = None
        self._sort_col = 0
        self._sort_order = Qt.AscendingOrder
        self._rows: list[sqlite3.Row] = []
        self._total = 0
        self.refresh()

    # -- filter / sort / navigation API -------------------------------------------------
    def set_rel(self, rel: str) -> None:
        self._rel = unicodedata.normalize("NFC", rel.replace("/", "\\").strip("\\"))
        self.refresh()

    def rel(self) -> str:
        return self._rel

    def set_kind_filter(self, chip: str) -> None:
        if chip not in KIND_CHIPS:
            raise ValueError(chip)
        self._kind_chip = chip
        self.refresh()

    def set_class_filter(self, cls: str | None) -> None:
        self._cls_filter = cls
        self.refresh()

    def sort(self, column: int, order: Qt.SortOrder = Qt.AscendingOrder) -> None:  # noqa: D401
        self._sort_col = column
        self._sort_order = order
        self.refresh()

    # -- SQL plumbing --------------------------------------------------------------------
    def _where(self) -> tuple[str, list]:
        clauses = ["parent=?"]
        params: list[Any] = [self._rel]
        if self._kind_chip != "all":
            if self._kind_chip == "other":
                known = sum(_KIND_MAP.values(), ())
                placeholders = ",".join("?" for _ in known)
                clauses.append(f"(is_dir=1 OR kind NOT IN ({placeholders}))")
                # folders always shown regardless of kind filter
                params.extend(known)
            else:
                kinds = _KIND_MAP[self._kind_chip]
                placeholders = ",".join("?" for _ in kinds)
                clauses.append(f"(is_dir=1 OR kind IN ({placeholders}))")
                params.extend(kinds)
        if self._cls_filter:
            clauses.append("cls=?")
            params.append(self._cls_filter)
        return " AND ".join(clauses), params

    def _order_sql(self) -> str:
        col_sql = {0: "name COLLATE NOCASE", 1: "size", 2: "kind", 3: "cls"}[self._sort_col]
        direction = "ASC" if self._sort_order == Qt.AscendingOrder else "DESC"
        return f"is_dir DESC, {col_sql} {direction}"

    def refresh(self) -> None:
        self.beginResetModel()
        where, params = self._where()
        self._total = self.conn.execute(
            f"SELECT COUNT(*) n FROM phone_node WHERE {where}", params
        ).fetchone()["n"]
        self._rows = self.conn.execute(
            f"SELECT * FROM phone_node WHERE {where} ORDER BY {self._order_sql()} LIMIT ?",
            (*params, self.PAGE),
        ).fetchall()
        self.endResetModel()

    def total_count(self) -> int:
        return self._total

    # -- Qt model plumbing ----------------------------------------------------------------
    def rowCount(self, parent=QModelIndex()) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        return len(self._rows)

    def columnCount(self, parent=QModelIndex()) -> int:  # noqa: N802
        return len(self.COLUMNS)

    def canFetchMore(self, parent=QModelIndex()) -> bool:  # noqa: N802
        return len(self._rows) < self._total

    def fetchMore(self, parent=QModelIndex()) -> None:  # noqa: N802
        where, params = self._where()
        offset = len(self._rows)
        more = self.conn.execute(
            f"SELECT * FROM phone_node WHERE {where} ORDER BY {self._order_sql()} LIMIT ? OFFSET ?",
            (*params, self.PAGE, offset),
        ).fetchall()
        if not more:
            return
        self.beginInsertRows(QModelIndex(), offset, offset + len(more) - 1)
        self._rows.extend(more)
        self.endInsertRows()

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return self.COLUMNS[section]
        return None

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        col = index.column()
        if role == Qt.DisplayRole:
            if col == 0:
                return ("📁 " if row["is_dir"] else "") + row["name"]
            if col == 1:
                return "" if row["is_dir"] else format_size(row["size"])
            if col == 2:
                return "folder" if row["is_dir"] else (row["kind"] or "")
            if col == 3:
                return row["cls"] or ""
        if role == Qt.UserRole:
            return row
        return None

    def row_at(self, r: int) -> sqlite3.Row:
        return self._rows[r]

    def selected_paths(self, rows: list[int]) -> list[str]:
        """Translate selected view rows into phone rel paths (action intent)."""
        out = []
        for r in rows:
            if 0 <= r < len(self._rows):
                out.append(self._rows[r]["rel"])
        return out

    def counts_by_kind(self) -> dict[str, int]:
        """Counts for the current rel+class filter across every kind chip (for chip badges)."""
        base_where, base_params = [], []
        if self._cls_filter:
            base_where.append("cls=?")
            base_params.append(self._cls_filter)
        base_where.append("parent=?")
        base_params.append(self._rel)
        base_sql = " AND ".join(base_where)
        counts = {"all": self.conn.execute(
            f"SELECT COUNT(*) n FROM phone_node WHERE {base_sql}", base_params
        ).fetchone()["n"]}
        for chip, kinds in _KIND_MAP.items():
            placeholders = ",".join("?" for _ in kinds)
            counts[chip] = self.conn.execute(
                f"SELECT COUNT(*) n FROM phone_node WHERE {base_sql} AND is_dir=0 AND kind IN ({placeholders})",
                (*base_params, *kinds),
            ).fetchone()["n"]
        known = sum(_KIND_MAP.values(), ())
        placeholders = ",".join("?" for _ in known)
        counts["other"] = self.conn.execute(
            f"SELECT COUNT(*) n FROM phone_node WHERE {base_sql} AND is_dir=0 AND kind NOT IN ({placeholders})",
            (*base_params, *known),
        ).fetchone()["n"]
        return counts


class SimpleFileTableModel(QAbstractTableModel):
    """Lightweight table for the Browse page's live phone/PC panes (Entry/local-path rows).

    With `thumbs=<ThumbnailProvider>` the model gains a leading 48 px thumbnail column
    ("Thumb", "Name", "Size", "Kind"). Thumbnails are requested lazily from `data()` for the
    DecorationRole of visible rows only; image rows show a placeholder kind icon while loading
    and emit dataChanged when the provider delivers the decoded pixmap (plan Phase 4b F2).
    """

    COLUMNS = ("Name", "Size", "Kind")
    COLUMNS_WITH_THUMBS = ("Thumb", "Name", "Size", "Kind")

    def __init__(self, parent=None, *, thumbs=None, thumbs_phone: bool = False) -> None:
        super().__init__(parent)
        self._rows: list[dict] = []
        self._thumbs = thumbs
        self._thumbs_phone = bool(thumbs_phone)
        self._row_keys: list[str | None] = []
        self._callbacks: dict[str, object] = {}

    @property
    def has_thumbs(self) -> bool:
        return self._thumbs is not None

    def columns(self) -> tuple[str, ...]:
        return self.COLUMNS_WITH_THUMBS if self._thumbs is not None else self.COLUMNS

    def set_rows(self, rows: list[dict]) -> None:
        self.beginResetModel()
        self._rows = rows
        self._row_keys = [self._row_key(row) for row in rows] if self._thumbs is not None else []
        if self._thumbs is not None and len(self._callbacks) > 0:
            live = {k for k in self._row_keys if k}
            for key in list(self._callbacks):
                if key not in live:
                    self._callbacks.pop(key, None)
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent=QModelIndex()) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        return len(self.columns())

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return self.columns()[section]
        return None

    # -- thumbnails ---------------------------------------------------------------------
    def _row_identity(self, row: dict):
        rel = row.get("rel") or row.get("path") or row.get("name") or ""
        return rel, row.get("size", 0), row.get("mtime", "")

    def _row_key(self, row: dict) -> str | None:
        if row.get("is_dir") or row.get("kind") != "image":
            return None
        rel, size, mtime = self._row_identity(row)
        return self._thumbs.key_for(rel, size, mtime)

    def _callback_for(self, key: str):
        callback = self._callbacks.get(key)
        if callback is None:
            def callback(pixmap, key=key):  # noqa: ARG001 - provider callback signature
                self._on_thumb_ready(key)
            self._callbacks[key] = callback
        return callback

    def _decoration(self, row: dict):
        from .thumbs import kind_pixmap

        kind = "folder" if row.get("is_dir") else (row.get("kind") or "other")
        if self._thumbs is None or row.get("is_dir") or kind != "image":
            return kind_pixmap(kind)
        rel, size, mtime = self._row_identity(row)
        key = self._thumbs.key_for(rel, size, mtime)
        pixmap = self._thumbs.request(rel, self._thumbs_phone, size, mtime,
                                      self._callback_for(key))
        if pixmap is not None:
            return pixmap
        return kind_pixmap("image")  # placeholder while loading / after decode failure

    def _on_thumb_ready(self, key: str) -> None:
        try:
            rows = [i for i, k in enumerate(self._row_keys) if k == key]
            for r in rows:
                idx = self.index(r, 0)
                self.dataChanged.emit(idx, idx, [Qt.DecorationRole])
        except RuntimeError:
            pass  # model already destroyed

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        col = index.column()
        if self._thumbs is not None:
            if role == Qt.DecorationRole and col == 0:
                return self._decoration(row)
            if role == Qt.DisplayRole:
                if col == 1:
                    return ("📁 " if row.get("is_dir") else "") + row["name"]
                if col == 2:
                    return "" if row.get("is_dir") else format_size(row.get("size", 0))
                if col == 3:
                    return "folder" if row.get("is_dir") else row.get("kind", "")
            if role == Qt.UserRole:
                return row
            return None
        if role == Qt.DisplayRole:
            if col == 0:
                return ("📁 " if row.get("is_dir") else "") + row["name"]
            if col == 1:
                return "" if row.get("is_dir") else format_size(row.get("size", 0))
            if col == 2:
                return "folder" if row.get("is_dir") else row.get("kind", "")
        if role == Qt.UserRole:
            return row
        return None

    def row_at(self, r: int) -> dict:
        return self._rows[r]

    def row_key_at(self, r: int) -> str | None:
        if 0 <= r < len(self._row_keys):
            return self._row_keys[r]
        return None

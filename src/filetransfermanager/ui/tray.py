"""Phase 4b F3: system tray icon, close-to-tray and toast notifications (plan §3 F3, E29).

Injected `tray_factory` makes the tray testable offscreen: it returns either a QSystemTrayIcon
(or any object with setIcon/setContextMenu/show/showMessage/supportsMessages/messageClicked) or
None when no tray is available (production: `default_tray_factory` checks
`QSystemTrayIcon.isSystemTrayAvailable()`). When no tray is active (or `supportsMessages()` is
False — E29) notifications are silently skipped: no error, the in-app status bar still reflects
state.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QAction, QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

logger = logging.getLogger(__name__)

UI_STATE_NAME = "ui_state.json"


def tray_icon() -> QIcon:
    pixmap = QPixmap(32, 32)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    try:
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#2f6fed"))
        painter.drawRoundedRect(2, 2, 28, 28, 8, 8)
        painter.setPen(QColor("#ffffff"))
        font = painter.font()
        font.setPixelSize(13)
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(pixmap.rect(), Qt.AlignCenter, "FT")
    finally:
        painter.end()
    return QIcon(pixmap)


def default_tray_factory():
    """Production factory: a real QSystemTrayIcon when the desktop exposes a tray, else None."""
    try:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return None
        return QSystemTrayIcon(tray_icon())
    except Exception:
        logger.debug("system tray unavailable", exc_info=True)
        return None


def _load_ui_state(state_dir) -> dict:
    path = Path(state_dir) / UI_STATE_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_ui_state(state_dir, data: dict) -> None:
    try:
        directory = Path(state_dir)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / UI_STATE_NAME
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        logger.debug("could not persist ui state", exc_info=True)


class TrayController(QObject):
    """Owns the tray icon + menu, menu wiring, toasts and the first-close-to-tray hint flag."""

    open_requested = Signal()
    sync_requested = Signal()
    quit_requested = Signal()

    TOAST_MS = 6000

    def __init__(self, ctx, window, *, tray_factory=None) -> None:
        super().__init__(window)
        self.ctx = ctx
        self.window = window
        self._last_toast_page: int | None = None
        self.toast_history: list[tuple[str, str]] = []

        menu = QMenu()
        self.menu = menu
        self.open_action = QAction("Open FileTransferManager", menu)
        self.sync_action = QAction("Sync now", menu)
        self.sync_action.setToolTip("Scan the phone and copy new files to the backup")
        self.status_action = QAction("\u25cb Phone not connected", menu)
        self.status_action.setEnabled(False)
        self.quit_action = QAction("Quit", menu)
        menu.addAction(self.open_action)
        menu.addAction(self.sync_action)
        menu.addAction(self.status_action)
        menu.addSeparator()
        menu.addAction(self.quit_action)

        self.open_action.triggered.connect(self.open_requested.emit)
        self.sync_action.triggered.connect(self.sync_requested.emit)
        self.quit_action.triggered.connect(self.quit_requested.emit)

        factory = tray_factory if tray_factory is not None else default_tray_factory
        tray = None
        try:
            tray = factory()
        except Exception:
            logger.debug("tray factory raised", exc_info=True)
            tray = None
        if tray is not None:
            try:
                tray.setIcon(tray_icon())
                tray.setToolTip("FileTransferManager")
                tray.setContextMenu(menu)
                if hasattr(tray, "messageClicked"):
                    tray.messageClicked.connect(self._on_message_clicked)
                if hasattr(tray, "activated"):
                    tray.activated.connect(self._on_activated)
                tray.show()
            except Exception:
                logger.debug("tray initialisation failed", exc_info=True)
                tray = None
        self._tray = tray

    # -- properties -------------------------------------------------------------------
    @property
    def active(self) -> bool:
        return self._tray is not None

    @property
    def tray(self):
        return self._tray

    def supports_messages(self) -> bool:
        if self._tray is None:
            return False
        check = getattr(self._tray, "supportsMessages", None)
        if callable(check):
            try:
                return bool(check())
            except Exception:
                return False
        return True

    # -- status / notifications -------------------------------------------------------
    def set_status(self, text: str) -> None:
        self.status_action.setText(text)

    def set_sync_enabled(self, enabled: bool, tip: str | None = None) -> None:
        """Enable/disable the tray 'Sync now' action (disabled while a sync is running)."""
        self.sync_action.setEnabled(bool(enabled))
        if tip is not None:
            self.sync_action.setToolTip(tip)
        elif enabled:
            self.sync_action.setToolTip("Scan the phone and copy new files to the backup")
        else:
            self.sync_action.setToolTip("A sync is already running")

    def toast(self, title: str, message: str, *, page: int | None = None, icon=None,
              ms: int | None = None) -> bool:
        """Show a tray toast when a tray is available, notifications are on and the OS supports
        messages. Returns True when showMessage was called."""
        if self._tray is None:
            return False
        if not bool(getattr(self.ctx.config, "notifications", True)):
            return False
        if not self.supports_messages():
            return False
        if page is not None:
            self._last_toast_page = int(page)
        elif self._last_toast_page is None:
            self._last_toast_page = 0
        icon_value = QSystemTrayIcon.Information if icon is None else icon
        try:
            self._tray.showMessage(title, message, icon_value, int(self.TOAST_MS if ms is None else ms))
        except Exception:
            logger.debug("tray showMessage failed", exc_info=True)
            return False
        self.toast_history.append((title, message))
        return True

    def notify_hidden_once(self) -> None:
        """First time the window is hidden to the tray: toast once and persist the flag."""
        state_dir = getattr(self.ctx, "state_dir", None)
        if state_dir is None:
            return
        state = _load_ui_state(state_dir)
        if state.get("tray_hint_shown"):
            return
        state["tray_hint_shown"] = True
        _save_ui_state(state_dir, state)
        self.toast("FileTransferManager", "FileTransferManager is still running in the tray", page=None)

    # -- tray events ------------------------------------------------------------------
    def _on_message_clicked(self) -> None:
        page = self._last_toast_page
        self.open_requested.emit()
        self.window.show_from_tray(page if page is not None else 0)

    def _on_activated(self, reason) -> None:
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.open_requested.emit()
            self.window.show_from_tray(None)

    def shutdown(self) -> None:
        if self._tray is not None:
            try:
                self._tray.hide()
            except Exception:
                pass

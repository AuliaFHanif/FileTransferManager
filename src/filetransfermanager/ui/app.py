"""QApplication bootstrap: high-DPI, theme, MainWindow construction (plan item 1)."""
from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtWidgets import QApplication

from .context import AppContext, build_context
from .main_window import MainWindow

THEME_PATH = Path(__file__).with_name("theme.qss")
APP_NAME = "FileTransferManager"


def load_theme() -> str:
    try:
        return THEME_PATH.read_text(encoding="utf-8")
    except OSError:
        return ""


def create_app() -> QApplication:
    existing = QApplication.instance()
    app = existing if isinstance(existing, QApplication) else QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setOrganizationName(APP_NAME)
    app.setApplicationDisplayName(APP_NAME)
    app.setStyleSheet(load_theme())
    return app


def run_app(ctx: AppContext | None = None) -> int:
    app = create_app()
    owns_ctx = ctx is None
    ctx = ctx or build_context()
    window = MainWindow(ctx)
    app.aboutToQuit.connect(window.tray.shutdown)
    window.show()
    try:
        return app.exec()
    finally:
        if owns_ctx:
            ctx.shutdown()

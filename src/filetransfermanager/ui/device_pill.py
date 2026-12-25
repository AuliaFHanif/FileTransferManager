"""Device pill: background polling of provider.devices()/storage_bytes() (plan item 4)."""
from __future__ import annotations

from typing import Callable, Optional

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QLabel

from .models import format_size


class DevicePollWorker(QThread):
    """Polls a zero-arg callable every `interval_ms` on its own thread; never touches the GUI
    thread directly — only emits `polled` which Qt auto-queues across threads.

    Sleeps in small chunks so `stop()` takes effect promptly instead of waiting out a full
    `interval_ms` (previously up to 3s), so callers can join with a short bounded wait before
    closing the provider — no provider call should still be in flight after shutdown.
    """

    polled = Signal(bool, str, object, object)  # connected, name, free, total
    _SLEEP_STEP_MS = 100

    def __init__(self, poll_fn: Callable[[], tuple[bool, str, Optional[int], Optional[int]]],
                 interval_ms: int = 3000, parent=None) -> None:
        super().__init__(parent)
        self.poll_fn = poll_fn
        self.interval_ms = interval_ms
        self._stop = False

    def stop(self) -> None:
        self._stop = True
        self.requestInterruption()

    def _stopping(self) -> bool:
        return self._stop or self.isInterruptionRequested()

    def run(self) -> None:
        try:
            while not self._stopping():
                try:
                    connected, name, free, total = self.poll_fn()
                except Exception:
                    connected, name, free, total = False, "", None, None
                if self._stopping():
                    break
                self.polled.emit(connected, name, free, total)
                slept = 0
                while slept < self.interval_ms and not self._stopping():
                    self.msleep(min(self._SLEEP_STEP_MS, self.interval_ms - slept))
                    slept += self._SLEEP_STEP_MS
        finally:
            # A dedicated poll provider (see default_poll_fn) is owned by this thread and must
            # be closed only after the last poll call has returned (never under a live call).
            close = getattr(self.poll_fn, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass


class _ProviderPoll:
    """Poll callable around a provider, optionally created lazily on the polling thread.

    When `owns_provider` is true, `provider` is a zero-arg factory; the instance is created on
    the first poll (i.e. inside DevicePollWorker's thread, never the GUI thread) and `close()`
    closes it when the poll worker exits.
    """

    def __init__(self, provider, *, owns_provider: bool) -> None:
        self._provider = provider
        self._owns_provider = owns_provider
        self._instance = None

    def __call__(self) -> tuple[bool, str, Optional[int], Optional[int]]:
        provider = self._instance
        if provider is None:
            provider = self._provider() if self._owns_provider else self._provider
            self._instance = provider
        names = provider.devices()
        name = names[0] if names else ""
        connected = bool(names)
        free = total = None
        if connected:
            storage = provider.storage_bytes()
            if storage:
                free, total = storage
        return connected, name, free, total

    def close(self) -> None:
        if self._owns_provider:
            provider, self._instance = self._instance, None
            if provider is not None and hasattr(provider, "close"):
                provider.close()


def default_poll_fn(provider) -> Callable[[], tuple[bool, str, Optional[int], Optional[int]]]:
    """Build a poll callable around a provider (dedicated to the poll worker).

    Pass a zero-arg factory to create (and, on worker exit, close) a dedicated provider instance
    inside the poll worker thread; passing an existing provider instance does not take ownership
    and the returned callable's `close()` is a no-op.
    """

    if hasattr(provider, "devices"):
        return _ProviderPoll(provider, owns_provider=False)
    if callable(provider):
        return _ProviderPoll(provider, owns_provider=True)
    raise TypeError("default_poll_fn expects a provider instance or a zero-arg factory")


class DevicePill(QLabel):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.set_state(False, "", None, None)

    def set_state(self, connected: bool, name: str, free: int | None, total: int | None) -> None:
        if connected and name:
            text = f"\u25cf {name}"
            if free is not None and total is not None:
                text += f" \u00b7 {format_size(free)} free of {format_size(total)}"
            self.setText(text)
            self.setObjectName("DevicePillOk")
        else:
            self.setText("\u25cf Phone not connected")
            self.setObjectName("DevicePillOff")
        self.style().unpolish(self)
        self.style().polish(self)

"""Generic background-thread helpers so no provider/store call touches the GUI thread."""
from __future__ import annotations

from typing import Any, Callable

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

# QThreadPool.start() takes C++-side ownership of a QRunnable (autoDelete=True) but does NOT
# keep a Python reference alive; without one, Python's GC can collect the CallWorker (and its
# _CallSignals QObject) between submission and execution, silently dropping the task. Keep every
# in-flight worker referenced here until it reports finished/error.
_inflight: set["CallWorker"] = set()


class _CallSignals(QObject):
    finished = Signal(object)
    error = Signal(str)


class CallWorker(QRunnable):
    """Runs fn(*args, **kwargs) on a QThreadPool thread; emits finished/error on the GUI thread
    once connected with Qt.QueuedConnection (the default for cross-thread signal/slot)."""

    def __init__(self, fn: Callable[..., Any], *args, **kwargs) -> None:
        super().__init__()
        self.fn = fn
        self.args = args
        self.kwargs = kwargs
        self.signals = _CallSignals()

    def run(self) -> None:
        try:
            result = self.fn(*self.args, **self.kwargs)
        except Exception as exc:  # noqa: BLE001 - surface any provider/store error to the GUI
            self.signals.error.emit(f"{type(exc).__name__}: {exc}")
        else:
            self.signals.finished.emit(result)


def run_async(fn: Callable[..., Any], *args,
              on_done: Callable[[Any], None] | None = None,
              on_error: Callable[[str], None] | None = None,
              pool: QThreadPool | None = None, **kwargs) -> CallWorker:
    """Fire-and-forget helper: submit fn to the global (or given) thread pool."""
    worker = CallWorker(fn, *args, **kwargs)
    _inflight.add(worker)

    def _release(_=None) -> None:
        _inflight.discard(worker)

    worker.signals.finished.connect(_release)
    worker.signals.error.connect(_release)
    if on_done is not None:
        worker.signals.finished.connect(on_done)
    if on_error is not None:
        worker.signals.error.connect(on_error)
    (pool or QThreadPool.globalInstance()).start(worker)
    return worker

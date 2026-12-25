"""Offline Shell COM worker timeout/replacement tests."""
from threading import Event, Lock, Thread
from queue import Queue
import time

from filetransfermanager.core.errors import FileTransferManagerError
from filetransfermanager.mtp.shell_com import ShellComProvider


def _provider_object():
    provider = object.__new__(ShellComProvider)
    provider._closed = False
    provider._poisoned = False
    provider._lock = Lock()
    provider._requests = Queue()
    provider._worker = None
    return provider


def test_hung_call_isolated_and_next_call_succeeds_on_replacement_worker():
    provider = _provider_object()
    old_queue = provider._requests
    old_future = None

    def old_worker():
        request = old_queue.get()
        future = request[0]
        time.sleep(0.05)
        future.put((True, "late-old-result"))

    provider._worker = Thread(target=old_worker, daemon=True)
    provider._worker.start()

    def start_replacement():
        provider._requests = Queue()
        new_queue = provider._requests
        def fast_worker():
            request = new_queue.get()
            future, method, args, kwargs = request
            future.put((True, "fast-ok" if method == "fast" else "unexpected"))
        provider._worker = Thread(target=fast_worker, daemon=True)
        provider._worker.start()

    provider._start_worker = start_replacement
    try:
        provider._submit("hung", timeout=0.01)
        assert False
    except FileTransferManagerError as exc:
        assert exc.code == "timeout"

    assert provider._poisoned
    assert provider._submit("fast", timeout=1) == "fast-ok"
    time.sleep(0.08)


def test_os_error_win206_and_filename_text_map_path_too_long():
    exc = OSError(206, "The filename or extension is too long")
    exc.winerror = 206
    result = ShellComProvider._map_os_error(exc)
    assert result.code == "path_too_long"

    text_exc = OSError("[WinError 206] The filename or extension is too long")
    assert ShellComProvider._map_os_error(text_exc).code == "path_too_long"


def test_copy_to_phone_src_stat_maps_path_too_long(monkeypatch, tmp_path):
    from pathlib import Path
    from filetransfermanager.mtp.base import CopyPolicy

    provider = object.__new__(ShellComProvider)
    provider.policy = CopyPolicy()
    src = tmp_path / "too-long-name.txt"

    def raise_long_path(self):
        exc = OSError("[WinError 206] The filename or extension is too long")
        exc.winerror = 206
        raise exc

    monkeypatch.setattr(Path, "stat", raise_long_path)
    try:
        provider.copy_to_phone(src, "Download", lambda a,b: None, Event())
        assert False
    except FileTransferManagerError as exc:
        assert exc.code == "path_too_long"


def test_shell_close_rejects_calls():
    provider = _provider_object()
    provider._closed = True
    try:
        provider._submit("anything", timeout=1)
        assert False
    except FileTransferManagerError as exc:
        assert exc.code == "io_error"

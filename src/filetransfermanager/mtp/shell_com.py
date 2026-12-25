"""Windows Shell COM MTP provider on one dedicated STA worker thread."""
from __future__ import annotations

from pathlib import Path
from queue import Queue
from threading import Event, Thread
from typing import Callable, Any
import os
import queue
import threading
import time
import uuid
import logging
import unicodedata

from filetransfermanager.core.errors import FileTransferManagerError
from .base import Entry, CopyPolicy, CopyTiming, copy_with_retries, hard_cap_seconds, norm_rel

logger = logging.getLogger(__name__)


def name_key(value: str) -> str:
    return unicodedata.normalize("NFC", str(value)).casefold()


class ShellComProvider:
    """Shell.Application MTP provider; COM is touched only in one STA worker."""

    def __init__(self, device_name: str = "A34 milik Farhan", policy: CopyPolicy | None = None,
                 *, write_no_growth_s: float = 90.0,
                 clock: Callable[[], float] | None = None,
                 sleep: Callable[[float], None] | None = None,
                 wpd_backend: Any | None = None) -> None:
        self.device_name = device_name
        self.policy = policy or CopyPolicy()
        self.write_no_growth_s = float(write_no_growth_s)
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        self._wpd_backend = wpd_backend
        self.last_phone_to_phone_timing: dict[str, Any] = {}
        self._closed = False
        self._poisoned = False
        self._scan_cache: dict[str, Any] = {}
        self._lock = threading.Lock()
        self._requests: Queue = Queue()
        self._worker = None
        self._start_worker()

    def _start_worker(self) -> None:
        with self._lock:
            self._requests = Queue()
            requests = self._requests
            worker = Thread(target=self._run, args=(requests,), name="FileTransferManager-COM-STA", daemon=True)
            self._worker = worker
            worker.start()

    def _run(self, requests: Queue) -> None:
        import pythoncom
        pythoncom.CoInitialize()
        import win32com.client
        try:
            shell = win32com.client.gencache.EnsureDispatch("Shell.Application")
            while True:
                request = requests.get()
                if request is None:
                    return
                ident, method, args, kwargs = request
                try:
                    result = getattr(self, "_com_" + method)(shell, *args, **kwargs)
                    ident.put((True, result))
                except BaseException as exc:
                    ident.put((False, exc))
                finally:
                    requests.task_done()
        finally:
            try:
                pythoncom.CoUninitialize()
            except Exception:
                pass

    def _submit(self, method: str, *args: Any, timeout: float = 180.0, **kwargs: Any) -> Any:
        if self._closed:
            raise FileTransferManagerError("io_error", "provider is closed")
        future: Queue = Queue(maxsize=1)
        with self._lock:
            requests = self._requests
            requests.put((future, method, args, kwargs))
        try:
            ok, value = future.get(timeout=timeout)
        except queue.Empty:
            self._poisoned = True
            self._start_worker()
            raise FileTransferManagerError("timeout", f"COM operation timed out: {method}", True)
        if not ok:
            if isinstance(value, FileTransferManagerError):
                raise value
            raise FileTransferManagerError("unknown", repr(value), True)
        return value

    @staticmethod
    def _map_os_error(exc: OSError) -> FileTransferManagerError:
        import errno
        winerror = getattr(exc, "winerror", None)
        errno_value = getattr(exc, "errno", None)
        if winerror in (112, 39) or errno_value == errno.ENOSPC:
            return FileTransferManagerError("disk_full", str(exc), True)
        if winerror == 206:
            return FileTransferManagerError("path_too_long", str(exc), False)
        if winerror in (5, 32) or errno_value in (errno.EACCES, errno.EPERM):
            return FileTransferManagerError("permission_denied", str(exc), True)
        text = str(exc).lower()
        if ("filename or extension is too long" in text or "file name too long" in text
                or "name too long" in text or "path too long" in text
                or ("path" in text and "too long" in text) or "260" in text):
            return FileTransferManagerError("path_too_long", str(exc), False)
        return FileTransferManagerError("io_error", str(exc), True)

    @staticmethod
    def _dynamic(item: Any) -> Any:
        try:
            import win32com.client
            return win32com.client.Dispatch(item._oleobj_)
        except Exception:
            return item

    @staticmethod
    def _safe_size(item: Any) -> int:
        dynamic = ShellComProvider._dynamic(item)
        try:
            raw = dynamic.ExtendedProperty("System.Size")
            if raw is None:
                return -1
            return int(raw)
        except Exception:
            return -1

    @staticmethod
    def _safe_mtime(item: Any) -> str:
        dynamic = ShellComProvider._dynamic(item)
        try:
            raw = dynamic.ExtendedProperty("System.DateModified")
            return str(raw or "")
        except Exception:
            return ""

    def _com_resolve_device(self, shell: Any) -> Any:
        try:
            ns = shell.NameSpace(17)
            items = ns.Items()
            for i in range(items.Count):
                item = items.Item(i)
                if str(getattr(item, "Name", "")) == self.device_name:
                    return item
        except Exception as exc:
            raise FileTransferManagerError("device_gone", repr(exc), True)
        raise FileTransferManagerError("device_gone", f"device not found: {self.device_name}", True)

    def _com_resolve_storage(self, shell: Any) -> tuple[Any, Any]:
        device = self._com_resolve_device(shell)
        try:
            root = shell.NameSpace(device)
        except Exception as exc:
            raise FileTransferManagerError("device_locked", repr(exc), True)
        try:
            for item in root.Items():
                if str(getattr(item, "Name", "")) == "Internal storage":
                    return device, shell.NameSpace(item)
        except Exception as exc:
            raise FileTransferManagerError("device_locked", repr(exc), True)
        raise FileTransferManagerError("not_found", "Internal storage", True)

    def _com_resolve_folder(self, shell: Any, rel: str) -> Any:
        rel = norm_rel(rel)
        if rel in self._scan_cache:
            return self._scan_cache[rel]
        _, storage = self._com_resolve_storage(shell)
        current = storage
        self._scan_cache[""] = storage
        if not rel:
            return current
        prefix_parts: list[str] = []
        for part in rel.split("\\"):
            prefix_parts.append(part)
            prefix = "\\".join(prefix_parts)
            if prefix in self._scan_cache:
                current = self._scan_cache[prefix]
                continue
            found = None
            try:
                for item in current.Items():
                    if unicodedata.normalize("NFC", str(getattr(item, "Name", ""))).casefold() == unicodedata.normalize("NFC", part).casefold():
                        found = item
                        break
            except Exception as exc:
                raise FileTransferManagerError("device_locked", repr(exc), True)
            if found is None:
                raise FileTransferManagerError("not_found", rel)
            try:
                current = shell.NameSpace(found)
                self._scan_cache[prefix] = current
            except Exception as exc:
                raise FileTransferManagerError("not_found", rel)
        self._scan_cache[rel] = current
        return current

    def _com_devices(self, shell: Any) -> list[str]:
        try:
            ns = shell.NameSpace(17)
            items = ns.Items()
            return [str(getattr(items.Item(i), "Name", "")) for i in range(items.Count)]
        except Exception as exc:
            raise FileTransferManagerError("device_gone", repr(exc), True)

    def _com_list_dir(self, shell: Any, rel: str) -> list[Entry]:
        folder = self._com_resolve_folder(shell, rel)
        try:
            items = folder.Items()
        except Exception as exc:
            raise FileTransferManagerError("device_locked", repr(exc), True)
        rows: list[Entry] = []
        base = norm_rel(rel)
        for item in items:
            name = unicodedata.normalize("NFC", str(getattr(item, "Name", "")))
            is_dir = bool(getattr(item, "IsFolder", False))
            size = 0 if is_dir else self._safe_size(item)
            child_rel = norm_rel((base + "\\" if base else "") + name)
            rows.append(Entry(name=name, is_dir=is_dir, size=size,
                              mtime=self._safe_mtime(item),
                              is_hidden=name.startswith("."), rel=child_rel))
        return rows

    def _com_storage_bytes(self, shell: Any) -> tuple[int, int] | None:
        try:
            device, storage = self._com_resolve_storage(shell)
            for source in (device, storage):
                dynamic = self._dynamic(source)
                try:
                    free = int(dynamic.ExtendedProperty("System.FreeSpace") or 0)
                    total = int(dynamic.ExtendedProperty("System.Capacity") or 0)
                    if total > 0:
                        return (max(0, total - free), total)
                except Exception:
                    continue
        except FileTransferManagerError:
            raise
        return None

    def begin_scan(self) -> None:
        self._submit("begin_scan", timeout=30)

    def _com_begin_scan(self, shell: Any) -> None:
        self._scan_cache.clear()

    def end_scan(self) -> None:
        self._submit("end_scan", timeout=30)

    def _com_end_scan(self, shell: Any) -> None:
        self._scan_cache.clear()

    def devices(self) -> list[str]:
        return self._submit("devices", timeout=30)

    def list_dir(self, rel: str) -> list[Entry]:
        return self._submit("list_dir", norm_rel(rel), timeout=60)

    def storage_bytes(self) -> tuple[int, int] | None:
        return self._submit("storage_bytes", timeout=30)

    def copy_from_phone(self, rel: str, dest: Path, *, expected: int,
                        progress: Callable[[int, int], None], cancel: Event) -> None:
        rel = norm_rel(rel)

        def attempt() -> None:
            staged_dir = dest.parent / ".filetransfermanager-tmp" / uuid.uuid4().hex
            staged: Path | None = None
            try:
                try:
                    staged_dir.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    raise self._map_os_error(exc)
                staged = staged_dir / dest.name
                if staged.exists():
                    staged.unlink()
                result = self._submit("copy_one_from_phone", rel, str(staged), expected, cancel, progress,
                                      timeout=hard_cap_seconds(expected, self.policy) + 60)
                if cancel.is_set():
                    raise FileTransferManagerError("cancelled")
                if result != expected:
                    raise FileTransferManagerError("size_mismatch", f"got {result}, expected {expected}", True)
                try:
                    os.replace(staged, dest)
                except OSError as exc:
                    raise self._map_os_error(exc)
            except FileTransferManagerError:
                raise
            except (PermissionError, OSError) as exc:
                raise self._map_os_error(exc)
            finally:
                if staged is not None and staged.exists():
                    try:
                        staged.unlink()
                    except OSError:
                        pass
                try:
                    staged_dir.rmdir()
                except OSError:
                    pass
                # Remove the `.filetransfermanager-tmp` container this call created when it is now empty
                # (TransferService already stages around this call, so leaving it behind nested
                # an empty .filetransfermanager-tmp inside its uuid staging dir and blocked its cleanup).
                try:
                    staged_dir.parent.rmdir()
                except OSError:
                    pass

        copy_with_retries(attempt, expected, cancel, progress, self.policy)

    def _com_copy_one_from_phone(self, shell: Any, rel: str, staged: str, expected: int,
                                 cancel: Event, progress: Callable[[int, int], None]) -> int:
        folder_rel = rel.rsplit("\\", 1)[0] if "\\" in rel else ""
        name = rel.rsplit("\\", 1)[-1]
        folder = self._com_resolve_folder(shell, folder_rel)
        source = None
        try:
            for i in range(folder.Items().Count):
                item = folder.Items().Item(i)
                if unicodedata.normalize("NFC", str(getattr(item, "Name", ""))).casefold() == unicodedata.normalize("NFC", name).casefold():
                    source = item
                    break
        except Exception as exc:
            raise FileTransferManagerError("device_gone", repr(exc), True)
        if source is None:
            raise FileTransferManagerError("source_gone", rel, True)
        staged_path = Path(staged)
        staged_dir = staged_path.parent
        try:
            staged_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise self._map_os_error(exc)
        try:
            shell.NameSpace(str(staged_dir)).CopyHere(source, 0x14)
        except Exception as exc:
            text = repr(exc).lower()
            if any(token in text for token in ("not enough disk", "disk full", "enospc", "insufficient space")):
                raise FileTransferManagerError("disk_full", repr(exc), True)
            if "device" in text or "not found" in text:
                raise FileTransferManagerError("device_gone", repr(exc), True)
            raise FileTransferManagerError("stalled", repr(exc), True)

        # CopyHere exports to staged_dir using its original phone name, not uuid.
        # Wait on a unique alias by watching staged_dir; shell destination file is
        # renamed by the implementation to <dest.name> after verification.
        staged_expected = staged_dir / name
        deadline = time.monotonic() + hard_cap_seconds(expected, self.policy)
        timing = CopyTiming(expected, cancel, self.policy)
        last_size = -1
        while time.monotonic() < deadline:
            if cancel.is_set():
                raise FileTransferManagerError("cancelled")
            try:
                if staged_expected.exists():
                    current = staged_expected.stat().st_size
                    progress(current, expected)
                    progress_value = current
                    if current != last_size:
                        last_size = current
                    timing.check(current, expected)
                    if current == expected:
                        staged_expected.replace(staged_path)
                        return expected
            except FileTransferManagerError:
                raise
            except OSError as exc:
                raise FileTransferManagerError("io_error", repr(exc), True)
            time.sleep(0.25)
        raise FileTransferManagerError("timeout", "copy hard cap exceeded", True)

    def copy_to_phone(self, src: Path, phone_dir_rel: str,
                      progress: Callable[[int, int], None], cancel: Event,
                      target_name: str | None = None) -> None:
        target_name = target_name or src.name
        rel = norm_rel(phone_dir_rel)
        try:
            size = src.stat().st_size
        except OSError as exc:
            raise self._map_os_error(exc)

        from .wpd_upload import upload_file

        # Preflight is authoritative: fail closed on every relisting error.
        try:
            baseline = self.list_dir(rel)
        except FileTransferManagerError:
            raise
        baseline_names = {name_key(e.name) for e in baseline}
        baseline_matches = [e for e in baseline if name_key(e.name) == name_key(target_name)]
        if baseline_matches:
            raise FileTransferManagerError("target_exists", target_name, False)

        def cleanup_partial() -> None:
            target_key = name_key(target_name)
            # Baseline is authoritative.  Never clean a name that existed before upload.
            if target_key in baseline_names:
                return
            try:
                entries = self.list_dir(rel)
            except FileTransferManagerError as exc:
                raise FileTransferManagerError("needs_cleanup", f"{target_name}: relist failed ({exc.detail})", True)
            now = [e for e in entries if name_key(e.name) == target_key]
            if not now:
                return
            try:
                self.delete_on_phone(norm_rel((rel + "\\" if rel else "") + target_name))
            except FileTransferManagerError:
                raise FileTransferManagerError("needs_cleanup", target_name, True)
            try:
                remaining = [e for e in self.list_dir(rel) if name_key(e.name) == target_key]
            except FileTransferManagerError:
                remaining = now
            if remaining:
                raise FileTransferManagerError("needs_cleanup", target_name, True)

        def verify_post_commit(deadline_s: float = 30.0) -> bool:
            deadline = self._clock() + deadline_s
            while self._clock() < deadline:
                if cancel.is_set():
                    return False
                try:
                    entries = self.list_dir(rel)
                except FileTransferManagerError:
                    entries = []
                found = [e for e in entries if name_key(e.name) == name_key(target_name) and int(e.size) == size]
                if found:
                    progress(size, size)
                    return True
                self._sleep(0.25)
            return False

        def attempt() -> None:
            started = self._clock()
            timing = {"wpd_upload_s": None, "first_relist_s": None,
                      "verified_s": None, "relist_count": 0,
                      "last_observed_size": -1, "outcome": None}
            self.last_phone_to_phone_timing = timing
            try:
                result = upload_file(self.device_name, rel, str(src), target_name,
                                     on_progress=progress,
                                     cancel_check=lambda: cancel.is_set(),
                                     timeout_s=max(180.0, hard_cap_seconds(size, self.policy)),
                                     backend=self._wpd_backend)
                timing["wpd_upload_s"] = round(getattr(result, "elapsed_s", self._clock()-started), 3)
                if not getattr(result, "new_object_id", ""):
                    raise FileTransferManagerError("size_mismatch", "WPD result has no committed object identity", False)
            except FileTransferManagerError as exc:
                stage = getattr(exc, "stage", "pre_commit")
                if stage == "post_commit":
                    timing["outcome"] = "post_commit_outcome_unverified"
                    raise FileTransferManagerError(exc.code,
                                           f"{exc.detail}; outcome unverified (no WPD object identity success)",
                                           False)
                # Duplicate detection is post-condition based.  A created target appearing
                # after an otherwise-failing COM operation is a collision, regardless of HRESULT.
                try:
                    entries = self.list_dir(rel)
                    existing = [e for e in entries if name_key(e.name) == name_key(target_name)]
                except FileTransferManagerError:
                    existing = []
                fast_hresult = getattr(exc, "hresult", None) in (0x80004005, -2147467259)
                appeared = bool(existing) and name_key(target_name) not in baseline_names
                if appeared or (fast_hresult and bool(existing)):
                    raise FileTransferManagerError("target_exists", target_name, False)
                try:
                    cleanup_partial()
                except FileTransferManagerError:
                    raise
                raise

            if cancel.is_set():
                cleanup_partial()
                raise FileTransferManagerError("cancelled")
            if not verify_post_commit(max(180.0, hard_cap_seconds(size, self.policy))):
                # Commit is already complete or outcome uncertain: never retry/create again.
                raise FileTransferManagerError("size_mismatch", f"verified object missing or wrong size: {target_name}", False)
            timing["verified_s"] = round(self._clock()-started, 3)
            timing["outcome"] = "verified"

        copy_with_retries(attempt, size, cancel, progress, self.policy,
                          clock=self._clock, sleep=self._sleep,
                          retry_codes=("timeout", "stalled", "size_mismatch", "io_error", "device_gone", "device_locked"))

    def delete_on_phone(self, rel: str) -> None:
        try:
            self._submit("delete_on_phone", norm_rel(rel), timeout=45)
        except FileTransferManagerError as exc:
            if exc.code == "timeout":
                raise FileTransferManagerError("delete_pending", "delete verb may be blocked; unlock phone and retry", True)
            raise

    def _com_delete_on_phone(self, shell: Any, rel: str) -> None:
        folder_rel = rel.rsplit("\\", 1)[0] if "\\" in rel else ""
        name = rel.rsplit("\\", 1)[-1]
        folder = self._com_resolve_folder(shell, folder_rel)
        try:
            for i in range(folder.Items().Count):
                item = folder.Items().Item(i)
                if unicodedata.normalize("NFC", str(getattr(item, "Name", ""))).casefold() == unicodedata.normalize("NFC", name).casefold():
                    dynamic = self._dynamic(item)
                    dynamic.InvokeVerb("Delete")
                    return
        except Exception as exc:
            raise FileTransferManagerError("device_locked", repr(exc), True)
        raise FileTransferManagerError("not_found", rel)

    def ensure_folder(self, rel: str) -> bool:
        return bool(self._submit("ensure_folder", norm_rel(rel), timeout=60))

    def _com_ensure_folder(self, shell: Any, rel: str) -> bool:
        rel = norm_rel(rel)
        if not rel:
            return True
        parts = rel.split("\\")
        storage = self._com_resolve_storage(shell)[1]
        current = storage
        created = False
        for i, part in enumerate(parts):
            found = None
            for j in range(current.Items().Count):
                item = current.Items().Item(j)
                if unicodedata.normalize("NFC", str(getattr(item, "Name", ""))) == unicodedata.normalize("NFC", part):
                    found = item
                    break
            if found is not None:
                current = shell.NameSpace(found)
                continue
            try:
                current.NewFolder(part)
                created = True
                time.sleep(0.1)
                found = None
                for j in range(current.Items().Count):
                    item = current.Items().Item(j)
                    if unicodedata.normalize("NFC", str(getattr(item, "Name", ""))).casefold() == unicodedata.normalize("NFC", part).casefold():
                        found = item
                        break
                if found is None:
                    raise FileTransferManagerError("unsupported", rel)
                current = shell.NameSpace(found)
            except FileTransferManagerError:
                raise
            except Exception as exc:
                raise FileTransferManagerError("unsupported", repr(exc))
        return created

    def shell_rename(self, rel: str, new_name: str) -> bool:
        return bool(self._submit("shell_rename", norm_rel(rel), new_name, timeout=60))

    def _com_shell_rename(self, shell: Any, rel: str, new_name: str) -> bool:
        folder_rel = rel.rsplit("\\", 1)[0] if "\\" in rel else ""
        name = rel.rsplit("\\", 1)[-1]
        folder = self._com_resolve_folder(shell, folder_rel)
        target_fold = unicodedata.normalize("NFC", new_name).casefold()
        self_name_fold = unicodedata.normalize("NFC", name).casefold()
        for i in range(folder.Items().Count):
            sibling = folder.Items().Item(i)
            sibling_name = unicodedata.normalize("NFC", str(getattr(sibling, "Name", "")))
            if sibling_name.casefold() == target_fold and sibling_name.casefold() != self_name_fold:
                return False
        for i in range(folder.Items().Count):
            item = folder.Items().Item(i)
            if unicodedata.normalize("NFC", str(getattr(item, "Name", ""))).casefold() == self_name_fold:
                try:
                    dynamic = self._dynamic(item)
                    dynamic.Name = new_name
                    return True
                except Exception as exc:
                    raise FileTransferManagerError("unsupported", repr(exc))
        return False

    def set_device(self, device_name: str) -> None:
        self.device_name = device_name
        self._scan_cache.clear()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with self._lock:
            requests = self._requests
            requests.put(None)
            worker = self._worker
        if worker is not None:
            worker.join(timeout=0.5)


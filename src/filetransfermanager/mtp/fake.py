"""Deterministic in-memory MTP provider for offline tests."""
from __future__ import annotations

from pathlib import Path
from threading import Event
from typing import Callable, Iterable
import unicodedata

from filetransfermanager.core.errors import FileTransferManagerError
from .base import Entry, CopyPolicy, copy_with_retries, norm_rel


class FakeProvider:
    def __init__(self, entries: Iterable[tuple[str, int]] | None = None,
                 *, device: str = "A34 milik Farhan", clock: Callable[[], float] | None = None,
                 sleep: Callable[[float], None] | None = None,
                 policy: CopyPolicy | None = None) -> None:
        self.device = device
        self.connected = True
        self._clock = clock or (lambda: 0.0)
        self._sleep = sleep or (lambda seconds: None)
        self.policy = policy or CopyPolicy()
        self.records: list[tuple] = []
        self.tree: dict[str, Entry] = {}
        self._disconnect_at: int | None = None
        self._stall_rels: set[str] = set()
        self._stall_attempt_count: dict[str, int] = {}
        self._wrong_size_rels: set[str] = set()
        self._slow_rels: set[str] = set()
        self._delete_available = True
        self._delete_fails = False
        self._seed(entries or [])
    def _seed(self, entries: Iterable[tuple[str, int]]) -> None:
        for raw, size in entries:
            rel = norm_rel(raw)
            self.ensure_folder(rel.rsplit("\\", 1)[0] if "\\" in rel else "")
            name = rel.rsplit("\\", 1)[-1]
            self.tree[rel] = Entry(name=name, is_dir=False, size=int(size), mtime="2025-01-01T00:00:00Z",
                                   is_hidden=name.startswith("."), rel=rel)

    def devices(self) -> list[str]:
        self.records.append(("devices",))
        return [self.device] if self.connected else []

    def list_dir(self, rel: str) -> list[Entry]:
        rel = norm_rel(rel)
        self.records.append(("list_dir", rel))
        if not self.connected:
            raise FileTransferManagerError("device_gone", "phone disconnected", True)
        folder = self.tree.get(rel)
        if rel and (folder is None or not folder.is_dir):
            raise FileTransferManagerError("not_found", rel)
        prefix = rel + "\\" if rel else ""
        rows: dict[str, Entry] = {}
        for key, entry in self.tree.items():
            if not key.startswith(prefix):
                continue
            rest = key[len(prefix):]
            if "\\" not in rest:
                rows[key] = entry
        return sorted(rows.values(), key=lambda e: unicodedata.normalize("NFC", e.name).lower())

    def storage_bytes(self) -> tuple[int, int] | None:
        self.records.append(("storage_bytes",))
        return (12_345_678, 128_000_000_000)

    def copy_from_phone(self, rel: str, dest: Path, *, expected: int,
                        progress: Callable[[int, int], None], cancel: Event) -> None:
        rel = norm_rel(rel)
        self.records.append(("copy_from_phone", rel, str(dest), expected))
        if not self.connected:
            raise FileTransferManagerError("device_gone", "phone disconnected", True)

        def attempt() -> None:
            entry = self.tree.get(rel)
            if entry is None:
                raise FileTransferManagerError("source_gone", rel, True)
            if rel in self._stall_rels:
                self._stall_attempt_count[rel] = self._stall_attempt_count.get(rel, 0) + 1
                raise FileTransferManagerError("stalled", "no size growth", True)
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise self._map_io(exc)
            if rel in self._wrong_size_rels:
                try:
                    dest.write_bytes(b"x" * max(0, expected - 1))
                except OSError as exc:
                    raise self._map_io(exc)
                raise FileTransferManagerError("size_mismatch", f"got {max(0, expected - 1)}, expected {expected}", True)

            produced = 0
            while produced < expected:
                if cancel.is_set():
                    raise FileTransferManagerError("cancelled")
                chunk = min(1024, expected - produced)
                produced += chunk
                if self._disconnect_at is not None and produced >= self._disconnect_at:
                    try:
                        dest.write_bytes(b"x" * produced)
                    except OSError as exc:
                        raise self._map_io(exc)
                    self.connected = False
                    raise FileTransferManagerError("device_gone", "disconnected mid-copy", True)
                try:
                    dest.write_bytes(b"x" * produced)
                except OSError as exc:
                    raise self._map_io(exc)
                progress(produced, expected)
                self._sleep(0.001)

        copy_with_retries(attempt, expected, cancel, progress, self.policy,
                          clock=self._clock, sleep=self._sleep)

    @staticmethod
    def _map_io(exc: OSError) -> FileTransferManagerError:
        import errno
        winerror = getattr(exc, "winerror", None)
        if exc.errno in (errno.ENOSPC,) or winerror in (112, 39):
            return FileTransferManagerError("disk_full", str(exc), True)
        if getattr(exc, "winerror", None) in (5, 32) or exc.errno in (errno.EACCES, errno.EPERM):
            return FileTransferManagerError("permission_denied", str(exc), True)
        text = str(exc).lower()
        if "path" in text and ("long" in text or "260" in text):
            return FileTransferManagerError("path_too_long", str(exc), False)
        return FileTransferManagerError("io_error", str(exc), True)
    def copy_to_phone(self, src: Path, phone_dir_rel: str,
                      progress: Callable[[int, int], None], cancel: Event,
                      target_name: str | None = None) -> None:
        phone_dir_rel = norm_rel(phone_dir_rel)
        self.records.append(("copy_to_phone", str(src), phone_dir_rel))
        if not self.connected:
            raise FileTransferManagerError("device_gone", "phone disconnected", True)
        try:
            size = src.stat().st_size
        except OSError as exc:
            raise FileTransferManagerError("source_gone", str(exc), True)
        rel = norm_rel((phone_dir_rel + "\\" if phone_dir_rel else "") + (target_name or src.name))
        produced = 0
        try:
            while produced < size:
                if cancel.is_set():
                    partial = min(produced, size - 1)
                    if partial >= 0:
                        self.tree[rel] = Entry(target_name or src.name, False, partial, "", (target_name or src.name).startswith("."), rel)
                        if self._delete_available and not self._delete_fails:
                            del self.tree[rel]
                        else:
                            raise FileTransferManagerError("needs_cleanup", rel, True)
                    raise FileTransferManagerError("cancelled")
                produced = size if size < 2048 else min(size, produced + 1024)
                progress(produced, size)
                self._sleep(0.001)
            self.tree[rel] = Entry(target_name or src.name, False, size, "2025-01-01T00:00:00Z", (target_name or src.name).startswith("."), rel)
        except FileTransferManagerError:
            raise

    def delete_on_phone(self, rel: str) -> None:
        rel = norm_rel(rel)
        self.records.append(("delete_on_phone", rel))
        if not self.connected:
            raise FileTransferManagerError("device_gone", "phone disconnected", True)
        if not self._delete_available:
            raise FileTransferManagerError("unsupported", "phone delete unavailable", True)
        if self._delete_fails:
            raise FileTransferManagerError("needs_cleanup", rel, True)
        if rel not in self.tree:
            raise FileTransferManagerError("not_found", rel)
        del self.tree[rel]

    def ensure_folder(self, rel: str) -> bool:
        rel = norm_rel(rel)
        self.records.append(("ensure_folder", rel))
        if not rel:
            return True
        if rel in self.tree:
            return False
        parts = rel.split("\\")
        for i in range(1, len(parts) + 1):
            key = "\\".join(parts[:i])
            if key not in self.tree:
                name = parts[i - 1]
                self.tree[key] = Entry(name, True, 0, "2025-01-01T00:00:00Z", name.startswith("."), key)
        return True

    def shell_rename(self, rel: str, new_name: str) -> bool:
        rel = norm_rel(rel)
        self.records.append(("shell_rename", rel, new_name))
        entry = self.tree.get(rel)
        if entry is None:
            return False
        parent = rel.rsplit("\\", 1)[0] if "\\" in rel else ""
        new_key = norm_rel((parent + "\\" if parent else "") + new_name)
        new_fold = new_key.casefold()
        for key in self.tree:
            if key.casefold() == new_fold and key != rel:
                return False
        del self.tree[rel]
        self.tree[new_key] = Entry(new_name, entry.is_dir, entry.size, entry.mtime,
                                  new_name.startswith("."), new_key)
        return True

    def set_device(self, device: str) -> None:
        self.device = device
        self.connected = True

    def close(self) -> None:
        self.records.append(("close",))

    # Deterministic fault hooks used by Phase-3 tests.
    def stall(self, rel: str) -> None:
        self._stall_rels.add(norm_rel(rel))

    def wrong_size(self, rel: str) -> None:
        self._wrong_size_rels.add(norm_rel(rel))

    def slow(self, rel: str) -> None:
        self._slow_rels.add(norm_rel(rel))

    def disconnect_at(self, byte_count: int) -> None:
        self._disconnect_at = byte_count

    def nfd_name(self, rel: str) -> None:
        nfc_rel = norm_rel(rel)
        entry = self.tree.pop(nfc_rel, None)
        if entry:
            nfd_name = unicodedata.normalize("NFD", entry.name)
            nfd_full = norm_rel(nfc_rel.rsplit("\\", 1)[0] + "\\" + nfd_name) if "\\" in nfc_rel else norm_rel(nfd_name)
            # Key is NFC-resolvable; Entry name remains raw NFD as advertised.
            self.tree[nfd_full] = Entry(nfd_name, entry.is_dir, entry.size, entry.mtime,
                                        nfd_name.startswith("."), nfd_full)

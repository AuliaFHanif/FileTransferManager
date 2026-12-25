"""MTP provider protocol, rel convention, and shared copy retry/stall policy."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Callable, Protocol
import math
import time
import unicodedata

from filetransfermanager.core.errors import FileTransferManagerError

Progress = Callable[[int, int], None]


@dataclass(frozen=True)
class Entry:
    name: str
    is_dir: bool
    size: int = 0
    mtime: str = ""
    is_hidden: bool = False
    rel: str = ""


def norm_rel(rel: str) -> str:
    """NFC, backslash-separated, relative to Internal storage; '' is root."""
    return unicodedata.normalize("NFC", str(rel).replace("/", "\\").strip("\\"))


@dataclass(frozen=True)
class CopyPolicy:
    no_growth_s: float = 45.0
    hard_base_s: float = 120.0
    per_mb_s: float = 3.0
    attempts: int = 3


def hard_cap_seconds(expected: int, policy: CopyPolicy | None = None) -> float:
    policy = policy or CopyPolicy()
    mb = math.ceil(max(0, expected) / (1024 * 1024))
    return float(policy.hard_base_s + policy.per_mb_s * mb)


class CopyTiming:
    """No-growth/hard-cap/cancel guard used by provider poll loops."""

    def __init__(self, expected: int, cancel: Event, policy: CopyPolicy | None = None,
                 clock: Callable[[], float] | None = None) -> None:
        self.policy = policy or CopyPolicy()
        self.cancel = cancel
        self.clock = clock or time.monotonic
        self.started = self.clock()
        self.last_change = self.started
        self.last_seen = -1

    def poll(self, current: int) -> None:
        if self.cancel.is_set():
            raise FileTransferManagerError("cancelled")
        now = self.clock()
        if current != self.last_seen:
            self.last_seen = current
            self.last_change = now
        if now - self.started >= hard_cap_seconds(self.last_seen if self.last_seen < 0 else 0, self.policy):
            # The expected-size hard cap is checked below; 0 would lose file size.
            pass

    def check(self, current: int, expected: int) -> None:
        if self.cancel.is_set():
            raise FileTransferManagerError("cancelled")
        now = self.clock()
        if current != self.last_seen:
            self.last_seen = current
            self.last_change = now
        if now - self.last_change > self.policy.no_growth_s:
            raise FileTransferManagerError("stalled", "copy made no size progress", True)
        if now - self.started >= hard_cap_seconds(expected, self.policy):
            raise FileTransferManagerError("timeout", "copy hard cap exceeded", True)


def copy_with_retries(attempt: Callable[[], None], expected: int,
                      cancel: Event, progress: Progress,
                      policy: CopyPolicy | None = None,
                      clock: Callable[[], float] | None = None,
                      sleep: Callable[[float], None] | None = None,
                      retry_codes: tuple[str, ...] = ("stalled", "timeout", "size_mismatch")) -> None:
    """Retry stalled/timeout/size mismatch attempts with the shared policy."""
    policy = policy or CopyPolicy()
    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    last: FileTransferManagerError | None = None
    for attempt_no in range(max(1, policy.attempts)):
        if cancel.is_set():
            raise FileTransferManagerError("cancelled")
        attempt_start = clock()
        try:
            attempt()
            if cancel.is_set():
                raise FileTransferManagerError("cancelled")
            progress(expected, expected)
            if clock() - attempt_start >= hard_cap_seconds(expected, policy):
                raise FileTransferManagerError("timeout", "copy hard cap exceeded", True)
            return
        except FileTransferManagerError as exc:
            if exc.code not in retry_codes or not exc.retryable:
                raise
            last = exc
            if attempt_no + 1 < policy.attempts and not cancel.is_set():
                sleep(0.01)
    assert last is not None
    raise FileTransferManagerError(last.code, last.detail, True)


class MtpProvider(Protocol):
    def devices(self) -> list[str]: ...
    def list_dir(self, rel: str) -> list[Entry]: ...
    def storage_bytes(self) -> tuple[int, int] | None: ...
    def copy_from_phone(self, rel: str, dest: Path, *, expected: int,
                        progress: Progress, cancel: Event) -> None: ...
    def copy_to_phone(self, src: Path, phone_dir_rel: str,
                      progress: Progress, cancel: Event,
                      target_name: str | None = None) -> None: ...
    def delete_on_phone(self, rel: str) -> None: ...
    def ensure_folder(self, rel: str) -> bool: ...
    def shell_rename(self, rel: str, new_name: str) -> bool: ...
    def close(self) -> None: ...

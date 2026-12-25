"""Typed errors shared by core and MTP providers (plan §4b E1-E29)."""
from __future__ import annotations


class FileTransferManagerError(Exception):
    """A user-actionable error with a stable code and optional retry hint."""

    def __init__(self, code: str, detail: str = "", retryable: bool = False) -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail
        self.retryable = retryable
        self.stage = "pre_commit"
        self.hresult = None
# Stable strings used across providers: device_gone, device_locked, stalled,
# timeout, size_mismatch, cancelled, unsupported, not_found, io_error,
# disk_full, permission_denied, path_too_long, source_gone, target_missing,
# needs_cleanup, delete_pending, db_corrupt, db_locked, unreadable,
# size_unknown, target_exists, device_ambiguous, unknown.

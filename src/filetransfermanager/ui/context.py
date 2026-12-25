"""App context: builds/wires provider, config, inventory+jobstore DBs and TransferService.

Designed for dependency injection so tests (and the real app) go through the same
construction path — only the concrete provider/paths differ.
"""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from filetransfermanager.core import config as config_mod
from filetransfermanager.core import history as history_mod
from filetransfermanager.core import inventory
from filetransfermanager.core import jobstore
from filetransfermanager.services.sync import SyncService
from filetransfermanager.services.transfer import TransferService


def default_state_dir() -> Path:
    """Per-user state dir, next to the settings.json location (see core.config).

    FILETRANSFERMANAGER_STATE_DIR / FILETRANSFERMANAGER_CONFIG override the location (Phase 5
    crash-test seam; the deprecated legacy env names are honoured as a fallback); with neither
    set this is %LOCALAPPDATA%\\FileTransferManager."""
    state_env = config_mod.env_override("STATE_DIR")
    if state_env:
        return Path(state_env)
    config_env = config_mod.env_override("CONFIG")
    if config_env:
        return Path(config_env).parent
    return config_mod.default_settings_path().parent


class HistorySink:
    """History writer for services created outside build_context (manual AppContext in tests).

    Prefers the context's dedicated history connection; otherwise opens its own connection to
    the same SQLite file as the jobstore (WAL) so a worker thread never shares the jobstore
    connection with the TransferService worker."""

    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self._own = None
        self._tried = False
        self._lock = threading.RLock()

    def _conn(self):
        if getattr(self.ctx, "history_conn", None) is not None:
            return self.ctx.history_conn
        with self._lock:
            if not self._tried:
                try:
                    row = self.ctx.jobstore_conn.execute("PRAGMA database_list").fetchone()
                    path = row[2] if row is not None and len(row) > 2 else ""
                    if path:
                        self._own = history_mod.connect(path)
                except Exception:
                    self._own = None
                self._tried = True
            return self._own

    def add(self, kind: str, summary: str, detail=None) -> int:
        conn = self._conn()
        if conn is not None and conn is not getattr(self.ctx, "history_conn", None):
            return history_mod.add(conn, kind, summary, detail)
        return self.ctx.record_history(kind, summary, detail)

    def recent(self, limit: int = 50) -> list[dict]:
        conn = self._conn()
        if conn is not None and conn is not getattr(self.ctx, "history_conn", None):
            return history_mod.recent(conn, limit)
        return self.ctx.history_recent(limit)

    def count_pending_phone_to_pc(self) -> int:
        """Count queued/running phone->PC jobs using this sink's own connection (never the
        TransferService's jobstore connection, and never transfer.snapshot() on a shared lock)."""
        conn = self._conn()
        if conn is None:
            return 0
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM job WHERE direction='phone_to_pc' "
                "AND state IN ('queued','running','verifying')").fetchone()
            return int(row[0] or 0) if row is not None else 0
        except Exception:
            return 0

    def close(self) -> None:
        with self._lock:
            if self._own is not None:
                try:
                    self._own.close()
                except Exception:
                    pass
                self._own = None


@dataclass
class AppContext:
    config: config_mod.Config
    provider: object
    inventory_conn: object
    jobstore_conn: object
    transfer: TransferService
    state_dir: Path
    owns_provider: bool = True
    history_conn: object | None = None
    sync: object | None = None
    recovery: dict | None = None
    _provider_close_deferred: bool = False
    _db_close_deferred: bool = False
    _provider_closed: bool = False

    def record_history(self, kind: str, summary: str, detail=None) -> int:
        """Append a history row. Uses the dedicated history connection when present, otherwise the
        jobstore connection (tests/manual AppContext construction)."""
        conn = self.history_conn if self.history_conn is not None else self.jobstore_conn
        return history_mod.add(conn, kind, summary, detail)  # type: ignore[arg-type]

    def history_recent(self, limit: int = 50) -> list[dict]:
        conn = self.history_conn if self.history_conn is not None else self.jobstore_conn
        return history_mod.recent(conn, limit)  # type: ignore[arg-type]

    def shutdown(self, *, skip_provider_close: bool = False, skip_db_close: bool = False) -> None:
        """Stop the transfer worker and close provider/DBs.

        `skip_provider_close` / `skip_db_close` are used when a background worker thread is
        still alive (e.g. a device-poll provider call that outlived the bounded join): closing
        the provider under a live provider call is unsafe, and closing SQLite connections under
        a live snapshot reader must be avoided. Once deferred, later shutdown() calls keep
        skipping the close as well (the provider is closed by the deferred hook when the poll
        thread exits).
        """
        try:
            self.transfer.stop()
        except Exception:
            pass
        if skip_provider_close:
            self._provider_close_deferred = True
        if self.owns_provider and not self._provider_close_deferred and not self._provider_closed:
            try:
                self.provider.close()
            except Exception:
                pass
            self._provider_closed = True
        if skip_db_close:
            self._db_close_deferred = True
        if not self._db_close_deferred:
            try:
                self.inventory_conn.close()
            except Exception:
                pass
            try:
                self.jobstore_conn.close()
            except Exception:
                pass
            if getattr(self, "history_conn", None) is not None:
                try:
                    self.history_conn.close()  # type: ignore[union-attr]
                except Exception:
                    pass

    def close_provider_deferred(self) -> None:
        """Close an owned provider after the deferred poll thread has exited."""
        if not self._provider_close_deferred:
            return
        self._provider_close_deferred = False
        if self.owns_provider and not self._provider_closed:
            try:
                self.provider.close()
            except Exception:
                pass
            self._provider_closed = True


def build_context(*, provider=None, config: Optional[config_mod.Config] = None,
                   inventory_db: Optional[Path] = None, jobstore_db: Optional[Path] = None,
                   state_dir: Optional[Path] = None,
                   start_transfer: bool = True,
                   on_event: Callable[[dict], None] | None = None,
                   on_conflict: Callable[[dict], object] | None = None) -> AppContext:
    cfg = config if config is not None else config_mod.load()
    sdir = Path(state_dir) if state_dir is not None else default_state_dir()
    sdir.mkdir(parents=True, exist_ok=True)

    owns_provider = provider is None
    if provider is None:
        from filetransfermanager.mtp.shell_com import ShellComProvider
        provider = ShellComProvider(cfg.device)

    inv_path = Path(inventory_db) if inventory_db is not None else sdir / "inventory.db"
    job_path = Path(jobstore_db) if jobstore_db is not None else sdir / "jobs.db"
    inv_conn = inventory.connect(inv_path)
    job_conn = jobstore.connect(job_path)
    history_conn = history_mod.connect(job_path)

    history_hook = lambda kind, summary, detail=None: history_mod.add(history_conn, kind, summary, detail)
    # Phase 5 crash recovery: run jobstore.recover EXACTLY ONCE at startup. provider=None: the
    # phone→PC recovery path needs no provider I/O and build_context runs on the GUI thread
    # (a provider call there is forbidden); pc→phone partial cleanup stays a manual/next-run
    # concern. Complete staging files are promoted, partials cleaned, interrupted jobs requeued.
    recovery = jobstore.recover(job_conn, None)
    if any(int(recovery.get(key, 0) or 0) for key in ("promoted", "deleted", "requeued")):
        history_mod.add(
            history_conn, "recovery",
            f"Recovered after restart · {recovery.get('promoted', 0)} promoted · "
            f"{recovery.get('requeued', 0)} requeued · {recovery.get('deleted', 0)} cleaned",
            dict(recovery),
        )

    service = TransferService(provider, job_conn, cfg, history=history_hook,
                              on_event=on_event, on_conflict=on_conflict)
    if start_transfer:
        service.start()

    sync_service = SyncService(provider, inv_conn, job_conn, service, cfg, sdir,
                               history=history_hook)

    return AppContext(
        config=cfg, provider=provider, inventory_conn=inv_conn, jobstore_conn=job_conn,
        transfer=service, state_dir=sdir, owns_provider=owns_provider, history_conn=history_conn,
        sync=sync_service, recovery=recovery,
    )

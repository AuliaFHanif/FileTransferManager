"""Qt-free AI tagging service (plan §5.2, stage T5).

``TaggerService`` runs one tagging run on a background thread on top of ``core.tagsdb``,
``core.taxonomy`` and ``services.vision``:

    index (optional) -> queue (unique content sha256) -> per item: preview -> backend.analyze
    -> parse (+ one repair retry) -> path hint -> tagsdb.save_analysis -> progress / tag_run

Connection contract
    The service uses the ``tags_conn`` it is given for **all** of its database work, on the
    worker thread (``tagsdb.connect`` opens ``check_same_thread=False``). Give the service its
    own connection — never share one with the GUI thread; open a second connection for reads
    elsewhere. A locked database (``sqlite3.OperationalError`` locked/busy) is mapped to
    ``FileTransferManagerError('db_locked')``: ``__init__``/``start`` raise it to the caller, and a lock
    hit inside a run fails the run cleanly with ``snapshot()['error_kind'] == 'db_locked'``
    (the item in flight was never committed, so it stays as it was).

Run modes (``start(mode, ...)``)
    'new'        unique sha256 of ``media_file`` rows with status 'new' (``files_needing_analysis``,
                 excludes ``tag_skip``; order DCIM\\Camera -> DCIM\\Screenshots -> rest).
    'failed'     unique contents that have a ``media_file`` row with status 'failed' (retry).
    'reanalyze'  every eligible image content (media_file status new/analyzed/failed, not
                 ``tag_skip``) — analysed, stale, failed and untagged alike — queued directly
                 (no mark_stale call; existing analyses stay usable until overwritten, and a
                 failed re-analysis keeps the old analysis per tagsdb T3 H1 semantics).
                 Restarting 'reanalyze' after a cancel/interrupt starts over from the top.
    'single'     explicit ``rels`` (resolved on the worker thread — ``start()`` never touches
                 the database; ``tag_skip`` / 'gone' / 'skipped' rows are dropped; rels that
                 are not indexed fail the run cleanly with ``error_kind == 'unknown_rel'`` and
                 the missing rels listed in ``error_detail``).

Per-item rules
    - Preview errors (``PreviewError``) mark every non-gone file of that content ``skipped`` /
      ``invalid_image`` (T3 reads headers only, so truncated files surface here); counted as
      ``skipped``, not ``failed``.
    - ``VlmError`` ('timeout' / 'http' / 'bad_response' or an unexpected exception) is retried
      once with the same request, then the item fails: ``save_analysis(status='failed',
      error=...)`` — a usable (ok/stale) analysis is preserved by tagsdb (T3 H1), otherwise a
      blank failed row + files 'failed'.
    - Invalid replies (``AnalysisError``) get ONE repair retry: ``analyze_messages([system,
      user(image+prompt), assistant(previous reply), user(REPAIR_PROMPT)])``; a second failure
      records ``save_analysis(status='failed', error=<parser code>)`` the same way.
    - ``VlmUnavailable``: if a ``ServerManager`` was given, one ``ensure_running()`` restart
      attempt + one retry of the request; if still unavailable the run stops cleanly — state
      'failed', ``error == 'model_unavailable'``, ``error_kind == 'model_unavailable'``, the
      item stays 'new' (a later start resumes the remaining 'new' items). A ``cancel()``
      issued while ``ensure_running()`` is blocking is honoured as soon as it returns or
      raises (the run ends 'cancelled', not 'failed'); an in-flight spawn itself cannot be
      aborted by ``shutdown()`` — it is bounded by ``ServerManager.start_timeout_s``.
    - On success: ``path_hint(rel, category)`` refines 'other' only, then
      ``save_analysis(status='ok')`` links every 'new'/'failed' file of that sha.

Progress
    ``total`` = unique contents in the queue (counted units), ``done`` = processed items
    (ok + failed + skipped), ``files_total`` = file rows covered, ``rate_per_s`` = 1 / EMA of
    the item durations (span ``RATE_WINDOW`` = 10, alpha = 2/(10+1), seeded with the first
    duration; measured with the injected ``monotonic``), ``eta_s`` = remaining / rate (None
    before the first item), ``elapsed_s`` frozen at finish, ``bytes_read`` from the index step.
    ``current`` is the representative rel being processed. While paused ``phase`` stays
    'analyzing' and ``paused`` is True. During ``index=True`` ``phase == 'indexing'`` with
    ``index_done`` / ``index_total`` counted in files (``progress`` of ``index_dest``).

Threading
    One worker thread performs items sequentially (one GPU request in flight) and a one-slot
    prefetch thread builds the next preview(s) while the model generates (bounded queue of 1;
    ``current``-relative preview cost measured in T0: 0.07 s/img). ``pause()``/``resume()``
    wait on a Condition between items, ``cancel()`` is checked between items (an in-flight
    request finishes and is persisted), ``wait_idle(timeout)`` is the Event barrier.

Run rows and history
    ``__init__`` (and each run start) promotes leftover 'running' ``tag_run`` rows to
    'interrupted'. A run inserts ``start_run(model, prompt_version, options_json=
    {"mode", "index", "rels"?})``, calls ``update_run`` after every item (done/failed/skipped/
    total; bytes_read after the index step) and ends with ``update_run`` + ``finish_run`` in
    state 'done' | 'cancelled' | 'failed'. ``tag_run.cancelled`` = queued items left
    unprocessed by a cancel (0 otherwise). ``history('tags.run', summary, detail)`` is called
    exactly once per finished run, before the idle event is set — except when ``start_run``
    failed (no run row exists, ``snapshot()['run_id'] is None``): then no history row is
    recorded. If the database is locked at finish time the row stays 'running' and the next
    service start marks it 'interrupted'. Per-item progress writes (``update_run``) are best
    effort: a lock on a progress write is logged and skipped (an item whose analysis already
    committed is never turned into a failed run); a lock on ``save_analysis`` itself still
    fails the run with ``error_kind='db_locked'`` before anything for that item is committed.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import sqlite3
import threading
import time
import unicodedata
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from filetransfermanager.core import tagsdb
from filetransfermanager.core.errors import FileTransferManagerError
from filetransfermanager.core.taxonomy import (
    PROMPT_VERSION,
    Analysis,
    AnalysisError,
    build_messages,
    parse_analysis,
    path_hint,
)
from filetransfermanager.services.media_index import index_dest
from filetransfermanager.services.vision import (
    DEFAULT_MAX_PX,
    PreviewError,
    VlmError,
    VlmUnavailable,
    data_uri,
    make_preview,
)

logger = logging.getLogger(__name__)

__all__ = [
    "TaggerService",
    "REPAIR_PROMPT",
    "MODES",
    "PHASES",
    "RATE_WINDOW",
    "DEFAULT_MODEL",
]

DEFAULT_MODEL = "qwen3-vl-4b-instruct"
MODES = ("new", "reanalyze", "failed", "single")
PHASES = ("idle", "indexing", "analyzing", "done", "cancelled", "failed")
RATE_WINDOW = 10
_EMA_ALPHA = 2.0 / (RATE_WINDOW + 1)
REPAIR_PROMPT = (
    "Your previous reply was not valid JSON. Reply with ONLY the JSON object, no prose, no code fences."
)
# Representative-file preference inside one content group: failed first, then new, then any.
_STATUS_PRIORITY = {"failed": 0, "new": 1}
_ELIGIBLE_STATUSES = ("new", "analyzed", "failed")


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _norm_rel(rel: Any) -> str:
    return unicodedata.normalize("NFC", str(rel or "").replace("/", "\\")).strip("\\")


def _queue_rank(rel: str) -> int:
    """Same ordering as ``tagsdb.files_needing_analysis``: DCIM\\Camera, DCIM\\Screenshots, rest."""
    low = str(rel or "").lower()
    if low.startswith("dcim\\camera\\"):
        return 0
    if low.startswith("dcim\\screenshots\\"):
        return 1
    return 2


def _is_locked_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


# ---------------------------------------------------------------------------
# One-slot preview prefetcher
# ---------------------------------------------------------------------------
class _PreviewPrefetcher:
    """Builds previews ahead of the analysis loop with a bounded queue of size 1.

    The thread walks the queue's file paths in order, calling ``preview_fn(path, max_px)`` and
    pushing ``(kind, payload)`` ('ok' / 'preview_error' / 'error'). The consumer calls
    ``take(index, path)`` once per item in order; if the thread has stopped (cancel/finish) it
    falls back to building that preview inline so the main loop can never hang. ``close()``
    signals the thread, drains the slot so a blocked ``put`` returns, and joins briefly.
    """

    def __init__(self, paths: list[str], preview_fn: Callable[[str, int], tuple[bytes, tuple[int, int]]],
                 max_px: int, cancel_event: threading.Event) -> None:
        self._paths = paths
        self._preview_fn = preview_fn
        self._max_px = int(max_px)
        self._cancel = cancel_event
        self._stop = threading.Event()
        self._queue: "queue.Queue[tuple[str, Any]]" = queue.Queue(maxsize=1)
        self._thread = threading.Thread(target=self._run, name="FileTransferManager-Tagger-Prefetch", daemon=True)
        self._started = False

    def start(self) -> None:
        self._started = True
        self._thread.start()

    def _stopped(self) -> bool:
        return self._stop.is_set() or self._cancel.is_set()

    def _run(self) -> None:
        for path in self._paths:
            if self._stopped():
                return
            try:
                result: tuple[str, Any] = ("ok", self._preview_fn(path, self._max_px))
            except PreviewError as exc:
                result = ("preview_error", exc)
            except Exception as exc:  # preview_fn contract violated; treat as undecodable
                result = ("error", exc)
            while not self._stopped():
                try:
                    self._queue.put(result, timeout=0.05)
                    break
                except queue.Full:
                    continue
            if self._stopped():
                return

    def take(self, index: int, path: str):
        """Preview for the item at ``index``: ``(jpeg, size)`` or raises ``PreviewError``."""
        while True:
            try:
                kind, payload = self._queue.get(timeout=0.2)
                break
            except queue.Empty:
                if not self._thread.is_alive():
                    return self._inline_preview(path)  # prefetcher gone: build inline
        if kind == "ok":
            return payload
        if kind == "preview_error":
            raise payload
        raise PreviewError(f"{type(payload).__name__}: {payload}")

    def _inline_preview(self, path: str):
        try:
            return self._preview_fn(path, self._max_px)
        except PreviewError:
            raise
        except Exception as exc:
            raise PreviewError(f"{type(exc).__name__}: {exc}") from exc

    def close(self) -> None:
        self._stop.set()
        try:
            while True:
                self._queue.get_nowait()
        except queue.Empty:
            pass
        if self._started:
            self._thread.join(timeout=2.0)


# ---------------------------------------------------------------------------
# TaggerService
# ---------------------------------------------------------------------------
class TaggerService:
    """Runs tagging jobs (see module docstring for modes, failure rules and threading)."""

    def __init__(self, tags_conn, dest_dir: str | os.PathLike[str], backend, *,
                 server_manager=None, model: str = DEFAULT_MODEL, model_digest: str = "",
                 prompt_version: int = PROMPT_VERSION, max_image_px: int = DEFAULT_MAX_PX,
                 preview_fn: Callable[[str, int], tuple[bytes, tuple[int, int]]] = make_preview,
                 indexer: Callable[..., Any] = index_dest,
                 index_kwargs: dict[str, Any] | None = None,
                 history: Callable[[str, str, dict], None] | None = None,
                 now_fn: Callable[[], str] | None = None,
                 monotonic: Callable[[], float] = time.monotonic,
                 on_item: Callable[[dict], None] | None = None) -> None:
        self.conn = tags_conn
        self.dest_dir = Path(dest_dir)
        self.backend = backend
        self.server_manager = server_manager
        self.model = str(model)
        self.model_digest = str(model_digest or "")
        self.prompt_version = int(prompt_version)
        self.max_image_px = int(max_image_px)
        self.preview_fn = preview_fn
        self.indexer = indexer
        self.index_kwargs = dict(index_kwargs or {})
        self.history = history
        self.now_fn = now_fn if now_fn is not None else _utcnow
        self.monotonic = monotonic
        self.on_item = on_item

        self._lock = threading.RLock()
        self._wake = threading.Condition(self._lock)
        self._idle = threading.Event()
        self._idle.set()
        self._worker: threading.Thread | None = None
        self._cancel_evt = threading.Event()
        self._reset_state()
        # startup-of-app semantics: any run row left 'running' belongs to a dead process
        self._mark_interrupted()

    # -- state --------------------------------------------------------------
    def _reset_state(self) -> None:
        self._phase = "idle"
        self._mode: str | None = None
        self._run_id: int | None = None
        self._total = 0
        self._files_total = 0
        self._done = 0
        self._failed = 0
        self._skipped = 0
        self._index_done = 0
        self._index_total = 0
        self._bytes_read = 0
        self._current: str | None = None
        self._ema_duration: float | None = None
        self._rate = 0.0
        self._started_mono: float | None = None
        self._elapsed_final: float | None = None
        self._error: str | None = None
        self._error_kind: str | None = None
        self._error_detail: str | None = None
        self._paused = False
        self._cancel_requested = False

    def _is_active_locked(self) -> bool:
        return self._phase in ("indexing", "analyzing")

    def snapshot(self) -> dict[str, Any]:
        """Thread-safe progress/state snapshot (never touches the database)."""
        with self._lock:
            now = self.monotonic()
            if self._elapsed_final is not None:
                elapsed = self._elapsed_final
            elif self._started_mono is not None:
                elapsed = max(0.0, now - self._started_mono)
            else:
                elapsed = 0.0
            rate = self._rate
            remaining = max(0, self._total - self._done)
            eta = (remaining / rate) if rate > 0 else None
            return {
                "phase": self._phase,
                "mode": self._mode,
                "run_id": self._run_id,
                "total": self._total,
                "files_total": self._files_total,
                "done": self._done,
                "failed": self._failed,
                "skipped": self._skipped,
                "current": self._current,
                "rate_per_s": rate,
                "eta_s": eta,
                "elapsed_s": elapsed,
                "bytes_read": self._bytes_read,
                "error": self._error,
                "error_kind": self._error_kind,
                "error_detail": self._error_detail,
                "model": self.model,
                "prompt_version": self.prompt_version,
                "paused": self._paused,
                "cancel_requested": self._cancel_requested,
                "index_done": self._index_done,
                "index_total": self._index_total,
            }

    # -- DB helper ----------------------------------------------------------
    def _db_call(self, fn, *args, **kwargs):
        """Call a tagsdb function, mapping sqlite lock errors to FileTransferManagerError('db_locked')."""
        try:
            return fn(*args, **kwargs)
        except sqlite3.OperationalError as exc:
            if _is_locked_error(exc):
                raise FileTransferManagerError("db_locked", f"tags database is locked: {exc}", True) from exc
            raise

    def _mark_interrupted(self) -> int:
        return int(self._db_call(tagsdb.mark_interrupted_runs, self.conn) or 0)

    # -- controls -----------------------------------------------------------
    _START_LOCK_TIMEOUT_S = 0.5  # bounds how long start() waits for a held _lock (see below)

    def start(self, mode: str = "new", *, rels: Iterable[str] | None = None, index: bool = False,
              async_: bool = True) -> None:
        """Start a run (see module docstring).

        Never touches the database (``single`` rels are resolved on the worker thread).
        Raises ``ValueError`` for an unknown mode / missing single rels and ``RuntimeError``
        when a run is already in progress — including the tiny window in which the previous
        worker is finishing (finish clears ``_worker`` and sets the idle event atomically
        under the same lock, and this method requires ``_worker is None`` *and* idle set).
        """
        if mode not in MODES:
            raise ValueError(f"unknown tagging mode: {mode!r}")
        rel_list: list[str] | None = None
        if mode == "single":
            if not rels:
                raise ValueError("mode 'single' requires rels")
            rel_list = [_norm_rel(rel) for rel in rels]
            rel_list = [rel for rel in rel_list if rel]
            if not rel_list:
                raise ValueError("mode 'single' requires rels")
        single_rels = self._dedupe_rels(rel_list) if rel_list is not None else None
        # Bounded acquire: the lock is only ever held for microseconds by the worker, except
        # while it publishes the finished state (worker cleared + idle set under this lock) —
        # in that window start() must be rejected, never wait forever.
        if not self._lock.acquire(timeout=self._START_LOCK_TIMEOUT_S):
            raise RuntimeError("a tagging run is already in progress")
        try:
            if self._worker is not None or not self._idle.is_set() or self._is_active_locked():
                raise RuntimeError("a tagging run is already in progress")
            self._reset_state()
            self._mode = mode
            self._cancel_evt = threading.Event()
            self._started_mono = self.monotonic()
            self._phase = "indexing" if index else "analyzing"
            self._idle.clear()
            self._worker = threading.Thread(
                target=self._worker_main, args=(mode, single_rels, bool(index)),
                name="FileTransferManager-Tagger", daemon=True,
            )
            worker = self._worker
        finally:
            self._lock.release()
        if async_:
            worker.start()
        else:
            self._worker_main(mode, single_rels, bool(index))

    @staticmethod
    def _dedupe_rels(rels: list[str]) -> list[str]:
        """Dedupe explicit rels preserving the caller's order (no database access)."""
        ordered: list[str] = []
        seen: set[str] = set()
        for rel in rels:
            if rel not in seen:
                seen.add(rel)
                ordered.append(rel)
        return ordered

    def pause(self) -> bool:
        """Pause between items. Returns False when no run is active."""
        with self._wake:
            if not self._is_active_locked():
                return False
            self._paused = True
            return True

    def resume(self) -> bool:
        """Resume a paused run. Returns False when nothing was paused."""
        with self._wake:
            if not self._paused:
                return False
            self._paused = False
            self._wake.notify_all()
            return True

    def cancel(self) -> bool:
        """Cancel the run (checked between items; the in-flight item finishes). Idempotent."""
        with self._wake:
            if not self._is_active_locked():
                return False
            self._cancel_requested = True
            self._cancel_evt.set()
            self._wake.notify_all()
            return True

    def wait_idle(self, timeout: float | None = None) -> bool:
        """Block until the current run has fully finished (Event barrier). True = idle."""
        return self._idle.wait(timeout)

    def shutdown(self, timeout: float = 5.0) -> bool:
        """Cancel any active run and join the worker thread (for app shutdown).

        ``cancel()`` is honoured between items and once an in-flight backend request returns;
        a worker blocked inside ``ServerManager.ensure_running()`` is NOT interrupted — that
        spawn is bounded by ``ServerManager.start_timeout_s``, so this returns False while the
        daemon worker is still alive and the run finishes 'cancelled' when the spawn returns.
        """
        worker = self._worker
        self.cancel()
        if (worker is not None and worker is not threading.current_thread()
                and worker.ident is not None):
            worker.join(timeout=timeout)
            return not worker.is_alive()
        return True

    # -- worker -------------------------------------------------------------
    def _worker_main(self, mode: str, single_rels: list[str] | None, index: bool) -> None:
        run_id: int | None = None
        final_state = "failed"
        error: str | None = None
        error_kind: str | None = None
        error_detail: str | None = None
        remaining_cancelled = 0
        try:
            self._mark_interrupted()
            options: dict[str, Any] = {"mode": mode, "index": bool(index)}
            if mode == "single":
                options["rels"] = list(single_rels or [])
            run_id = int(self._db_call(
                tagsdb.start_run, self.conn, model=self.model,
                prompt_version=self.prompt_version,
                options_json=json.dumps(options, ensure_ascii=False), total=0,
            ))
            with self._lock:
                self._run_id = run_id

            if index:
                stats = self._run_index_phase()
                with self._lock:
                    self._bytes_read = int(getattr(stats, "bytes_read", 0) or 0)
                    images = int(getattr(stats, "images", 0) or 0)
                    self._index_total = images
                    self._index_done = images
                self._db_call(tagsdb.update_run, self.conn, run_id, bytes_read=self._bytes_read)

            if self._cancel_or_stop():
                final_state = "cancelled"
            else:
                entries = self._build_queue(mode, single_rels)
                total = len(entries)
                files_total = sum(len(entry["files"]) for entry in entries)
                with self._lock:
                    self._total = total
                    self._files_total = files_total
                self._db_call(tagsdb.update_run, self.conn, run_id, total=total)
                if total == 0:
                    final_state = "done"
                else:
                    outcome = self._analyze_queue(run_id, entries)
                    if outcome["kind"] == "cancelled":
                        final_state = "cancelled"
                        remaining_cancelled = int(outcome.get("remaining", 0))
                    elif outcome["kind"] == "failed":
                        final_state = "failed"
                        error = outcome.get("error")
                        error_kind = outcome.get("error_kind")
                        error_detail = outcome.get("detail")
                    else:
                        final_state = "done"
        except FileTransferManagerError as exc:
            final_state = "failed"
            if exc.code == "db_locked":
                error = "tags database is locked"
                error_kind = "db_locked"
                error_detail = exc.detail or str(exc)
            else:
                error = f"{exc.code}: {exc.detail}" if exc.detail else exc.code
                error_kind = exc.code
                error_detail = exc.detail
        except Exception as exc:  # unexpected: fail the run cleanly, never leave it 'running'
            logger.exception("tagging run crashed")
            final_state = "failed"
            error = f"{type(exc).__name__}: {exc}"
            error_kind = "internal"
            error_detail = repr(exc)
        finally:
            try:
                self._finish(run_id, final_state, error, error_kind, error_detail, remaining_cancelled)
            except Exception:  # pragma: no cover - _finish is defensive itself
                logger.exception("tagger finish failed")
                with self._lock:
                    self._phase = final_state
                    self._worker = None
                    self._idle.set()

    def _finish(self, run_id: int | None, final_state: str, error: str | None,
                error_kind: str | None, error_detail: str | None, remaining_cancelled: int) -> None:
        with self._lock:
            now = self.monotonic()
            self._phase = final_state
            self._current = None
            self._elapsed_final = max(0.0, now - self._started_mono) if self._started_mono is not None else 0.0
            self._error = error
            self._error_kind = error_kind
            self._error_detail = error_detail
            self._paused = False
            done, failed, skipped, total = self._done, self._failed, self._skipped, self._total
            cancelled_count = int(remaining_cancelled) if final_state == "cancelled" else 0
        if run_id is not None:
            try:
                self._db_call(tagsdb.update_run, self.conn, int(run_id), done=done, failed=failed,
                              skipped=skipped, total=total, cancelled=cancelled_count)
                self._db_call(tagsdb.finish_run, self.conn, int(run_id), final_state)
            except Exception as exc:
                logger.warning("could not persist tag_run finish (run %s): %s", run_id, exc)
            # history only for a run that has a tag_run row (never a run_id=None history row)
            self._record_history(final_state, error, cancelled_count)
        # clear _worker and publish "idle" atomically under the same lock, so a concurrent
        # start() can never slip between them and see a stale idle set from this run
        with self._lock:
            self._worker = None
            self._idle.set()

    def _record_history(self, state: str, error: str | None, cancelled_count: int) -> None:
        hook = self.history
        if hook is None:
            return
        with self._lock:
            done, failed, skipped, total = self._done, self._failed, self._skipped, self._total
            files_total = self._files_total
            elapsed = round(self._elapsed_final or 0.0, 3)
            rate = self._rate
            run_id = self._run_id
            mode = self._mode
        ok = max(0, done - failed - skipped)
        images = f"{ok} image{'' if ok == 1 else 's'}"
        if state == "done":
            head = f"Tagged {images} ({total} unique)"
        elif state == "cancelled":
            head = f"Tagging cancelled after {images} ({total} unique)"
        else:
            head = f"Tagging stopped ({error or 'failed'}) after {images} ({total} unique)"
        parts = [head, f"{rate:.2f} img/s", f"{failed} failed"]
        if skipped:
            parts.append(f"{skipped} skipped")
        detail: dict[str, Any] = {
            "run_id": run_id, "mode": mode, "model": self.model,
            "prompt_version": self.prompt_version, "total": total, "files_total": files_total,
            "done": done, "ok": ok, "skipped": skipped, "failed": failed,
            "cancelled": int(cancelled_count), "elapsed_s": elapsed, "state": state,
        }
        if error:
            detail["error"] = error
        try:
            if callable(hook):
                hook("tags.run", " · ".join(parts), detail)
        except Exception:
            logger.exception("history hook raised")

    # -- index phase --------------------------------------------------------
    def _run_index_phase(self):
        def progress(done: int, total: int) -> None:
            with self._lock:
                self._index_done = int(done)
                self._index_total = int(total)

        return self._db_call(
            self.indexer, self.conn, self.dest_dir,
            progress=progress, cancel=self._cancel_evt, **self.index_kwargs,
        )

    # -- queue building -----------------------------------------------------
    def _build_queue(self, mode: str, single_rels: list[str] | None) -> list[dict[str, Any]]:
        if mode == "new":
            entries = self._db_call(tagsdb.files_needing_analysis, self.conn)
            return [self._entry_from_helper(entry) for entry in entries]
        if mode == "failed":
            entries = self._db_call(tagsdb.files_needing_analysis, self.conn, include_failed=True)
            failed_keys = self._failed_keys()
            return [self._entry_from_helper(entry) for entry in entries
                    if (entry["sha256"] or entry["rel"]) in failed_keys]
        if mode == "reanalyze":
            return self._group_rows(self._reanalyze_rows())
        if mode == "single":
            return self._single_queue(single_rels or [])
        raise ValueError(f"unknown tagging mode: {mode!r}")

    @staticmethod
    def _entry_from_helper(entry: dict[str, Any]) -> dict[str, Any]:
        return {"sha256": entry.get("sha256") or "", "rel": entry["rel"],
                "files": list(entry.get("files") or [entry["rel"]])}

    def _failed_keys(self) -> set[str]:
        rows = self._db_call(self.conn.execute, (
            "SELECT rel, sha256 FROM media_file WHERE status='failed' "
            "AND rel NOT IN (SELECT rel FROM tag_skip)"
        )).fetchall()
        return {(row["sha256"] or row["rel"]) for row in rows}

    def _reanalyze_rows(self) -> list[sqlite3.Row]:
        """Every eligible non-gone row (analysed, stale, failed or new), minus ``tag_skip``."""
        return self._db_call(self.conn.execute, (
            "SELECT m.rel AS rel, m.sha256 AS sha256, m.status AS status FROM media_file m "
            "WHERE m.status IN ('new','analyzed','failed') "
            "AND m.rel NOT IN (SELECT rel FROM tag_skip)"
        )).fetchall()

    def _single_queue(self, rels: list[str]) -> list[dict[str, Any]]:
        """Resolve explicit rels on the worker thread (the only place that reads the DB for
        mode 'single'). Every rel must be indexed; unknown rels raise ``FileTransferManagerError
        ('unknown_rel')`` listing them so the run fails cleanly. ``tag_skip`` / 'gone' /
        'skipped' rows are dropped; rels sharing one sha form one item (rep = first rel in
        the caller's order)."""
        skip_rows = self._db_call(self.conn.execute, "SELECT rel FROM tag_skip").fetchall()
        skipped = {row["rel"] for row in skip_rows}
        entries: list[dict[str, Any]] = []
        by_key: dict[tuple[str, str], dict[str, Any]] = {}
        unknown: list[str] = []
        for rel in rels:
            row = self._db_call(tagsdb.file_row, self.conn, rel)
            if row is None:
                unknown.append(rel)
                continue
            if row["status"] in ("gone", "skipped") or rel in skipped:
                continue
            sha = row["sha256"] or ""
            key = ("sha", sha) if sha else ("rel", rel)
            entry = by_key.get(key)
            if entry is None:
                entry = {"sha256": sha, "rel": rel, "files": []}
                by_key[key] = entry
                entries.append(entry)
            entry["files"].append(rel)
        if unknown:
            raise FileTransferManagerError(
                "unknown_rel", "rel(s) not indexed in tags.db: " + ", ".join(unknown))
        return entries

    def _group_rows(self, rows: Iterable[sqlite3.Row]) -> list[dict[str, Any]]:
        """Group eligible rows by unique content; deterministic rep + order."""
        groups: dict[tuple[str, str], dict[str, Any]] = {}
        order: list[dict[str, Any]] = []
        for row in rows:
            rel = row["rel"]
            sha = row["sha256"] or ""
            key = ("sha", sha) if sha else ("rel", rel)
            group = groups.get(key)
            if group is None:
                group = {"sha256": sha, "files": [], "_priority": {}}
                groups[key] = group
                order.append(group)
            group["files"].append(rel)
            group["_priority"][rel] = _STATUS_PRIORITY.get(row["status"], 3)
        entries: list[dict[str, Any]] = []
        for group in order:
            priority = group["_priority"]
            files = sorted(group["files"], key=lambda rel: (priority.get(rel, 3), _queue_rank(rel), rel))
            entries.append({"sha256": group["sha256"], "rel": files[0], "files": files})
        entries.sort(key=lambda entry: (_queue_rank(entry["rel"]), entry["rel"]))
        return entries

    # -- analyze loop -------------------------------------------------------
    def _cancel_or_stop(self) -> bool:
        return bool(self._cancel_requested or self._cancel_evt.is_set())

    def _pause_or_cancel_wait(self) -> bool:
        """Returns True when the loop must stop; blocks while paused (Condition wait)."""
        with self._wake:
            while True:
                if self._cancel_requested:
                    return True
                if not self._paused:
                    return False
                self._wake.wait()

    def _touch_server(self) -> None:
        mgr = self.server_manager
        if mgr is None:
            return
        touch = getattr(mgr, "touch", None)
        if callable(touch):
            try:
                touch()
            except Exception:
                logger.debug("server_manager.touch() failed", exc_info=True)

    def _abs_path(self, rel: str) -> str:
        return str(self.dest_dir / rel)

    def _analyze_queue(self, run_id: int, entries: list[dict[str, Any]]) -> dict[str, Any]:
        mgr = self.server_manager
        if mgr is not None:
            cancelled = {"kind": "cancelled", "remaining": len(entries)}
            try:
                mgr.ensure_running()
            except VlmUnavailable as exc:
                if self._cancel_or_stop():
                    return cancelled  # cancel during a blocking spawn wins over model_unavailable
                return {"kind": "failed", "error": "model_unavailable", "error_kind": "model_unavailable",
                        "detail": f"{exc.kind}: {exc.detail}"}
            except Exception as exc:
                if self._cancel_or_stop():
                    return cancelled
                return {"kind": "failed", "error": "model_unavailable", "error_kind": "model_unavailable",
                        "detail": f"{type(exc).__name__}: {exc}"}
            if self._cancel_or_stop():
                return cancelled
        paths = [self._abs_path(entry["rel"]) for entry in entries]
        prefetcher = _PreviewPrefetcher(paths, self.preview_fn, self.max_image_px, self._cancel_evt)
        try:
            prefetcher.start()
            for index, entry in enumerate(entries):
                if self._pause_or_cancel_wait():
                    return {"kind": "cancelled", "remaining": len(entries) - index}
                try:
                    outcome = self._process_item(run_id, entry, prefetcher, index, paths[index])
                except FileTransferManagerError as exc:
                    if exc.code == "db_locked":
                        return {"kind": "failed", "error": "tags database is locked",
                                "error_kind": "db_locked", "detail": exc.detail}
                    raise
                if outcome["kind"] == "unavailable":
                    return {"kind": "failed", "error": "model_unavailable", "error_kind": "model_unavailable",
                            "detail": outcome.get("detail")}
            return {"kind": "done"}
        finally:
            prefetcher.close()

    def _process_item(self, run_id: int, entry: dict[str, Any], prefetcher: _PreviewPrefetcher,
                      index: int, path: str) -> dict[str, Any]:
        rel = entry["rel"]
        sha = entry["sha256"]
        with self._lock:
            self._current = rel
        self._touch_server()
        item_start = self.monotonic()
        try:
            jpeg, _size = prefetcher.take(index, path)
        except PreviewError as exc:
            self._mark_invalid_files(entry)
            duration = max(0.0, self.monotonic() - item_start)
            self._record_outcome(duration, skipped=True)
            self._update_run_progress(run_id)
            self._emit_item(rel, sha, "skipped", duration, error="invalid_image", detail=str(exc))
            return {"kind": "skipped"}

        if not sha:
            # A queued file without a content hash cannot be stored in content_analysis.
            try:
                self._db_call(tagsdb.set_file_status, self.conn, rel, "failed", reason="missing_sha")
            except KeyError:
                pass
            duration = max(0.0, self.monotonic() - item_start)
            self._record_outcome(duration, failed=True)
            self._update_run_progress(run_id)
            self._emit_item(rel, sha, "failed", duration, error="missing_sha")
            return {"kind": "failed_item"}

        meta = {"rel": rel, "sha256": sha}
        text, error_code, unavailable = self._call_backend(jpeg, meta)
        if unavailable is not None:
            with self._lock:
                self._current = None
            return {"kind": "unavailable", "detail": f"{unavailable.kind}: {unavailable.detail}"}

        if error_code is None:
            analysis, parse_error, unavailable = self._parse_with_repair(text, jpeg, rel, meta)
            if unavailable is not None:
                with self._lock:
                    self._current = None
                return {"kind": "unavailable", "detail": f"{unavailable.kind}: {unavailable.detail}"}
            if analysis is None:
                error_code = parse_error or "invalid_json"

        if error_code is not None:
            duration = max(0.0, self.monotonic() - item_start)
            elapsed_ms = int(round(duration * 1000))
            self._db_call(
                tagsdb.save_analysis, self.conn, sha, None, model=self.model,
                model_digest=self.model_digest, prompt_version=self.prompt_version,
                input_px=self.max_image_px, elapsed_ms=elapsed_ms, status="failed",
                error=error_code,
            )
            duration = max(0.0, self.monotonic() - item_start)
            self._record_outcome(duration, failed=True)
            self._update_run_progress(run_id)
            self._emit_item(rel, sha, "failed", duration, error=error_code)
            return {"kind": "failed_item"}

        elapsed_ms = int(round(max(0.0, self.monotonic() - item_start) * 1000))
        self._db_call(
            tagsdb.save_analysis, self.conn, sha, analysis, model=self.model,
            model_digest=self.model_digest, prompt_version=self.prompt_version,
            input_px=self.max_image_px, elapsed_ms=elapsed_ms, status="ok",
        )
        duration = max(0.0, self.monotonic() - item_start)
        self._record_outcome(duration, failed=False, skipped=False)
        self._update_run_progress(run_id)
        self._emit_item(rel, sha, "ok", duration, category=analysis.category)
        return {"kind": "ok"}

    # -- backend calls ------------------------------------------------------
    def _call_backend(self, jpeg: bytes, meta: dict[str, Any]):
        """Analyze with one retry. Returns ``(text, error_code, unavailable_exc)``."""
        try:
            text = self.backend.analyze(jpeg, meta=meta)
            self._touch_server()
            return text, None, None
        except VlmUnavailable as exc:
            if self.server_manager is None:
                return None, None, exc
            # one restart attempt through the ServerManager, then one retry of the request
            try:
                self.server_manager.ensure_running()
            except VlmUnavailable as again:
                return None, None, again
            except Exception as exc2:
                return None, None, VlmUnavailable("spawn_failed", f"{type(exc2).__name__}: {exc2}")
            try:
                text = self.backend.analyze(jpeg, meta=meta)
                self._touch_server()
                return text, None, None
            except VlmUnavailable as again:
                return None, None, again
            except VlmError as exc2:
                return None, self._error_code(exc2, exc2), None
            except Exception as exc2:
                return None, f"error_{type(exc2).__name__}", None
        except VlmError as first:
            try:
                text = self.backend.analyze(jpeg, meta=meta)
                self._touch_server()
                return text, None, None
            except VlmUnavailable as again:
                return None, None, again
            except VlmError as second:
                return None, self._error_code(second, first), None
            except Exception as second:
                return None, f"error_{type(second).__name__}", None
        except Exception as exc:
            return None, f"error_{type(exc).__name__}", None

    @staticmethod
    def _error_code(exc: VlmError, _first: VlmError | None = None) -> str:
        kind = getattr(exc, "kind", None) or "error"
        if kind == "http":
            status = getattr(exc, "status", None)
            return f"http_{status}" if status else "http"
        if kind in ("timeout", "bad_response"):
            return kind
        return str(kind)

    def _parse_with_repair(self, text: str, jpeg: bytes, rel: str, meta: dict[str, Any]):
        """Parse the reply; on ``AnalysisError`` send ONE repair message. Returns
        ``(analysis, error_code, unavailable_exc)``."""
        try:
            return self._parse_text(text, rel), None, None
        except AnalysisError as first:
            first_error = first.code
        messages = build_messages(data_uri(jpeg)) + [
            {"role": "assistant", "content": "" if text is None else str(text)},
            {"role": "user", "content": REPAIR_PROMPT},
        ]
        try:
            repaired = self.backend.analyze_messages(messages, meta={**meta, "repair": True})
        except VlmUnavailable as exc:
            return None, None, exc
        except VlmError as exc:
            return None, self._error_code(exc), None
        except Exception:
            return None, first_error, None
        try:
            return self._parse_text(repaired, rel), None, None
        except AnalysisError as second:
            return None, second.code, None

    @staticmethod
    def _parse_text(text: str, rel: str) -> Analysis:
        analysis = parse_analysis(text)
        if analysis.category == "other":
            hinted = path_hint(rel, analysis.category)
            if hinted != analysis.category:
                analysis = replace(analysis, category=hinted)
        return analysis

    # -- bookkeeping --------------------------------------------------------
    def _mark_invalid_files(self, entry: dict[str, Any]) -> None:
        """Every non-gone file of this content becomes ``skipped`` / ``invalid_image``."""
        sha = entry["sha256"]
        if sha:
            rows = self._db_call(self.conn.execute, (
                "SELECT rel FROM media_file WHERE sha256=? AND status != 'gone' ORDER BY rel"
            ), (sha,)).fetchall()
            rels = [row["rel"] for row in rows]
        else:
            rels = [entry["rel"]]
        for rel in rels:
            try:
                self._db_call(tagsdb.set_file_status, self.conn, rel, "skipped", reason="invalid_image")
            except KeyError:
                continue

    def _record_outcome(self, duration: float, *, failed: bool = False, skipped: bool = False) -> None:
        with self._lock:
            self._done += 1
            if failed:
                self._failed += 1
            if skipped:
                self._skipped += 1
            value = max(1e-6, float(duration))
            if self._ema_duration is None:
                self._ema_duration = value
            else:
                self._ema_duration = _EMA_ALPHA * value + (1.0 - _EMA_ALPHA) * self._ema_duration
            self._rate = (1.0 / self._ema_duration) if self._ema_duration > 0 else 0.0

    def _update_run_progress(self, run_id: int) -> None:
        """Per-item ``update_run`` write — best effort.

        A locked database is logged and skipped so a run whose item analysis was already
        committed is not turned into a failed run; the final update in ``_finish`` writes the
        true counts. Any other database error still propagates.
        """
        with self._lock:
            done, failed, skipped = self._done, self._failed, self._skipped
        try:
            self._db_call(tagsdb.update_run, self.conn, run_id, done=done, failed=failed, skipped=skipped)
        except FileTransferManagerError as exc:
            if exc.code != "db_locked":
                raise
            logger.warning("could not write tag_run progress (run %s): %s", run_id, exc)

    def _emit_item(self, rel: str, sha: str, status: str, duration: float, *,
                   category: str | None = None, error: str | None = None,
                   detail: str | None = None) -> None:
        callback = self.on_item
        if callback is None:
            return
        try:
            at = self.now_fn()
        except Exception:
            at = None
        event: dict[str, Any] = {
            "rel": rel, "sha256": sha, "status": status,
            "duration_s": round(float(duration), 4), "category": category, "error": error,
            "detail": detail, "at": at,
        }
        try:
            callback(event)
        except Exception:
            logger.exception("on_item callback raised")

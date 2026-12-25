"""Qt-free sync service: scan -> plan -> preview/run, with CLI-identical counters, manifest CSV
and summary lines (Sync-PhoneMedia.ps1 parity, plan Phase 5 / §3 item 4 / E15/E16/E19).

All rules/planning live in ``core.rules`` / ``core.planner``; this module only orchestrates:
  * ``scan_and_plan`` / ``preview``: fresh ``inventory.scan_phone`` + ``planner.plan`` over the
    destination walk; preview writes only the manifest under ``state_dir`` (never copies, never
    touches the destination).
  * ``run``: enqueue the plan's to-copy items into the shared ``TransferService`` and monitor
    them to completion; writes manifest + history row + CLI-shaped summary line.
  * ``resume_pending``: monitor phone->PC jobs already in the jobstore (requeued by
    ``jobstore.recover`` at startup) without duplicating any enqueue, then rebuild the manifest
    from the persisted inventory plus the job outcomes.

Phases: idle -> scanning -> planning -> (idle with a fresh plan | done for preview)
        -> running -> done | cancelled | failed.
"""
from __future__ import annotations

import csv
import json
import logging
import os
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Callable

from filetransfermanager.core import inventory as inventory_mod
from filetransfermanager.core import jobstore, planner
from filetransfermanager.core.errors import FileTransferManagerError
from filetransfermanager.core.rules import build_dest_index, is_staging_rel
from filetransfermanager.core.models import PlanResult

logger = logging.getLogger(__name__)

GB = 1_000_000_000
PREVIEW_LIMIT = 500
STAGING_DIR = ".filetransfermanager-tmp"
MANIFEST_HEADER = ("path", "size", "modified", "status")
_TERMINAL = ("done", "failed", "cancelled", "skip_present")
_CANCELLABLE = ("queued", "running", "verifying", "paused", "waiting_device")
_ONE_GB = 1 << 30


def _norm_rel_key(rel: str) -> str:
    import unicodedata

    return unicodedata.normalize("NFC", str(rel).replace("/", "\\")).strip("\\").casefold()


def friendly_error(exc: BaseException) -> tuple[str, str]:
    """Map an exception to (code, plain-language message) — never a traceback."""
    if isinstance(exc, FileTransferManagerError):
        code = exc.code or "error"
        detail = exc.detail or ""
    else:
        code = "error"
        detail = str(exc)
    messages = {
        "device_gone": "Phone disconnected - connect USB, choose File transfer, and unlock the phone.",
        "device_locked": "Phone is locked - unlock the screen and allow file access.",
        "device_ambiguous": "More than one phone is connected - connect only the target phone.",
        "cancelled": "Cancelled.",
        "disc_full": "Disk full.",
        "disk_full": "Not enough free disk space for the remaining files.",
    }
    if code in messages:
        return code, messages[code]
    if code == "not_found":
        return code, f"Phone folder not found: {detail}"
    if code == "unsupported":
        return code, "The phone does not support this action."
    if code == "db_locked":
        return code, "The state database is busy - close other FileTransferManager windows and retry."
    if code == "db_corrupt":
        return code, "The state database was corrupt and has been reset - run Scan phone again."
    return code, f"{code}: {detail}" if detail else code


def format_scan_line(seconds: float, folders: int, wanted: int, present: int, to_copy: int,
                     needed_bytes: int) -> str:
    """CLI log line (Sync-PhoneMedia.ps1 line ~652): identical shape, no timestamp."""
    return (f"--- scan done in {seconds:.0f}s | folders={folders} wanted={wanted} "
            f"present={present} toCopy={to_copy} ({needed_bytes / GB:.2f} GB)")


def format_done_line(seconds: float, wanted: int, present: int, verb: str, count: int,
                     duplicate: int, failed: int, deferred: int) -> str:
    """CLI log line (Sync-PhoneMedia.ps1 line ~747): identical shape, no timestamp."""
    return (f"=== Done in {seconds:.0f}s | on phone (wanted)={wanted} | already present={present} "
            f"| {verb}={count} | duplicate-skipped={duplicate} | failed={failed} "
            f"| deferred={deferred}")


def write_manifest(path: str | os.PathLike[str], rows) -> Path:
    """Atomic CSV write matching the CLI Export-Csv format: UTF-8 BOM, CRLF, every field quoted.

    rows: iterable of (path, size, modified, status).
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + f".tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    try:
        with tmp.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
            writer.writerow(list(MANIFEST_HEADER))
            for rel, size, modified, status in rows:
                writer.writerow([rel, int(size), "" if modified is None else str(modified), status])
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
    return target


class _CountingProvider:
    """Proxy counting how many folders (list_dir calls) the inventory scan has visited."""

    def __init__(self, provider) -> None:
        object.__setattr__(self, "_provider", provider)
        object.__setattr__(self, "_lock", threading.Lock())
        object.__setattr__(self, "folders", 0)

    def list_dir(self, rel):
        with self._lock:
            self.folders += 1  # type: ignore[attr-defined]
        return self._provider.list_dir(rel)

    def __getattr__(self, name):
        return getattr(self._provider, name)


class SyncService:
    """Owns the scan/plan/run state machine for one device. Thread-safe status snapshots."""

    def __init__(self, provider, inventory_conn, jobstore_conn, transfer, settings, state_dir,
                 *, history: Callable[[str, str, object], object] | None = None,
                 on_status: Callable[[dict], None] | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 wait_sleep: Callable[[float], None] = time.sleep,
                 manifest_name: str = "phone_manifest.csv") -> None:
        self.provider = provider
        self.inventory_conn = inventory_conn
        self.jobstore_conn = jobstore_conn
        self.transfer = transfer
        self.settings = settings
        self.state_dir = Path(state_dir)
        self.manifest_path = self.state_dir / manifest_name
        self.device = settings.device
        self.dest_dir = settings.dest_dir_for(self.device)
        self.history = history
        self.on_status = on_status
        self.clock = clock
        self.wait_sleep = wait_sleep
        self._lock = threading.RLock()
        self._cancel_event: threading.Event | None = None
        self._plan_result: PlanResult | None = None
        self._plan_subpath: str | None = None
        self._mtime_by_rel: dict[str, str] = {}
        self._status = self._initial_status()

    # -- status helpers -----------------------------------------------------------------
    def _initial_status(self) -> dict:
        return {
            "phase": "idle",
            "mode": None,
            "scan_subpath": None,
            "scan": {"folders": 0, "items": 0, "folders_scanned": 0, "walked_folders": 0,
                     "scan_id": None, "files": 0, "unreadable": 0, "cls_counts": {}},
            "plan": None,
            "to_copy": [],
            "to_copy_total": 0,
            "folders_to_create": 0,
            "run": {"total": 0, "copied": 0, "skipped": 0, "failed": 0, "cancelled": 0,
                    "deferred": 0, "processed": 0, "bytes_done": 0, "bytes_total": 0},
            "speed_bps": 0.0,
            "eta_seconds": None,
            "current": "",
            "summary": "",
            "scan_line": "",
            "error": None,
            "error_code": None,
            "elapsed_s": 0.0,
            "waiting_device": None,
            "paused": False,
            "dest_dir": str(self.dest_dir),
            "manifest_path": str(self.manifest_path),
            "device": self.device,
            "job_ids": [],
            "started": "",
            "finished": "",
            "resumed": False,
        }

    @staticmethod
    def _copy_status(status: dict) -> dict:
        out = dict(status)
        for key in ("scan", "run"):
            out[key] = dict(status[key])
        if status.get("plan") is not None:
            plan = dict(status["plan"])
            plan["filtered_out_by_reason"] = dict(plan.get("filtered_out_by_reason") or {})
            out["plan"] = plan
        out["to_copy"] = [dict(item) for item in status.get("to_copy", [])]
        out["job_ids"] = list(status.get("job_ids", []))
        return out

    def status(self) -> dict:
        with self._lock:
            return self._copy_status(self._status)

    def _update(self, **changes) -> None:
        with self._lock:
            self._status.update(changes)
            snapshot = self._copy_status(self._status)
        self._emit(snapshot)

    def _emit(self, snapshot: dict) -> None:
        cb = self.on_status
        if cb is None:
            return
        try:
            cb(snapshot)
        except Exception:  # noqa: BLE001 - a UI callback must never break a sync
            logger.exception("sync status callback raised")

    def _history(self, kind: str, summary: str, detail=None) -> None:
        hook = self.history
        if hook is None:
            return
        try:
            hook(kind, summary, detail)
        except Exception:  # noqa: BLE001
            logger.exception("sync history hook raised")

    def _set_cancel_source(self, cancel) -> threading.Event:
        """Accept None, a threading.Event, or a callable-free truthy flag; always store an Event
        we can also set from `cancel()`."""
        if isinstance(cancel, threading.Event):
            event = cancel
        else:
            event = threading.Event()
            if cancel is not None:
                if getattr(cancel, "is_set", None) and cancel.is_set():
                    event.set()
                elif not callable(cancel) and bool(cancel):
                    event.set()
        with self._lock:
            self._cancel_event = event
        return event

    def cancel(self) -> None:
        """Ask the active scan/run to stop (between items and mid-file via TransferService)."""
        with self._lock:
            event = self._cancel_event
        if event is not None:
            event.set()

    # -- scan ---------------------------------------------------------------------------
    def _load_scan_rows(self):
        conn = self.inventory_conn
        row = conn.execute("SELECT * FROM scan_run ORDER BY id DESC LIMIT 1").fetchone()
        if row is None:
            return None, [], {}
        scan = dict(row) if not isinstance(row, dict) else row
        rows = conn.execute(
            "SELECT rel, size, is_dir, mtime FROM phone_node ORDER BY parent, name COLLATE NOCASE"
        ).fetchall()
        entries = [(r["rel"], int(r["size"]), int(r["is_dir"]), r["mtime"] or "") for r in rows]
        mtimes = {r["rel"]: (r["mtime"] or "") for r in rows}
        return scan, entries, mtimes

    def _walk_dest(self, dest_dir: Path, skip_rels: set[str] | None = None) -> list[tuple[str, int]]:
        out: list[tuple[str, int]] = []
        if not dest_dir.is_dir():
            return out
        skip = skip_rels or set()
        for dirpath, dirnames, filenames in os.walk(dest_dir):
            dirnames[:] = [d for d in dirnames if d.casefold() != STAGING_DIR]
            for fn in filenames:
                full = Path(dirpath) / fn
                if skip:
                    try:
                        rel = os.path.relpath(full, dest_dir).replace("/", "\\")
                    except ValueError:
                        continue
                    if is_staging_rel(rel) or _norm_rel_key(rel) in skip:
                        continue
                else:
                    rel = os.path.relpath(full, dest_dir).replace("/", "\\")
                try:
                    size = full.stat().st_size
                except OSError:
                    continue
                out.append((rel, int(size)))
        return out

    def _folders_to_create(self, dest_dir: Path, items) -> int:
        parents = set()
        for item in items:
            parent = item.rel.rsplit("\\", 1)[0] if "\\" in item.rel else ""
            if parent:
                parents.add(parent.casefold())
        missing = 0
        for parent in parents:
            parts = parent.split("\\")
            path = dest_dir.joinpath(*parts)
            if not path.is_dir():
                missing += 1
        return missing

    def _plan_from_inventory(self, cancel_event: threading.Event, *, skip_rels: set[str] | None = None):
        """Build entries from the latest scan and run planner.plan against the destination walk."""
        scan, raw_entries, mtimes = self._load_scan_rows()
        if scan is None:
            raise FileTransferManagerError("not_found", "no phone scan available")
        # planner.plan() classifies files; directory rows are never "wanted" (the CLI/TSV
        # parity counts files only), so only file rows are replayed.
        entries = [(rel, size, 0) for rel, size, is_dir, _mtime in raw_entries if not is_dir]
        dest_files = self._walk_dest(self.dest_dir, skip_rels=skip_rels)
        dest_index = build_dest_index(dest_files)
        result = planner.plan(entries, dest_index)
        return scan, raw_entries, mtimes, result

    def scan_and_plan(self, scan_subpath: str | None = None, *, cancel=None,
                      write_preview: bool = False) -> PlanResult | None:
        """Fresh phone scan + plan. Preview mode additionally writes the manifest (only under
        state_dir) and the dry-run Done summary + history row. Never copies anything."""
        with self._lock:
            if self._status["phase"] in ("scanning", "planning", "running"):
                raise RuntimeError("sync is already busy")
        event = self._set_cancel_source(cancel)
        subpath = (scan_subpath or "").replace("/", "\\").strip("\\") or None
        started = self.clock()
        with self._lock:
            self._plan_result = None
            self._plan_subpath = subpath
            self._mtime_by_rel = {}
        self._update(phase="scanning", mode="preview" if write_preview else "scan",
                     scan_subpath=subpath, error=None, error_code=None, summary="",
                     scan_line="", started="", finished="", run=self._initial_status()["run"],
                     plan=None, to_copy=[], to_copy_total=0, folders_to_create=0, job_ids=[],
                     elapsed_s=0.0, speed_bps=0.0, eta_seconds=None, current="",
                     waiting_device=None, paused=False, resumed=False,
                     scan=dict(self._initial_status()["scan"]))

        proxy = _CountingProvider(self.provider)
        last_emit = [self.clock()]

        def progress(done, total):
            now = self.clock()
            if done % 20 != 0 and now - last_emit[0] < 0.1 and total == 0:
                return
            last_emit[0] = now
            with self._lock:
                self._status["scan"]["folders"] = int(proxy.folders)
                self._status["scan"]["items"] = int(done)
                if now - started:
                    self._status["elapsed_s"] = now - started
                snapshot = self._copy_status(self._status)
            self._emit(snapshot)

        try:
            scan_id = inventory_mod.scan_phone(proxy, self.inventory_conn, self.device,
                                               progress=progress, cancel=event,
                                               scan_subpath=subpath)
        except FileTransferManagerError as exc:
            if exc.code == "cancelled" or event.is_set():
                elapsed = self.clock() - started
                with self._lock:
                    scan = dict(self._status["scan"])
                self._update(phase="cancelled", error=None, error_code=None,
                             scan_line="", summary="", elapsed_s=elapsed, finished="cancelled")
                return None
            code, message = friendly_error(exc)
            self._update(phase="failed", error=message, error_code=code,
                         elapsed_s=self.clock() - started)
            raise
        except Exception as exc:  # noqa: BLE001 - convert to typed error for the UI
            if event.is_set():
                self._update(phase="cancelled", error=None, error_code=None,
                             elapsed_s=self.clock() - started)
                return None
            code, message = friendly_error(exc)
            self._update(phase="failed", error=message, error_code=code,
                         elapsed_s=self.clock() - started)
            raise FileTransferManagerError(code, message, True) from exc

        scan_done_at = self.clock()
        scan_seconds = scan_done_at - started
        with self._lock:
            self._status["phase"] = "planning"
            snapshot = self._copy_status(self._status)
        self._emit(snapshot)

        try:
            scan_row, raw_entries, mtimes, result = self._plan_from_inventory(event)
        except Exception as exc:  # noqa: BLE001
            code, message = friendly_error(exc)
            self._update(phase="failed", error=message, error_code=code,
                         elapsed_s=self.clock() - started)
            raise

        # CLI `folders=` counts only folders Walk-Phone actually opens (skipped subtrees are
        # never listed) plus the root folder it starts from.
        folders_scanned = 0
        files_count = 0
        walked_folders = 1
        unreadable = 0
        cls_counts: dict[str, int] = {}
        try:
            rows = self.inventory_conn.execute(
                "SELECT cls, is_dir, COUNT(*) AS n FROM phone_node GROUP BY cls, is_dir"
            ).fetchall()
            for r in rows:
                cls_counts[r["cls"]] = cls_counts.get(r["cls"], 0) + int(r["n"])
                if r["cls"] == "unreadable":
                    unreadable += int(r["n"])
                if int(r["is_dir"]):
                    folders_scanned += int(r["n"])
                    if r["cls"] == "keep":
                        walked_folders += int(r["n"])
                else:
                    files_count += int(r["n"])
        except Exception:  # noqa: BLE001
            logger.debug("could not count scan classes", exc_info=True)

        counters = result.counters
        plan_dict = {
            "wanted": counters.wanted,
            "present": counters.present,
            "duplicate": counters.duplicate,
            "to_copy": counters.to_copy,
            "needed_bytes": counters.needed_bytes,
            "n_variant_skipped": counters.n_variant_skipped,
            "zero_skipped": counters.zero_skipped,
            "filtered_out_by_reason": dict(counters.filtered_out_by_reason),
            "folders_to_create": self._folders_to_create(self.dest_dir, result.items),
        }
        to_copy_items = [it for it in result.items if it.action == "copy"]
        preview = [{"rel": it.rel, "size": int(it.size),
                    "dest": str(self.dest_dir.joinpath(*it.rel.split("\\")))}
                   for it in to_copy_items[:PREVIEW_LIMIT]]
        scan_line = format_scan_line(scan_seconds, walked_folders, counters.wanted,
                                     counters.present, counters.to_copy, counters.needed_bytes)

        with self._lock:
            self._plan_result = result
            self._plan_subpath = subpath
            self._mtime_by_rel = mtimes
            self._status.update({
                "scan": {
                    "folders": int(proxy.folders),
                    "items": len(raw_entries),
                    "folders_scanned": folders_scanned,
                    "walked_folders": walked_folders,
                    "scan_id": int(scan_id),
                    "files": files_count,
                    "unreadable": unreadable,
                    "cls_counts": cls_counts,
                },
                "elapsed_s": self.clock() - started,
                "finished": "",
                "error": None,
                "error_code": None,
            })

        self._update(plan=plan_dict, to_copy=preview, to_copy_total=len(to_copy_items),
                     folders_to_create=plan_dict["folders_to_create"], scan_line=scan_line,
                     elapsed_s=self.clock() - started, phase="idle" if not write_preview else "planning")

        if not write_preview:
            return result

        # ---- preview / dry-run: manifest + summary + history (no copies) ----
        rows_out = self._manifest_rows_for_plan(result, mtimes, job_status=None)
        manifest_error = None
        try:
            write_manifest(self.manifest_path, rows_out)
        except OSError as exc:
            manifest_error = exc
            logger.warning("manifest write failed: %s", exc)
        elapsed = self.clock() - started
        summary = format_done_line(elapsed, counters.wanted, counters.present, "would copy",
                                   counters.to_copy, counters.duplicate, 0, 0)
        error = None
        error_code = None
        if manifest_error is not None:
            error = ("Manifest not updated - file is open in another program? "
                     f"({manifest_error})")
            error_code = "manifest_write"
        self._update(phase="done", mode="preview", summary=summary, elapsed_s=elapsed,
                     finished="preview", error=error, error_code=error_code)
        detail = {
            "mode": "preview", "device": self.device, "dest_dir": str(self.dest_dir),
            "scan_subpath": subpath, "wanted": counters.wanted, "present": counters.present,
            "duplicate": counters.duplicate, "to_copy": counters.to_copy,
            "needed_bytes": counters.needed_bytes, "n_variant_skipped": counters.n_variant_skipped,
            "filtered_out_by_reason": dict(counters.filtered_out_by_reason),
            "folders": walked_folders, "folders_scanned": folders_scanned,
            "elapsed_s": elapsed, "manifest": str(self.manifest_path),
            "manifest_written": manifest_error is None, "scan_line": scan_line,
        }
        self._history("sync.run", summary, detail)
        return result

    def preview(self, scan_subpath: str | None = None, *, cancel=None) -> PlanResult | None:
        """Plan-only / DryRun: scan + plan + manifest under state_dir + Done line; never copies."""
        return self.scan_and_plan(scan_subpath, cancel=cancel, write_preview=True)

    # -- manifest ----------------------------------------------------------------
    def _manifest_rows_for_plan(self, result: PlanResult, mtimes: dict[str, str],
                                job_status: dict[str, str] | None) -> list[tuple]:
        """Rows for every wanted item; job_status maps normalized rel -> manifest status for
        items that were queued/copied in this run."""
        rows = []
        overrides = job_status or {}
        for item in result.items:
            key = _norm_rel_key(item.rel)
            if key in overrides:
                status = overrides[key]
            elif item.action == "skip_present":
                status = "present"
            elif item.action == "skip_duplicate":
                status = "duplicate"
            else:
                status = "pending"
            rows.append((item.rel, int(item.size), mtimes.get(item.rel, ""), status))
        return rows

    @staticmethod
    def _job_outcome(state: str) -> str:
        if state == "done":
            return "copied"
        if state == "skip_present":
            return "present"
        if state == "failed":
            return "failed"
        if state == "cancelled":
            return "deferred"
        return "deferred"

    # -- monitoring jobs ---------------------------------------------------------------
    def _wait_for_jobs(self, job_ids: list[int], sizes: dict[int, int], event: threading.Event,
                       *, clock) -> tuple[dict[int, dict], bool]:
        """Wait until every job in job_ids is terminal (or the run aborted). Updates status
        (run counts, bytes, speed, ETA, current file) as it goes.

        Returns (final_rows_by_id, aborted). Remaining non-terminal jobs are left in the
        jobstore when aborted; cancellation cancels them explicitly."""
        total = len(job_ids)
        bytes_total = sum(int(sizes.get(jid, 0)) for jid in job_ids)
        with self._lock:
            self._status["run"] = {
                "total": total, "copied": 0, "skipped": 0, "failed": 0, "cancelled": 0,
                "deferred": 0, "processed": 0, "bytes_done": 0, "bytes_total": bytes_total,
            }
            self._status["job_ids"] = list(job_ids)
            snapshot = self._copy_status(self._status)
        self._emit(snapshot)

        samples: deque[tuple[float, int]] = deque(maxlen=20)
        cancel_sent = False
        aborted = False
        missing_loops = 0
        while True:
            try:
                snap = self.transfer.snapshot()
            except Exception:  # noqa: BLE001
                snap = {"jobs": (), "waiting_device": None, "paused": False, "aborted": False}
            by_id = {}
            for row in snap.get("jobs", ()) or ():
                try:
                    by_id[int(row["id"])] = row
                except (KeyError, TypeError, ValueError):
                    continue
            ours = [by_id[jid] for jid in job_ids if jid in by_id]
            states = [str(r["state"]) for r in ours]
            counts = {"done": 0, "skip_present": 0, "failed": 0, "cancelled": 0}
            for st in states:
                if st in counts:
                    counts[st] += 1
            processed = sum(counts.values())
            # bytes: completed files count full size; in-flight count their live bytes
            bytes_done = 0
            current = ""
            for row in ours:
                st = str(row["state"])
                size = int(sizes.get(int(row["id"]), int(row.get("size", 0)) or 0))
                if st == "done":
                    bytes_done += size
                elif st in ("running", "verifying"):
                    bytes_done += max(0, int(row.get("bytes", 0) or 0))
                    if not current:
                        current = str(row.get("src", ""))
            now = clock()
            if not samples or samples[-1][1] != bytes_done or now - samples[-1][0] >= 0.05:
                samples.append((now, bytes_done))
            speed = 0.0
            if len(samples) >= 2:
                t1, b1 = samples[0]
                t2, b2 = samples[-1]
                if t2 - t1 > 0:
                    speed = max(0.0, (b2 - b1) / (t2 - t1))
            if speed <= 0:
                try:
                    speed = max(0.0, float(snap.get("speed_bps") or 0.0))
                except (TypeError, ValueError):
                    speed = 0.0
            remaining = max(0, bytes_total - bytes_done)
            eta = remaining / speed if speed > 0 else None
            non_terminal = total - processed
            run = {
                "total": total,
                "copied": counts["done"],
                "skipped": counts["skip_present"],
                "failed": counts["failed"],
                "cancelled": counts["cancelled"],
                "deferred": non_terminal,
                "processed": processed,
                "bytes_done": bytes_done,
                "bytes_total": bytes_total,
            }
            if all(st in _TERMINAL for st in states) and len(ours) == total:
                with self._lock:
                    self._status.update(run=run, speed_bps=speed, eta_seconds=eta if eta is not None else 0.0,
                                        current="", waiting_device=snap.get("waiting_device"),
                                        paused=bool(snap.get("paused")))
                    snapshot = self._copy_status(self._status)
                self._emit(snapshot)
                return by_id, False
            if len(ours) < total:
                missing_loops += 1
                if missing_loops >= 40 and all(st in _TERMINAL for st in states):
                    # Job rows vanished from the jobstore (e.g. cleared externally): stop waiting
                    # and let the missing jobs count as deferred.
                    with self._lock:
                        self._status.update(run=run, speed_bps=speed, eta_seconds=None,
                                            current="", waiting_device=snap.get("waiting_device"),
                                            paused=bool(snap.get("paused")))
                        snapshot = self._copy_status(self._status)
                    self._emit(snapshot)
                    return by_id, False
            else:
                missing_loops = 0

            with self._lock:
                self._status.update(run=run, speed_bps=speed,
                                    eta_seconds=eta if speed > 0 else None,
                                    current=current,
                                    waiting_device=snap.get("waiting_device"),
                                    paused=bool(snap.get("paused")))
                snapshot = self._copy_status(self._status)
            self._emit(snapshot)

            if event.is_set() and not cancel_sent:
                cancel_sent = True
                for row in ours:
                    if str(row["state"]) in _CANCELLABLE:
                        try:
                            self.transfer.cancel_job(int(row["id"]))
                        except Exception:  # noqa: BLE001
                            logger.debug("cancel_job failed", exc_info=True)
            if snap.get("aborted") and not snap.get("waiting_device"):
                aborted = True
                for row in ours:
                    if str(row["state"]) in ("queued", "paused"):
                        try:
                            self.transfer.cancel_job(int(row["id"]))
                        except Exception:  # noqa: BLE001
                            logger.debug("abort-cancel failed", exc_info=True)
                # loop once more to collect the final terminal states

            try:
                self.transfer.wait_idle(0.05)
            except Exception:  # noqa: BLE001
                self.wait_sleep(0.05)

    def _ensure_transfer_started(self) -> None:
        starter = getattr(self.transfer, "start", None)
        if callable(starter):
            try:
                starter()
            except RuntimeError:
                pass

    # -- run ---------------------------------------------------------------------------
    def run(self, *, cancel=None, on_status=None) -> dict:
        """Copy the planned to-copy items through the shared TransferService."""
        with self._lock:
            if self._status["phase"] in ("scanning", "planning", "running"):
                raise RuntimeError("sync is already busy")
            plan_result = self._plan_result
            mtimes = dict(self._mtime_by_rel)
        if plan_result is None:
            raise FileTransferManagerError("not_found", "no plan yet - run Scan phone first")
        event = self._set_cancel_source(cancel)
        started = self.clock()
        items = [it for it in plan_result.items if it.action == "copy"]
        total_bytes = sum(int(it.size) for it in items)
        self._update(phase="running", mode="run", started="", finished="", summary="",
                     error=None, error_code=None, speed_bps=0.0, eta_seconds=None,
                     current="", waiting_device=None, paused=False, elapsed_s=0.0,
                     job_ids=[], resumed=False,
                     run={"total": len(items), "copied": 0, "skipped": 0, "failed": 0,
                          "cancelled": 0, "deferred": 0, "processed": 0, "bytes_done": 0,
                          "bytes_total": total_bytes})
        self._record_started(started)

        if not items:
            return self._finish_run(plan_result, mtimes, {}, started, event, None)

        self._ensure_transfer_started()
        job_ids: list[int] = []
        sizes: dict[int, int] = {}
        for it in items:
            if event.is_set():
                break
            dest = self.dest_dir.joinpath(*it.rel.split("\\"))
            try:
                jid = self.transfer.enqueue_phone_to_pc(it.rel, str(dest), size=int(it.size))
            except Exception as exc:  # noqa: BLE001
                code, message = friendly_error(exc)
                self._update(phase="failed", error=message, error_code=code,
                             elapsed_s=self.clock() - started)
                raise FileTransferManagerError(code, message, True) from exc
            job_ids.append(int(jid))
            sizes[int(jid)] = int(it.size)

        if job_ids:
            final_rows, aborted = self._wait_for_jobs(job_ids, sizes, event, clock=self.clock)
        else:
            final_rows, aborted = {}, False
        outcome = None
        if aborted:
            outcome = ("too_many_failures", "Transfers stopped after repeated failures - check the phone and retry.")
        return self._finish_run(plan_result, mtimes, final_rows, started, event, outcome)

    def _record_started(self, started_clock: float | None = None) -> None:
        from datetime import datetime, timezone

        with self._lock:
            self._status["started"] = datetime.now(timezone.utc).isoformat()

    def _finish_run(self, plan_result: PlanResult, mtimes: dict[str, str],
                    final_rows: dict[int, dict], started: float, event: threading.Event,
                    outcome: tuple[str, str] | None) -> dict:
        """Write manifest + Done line + history; set final phase. Works for run and resume."""
        with self._lock:
            job_ids = list(self._status.get("job_ids") or [])
            resumed = bool(self._status.get("resumed"))
            job_sizes = {}
            for row in final_rows.values():
                try:
                    job_sizes[int(row["id"])] = int(row.get("size", 0) or 0)
                except (KeyError, TypeError, ValueError):
                    pass
        job_status: dict[str, str] = {}
        copied = skipped = failed = cancelled = 0
        copied_bytes = 0
        for jid in job_ids:
            row = final_rows.get(jid)
            state = str(row["state"]) if row is not None else "queued"
            status = self._job_outcome(state)
            if row is not None:
                src_key = _norm_rel_key(row["src"])
                job_status[src_key] = status
            if status == "copied":
                copied += 1
                copied_bytes += job_sizes.get(jid, 0)
            elif status == "present":
                skipped += 1
            elif status == "failed":
                failed += 1
            elif state == "cancelled":
                cancelled += 1
        counters = plan_result.counters
        # Any copy-action item that was never enqueued (e.g. cancel before enqueue finished),
        # whose job row is missing, or whose job did not reach a terminal state counts as
        # deferred (the CLI marks leftover pending rows deferred too).
        deferred = 0
        for it in plan_result.items:
            if it.action != "copy":
                continue
            key = _norm_rel_key(it.rel)
            if key not in job_status or job_status[key] == "deferred":
                deferred += 1
        present_total = counters.present + skipped

        rows = self._manifest_rows_for_plan(plan_result, mtimes, job_status)
        manifest_error = None
        try:
            write_manifest(self.manifest_path, rows)
        except OSError as exc:
            manifest_error = exc
            logger.warning("manifest write failed: %s", exc)

        elapsed = self.clock() - started
        was_cancelled = cancelled > 0 or (event.is_set() and deferred > 0)
        verb = "copied"
        summary = format_done_line(elapsed, counters.wanted, present_total, verb, copied,
                                   counters.duplicate, failed, deferred)
        phase = "done"
        error = None
        error_code = None
        if outcome is not None:
            phase = "failed"
            error_code, error = outcome
        elif was_cancelled:
            phase = "cancelled"
        if manifest_error is not None and error is None:
            error = ("Manifest not updated - file is open in another program? "
                     f"({manifest_error})")
            error_code = "manifest_write"

        with self._lock:
            run = dict(self._status["run"])
            run.update({"copied": copied, "skipped": skipped, "failed": failed,
                        "cancelled": cancelled, "deferred": deferred,
                        "processed": copied + skipped + failed + cancelled,
                        "bytes_done": copied_bytes, "bytes_total": run.get("bytes_total", copied_bytes)})
            self._status["run"] = run
        self._update(phase=phase, summary=summary, elapsed_s=elapsed, error=error,
                     error_code=error_code, current="",
                     finished=("cancelled" if phase == "cancelled" else ("failed" if phase == "failed" else ("resumed" if resumed else "run"))))

        detail = {
            "mode": "resume" if resumed else "run",
            "device": self.device, "dest_dir": str(self.dest_dir),
            "scan_subpath": self._status.get("scan_subpath"),
            "wanted": counters.wanted, "present": present_total,
            "duplicate": counters.duplicate, "copied": copied, "skipped": skipped,
            "failed": failed, "cancelled": cancelled, "deferred": deferred,
            "bytes": copied_bytes, "elapsed_s": elapsed,
            "manifest": str(self.manifest_path), "manifest_written": manifest_error is None,
            "aborted": outcome is not None, "cancelled": phase == "cancelled",
            "job_ids": job_ids, "error": error,
        }
        self._history("sync.run", summary, detail)
        return self.status()

    # -- crash recovery / resume ---------------------------------------------------------
    def resume_pending(self, *, cancel=None) -> dict | None:
        """Resume phone->PC jobs left in the jobstore by a previous run.

        ``jobstore.recover`` (called once in build_context on startup) has already promoted
        complete staging files and requeued interrupted rows. This method:
          * finds queued/running/verifying phone_to_pc jobs (no new enqueue at all, so no
            duplicate jobs and no duplicate destination files);
          * monitors them to completion through the shared TransferService (starting its
            worker if needed);
          * rebuilds the manifest from the persisted inventory (plan replayed with the resumed
            job targets excluded from the destination index, so their status comes from the
            job outcome: done->copied, skip_present->present, failed->failed, else deferred);
          * writes the Done summary line + history row.
        Returns the final status dict, or None when there was nothing to resume."""
        with self._lock:
            if self._status["phase"] in ("scanning", "planning", "running"):
                raise RuntimeError("sync is already busy")
        try:
            snap = self.transfer.snapshot()
        except Exception as exc:  # noqa: BLE001
            logger.debug("transfer snapshot failed", exc_info=True)
            raise FileTransferManagerError("error", str(exc), True)
        pending = [row for row in (snap.get("jobs") or ())
                   if row.get("direction") == "phone_to_pc"
                   and str(row.get("state")) in ("queued", "running", "verifying")]
        if not pending:
            return None
        event = self._set_cancel_source(cancel)
        started = self.clock()
        job_ids = [int(row["id"]) for row in pending]
        sizes = {int(row["id"]): int(row.get("size", 0) or 0) for row in pending}
        job_rels = {_norm_rel_key(row["src"]) for row in pending}

        self._update(phase="running", mode="resume", resumed=True, summary="", error=None,
                     error_code=None, started="", finished="", speed_bps=0.0, eta_seconds=None,
                     current="", waiting_device=None, paused=False, elapsed_s=0.0,
                     job_ids=job_ids, to_copy=[], to_copy_total=0, folders_to_create=0,
                     scan_line="")
        self._record_started(started)
        self._ensure_transfer_started()

        # Build the plan before waiting (dest index excludes the job targets).
        plan_result = None
        mtimes: dict[str, str] = {}
        try:
            _scan, raw_entries, mtimes, plan_result = self._plan_from_inventory(
                event, skip_rels=job_rels)
        except FileTransferManagerError:
            plan_result = None
        if plan_result is not None:
            c = plan_result.counters
            self._update(plan={
                "wanted": c.wanted, "present": c.present, "duplicate": c.duplicate,
                "to_copy": c.to_copy, "needed_bytes": c.needed_bytes,
                "n_variant_skipped": c.n_variant_skipped, "zero_skipped": c.zero_skipped,
                "filtered_out_by_reason": dict(c.filtered_out_by_reason),
                "folders_to_create": 0,
            }, scan_subpath=self._status.get("scan_subpath"))

        final_rows, aborted = self._wait_for_jobs(job_ids, sizes, event, clock=self.clock)
        outcome = None
        if aborted:
            outcome = ("too_many_failures",
                       "Transfers stopped after repeated failures - check the phone and retry.")

        if plan_result is None:
            # No persisted inventory: manifest from the job rows themselves.
            plan_result = self._synthetic_plan_from_jobs(pending, mtimes)
        else:
            self._ensure_job_items_in_plan(plan_result, pending)
        return self._finish_run(plan_result, mtimes, final_rows, started, event, outcome)

    @staticmethod
    def _ensure_job_items_in_plan(plan_result: PlanResult, pending) -> None:
        """Make sure every resumed job has a manifest item (e.g. a job whose file is not in the
        persisted inventory); adds synthetic copy items + keeps the counters additive."""
        from filetransfermanager.core.models import Class, PlanItem

        have = {_norm_rel_key(it.rel) for it in plan_result.items}
        counters = plan_result.counters
        for row in pending:
            rel = str(row["src"])
            key = _norm_rel_key(rel)
            if key in have:
                continue
            size = int(row.get("size", 0) or 0)
            plan_result.items.append(PlanItem(rel=rel, name=rel.rsplit("\\", 1)[-1], size=size,
                                              action="copy", reason="copy", cls=Class.KEEP))
            counters.wanted += 1
            counters.needed += 1
            counters.to_copy += 1
            counters.needed_bytes += size
            have.add(key)

    def _synthetic_plan_from_jobs(self, pending, mtimes: dict[str, str]) -> PlanResult:
        from filetransfermanager.core.models import PlanCounters, PlanItem, Class

        items = []
        for row in pending:
            rel = str(row["src"])
            name = rel.rsplit("\\", 1)[-1]
            items.append(PlanItem(rel=rel, name=name, size=int(row.get("size", 0) or 0),
                                  action="copy", reason="copy", cls=Class.KEEP))
        counters = PlanCounters(wanted=len(items), needed=len(items),
                                needed_bytes=sum(int(row.get("size", 0) or 0) for row in pending),
                                to_copy=len(items))
        return PlanResult(counters=counters, items=items)

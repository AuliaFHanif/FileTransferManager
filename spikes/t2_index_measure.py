#!/usr/bin/env python3
"""T3 measure spike — live READ-ONLY index of the real FileTransferManager mirror into a temp tags.db.

Walks `D:\\Synology-Filtered\\A34 milik Farhan` (never written: images are only opened for
header reads and streamed for sha256) with `services.media_index.index_dest` defaults and
upserts into a throwaway tags.db under the Hermes scratch directory. The same database is
indexed TWICE in one invocation so the second pass shows the incremental fast path
(unchanged rows: no Pillow open, no hash).

Usage (from the repo root):
  .venv/Scripts/python.exe spikes/t2_index_measure.py --fresh
  .venv/Scripts/python.exe spikes/t2_index_measure.py            # incremental re-run on the kept db
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from filetransfermanager.core import tagsdb  # noqa: E402
from filetransfermanager.services import media_index  # noqa: E402

DEFAULT_DEST = r"D:\Synology-Filtered\A34 milik Farhan"
DEFAULT_DB = r"C:\Users\fhani\AppData\Local\hermes\cache\scratch\t2_index.db"
PROGRESS_EVERY = 1000


def _db_files(db_path: Path) -> list[Path]:
    return [db_path, db_path.with_name(db_path.name + "-wal"), db_path.with_name(db_path.name + "-shm")]


def _remove_db(db_path: Path) -> None:
    for path in _db_files(db_path):
        try:
            path.unlink()
        except OSError:
            pass


def _breakdown(conn) -> dict:
    status = {r[0]: r[1] for r in conn.execute(
        "SELECT status, COUNT(*) FROM media_file GROUP BY status ORDER BY status")}
    reasons = {r[0]: r[1] for r in conn.execute(
        "SELECT COALESCE(reason, '') AS reason, COUNT(*) FROM media_file WHERE status='skipped' "
        "GROUP BY reason ORDER BY COUNT(*) DESC")}
    exts = {r[0]: r[1] for r in conn.execute(
        "SELECT ext, COUNT(*) FROM media_file GROUP BY ext ORDER BY COUNT(*) DESC")}
    return {"status": status, "skip_reasons": reasons, "ext": exts}


def _run_once(conn, dest: str, index: int) -> dict:
    events = 0
    last = {"done": 0, "total": 0}

    def progress(done: int, total: int) -> None:
        nonlocal events
        events += 1
        last["done"], last["total"] = done, total
        if done % PROGRESS_EVERY == 0 or done == total:
            print(f"  [run {index}] {done}/{total}", file=sys.stderr, flush=True)

    t0 = time.perf_counter()
    stats = media_index.index_dest(conn, dest, progress=progress)
    wall_s = round(time.perf_counter() - t0, 3)
    return {
        "run": index,
        "stats": stats.to_dict(),
        "wall_s": wall_s,
        "progress_events": events,
        "progress_last": last,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="T3 read-only index measure on the real mirror")
    parser.add_argument("--dest", default=DEFAULT_DEST)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--fresh", action="store_true", help="delete an existing temp db first")
    parser.add_argument("--runs", type=int, default=2)
    parser.add_argument("--out", default="", help="optional path to also write the JSON result")
    args = parser.parse_args(argv)

    dest_path = Path(args.dest)
    db_path = Path(args.db)
    if not dest_path.is_dir():
        print(f"destination mirror not found: {dest_path}", file=sys.stderr)
        return 2
    if args.fresh:
        _remove_db(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    result = {
        "stage": "T3",
        "dest": str(dest_path),
        "db": str(db_path),
        "fresh": bool(args.fresh),
        "started_local": time.strftime("%Y-%m-%d %H:%M:%S"),
        "runs": [],
    }
    conn = tagsdb.connect(db_path)
    try:
        for index in range(1, max(1, args.runs) + 1):
            run = _run_once(conn, str(dest_path), index)
            run["db_bytes"] = sum(p.stat().st_size for p in _db_files(db_path) if p.exists())
            result["runs"].append(run)
        result["counts"] = tagsdb.counts(conn)
        result["db_breakdown"] = _breakdown(conn)
        result["unique_content_total"] = result["runs"][-1]["stats"]["unique_content_total"]
    finally:
        conn.close()

    unique = result["unique_content_total"]
    result["projection"] = {
        "assumed_s_per_image": 1.05,
        "full_run_seconds": round(unique * 1.05, 1),
        "full_run_hours": round(unique * 1.05 / 3600.0, 2),
        "note": "T0 measured median 1.05 s/img (qwen3vl-4b @640 px); excludes preview build (~0.07 s/img)",
    }
    result["db_bytes_final"] = sum(p.stat().st_size for p in _db_files(db_path) if p.exists())
    result["finished_local"] = time.strftime("%Y-%m-%d %H:%M:%S")

    text = json.dumps(result, indent=2, ensure_ascii=False)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_path.with_name(out_path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, out_path)
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())

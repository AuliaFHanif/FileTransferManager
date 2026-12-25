#!/usr/bin/env python3
"""T5 live probe — tag 20 real mirror images with the PRODUCTION tagger + local Qwen3-VL-4B.

Read-only on the mirror: 20 images are chosen deterministically (evenly spaced across the
sorted mirror file list), copied into a temp dir, indexed and tagged through ``TaggerService``
(``LlamaServerBackend`` + ``ServerManager``, same code the app uses) into a temp ``tags.db``.
Prints one JSON object: per-image wall times, median/p90 s/img, valid %, category
distribution, server VRAM peak, total wall time, repair-path check on the live model, and the
cleanup/verification block. Temp artifacts are deleted; the spawned server is always stopped.

Usage (from the repo root):
  .venv/Scripts/python.exe spikes/t5_live_tag_probe.py
  .venv/Scripts/python.exe spikes/t5_live_tag_probe.py --limit 20 --out scratch/t5_live_probe.json
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from filetransfermanager.core import tagsdb  # noqa: E402
from filetransfermanager.core.taxonomy import (  # noqa: E402
    CATEGORY_KEYS,
    PROMPT_VERSION,
    build_messages,
    parse_analysis,
)
from filetransfermanager.services import tagger, vision  # noqa: E402
from filetransfermanager.services.media_index import image_dims, iter_image_files  # noqa: E402
from filetransfermanager.services.tagger import TaggerService  # noqa: E402
from filetransfermanager.services.vision import (  # noqa: E402
    LlamaServerBackend,
    ServerManager,
    data_uri,
    default_vram_probe,
    make_preview,
    port_free,
)

DEFAULT_MIRROR = r"D:\Synology-Filtered\A34 milik Farhan"
DEFAULT_SERVER = r"C:\Users\fhani\llama-cuda\llama-server.exe"
DEFAULT_MODEL_DIR = r"C:\models\vision\qwen3vl-4b"
DEFAULT_OUT = r"C:\Users\fhani\AppData\Local\hermes\cache\scratch\t5_live_probe.json"
MODEL_NAME = "qwen3-vl-4b-instruct"
MAX_PX = 640
MIN_FREE_VRAM_MIB = 4900.0
CANDIDATE_PORTS = (8091, 8092)
CREATE_NO_WINDOW = 0x08000000


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _pct(sorted_values: list[float], fraction: float) -> float | None:
    if not sorted_values:
        return None
    idx = min(len(sorted_values) - 1, int(round(fraction * (len(sorted_values) - 1))))
    return round(sorted_values[idx], 3)


def vram_used_mib() -> float | None:
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        vals = [float(x.strip()) for x in out.stdout.splitlines() if x.strip().replace(".", "", 1).isdigit()]
        return max(vals) if vals else None
    except Exception:
        return None


def pick_samples(mirror: Path, limit: int) -> list[tuple[str, str, int]]:
    """Evenly spaced deterministic spread over the mirror's eligible images (read-only)."""
    candidates: list[tuple[str, str, int]] = []
    for rel, full in iter_image_files(mirror):
        try:
            size = os.path.getsize(full)
        except OSError:
            continue
        if size >= 16 * 1024:
            candidates.append((rel, full, size))
    if not candidates:
        return []
    n = len(candidates)
    if n <= limit:
        indexes = list(range(n))
    elif limit <= 1:
        indexes = [0]
    else:
        indexes = sorted({int(round(i * (n - 1) / (limit - 1))) for i in range(limit)})
    samples: list[tuple[str, str, int]] = []
    for index in indexes:
        rel, full, size = candidates[index]
        try:
            width, height = image_dims(full)
        except Exception:
            continue
        if width < 64 or height < 64:
            continue
        samples.append((rel, full, size))
    return samples


class TimingBackend:
    """Wraps the real HTTP backend and records per-request wall times."""

    def __init__(self, inner):
        self.inner = inner
        self.http_times: list[float] = []

    def analyze(self, image_jpeg: bytes, *, meta=None) -> str:
        started = time.perf_counter()
        try:
            return self.inner.analyze(image_jpeg, meta=meta)
        finally:
            self.http_times.append(time.perf_counter() - started)

    def analyze_messages(self, messages, *, meta=None) -> str:
        started = time.perf_counter()
        try:
            return self.inner.analyze_messages(messages, meta=meta)
        finally:
            self.http_times.append(time.perf_counter() - started)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="T5 live tagging probe (20 real images)")
    parser.add_argument("--mirror", default=DEFAULT_MIRROR)
    parser.add_argument("--server", default=DEFAULT_SERVER)
    parser.add_argument("--model-dir", default=DEFAULT_MODEL_DIR)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--out", default=DEFAULT_OUT)
    parser.add_argument("--keep", action="store_true", help="keep the temp dir (debugging)")
    args = parser.parse_args(argv)

    mirror = Path(args.mirror)
    server_exe = Path(args.server)
    model_path = Path(args.model_dir) / "model.gguf"
    mmproj_path = Path(args.model_dir) / "mmproj.gguf"
    free_before = default_vram_probe()
    baseline_used = vram_used_mib()

    result: dict = {
        "meta": {
            "stage": "T5",
            "started_utc": _utcnow(),
            "mirror": str(mirror),
            "server_exe": str(server_exe),
            "model_dir": str(Path(args.model_dir)),
            "model": MODEL_NAME,
            "prompt_version": PROMPT_VERSION,
            "max_image_px": MAX_PX,
            "limit": args.limit,
            "free_vram_before_mib": free_before,
            "vram_used_baseline_mib": baseline_used,
        },
        "status": "starting",
    }

    def emit(status: str, exit_code: int = 0) -> int:
        result["status"] = status
        result["meta"]["finished_utc"] = _utcnow()
        text = json.dumps(result, indent=2, ensure_ascii=False)
        print(text, flush=True)
        try:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(text + "\n", encoding="utf-8")
        except OSError as exc:  # pragma: no cover - best effort
            print(f"could not write {args.out}: {exc}", file=sys.stderr)
        return exit_code

    # --- precondition skips -------------------------------------------------
    missing = [str(p) for p in (server_exe, model_path, mmproj_path) if not p.is_file()]
    if missing:
        result["reason"] = "missing vision runtime file(s): " + ", ".join(missing)
        return emit("skipped")
    if free_before is not None and free_before < MIN_FREE_VRAM_MIB:
        result["reason"] = (
            f"free VRAM {free_before:.0f} MiB < required {MIN_FREE_VRAM_MIB:.0f} MiB"
            " (another GPU app such as the 11434 text server may be holding it; not touched)"
        )
        return emit("skipped")
    port = next((p for p in CANDIDATE_PORTS if port_free(p)), None)
    if port is None:
        result["reason"] = "ports 8091 and 8092 are both in use by other processes"
        return emit("skipped")
    if not mirror.is_dir():
        result["reason"] = f"mirror not found: {mirror}"
        return emit("skipped")
    result["meta"]["port"] = port

    samples = pick_samples(mirror, max(1, int(args.limit)))
    if not samples:
        result["reason"] = "no eligible mirror images found"
        return emit("skipped")
    result["meta"]["samples"] = len(samples)

    scratch = os.environ.get("TMPDIR") or os.environ.get("TEMP") or None
    tmpdir = Path(tempfile.mkdtemp(prefix="t5_live_probe_", dir=scratch))
    images_dir = tmpdir / "images"
    mirror_before: dict[str, tuple[int, int]] = {}
    manager: ServerManager | None = None
    conn = None
    cleanup: dict = {"temp_dir": str(tmpdir), "temp_removed": False}
    try:
        # copy read-only from the mirror and remember size+mtime to prove it was not written
        for rel, full, _size in samples:
            dst = images_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(full, dst)
            st = os.stat(full)
            mirror_before[full] = (int(st.st_size), int(st.st_mtime_ns))

        conn = tagsdb.connect(tmpdir / "tags.db")
        manager = ServerManager(
            str(server_exe), str(model_path), str(mmproj_path), port=port, ngl=99, ctx=4096,
            host="127.0.0.1", log_path=str(tmpdir / "logs" / "vlm-server.log"),
            pid_path=str(tmpdir / "vlm-server.pid"), idle_unload_s=600,
            min_free_vram_mib=MIN_FREE_VRAM_MIB, start_timeout_s=180,
        )
        raw_backend = LlamaServerBackend(f"http://127.0.0.1:{port}", timeout_s=120)
        backend = TimingBackend(raw_backend)

        preview_times: list[float] = []

        def timed_preview(path: str, max_px: int):
            started = time.perf_counter()
            try:
                return make_preview(path, max_px)
            finally:
                preview_times.append(time.perf_counter() - started)

        items: list[dict] = []
        history_rows: list[tuple] = []
        service = TaggerService(
            conn, images_dir, backend, server_manager=manager, model=MODEL_NAME,
            max_image_px=MAX_PX, preview_fn=timed_preview, on_item=items.append,
            history=lambda kind, summary, detail: history_rows.append((kind, summary, detail)),
        )

        vram_samples: list[float] = []
        stop_sampler = threading.Event()

        def sample_vram() -> None:
            while not stop_sampler.is_set():
                value = vram_used_mib()
                if value is not None:
                    vram_samples.append(value)
                stop_sampler.wait(0.5)

        sampler = threading.Thread(target=sample_vram, name="t5-probe-vram", daemon=True)
        sampler.start()
        started = time.perf_counter()
        service.start("new", index=True)
        finished = service.wait_idle(max(120.0, len(samples) * 60.0))
        wall_s = time.perf_counter() - started
        stop_sampler.set()
        sampler.join(timeout=5.0)
        peak_now = vram_used_mib()
        if peak_now is not None:
            vram_samples.append(peak_now)
        snap = service.snapshot()
        result["snapshot"] = snap
        result["wall_s"] = round(wall_s, 3)
        result["history"] = [{"kind": k, "summary": s, "detail": d} for k, s, d in history_rows]
        if not finished:
            raise RuntimeError(f"run did not finish in time: {snap}")

        # ---- metrics ------------------------------------------------------
        item_times = sorted(float(it["duration_s"]) for it in items)
        ok_items = [it for it in items if it["status"] == "ok"]
        n_items = len(items)
        result["per_image"] = [
            {
                "rel": it["rel"],
                "status": it["status"],
                "item_s": round(float(it["duration_s"]), 3),
                "category": it["category"],
                "error": it["error"],
            }
            for it in items
        ]
        result["timing_s"] = {
            "item_median": _pct(item_times, 0.5),
            "item_p90": _pct(item_times, 0.9),
            "item_mean": round(statistics.fmean(item_times), 3) if item_times else None,
            "item_min": round(item_times[0], 3) if item_times else None,
            "item_max": round(item_times[-1], 3) if item_times else None,
            "wall_per_image": round(wall_s / n_items, 3) if n_items else None,
            "http_median": _pct(sorted(backend.http_times), 0.5),
            "http_p90": _pct(sorted(backend.http_times), 0.9),
            "preview_median": _pct(sorted(preview_times), 0.5),
            "preview_p90": _pct(sorted(preview_times), 0.9),
            "note": "item_s = per-item end-to-end (preview wait + HTTP + parse + DB save); "
                    "wall_per_image = total wall (incl. index + server load + preview overlap) / n; "
                    "previews are prefetched while the model generates",
        }
        result["valid"] = {
            "n": n_items,
            "ok": len(ok_items),
            "failed": snap.get("failed", 0),
            "skipped": snap.get("skipped", 0),
            "valid_pct": round(100.0 * len(ok_items) / n_items, 1) if n_items else 0.0,
        }
        result["category_distribution"] = dict(
            Counter(it["category"] for it in ok_items if it["category"]).most_common()
        )
        valid_categories = all(it["category"] in CATEGORY_KEYS for it in ok_items)
        result["categories_valid"] = valid_categories
        result["vram"] = {
            "baseline_used_mib": baseline_used,
            "peak_used_mib": max(vram_samples) if vram_samples else None,
            "delta_mib": (round(max(vram_samples) - baseline_used, 0)
                          if (vram_samples and baseline_used is not None) else None),
            "samples": len(vram_samples),
            "free_before_mib": free_before,
        }
        # sample captures / DB spot checks
        spot = []
        for it in ok_items[:3]:
            eff = tagsdb.effective(conn, it["rel"])
            spot.append({"rel": it["rel"], "category": eff["category"], "tags": eff["tags"],
                         "caption": eff["caption"], "contains_text": eff["contains_text"],
                         "text_kind": eff["text_kind"]})
        result["spot_check"] = spot

        # ---- live repair-path check on the first sample -------------------
        if ok_items:
            jpeg, _size = make_preview(images_dir / ok_items[0]["rel"], MAX_PX)
            repair_messages = build_messages(data_uri(jpeg)) + [
                {"role": "assistant", "content": "This looks like a photo of a person."},
                {"role": "user", "content": tagger.REPAIR_PROMPT},
            ]
            repair_started = time.perf_counter()
            repair_wall = None
            try:
                raw = raw_backend.analyze_messages(repair_messages)
                repair_wall = time.perf_counter() - repair_started
                parsed = parse_analysis(raw)
                result["repair_check"] = {
                    "ok": parsed.category in CATEGORY_KEYS, "category": parsed.category,
                    "tags": list(parsed.tags), "wall_s": round(repair_wall, 3),
                    "raw_head": raw[:200],
                }
            except Exception as exc:
                result["repair_check"] = {
                    "ok": False, "error": f"{type(exc).__name__}: {exc}",
                    "wall_s": round(time.perf_counter() - repair_started, 3),
                }
        status = "completed" if (snap.get("phase") == "done" and snap.get("failed", 0) == 0) else "completed_with_failures"
    except Exception as exc:  # pragma: no cover - live diagnostics
        result["error"] = f"{type(exc).__name__}: {exc}"
        status = "error"
    finally:
        if manager is not None:
            try:
                manager.stop()
            except Exception as exc:  # pragma: no cover
                result.setdefault("stop_error", f"{type(exc).__name__}: {exc}")
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        deadline = time.monotonic() + 10.0
        while not port_free(port) and time.monotonic() < deadline:
            time.sleep(0.2)
        cleanup["port_free_after_stop"] = port_free(port)
        cleanup["server_running_after_stop"] = bool(manager.status()["running"]) if manager is not None else False
        # prove the mirror was only read: size + mtime of every sampled source is unchanged
        changed = []
        for full, expected in mirror_before.items():
            try:
                st = os.stat(full)
                if (int(st.st_size), int(st.st_mtime_ns)) != expected:
                    changed.append(full)
            except OSError:
                changed.append(full)
        cleanup["mirror_files_checked"] = len(mirror_before)
        cleanup["mirror_files_unchanged"] = not changed and bool(mirror_before)
        cleanup["mirror_changed"] = changed
        if not args.keep:
            shutil.rmtree(tmpdir, ignore_errors=True)
            cleanup["temp_removed"] = not tmpdir.exists()
        result["cleanup"] = cleanup

    return emit(status, 0 if status in ("completed",) else 1)


if __name__ == "__main__":
    sys.exit(main())

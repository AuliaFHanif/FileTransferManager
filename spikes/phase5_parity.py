"""Phase 5 D5 parity gate: run the app's Sync PREVIEW (plan only) on the real phone against the
real backup folder (read-only) and print JSON counters.

Never writes to D:\\Synology-Filtered: the manifest + inventory DB go to a temp dir under the
project's spikes/tmp. Prints one JSON document on stdout (also saved next to the temp state).
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from filetransfermanager.core import inventory, jobstore  # noqa: E402
from filetransfermanager.core.config import Config  # noqa: E402
from filetransfermanager.mtp.shell_com import ShellComProvider  # noqa: E402
from filetransfermanager.services.sync import SyncService  # noqa: E402
from filetransfermanager.services.transfer import TransferService  # noqa: E402

DEVICE = "A34 milik Farhan"
DEST_ROOT = r"D:\Synology-Filtered"


def dest_snapshot(root: Path) -> dict:
    files = 0
    bytes_total = 0
    folders = 0
    if root.is_dir():
        for dirpath, dirnames, filenames in os.walk(root):
            folders += len(dirnames)
            for fn in filenames:
                files += 1
                try:
                    bytes_total += (Path(dirpath) / fn).stat().st_size
                except OSError:
                    pass
    return {"files": files, "folders": folders, "bytes": bytes_total}


def main() -> int:
    subpath = None
    if "--subpath" in sys.argv:
        subpath = sys.argv[sys.argv.index("--subpath") + 1]
    tmp = Path(tempfile.mkdtemp(prefix="filetransfermanager_parity_", dir=str(Path(__file__).parent / "tmp")))
    dest_dir = Path(DEST_ROOT) / DEVICE
    before = dest_snapshot(dest_dir)
    provider = ShellComProvider(DEVICE)
    cfg = Config(device=DEVICE, dest_root=DEST_ROOT)
    inv = inventory.connect(tmp / "inventory.db")
    jobs = jobstore.connect(tmp / "jobs.db")
    transfer = TransferService(provider, jobs, cfg, sleep=lambda s: None)
    sync = SyncService(provider, inv, jobs, transfer, cfg, tmp / "state")
    last_progress = [0.0, 0, 0]

    def on_status(st):
        if st.get("phase") == "scanning":
            now = time.monotonic()
            if now - last_progress[0] >= 10:
                last_progress[0] = now
                scan = st.get("scan") or {}
                print(f"[progress] folders={scan.get('folders')} items={scan.get('items')}",
                      flush=True)

    sync.on_status = on_status
    started = time.monotonic()
    out: dict = {"device": DEVICE, "subpath": subpath, "started": time.strftime("%Y-%m-%d %H:%M:%S")}
    try:
        try:
            result = sync.preview(subpath)
        except Exception as exc:  # noqa: BLE001
            out["error"] = f"{type(exc).__name__}: {exc}"
            out["status"] = sync.status()
            print(json.dumps(out, ensure_ascii=False))
            return 2
        status = sync.status()
        out["elapsed_s"] = round(time.monotonic() - started, 1)
        out["status"] = {
            "phase": status["phase"], "scan": status["scan"], "plan": status["plan"],
            "to_copy_total": status["to_copy_total"], "folders_to_create": status["folders_to_create"],
            "scan_line": status["scan_line"], "summary": status["summary"],
            "to_copy": status["to_copy"][:20], "manifest_path": status["manifest_path"],
        }
        manifest = Path(status["manifest_path"])
        out["manifest_exists"] = manifest.exists()
        out["manifest_bytes"] = manifest.stat().st_size if manifest.exists() else 0
        out["manifest_head"] = (manifest.read_bytes()[:300].decode("utf-8-sig", "replace")
                                if manifest.exists() else "")
        inv_row = inv.execute("SELECT * FROM scan_run ORDER BY id DESC LIMIT 1").fetchone()
        out["scan_run"] = dict(inv_row) if inv_row else None
        out["cls_counts_inventory"] = {
            r["cls"] + ("/dir" if int(r["is_dir"]) else "/file"): int(r["n"])
            for r in inv.execute("SELECT cls, is_dir, COUNT(*) n FROM phone_node GROUP BY cls, is_dir")
        }
        out["dest_before"] = before
        out["dest_after"] = dest_snapshot(dest_dir)
        out["dest_unchanged"] = before == out["dest_after"]
        print(json.dumps(out, ensure_ascii=False))
        return 0
    finally:
        try:
            transfer.stop()
        except Exception:
            pass
        try:
            provider.close()
        except Exception:
            pass
        try:
            inv.close()
            jobs.close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())

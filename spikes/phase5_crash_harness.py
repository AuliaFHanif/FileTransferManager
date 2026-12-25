"""Phase 5 crash-test harness: builds the PRODUCTION context (build_context) pointed at a temp
state/settings dir through FILETRANSFERMANAGER_STATE_DIR / FILETRANSFERMANAGER_CONFIG, scans Download
(scan_subpath='Download') and runs a real phone->PC sync into the configured temp dest_root.

Usage:
    python spikes/phase5_crash_harness.py            # scan -> preview -> run
    python spikes/phase5_crash_harness.py --resume   # recover() in build_context + resume_pending()

Writes <state>/plan.json, <state>/status.json (live), <state>/result.json.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from filetransfermanager.ui.context import build_context  # noqa: E402

SCAN_SUBPATH = "Download"


def atomic_write(path: Path, data: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(data, encoding="utf-8")
    os.replace(tmp, path)


def main() -> int:
    resume = "--resume" in sys.argv
    if not os.environ.get("FILETRANSFERMANAGER_STATE_DIR") or not os.environ.get("FILETRANSFERMANAGER_CONFIG"):
        print("FILETRANSFERMANAGER_STATE_DIR and FILETRANSFERMANAGER_CONFIG must be set", file=sys.stderr)
        return 2
    ctx = build_context()
    state = Path(ctx.state_dir)
    status_path = state / "status.json"

    def on_status(st):
        try:
            atomic_write(status_path, json.dumps(st, ensure_ascii=False))
        except Exception:  # noqa: BLE001
            pass

    ctx.sync.on_status = on_status
    try:
        if resume:
            status = ctx.sync.resume_pending()
            if status is None:
                status = {"phase": "nothing", "summary": "", "recovery": ctx.recovery}
            else:
                status = dict(status)
                status["recovery"] = ctx.recovery
        else:
            result = ctx.sync.preview(SCAN_SUBPATH)
            if result is None:
                atomic_write(state / "result.json", json.dumps({"phase": "cancelled"}))
                return 3
            planned = ctx.sync.status()
            atomic_write(state / "plan.json", json.dumps({
                "to_copy": planned["to_copy"],
                "to_copy_total": planned["to_copy_total"],
                "plan": planned["plan"],
                "scan_subpath": SCAN_SUBPATH,
            }, ensure_ascii=False))
            status = ctx.sync.run()
        atomic_write(state / "result.json", json.dumps(status, ensure_ascii=False))
        print(json.dumps({"phase": status.get("phase"), "summary": status.get("summary"),
                          "recovery": ctx.recovery}, ensure_ascii=False))
        return 0
    finally:
        try:
            ctx.shutdown()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())

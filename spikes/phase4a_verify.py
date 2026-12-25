"""Phase 4a live verification (plan item 9) — drives the real UI action path against the
real A34 over ShellComProvider. NEVER writes into D:\\Synology-Filtered or C:\\Users\\fhani\\Documents\\Code\\SynologyInterface\\legacy\\PhoneSync.
All phone artifacts are filetransfermanager_p4_* and are deleted before this script exits.

Run with the normal Windows Qt platform (no QT_QPA_PLATFORM override) for real-font screenshots
(review finding 10) — this briefly shows a real window on the desktop.
"""
from __future__ import annotations

import os
import secrets
import shutil
import sys
import time
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from filetransfermanager.core.config import Config  # noqa: E402
from filetransfermanager.core import inventory, jobstore  # noqa: E402
from filetransfermanager.mtp.shell_com import ShellComProvider  # noqa: E402
from filetransfermanager.services.transfer import TransferService  # noqa: E402
from filetransfermanager.ui.app import create_app  # noqa: E402
from filetransfermanager.ui.context import AppContext  # noqa: E402
from filetransfermanager.ui.main_window import MainWindow  # noqa: E402

SCRATCH = Path(r"C:\Users\fhani\AppData\Local\hermes\cache\scratch")
TMP = Path(__file__).resolve().parent / "tmp" / "phase4a"
DEVICE = "A34 milik Farhan"

results: dict = {}


def pump(app, predicate, timeout_s=60, interval_s=0.03):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(interval_s)
    return False


def main() -> int:
    if TMP.exists():
        shutil.rmtree(TMP)
    pc_dest = TMP / "pc_dest"
    pc_upload_src = TMP / "pc_upload_src"
    pc_dest.mkdir(parents=True, exist_ok=True)
    pc_upload_src.mkdir(parents=True, exist_ok=True)

    app = create_app()

    provider = ShellComProvider(DEVICE)
    cfg = Config(device=DEVICE, dest_root=str(TMP / "dest_root_unused"))
    inv_conn = inventory.connect(TMP / "inventory.db")
    job_conn = jobstore.connect(TMP / "jobs.db")
    service = TransferService(provider, job_conn, cfg)
    service.start()
    ctx = AppContext(config=cfg, provider=provider, inventory_conn=inv_conn,
                      jobstore_conn=job_conn, transfer=service, state_dir=TMP,
                      owns_provider=True)

    window = MainWindow(ctx, start_polling=True)
    window.resize(1280, 820)
    window.show()
    window.raise_()
    window.activateWindow()
    pump(app, lambda: True, timeout_s=2)  # let the first layout + font pass happen

    try:
        browse = window.browse_page
        transfers = window.transfers_page
        home = window.home_page

        # device pill should reflect the real connected phone within ~1 poll cycle
        pump(app, lambda: DEVICE in window.device_pill.text(), timeout_s=10)
        results["device_pill_connected"] = DEVICE in window.device_pill.text()

        # --- (a) 3 small real files Download -> PC, via the same button slot the UI uses ---
        browse._phone_rel = "Download"
        browse.refresh_phone()
        pump(app, lambda: browse.phone_model.rowCount() > 0, timeout_s=20)
        file_rows = [r for r in range(browse.phone_model.rowCount())
                     if not browse.phone_model.row_at(r)["is_dir"]
                     and 0 < browse.phone_model.row_at(r)["size"] < 5_000_000]
        picked = file_rows[:3]
        picked_info = [dict(browse.phone_model.row_at(r)) for r in picked]
        browse._pc_root = pc_dest
        browse._pc_rel = Path(".")
        browse.refresh_pc()
        sel_model = browse.phone_view.selectionModel()
        from PySide6.QtCore import QItemSelectionModel
        for r in picked:
            sel_model.select(browse.phone_model.index(r, 0),
                              QItemSelectionModel.Select | QItemSelectionModel.Rows)
        before_jobs = len(job_conn.execute("SELECT * FROM job").fetchall())
        browse.copy_selected_to_pc()
        after_jobs = len(job_conn.execute("SELECT * FROM job").fetchall())
        pump(app, lambda: ctx.transfer.snapshot()["counts"].get("done", 0)
             + ctx.transfer.snapshot()["counts"].get("skip_present", 0) >= len(picked), timeout_s=60)
        copy_a_results = []
        for info in picked_info:
            local_path = pc_dest / info["name"]
            copy_a_results.append({
                "name": info["name"], "phone_size": info["size"],
                "local_exists": local_path.exists(),
                "local_size": local_path.stat().st_size if local_path.exists() else None,
            })
        results["phone_to_pc_jobs_enqueued"] = after_jobs - before_jobs
        results["phone_to_pc_copies"] = copy_a_results

        # --- (b) 1 generated PC file -> phone Download, via the same button slot -----------
        hexid = secrets.token_hex(4)
        up_name = f"filetransfermanager_p4_{hexid}.txt"
        up_path = pc_upload_src / up_name
        up_path.write_text("phase4a verification file\n" * 50, encoding="utf-8")
        up_size = up_path.stat().st_size
        browse._pc_root = pc_upload_src
        browse._pc_rel = Path(".")
        browse.refresh_pc()
        pump(app, lambda: browse.pc_model.rowCount() > 0, timeout_s=10)
        browse._phone_rel = "Download"
        browse.refresh_phone()
        row = next(r for r in range(browse.pc_model.rowCount())
                   if browse.pc_model.row_at(r)["name"] == up_name)
        browse.pc_view.selectRow(row)
        browse.copy_selected_to_phone()
        pump(app, lambda: not any(j["state"] in ("queued", "running", "verifying")
                                  for j in ctx.transfer.snapshot()["jobs"]), timeout_s=30)
        listed = provider.list_dir("Download")
        uploaded = next((e for e in listed if e.name == up_name), None)
        results["pc_to_phone_upload"] = {
            "name": up_name, "local_size": up_size,
            "found_on_phone": uploaded is not None,
            "phone_size": uploaded.size if uploaded else None,
            "size_matches": bool(uploaded and uploaded.size == up_size),
        }
        if uploaded is not None:
            provider.delete_on_phone(f"Download\\{up_name}")
        listed_after = provider.list_dir("Download")
        results["pc_to_phone_upload"]["deleted_confirmed"] = not any(
            e.name == up_name for e in listed_after)

        # --- (c) screenshots ----------------------------------------------------------------
        shots = {}
        for label, index in (("home", 0), ("browse", 1), ("transfers", 2)):
            window._go_to(index)
            pump(app, lambda: True, timeout_s=1.0)
            pix = window.grab()
            path = SCRATCH / f"p4a_{label}.png"
            pix.save(str(path))
            shots[label] = {"path": str(path), "width": pix.width(), "height": pix.height(),
                             "bytes": path.stat().st_size if path.exists() else 0}
        results["screenshots"] = shots

        # --- (d) UI responsiveness during a 50 MB PC -> phone upload -------------------------
        big_name = f"filetransfermanager_p4_big_{secrets.token_hex(4)}.bin"
        big_path = pc_upload_src / big_name
        with big_path.open("wb") as fh:
            fh.write(os.urandom(1024 * 1024))
            fh.seek(50 * 1024 * 1024 - 1)
            fh.write(b"\0")
        big_size = big_path.stat().st_size

        browse._pc_root = pc_upload_src
        browse._pc_rel = Path(".")
        browse.refresh_pc()
        pump(app, lambda: any(browse.pc_model.row_at(r)["name"] == big_name
                               for r in range(browse.pc_model.rowCount())), timeout_s=10)
        row = next(r for r in range(browse.pc_model.rowCount())
                   if browse.pc_model.row_at(r)["name"] == big_name)
        browse.pc_view.selectRow(row)

        max_lag_ms = [0.0]
        last_tick = [time.perf_counter()]
        interval_s = 0.03
        lag_timer = QTimer()
        lag_timer.setInterval(int(interval_s * 1000))

        def tick():
            now = time.perf_counter()
            late_ms = (now - last_tick[0] - interval_s) * 1000.0
            last_tick[0] = now
            if late_ms > max_lag_ms[0]:
                max_lag_ms[0] = late_ms

        lag_timer.timeout.connect(tick)

        loop = QEventLoop()
        check_timer = QTimer()
        check_timer.setInterval(150)
        start_t = time.monotonic()

        def check():
            snap = ctx.transfer.snapshot()
            busy = any(j["state"] in ("queued", "running", "verifying") for j in snap["jobs"])
            if not busy or time.monotonic() - start_t > 180:
                loop.quit()

        check_timer.timeout.connect(check)

        before_big_jobs = len(job_conn.execute("SELECT * FROM job").fetchall())
        browse.copy_selected_to_phone()
        lag_timer.start()
        check_timer.start()
        loop.exec()
        lag_timer.stop()
        check_timer.stop()

        listed = provider.list_dir("Download")
        big_entry = next((e for e in listed if e.name == big_name), None)
        results["big_upload"] = {
            "name": big_name, "local_size": big_size,
            "found_on_phone": big_entry is not None,
            "phone_size": big_entry.size if big_entry else None,
            "size_matches": bool(big_entry and big_entry.size == big_size),
            "max_event_loop_lag_ms": round(max_lag_ms[0], 2),
            "jobs_enqueued": len(job_conn.execute("SELECT * FROM job").fetchall()) - before_big_jobs,
        }
        if big_entry is not None:
            provider.delete_on_phone(f"Download\\{big_name}")
        listed_after = provider.list_dir("Download")
        results["big_upload"]["deleted_confirmed"] = not any(
            e.name == big_name for e in listed_after)

    finally:
        window.stop_device_poll()
        window.transfers_page.stop()
        service.stop()
        provider.close()
        try:
            inv_conn.close()
        except Exception:
            pass
        try:
            job_conn.close()
        except Exception:
            pass
        shutil.rmtree(TMP, ignore_errors=True)

    import json
    print(json.dumps(results, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

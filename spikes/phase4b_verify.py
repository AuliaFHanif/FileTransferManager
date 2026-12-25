"""Phase 4b verification: real-font screenshots, 2,000-row thumbnail scroll lag, live thumbnail.

Run with the normal Windows Qt platform (no QT_QPA_PLATFORM override) so screenshots use real
fonts (like phase4a_verify.py). Never touches D:\\Synology-Filtered or C:\\Users\\fhani\\Documents\\Code\\SynologyInterface\\legacy\\PhoneSync.
"""
from __future__ import annotations

import json
import secrets
import shutil
import sys
import threading
import time
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from PySide6.QtCore import QItemSelectionModel, QTimer, Qt  # noqa: E402
from PySide6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter  # noqa: E402

from filetransfermanager.core.config import Config  # noqa: E402
from filetransfermanager.core import inventory, jobstore  # noqa: E402
from filetransfermanager.core.errors import FileTransferManagerError  # noqa: E402
from filetransfermanager.mtp.base import norm_rel  # noqa: E402
from filetransfermanager.mtp.fake import FakeProvider  # noqa: E402
from filetransfermanager.services.transfer import TransferService  # noqa: E402
from filetransfermanager.ui.app import create_app  # noqa: E402
from filetransfermanager.ui.context import AppContext  # noqa: E402
from filetransfermanager.ui.main_window import MainWindow  # noqa: E402
from filetransfermanager.ui.thumbs import ThumbnailProvider, ThumbnailStore, kind_pixmap  # noqa: E402

SCRATCH = Path(r"C:\Users\fhani\AppData\Local\hermes\cache\scratch")
TMP = Path(__file__).resolve().parent / "tmp" / "phase4b"
DEVICE = "A34 milik Farhan"
ROWS = 2000
# Two-run cold/warm measurement (L4):
#   run 1: python spikes/phase4b_verify.py --keep-cache          (fresh cache; keeps state dir)
#   run 2: python spikes/phase4b_verify.py --reuse-cache         (same state dir, cache on disk)
REUSE = "--reuse-cache" in sys.argv
KEEP = "--keep-cache" in sys.argv

results: dict = {}


def pump(app, predicate, timeout_s=30.0, interval_s=0.02):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(interval_s)
    return False


def make_photo(path: Path, w: int, h: int, seed: int, fmt: str = "JPEG") -> bytes:
    img = QImage(w, h, QImage.Format_RGB32)
    painter = QPainter(img)
    grad = QLinearGradient(0, 0, w, h)
    grad.setColorAt(0.0, QColor(30 + seed * 37 % 200, 80, 200 - seed * 23 % 150))
    grad.setColorAt(1.0, QColor(220 - seed * 29 % 180, 180, 60 + seed * 41 % 150))
    painter.fillRect(0, 0, w, h, grad)
    painter.setPen(QColor("white"))
    font = QFont("Segoe UI")
    font.setPixelSize(max(18, h // 8))
    font.setBold(True)
    painter.setFont(font)
    painter.drawText(img.rect(), Qt.AlignCenter, f"PB {w}x{h} #{seed}")
    painter.end()
    assert img.save(str(path), fmt, 85)
    return path.read_bytes()


class ImageFakeProvider(FakeProvider):
    def __init__(self, entries, payloads):
        super().__init__(entries)
        self.payloads = dict(payloads)
        self.fetch_calls = 0
        self.fetch_lock = threading.Lock()
        self.active = 0
        self.max_active = 0

    def copy_from_phone(self, rel, dest, *, expected, progress, cancel):
        rel = norm_rel(rel)
        with self.fetch_lock:
            self.fetch_calls += 1
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            self.records.append(("copy_from_phone", rel, str(dest), expected))
            data = self.payloads.get(rel)
            if data is None:
                # Simulate a phone image that cannot be decoded (corrupt / HEIC without decoder).
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"x" * min(64, expected))
                raise FileTransferManagerError("size_mismatch", "simulated junk payload", True)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            progress(expected, expected)
        finally:
            with self.fetch_lock:
                self.active -= 1


def main() -> int:
    if TMP.exists() and not REUSE:
        shutil.rmtree(TMP)
    tmp = TMP
    tmp.mkdir(parents=True, exist_ok=True)
    pc_dir = tmp / "pc_photos"
    pc_dir.mkdir(parents=True, exist_ok=True)
    results["mode"] = "warm-disk(reuse-cache)" if REUSE else "cold(fresh-cache)"
    results["reused_cache"] = REUSE
    results["keep_cache"] = KEEP

    app = create_app()

    # --- PC photo folder (real JPEGs, incl. a 4032x3024 shot for the preview dimensions) ----
    big_name = "IMG_4032x3024.jpg"
    pc_names = [big_name] + [f"IMG_{i:04d}.jpg" for i in range(15)]
    if not (REUSE and all((pc_dir / n).is_file() for n in pc_names)):
        make_photo(pc_dir / big_name, 4032, 3024, 1)
        for i in range(15):
            make_photo(pc_dir / f"IMG_{i:04d}.jpg", 800 + i * 10, 600 + i * 5, i + 2)

    # --- Fake phone with 2,000 photo rows (all rows share a real decodable JPEG payload) ----
    template_path = tmp / "phone_template.jpg"
    if REUSE and template_path.is_file():
        template = template_path.read_bytes()
    else:
        template = make_photo(template_path, 320, 240, 30)
    entries = []
    payloads = {}
    for i in range(ROWS):
        rel = f"Camera\\IMG_{i:04d}.jpg"
        entries.append((rel, len(template)))
        payloads[rel] = template
    provider = ImageFakeProvider(entries, payloads)

    cfg = Config(device=provider.device, dest_root=str(tmp / "dest_unused"))
    inv_conn = inventory.connect(tmp / "inventory.db")
    job_conn = jobstore.connect(tmp / "jobs.db")
    service = TransferService(provider, job_conn, cfg, sleep=lambda s: None)
    ctx = AppContext(config=cfg, provider=provider, inventory_conn=inv_conn,
                     jobstore_conn=job_conn, transfer=service, state_dir=tmp / "state",
                     owns_provider=False)
    window = MainWindow(ctx, start_polling=False, tray_factory=lambda: None)
    window.resize(1280, 820)
    window.show()
    window.raise_()
    window.activateWindow()
    pump(app, lambda: True, timeout_s=1.0)
    window._go_to(1)
    browse = window.browse_page
    pump(app, lambda: True, timeout_s=0.3)

    try:
        # PC pane with real photos.
        browse._pc_root = pc_dir
        browse._pc_rel = Path(".")
        browse.refresh_pc()
        assert pump(app, lambda: browse.pc_model.rowCount() == 16, timeout_s=10)
        big_row = next(r for r in range(browse.pc_model.rowCount())
                       if browse.pc_model.row_at(r)["name"] == big_name)
        browse.pc_view.selectRow(big_row)
        assert pump(app, lambda: browse.preview.name_label.text() == big_name, timeout_s=5)
        assert pump(app, lambda: browse.preview.dims_label.text() == "4032\u00d73024", timeout_s=15), \
            browse.preview.dims_label.text()

        # Phone pane with 2,000 rows.
        browse._phone_rel = "Camera"
        browse.refresh_phone()
        assert pump(app, lambda: browse.phone_model.rowCount() == ROWS, timeout_s=20)

        # Wait for the first visible phone thumbnails to resolve (top rows have payloads).
        def _first_thumbs_ready():
            for r in range(min(6, browse.phone_model.rowCount())):
                row = browse.phone_model.row_at(r)
                key = browse.phone_model.row_key_at(r)
                if key and browse.thumbs.pixmap_for(row["rel"], row["size"], row["mtime"]) is not None:
                    return True
            return False

        pump(app, _first_thumbs_ready, timeout_s=15)
        pump(app, lambda: True, timeout_s=0.8)

        # Screenshot 1: browse page with thumbnails in both panes.
        browse.phone_view.clearSelection()
        browse.pc_view.clearSelection()
        browse._preview_pane = None
        browse.preview.clear()
        pump(app, lambda: True, timeout_s=0.8)
        pix = window.grab()
        shot_browse = SCRATCH / "p4b_browse_thumbs.png"
        pix.save(str(shot_browse))

        # Screenshot 2: preview pane showing the 4032x3024 image with dimensions.
        browse.pc_view.selectRow(big_row)
        pump(app, lambda: browse.preview.dims_label.text() == "4032\u00d73024", timeout_s=10)
        pump(app, lambda: True, timeout_s=0.8)
        pix2 = window.grab()
        shot_preview = SCRATCH / "p4b_preview.png"
        pix2.save(str(shot_preview))
        results["screenshots"] = {
            "browse_thumbs": {"path": str(shot_browse), "size": [pix.width(), pix.height()],
                              "bytes": shot_browse.stat().st_size},
            "preview": {"path": str(shot_preview), "size": [pix2.width(), pix2.height()],
                        "bytes": shot_preview.stat().st_size},
        }

        # --- 2,000-row scroll lag measurement -------------------------------------------------
        store = browse.thumbs.store
        before_keys = len(store.keys())
        results["thumb_keys_present_before_scroll"] = before_keys
        results["provider_memory_entries_before_scroll"] = len(browse.thumbs._pixmaps)
        bar = browse.phone_view.verticalScrollBar()
        bar.setValue(0)
        pump(app, lambda: True, timeout_s=0.3)

        max_lag_ms = [0.0]
        samples = [0]
        interval_s = 0.015
        last_tick = [time.perf_counter()]
        lag_timer = QTimer()
        lag_timer.setInterval(int(interval_s * 1000))

        def tick():
            now = time.perf_counter()
            late_ms = (now - last_tick[0] - interval_s) * 1000.0
            last_tick[0] = now
            samples[0] += 1
            if late_ms > max_lag_ms[0]:
                max_lag_ms[0] = late_ms

        lag_timer.timeout.connect(tick)

        steps = []
        max_value = bar.maximum()
        for target in range(0, max_value + 1, max(1, max_value // 120)):
            steps.append(target)
        steps.append(max_value)
        for target in reversed(steps[:-1]):
            steps.append(target)
        scroll_step_ms = 16
        scroll_idx = [0]
        scroll_timer = QTimer()
        scroll_timer.setInterval(scroll_step_ms)

        def scroll_step():
            if scroll_idx[0] >= len(steps):
                scroll_timer.stop()
                return
            bar.setValue(steps[scroll_idx[0]])
            app.processEvents()  # force paint/update work for this scroll position
            scroll_idx[0] += 1

        scroll_timer.timeout.connect(scroll_step)
        lag_timer.start()
        scroll_timer.start()
        scroll_start = time.monotonic()
        deadline = scroll_start + 30.0
        while scroll_timer.isActive() and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.002)
        scroll_seconds = time.monotonic() - scroll_start
        lag_timer.stop()
        scroll_timer.stop()
        pump(app, lambda: True, timeout_s=1.0)

        results["scroll_lag"] = {
            "rows": browse.phone_model.rowCount(),
            "max_lag_ms": round(max_lag_ms[0], 2),
            "budget_ms": 100.0,
            "pass": max_lag_ms[0] < 100.0,
            "lag_samples": samples[0],
            "scroll_steps": len(steps),
            "scroll_seconds": round(scroll_seconds, 2),
            "thumb_keys_before": before_keys,
            "thumb_keys_after": len(store.keys()),
            "phone_fetch_calls": provider.fetch_calls,
            "phone_max_concurrent": provider.max_active,
            "thumb_pending": len(browse.thumbs._pending),
        }

        # Scroll back to top and wait for pending work to settle before teardown.
        bar.setValue(0)
        pump(app, lambda: len(browse.thumbs._pending) == 0, timeout_s=10)
    finally:
        window._allow_close = True
        window.close()
        try:
            provider.close()
        except Exception:
            pass
        for conn in (inv_conn, job_conn):
            try:
                conn.close()
            except Exception:
                pass

    # --- live phone thumbnail (real A34) ---------------------------------------------------
    live_result: dict = {"status": "skipped"}
    try:
        from filetransfermanager.mtp.shell_com import ShellComProvider

        real = ShellComProvider(DEVICE)
        try:
            devices = real.devices()
            if DEVICE not in devices:
                live_result = {"status": "skipped", "reason": "phone not connected"}
            else:
                candidates = []
                for folder in ("Download", "DCIM\\Camera", "Pictures"):
                    try:
                        rows = real.list_dir(folder)
                    except FileTransferManagerError:
                        continue
                    for row in rows:
                        if row.is_dir:
                            continue
                        ext = row.name.rsplit(".", 1)[-1].lower() if "." in row.name else ""
                        if ext in ("jpg", "jpeg", "png", "webp") and 0 < row.size <= 6 * 1024 * 1024:
                            candidates.append((row.size, folder, row))
                if not candidates:
                    live_result = {"status": "skipped", "reason": "no small image found"}
                else:
                    candidates.sort(key=lambda item: item[0])
                    size, folder, row = candidates[0]
                    rel = f"{folder}\\{row.name}"
                    live_tmp = tmp / "live"
                    live_tmp.mkdir(parents=True, exist_ok=True)
                    store = ThumbnailStore(live_tmp / "thumbs")
                    thumb_provider = ThumbnailProvider(store, phone_provider=real)
                    got = []
                    t0 = time.monotonic()
                    try:
                        thumb_provider.request(rel, True, size, row.mtime, got.append)
                        ok = pump(app, lambda: len(got) >= 1, timeout_s=120.0)
                        elapsed = time.monotonic() - t0
                        pix = got[0] if got else None
                        dims = thumb_provider.dimensions(rel, size, row.mtime)
                        second = thumb_provider.request(rel, True, size, row.mtime, None) if ok else None
                        live_result = {
                            "status": "ok" if ok and pix is not None and not pix.isNull() else "failed",
                            "rel": rel,
                            "size": size,
                            "elapsed_s": round(elapsed, 2),
                            "thumb_px": [pix.width(), pix.height()] if pix is not None else None,
                            "dims": list(dims) if dims else None,
                            "cache_hit_second_request": second is not None and not second.isNull(),
                            "cache_files": len(store.keys()),
                        }
                    finally:
                        thumb_provider.shutdown(2000)
        finally:
            real.close()
    except Exception as exc:  # noqa: BLE001
        live_result = {"status": "error", "error": repr(exc)}
    results["live_thumbnail"] = live_result

    if not KEEP:
        shutil.rmtree(TMP, ignore_errors=True)
    results["tmp_removed"] = not TMP.exists()
    print(json.dumps(results, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

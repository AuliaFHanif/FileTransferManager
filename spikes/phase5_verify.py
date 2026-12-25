"""Phase 5 verification: real-font screenshots of the Sync page (preview + live run) and the
Dedupe dialog. Uses the production widgets/context with FakeProvider + temp dirs; never touches
D:\\Synology-Filtered or the real phone. Run with the normal Windows Qt platform (no
QT_QPA_PLATFORM override, like phase4a/4b verify scripts)."""
from __future__ import annotations

import shutil
import sys
import time
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from filetransfermanager.core import inventory, jobstore  # noqa: E402
from filetransfermanager.core.config import Config  # noqa: E402
from filetransfermanager.mtp.fake import FakeProvider  # noqa: E402
from filetransfermanager.services.transfer import TransferService  # noqa: E402
from filetransfermanager.ui.app import create_app  # noqa: E402
from filetransfermanager.ui.context import AppContext  # noqa: E402
from filetransfermanager.ui.main_window import MainWindow  # noqa: E402

SCRATCH = Path(r"C:\Users\fhani\AppData\Local\hermes\cache\scratch")
TMP = Path(__file__).resolve().parent / "tmp" / "phase5_verify"
DEVICE = "A34 milik Farhan"


class SlowFakeProvider(FakeProvider):
    """Copies any size quickly (payload written once) with a short delay per file so the live
    progress UI can be captured mid-run."""

    def copy_from_phone(self, rel, dest, *, expected, progress, cancel):
        self.records.append(("copy_from_phone", rel, str(dest), expected))
        dest.parent.mkdir(parents=True, exist_ok=True)
        chunk = max(1, expected // 4)
        done = 0
        for _ in range(4):
            time.sleep(0.045)
            if cancel.is_set():
                from filetransfermanager.core.errors import FileTransferManagerError
                raise FileTransferManagerError("cancelled")
            done = min(expected, done + chunk)
            progress(done, expected)
        dest.write_bytes(b"x" * expected)
        progress(expected, expected)


def pump(app, predicate, timeout_s=20.0, interval_s=0.02):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(interval_s)
    return False


def make_dest_tree(dest: Path) -> None:
    """A realistic destination: present files, duplicates (R1/R2) and a review group."""
    files = {
        "Download\\laporan_skripsi.pdf": b"pdf" * 4000,
        "Download\\laporan_skripsi(1).pdf": b"pdf" * 4000,
        "WhatsApp Audio\\AUD-20201010-WA0009.m4a": b"aud" * 6000,
        "WhatsApp Audio\\AUD-20201010-WA0009(1).m4a": b"aud" * 6000,
        "Arsip\\invoice_2025.pdf": b"inv" * 5000,
        "Lama\\invoice_2025.pdf": b"inv" * 5000,
        "Pictures\\Camera\\IMG_20250101.jpg": b"jpg" * 7000,
        "Pictures\\Salinan\\IMG_20250101.jpg": b"jpg" * 7000,
        "Pictures\\pixiv\\illust_1.png": b"png" * 3000,
        "Pictures\\lain\\foto_lain.png": b"png" * 3000,  # review only
    }
    for rel, payload in files.items():
        p = dest.joinpath(*rel.split("\\"))
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(payload)


def main() -> int:
    if TMP.exists():
        shutil.rmtree(TMP)
    TMP.mkdir(parents=True, exist_ok=True)
    dest_root = TMP / "dest"
    dest = dest_root / DEVICE
    make_dest_tree(dest)

    entries = [
        ("Download\\laporan_skripsi.pdf", 12000),
        ("Download\\laporan_skripsi(1).pdf", 12000),
        ("Download\\new_doc_01.pdf", 450_000),
        ("Download\\new_doc_02.docx", 82_000),
        ("Download\\new_doc_03.txt", 2_100),
        ("Download\\new_doc_04.xlsx", 35_000),
        ("Download\\new_doc_05.pptx", 1_250_000),
        ("Download\\new_doc_06.pdf", 900_000),
        ("Download\\new_doc_07.zip", 3_100_000),
        ("Download\\new_doc_08.jpg", 420_000),
        ("Download\\new_doc_09.mp3", 5_800_000),
        ("Download\\new_doc_10.pdf", 210_000),
        ("Download\\new_doc_11.docx", 64_000),
        ("Download\\new_doc_12.mp4", 14_800_000),
        ("Download\\new_doc_13.jpg", 380_000),
        ("Download\\new_doc_14.pdf", 710_000),
        ("Download\\skip_me.exe", 500),
        ("Download\\zero.jpg", 0),
        ("DCIM\\Camera\\IMG_20250101.jpg", 21000),  # present via same name? different size -> copy
        ("DCIM\\Camera\\IMG_20260102.jpg", 512_000),
        ("DCIM\\Camera\\VID_20260103.mp4", 22_400_000),
        ("DCIM\\Camera\\VID_20260103.mp4.temp", 0),
        ("Pictures\\pixiv\\illust_2.png", 260_000),
        ("Pictures\\pixiv\\illust_3.png", 310_000),
        ("Documents\\surat_undangan.pdf", 180_000),
        ("Android\\data\\com.whatsapp\\cache.bin", 4096),
    ]
    provider = SlowFakeProvider(entries, device=DEVICE)
    cfg = Config(device=DEVICE, dest_root=str(dest_root))
    inv = inventory.connect(TMP / "inventory.db")
    jobs = jobstore.connect(TMP / "jobs.db")
    service = TransferService(provider, jobs, cfg, sleep=lambda s: None)
    ctx = AppContext(config=cfg, provider=provider, inventory_conn=inv, jobstore_conn=jobs,
                     transfer=service, state_dir=TMP / "state", owns_provider=False)

    app = create_app()
    window = MainWindow(ctx, start_polling=False, tray_factory=lambda: None)
    window.resize(1280, 860)
    window.show()
    window.raise_()
    window.activateWindow()
    pump(app, lambda: True, timeout_s=0.8)
    window._go_to(1)
    page = window.sync_page
    pump(app, lambda: True, timeout_s=0.5)

    out = {}
    try:
        # ---- 1. preview (scan -> plan) ----
        page.scan_btn.click()
        assert pump(app, lambda: page._scan_worker is None and "plan ready" in page.scan_label.text(),
                    timeout_s=30), page.scan_label.text()
        pump(app, lambda: True, timeout_s=0.6)
        pix = window.grab()
        shot = SCRATCH / "p5_sync_preview.png"
        pix.save(str(shot))
        out["preview"] = str(shot)

        # ---- 2. live run (mid-run screenshot) ----
        total = page.sync.status()["run"]["total"] or page.sync.status()["plan"]["to_copy"]
        page.run_btn.click()
        ok = pump(app, lambda: page.sync.status()["phase"] == "running"
                  and 2 <= page.sync.status()["run"]["processed"] <= max(2, total - 4),
                  timeout_s=30)
        pump(app, lambda: True, timeout_s=0.25)
        pix_run = window.grab()
        shot_run = SCRATCH / "p5_sync_run.png"
        pix_run.save(str(shot_run))
        out["run"] = str(shot_run)
        out["mid_run_status"] = {
            "run": page.sync.status()["run"],
            "label": page.run_label.text(),
            "current": page.current_label.text(),
            "bar": f"{page.run_bar.value()}/{page.run_bar.maximum()}",
            "reached_window": ok,
        }
        # let it finish so the summary line is generated
        assert pump(app, lambda: page._run_worker is None
                    and page.summary_label.text().startswith("=== Done"), timeout_s=60)
        out["summary"] = page.summary_label.text()

        # ---- 3. dedupe dialog ----
        page.dedupe_btn.click()
        dialog = page._dedupe_dialog
        assert pump(app, lambda: dialog.plan is not None, timeout_s=30)
        pump(app, lambda: True, timeout_s=0.6)
        dialog.resize(960, 700)
        pump(app, lambda: True, timeout_s=0.4)
        pix_dedupe = dialog.grab()
        shot_dedupe = SCRATCH / "p5_dedupe.png"
        pix_dedupe.save(str(shot_dedupe))
        out["dedupe"] = str(shot_dedupe)
        out["dedupe_summary"] = dialog.summary_label.text()
        out["dedupe_review"] = dialog.review_label.text()
        dialog.close()
    finally:
        window._allow_close = True
        window.close()
        try:
            ctx.transfer.stop()
        except Exception:
            pass
    import json
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

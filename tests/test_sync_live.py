"""Phase 5 live test (marker: phone) — plan-only preview of Download against an EMPTY temp dest.

Never copies into D:\\Synology-Filtered and never writes to the phone."""
from __future__ import annotations

import csv
import re
import time
from pathlib import Path

import pytest

from filetransfermanager.core import inventory, jobstore
from filetransfermanager.core.config import Config
from filetransfermanager.core.errors import FileTransferManagerError
from filetransfermanager.mtp.shell_com import ShellComProvider
from filetransfermanager.services.sync import SyncService
from filetransfermanager.services.transfer import TransferService

DEVICE = "A34 milik Farhan"
DONE_RE = re.compile(
    r"^=== Done in (\d+)s \| on phone \(wanted\)=(\d+) \| already present=(\d+) \| "
    r"([a-z ]+)=(\d+) \| duplicate-skipped=(\d+) \| failed=(\d+) \| deferred=(\d+)$")


@pytest.fixture(scope="module")
def live_provider():
    provider = ShellComProvider(DEVICE)
    for _attempt in range(3):
        try:
            if DEVICE in provider.devices():
                yield provider
                provider.close()
                return
        except FileTransferManagerError:
            pass
        time.sleep(10)
    provider.close()
    pytest.skip("Phone not visible: A34 milik Farhan")


@pytest.mark.phone
def test_live_real_copy_leaves_no_staging_dirs(tmp_path, live_provider):
    """One real phone->PC copy through the production TransferService: exact size and no
    .filetransfermanager-tmp leftovers under the destination (shell provider double-staging cleanup)."""
    from filetransfermanager.mtp.base import norm_rel
    from filetransfermanager.services.transfer import TransferService

    wanted_exts = {"txt", "docx", "pdf", "jpg", "png"}
    candidates = []
    for entry in live_provider.list_dir("Download"):
        if entry.is_dir or entry.size <= 0 or entry.name.startswith("."):
            continue
        ext = entry.name.rsplit(".", 1)[-1].lower() if "." in entry.name else ""
        if ext in wanted_exts:
            candidates.append(entry)
    assert candidates, "no copyable candidate in Download"
    pick = min(candidates, key=lambda e: e.size)
    rel = norm_rel("Download\\" + pick.name)
    cfg = Config(device=DEVICE, dest_root=str(tmp_path / "dest"))
    jobs = jobstore.connect(tmp_path / "jobs.db")
    transfer = TransferService(live_provider, jobs, cfg)
    dest = tmp_path / "dest" / DEVICE / "Download" / pick.name
    try:
        transfer.start()
        job_id = transfer.enqueue_phone_to_pc(rel, str(dest), size=int(pick.size))
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            row = next((j for j in jobstore.list_jobs(jobs) if j["id"] == job_id), None)
            if row is not None and row["state"] in ("done", "failed", "cancelled", "skip_present"):
                break
            time.sleep(0.1)
        row = next(j for j in jobstore.list_jobs(jobs) if j["id"] == job_id)
        assert row["state"] == "done", dict(row)
        assert dest.exists() and dest.stat().st_size == int(pick.size)
        leftovers = [p for p in dest.parent.parent.rglob("*") if p.name == ".filetransfermanager-tmp"]
        assert leftovers == []
        assert not any(".filetransfermanager-tmp" in p.parts for p in dest.parent.parent.rglob("*"))
    finally:
        try:
            transfer.stop()
        except Exception:
            pass
        jobs.close()


@pytest.mark.phone
def test_live_preview_download_plan_only(tmp_path, live_provider):
    cfg = Config(device=DEVICE, dest_root=str(tmp_path / "dest"))
    inv = inventory.connect(tmp_path / "inventory.db")
    jobs = jobstore.connect(tmp_path / "jobs.db")
    transfer = TransferService(live_provider, jobs, cfg, sleep=lambda s: None)
    sync = SyncService(live_provider, inv, jobs, transfer, cfg, tmp_path / "state")
    try:
        started = time.monotonic()
        result = sync.preview("Download")
        elapsed = time.monotonic() - started
        status = sync.status()
        assert result is not None
        assert status["phase"] == "done" and status["mode"] == "preview"
        plan = status["plan"]
        print("preview Download", {k: plan[k] for k in
                                   ("wanted", "present", "duplicate", "to_copy", "needed_bytes",
                                    "n_variant_skipped", "zero_skipped", "folders_to_create")},
              "elapsed", round(elapsed, 1))
        assert plan["wanted"] > 0
        assert plan["present"] == 0
        assert plan["duplicate"] == 0
        assert plan["to_copy"] == plan["wanted"]
        assert status["to_copy_total"] == plan["wanted"]
        assert len(status["to_copy"]) == plan["wanted"]
        assert sum(item["size"] for item in status["to_copy"]) == plan["needed_bytes"]
        assert plan["needed_bytes"] > 0
        assert status["scan"]["walked_folders"] >= 1
        assert DONE_RE.match(status["summary"])
        assert "would copy=" in status["summary"]
        # manifest written only under the temp state dir
        manifest = tmp_path / "state" / "phone_manifest.csv"
        assert manifest.exists()
        with manifest.open(encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.DictReader(fh))
        assert len(rows) == plan["wanted"]
        assert {r["status"] for r in rows} == {"pending"}
        assert {r["path"] for r in rows} == {item["rel"] for item in status["to_copy"]}
        # the destination was never created / written
        assert not (tmp_path / "dest").exists()
    finally:
        try:
            transfer.stop()
        except Exception:
            pass
        inv.close()
        jobs.close()

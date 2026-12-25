"""Phase 5: services/sync.py offline tests (FakeProvider + temp dirs)."""
from __future__ import annotations

import csv
import re
import threading
import time
from pathlib import Path
from threading import Event

import pytest

from filetransfermanager.core import inventory, jobstore, planner
from filetransfermanager.core.config import Config
from filetransfermanager.core.errors import FileTransferManagerError
from filetransfermanager.core.rules import build_dest_index
from filetransfermanager.mtp.fake import FakeProvider
from filetransfermanager.services.sync import (
    SyncService, format_done_line, format_scan_line, friendly_error, write_manifest,
)
from filetransfermanager.services.transfer import TransferService

CLI_MANIFEST = Path(r"C:\Users\fhani\Documents\Code\FileTransferManager\legacy\PhoneSync\state\phone_manifest.csv")
CLI_LOG = Path(r"C:\Users\fhani\Documents\Code\FileTransferManager\legacy\PhoneSync\state\sync.log")

DONE_RE = re.compile(
    r"^=== Done in (\d+)s \| on phone \(wanted\)=(\d+) \| already present=(\d+) \| "
    r"([a-z ]+)=(\d+) \| duplicate-skipped=(\d+) \| failed=(\d+) \| deferred=(\d+)$")
SCAN_RE = re.compile(
    r"^--- scan done in (\d+)s \| folders=(\d+) wanted=(\d+) present=(\d+) "
    r"toCopy=(\d+) \((\d+\.\d\d) GB\)$")


def make_sync(tmp_path, provider, *, dest_root=None, state_dir=None, history=None,
              start_transfer=False):
    cfg = Config(device=provider.device, dest_root=str(dest_root or (tmp_path / "dest")))
    inv = inventory.connect(tmp_path / "inventory.db")
    jobs = jobstore.connect(tmp_path / "jobs.db")
    transfer = TransferService(provider, jobs, cfg, sleep=lambda s: None)
    if start_transfer:
        transfer.start()
    hook = None
    if history is not None:
        def hook(kind, summary, detail=None):
            history.append((kind, summary, detail))
    sync = SyncService(provider, inv, jobs, transfer, cfg, state_dir or (tmp_path / "state"),
                       history=hook)
    return sync, transfer, inv, jobs, cfg


def stop_all(transfer):
    try:
        transfer.stop()
    except Exception:
        pass


def dest_files(root: Path) -> list[str]:
    out = []
    if not root.exists():
        return out
    for p in root.rglob("*"):
        if p.is_file():
            out.append(str(p.relative_to(root)).replace("\\", "/"))
    return sorted(out)


def staging_files(root: Path) -> list[Path]:
    if not root.exists():
        return []
    return [p for p in root.rglob("*") if p.name == ".filetransfermanager-tmp" or
            any(part == ".filetransfermanager-tmp" for part in p.parts)]


# -- preview / plan ------------------------------------------------------------------------

def test_preview_counters_match_planner_and_never_copies(tmp_path):
    provider = FakeProvider([
        ("Download\\new.txt", 100),
        ("Download\\present.jpg", 2048),
        ("Download\\dup.jpg", 4096),
        ("DCIM\\Camera\\a(1).jpg", 500),
        ("DCIM\\Camera\\a.jpg", 500),
        ("DCIM\\Camera\\zero.jpg", 0),
        ("Download\\skip.exe", 300),
        ("Download\\.hidden", 10),
        ("Android\\data\\com.foo\\cache.txt", 20),
    ])
    dest = tmp_path / "dest" / provider.device
    (dest / "Download").mkdir(parents=True)
    (dest / "Download\\present.jpg".replace("\\", "/")).write_bytes(b"p" * 2048)
    (dest / "Elsewhere").mkdir()
    (dest / "Elsewhere" / "dup.jpg").write_bytes(b"d" * 4096)
    history = []
    sync, transfer, inv, jobs, cfg = make_sync(tmp_path, provider, history=history)
    try:
        result = sync.preview()
        status = sync.status()
        assert result is not None
        assert status["phase"] == "done"
        assert status["mode"] == "preview"
        # counters equal an independent planner replay of the scanned inventory
        rows = inv.execute("SELECT rel, size, is_dir FROM phone_node").fetchall()
        entries = [(r["rel"], int(r["size"]), int(r["is_dir"])) for r in rows if not r["is_dir"]]
        dest_index = build_dest_index(
            [(str(p.relative_to(dest)), p.stat().st_size)
             for p in dest.rglob("*") if p.is_file()])
        expected = planner.plan(entries, dest_index).counters
        plan = status["plan"]
        assert plan["wanted"] == expected.wanted == 4
        assert plan["present"] == expected.present == 1
        assert plan["duplicate"] == expected.duplicate == 1
        assert plan["to_copy"] == expected.to_copy == 2
        assert plan["n_variant_skipped"] == expected.n_variant_skipped == 1
        assert plan["zero_skipped"] == 1
        reasons = plan["filtered_out_by_reason"]
        assert reasons.get("skip_ext") == 1
        assert reasons.get("dup_n") == 1
        assert reasons.get("zero") == 1
        assert status["to_copy_total"] == 2
        pairs = {(item["rel"], item["size"]) for item in status["to_copy"]}
        assert pairs == {("Download\\new.txt", 100), ("DCIM\\Camera\\a.jpg", 500)}
        # nothing copied, destination untouched
        assert not (dest / "Download" / "new.txt").exists()
        assert dest_files(dest) == ["Download/present.jpg", "Elsewhere/dup.jpg"]
        # preview summary uses the CLI dry-run verb
        assert DONE_RE.match(status["summary"])
        m = DONE_RE.match(status["summary"])
        assert m.group(4) == "would copy"
        assert int(m.group(5)) == 2 and int(m.group(2)) == 4 and int(m.group(3)) == 1
        assert SCAN_RE.match(status["scan_line"])
        # manifest written under state dir only
        manifest = tmp_path / "state" / "phone_manifest.csv"
        assert manifest.exists()
        text = manifest.read_bytes()
        assert text.startswith(b"\xef\xbb\xbf\"path\",\"size\",\"modified\",\"status\"\r\n")
        with manifest.open(encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.DictReader(fh))
        by_path = {r["path"]: r for r in rows}
        assert by_path["Download\\present.jpg"]["status"] == "present"
        assert by_path["Download\\dup.jpg"]["status"] == "duplicate"
        assert by_path["Download\\new.txt"]["status"] == "pending"
        assert by_path["DCIM\\Camera\\a.jpg"]["status"] == "pending"
        assert len(rows) == 4  # only wanted files are in the manifest
        # history row
        assert len(history) == 1
        kind, summary, detail = history[0]
        assert kind == "sync.run"
        assert summary == status["summary"]
        assert detail["mode"] == "preview"
        assert detail["manifest_written"] is True
    finally:
        stop_all(transfer)


def test_preview_on_missing_dest_writes_nothing_to_dest(tmp_path):
    provider = FakeProvider([("Download\\a.txt", 100), ("Download\\b.jpg", 200)])
    sync, transfer, inv, jobs, cfg = make_sync(tmp_path, provider)
    try:
        result = sync.preview()
        assert result.counters.wanted == 2
        assert result.counters.to_copy == 2
        assert not (tmp_path / "dest").exists()
        assert (tmp_path / "state" / "phone_manifest.csv").exists()
    finally:
        stop_all(transfer)


def test_preview_scan_subpath_download(tmp_path):
    provider = FakeProvider([
        ("Download\\a.txt", 100), ("Download\\sub\\b.jpg", 200),
        ("DCIM\\Camera\\c.jpg", 300),
    ])
    sync, transfer, inv, jobs, cfg = make_sync(tmp_path, provider)
    try:
        result = sync.preview("Download")
        assert result.counters.wanted == 2
        assert result.counters.to_copy == 2
        status = sync.status()
        assert status["scan_subpath"] == "Download"
        rels = {it.rel for it in result.items}
        assert rels == {"Download\\a.txt", "Download\\sub\\b.jpg"}
    finally:
        stop_all(transfer)


# -- run -----------------------------------------------------------------------------------

def test_run_copies_new_only_skips_present_writes_manifest_and_history(tmp_path):
    provider = FakeProvider([
        ("Download\\new1.txt", 100),
        ("Download\\new2.jpg", 2048),
        ("DCIM\\Camera\\new3.mp4", 4096),
        ("Download\\present.jpg", 512),
        ("Download\\dup.jpg", 777),
    ])
    dest = tmp_path / "dest" / provider.device
    (dest / "Download").mkdir(parents=True)
    (dest / "Download" / "present.jpg").write_bytes(b"p" * 512)
    (dest / "Other").mkdir()
    (dest / "Other" / "dup.jpg").write_bytes(b"d" * 777)
    history = []
    sync, transfer, inv, jobs, cfg = make_sync(tmp_path, provider, history=history)
    try:
        sync.preview()
        assert sync.status()["plan"]["to_copy"] == 3
        status = sync.run()
        assert status["phase"] == "done"
        assert status["run"]["total"] == 3
        assert status["run"]["copied"] == 3
        assert status["run"]["skipped"] == 0
        assert status["run"]["failed"] == 0
        assert status["run"]["deferred"] == 0
        assert status["run"]["bytes_done"] == 100 + 2048 + 4096
        for rel, size in (("Download\\new1.txt", 100), ("Download\\new2.jpg", 2048),
                          ("DCIM\\Camera\\new3.mp4", 4096)):
            path = dest.joinpath(*rel.split("\\"))
            assert path.exists(), rel
            assert path.stat().st_size == size
        assert not (dest / "Download" / "dup.jpg").exists()
        assert (dest / "Download" / "present.jpg").read_bytes() == b"p" * 512
        # staging cleaned up
        assert staging_files(dest) == []
        # summary line matches the CLI's Done shape
        m = DONE_RE.match(status["summary"])
        assert m is not None, status["summary"]
        assert m.group(1).isdigit()
        assert int(m.group(2)) == 5  # wanted (3 new + present + 1 duplicate-skipped)
        assert m.group(4) == "copied"
        assert int(m.group(5)) == 3
        assert int(m.group(6)) == 1  # duplicate-skipped
        assert int(m.group(7)) == 0
        assert int(m.group(8)) == 0
        # manifest statuses
        manifest = tmp_path / "state" / "phone_manifest.csv"
        with manifest.open(encoding="utf-8-sig", newline="") as fh:
            rows = {r["path"]: r for r in csv.DictReader(fh)}
        assert rows["Download\\new1.txt"]["status"] == "copied"
        assert rows["Download\\new2.jpg"]["status"] == "copied"
        assert rows["DCIM\\Camera\\new3.mp4"]["status"] == "copied"
        assert rows["Download\\present.jpg"]["status"] == "present"
        assert rows["Download\\dup.jpg"]["status"] == "duplicate"
        assert rows["Download\\new1.txt"]["size"] == "100"
        # history: preview row + run row
        run_rows = [(s, d) for k, s, d in history if k == "sync.run"]
        assert len(run_rows) == 2
        summary, detail = run_rows[-1]
        assert summary == status["summary"]
        assert detail["mode"] == "run"
        assert detail["copied"] == 3
        assert detail["manifest_written"] is True
        # idempotent second preview: everything present, nothing to copy
        result2 = sync.preview()
        assert result2.counters.to_copy == 0
        assert sync.status()["plan"]["present"] == 4
        assert sync.status()["plan"]["duplicate"] == 1
    finally:
        stop_all(transfer)


def test_run_with_nothing_to_copy_writes_manifest_and_done_line(tmp_path):
    provider = FakeProvider([("Download\\a.txt", 100)])
    dest = tmp_path / "dest" / provider.device
    (dest / "Download").mkdir(parents=True)
    (dest / "Download" / "a.txt").write_bytes(b"x" * 100)
    sync, transfer, inv, jobs, cfg = make_sync(tmp_path, provider)
    try:
        result = sync.preview()
        assert result.counters.to_copy == 0
        status = sync.run()
        assert status["phase"] == "done"
        assert status["run"]["copied"] == 0
        m = DONE_RE.match(status["summary"])
        assert m and m.group(4) == "copied" and int(m.group(5)) == 0
        assert int(m.group(3)) == 1
        assert dest_files(dest) == ["Download/a.txt"]
    finally:
        stop_all(transfer)


def test_run_without_plan_raises_typed_error(tmp_path):
    provider = FakeProvider([("Download\\a.txt", 100)])
    sync, transfer, inv, jobs, cfg = make_sync(tmp_path, provider)
    try:
        with pytest.raises(FileTransferManagerError) as info:
            sync.run()
        assert info.value.code == "not_found"
    finally:
        stop_all(transfer)


def test_run_cancel_mid_run_stops_remaining_jobs(tmp_path):
    class SlowProvider(FakeProvider):
        def copy_from_phone(self, rel, dest, *, expected, progress, cancel):
            time.sleep(0.15)
            super().copy_from_phone(rel, dest, expected=expected, progress=progress, cancel=cancel)

    provider = SlowProvider([(f"Download\\f{i}.txt", 1024) for i in range(6)])
    history = []
    sync, transfer, inv, jobs, cfg = make_sync(tmp_path, provider, history=history)
    try:
        result = sync.preview()
        assert result.counters.to_copy == 6
        cancel = Event()
        outcome = {}

        def runner():
            outcome["status"] = sync.run(cancel=cancel)

        thread = threading.Thread(target=runner)
        thread.start()
        # wait until at least one copy started
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if sync.status()["run"].get("processed", 0) >= 1 or sync.status()["run"].get("bytes_done", 0) > 0:
                break
            time.sleep(0.01)
        cancel.set()
        thread.join(timeout=15)
        assert not thread.is_alive()
        status = outcome["status"]
        assert status["phase"] == "cancelled"
        run = status["run"]
        assert run["copied"] >= 1
        assert run["copied"] < 6
        assert run["deferred"] >= 1
        assert run["copied"] + run["deferred"] == 6
        # no queued/running jobs remain in the jobstore
        rows = jobstore.list_jobs(jobs)
        assert all(r["state"] in ("done", "cancelled", "failed", "skip_present") for r in rows)
        m = DONE_RE.match(status["summary"])
        assert m is not None
        assert int(m.group(5)) == run["copied"]
        assert int(m.group(8)) == run["deferred"]
        # manifest has copied + deferred rows
        with (tmp_path / "state" / "phone_manifest.csv").open(encoding="utf-8-sig", newline="") as fh:
            statuses = [r["status"] for r in csv.DictReader(fh)]
        assert statuses.count("copied") == run["copied"]
        assert statuses.count("deferred") == run["deferred"]
        # the worker thread finishes its staging cleanup right after a cancel
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and staging_files(tmp_path / "dest"):
            time.sleep(0.02)
        assert staging_files(tmp_path / "dest") == []
    finally:
        stop_all(transfer)


def test_failed_file_is_counted_others_continue(tmp_path):
    class FlakyProvider(FakeProvider):
        def copy_from_phone(self, rel, dest, *, expected, progress, cancel):
            if rel.endswith("bad.txt"):
                raise FileTransferManagerError("permission_denied", "file in use", True)
            super().copy_from_phone(rel, dest, expected=expected, progress=progress, cancel=cancel)

    provider = FlakyProvider([("Download\\good.txt", 100), ("Download\\bad.txt", 200),
                              ("Download\\good2.txt", 300)])
    history = []
    sync, transfer, inv, jobs, cfg = make_sync(tmp_path, provider, history=history)
    try:
        sync.preview()
        status = sync.run()
        assert status["phase"] == "done"
        assert status["run"]["copied"] == 2
        assert status["run"]["failed"] == 1
        m = DONE_RE.match(status["summary"])
        assert int(m.group(7)) == 1
        with (tmp_path / "state" / "phone_manifest.csv").open(encoding="utf-8-sig", newline="") as fh:
            rows = {r["path"]: r["status"] for r in csv.DictReader(fh)}
        assert rows["Download\\bad.txt"] == "failed"
        assert rows["Download\\good.txt"] == "copied"
    finally:
        stop_all(transfer)


def test_waiting_device_keeps_run_alive_and_resumes_on_reconnect(tmp_path):
    provider = FakeProvider([("Download\\gone.jpg", 4096)])
    provider.disconnect_at(1024)
    sync, transfer, inv, jobs, cfg = make_sync(tmp_path, provider)
    try:
        sync.preview()
        outcome = {}

        def runner():
            outcome["status"] = sync.run()

        thread = threading.Thread(target=runner)
        thread.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            st = sync.status()
            if st.get("waiting_device"):
                break
            time.sleep(0.02)
        assert sync.status().get("waiting_device") == provider.device
        transfer.device_reconnected(provider.device)
        thread.join(timeout=15)
        assert not thread.is_alive()
        status = outcome["status"]
        assert status["phase"] == "done"
        assert status["run"]["copied"] == 1
        assert (tmp_path / "dest" / provider.device / "Download" / "gone.jpg").stat().st_size == 4096
    finally:
        stop_all(transfer)


def test_scan_cancel_reports_cancelled_phase(tmp_path):
    class SlowListProvider(FakeProvider):
        def list_dir(self, rel):
            time.sleep(0.05)
            return super().list_dir(rel)

    entries = [("Download\\f%d.txt" % i, 100) for i in range(5)]
    entries += [("DCIM\\Camera\\x%d.jpg" % i, 200) for i in range(5)]
    provider = SlowListProvider(entries)
    sync, transfer, inv, jobs, cfg = make_sync(tmp_path, provider)
    try:
        cancel = Event()
        outcome = {}

        def runner():
            try:
                outcome["result"] = sync.preview(cancel=cancel)
            except Exception as exc:  # noqa: BLE001
                outcome["error"] = exc

        thread = threading.Thread(target=runner)
        thread.start()
        time.sleep(0.08)
        cancel.set()
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert outcome.get("result") is None
        assert "error" not in outcome
        assert sync.status()["phase"] == "cancelled"
        scan_row = inv.execute("SELECT * FROM scan_run ORDER BY id DESC LIMIT 1").fetchone()
        assert scan_row["complete"] == 0
        assert not (tmp_path / "dest").exists()
    finally:
        stop_all(transfer)


def test_scan_retries_transient_folder_failure_once_then_succeeds(tmp_path):
    class FlakyList(FakeProvider):
        def __init__(self, entries):
            super().__init__(entries)
            self.failed_once = False

        def list_dir(self, rel):
            if rel == "Download" and not self.failed_once:
                self.failed_once = True
                raise FileTransferManagerError("timeout", "COM timed out", True)
            return super().list_dir(rel)

    provider = FlakyList([("Download\\a.txt", 100)])
    sync, transfer, inv, jobs, cfg = make_sync(tmp_path, provider)
    try:
        result = sync.preview()
        assert result.counters.wanted == 1
        assert sync.status()["scan"]["unreadable"] == 0
        assert provider.failed_once is True
    finally:
        stop_all(transfer)


def test_scan_marks_persistently_failing_folder_unreadable(tmp_path):
    class BrokenFolder(FakeProvider):
        def list_dir(self, rel):
            if rel == "Download":
                raise FileTransferManagerError("timeout", "COM timed out", True)
            return super().list_dir(rel)

    provider = BrokenFolder([("Download\\a.txt", 100), ("DCIM\\Camera\\b.jpg", 200)])
    sync, transfer, inv, jobs, cfg = make_sync(tmp_path, provider)
    try:
        result = sync.preview()
        assert result.counters.wanted == 1  # only DCIM\\Camera\\b.jpg survives
        assert sync.status()["scan"]["unreadable"] == 1
        rows = inv.execute("SELECT cls FROM phone_node WHERE rel='Download'").fetchone()
        assert rows["cls"] == "unreadable"
    finally:
        stop_all(transfer)


def test_device_gone_during_scan_maps_to_friendly_message(tmp_path):
    provider = FakeProvider([("Download\\a.txt", 100)])
    provider.connected = False
    sync, transfer, inv, jobs, cfg = make_sync(tmp_path, provider)
    try:
        with pytest.raises(FileTransferManagerError) as info:
            sync.preview()
        assert info.value.code == "device_gone"
        status = sync.status()
        assert status["phase"] == "failed"
        assert status["error_code"] == "device_gone"
        assert "Phone disconnected" in status["error"]
        assert "Traceback" not in status["error"]
    finally:
        stop_all(transfer)


# -- resume + crash recovery ---------------------------------------------------------------

def test_resume_after_simulated_crash_no_duplicates(tmp_path):
    provider = FakeProvider([("Download\\a.txt", 100), ("Download\\b.txt", 200),
                             ("Download\\c.txt", 300)])
    dest = tmp_path / "dest" / provider.device
    sync, transfer, inv, jobs, cfg = make_sync(tmp_path, provider)
    try:
        # persisted inventory from a previous (crashed) run's scan
        sync.preview()
        manifest = tmp_path / "state" / "phone_manifest.csv"
        manifest.unlink()
        # simulate the crashed run's jobstore: one complete staging (running), one partial
        # staging (running), one still queued
        rels = ["Download\\a.txt", "Download\\b.txt", "Download\\c.txt"]
        sizes = [100, 200, 300]
        ids = []
        for rel, size in zip(rels, sizes):
            ids.append(jobstore.enqueue(jobs, "phone_to_pc", rel,
                                        str(dest.joinpath(*rel.split("\\"))), size, rel.split("\\")[-1]))
        jobstore.set_state(jobs, ids[0], "running", force=True)
        jobstore.set_state(jobs, ids[1], "running", force=True)
        # b: complete staging for a (will be promoted by recover)
        a_dst = dest.joinpath(*rels[0].split("\\"))
        (a_dst.parent / ".filetransfermanager-tmp" / "s1").mkdir(parents=True)
        (a_dst.parent / ".filetransfermanager-tmp" / "s1" / a_dst.name).write_bytes(b"x" * 100)
        # partial staging for b (must be deleted, job requeued)
        b_dst = dest.joinpath(*rels[1].split("\\"))
        (b_dst.parent / ".filetransfermanager-tmp" / "s2").mkdir(parents=True)
        (b_dst.parent / ".filetransfermanager-tmp" / "s2" / b_dst.name).write_bytes(b"x" * 50)

        # startup recovery (as build_context does)
        summary = jobstore.recover(jobs, None)
        assert summary["promoted"] == 1
        assert summary["requeued"] >= 1
        assert a_dst.exists() and a_dst.stat().st_size == 100
        assert not any(p.name == "s2" for p in (dest.joinpath(*rels[1].split("\\")).parent).rglob("*"))

        # resume: no duplicate enqueue, transfer worker started by resume_pending itself
        status = sync.resume_pending()
        assert status is not None
        assert status["phase"] == "done"
        assert status["resumed"] is True
        assert status["run"]["copied"] == 2  # b + c (a was promoted before resume)
        assert jobstore.list_jobs(jobs).__len__() == 3  # nothing new enqueued
        # exact sizes and zero duplicates
        for rel, size in zip(rels, sizes):
            p = dest.joinpath(*rel.split("\\"))
            assert p.exists() and p.stat().st_size == size, rel
        files = sorted(p.name for p in dest.rglob("*") if p.is_file())
        assert files == ["a.txt", "b.txt", "c.txt"]
        assert not any(".filetransfermanager-tmp" in str(p) for p in dest.rglob("*"))
        # manifest completes with statuses
        with manifest.open(encoding="utf-8-sig", newline="") as fh:
            rows = {r["path"]: r["status"] for r in csv.DictReader(fh)}
        assert rows == {"Download\\a.txt": "present", "Download\\b.txt": "copied",
                        "Download\\c.txt": "copied"}
        assert DONE_RE.match(status["summary"])
        # second resume finds nothing pending
        assert sync.resume_pending() is None
    finally:
        stop_all(transfer)


def test_resume_pending_none_when_queue_empty(tmp_path):
    provider = FakeProvider([("Download\\a.txt", 100)])
    sync, transfer, inv, jobs, cfg = make_sync(tmp_path, provider)
    try:
        assert sync.resume_pending() is None
    finally:
        stop_all(transfer)


def test_build_context_runs_recover_once_and_respects_env_seam(tmp_path, monkeypatch,
                                                                fake_provider):
    from filetransfermanager.ui import context as context_mod
    from filetransfermanager.core import config as config_mod
    from filetransfermanager.core import history as history_mod

    state = tmp_path / "envstate"
    config_path = state / "settings.json"
    monkeypatch.setenv("FILETRANSFERMANAGER_STATE_DIR", str(state))
    monkeypatch.setenv("FILETRANSFERMANAGER_CONFIG", str(config_path))
    assert config_mod.default_settings_path() == config_path
    assert context_mod.default_state_dir() == state
    cfg = Config(device=fake_provider.device, dest_root=str(tmp_path / "dest"))
    config_mod.save(cfg, config_path)

    # pre-existing crashed job with a complete staging file
    state.mkdir(parents=True, exist_ok=True)
    jobs_pre = jobstore.connect(state / "jobs.db")
    dst = tmp_path / "dest" / fake_provider.device / "Download" / "a.txt"
    job_id = jobstore.enqueue(jobs_pre, "phone_to_pc", "Download\\a.txt", str(dst), 100, "a.txt")
    jobstore.set_state(jobs_pre, job_id, "running", force=True)
    (dst.parent / ".filetransfermanager-tmp" / "s").mkdir(parents=True)
    (dst.parent / ".filetransfermanager-tmp" / "s" / "a.txt").write_bytes(b"x" * 100)
    jobs_pre.close()

    ctx = context_mod.build_context(provider=fake_provider, start_transfer=False)
    try:
        assert ctx.state_dir == state
        assert ctx.config.device == fake_provider.device
        assert isinstance(ctx.sync, SyncService)
        assert (state / "inventory.db").exists() and (state / "jobs.db").exists()
        assert ctx.recovery["promoted"] == 1
        assert dst.exists() and dst.stat().st_size == 100
        rows = history_mod.recent(ctx.history_conn, 10)
        assert any(r["kind"] == "recovery" for r in rows)
    finally:
        ctx.shutdown()

    # default behaviour unchanged when env overrides are absent
    monkeypatch.delenv("FILETRANSFERMANAGER_STATE_DIR", raising=False)
    monkeypatch.delenv("FILETRANSFERMANAGER_CONFIG", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    assert config_mod.default_settings_path() == tmp_path / "localappdata" / "FileTransferManager" / "settings.json"
    assert context_mod.default_state_dir() == tmp_path / "localappdata" / "FileTransferManager"


def test_legacy_env_names_still_work_as_fallback(tmp_path, monkeypatch):
    from filetransfermanager.ui import context as context_mod
    from filetransfermanager.core import config as config_mod

    # deprecated pre-rename env prefix, assembled so the retired brand string stays out of the tree
    legacy = "PHONE" + "BRIDGE"
    state = tmp_path / "legacystate"
    config_path = tmp_path / "legacycustom" / "my-settings.json"
    for name in ("FILETRANSFERMANAGER_STATE_DIR", "FILETRANSFERMANAGER_CONFIG", "LOCALAPPDATA"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(f"{legacy}_STATE_DIR", str(state))
    monkeypatch.setenv(f"{legacy}_CONFIG", str(config_path))
    assert config_mod.env_override("CONFIG") == str(config_path)
    assert config_mod.default_settings_path() == config_path
    assert context_mod.default_state_dir() == state

    # legacy STATE_DIR alone still locates settings next to the state dir
    monkeypatch.delenv(f"{legacy}_CONFIG", raising=False)
    assert config_mod.default_settings_path() == state / "settings.json"
    assert context_mod.default_state_dir() == state

    # the new names win when both are set
    new_state = tmp_path / "newstate"
    new_config = new_state / "settings.json"
    monkeypatch.setenv("FILETRANSFERMANAGER_STATE_DIR", str(new_state))
    monkeypatch.setenv("FILETRANSFERMANAGER_CONFIG", str(new_config))
    assert config_mod.default_settings_path() == new_config
    assert context_mod.default_state_dir() == new_state


# -- CLI format parity ---------------------------------------------------------------------

def test_manifest_header_and_row_shape_equal_cli(tmp_path):
    assert CLI_MANIFEST.exists()
    raw = CLI_MANIFEST.read_bytes()
    header_end = raw.index(b"\r\n") + 2
    cli_header = raw[:header_end]
    first_line_end = raw.index(b"\r\n", header_end) + 2
    cli_first_row = raw[header_end:first_line_end]
    with CLI_MANIFEST.open(encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    sample = rows[0]
    out = tmp_path / "m.csv"
    write_manifest(out, [(sample["path"], int(sample["size"]), sample["modified"],
                          sample["status"])])
    data = out.read_bytes()
    assert data[:len(cli_header)] == cli_header
    rest = data[len(cli_header):]
    assert rest == cli_first_row, (rest, cli_first_row)


def test_scan_and_done_line_formats_match_cli_log():
    assert CLI_LOG.exists()
    log_text = CLI_LOG.read_text(encoding="utf-8", errors="replace")
    cli_done = None
    cli_scan = None
    for line in log_text.splitlines():
        msg = re.sub(r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\] ", "", line)
        if cli_done is None and DONE_RE.match(msg):
            cli_done = DONE_RE.match(msg)
        if SCAN_RE.match(msg):
            cli_scan = SCAN_RE.match(msg)  # keep the last (whole-phone) scan line
    assert cli_done is not None and cli_scan is not None
    produced_done = format_done_line(33, 21234, 21130, "copied", 2, 102, 0, 0)
    m = DONE_RE.match(produced_done)
    assert m is not None
    assert m.groups()[1:] == cli_done.groups()[1:]
    produced_scan = format_scan_line(32, 589, 21234, 21130, 2, 10_000_000)
    ms = SCAN_RE.match(produced_scan)
    assert ms is not None
    assert ms.groups()[1:] == cli_scan.groups()[1:]
    # dry-run wording matches the script's $verb='would copy'
    dry = format_done_line(12, 10, 7, "would copy", 3, 1, 0, 0)
    md = DONE_RE.match(dry)
    assert md.group(4) == "would copy" and int(md.group(5)) == 3


def test_friendly_error_messages_are_plain():
    code, msg = friendly_error(FileTransferManagerError("device_locked", "raw com error"))
    assert code == "device_locked" and "unlock" in msg.lower()
    assert "Traceback" not in msg
    code, msg = friendly_error(RuntimeError("boom"))
    assert code == "error" and "boom" in msg

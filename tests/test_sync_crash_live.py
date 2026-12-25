"""Phase 5 live kill-mid-sync crash/resume test (marker: phone).

Spawns spikes/phase5_crash_harness.py (production build_context + SyncService) with
FILETRANSFERMANAGER_STATE_DIR / FILETRANSFERMANAGER_CONFIG pointing at a temp state/settings dir and a temp
dest_root; scans Download, runs a real phone->PC sync into the temp dest; the parent hard-kills
the child (taskkill /F) after >= 3 files are copied, checks leftover jobs, then relaunches the
harness in --resume mode (build_context runs jobstore.recover once + SyncService.resume_pending)
and asserts exact sizes, zero duplicates, completed manifest and Done summary.

Never touches D:\\Synology-Filtered; only reads the phone."""
from __future__ import annotations

import csv
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from filetransfermanager.core import jobstore
from filetransfermanager.core.config import Config, save as save_config
from filetransfermanager.core.errors import FileTransferManagerError
from filetransfermanager.mtp.shell_com import ShellComProvider

DEVICE = "A34 milik Farhan"
PROJECT = Path(__file__).resolve().parents[1]
HARNESS = PROJECT / "spikes" / "phase5_crash_harness.py"
DONE_RE = re.compile(
    r"^=== Done in (\d+)s \| on phone \(wanted\)=(\d+) \| already present=(\d+) \| "
    r"([a-z ]+)=(\d+) \| duplicate-skipped=(\d+) \| failed=(\d+) \| deferred=(\d+)$")


def _probe_phone():
    provider = ShellComProvider(DEVICE)
    try:
        for _attempt in range(3):
            try:
                if DEVICE in provider.devices():
                    return True
            except FileTransferManagerError:
                pass
            time.sleep(10)
        return False
    finally:
        provider.close()


@pytest.mark.phone
def test_kill_mid_sync_then_resume_no_duplicates(tmp_path):
    if not _probe_phone():
        pytest.skip("Phone not visible: A34 milik Farhan")
    state = tmp_path / "state"
    state.mkdir(parents=True)
    dest_root = tmp_path / "dest"
    cfg = Config(device=DEVICE, dest_root=str(dest_root))
    config_path = state / "settings.json"
    save_config(cfg, config_path)
    env = dict(os.environ)
    env["FILETRANSFERMANAGER_STATE_DIR"] = str(state)
    env["FILETRANSFERMANAGER_CONFIG"] = str(config_path)
    status_path = state / "status.json"
    plan_path = state / "plan.json"
    result_path = state / "result.json"

    # ---- child 1: scan Download -> preview -> run (killed mid-sync) ----
    child = subprocess.Popen(
        [sys.executable, str(HARNESS)], env=env, cwd=str(PROJECT),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    timeline: list[tuple[float, str]] = []
    t0 = time.monotonic()
    killed_at = None
    plan_seen = None
    try:
        deadline = t0 + 180
        while time.monotonic() < deadline:
            if plan_path.exists() and plan_seen is None:
                try:
                    plan_seen = json.loads(plan_path.read_text(encoding="utf-8"))
                    timeline.append((time.monotonic() - t0, "plan written"))
                except (OSError, ValueError):
                    pass
            if status_path.exists():
                try:
                    st = json.loads(status_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    st = None
                if st and st.get("phase") == "running":
                    run = st.get("run") or {}
                    if int(run.get("copied", 0)) >= 3:
                        killed_at = time.monotonic() - t0
                        timeline.append((killed_at, f"kill: copied={run.get('copied')} "
                                                    f"processed={run.get('processed')}/{run.get('total')}"))
                        subprocess.run(["taskkill", "/F", "/PID", str(child.pid)],
                                       capture_output=True, text=True)
                        break
            if child.poll() is not None:
                break
            time.sleep(0.02)
        if killed_at is None:
            # child finished before we could kill it
            out, err = child.communicate(timeout=30)
            result = json.loads(result_path.read_text(encoding="utf-8")) if result_path.exists() else {}
            pytest.fail(f"child exited before kill (rc={child.returncode}): {result.get('phase')} "
                        f"{result.get('summary')} stderr={err[-500:]}")
        child.wait(timeout=20)
        timeline.append((time.monotonic() - t0, f"child exited rc={child.returncode}"))
    finally:
        if child.poll() is None:
            subprocess.run(["taskkill", "/F", "/PID", str(child.pid)], capture_output=True)
            child.wait(timeout=20)

    assert plan_seen is not None, "harness never wrote plan.json"
    to_copy = plan_seen["to_copy"]
    assert plan_seen["to_copy_total"] == len(to_copy) >= 4
    planned = {item["rel"]: int(item["size"]) for item in to_copy}

    # ---- inspect state after the hard kill ----
    jobs_path = state / "jobs.db"
    assert jobs_path.exists()
    conn = sqlite3.connect(str(jobs_path))
    try:
        rows = conn.execute("SELECT src,dst,size,state FROM job").fetchall()
    finally:
        conn.close()
    states = [r[3] for r in rows]
    in_flight = [s for s in states if s in ("queued", "running", "verifying")]
    done_before = states.count("done")
    timeline.append((time.monotonic() - t0,
                     f"after kill: jobs={len(rows)} states done={done_before} queued={states.count('queued')} "
                     f"running={states.count('running')} cancelled={states.count('cancelled')}"))
    assert len(rows) == len(planned)
    assert in_flight, f"expected leftover queued/running jobs after kill, states={states}"
    assert done_before >= 3
    staging_leftovers = [p for p in (dest_root / DEVICE).rglob("*")
                         if ".filetransfermanager-tmp" in p.parts]
    timeline.append((time.monotonic() - t0,
                     f"staging paths present after kill: {len(staging_leftovers)}"))

    # ---- child 2: resume (build_context recover() once + resume_pending) ----
    resumed = subprocess.run(
        [sys.executable, str(HARNESS), "--resume"], env=env, cwd=str(PROJECT),
        capture_output=True, text=True, timeout=1800)
    timeline.append((time.monotonic() - t0, f"resume exit rc={resumed.returncode}"))
    assert resumed.returncode == 0, f"resume failed: stdout={resumed.stdout[-1000:]} stderr={resumed.stderr[-2000:]}"
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result["phase"] == "done", result.get("error")
    assert result["resumed"] is True
    assert (result.get("recovery") or {}).get("requeued", 0) >= 1
    assert DONE_RE.match(result["summary"]), result["summary"]
    m = DONE_RE.match(result["summary"])
    assert int(m.group(7)) == 0 and int(m.group(8)) == 0  # failed=0 deferred=0

    # ---- destination: exact sizes, zero duplicates, no staging leftovers ----
    dest_dir = dest_root / DEVICE
    files = [p for p in dest_dir.rglob("*") if p.is_file()]
    rels = {str(p.relative_to(dest_dir)).replace("\\", "/").casefold() for p in files}
    assert not any(".filetransfermanager-tmp" in p.parts for p in dest_dir.rglob("*")), "staging leftovers"
    expected_rel = {rel.replace("\\", "/").casefold() for rel in planned}
    assert rels == expected_rel, f"unexpected dest files: {sorted(rels - expected_rel)[:5]} missing={sorted(expected_rel - rels)[:5]}"
    assert len(files) == len(planned)
    # no keep-both renames: "(2)" files exist only when the phone file itself is named "(2)"
    expected_paren = {rel.replace("\\", "/").casefold() for rel in planned if "(2)" in rel}
    actual_paren = {str(p.relative_to(dest_dir)).replace("\\", "/").casefold()
                    for p in files if "(2)" in p.stem}
    assert actual_paren == expected_paren
    for rel, size in planned.items():
        p = dest_dir.joinpath(*rel.split("\\"))
        assert p.exists(), rel
        assert p.stat().st_size == size, (rel, p.stat().st_size, size)

    # ---- manifest completes with statuses; history has recovery + sync.run ----
    manifest = state / "phone_manifest.csv"
    assert manifest.exists()
    with manifest.open(encoding="utf-8-sig", newline="") as fh:
        rows_m = list(csv.DictReader(fh))
    assert len(rows_m) == int(plan_seen["plan"]["wanted"])
    by_path = {r["path"]: r["status"] for r in rows_m}
    assert {r["status"] for r in rows_m} <= {"copied", "present"}
    for rel in planned:
        assert by_path.get(rel) in ("copied", "present"), rel
    hconn = sqlite3.connect(str(jobs_path))
    try:
        kinds = [r[0] for r in hconn.execute("SELECT kind FROM history").fetchall()]
        summaries = [r[0] for r in hconn.execute("SELECT summary FROM history WHERE kind='sync.run'").fetchall()]
    finally:
        hconn.close()
    assert "recovery" in kinds
    assert result["summary"] in summaries
    timeline.append((time.monotonic() - t0,
                     f"resume ok: copied={result['run']['copied']} present={result['run']['skipped']} "
                     f"files={len(files)} manifest_rows={len(rows_m)}"))
    print("crash timeline:", timeline)
    print("resume summary:", result["summary"])

"""Real-phone read-only contract tests. Marked phone and skipped when absent."""
from __future__ import annotations

import csv
import secrets
import time
import unicodedata
from pathlib import Path
from threading import Event

import pytest

from filetransfermanager.core.errors import FileTransferManagerError
from filetransfermanager.core.inventory import connect, scan_phone, counts_by_cls, keep_stats
from filetransfermanager.mtp.shell_com import ShellComProvider

DEVICE = "A34 milik Farhan"
PROJECT = Path(__file__).resolve().parents[1]
FIXTURES = PROJECT / "tests" / "fixtures"


@pytest.fixture(scope="module")
def live_provider():
    provider = ShellComProvider(DEVICE)
    for attempt in range(3):
        try:
            devices = provider.devices()
            if DEVICE in devices:
                yield provider
                provider.close()
                return
        except FileTransferManagerError:
            pass
        time.sleep(30)
    provider.close()
    pytest.skip("Phone not visible after 3 attempts (~30 s apart): A34 milik Farhan")


@pytest.mark.phone
def test_phone_contract_devices_download_unicode_and_copy(live_provider, tmp_path):
    assert DEVICE in live_provider.devices()
    rows = live_provider.list_dir("Download")
    assert rows
    assert all(isinstance(r.size, int) for r in rows)
    candidates = [r for r in rows if not r.is_dir and 0 < r.size <= 200 * 1024]
    assert candidates
    candidate = candidates[0]
    out = PROJECT / "spikes" / "tmp" / "phase2_contract" / candidate.name
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    start = time.monotonic()
    live_provider.copy_from_phone(candidate.rel, out, expected=candidate.size,
                                  progress=lambda done, total: None, cancel=Event())
    elapsed = time.monotonic() - start
    assert out.exists() and out.stat().st_size == candidate.size
    print(f"contract copy: name={candidate.name!r} size={candidate.size} seconds={elapsed:.3f}")


@pytest.mark.phone
def test_full_scan_fixture_parity(live_provider, tmp_path):
    conn = connect(tmp_path / "phone_inventory.db")
    start = time.monotonic()
    sid = scan_phone(live_provider, conn, DEVICE,
                     progress=lambda done, total: print(f"scan progress {done}") if done % 20 == 0 else None)
    elapsed = time.monotonic() - start
    stats = keep_stats(conn)
    cls_counts = counts_by_cls(conn)
    live = {row["rel"].replace("/", "\\").lower(): row["cls"]
            for row in conn.execute("SELECT rel,cls FROM phone_node")}
    fixture = {}
    mismatches = fixture_only = 0
    from filetransfermanager.core.models import Class
    from filetransfermanager.core.rules import classify, folder_allowed, KEEP_EXTS, is_n_variant
    with (FIXTURES / "phone_full_scan.tsv").open("r", encoding="utf-8-sig", newline="") as handle:
        for cls_name, rel, size_text, ext in csv.reader(handle, delimiter="\t"):
            key = unicodedata.normalize("NFC", rel).replace("/", "\\").lower().strip("\\")
            fixture[key] = cls_name
            if key not in live:
                fixture_only += 1
                continue
            name = rel.replace("/", "\\").rsplit("\\", 1)[-1]
            size = int(size_text)
            if size < 0:
                expected = Class.SIZE_UNKNOWN
            elif cls_name == "COVER":
                expected = Class.KEEP
            elif cls_name == "SKIPDIR_KEEP":
                expected = Class.KEEP if folder_allowed(rel) else Class.SKIP_DIR
            elif cls_name == "SKIPDIR_OTHER":
                expected = Class.KEEP if folder_allowed(rel) else Class.SKIP_DIR
            elif cls_name == "OTHER":
                expected = Class.SKIP_HIDDEN if name.startswith(".") else (Class.KEEP if ext in ("crypt14", "crypt13", "") else Class.SKIP_EXT)
            else:
                expected = Class.SKIP_HIDDEN
            actual = live[key]
            if actual != expected.value:
                mismatches += 1
    phone_only = sum(1 for rel in live if rel not in fixture)
    in_both = len(fixture) - fixture_only
    print(f"scan sid={sid} folders={stats['folders']} items={stats['files'] + stats['folders']} files={stats['files']} seconds={elapsed:.3f}")
    print(f"parity in_both={in_both} fixture_only={fixture_only} phone_only={phone_only} mismatches={mismatches}")
    print(f"keep={cls_counts.get('keep', 0)} class_counts={cls_counts}")
    assert stats["folders"] >= 1900
    assert mismatches == 0
    assert fixture_only <= 500
    assert phone_only <= 5000


@pytest.mark.phone
def test_phase3_minimal_bidirectional_copy_and_cleanup(live_provider):
    """One download-to-PC copy, one uniquely named upload, and delete of only that file."""
    rows = live_provider.list_dir("Download")
    candidates = [r for r in rows if not r.is_dir and 0 < r.size <= 200 * 1024]
    assert candidates
    candidate = candidates[0]
    out_dir = PROJECT / "spikes" / "tmp" / "phase3"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / candidate.name
    if out.exists():
        out.unlink()
    t0 = time.monotonic()
    live_provider.copy_from_phone(candidate.rel, out, expected=candidate.size,
                                  progress=lambda done, total: None, cancel=Event())
    phone_to_pc_s = time.monotonic() - t0
    assert out.is_file() and out.stat().st_size == candidate.size
    print(f"P3 phone→PC: name={candidate.name!r} size={candidate.size} seconds={phone_to_pc_s:.3f}")

    test_name = f"filetransfermanager_p3_{secrets.token_hex(3)}.txt"
    src = PROJECT / "spikes" / "tmp" / test_name
    src.write_bytes(b"filetransfermanager-phase3\n")
    t1 = time.monotonic()
    try:
        live_provider.copy_to_phone(src, "Download", lambda done, total: None, Event())
        print("P3 timing:", getattr(live_provider, "last_phone_to_phone_timing", {}))
        pc_to_phone_s = time.monotonic() - t1
        entries = live_provider.list_dir("Download")
        entry = next((r for r in entries if r.name == test_name), None)
        assert entry is not None and entry.size == src.stat().st_size
        print(f"P3 PC→phone: name={test_name} size={entry.size} seconds={pc_to_phone_s:.3f}")
        t2 = time.monotonic()
        live_provider.delete_on_phone(f"Download\\{test_name}")
        remaining = [r for r in live_provider.list_dir("Download") if r.name == test_name]
        delete_s = time.monotonic() - t2
        print(f"P3 delete: name={test_name} remaining={len(remaining)} seconds={delete_s:.3f}")
        assert not remaining
        print("P3 cleanup: verified deleted")
    finally:
        try:
            live_provider.delete_on_phone(f"Download\\{test_name}")
        except FileTransferManagerError as exc:
            print(f"P3 cleanup delete attempt: {exc.code}: {exc.detail}")
        except Exception as exc:
            print(f"P3 cleanup delete attempt: exception={exc!r}")
        try:
            remaining = [r.name for r in live_provider.list_dir("Download") if r.name == test_name]
        except Exception as exc:
            remaining = [f"re-list failed: {exc!r}"]
        print(f"P3 final cleanup: exact_name={test_name} remaining={remaining}")
        if src.exists():
            src.unlink()


@pytest.mark.phone
def test_wpd_upload_roundtrip_sizes_and_cleanup(live_provider):
    """WPD upload 0 B, 55 B, 1 MB, and 10 MB; Shell verify/download/delete each file."""
    created: list[str] = []
    src_dir = PROJECT / "spikes" / "tmp" / "wpd_roundtrip"
    src_dir.mkdir(parents=True, exist_ok=True)
    sizes = (0, 55, 1024 * 1024, 10 * 1024 * 1024)
    try:
        for index, size in enumerate(sizes):
            name = f"filetransfermanager_wpd_{secrets.token_hex(4)}_{index}.bin"
            src = src_dir / name
            payload = bytes(((i + index * 17) * 31) & 0xff for i in range(size))
            src.write_bytes(payload)
            created.append(name)
            sha_before = src.read_bytes()
            digest_before = __import__('hashlib').sha256(sha_before).hexdigest()

            t0 = time.monotonic()
            live_provider.copy_to_phone(src, "Download", lambda done, total: None, Event(), target_name=name)
            upload_s = time.monotonic() - t0
            rows = live_provider.list_dir("Download")
            entry = next((r for r in rows if r.name == name), None)
            assert entry is not None and entry.size == size

            if size == 55:
                try:
                    live_provider.copy_to_phone(src, "Download", lambda done, total: None, Event(), target_name=name)
                    raise AssertionError("second upload unexpectedly succeeded")
                except FileTransferManagerError as exc:
                    assert exc.code == "target_exists"
                    rows_again = live_provider.list_dir("Download")
                    matches = [r for r in rows_again if r.name == name]
                    assert len(matches) == 1 and matches[0].size == 55
                    print("WPD existing-target conflict: target_exists one object retained")

            out = src_dir / (name + ".download")

            t1 = time.monotonic()
            live_provider.copy_from_phone(f"Download\\{name}", out, expected=size,
                                          progress=lambda done, total: None, cancel=Event())
            download_s = time.monotonic() - t1
            digest_after = __import__('hashlib').sha256(out.read_bytes()).hexdigest()
            assert digest_after == digest_before
            print(f"WPD roundtrip: size={size} upload_s={upload_s:.3f} download_s={download_s:.3f} sha256={digest_after} timing={getattr(live_provider, 'last_phone_to_phone_timing', {})}")
    finally:
        for name in created:
            try:
                live_provider.delete_on_phone(f"Download\\{name}")
            except Exception as exc:
                print(f"WPD cleanup delete failed: {name}: {exc!r}")
            try:
                remaining = [r.name for r in live_provider.list_dir("Download") if r.name == name]
            except Exception as exc:
                remaining = [f"re-list failed: {exc!r}"]
            print(f"WPD cleanup: name={name} remaining={remaining}")
        for path in src_dir.glob("filetransfermanager_wpd_*"):
            try:
                path.unlink()
            except Exception:
                pass


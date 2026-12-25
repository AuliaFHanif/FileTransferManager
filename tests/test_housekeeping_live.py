"""Phase 4b live tests (marker: phone) — housekeeping inside FileTransferManagerTest + real thumbnail."""
from __future__ import annotations

import secrets
import time
import unicodedata
from pathlib import Path
from threading import Event

import pytest

from filetransfermanager.core.errors import FileTransferManagerError
from filetransfermanager.mtp.shell_com import ShellComProvider

DEVICE = "A34 milik Farhan"
PROJECT = Path(__file__).resolve().parents[1]


def _nfc(value: str) -> str:
    return unicodedata.normalize("NFC", value)


def _names(provider, rel: str) -> set[str]:
    return {_nfc(row.name) for row in provider.list_dir(rel)}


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
def test_phase4b_housekeeping_live(live_provider):
    """Create FileTransferManagerTest in Download, rename it, upload+delete a tiny file, remove folder.

    Confirms nothing else in Download changed (name set identical before/after) and cleans up
    every test artifact in `finally`.
    """
    folder = "FileTransferManagerTest"
    renamed = "FileTransferManagerTest_renamed"
    name = f"filetransfermanager_p4b_{secrets.token_hex(4)}.txt"
    src = PROJECT / "spikes" / "tmp" / name
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(b"filetransfermanager phase4b\n")

    # Pre-clean leftovers from an earlier interrupted run (only our own exact names).
    initial = _names(live_provider, "Download")
    for leftover in (folder, renamed):
        if leftover in initial:
            try:
                live_provider.delete_on_phone(f"Download\\{leftover}")
                print(f"Phase4b live pre-clean removed leftover {leftover}")
            except Exception as exc:  # noqa: BLE001
                print(f"Phase4b live pre-clean failed for {leftover}: {exc!r}")

    baseline = _names(live_provider, "Download")
    baseline_count = len(live_provider.list_dir("Download"))
    print(f"Phase4b live baseline Download items={baseline_count}")

    try:
        t0 = time.monotonic()
        created = live_provider.ensure_folder(f"Download\\{folder}")
        after_create = _names(live_provider, "Download")
        assert folder in after_create, "ensure_folder did not create FileTransferManagerTest"
        assert created is True, "ensure_folder reported the fresh folder already existed"
        print(f"Phase4b live new folder: {folder} created={created} seconds={time.monotonic() - t0:.2f}")

        t1 = time.monotonic()
        ok = live_provider.shell_rename(f"Download\\{folder}", renamed)
        assert ok is True, "shell_rename returned False"
        after_rename = _names(live_provider, "Download")
        assert renamed in after_rename and folder not in after_rename, sorted(after_rename)
        print(f"Phase4b live rename: {folder} -> {renamed} seconds={time.monotonic() - t1:.2f}")

        # Upload a tiny uniquely-named file inside the renamed test folder.
        t2 = time.monotonic()
        live_provider.copy_to_phone(src, f"Download\\{renamed}", lambda done, total: None,
                                    Event(), target_name=name)
        inside = {_nfc(r.name): r for r in live_provider.list_dir(f"Download\\{renamed}")}
        assert name in inside, f"upload missing inside {renamed}: {sorted(inside)}"
        assert inside[name].size == src.stat().st_size
        print(f"Phase4b live upload: {name} size={inside[name].size} seconds={time.monotonic() - t2:.2f}")

        t3 = time.monotonic()
        live_provider.delete_on_phone(f"Download\\{renamed}\\{name}")
        inside_after = _names(live_provider, f"Download\\{renamed}")
        assert name not in inside_after, "file still present after delete_on_phone"
        print(f"Phase4b live delete file: {name} seconds={time.monotonic() - t3:.2f}")

        t4 = time.monotonic()
        live_provider.delete_on_phone(f"Download\\{renamed}")
        final_names = _names(live_provider, "Download")
        assert renamed not in final_names and folder not in final_names
        assert name not in final_names
        assert not any(n.lower().startswith("filetransfermanager") for n in final_names), sorted(final_names)
        assert final_names == baseline, (
            f"Download changed outside test items: added={sorted(final_names - baseline)} "
            f"removed={sorted(baseline - final_names)}")
        assert len(live_provider.list_dir("Download")) == baseline_count
        print(f"Phase4b live delete folder: {renamed} seconds={time.monotonic() - t4:.2f} "
              f"Download count unchanged={baseline_count}")
    finally:
        for rel in (f"Download\\{folder}\\{name}", f"Download\\{renamed}\\{name}"):
            try:
                live_provider.delete_on_phone(rel)
            except FileTransferManagerError as exc:
                print(f"Phase4b live cleanup file {rel}: {exc.code}")
            except Exception as exc:  # noqa: BLE001
                print(f"Phase4b live cleanup file {rel}: {exc!r}")
        for rel in (f"Download\\{folder}", f"Download\\{renamed}"):
            try:
                live_provider.delete_on_phone(rel)
            except FileTransferManagerError as exc:
                print(f"Phase4b live cleanup folder {rel}: {exc.code}")
            except Exception as exc:  # noqa: BLE001
                print(f"Phase4b live cleanup folder {rel}: {exc!r}")
        try:
            leftovers = sorted(n for n in _names(live_provider, "Download")
                               if n in (folder, renamed) or n.lower().startswith("filetransfermanager_p4b_"))
        except Exception as exc:  # noqa: BLE001
            leftovers = [f"re-list failed: {exc!r}"]
        print(f"Phase4b live cleanup remaining: {leftovers}")
        try:
            if src.exists():
                src.unlink()
        except OSError:
            pass


@pytest.mark.phone
def test_phase4b_live_thumbnail_from_phone(qtbot, live_provider, tmp_path):
    """Fetch a real image from the phone through ThumbnailProvider -> cached 256 px thumbnail."""
    from filetransfermanager.ui.thumbs import ThumbnailProvider, ThumbnailStore, thumb_key

    candidates = []
    for folder in ("Download", "DCIM\\Camera", "Pictures"):
        try:
            rows = live_provider.list_dir(folder)
        except FileTransferManagerError:
            continue
        for row in rows:
            if row.is_dir:
                continue
            ext = row.name.rsplit(".", 1)[-1].lower() if "." in row.name else ""
            if ext in ("jpg", "jpeg", "png", "webp") and 0 < row.size <= 6 * 1024 * 1024:
                candidates.append((row.size, folder, row))
    if not candidates:
        pytest.skip("No small image found on phone to thumbnail")
    candidates.sort(key=lambda item: item[0])
    size, folder, row = candidates[0]
    rel = f"{folder}\\{row.name}"
    store = ThumbnailStore(tmp_path / "thumbs")
    provider = ThumbnailProvider(store, phone_provider=live_provider)
    results = []
    t0 = time.monotonic()
    try:
        assert provider.request(rel, True, size, row.mtime, results.append) is None
        qtbot.waitUntil(lambda: len(results) >= 1, timeout=120000)
        elapsed = time.monotonic() - t0
        pix = results[0]
        assert pix is not None and not pix.isNull(), f"thumbnail failed for {rel}"
        dims = provider.dimensions(rel, size, row.mtime)
        assert dims and dims[0] > 0 and dims[1] > 0
        assert max(pix.width(), pix.height()) <= 256
        key = thumb_key(rel, size, row.mtime)
        assert store.path_for(key).is_file()
        tmp_dir = store.cache_dir / "tmp"
        leftovers = [p for p in tmp_dir.rglob("*") if p.is_file()] if tmp_dir.exists() else []
        assert leftovers == []
        # Second request is a cache hit (no second copy_from_phone).
        again = provider.request(rel, True, size, row.mtime, None)
        assert again is not None and not again.isNull()
        print(f"Phase4b live thumbnail: rel={rel!r} size={size} dims={dims} "
              f"seconds={elapsed:.2f} thumb_bytes={store.path_for(key).stat().st_size}")
    finally:
        provider.shutdown(2000)

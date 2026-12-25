"""Phase 4b F2: thumbnail cache/provider/model/preview/double-click tests (offscreen Qt)."""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from threading import Event

import pytest
from PySide6.QtCore import QItemSelectionModel, Qt
from PySide6.QtGui import QColor, QImage

from filetransfermanager.core.config import Config
from filetransfermanager.core.errors import FileTransferManagerError
from filetransfermanager.mtp.base import norm_rel
from filetransfermanager.mtp.fake import FakeProvider
from filetransfermanager.services.transfer import TransferService
from filetransfermanager.ui import thumbs as thumbs_mod
from filetransfermanager.ui.context import AppContext
from filetransfermanager.ui.models import SimpleFileTableModel, format_size
from filetransfermanager.ui.pages import browse as browse_mod
from filetransfermanager.ui.pages.browse import BrowsePage
from filetransfermanager.ui.thumbs import (
    ThumbnailProvider,
    ThumbnailStore,
    decode_image_file,
    kind_pixmap,
    thumb_key,
)


def make_image(w: int, h: int, color: str = "red") -> QImage:
    img = QImage(w, h, QImage.Format_RGB32)
    img.fill(QColor(color))
    return img


def save_image(path: Path, w: int, h: int, color: str = "red", fmt: str = "PNG") -> bytes:
    img = make_image(w, h, color)
    assert img.save(str(path), fmt, 80)
    return path.read_bytes()


def image_bytes(w: int, h: int, fmt: str = "PNG", color: str = "blue") -> bytes:
    from PySide6.QtCore import QBuffer, QIODevice

    img = make_image(w, h, color)
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    assert img.save(buf, fmt, 80)
    data = bytes(buf.data())
    buf.close()
    return data


def request_and_wait(qtbot, provider, rel, is_phone, size, mtime, timeout=4000):
    results = []
    pixmap = provider.request(rel, is_phone, size, mtime, lambda p: results.append(p))
    if pixmap is not None:
        return pixmap
    qtbot.waitUntil(lambda: len(results) >= 1, timeout=timeout)
    return results[0]


class ImageFakeProvider(FakeProvider):
    """FakeProvider whose copy_from_phone writes real payload bytes (valid PNG/JPEG etc.)."""

    def __init__(self, entries=None, payloads=None, *, fail_with=None, gate=None, delay=0.0):
        super().__init__(entries or [])
        self.payloads = dict(payloads or {})
        self.fail_with = fail_with
        self.gate = gate
        self.delay = delay
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()

    def copy_from_phone(self, rel, dest, *, expected, progress, cancel):
        rel = norm_rel(rel)
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            self.records.append(("copy_from_phone", rel, str(dest), expected))
            if self.gate is not None:
                self.gate.wait(5)
            if self.delay:
                time.sleep(self.delay)
            if self.fail_with is not None:
                raise FileTransferManagerError(self.fail_with, "simulated phone failure", True)
            data = self.payloads.get(rel)
            if data is None:
                raise FileTransferManagerError("not_found", rel)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            progress(expected, expected)
        finally:
            with self._lock:
                self.active -= 1

    def copy_count(self, rel=None):
        rows = [r for r in self.records if r and r[0] == "copy_from_phone"]
        if rel is not None:
            rows = [r for r in rows if r[1] == norm_rel(rel)]
        return len(rows)


# -- ThumbnailStore ---------------------------------------------------------------------


def test_store_key_is_stable_sha1_of_rel_size_mtime():
    key = thumb_key("Download\\a.jpg", 1234, "2025-01-01T00:00:00Z")
    assert key == thumb_key("Download\\a.jpg", 1234, "2025-01-01T00:00:00Z")
    assert key != thumb_key("Download\\a.jpg", 1235, "2025-01-01T00:00:00Z")
    assert key != thumb_key("Download\\b.jpg", 1234, "2025-01-01T00:00:00Z")
    assert len(key) == 40


def test_store_put_get_dims_and_disk_roundtrip(qtbot, tmp_path):
    store = ThumbnailStore(tmp_path / "thumbs")
    key = thumb_key("x", 1, "m")
    assert store.get(key) is None
    assert store.put(key, make_image(400, 300), orig_size=(400, 300)) is True
    assert store.path_for(key).is_file()
    assert not list(store.cache_dir.glob("*.tmp"))
    assert store.total_bytes() > 0
    pix = store.get(key)
    assert pix is not None and not pix.isNull()
    assert pix.width() == 256 and pix.height() == 192  # <=256 px, aspect kept
    assert store.dimensions(key) == (400, 300)

    # New store instance = later session: cache hit from disk, dims from dims.json.
    store2 = ThumbnailStore(tmp_path / "thumbs")
    assert store2.has(key)
    pix2 = store2.get(key)
    assert pix2 is not None and pix2.width() == 256
    assert store2.dimensions(key) == (400, 300)


def test_store_corrupt_cache_file_returns_none_and_is_removed(qtbot, tmp_path):
    store = ThumbnailStore(tmp_path / "thumbs")
    key = "deadbeef" * 5
    store.path_for(key).write_bytes(b"not a jpeg")
    assert store.get(key) is None
    assert not store.path_for(key).exists()


def test_store_eviction_deletes_oldest_above_cap(qtbot, tmp_path):
    cache_dir = tmp_path / "thumbs"
    store = ThumbnailStore(cache_dir, max_bytes=10_000_000)
    keys = [thumb_key(f"f{i}.jpg", 10 + i, "m") for i in range(3)]
    assert store.put(keys[0], make_image(100, 100, "red"), orig_size=(100, 100))
    os.utime(store.path_for(keys[0]), (1_000_000, 1_000_000))
    assert store.put(keys[1], make_image(100, 100, "green"), orig_size=(100, 100))
    os.utime(store.path_for(keys[1]), (2_000_000, 2_000_000))
    single = store.path_for(keys[0]).stat().st_size
    store.max_bytes = int(single * 2.5)
    assert store.put(keys[2], make_image(100, 100, "blue"), orig_size=(100, 100))
    # 3 thumbs > cap(2.5 thumbs) -> the oldest (keys[0]) is evicted, newer two survive.
    assert not store.path_for(keys[0]).exists()
    assert store.path_for(keys[1]).exists()
    assert store.path_for(keys[2]).exists()
    assert store.get(keys[0]) is None
    assert store.total_bytes() <= store.max_bytes
    assert store.dimensions(keys[0]) is None
    assert store.dimensions(keys[2]) == (100, 100)


def test_store_thread_safety_concurrent_puts_and_reads(qtbot, tmp_path):
    store = ThumbnailStore(tmp_path / "thumbs")
    images = [make_image(320 + i, 200, "red") for i in range(8)]
    errors = []

    def worker(idx):
        try:
            for j in range(10):
                key = thumb_key(f"thread-{idx}-{j}.jpg", 1, "m")
                assert store.put(key, images[idx], orig_size=(320 + idx, 200))
                img = store.get_image(key)
                assert img is not None
                assert store.dimensions(key) == (320 + idx, 200)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert len(store.keys()) == 60
    for i in range(6):
        for j in range(10):
            key = thumb_key(f"thread-{i}-{j}.jpg", 1, "m")
            assert store.get(key) is not None


# -- decode / provider (PC) -------------------------------------------------------------


def test_decode_image_file_qt_types_and_dims(qtbot, tmp_path):
    for name, w, h, fmt in (("a.png", 120, 80, "PNG"), ("b.jpg", 640, 480, "JPEG"),
                            ("c.bmp", 33, 44, "BMP"), ("d.webp", 90, 60, "WEBP")):
        path = tmp_path / name
        save_image(path, w, h, fmt=fmt)
        img, dims = decode_image_file(path, max_px=256)
        assert img is not None and not img.isNull(), name
        assert max(img.width(), img.height()) <= 256
        assert dims == (w, h)


def test_decode_failure_returns_none(qtbot, tmp_path):
    junk = tmp_path / "corrupt.heic"
    junk.write_bytes(b"\x00\x00\x00\x18ftypheic" + b"garbage" * 20)
    img, dims = decode_image_file(junk)
    assert img is None and dims is None
    bad = tmp_path / "notes.jpg"
    bad.write_bytes(b"plain text, not a jpeg")
    assert decode_image_file(bad) == (None, None)


def test_heic_decodes_via_pillow_heif_when_available(qtbot, tmp_path):
    try:
        import pillow_heif  # noqa: F401
        from PIL import Image
        path = tmp_path / "photo.heic"
        Image.new("RGB", (64, 48), (200, 10, 10)).save(path, format="HEIF")
    except Exception as exc:  # pragma: no cover - encoder missing
        pytest.skip(f"HEIC encoder unavailable: {exc}")
    img, dims = decode_image_file(path)
    assert img is not None and dims == (64, 48)
    store = ThumbnailStore(tmp_path / "thumbs")
    provider = ThumbnailProvider(store)
    try:
        size, mtime = path.stat().st_size, str(path.stat().st_mtime)
        pix = request_and_wait(qtbot, provider, str(path), False, size, mtime)
        assert pix is not None and not pix.isNull()
        assert provider.dimensions(str(path), size, mtime) == (64, 48)
    finally:
        provider.shutdown(500)


def test_heic_without_decoder_falls_back_to_kind_icon(qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr(thumbs_mod, "_HEIF_READY", False)
    assert thumbs_mod.is_decodable_image("x.heic") is False
    path = tmp_path / "x.heic"
    path.write_bytes(b"\x00\x00\x00\x18ftypheic" + b"junk" * 10)
    assert decode_image_file(path) == (None, None)
    store = ThumbnailStore(tmp_path / "thumbs")
    provider = ThumbnailProvider(store)
    try:
        results = []
        assert provider.request(str(path), False, path.stat().st_size, "m", results.append) is None
        qtbot.wait(100)
        assert results == []  # extension not decodable -> marked failed, icon fallback, no work
        assert store.keys() == []
    finally:
        provider.shutdown(500)


def test_pc_request_decodes_once_then_cache_hits_on_disk(qtbot, tmp_path, monkeypatch):
    path = tmp_path / "photo.jpg"
    save_image(path, 400, 300, "green", fmt="JPEG")
    size, mtime = path.stat().st_size, str(path.stat().st_mtime)
    calls = {"n": 0}
    real_decode = thumbs_mod.decode_image_file

    def counting_decode(*args, **kwargs):
        calls["n"] += 1
        return real_decode(*args, **kwargs)

    monkeypatch.setattr(thumbs_mod, "decode_image_file", counting_decode)

    store = ThumbnailStore(tmp_path / "thumbs")
    provider = ThumbnailProvider(store)
    try:
        pix = request_and_wait(qtbot, provider, str(path), False, size, mtime)
        assert pix is not None and not pix.isNull()
        assert calls["n"] == 1
        assert provider.dimensions(str(path), size, mtime) == (400, 300)
        # Same provider: immediate memory/disk cache hit, no new decode.
        again = provider.request(str(path), False, size, mtime, None)
        assert again is not None and not again.isNull()
        assert calls["n"] == 1
    finally:
        provider.shutdown(500)

    # New provider over the same disk cache (fresh session): hit without decoding again.
    provider2 = ThumbnailProvider(ThumbnailStore(tmp_path / "thumbs"))
    try:
        pix2 = provider2.request(str(path), False, size, mtime, None)
        assert pix2 is not None and not pix2.isNull()
        assert calls["n"] == 1
        assert provider2.dimensions(str(path), size, mtime) == (400, 300)
    finally:
        provider2.shutdown(500)


def test_pc_decode_failure_falls_back_to_kind_icon(qtbot, tmp_path):
    path = tmp_path / "broken.jpg"
    path.write_bytes(b"definitely not an image")
    size, mtime = path.stat().st_size, str(path.stat().st_mtime)
    store = ThumbnailStore(tmp_path / "thumbs")
    provider = ThumbnailProvider(store)
    try:
        results = []
        assert provider.request(str(path), False, size, mtime, results.append) is None
        qtbot.waitUntil(lambda: len(results) == 1, timeout=4000)
        assert results[0] is None
        assert not store.has(thumb_key(str(path), size, mtime))
        # Failed keys are not retried on every repaint.
        provider.request(str(path), False, size, mtime, results.append)
        qtbot.wait(100)
        assert len(results) == 1
    finally:
        provider.shutdown(500)


# -- model integration ------------------------------------------------------------------


class RecordingThumbs:
    def __init__(self):
        self.requests = []

    def key_for(self, rel, size, mtime):
        return thumb_key(rel, size, mtime)

    def request(self, rel, is_phone, size, mtime, callback=None):
        self.requests.append((rel, is_phone, size, mtime))
        return None

    def dimensions(self, rel, size, mtime):
        return None


def test_model_non_image_rows_get_kind_icon_and_never_request_thumbnails(qtbot):
    stub = RecordingThumbs()
    model = SimpleFileTableModel(thumbs=stub, thumbs_phone=True)
    model.set_rows([
        {"name": "Downloads", "is_dir": True, "size": 0, "kind": "folder", "rel": "Downloads"},
        {"name": "v.mp4", "is_dir": False, "size": 10, "kind": "video", "rel": "D\\v.mp4"},
        {"name": "d.pdf", "is_dir": False, "size": 10, "kind": "document", "rel": "D\\d.pdf"},
        {"name": "p.jpg", "is_dir": False, "size": 10, "kind": "image", "rel": "D\\p.jpg"},
    ])
    assert model.columnCount() == 4
    assert [model.headerData(i, Qt.Horizontal) for i in range(4)] == ["Thumb", "Name", "Size", "Kind"]
    for row, kind in ((0, "folder"), (1, "video"), (2, "document")):
        pix = model.data(model.index(row, 0), Qt.DecorationRole)
        assert isinstance(pix, type(kind_pixmap(kind)))
        assert pix.cacheKey() == kind_pixmap(kind).cacheKey()
    assert stub.requests == []  # nothing requested yet (no paint)
    # Only the image row's data() asks the provider; while pending it shows the image kind icon.
    placeholder = model.data(model.index(3, 0), Qt.DecorationRole)
    assert placeholder.cacheKey() == kind_pixmap("image").cacheKey()
    assert stub.requests == [("D\\p.jpg", True, 10, "")]
    # Display columns shifted by the thumb column.
    assert model.data(model.index(3, 1), Qt.DisplayRole) == "p.jpg"
    assert model.data(model.index(3, 3), Qt.DisplayRole) == "image"


def test_model_requests_are_lazy_not_eager_for_all_rows(qtbot):
    stub = RecordingThumbs()
    model = SimpleFileTableModel(thumbs=stub, thumbs_phone=False)
    rows = [{"name": f"p{i}.jpg", "is_dir": False, "size": 100 + i, "kind": "image",
             "path": f"C:/x/p{i}.jpg", "mtime": "m"} for i in range(100)]
    model.set_rows(rows)
    assert stub.requests == []  # set_rows never generates thumbnails
    model.data(model.index(0, 0), Qt.DecorationRole)
    assert len(stub.requests) == 1
    model.data(model.index(0, 0), Qt.DecorationRole)  # repaint of same row -> asks again (dedupe is provider's job)
    assert stub.requests[0] == ("C:/x/p0.jpg", False, 100, "m")


def test_model_emits_data_changed_when_thumbnail_arrives(qtbot, tmp_path):
    path = tmp_path / "pic.jpg"
    save_image(path, 320, 240, "orange", fmt="JPEG")
    size, mtime = path.stat().st_size, str(path.stat().st_mtime)
    provider = ThumbnailProvider(ThumbnailStore(tmp_path / "thumbs"))
    model = SimpleFileTableModel(thumbs=provider, thumbs_phone=False)
    model.set_rows([{"name": "pic.jpg", "is_dir": False, "size": size, "kind": "image",
                     "path": str(path), "mtime": mtime}])
    changed = []
    model.dataChanged.connect(lambda tl, br, roles=None: changed.append((tl.row(), roles)))
    try:
        placeholder = model.data(model.index(0, 0), Qt.DecorationRole)
        assert placeholder.cacheKey() == kind_pixmap("image").cacheKey()
        qtbot.waitUntil(lambda: len(changed) >= 1, timeout=4000)
        assert changed[0][0] == 0
        assert Qt.DecorationRole in (changed[0][1] or [])
        final = model.data(model.index(0, 0), Qt.DecorationRole)
        assert final.cacheKey() != kind_pixmap("image").cacheKey()
        assert final.width() <= 256 and final.height() <= 256
    finally:
        provider.shutdown(500)


# -- phone fetch path -------------------------------------------------------------------


def test_provider_callbacks_run_on_gui_thread_for_pc_and_phone(qtbot, tmp_path):
    pc_path = tmp_path / "g.jpg"
    save_image(pc_path, 60, 40, "gray", fmt="JPEG")
    png = image_bytes(40, 30, "PNG")
    fake = ImageFakeProvider([("Download\\g.png", len(png))], {"Download\\g.png": png})
    provider = ThumbnailProvider(ThumbnailStore(tmp_path / "thumbs"), phone_provider=fake)
    try:
        threads = []
        got = []
        provider.request(str(pc_path), False, pc_path.stat().st_size,
                         str(pc_path.stat().st_mtime),
                         lambda p: (threads.append(threading.current_thread()), got.append(p)))
        provider.request("Download\\g.png", True, len(png), "m",
                         lambda p: (threads.append(threading.current_thread()), got.append(p)))
        qtbot.waitUntil(lambda: len(got) == 2, timeout=5000)
        assert all(t is threading.main_thread() for t in threads)
        assert all(p is not None and not p.isNull() for p in got)
    finally:
        provider.shutdown(500)


def test_phone_fetch_once_then_cached_and_temp_cleaned(qtbot, tmp_path):
    png = image_bytes(120, 90, "PNG")
    provider_fake = ImageFakeProvider([("Download\\p.png", len(png))], {"Download\\p.png": png})
    store = ThumbnailStore(tmp_path / "thumbs")
    provider = ThumbnailProvider(store, phone_provider=provider_fake)
    size, mtime = len(png), "2025-01-01T00:00:00Z"
    try:
        pix = request_and_wait(qtbot, provider, "Download\\p.png", True, size, mtime)
        assert pix is not None and not pix.isNull()
        assert provider_fake.copy_count("Download\\p.png") == 1
        assert provider.dimensions("Download\\p.png", size, mtime) == (120, 90)
        tmp_dir = store.cache_dir / "tmp"
        leftovers = [p for p in tmp_dir.rglob("*") if p.is_file()] if tmp_dir.exists() else []
        assert leftovers == []  # temp fetch file deleted
        # Second request (same provider) is a cache hit: no new phone fetch.
        again = provider.request("Download\\p.png", True, size, mtime, None)
        assert again is not None and not again.isNull()
        assert provider_fake.copy_count("Download\\p.png") == 1
    finally:
        provider.shutdown(500)

    provider2 = ThumbnailProvider(ThumbnailStore(tmp_path / "thumbs"), phone_provider=provider_fake)
    try:
        hit = provider2.request("Download\\p.png", True, size, mtime, None)
        assert hit is not None and not hit.isNull()
        assert provider_fake.copy_count("Download\\p.png") == 1  # served from disk cache
    finally:
        provider2.shutdown(500)


def test_phone_fetch_failure_falls_back_to_icon_and_is_not_retried(qtbot, tmp_path):
    fake = ImageFakeProvider([("Download\\bad.png", 50)], {}, fail_with="device_gone")
    store = ThumbnailStore(tmp_path / "thumbs")
    provider = ThumbnailProvider(store, phone_provider=fake)
    try:
        results = []
        assert provider.request("Download\\bad.png", True, 50, "m", results.append) is None
        qtbot.waitUntil(lambda: len(results) == 1, timeout=4000)
        assert results[0] is None
        assert fake.copy_count("Download\\bad.png") == 1
        provider.request("Download\\bad.png", True, 50, "m", results.append)
        qtbot.wait(100)
        assert fake.copy_count("Download\\bad.png") == 1
        assert len(results) == 1
    finally:
        provider.shutdown(500)


def test_phone_zero_size_is_never_fetched(qtbot, tmp_path):
    fake = ImageFakeProvider([("Download\\empty.png", 0)], {})
    provider = ThumbnailProvider(ThumbnailStore(tmp_path / "thumbs"), phone_provider=fake)
    try:
        results = []
        assert provider.request("Download\\empty.png", True, 0, "m", results.append) is None
        qtbot.wait(100)
        assert results == []
        assert fake.copy_count("Download\\empty.png") == 0
    finally:
        provider.shutdown(500)


def test_phone_fetch_concurrency_capped(qtbot, tmp_path):
    pngs = {}
    entries = []
    for i in range(6):
        data = image_bytes(40 + i, 30, "PNG")
        rel = f"Download\\c{i}.png"
        pngs[rel] = data
        entries.append((rel, len(data)))
    fake = ImageFakeProvider(entries, pngs, delay=0.06)
    provider = ThumbnailProvider(ThumbnailStore(tmp_path / "thumbs"), phone_provider=fake,
                                 phone_concurrency=2)
    try:
        results = []
        for i in range(6):
            rel = f"Download\\c{i}.png"
            provider.request(rel, True, len(pngs[rel]), "m", results.append)
        qtbot.waitUntil(lambda: len(results) == 6, timeout=8000)
        assert all(p is not None and not p.isNull() for p in results)
        assert fake.max_active <= 2
        assert fake.copy_count() == 6
    finally:
        provider.shutdown(1000)


def test_pending_requests_are_deduped_and_queue_capped(qtbot, tmp_path):
    png = image_bytes(50, 40, "PNG")
    gate = Event()
    payloads = {f"Download\\d{i}.png": png for i in range(5)}
    entries = [(rel, len(png)) for rel in payloads]
    fake = ImageFakeProvider(entries, payloads, gate=gate)
    provider = ThumbnailProvider(ThumbnailStore(tmp_path / "thumbs"), phone_provider=fake,
                                 max_pending=2, phone_concurrency=1)
    try:
        cb1, cb2 = [], []
        # Same key requested twice while pending -> one job, both callbacks invoked.
        assert provider.request("Download\\d0.png", True, len(png), "m", cb1.append) is None
        assert provider.request("Download\\d0.png", True, len(png), "m", cb2.append) is None
        assert len(provider._pending) == 1
        assert fake.copy_count("Download\\d0.png") == 0  # gate blocks the worker thread inside copy
        # Queue cap: only one more distinct key fits (max_pending=2).
        provider.request("Download\\d1.png", True, len(png), "m", [].append)
        provider.request("Download\\d2.png", True, len(png), "m", [].append)
        provider.request("Download\\d3.png", True, len(png), "m", [].append)
        assert len(provider._pending) == 2
        gate.set()
        qtbot.waitUntil(lambda: len(cb1) == 1 and len(cb2) == 1, timeout=5000)
        qtbot.waitUntil(lambda: len(provider._pending) == 0, timeout=5000)
        assert fake.copy_count("Download\\d0.png") == 1
        assert fake.copy_count() == 2  # d2/d3 were refused by the cap, never queued
        assert cb1[0] is not None and cb2[0] is cb1[0]
    finally:
        gate.set()
        provider.shutdown(1000)


def test_provider_shutdown_discards_inflight_callbacks(qtbot, tmp_path):
    png = image_bytes(30, 30, "PNG")
    gate = Event()
    fake = ImageFakeProvider([("Download\\s.png", len(png))], {"Download\\s.png": png}, gate=gate)
    provider = ThumbnailProvider(ThumbnailStore(tmp_path / "thumbs"), phone_provider=fake)
    results = []
    provider.request("Download\\s.png", True, len(png), "m", results.append)
    qtbot.wait(50)
    fake.gate = None  # let the worker finish once shutdown releases / returns
    gate.set()
    provider.shutdown(1000)
    qtbot.wait(150)
    assert results == []  # closed provider never invokes callbacks
    assert provider._pending == {}


def test_provider_invalidate_removes_memory_and_disk(qtbot, tmp_path):
    path = tmp_path / "v.jpg"
    save_image(path, 80, 60, "purple", fmt="JPEG")
    size, mtime = path.stat().st_size, str(path.stat().st_mtime)
    store = ThumbnailStore(tmp_path / "thumbs")
    provider = ThumbnailProvider(store)
    try:
        pix = request_and_wait(qtbot, provider, str(path), False, size, mtime)
        assert pix is not None
        key = thumb_key(str(path), size, mtime)
        assert store.has(key)
        provider.invalidate(str(path), size, mtime)
        assert not store.has(key)
        provider.invalidate_prefix(str(tmp_path))
        assert provider._pixmaps == {}
    finally:
        provider.shutdown(500)


# -- Browse page preview + double-click -------------------------------------------------


class _CtxFactory:
    def __init__(self, tmp_path, provider):
        self.tmp_path = tmp_path
        self.provider = provider

    def build(self):
        cfg = Config(device=self.provider.device, dest_root=str(self.tmp_path / "dest"))
        from filetransfermanager.core import inventory, jobstore

        inv = inventory.connect(self.tmp_path / "inventory.db")
        jobs = jobstore.connect(self.tmp_path / "jobs.db")
        service = TransferService(self.provider, jobs, cfg, sleep=lambda s: None)
        ctx = AppContext(config=cfg, provider=self.provider, inventory_conn=inv,
                         jobstore_conn=jobs, transfer=service, state_dir=self.tmp_path,
                         owns_provider=False)
        return ctx


def _make_browse_page(qtbot, tmp_path, provider):
    ctx = _CtxFactory(tmp_path, provider).build()
    page = BrowsePage(ctx)
    qtbot.addWidget(page)
    return ctx, page


def _select_rows(view, rows):
    selection = view.selectionModel()
    selection.clearSelection()
    for r in rows:
        selection.select(view.model().index(r, 0),
                         QItemSelectionModel.Select | QItemSelectionModel.Rows)


def _row_by_name(model, name):
    for r in range(model.rowCount()):
        if model.row_at(r)["name"] == name:
            return r
    raise AssertionError(f"row {name!r} not found in {[model.row_at(r)['name'] for r in range(model.rowCount())]}")


def test_preview_pane_updates_on_single_image_selection(qtbot, tmp_path):
    pc_dir = tmp_path / "pc"
    pc_dir.mkdir()
    save_image(pc_dir / "photo1.png", 200, 100, "red", fmt="PNG")
    save_image(pc_dir / "photo2.jpg", 50, 60, "blue", fmt="JPEG")
    (pc_dir / "notes.txt").write_text("hello", encoding="utf-8")
    provider = FakeProvider([])
    ctx, page = _make_browse_page(qtbot, tmp_path, provider)
    try:
        page._pc_root = pc_dir
        page._pc_rel = Path(".")
        page.refresh_pc()
        qtbot.waitUntil(lambda: page.pc_model.rowCount() == 3, timeout=3000)
        assert page.preview.hint_label.isVisibleTo(page.preview)

        r1 = _row_by_name(page.pc_model, "photo1.png")
        page.pc_view.selectRow(r1)
        assert page.preview.name_label.text() == "photo1.png"
        assert page.preview.size_label.text() == format_size((pc_dir / "photo1.png").stat().st_size)
        qtbot.waitUntil(lambda: page.preview.dims_label.text() == "200\u00d7100", timeout=4000)
        assert page.preview.image_label.pixmap() is not None
        assert not page.preview.image_label.pixmap().isNull()

        r2 = _row_by_name(page.pc_model, "photo2.jpg")
        page.pc_view.selectRow(r2)
        qtbot.waitUntil(lambda: page.preview.dims_label.text() == "50\u00d760", timeout=4000)
        assert page.preview.name_label.text() == "photo2.jpg"

        r_doc = _row_by_name(page.pc_model, "notes.txt")
        page.pc_view.selectRow(r_doc)
        assert page.preview.name_label.text() == ""
        assert page.preview.hint_label.isVisibleTo(page.preview)

        # Multi-select of two images clears the preview (single-selection only).
        page.pc_view.selectRow(r1)
        qtbot.waitUntil(lambda: page.preview.name_label.text() == "photo1.png", timeout=2000)
        _select_rows(page.pc_view, [r1, r2])
        assert page.preview.name_label.text() == ""
    finally:
        page.shutdown_thumbs()


def test_phone_preview_and_double_click_opens_cached_phone_image(qtbot, tmp_path, monkeypatch):
    png = image_bytes(120, 90, "PNG", "teal")
    provider = ImageFakeProvider([("Download\\p.png", len(png)), ("Download\\doc.txt", 4)],
                                 {"Download\\p.png": png})
    ctx, page = _make_browse_page(qtbot, tmp_path, provider)
    opened = []
    monkeypatch.setattr(browse_mod.QDesktopServices, "openUrl",
                        staticmethod(lambda url: opened.append(url.toLocalFile()) or True))
    try:
        page._phone_rel = "Download"
        page.refresh_phone()
        qtbot.waitUntil(lambda: page.phone_model.rowCount() == 2, timeout=3000)
        row = _row_by_name(page.phone_model, "p.png")
        _select_rows(page.phone_view, [row])
        qtbot.waitUntil(lambda: page.preview.name_label.text() == "p.png", timeout=2000)
        qtbot.waitUntil(lambda: page.preview.dims_label.text() == "120\u00d790", timeout=5000)
        assert not page.preview.image_label.pixmap().isNull()

        index = page.phone_model.index(row, 1)
        page._phone_double_clicked(index)
        qtbot.waitUntil(lambda: len(opened) == 1, timeout=5000)
        cached = Path(opened[0])
        assert cached.is_file()
        assert cached.read_bytes() == png
        assert cached.parent == page._phone_open_cache_dir()
        # Second double-click reuses the cached full-size copy (no extra phone fetch).
        fetches = provider.copy_count("Download\\p.png")
        page._phone_double_clicked(index)
        qtbot.wait(50)
        assert len(opened) == 2 and Path(opened[1]) == cached
        assert provider.copy_count("Download\\p.png") == fetches
    finally:
        page.shutdown_thumbs()


def test_double_click_pc_file_and_phone_document_backup_behavior(qtbot, tmp_path, monkeypatch):
    provider = FakeProvider([("Download\\doc.txt", 4), ("Download\\other.txt", 9)])
    ctx, page = _make_browse_page(qtbot, tmp_path, provider)
    opened = []
    monkeypatch.setattr(browse_mod.QDesktopServices, "openUrl",
                        staticmethod(lambda url: opened.append(url.toLocalFile()) or True))
    try:
        pc_dir = tmp_path / "pc"
        pc_dir.mkdir()
        pc_file = pc_dir / "local.txt"
        pc_file.write_text("data", encoding="utf-8")
        page._pc_root = pc_dir
        page._pc_rel = Path(".")
        page.refresh_pc()
        qtbot.waitUntil(lambda: page.pc_model.rowCount() == 1, timeout=3000)
        page._pc_double_clicked(page.pc_model.index(0, 1))
        assert [Path(p) for p in opened] == [pc_file]

        page._phone_rel = "Download"
        page.refresh_phone()
        qtbot.waitUntil(lambda: page.phone_model.rowCount() == 2, timeout=3000)

        # M3: the backup is looked up at dest_dir_for(device) / <phone rel>, NOT the PC pane folder.
        mirror_dir = Path(ctx.config.dest_dir_for(ctx.config.device)) / "Download"
        mirror_dir.mkdir(parents=True, exist_ok=True)
        backup = mirror_dir / "doc.txt"
        backup.write_text("backup", encoding="utf-8")
        # A stray same-named file in the PC pane folder must NOT be mistaken for the backup.
        stray = pc_dir / "other.txt"
        stray.write_text("stray", encoding="utf-8")
        doc_row = _row_by_name(page.phone_model, "doc.txt")
        page._phone_double_clicked(page.phone_model.index(doc_row, 1))
        assert Path(opened[-1]) == backup

        # No mirrored backup -> copy-then-open into the open cache (like images), never the stray.
        before = len(opened)
        other_row = _row_by_name(page.phone_model, "other.txt")
        page._phone_double_clicked(page.phone_model.index(other_row, 1))
        qtbot.waitUntil(lambda: len(opened) == before + 1, timeout=5000)
        downloaded = Path(opened[-1])
        assert downloaded.is_file()
        assert downloaded.parent == page._phone_open_cache_dir()
        assert downloaded != stray
        assert downloaded.read_bytes() == b"x" * 9  # FakeProvider copy payload
    finally:
        page.shutdown_thumbs()


def test_preview_clears_when_selection_moves_to_non_image_in_other_pane(qtbot, tmp_path):
    png = image_bytes(80, 60, "PNG", "navy")
    provider = ImageFakeProvider([("Download\\img.png", len(png)), ("Download\\doc.txt", 4)],
                                 {"Download\\img.png": png})
    ctx, page = _make_browse_page(qtbot, tmp_path, provider)
    try:
        pc_dir = tmp_path / "pc"
        pc_dir.mkdir()
        save_image(pc_dir / "pc_photo.png", 120, 90, "red", fmt="PNG")
        page._pc_root = pc_dir
        page._pc_rel = Path(".")
        page.refresh_pc()
        qtbot.waitUntil(lambda: page.pc_model.rowCount() == 1, timeout=3000)
        page.pc_view.selectRow(0)
        qtbot.waitUntil(lambda: page.preview.name_label.text() == "pc_photo.png", timeout=3000)

        page._phone_rel = "Download"
        page.refresh_phone()
        qtbot.waitUntil(lambda: page.phone_model.rowCount() == 2, timeout=3000)
        doc_row = _row_by_name(page.phone_model, "doc.txt")
        page.phone_view.selectRow(doc_row)
        assert page.preview.name_label.text() == ""  # PC preview cleared by phone non-image
        assert page.preview.hint_label.isVisibleTo(page.preview)

        # Selecting a phone image shows it; then a PC non-image selection clears it too.
        img_row = _row_by_name(page.phone_model, "img.png")
        page.phone_view.selectRow(img_row)
        qtbot.waitUntil(lambda: page.preview.name_label.text() == "img.png", timeout=3000)
        doc_pc = pc_dir / "notes.txt"
        doc_pc.write_text("x", encoding="utf-8")
        page.refresh_pc()
        qtbot.waitUntil(lambda: page.pc_model.rowCount() == 2, timeout=3000)
        page.pc_view.selectRow(_row_by_name(page.pc_model, "notes.txt"))
        assert page.preview.name_label.text() == ""
    finally:
        page.shutdown_thumbs()


def test_store_first_put_accounting_no_double_count_or_spurious_evict(qtbot, tmp_path):
    cache_dir = tmp_path / "thumbs"
    probe_store = ThumbnailStore(cache_dir, max_bytes=10_000_000)
    key = thumb_key("one.jpg", 1, "m")
    assert probe_store.put(key, make_image(120, 80))
    single = probe_store.path_for(key).stat().st_size
    assert probe_store._total_bytes == single == probe_store.total_bytes()

    store = ThumbnailStore(tmp_path / "thumbs2", max_bytes=int(single * 1.5))
    calls = []
    original_evict = store._evict_locked

    def spy_evict(keep=None):
        calls.append(keep)
        return original_evict(keep=keep)

    store._evict_locked = spy_evict
    assert store.put(key, make_image(120, 80))
    assert store._total_bytes == single
    assert calls == []  # one thumb within cap: no full-dir eviction scan (L1)
    assert store.path_for(key).is_file()


def test_provider_key_rel_is_bounded_and_popped_on_forget(qtbot, tmp_path):
    store = ThumbnailStore(tmp_path / "thumbs")
    sizes = {}
    keys = {}
    for i in range(12):
        rel = f"Download\\p{i}.jpg"
        key = thumb_key(rel, 10 + i, "m")
        keys[rel] = key
        sizes[rel] = 10 + i
        assert store.put(key, make_image(40, 30))
    provider = ThumbnailProvider(store, max_key_rel=8)
    try:
        for rel in keys:
            pix = provider.request(rel, True, sizes[rel], "m", None)
            assert pix is not None
        assert len(provider._key_rel) <= 8
        kept_key = next(iter(provider._key_rel))
        provider._forget_key(kept_key)
        assert kept_key not in provider._key_rel
        # invalidate() also removes the key from _key_rel
        rel = next(iter(keys))
        provider.invalidate_prefix(rel)
        assert keys[rel] not in provider._key_rel
    finally:
        provider.shutdown(500)


def test_store_clear_removes_tmp_leftovers(qtbot, tmp_path):
    store = ThumbnailStore(tmp_path / "thumbs")
    key = thumb_key("a.jpg", 1, "m")
    assert store.put(key, make_image(50, 50))
    tmp_dir = store.cache_dir / "tmp"
    (tmp_dir / "sub").mkdir(parents=True, exist_ok=True)
    (tmp_dir / "leftover.bin").write_bytes(b"junk")
    (tmp_dir / "sub" / "nested.jpg").write_bytes(b"junk")
    store.clear()
    assert store.keys() == []
    assert not store.path_for(key).exists()
    assert not (tmp_dir / "leftover.bin").exists()
    assert not (tmp_dir / "sub" / "nested.jpg").exists()
    assert not tmp_dir.exists()

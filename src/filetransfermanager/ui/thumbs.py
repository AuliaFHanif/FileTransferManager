"""Phase 4b F2: async thumbnail provider + disk cache (plan §3 F2, §4b E25).

Design
- `ThumbnailStore`: thread-safe on-disk cache dir `<state_dir>/thumbs`. Key is
  `sha1(f"{rel}|{size}|{mtime}")`, value is a <=256 px JPEG (quality 80) written atomically
  (temp file + os.replace). A small `dims.json` index remembers original (w, h) per key so the
  preview pane can show real dimensions even on a cache hit in a later session. Eviction deletes
  the oldest `.jpg` files (by mtime) while the cache total exceeds `max_bytes` (default 200 MB).
  Only the GUI thread may call `get()` (it returns a QPixmap); `put()`/`dimensions()`/`remove()`
  are safe from worker threads.
- `ThumbnailProvider` (QObject, GUI thread): `request(rel, is_phone, size, mtime, callback)`
  returns a cached QPixmap immediately when present, otherwise queues lazy work on bounded pools
  (PC decode pool: `QImageReader` + Pillow/Pillow-HEIF fallback for HEIC; phone fetch pool:
  max `MAX_PHONE_CONCURRENCY` concurrent `provider.copy_from_phone` calls into a temp file,
  decoded, cached, temp deleted) and returns None (caller shows a kind icon placeholder). Results
  are marshalled back to the GUI thread through a Qt signal; pending keys are deduped and the
  queue is capped at `max_pending` (rows that missed the cap re-request on their next repaint).
  Decode/COM failures mark the key failed and yield the kind icon — no dialog, debug log only.
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
import uuid
from collections import OrderedDict
from pathlib import Path
from threading import Event
from typing import Callable

from PySide6.QtCore import QBuffer, QIODevice, QObject, QRect, QRunnable, Qt, QThreadPool, Signal
from PySide6.QtGui import QColor, QFont, QImage, QImageReader, QPainter, QPixmap

logger = logging.getLogger(__name__)

THUMB_PX = 256
COLUMN_THUMB_PX = 48
CACHE_MAX_BYTES = 200 * 1024 * 1024
JPEG_QUALITY = 80
MAX_PENDING = 32
MAX_PHONE_CONCURRENCY = 2
MEMORY_ITEMS = 512

IMAGE_EXTS = frozenset({"jpg", "jpeg", "jfif", "png", "gif", "webp", "bmp", "tif", "tiff"})
HEIF_EXTS = frozenset({"heic", "heif"})
DECODABLE_EXTS = IMAGE_EXTS | HEIF_EXTS

_HEIF_READY: bool | None = None
_HEIF_LOCK = threading.Lock()


def ext_of(name_or_rel: str) -> str:
    base = str(name_or_rel).replace("/", "\\").rsplit("\\", 1)[-1]
    if "." not in base or base.startswith("."):
        return ""
    return base.rsplit(".", 1)[-1].lower()


def is_decodable_image(name_or_rel: str) -> bool:
    ext = ext_of(name_or_rel)
    if ext in IMAGE_EXTS:
        return True
    if ext in HEIF_EXTS:
        return _heif_available()
    return False


def _heif_available() -> bool:
    global _HEIF_READY
    if _HEIF_READY is not None:
        return _HEIF_READY
    with _HEIF_LOCK:
        if _HEIF_READY is None:
            ok = False
            try:
                import PIL  # noqa: F401
                import pillow_heif

                pillow_heif.register_heif_opener()
                ok = True
            except Exception:  # pragma: no cover - optional dependency
                ok = False
            _HEIF_READY = ok
    return _HEIF_READY


def thumb_key(rel: str, size, mtime) -> str:
    raw = f"{rel}|{size}|{mtime}"
    return hashlib.sha1(raw.encode("utf-8", "surrogatepass")).hexdigest()


_KIND_STYLE = {
    "image": ("#2f6fed", "IMG"),
    "video": ("#8b5cf6", "VID"),
    "audio": ("#f59e0b", "AUD"),
    "document": ("#10b981", "DOC"),
    "doc": ("#10b981", "DOC"),
    "text": ("#10b981", "TXT"),
    "archive": ("#ef4444", "ZIP"),
    "folder": ("#eab308", "DIR"),
    "other": ("#6b7280", "FILE"),
}
_KIND_ICONS: dict[tuple[str, int], QPixmap] = {}


def kind_pixmap(kind: str, px: int = COLUMN_THUMB_PX) -> QPixmap:
    """Deterministic placeholder/kind icon drawn with QPainter (no external assets)."""
    key = (kind or "other", int(px))
    pix = _KIND_ICONS.get(key)
    if pix is not None:
        return pix
    color, label = _KIND_STYLE.get(kind or "other", _KIND_STYLE["other"])
    pix = QPixmap(px, px)
    pix.fill(Qt.transparent)
    painter = QPainter(pix)
    try:
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(color))
        margin = max(1, px // 16)
        radius = max(2, px // 7)
        painter.drawRoundedRect(QRect(margin, margin, px - 2 * margin, px - 2 * margin), radius, radius)
        painter.setPen(QColor("#ffffff"))
        font = QFont("Segoe UI")
        font.setBold(True)
        font.setPixelSize(max(7, int(px * (0.30 if len(label) > 3 else 0.34))))
        painter.setFont(font)
        painter.drawText(pix.rect(), Qt.AlignCenter, label)
    finally:
        painter.end()
    _KIND_ICONS[key] = pix
    return pix


def decode_image_file(path: Path, *, max_px: int = THUMB_PX) -> tuple[QImage | None, tuple[int, int] | None]:
    """Decode an image file to a <=max_px QImage + original (w, h). Never raises.

    Qt (QImageReader) is tried first, then Pillow (+ pillow-heif when available) so HEIC works
    when the optional deps are installed. Returns (None, None) when nothing can decode it.
    """
    p = Path(path)
    try:
        reader = QImageReader(str(p))
        reader.setAutoTransform(True)
        raw_size = reader.size()
        orig: tuple[int, int] | None = None
        if raw_size.isValid() and raw_size.width() > 0 and raw_size.height() > 0:
            orig = (raw_size.width(), raw_size.height())
            w, h = orig
            if max(w, h) > max_px:
                scale = max_px / float(max(w, h))
                reader.setScaledSize(reader.size().scaled(
                    max(1, int(round(w * scale))), max(1, int(round(h * scale))), Qt.KeepAspectRatio))
        image = reader.read()
        if not image.isNull():
            if orig is None:
                orig = (image.width(), image.height())
            if max(image.width(), image.height()) > max_px:
                image = image.scaled(max_px, max_px, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            return image, orig
    except Exception:
        logger.debug("Qt decode failed for %s", p, exc_info=True)
    return _decode_with_pillow(p, max_px=max_px)


def _decode_with_pillow(path: Path, *, max_px: int = THUMB_PX) -> tuple[QImage | None, tuple[int, int] | None]:
    try:
        from PIL import Image, ImageOps
    except Exception:
        return None, None
    try:
        if path.suffix.lower().lstrip(".") in HEIF_EXTS:
            if not _heif_available():
                return None, None
        with Image.open(path) as im:
            im = ImageOps.exif_transpose(im)
            orig = (int(im.width), int(im.height))
            if im.mode not in ("RGB",):
                im = im.convert("RGB")
            if max(orig) > max_px:
                im = im.copy()
                im.thumbnail((max_px, max_px))
            w, h = int(im.width), int(im.height)
            data = im.tobytes("raw", "RGB")
            qimg = QImage(data, w, h, w * 3, QImage.Format_RGB888).copy()
            if qimg.isNull():
                return None, None
            return qimg, orig
    except Exception:
        logger.debug("Pillow decode failed for %s", path, exc_info=True)
        return None, None


class ThumbnailStore:
    """Disk cache of 256 px JPEG thumbnails with size-capped oldest-first eviction."""

    def __init__(self, cache_dir, *, max_bytes: int = CACHE_MAX_BYTES,
                 quality: int = JPEG_QUALITY, thumb_px: int = THUMB_PX,
                 memory_items: int = MEMORY_ITEMS) -> None:
        self.cache_dir = Path(cache_dir)
        self.max_bytes = int(max_bytes)
        self.quality = int(quality)
        self.thumb_px = int(thumb_px)
        self.memory_items = int(memory_items)
        self._lock = threading.RLock()
        self._images: OrderedDict[str, QImage] = OrderedDict()
        self._dims: dict[str, tuple[int, int]] = {}
        self._total_bytes: int | None = None
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            logger.debug("could not create thumbnail cache dir %s", self.cache_dir, exc_info=True)

    # -- paths / index ----------------------------------------------------------------
    def path_for(self, key: str) -> Path:
        return self.cache_dir / f"{key}.jpg"

    def _dims_path_for(self, key: str) -> Path:
        return self.cache_dir / f"{key}.dims"

    def has(self, key: str) -> bool:
        with self._lock:
            if key in self._images:
                return True
            return self.path_for(key).is_file()

    def _write_dims_locked(self, key: str, dims: tuple[int, int]) -> None:
        self._dims[key] = dims
        try:
            path = self._dims_path_for(key)
            tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
            tmp.write_text(f"{int(dims[0])}x{int(dims[1])}", encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            logger.debug("could not persist thumbnail dimensions for %s", key, exc_info=True)

    def _read_dims_locked(self, key: str) -> tuple[int, int] | None:
        cached = self._dims.get(key)
        if cached is not None:
            return cached
        try:
            text = self._dims_path_for(key).read_text(encoding="utf-8").strip()
            w, h = text.lower().split("x", 1)
            dims = (int(w), int(h))
        except (OSError, ValueError, TypeError):
            return None
        self._dims[key] = dims
        return dims

    # -- cache API --------------------------------------------------------------------
    def get(self, key: str) -> QPixmap | None:
        """GUI thread only: return a cached thumbnail as QPixmap, or None."""
        with self._lock:
            img = self._images.get(key)
            if img is not None and not img.isNull():
                self._images.move_to_end(key)
                return QPixmap.fromImage(img)
            path = self.path_for(key)
            if not path.is_file():
                return None
            img = QImage(str(path))
            if img.isNull():
                try:
                    path.unlink()
                except OSError:
                    pass
                self._dims.pop(key, None)
                return None
            self._images[key] = img
            self._trim_memory_locked()
            return QPixmap.fromImage(img)

    def get_image(self, key: str) -> QImage | None:
        """Thread-safe: return a copy of the cached QImage, or None (no disk IO)."""
        with self._lock:
            img = self._images.get(key)
            if img is None or img.isNull():
                return None
            self._images.move_to_end(key)
            return img

    def dimensions(self, key: str) -> tuple[int, int] | None:
        with self._lock:
            return self._read_dims_locked(key)

    def put(self, key: str, image: QImage, *, orig_size: tuple[int, int] | None = None) -> bool:
        """Encode + atomically store a thumbnail. Thread-safe (worker threads call this)."""
        if image is None or image.isNull():
            return False
        thumb = image
        if image.width() > self.thumb_px or image.height() > self.thumb_px:
            thumb = image.scaled(self.thumb_px, self.thumb_px, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        if thumb.isNull():
            return False
        buffer = QBuffer()
        buffer.open(QIODevice.WriteOnly)
        try:
            ok = thumb.save(buffer, "JPEG", self.quality)
            data = bytes(buffer.data())
        finally:
            buffer.close()
        if not ok or not data:
            return False
        with self._lock:
            tmp = None
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                target = self.path_for(key)
                previous = target.stat().st_size if target.is_file() else 0
                tmp = target.with_name(f".{key}.{uuid.uuid4().hex}.tmp")
                tmp.write_bytes(data)
                os.replace(tmp, target)
            except OSError:
                logger.debug("could not write thumbnail %s", key, exc_info=True)
                if tmp is not None:
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
                return False
            self._images[key] = thumb.copy()
            self._images.move_to_end(key)
            self._trim_memory_locked()
            if orig_size is not None:
                self._write_dims_locked(key, (int(orig_size[0]), int(orig_size[1])))
            # Track the cache size incrementally; only scan/evict when actually over the cap.
            if self._total_bytes is None:
                # First write of this store instance: the scan already includes the file just
                # written (L1), so do not add the delta on top of it.
                self._total_bytes = self._scan_total_locked()
            else:
                self._total_bytes += len(data) - previous
            if self._total_bytes > self.max_bytes:
                self._evict_locked(keep=key)
        return True

    def remove(self, key: str) -> None:
        with self._lock:
            self._images.pop(key, None)
            self._dims.pop(key, None)
            jpg = self.path_for(key)
            try:
                size = jpg.stat().st_size
                jpg.unlink()
                if self._total_bytes is not None:
                    self._total_bytes = max(0, self._total_bytes - size)
            except OSError:
                pass
            try:
                self._dims_path_for(key).unlink()
            except OSError:
                pass

    def _scan_total_locked(self) -> int:
        total = 0
        try:
            entries = list(self.cache_dir.iterdir())
        except OSError:
            return 0
        for p in entries:
            if not p.is_file() or p.suffix != ".jpg" or p.name.startswith("."):
                continue
            try:
                total += p.stat().st_size
            except OSError:
                continue
        return total

    def total_bytes(self) -> int:
        with self._lock:
            return self._scan_total_locked()

    def keys(self) -> list[str]:
        with self._lock:
            try:
                return [p.stem for p in self.cache_dir.iterdir()
                        if p.is_file() and p.suffix == ".jpg" and not p.name.startswith(".")]
            except OSError:
                return []

    def clear(self) -> None:
        with self._lock:
            self._images.clear()
            self._dims.clear()
            self._total_bytes = 0
            try:
                entries = list(self.cache_dir.iterdir())
            except OSError:
                entries = []
            for p in entries:
                if p.is_file() and (p.suffix in (".jpg", ".dims") or p.name.endswith(".tmp")):
                    try:
                        p.unlink()
                    except OSError:
                        pass
            # Leftover phone-fetch temp files from a crash live in thumbs/tmp (L5).
            tmp_dir = self.cache_dir / "tmp"
            if tmp_dir.is_dir():
                try:
                    for p in tmp_dir.rglob("*"):
                        if p.is_file():
                            try:
                                p.unlink()
                            except OSError:
                                pass
                    subdirs = [d for d in tmp_dir.rglob("*") if d.is_dir()]
                    for d in sorted(subdirs, key=lambda x: len(x.parts), reverse=True):
                        try:
                            d.rmdir()
                        except OSError:
                            pass
                    try:
                        tmp_dir.rmdir()
                    except OSError:
                        pass
                except OSError:
                    pass

    # -- internals --------------------------------------------------------------------
    def _trim_memory_locked(self) -> None:
        while len(self._images) > max(1, self.memory_items):
            self._images.popitem(last=False)

    def _evict_locked(self, keep: str | None = None) -> None:
        entries = []
        total = 0
        try:
            items = list(self.cache_dir.iterdir())
        except OSError:
            return
        for p in items:
            try:
                if not p.is_file():
                    continue
                if p.name.endswith(".tmp") or p.suffix != ".jpg" or p.name.startswith("."):
                    continue
                st = p.stat()
            except OSError:
                continue
            total += st.st_size
            entries.append((st.st_mtime_ns, p.name, p, st.st_size))
        if total <= self.max_bytes:
            self._total_bytes = total
            return
        entries.sort(key=lambda item: (item[0], item[1]))
        for _mtime, _name, path, size in entries:
            if total <= self.max_bytes:
                break
            key = path.stem
            if keep is not None and key == keep and size <= self.max_bytes:
                continue  # never evict the entry just written unless it alone exceeds the cap
            try:
                path.unlink()
            except OSError:
                continue
            try:
                self._dims_path_for(key).unlink()
            except OSError:
                pass
            total -= size
            self._images.pop(key, None)
            self._dims.pop(key, None)
        self._total_bytes = total


class _ThumbSignals(QObject):
    ready = Signal(str, bool)


class _ThumbWorker(QRunnable):
    def __init__(self, signals: _ThumbSignals, key: str, fn: Callable[[], bool]) -> None:
        super().__init__()
        self.signals = signals
        self.key = key
        self.fn = fn

    def run(self) -> None:  # noqa: D401 - QRunnable
        ok = False
        try:
            ok = bool(self.fn())
        except Exception:
            logger.debug("thumbnail job failed for key %s", self.key, exc_info=True)
            ok = False
        try:
            self.signals.ready.emit(self.key, ok)
        except RuntimeError:
            pass


def _pc_decode_job(store: ThumbnailStore, key: str, path: str) -> bool:
    img, dims = decode_image_file(Path(path), max_px=store.thumb_px)
    if img is None or img.isNull():
        logger.debug("thumbnail decode failed for %s", path)
        return False
    return store.put(key, img, orig_size=dims)


def _phone_fetch_job(store: ThumbnailStore, phone_provider, key: str, rel: str, size: int,
                     cancel: Event) -> bool:
    if phone_provider is None:
        return False
    if size <= 0:
        return False
    suffix = "." + ext_of(rel) if ext_of(rel) else ""
    tmp_dir = store.cache_dir / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp = tmp_dir / f"{uuid.uuid4().hex}{suffix}"
    try:
        phone_provider.copy_from_phone(
            rel, tmp, expected=int(size), progress=lambda done, total: None, cancel=cancel)
        if cancel.is_set() or not tmp.is_file():
            return False
        img, dims = decode_image_file(tmp, max_px=store.thumb_px)
        if img is None or img.isNull():
            logger.debug("thumbnail decode failed for phone image %s", rel)
            return False
        return store.put(key, img, orig_size=dims)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


class ThumbnailProvider(QObject):
    """Lazy, async thumbnail requests for the Browse page (GUI-thread API + callbacks)."""

    def __init__(self, store: ThumbnailStore, *, phone_provider=None,
                 pc_pool: QThreadPool | None = None, phone_pool: QThreadPool | None = None,
                 max_pending: int = MAX_PENDING, phone_concurrency: int = MAX_PHONE_CONCURRENCY,
                 max_key_rel: int = 4096, parent=None) -> None:
        super().__init__(parent)
        self.store = store
        self.phone_provider = phone_provider
        self.max_pending = int(max_pending)
        self.max_key_rel = max(1, int(max_key_rel))
        self._signals = _ThumbSignals(self)
        self._signals.ready.connect(self._on_ready)
        self._pc_pool = pc_pool or self._new_pool(2)
        self._phone_pool = phone_pool or self._new_pool(max(1, int(phone_concurrency)))
        self._owns_pools = pc_pool is None or phone_pool is None
        self._pending: dict[str, list[Callable]] = {}
        self._active: set[str] = set()
        self._failed: OrderedDict[str, None] = OrderedDict()
        self._pixmaps: OrderedDict[str, QPixmap] = OrderedDict()
        self._key_rel: OrderedDict[str, str] = OrderedDict()
        self._cancels: dict[str, Event] = {}
        self._inflight: dict[str, _ThumbWorker] = {}
        self._closed = False

    @staticmethod
    def _new_pool(max_threads: int) -> QThreadPool:
        pool = QThreadPool()
        pool.setMaxThreadCount(max_threads)
        return pool

    # -- keys / cache -----------------------------------------------------------------
    @staticmethod
    def key_for(rel: str, size, mtime) -> str:
        return thumb_key(rel, size, mtime)

    def has_cached(self, rel: str, size, mtime) -> bool:
        key = thumb_key(rel, size, mtime)
        return key in self._pixmaps or self.store.has(key)

    def dimensions(self, rel: str, size, mtime) -> tuple[int, int] | None:
        return self.store.dimensions(thumb_key(rel, size, mtime))

    def _remember(self, key: str, pix: QPixmap) -> None:
        self._pixmaps[key] = pix
        self._pixmaps.move_to_end(key)
        while len(self._pixmaps) > MEMORY_ITEMS:
            self._pixmaps.popitem(last=False)

    def _pixmap_for_key(self, key: str) -> QPixmap | None:
        pix = self._pixmaps.get(key)
        if pix is not None:
            self._pixmaps.move_to_end(key)
            return pix
        if key in self._failed:
            return None
        pix = self.store.get(key)
        if pix is not None and not pix.isNull():
            self._remember(key, pix)
            return pix
        return None

    def pixmap_for(self, rel: str, size, mtime) -> QPixmap | None:
        """Cache-only lookup (memory, then disk); triggers no background work."""
        return self._pixmap_for_key(thumb_key(rel, size, mtime))

    # -- request API ------------------------------------------------------------------
    def request(self, rel: str, is_phone: bool, size, mtime, callback: Callable | None = None) -> QPixmap | None:
        """Return a cached QPixmap, or queue lazy generation and return None.

        `callback(pixmap_or_none)` is invoked on the GUI thread when a queued request finishes.
        Pending keys are deduped (callbacks de-duplicated by identity) and the queue is capped at
        `max_pending`; requests beyond the cap return None without queueing (the row shows its
        kind icon and will re-request on its next repaint).
        """
        if self._closed:
            return None
        key = thumb_key(rel, size, mtime)
        self._key_rel[key] = rel
        self._key_rel.move_to_end(key)
        while len(self._key_rel) > self.max_key_rel:
            self._key_rel.popitem(last=False)  # bound bookkeeping (L2)
        pix = self._pixmap_for_key(key)
        if pix is not None:
            return pix
        if key in self._failed:
            return None
        try:
            size_int = int(size or 0)
        except (TypeError, ValueError):
            size_int = 0
        if key in self._pending:
            if callback is not None:
                waiters = self._pending[key]
                if not any(cb is callback for cb in waiters):
                    waiters.append(callback)
            return None
        if len(self._pending) >= self.max_pending:
            return None
        if is_phone and size_int <= 0:
            self._mark_failed(key)
            return None
        if not is_decodable_image(rel):
            self._mark_failed(key)
            return None
        waiters = [callback] if callback is not None else []
        self._pending[key] = waiters
        self._active.add(key)
        if is_phone:
            cancel = Event()
            self._cancels[key] = cancel
            job = (lambda: _phone_fetch_job(self.store, self.phone_provider, key, str(rel),
                                            size_int, cancel))
            pool = self._phone_pool
        else:
            job = lambda: _pc_decode_job(self.store, key, str(rel))
            pool = self._pc_pool
        worker = _ThumbWorker(self._signals, key, job)
        self._inflight[key] = worker
        try:
            pool.start(worker)
        except RuntimeError:
            self._inflight.pop(key, None)
            self._pending.pop(key, None)
            self._active.discard(key)
            self._cancels.pop(key, None)
            self._mark_failed(key)
        return None

    # -- completion (GUI thread) ------------------------------------------------------
    def _on_ready(self, key: str, ok: bool) -> None:
        self._inflight.pop(key, None)
        self._cancels.pop(key, None)
        if self._closed or key not in self._active:
            self._pending.pop(key, None)
            return
        self._active.discard(key)
        callbacks = self._pending.pop(key, [])
        pix: QPixmap | None = None
        if ok:
            image = self.store.get_image(key)
            if image is not None and not image.isNull():
                pix = QPixmap.fromImage(image)
                if pix.isNull():
                    pix = None
        if pix is not None:
            self._remember(key, pix)
        else:
            self._mark_failed(key)
        for callback in callbacks:
            try:
                callback(pix)
            except RuntimeError:
                pass  # receiver widget/model already destroyed
            except Exception:
                logger.exception("thumbnail callback failed")

    def _mark_failed(self, key: str) -> None:
        self._failed[key] = None
        self._failed.move_to_end(key)
        while len(self._failed) > 2048:
            self._failed.popitem(last=False)

    def clear_failed(self) -> None:
        self._failed.clear()

    def invalidate(self, rel: str, size, mtime) -> None:
        """Drop a cached thumbnail (memory + disk) e.g. after rename/delete."""
        key = thumb_key(rel, size, mtime)
        self._forget_key(key)

    def invalidate_prefix(self, prefix: str) -> None:
        """Drop cached thumbnails for `prefix` and everything below it (renamed/deleted folder)."""
        import unicodedata

        norm_prefix = unicodedata.normalize("NFC", str(prefix)).replace("/", "\\").rstrip("\\")
        if not norm_prefix:
            return
        needles = (norm_prefix + "\\", norm_prefix + "/")
        for key, rel in list(self._key_rel.items()):
            if rel == norm_prefix or str(rel).startswith(needles):
                self._forget_key(key)

    def _forget_key(self, key: str) -> None:
        self._pixmaps.pop(key, None)
        self._failed.pop(key, None)
        self._key_rel.pop(key, None)
        cancel = self._cancels.pop(key, None)
        if cancel is not None:
            cancel.set()
        self._pending.pop(key, None)
        self._active.discard(key)
        self.store.remove(key)

    def shutdown(self, timeout_ms: int = 2000) -> None:
        """Stop accepting work, cancel phone fetches and wait briefly for pools."""
        if self._closed:
            return
        self._closed = True
        for cancel in list(self._cancels.values()):
            cancel.set()
        self._cancels.clear()
        self._pending.clear()
        self._active.clear()
        for pool in (self._pc_pool, self._phone_pool):
            try:
                pool.clear()
            except Exception:
                pass
            try:
                pool.waitForDone(int(timeout_ms))
            except Exception:
                pass
        self._inflight.clear()
        self._cancels.clear()

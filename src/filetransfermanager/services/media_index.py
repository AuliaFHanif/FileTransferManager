"""Qt-free image indexer for AI tagging (plan §5.1, stage T3).

Walks the read-only PC backup mirror (`Config.dest_dir_for(device)`), applies the skip rules
(thumbnail directories, Android `.Trash`, tiny files), reads header-only dimensions with EXIF
orientation tag 274 (never `ImageOps.exif_transpose`, which would decode the full pixel
buffer), streams sha256 in 1 MB blocks and upserts `media_file` rows into `tags.db`.

Incremental: a file whose stored size + mtime still match and whose row already has a sha256
is left untouched (no Pillow open, no hash, no DB write; a previously 'gone' row is
resurrected from a usable analysis, and an 'analyzed' row without a usable analysis is repaired
back to 'new'). Content is deduped by sha256, so identical files share one `content_analysis`
row; a file whose sha has a usable analysis (ok, or stale with a category) becomes 'analyzed'
immediately (no GPU work later). When the sha changes the old analysis row is kept (shared
content) and the file returns to 'new'. Image files no longer on disk become 'gone' (rows kept)
— only after a complete, uncancelled walk that found at least one image (an empty or
mispointed destination never wipes the library), and never when the destination is missing.

Transient read errors (PermissionError / sharing violation / device I/O from dims or hash) are
NOT treated as bad content: the existing row (sha, dims, analysis link) is left untouched, the
file is retried on the next index, and the file is counted in `errors`. Undecodable content
(PIL decode errors, corrupt bytes) becomes status='skipped' reason='invalid_image'.

Skip rules in order (no Pillow open, no hash): `.thumbnails` segment -> 'thumb_dir' (toggle
`skip_thumbnail_dirs`); `.Trash` segment -> 'trash_dir' (toggle `skip_trash_dirs`); size <
`skip_small_kb` -> 'small'. After the Pillow header read: side < `min_side_px` -> 'tiny_dims';
decode/hash failure on bad content -> 'invalid_image'.

Stats counters
- images                image files in the walk (== progress total)
- skipped_small / skipped_thumb_dir / skipped_trash_dir / skipped_tiny_dims / skipped_invalid:
  skip-rule matches
- hashed                files whose sha256 was computed this run
- unchanged             files skipped by the size+mtime+sha fast path
- rehashed              hashed files that already had a stored sha (changed size/mtime)
- new_sha               hashed files whose sha differs from the stored sha (or had none)
- gone                  rows newly marked 'gone'
- unique_content_total  distinct sha256 among non-gone rows at the end of the run
- bytes_read            sum of sizes of the files hashed this run
- errors                files that hit a transient read error (row left untouched, retried)
- skipped_empty_scan    True when the walk found 0 image files, so the 'gone' sweep was skipped
- elapsed_s             wall seconds for the call
"""
from __future__ import annotations

import errno
import hashlib
import os
import threading
import time
import unicodedata
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from filetransfermanager.core import tagsdb
from filetransfermanager.core.taxonomy import IMAGE_EXTS

__all__ = [
    "IMAGE_EXTS",
    "IndexStats",
    "sha256_file",
    "image_dims",
    "iter_image_files",
    "register_heif_opener",
    "index_dest",
]

STAGING_DIR = ".filetransfermanager-tmp"
THUMBNAIL_DIR = ".thumbnails"
TRASH_DIR = ".trash"
DEFAULT_SKIP_SMALL_KB = 16
DEFAULT_MIN_SIDE_PX = 64
HASH_CHUNK = 1 << 20
_COMMIT_BATCH = 250

_HEIF_READY: bool | None = None
_HEIF_LOCK = threading.Lock()

# errno values that mean "could not read right now" (access/sharing violation, busy, device IO)
# rather than "these bytes are not an image".
_TRANSIENT_ERRNOS = frozenset({
    errno.EACCES, errno.EPERM, errno.EBUSY, errno.EAGAIN, errno.EIO, errno.ENOMEM,
    errno.ENOENT, errno.ETIMEDOUT,
})


@dataclass
class IndexStats:
    images: int = 0
    skipped_small: int = 0
    skipped_thumb_dir: int = 0
    skipped_trash_dir: int = 0
    skipped_tiny_dims: int = 0
    skipped_invalid: int = 0
    hashed: int = 0
    unchanged: int = 0
    rehashed: int = 0
    new_sha: int = 0
    gone: int = 0
    unique_content_total: int = 0
    bytes_read: int = 0
    errors: int = 0
    skipped_empty_scan: bool = False
    elapsed_s: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def register_heif_opener() -> bool:
    """Register pillow-heif's Pillow opener once (idempotent, thread-safe). True on success."""
    global _HEIF_READY
    if _HEIF_READY is not None:
        return _HEIF_READY
    with _HEIF_LOCK:
        if _HEIF_READY is None:
            ok = False
            try:
                import pillow_heif

                pillow_heif.register_heif_opener()
                ok = True
            except Exception:  # pragma: no cover - optional dependency
                ok = False
            _HEIF_READY = ok
    return _HEIF_READY


def _ext_of(name: str) -> str:
    if "." not in name or name.startswith("."):
        return ""
    return name.rsplit(".", 1)[-1].lower()


def sha256_file(path: str | os.PathLike[str], chunk: int = HASH_CHUNK) -> str:
    """Streaming sha256 of a file, reading `chunk` bytes at a time (default 1 MB)."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def image_dims(path: str | os.PathLike[str]) -> tuple[int, int]:
    """Display dimensions (w, h) after EXIF orientation, reading headers only.

    Uses `Image.open` lazily: `im.size` + EXIF tag 274; swaps width/height for orientations
    5-8. Raises on undecodable/corrupt images (caller maps that to status='skipped'
    reason='invalid_image'). Never calls `ImageOps.exif_transpose`.
    """
    register_heif_opener()
    from PIL import Image

    with Image.open(path) as im:
        width, height = im.size
        orientation: Any = None
        try:
            exif = im.getexif()
        except Exception:
            exif = None
        if exif is not None:
            try:
                orientation = exif.get(274)
            except Exception:
                orientation = None
    try:
        orientation = int(orientation)
    except (TypeError, ValueError):
        orientation = None
    if orientation in (5, 6, 7, 8):
        width, height = height, width
    return int(width), int(height)


def iter_image_files(dest_dir: str | os.PathLike[str]) -> Iterator[tuple[str, str]]:
    """Yield (NFC backslash rel, full OS path) for every image file under `dest_dir`.

    Deterministic order (sorted folders/files), skips any `.filetransfermanager-tmp` staging segment,
    filters by IMAGE_EXTS. Non-image files, PDFs, videos are ignored.
    """
    root = Path(dest_dir)
    if not root.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d.casefold() != STAGING_DIR)
        for name in sorted(filenames):
            if _ext_of(name) not in IMAGE_EXTS:
                continue
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root).replace("/", "\\")
            yield unicodedata.normalize("NFC", rel), full


def _has_dir_segment(rel: str, segment: str) -> bool:
    """True when a directory segment (any part except the file name) equals `segment`
    case-insensitively."""
    target = segment.casefold()
    parts = rel.split("\\")[:-1]
    return any(part.casefold() == target for part in parts)


def _is_transient_read_error(exc: BaseException) -> bool:
    """True for I/O-style failures that should be retried on the next index instead of being
    recorded as undecodable content.

    PIL signals bad content with UnidentifiedImageError / SyntaxError / ValueError or a bare
    OSError without errno ("image file is truncated"); access/sharing violations and device
    I/O errors surface as PermissionError/FileNotFoundError/timeouts or an OSError carrying an
    IO errno and are transient.
    """
    if isinstance(exc, (PermissionError, FileNotFoundError, TimeoutError, BlockingIOError,
                        InterruptedError)):
        return True
    if isinstance(exc, OSError) and getattr(exc, "errno", None) in _TRANSIENT_ERRNOS:
        return True
    return False


def _cancelled(cancel) -> bool:
    """Accept None, an Event-like (is_set()) or a callable (same dual convention as scan_phone)."""
    if cancel is None:
        return False
    is_set = getattr(cancel, "is_set", None)
    if callable(is_set):
        try:
            return bool(is_set())
        except Exception:
            return False
    if callable(cancel):
        try:
            return bool(cancel())
        except Exception:
            return False
    return bool(cancel)


def _same_mtime(stored: Any, current: float) -> bool:
    try:
        return abs(float(stored) - float(current)) < 1e-6
    except (TypeError, ValueError):
        return False


def _record_skip(conn, rel: str, size: int, mtime: float, ext: str, reason: str,
                 existing) -> int:
    """Write a skipped row unless the stored row already says exactly the same thing."""
    if (existing is not None and existing["status"] == "skipped"
            and existing["reason"] == reason
            and int(existing["size"] or 0) == size
            and _same_mtime(existing["mtime"], mtime)):
        return 0
    tagsdb.upsert_file(conn, rel, size=size, mtime=mtime, ext=ext, status="skipped",
                       reason=reason, commit=False)
    return 1


def index_dest(conn, dest_dir: str | os.PathLike[str], *, skip_small_kb: float = DEFAULT_SKIP_SMALL_KB,
               skip_thumbnail_dirs: bool = True, skip_trash_dirs: bool = True,
               min_side_px: int = DEFAULT_MIN_SIDE_PX,
               hasher: Callable[[str], str] = sha256_file,
               dims_fn: Callable[[str], tuple[int, int]] = image_dims,
               progress: Callable[[int, int], None] | None = None,
               cancel=None) -> IndexStats:
    """Index every image under `dest_dir` into `tags.db` (read-only on the mirror).

    `progress(done, total)` is called once per image file processed (counted in files).
    `cancel` (callable or Event-like) stops early; a cancelled walk never marks files 'gone'.
    The 'gone' sweep only runs after a complete walk that found at least one image file: an
    empty or mispointed destination returns with gone=0 and stats.skipped_empty_scan=True.
    """
    started = time.perf_counter()
    stats = IndexStats()
    root = Path(dest_dir)
    if not root.is_dir():
        stats.skipped_empty_scan = True
        stats.elapsed_s = round(time.perf_counter() - started, 3)
        return stats
    register_heif_opener()
    files = list(iter_image_files(root))
    total = len(files)
    stats.images = total
    small_limit = float(skip_small_kb or 0) * 1024.0
    seen_rels: set[str] = set()
    pending = 0
    done = 0
    cancelled = False

    try:
        for rel, full in files:
            if _cancelled(cancel):
                cancelled = True
                break
            try:
                st = os.stat(full)
            except OSError:
                done += 1
                if progress is not None:
                    progress(done, total)
                continue
            size = int(st.st_size)
            mtime = float(st.st_mtime)
            ext = _ext_of(rel.rsplit("\\", 1)[-1])
            seen_rels.add(rel)
            existing = tagsdb.file_row(conn, rel)

            if skip_thumbnail_dirs and _has_dir_segment(rel, THUMBNAIL_DIR):
                # 1) thumbnail cache directory: no Pillow open, no hash
                stats.skipped_thumb_dir += 1
                pending += _record_skip(conn, rel, size, mtime, ext, "thumb_dir", existing)
            elif skip_trash_dirs and _has_dir_segment(rel, TRASH_DIR):
                # 1b) Android .Trash (recently deleted on the phone): no Pillow open, no hash
                stats.skipped_trash_dir += 1
                pending += _record_skip(conn, rel, size, mtime, ext, "trash_dir", existing)
            elif small_limit > 0 and size < small_limit:
                # 2) tiny file (stickers/icons/thumbnails): no Pillow open, no hash
                stats.skipped_small += 1
                pending += _record_skip(conn, rel, size, mtime, ext, "small", existing)
            elif (existing is not None and existing["sha256"]
                  and int(existing["size"] or 0) == size and _same_mtime(existing["mtime"], mtime)):
                # 3) incremental hit: same size + mtime and a stored hash
                stats.unchanged += 1
                if existing["status"] == "gone":
                    new_status = ("analyzed" if tagsdb.has_usable_analysis(conn, existing["sha256"])
                                  else "new")
                    tagsdb.set_file_status(conn, rel, new_status, sha256=existing["sha256"],
                                           commit=False)
                    pending += 1
                elif (existing["status"] == "analyzed"
                      and not tagsdb.has_usable_analysis(conn, existing["sha256"])):
                    # repair a stuck 'analyzed' row whose analysis is missing/failed/blank
                    tagsdb.set_file_status(conn, rel, "new", reason=None, commit=False)
                    pending += 1
            else:
                # 4) header-only dimensions with EXIF orientation 274
                dims_error: BaseException | None = None
                width = height = None
                try:
                    width, height = dims_fn(full)
                    if width is None or height is None:
                        raise ValueError("no dimensions")
                except Exception as exc:
                    dims_error = exc
                if dims_error is not None:
                    if _is_transient_read_error(dims_error):
                        # sharing violation / device I/O: leave the existing row untouched
                        stats.errors += 1
                    else:
                        stats.skipped_invalid += 1
                        pending += _record_skip(conn, rel, size, mtime, ext, "invalid_image", existing)
                elif int(width) < int(min_side_px) or int(height) < int(min_side_px):
                    stats.skipped_tiny_dims += 1
                    pending += _record_skip(conn, rel, size, mtime, ext, "tiny_dims", existing)
                else:
                    # 5) stream sha256 (any OSError here is a read error, not bad content)
                    transient = False
                    sha = ""
                    try:
                        sha = hasher(full)
                    except OSError:
                        transient = True
                    except Exception:
                        sha = ""
                    if not sha and transient:
                        stats.errors += 1
                    elif not sha:
                        stats.skipped_invalid += 1
                        pending += _record_skip(conn, rel, size, mtime, ext, "invalid_image", existing)
                    else:
                        stats.hashed += 1
                        stats.bytes_read += size
                        old_sha = existing["sha256"] if existing is not None else None
                        if old_sha:
                            stats.rehashed += 1
                        if sha != old_sha:
                            stats.new_sha += 1
                        # 'analyzed' only when the content has a usable analysis (ok, or stale
                        # with a category); otherwise the file is queued as 'new' (also repairs
                        # a failed-analysis row that was left marked analyzed).
                        new_status = ("analyzed" if tagsdb.has_usable_analysis(conn, sha)
                                      else "new")
                        tagsdb.upsert_file(conn, rel, size=size, mtime=mtime, ext=ext,
                                           width=int(width), height=int(height), sha256=sha,
                                           status=new_status, reason=None, commit=False)
                        pending += 1
            done += 1
            if pending >= _COMMIT_BATCH:
                conn.commit()
                pending = 0
            if progress is not None:
                progress(done, total)
    except BaseException:
        conn.rollback()
        raise
    conn.commit()

    if not cancelled:
        if total == 0:
            # empty / mispointed destination: never mass-mark the library 'gone'
            stats.skipped_empty_scan = True
        else:
            stats.gone = tagsdb.mark_gone_except(conn, seen_rels)
    stats.unique_content_total = int(conn.execute(
        "SELECT COUNT(DISTINCT sha256) FROM media_file "
        "WHERE status != 'gone' AND sha256 IS NOT NULL AND sha256 != ''"
    ).fetchone()[0])
    stats.elapsed_s = round(time.perf_counter() - started, 3)
    return stats

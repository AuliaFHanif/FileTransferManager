"""Stage T3: media indexer — ext filter, skip rules, EXIF dims, streaming sha256, content
dedupe, incremental re-index (no re-hash), gone/resurrect, progress, cancel, HEIC."""
from __future__ import annotations

import hashlib
import os
import random
import shutil
import threading
from pathlib import Path

import pytest
from PIL import Image, ImageOps

from filetransfermanager.core import tagsdb
from filetransfermanager.core.taxonomy import IMAGE_EXTS as TAXONOMY_IMAGE_EXTS, Analysis
from filetransfermanager.services import media_index
from filetransfermanager.services.media_index import (
    IMAGE_EXTS,
    IndexStats,
    image_dims,
    index_dest,
    iter_image_files,
    register_heif_opener,
    sha256_file,
)


@pytest.fixture()
def conn(tmp_path):
    connection = tagsdb.connect(tmp_path / "tags.db")
    yield connection
    connection.close()


def noise_image(width: int, height: int, seed: int) -> Image.Image:
    rnd = random.Random(seed)
    return Image.frombytes("RGB", (width, height), rnd.randbytes(width * height * 3))


def write_jpeg(path: Path, width: int = 200, height: int = 150, seed: int = 1,
               orientation: int | None = None, quality: int = 85) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    kwargs = {"quality": quality}
    if orientation is not None:
        exif = Image.Exif()
        exif[274] = orientation
        kwargs["exif"] = exif
    noise_image(width, height, seed).save(path, "JPEG", **kwargs)
    return path


def write_png(path: Path, width: int = 200, height: int = 150, seed: int = 1) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    noise_image(width, height, seed).save(path, "PNG")
    return path


def write_heic(path: Path, width: int = 300, height: int = 225, seed: int = 1) -> Path:
    pillow_heif = pytest.importorskip("pillow_heif")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        pillow_heif.from_pillow(noise_image(width, height, seed)).save(str(path))
    except Exception as exc:  # pragma: no cover - depends on the optional encoder
        pytest.skip(f"pillow_heif cannot write HEIC here: {exc}")
    return path


def make_hasher():
    calls: list[str] = []

    def hasher(path: str) -> str:
        calls.append(path)
        return sha256_file(path)

    return hasher, calls


def make_dims():
    calls: list[str] = []

    def dims(path: str) -> tuple[int, int]:
        calls.append(path)
        return image_dims(path)

    return dims, calls


def processed(stats: IndexStats) -> int:
    return (stats.hashed + stats.unchanged + stats.skipped_small + stats.skipped_thumb_dir
            + stats.skipped_trash_dir + stats.skipped_tiny_dims + stats.skipped_invalid
            + stats.errors)


# ---------------------------------------------------------------------------
# Low-level helpers
# ---------------------------------------------------------------------------
def test_image_exts_matches_taxonomy_and_decodable_set():
    assert IMAGE_EXTS == TAXONOMY_IMAGE_EXTS
    # D-T2: the same decoder set as ui/thumbs.py DECODABLE_EXTS, including jfif (M4)
    assert IMAGE_EXTS == frozenset({"jpg", "jpeg", "jfif", "png", "webp", "heic", "heif", "gif",
                                    "bmp", "tif", "tiff"})
    assert "jfif" in IMAGE_EXTS


def test_register_heif_opener_is_idempotent():
    assert register_heif_opener() is True
    assert register_heif_opener() is True


def test_sha256_file_streams_in_chunks(tmp_path):
    data = os.urandom(100_123)
    path = tmp_path / "blob.bin"
    path.write_bytes(data)
    expected = hashlib.sha256(data).hexdigest()
    assert sha256_file(path) == expected
    assert sha256_file(path, chunk=7) == expected
    assert sha256_file(str(path), chunk=4096) == expected
    assert sha256_file(path, chunk=1 << 24) == expected
    empty = tmp_path / "empty.bin"
    empty.write_bytes(b"")
    assert sha256_file(empty) == hashlib.sha256(b"").hexdigest()


def test_iter_image_files_ext_filter_staging_and_order(tmp_path):
    root = tmp_path / "mirror"
    image_files = [
        "DCIM/Camera/a.jpg", "DCIM/Camera/B.JPG", "DCIM/Camera/c.jpeg", "DCIM/Camera/d.png",
        "DCIM/Camera/e.webp", "DCIM/Camera/f.gif", "DCIM/Camera/g.bmp", "DCIM/Camera/h.tif",
        "DCIM/Camera/i.tiff", "Pictures/j.heic", "Pictures/k.heif", "Pictures/l.jfif",
    ]
    ignored = [
        "DCIM/Camera/video.mp4", "DCIM/Camera/doc.pdf", "DCIM/Camera/note.txt",
        "DCIM/Camera/noext", "DCIM/Camera/.hidden.jpg",
    ]
    for rel in image_files + ignored:
        path = root.joinpath(*rel.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    # staging dir is skipped entirely (any case)
    for stage in (".filetransfermanager-tmp", ".FILETRANSFERMANAGER-TMP"):
        path = root / stage / "staged.jpg"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")

    found = list(iter_image_files(root))
    rels = [rel for rel, _ in found]
    assert rels == sorted(r.replace("/", "\\") for r in image_files)
    for rel, full in found:
        assert Path(full).is_file()
        assert rel.rsplit("\\", 1)[-1] == Path(full).name
        assert rel.lower() == Path(full).relative_to(root).as_posix().replace("/", "\\").lower()
    # non-existent dir -> empty iterator
    assert list(iter_image_files(tmp_path / "missing")) == []


def test_iter_image_files_nfc_rel_paths(tmp_path):
    root = tmp_path / "mirror"
    folder = root / "DCIM" / "Camera"
    folder.mkdir(parents=True)
    # decomposed (NFD) file name on disk -> NFC rel path in the walk
    name_nfd = "caf\u0065\u0301.jpg"
    (folder / name_nfd).write_bytes(b"x")
    found = list(iter_image_files(root))
    assert len(found) == 1
    rel, full = found[0]
    assert rel == "DCIM\\Camera\\caf\u00e9.jpg"
    assert Path(full).is_file()


@pytest.mark.parametrize("orientation, expected", [
    (None, (200, 150)),
    (1, (200, 150)), (2, (200, 150)), (3, (200, 150)), (4, (200, 150)),
    (5, (150, 200)), (6, (150, 200)), (7, (150, 200)), (8, (150, 200)),
])
def test_image_dims_exif_orientation(tmp_path, orientation, expected):
    path = write_jpeg(tmp_path / "img.jpg", 200, 150, seed=1, orientation=orientation)
    assert image_dims(path) == expected


def test_image_dims_never_calls_exif_transpose(tmp_path, monkeypatch):
    path = write_jpeg(tmp_path / "rot.jpg", 300, 150, seed=2, orientation=6)

    def forbidden(*args, **kwargs):
        raise AssertionError("ImageOps.exif_transpose must not be called by the indexer")

    monkeypatch.setattr(ImageOps, "exif_transpose", forbidden)
    assert image_dims(path) == (150, 300)
    conn = tagsdb.connect(tmp_path / "tags.db")
    try:
        stats = index_dest(conn, tmp_path)
        assert stats.hashed == 1
        row = tagsdb.file_row(conn, "rot.jpg")
        assert (row["width"], row["height"]) == (150, 300)
    finally:
        conn.close()


def test_image_dims_raises_on_corrupt_file(tmp_path):
    bad = tmp_path / "bad.jpg"
    bad.write_bytes(b"not an image at all" * 100)
    with pytest.raises(Exception):
        image_dims(bad)


# ---------------------------------------------------------------------------
# Skip rules
# ---------------------------------------------------------------------------
def test_skip_small_files_and_threshold_override(tmp_path, conn):
    root = tmp_path / "mirror"
    small = root / "DCIM" / "Camera" / "sticker.jpg"
    small.parent.mkdir(parents=True)
    # a flat-colour 200x150 JPEG is a valid image (dims fine) but well under 16 KB
    Image.new("RGB", (200, 150), (255, 0, 0)).save(small, "JPEG")
    assert small.stat().st_size < 16 * 1024

    stats = index_dest(conn, root)
    assert stats.images == 1 and stats.skipped_small == 1 and stats.hashed == 0
    row = tagsdb.file_row(conn, "DCIM\\Camera\\sticker.jpg")
    assert row["status"] == "skipped" and row["reason"] == "small"
    assert row["sha256"] is None and row["width"] is None and row["height"] is None
    assert row["size"] == small.stat().st_size and row["ext"] == "jpg"

    # threshold is configurable: 0 disables the small-file rule (then it's processed)
    conn2 = tagsdb.connect(tmp_path / "tags2.db")
    try:
        stats = index_dest(conn2, root, skip_small_kb=0)
        assert stats.skipped_small == 0 and stats.hashed == 1
        row = tagsdb.file_row(conn2, "DCIM\\Camera\\sticker.jpg")
        assert row["status"] == "new" and row["sha256"]
        assert (row["width"], row["height"]) == (200, 150)
    finally:
        conn2.close()


def test_skip_thumbnail_dirs_and_override(tmp_path, conn):
    root = tmp_path / "mirror"
    write_jpeg(root / "Pictures" / ".thumbnails" / "big.jpg", seed=1)
    write_jpeg(root / "Pictures" / ".thumbnails" / "sub" / "nested.jpg", seed=2)
    # skip rules take priority: a tiny image under .thumbnails is skipped as thumb_dir
    tiny_thumb = root / "Pictures" / ".thumbnails" / "tiny.jpg"
    Image.new("RGB", (4, 4), (0, 0, 0)).save(tiny_thumb, "JPEG")
    write_jpeg(root / "DCIM" / "Camera" / "ok.jpg", seed=3)

    stats = index_dest(conn, root)
    assert stats.images == 4
    assert stats.skipped_thumb_dir == 3 and stats.skipped_small == 0 and stats.hashed == 1
    for rel in ("Pictures\\.thumbnails\\big.jpg", "Pictures\\.thumbnails\\sub\\nested.jpg",
                "Pictures\\.thumbnails\\tiny.jpg"):
        row = tagsdb.file_row(conn, rel)
        assert row["status"] == "skipped" and row["reason"] == "thumb_dir"
        assert row["sha256"] is None
    assert tagsdb.file_row(conn, "DCIM\\Camera\\ok.jpg")["status"] == "new"

    conn2 = tagsdb.connect(tmp_path / "tags2.db")
    try:
        stats = index_dest(conn2, root, skip_thumbnail_dirs=False)
        assert stats.skipped_thumb_dir == 0 and stats.hashed == 3 and stats.skipped_small == 1
    finally:
        conn2.close()


def test_skip_tiny_dimensions_and_min_side_override(tmp_path, conn):
    root = tmp_path / "mirror"
    # 40x400 noise PNG is > 16 KB but one side is < 64 px
    tiny = write_png(root / "DCIM" / "Camera" / "thin.png", 40, 400, seed=1)
    assert tiny.stat().st_size > 16 * 1024

    stats = index_dest(conn, root)
    assert stats.skipped_tiny_dims == 1 and stats.hashed == 0
    row = tagsdb.file_row(conn, "DCIM\\Camera\\thin.png")
    assert row["status"] == "skipped" and row["reason"] == "tiny_dims"
    assert row["sha256"] is None

    conn2 = tagsdb.connect(tmp_path / "tags2.db")
    try:
        stats = index_dest(conn2, root, min_side_px=32)
        assert stats.skipped_tiny_dims == 0 and stats.hashed == 1
        row = tagsdb.file_row(conn2, "DCIM\\Camera\\thin.png")
        assert row["status"] == "new" and (row["width"], row["height"]) == (40, 400)
    finally:
        conn2.close()


def test_skip_invalid_image_bytes_and_hash_failure(tmp_path, conn):
    root = tmp_path / "mirror"
    bad = root / "DCIM" / "Camera" / "bad.jpg"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(b"this is not a jpeg" * 2000)   # > 16 KB, undecodable
    bad2 = root / "DCIM" / "Camera" / "bad2.png"
    bad2.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 30000)

    stats = index_dest(conn, root)
    assert stats.images == 2 and stats.skipped_invalid == 2 and stats.hashed == 0
    for rel in ("DCIM\\Camera\\bad.jpg", "DCIM\\Camera\\bad2.png"):
        row = tagsdb.file_row(conn, rel)
        assert row["status"] == "skipped" and row["reason"] == "invalid_image"
        assert row["sha256"] is None

    # a non-OSError failure from the hasher (bad content pipeline) is also invalid_image;
    # OSError/PermissionError from the hasher is a transient read error instead (see below)
    root2 = tmp_path / "mirror2"
    write_jpeg(root2 / "DCIM" / "Camera" / "good.jpg", seed=5)

    def failing_hasher(path):
        raise ValueError("cannot hash content")

    conn2 = tagsdb.connect(tmp_path / "tags2.db")
    try:
        stats = index_dest(conn2, root2, hasher=failing_hasher)
        assert stats.hashed == 0 and stats.skipped_invalid == 1 and stats.errors == 0
        row = tagsdb.file_row(conn2, "DCIM\\Camera\\good.jpg")
        assert row["status"] == "skipped" and row["reason"] == "invalid_image"
        assert row["sha256"] is None
    finally:
        conn2.close()


# ---------------------------------------------------------------------------
# Content dedupe, analyzed reuse, incremental behaviour
# ---------------------------------------------------------------------------
def test_identical_content_two_paths_share_sha_both_rows(tmp_path, conn):
    root = tmp_path / "mirror"
    first = write_jpeg(root / "DCIM" / "Camera" / "one.jpg", seed=7)
    second = root / "Pictures" / "copy_of_one.jpg"
    second.parent.mkdir(parents=True)
    shutil.copyfile(first, second)
    # different mtimes so both are hashed on the first run
    os.utime(second, (first.stat().st_atime + 10, first.stat().st_mtime + 10))

    stats = index_dest(conn, root)
    assert stats.images == 2 and stats.hashed == 2 and stats.new_sha == 2
    assert stats.unique_content_total == 1
    one = tagsdb.file_row(conn, "DCIM\\Camera\\one.jpg")
    two = tagsdb.file_row(conn, "Pictures\\copy_of_one.jpg")
    assert one["sha256"] == two["sha256"] == sha256_file(first)
    assert one["status"] == "new" and two["status"] == "new"
    assert one["sha256"] != ""

    # analysing the shared content marks BOTH files analyzed
    tagsdb.save_analysis(conn, one["sha256"], Analysis(category="food", tags=("burger",)),
                         model="qwen3vl-4b", prompt_version=1, input_px=640, elapsed_ms=900)
    assert tagsdb.file_row(conn, "DCIM\\Camera\\one.jpg")["status"] == "analyzed"
    assert tagsdb.file_row(conn, "Pictures\\copy_of_one.jpg")["status"] == "analyzed"


def test_newly_discovered_file_with_known_sha_becomes_analyzed_immediately(tmp_path, conn):
    root = tmp_path / "mirror"
    first = write_jpeg(root / "DCIM" / "Camera" / "one.jpg", seed=8)
    index_dest(conn, root)
    sha = tagsdb.file_row(conn, "DCIM\\Camera\\one.jpg")["sha256"]
    tagsdb.save_analysis(conn, sha, Analysis(category="pets", tags=("cat",)), model="qwen3vl-4b",
                         prompt_version=1, input_px=640, elapsed_ms=900)
    assert tagsdb.file_row(conn, "DCIM\\Camera\\one.jpg")["status"] == "analyzed"

    # a new file with the same content is linked to the existing analysis without GPU work
    second = root / "Pictures" / "dup.jpg"
    second.parent.mkdir(parents=True)
    shutil.copyfile(first, second)
    os.utime(second, (first.stat().st_atime + 50, first.stat().st_mtime + 50))
    stats = index_dest(conn, root)
    assert stats.hashed == 1 and stats.unchanged == 1 and stats.new_sha == 1
    assert stats.unique_content_total == 1
    assert tagsdb.file_row(conn, "Pictures\\dup.jpg")["status"] == "analyzed"
    assert tagsdb.file_row(conn, "DCIM\\Camera\\one.jpg")["status"] == "analyzed"


def test_incremental_second_run_does_not_hash_or_open_pillow(tmp_path, conn):
    root = tmp_path / "mirror"
    write_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    write_png(root / "DCIM" / "Screenshots" / "b.png", seed=2)
    write_jpeg(root / "DCIM" / "Camera" / "c.jpg", seed=3)
    small = root / "DCIM" / "Camera" / "small.jpg"
    Image.new("RGB", (8, 8)).save(small, "JPEG")
    write_jpeg(root / "Pictures" / ".thumbnails" / "t.jpg", seed=4)

    hasher1, calls1 = make_hasher()
    dims1, dims_calls1 = make_dims()
    stats1 = index_dest(conn, root, hasher=hasher1, dims_fn=dims1)
    assert stats1.images == 5
    assert stats1.hashed == 3 and len(calls1) == 3
    assert stats1.unchanged == 0 and stats1.rehashed == 0 and stats1.new_sha == 3
    assert stats1.skipped_small == 1 and stats1.skipped_thumb_dir == 1
    assert stats1.unique_content_total == 3
    assert stats1.gone == 0
    assert len(dims_calls1) == 3   # small + thumb rows never opened with Pillow

    hasher2, calls2 = make_hasher()
    dims2, dims_calls2 = make_dims()
    stats2 = index_dest(conn, root, hasher=hasher2, dims_fn=dims2)
    assert calls2 == [] and dims_calls2 == []          # no hash, no Pillow on re-index
    assert stats2.hashed == 0 and stats2.rehashed == 0 and stats2.new_sha == 0
    assert stats2.unchanged == 3
    assert stats2.skipped_small == 1 and stats2.skipped_thumb_dir == 1
    assert stats2.bytes_read == 0 and stats2.gone == 0
    assert stats2.unique_content_total == 3
    assert stats2.images == 5
    assert stats2.elapsed_s >= 0.0


def test_mtime_change_rehashes_and_size_or_content_change_resets_analyzed(tmp_path, conn):
    root = tmp_path / "mirror"
    path = write_jpeg(root / "DCIM" / "Camera" / "a.jpg", 200, 150, seed=11)
    other = write_jpeg(root / "DCIM" / "Camera" / "b.jpg", 200, 150, seed=12)
    hasher, calls = make_hasher()
    index_dest(conn, root, hasher=hasher)
    assert len(calls) == 2
    sha_a = tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["sha256"]
    tagsdb.save_analysis(conn, sha_a, Analysis(category="food", tags=("burger",)), model="qwen3vl-4b",
                         prompt_version=1, input_px=640, elapsed_ms=900)
    assert tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["status"] == "analyzed"

    # mtime-only change on a.jpg -> re-hash; same content -> stays analyzed, not a new sha
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    hasher2, calls2 = make_hasher()
    stats = index_dest(conn, root, hasher=hasher2)
    assert len(calls2) == 1 and calls2[0] == str(path)
    assert stats.hashed == 1 and stats.rehashed == 1 and stats.new_sha == 0 and stats.unchanged == 1
    row = tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")
    assert row["sha256"] == sha_a and row["status"] == "analyzed"
    assert abs(row["mtime"] - st.st_mtime) > 1.0

    # content change (different bytes -> different size and sha) resets the analyzed row to 'new'
    new_img = write_jpeg(path, 260, 200, seed=99)
    new_sha = sha256_file(new_img)
    assert new_sha != sha_a
    hasher3, calls3 = make_hasher()
    stats = index_dest(conn, root, hasher=hasher3)
    assert len(calls3) == 1
    assert stats.rehashed == 1 and stats.new_sha == 1 and stats.unchanged == 1
    row = tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")
    assert row["sha256"] == new_sha and row["status"] == "new"
    assert (row["width"], row["height"]) == (260, 200)
    # the old content's analysis row is kept (shared-content safety)
    assert tagsdb.analysis_for_sha(conn, sha_a) is not None
    # b.jpg untouched by the content change
    assert tagsdb.file_row(conn, "DCIM\\Camera\\b.jpg")["status"] == "new"
    assert other.stat().st_size > 0


def test_size_change_without_mtime_change_still_rehashes(tmp_path, conn):
    root = tmp_path / "mirror"
    path = write_jpeg(root / "DCIM" / "Camera" / "a.jpg", 200, 150, seed=21)
    index_dest(conn, root)
    st = path.stat()
    # replace content with different bytes but restore the original mtime -> size differs -> rehash
    write_jpeg(path, 220, 160, seed=22)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert path.stat().st_size != st.st_size
    hasher, calls = make_hasher()
    stats = index_dest(conn, root, hasher=hasher)
    assert len(calls) == 1
    assert stats.rehashed == 1 and stats.new_sha == 1 and stats.unchanged == 0


# ---------------------------------------------------------------------------
# gone / resurrect
# ---------------------------------------------------------------------------
def test_removed_file_marked_gone_row_kept_and_resurrected(tmp_path, conn):
    root = tmp_path / "mirror"
    keep = write_jpeg(root / "DCIM" / "Camera" / "keep.jpg", seed=31)
    gone_new = write_jpeg(root / "DCIM" / "Camera" / "gone_new.jpg", seed=32)
    gone_analyzed = write_jpeg(root / "DCIM" / "Camera" / "gone_analyzed.jpg", seed=33)
    stats = index_dest(conn, root)
    assert stats.hashed == 3
    sha_new = tagsdb.file_row(conn, "DCIM\\Camera\\gone_new.jpg")["sha256"]
    sha_an = tagsdb.file_row(conn, "DCIM\\Camera\\gone_analyzed.jpg")["sha256"]
    tagsdb.save_analysis(conn, sha_an, Analysis(category="travel", tags=("beach",)),
                         model="qwen3vl-4b", prompt_version=1, input_px=640, elapsed_ms=900)
    assert tagsdb.file_row(conn, "DCIM\\Camera\\gone_analyzed.jpg")["status"] == "analyzed"

    new_bytes = gone_new.read_bytes()
    an_bytes = gone_analyzed.read_bytes()
    st_new = gone_new.stat()
    st_an = gone_analyzed.stat()
    gone_new.unlink()
    gone_analyzed.unlink()

    stats = index_dest(conn, root)
    assert stats.gone == 2 and stats.images == 1 and stats.unchanged == 1
    assert tagsdb.file_row(conn, "DCIM\\Camera\\keep.jpg")["status"] == "new"
    row = tagsdb.file_row(conn, "DCIM\\Camera\\gone_new.jpg")
    assert row is not None and row["status"] == "gone"
    assert row["sha256"] == sha_new                     # row kept with its content hash
    assert tagsdb.file_row(conn, "DCIM\\Camera\\gone_analyzed.jpg")["status"] == "gone"
    # gone rows are hidden from counts/queries
    assert tagsdb.counts(conn)["files_total"] == 1
    assert [r["rel"] for r in tagsdb.query_images(conn)] == ["DCIM\\Camera\\keep.jpg"]
    assert tagsdb.effective(conn, "DCIM\\Camera\\gone_new.jpg")["status"] == "gone"
    # nothing else to mark -> 0
    stats = index_dest(conn, root)
    assert stats.gone == 0

    # restore both files byte-identical with their original mtime -> fast path resurrects them
    gone_new.write_bytes(new_bytes)
    os.utime(gone_new, ns=(st_new.st_atime_ns, st_new.st_mtime_ns))
    gone_analyzed.write_bytes(an_bytes)
    os.utime(gone_analyzed, ns=(st_an.st_atime_ns, st_an.st_mtime_ns))
    hasher, calls = make_hasher()
    stats = index_dest(conn, root, hasher=hasher)
    assert calls == []                                  # size+mtime+sha fast path, no re-hash
    assert stats.gone == 0 and stats.unchanged == 3
    assert tagsdb.file_row(conn, "DCIM\\Camera\\gone_new.jpg")["status"] == "new"
    row = tagsdb.file_row(conn, "DCIM\\Camera\\gone_analyzed.jpg")
    assert row["status"] == "analyzed" and row["sha256"] == sha_an


def test_missing_dest_dir_returns_zero_stats_and_marks_nothing(tmp_path, conn):
    root = tmp_path / "mirror"
    write_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=41)
    index_dest(conn, root)
    stats = index_dest(conn, tmp_path / "does-not-exist")
    assert stats.to_dict() | {"elapsed_s": 0.0} == (
        IndexStats(skipped_empty_scan=True).to_dict() | {"elapsed_s": 0.0})
    assert stats.images == 0 and stats.gone == 0 and stats.skipped_empty_scan is True
    assert tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["status"] == "new"
    assert tagsdb.counts(conn)["files_total"] == 1


# ---------------------------------------------------------------------------
# Progress, cancel, stats
# ---------------------------------------------------------------------------
def test_progress_counted_in_files_and_monotonic(tmp_path, conn):
    root = tmp_path / "mirror"
    write_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=51)
    write_jpeg(root / "DCIM" / "Camera" / "b.jpg", seed=52)
    write_png(root / "DCIM" / "Camera" / "c.png", seed=53)
    small = root / "DCIM" / "Camera" / "small.jpg"
    Image.new("RGB", (8, 8)).save(small, "JPEG")
    (root / "DCIM" / "Camera" / "bad.jpg").write_bytes(b"junk" * 10000)
    (root / "DCIM" / "Camera" / "note.txt").write_text("ignored")

    calls: list[tuple[int, int]] = []
    stats = index_dest(conn, root, progress=lambda done, total: calls.append((done, total)))
    assert calls == [(1, 5), (2, 5), (3, 5), (4, 5), (5, 5)]
    assert stats.images == 5 and processed(stats) == 5
    assert stats.hashed == 3 and stats.skipped_small == 1 and stats.skipped_invalid == 1


def test_cancel_event_stops_early_without_marking_gone(tmp_path, conn):
    root = tmp_path / "mirror"
    for i in range(6):
        write_jpeg(root / "DCIM" / "Camera" / f"img{i}.jpg", seed=60 + i)
    # first full index so rows exist for every file
    first = index_dest(conn, root)
    assert first.hashed == 6
    conn.execute("DELETE FROM media_file")   # start clean again so only processed rows are written
    conn.commit()

    cancel = threading.Event()
    calls: list[tuple[int, int]] = []

    def progress(done, total):
        calls.append((done, total))
        if done >= 2:
            cancel.set()

    stats = index_dest(conn, root, progress=progress, cancel=cancel)
    assert stats.images == 6
    assert len(calls) == 2 and calls[-1] == (2, 6)
    assert processed(stats) == 2 and stats.hashed == 2
    assert stats.gone == 0                      # cancelled walk never marks unseen files gone
    assert conn.execute("SELECT COUNT(*) FROM media_file").fetchone()[0] == 2


def test_cancel_callable_convention(tmp_path, conn):
    root = tmp_path / "mirror"
    for i in range(6):
        write_jpeg(root / "DCIM" / "Camera" / f"img{i}.jpg", seed=80 + i)
    state = {"n": 0}

    def cancel():
        state["n"] += 1
        return state["n"] > 3

    calls: list[tuple[int, int]] = []
    stats = index_dest(conn, root, progress=lambda done, total: calls.append((done, total)), cancel=cancel)
    assert stats.images == 6
    assert processed(stats) == 3
    assert calls[-1] == (3, 6) and len(calls) == 3
    assert conn.execute("SELECT COUNT(*) FROM media_file").fetchone()[0] == 3
    assert stats.gone == 0


def test_stats_exact_on_small_fixture_tree(tmp_path, conn):
    root = tmp_path / "mirror"
    write_jpeg(root / "DCIM" / "Camera" / "big.jpg", 200, 150, seed=101)
    dup_a = write_jpeg(root / "DCIM" / "Camera" / "dup1.jpg", 220, 160, seed=102)
    dup_b = root / "Pictures" / "dup2.jpg"
    dup_b.parent.mkdir(parents=True)
    shutil.copyfile(dup_a, dup_b)
    os.utime(dup_b, (dup_a.stat().st_atime + 20, dup_a.stat().st_mtime + 20))
    small = root / "DCIM" / "Camera" / "small.jpg"
    Image.new("RGB", (8, 8)).save(small, "JPEG")
    write_jpeg(root / "Pictures" / ".thumbnails" / "thumb.jpg", seed=103)
    write_png(root / "DCIM" / "Camera" / "tiny.png", 40, 400, seed=104)
    (root / "DCIM" / "Camera" / "bad.jpg").write_bytes(b"not an image" * 4000)
    (root / "DCIM" / "Camera" / "note.txt").write_text("ignored")
    (root / "DCIM" / "Camera" / "clip.mp4").write_bytes(b"ignored")

    stats = index_dest(conn, root)
    hashed = [root / "DCIM" / "Camera" / "big.jpg", dup_a, dup_b]
    expected_bytes = sum(p.stat().st_size for p in hashed)
    assert stats.to_dict() == {
        "images": 7,
        "skipped_small": 1,
        "skipped_thumb_dir": 1,
        "skipped_trash_dir": 0,
        "skipped_tiny_dims": 1,
        "skipped_invalid": 1,
        "hashed": 3,
        "unchanged": 0,
        "rehashed": 0,
        "new_sha": 3,
        "gone": 0,
        "unique_content_total": 2,
        "bytes_read": expected_bytes,
        "errors": 0,
        "skipped_empty_scan": False,
        "elapsed_s": stats.elapsed_s,
    }
    assert stats.elapsed_s >= 0.0

    # second run: everything unchanged, no bytes read, same skip accounting
    again = index_dest(conn, root)
    assert again.to_dict() == {
        "images": 7,
        "skipped_small": 1,
        "skipped_thumb_dir": 1,
        "skipped_trash_dir": 0,
        "skipped_tiny_dims": 1,
        "skipped_invalid": 1,
        "hashed": 0,
        "unchanged": 3,
        "rehashed": 0,
        "new_sha": 0,
        "gone": 0,
        "unique_content_total": 2,
        "bytes_read": 0,
        "errors": 0,
        "skipped_empty_scan": False,
        "elapsed_s": again.elapsed_s,
    }


def test_heic_roundtrip(tmp_path, conn):
    root = tmp_path / "mirror"
    path = write_heic(root / "DCIM" / "Camera" / "photo.heic", 300, 225, seed=111)
    assert path.stat().st_size >= 16 * 1024
    assert image_dims(path) == (300, 225)
    stats = index_dest(conn, root)
    assert stats.images == 1 and stats.hashed == 1 and stats.skipped_invalid == 0
    row = tagsdb.file_row(conn, "DCIM\\Camera\\photo.heic")
    assert row["status"] == "new" and row["ext"] == "heic"
    assert (row["width"], row["height"]) == (300, 225)
    assert row["sha256"] == sha256_file(path)


# ---------------------------------------------------------------------------
# Review round 1: empty scan (L8), .Trash (L15), transient errors (L9), stuck-row repair (H1)
# ---------------------------------------------------------------------------
def test_empty_dest_dir_does_not_mark_rows_gone(tmp_path, conn):
    root = tmp_path / "mirror"
    write_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=201)
    write_jpeg(root / "DCIM" / "Camera" / "b.jpg", seed=202)
    first = index_dest(conn, root)
    assert first.hashed == 2 and first.gone == 0 and first.skipped_empty_scan is False

    empty = tmp_path / "empty_mount"
    empty.mkdir()
    hasher, calls = make_hasher()
    stats = index_dest(conn, empty, hasher=hasher)
    assert stats.images == 0 and stats.hashed == 0 and stats.gone == 0
    assert stats.skipped_empty_scan is True
    assert calls == []
    assert tagsdb.counts(conn)["files_total"] == 2
    assert {r["status"] for r in conn.execute("SELECT status FROM media_file")} == {"new"}

    # a mispointed directory containing only non-image files behaves the same
    only_txt = tmp_path / "mispointed"
    only_txt.mkdir()
    (only_txt / "notes.txt").write_text("not an image")
    stats2 = index_dest(conn, only_txt)
    assert stats2.images == 0 and stats2.gone == 0 and stats2.skipped_empty_scan is True
    assert conn.execute("SELECT COUNT(*) FROM media_file WHERE status='gone'").fetchone()[0] == 0

    # the real mirror coming back still indexes normally and never flaps rows to gone
    again = index_dest(conn, root)
    assert again.unchanged == 2 and again.gone == 0 and again.skipped_empty_scan is False
    assert tagsdb.counts(conn)["files_total"] == 2


def test_trash_dirs_are_skipped_and_toggle(tmp_path, conn):
    root = tmp_path / "mirror"
    write_jpeg(root / "Android" / ".Trash" / "com.sec.android.gallery3d" / "deleted.jpg", seed=211)
    write_jpeg(root / "Downloads" / ".TRASH" / "other" / "deleted2.jpg", seed=212)  # case-insensitive segment
    write_jpeg(root / "Android" / "media" / "WhatsApp" / "kept.jpg", seed=213)
    write_jpeg(root / "Android" / "media" / "my.trash.jpg", seed=214)             # file name, not a segment
    hasher, hash_calls = make_hasher()
    dims, dims_calls = make_dims()
    stats = index_dest(conn, root, hasher=hasher, dims_fn=dims)
    assert stats.images == 4 and stats.skipped_trash_dir == 2
    assert stats.hashed == 2 and stats.skipped_small == 0 and stats.errors == 0
    # trash files never reached Pillow or the hasher
    assert len(dims_calls) == 2 and len(hash_calls) == 2
    assert not any("deleted" in path for path in hash_calls)
    assert not any("deleted" in path for path in dims_calls)
    for rel in ("Android\\.Trash\\com.sec.android.gallery3d\\deleted.jpg",
                "Downloads\\.TRASH\\other\\deleted2.jpg"):
        row = tagsdb.file_row(conn, rel)
        assert row["status"] == "skipped" and row["reason"] == "trash_dir"
        assert row["sha256"] is None and row["width"] is None and row["height"] is None
    assert tagsdb.file_row(conn, "Android\\media\\WhatsApp\\kept.jpg")["status"] == "new"
    assert tagsdb.file_row(conn, "Android\\media\\my.trash.jpg")["status"] == "new"

    conn2 = tagsdb.connect(tmp_path / "tags2.db")
    try:
        stats2 = index_dest(conn2, root, skip_trash_dirs=False)
        assert stats2.skipped_trash_dir == 0 and stats2.hashed == 4
        row = tagsdb.file_row(conn2, "Android\\.Trash\\com.sec.android.gallery3d\\deleted.jpg")
        assert row["status"] == "new" and row["sha256"]
    finally:
        conn2.close()


def test_transient_read_errors_leave_existing_rows_untouched_and_count_errors(tmp_path, conn):
    root = tmp_path / "mirror"
    a = write_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=221)
    b = write_jpeg(root / "DCIM" / "Camera" / "b.jpg", seed=222)
    index_dest(conn, root)
    sha_a = tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["sha256"]
    tagsdb.save_analysis(conn, sha_a, Analysis(category="food", tags=("burger",)),
                         model="qwen3vl-4b", prompt_version=1, input_px=640, elapsed_ms=900)
    before_a = dict(tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg"))
    assert before_a["status"] == "analyzed"
    st_a, st_b = a.stat(), b.stat()
    os.utime(a, ns=(st_a.st_atime_ns, st_a.st_mtime_ns + 5_000_000_000))
    os.utime(b, ns=(st_b.st_atime_ns, st_b.st_mtime_ns + 5_000_000_000))

    # 1) PermissionError (Windows sharing violation) from dims on a.jpg
    def dims_perm(path):
        if Path(path).name == "a.jpg":
            raise PermissionError(13, "being used by another process")
        return image_dims(path)

    stats = index_dest(conn, root, dims_fn=dims_perm)
    assert stats.errors == 1 and stats.skipped_invalid == 0 and stats.hashed == 1
    assert dict(tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")) == before_a  # untouched, incl. updated_at
    assert tagsdb.file_row(conn, "DCIM\\Camera\\b.jpg")["status"] == "new"
    eff = tagsdb.effective(conn, "DCIM\\Camera\\a.jpg")
    assert eff["category"] == "food" and eff["tags"] == ["burger"] and eff["status"] == "analyzed"
    assert tagsdb.counts(conn)["tagged"] == 1
    assert tagsdb.counts(conn)["images"] == 2

    # 2) a plain OSError from the hasher is a read error too -> transient, rows untouched
    def hasher_oserror(path):
        raise OSError("disk read error")

    stats = index_dest(conn, root, hasher=hasher_oserror)
    assert stats.errors == 1 and stats.skipped_invalid == 0 and stats.hashed == 0
    assert stats.unchanged == 1                                   # b.jpg fast path
    assert dict(tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")) == before_a

    # 3) a new file that hits a transient error leaves no row and counts in errors
    write_jpeg(root / "DCIM" / "Camera" / "c.jpg", seed=223)

    def dims_perm_c(path):
        if Path(path).name == "c.jpg":
            raise PermissionError(13, "sharing violation")
        return image_dims(path)

    stats = index_dest(conn, root, dims_fn=dims_perm_c)
    assert stats.errors == 1 and stats.skipped_invalid == 0 and stats.hashed == 1  # a.jpg rehashed, c skipped
    assert tagsdb.file_row(conn, "DCIM\\Camera\\c.jpg") is None
    row_a = tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")
    assert row_a["status"] == "analyzed" and row_a["sha256"] == sha_a
    assert tagsdb.effective(conn, "DCIM\\Camera\\a.jpg")["tags"] == ["burger"]

    # 4) next clean index: the errored file is picked up, nothing was downgraded
    stats = index_dest(conn, root)
    assert stats.errors == 0 and stats.skipped_invalid == 0
    assert stats.unchanged == 2 and stats.hashed == 1
    assert tagsdb.file_row(conn, "DCIM\\Camera\\c.jpg")["status"] == "new"
    assert tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["status"] == "analyzed"
    assert tagsdb.file_row(conn, "DCIM\\Camera\\b.jpg")["status"] == "new"
    assert tagsdb.counts(conn)["tagged"] == 1
    assert sha_a == tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["sha256"]


def test_undecodable_dims_failures_still_skip_invalid_not_errors(tmp_path, conn):
    root = tmp_path / "mirror"
    write_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=231)
    write_jpeg(root / "DCIM" / "Camera" / "b.jpg", seed=232)

    def dims_bad(path):
        if Path(path).name == "a.jpg":
            raise ValueError("decoder says bad content")
        raise OSError("image file is truncated")      # PIL's bare OSError (no errno) = bad content

    stats = index_dest(conn, root, dims_fn=dims_bad)
    assert stats.skipped_invalid == 2 and stats.errors == 0 and stats.hashed == 0
    for rel in ("DCIM\\Camera\\a.jpg", "DCIM\\Camera\\b.jpg"):
        row = tagsdb.file_row(conn, rel)
        assert row["status"] == "skipped" and row["reason"] == "invalid_image"
        assert row["sha256"] is None


def test_reindex_repairs_analyzed_row_without_usable_analysis(tmp_path, conn):
    root = tmp_path / "mirror"
    path = write_jpeg(root / "DCIM" / "Camera" / "a.jpg", 200, 150, seed=241)
    index_dest(conn, root)
    sha = tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["sha256"]
    tagsdb.save_analysis(conn, sha, Analysis(category="documents", tags=("id",)),
                         model="qwen3vl-4b", prompt_version=1, input_px=640, elapsed_ms=900)
    assert tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["status"] == "analyzed"

    # simulate the stuck legacy state: media_file 'analyzed' but content_analysis failed + blank
    conn.execute("UPDATE content_analysis SET status='failed', category=NULL, tags_json='[]', "
                 "caption='', error='timeout' WHERE sha256=?", (sha,))
    conn.commit()
    assert tagsdb.effective(conn, "DCIM\\Camera\\a.jpg")["category"] is None

    hasher, calls = make_hasher()
    stats = index_dest(conn, root, hasher=hasher)
    assert calls == [] and stats.unchanged == 1 and stats.gone == 0
    row = tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")
    assert row["status"] == "new"                                   # repaired on the unchanged path
    assert row["sha256"] == sha and (row["width"], row["height"]) == (200, 150)

    # a usable stale-with-category analysis keeps the row analyzed
    tagsdb.set_file_status(conn, "DCIM\\Camera\\a.jpg", "analyzed", sha256=sha)
    tagsdb.save_analysis(conn, sha, Analysis(category="documents", tags=("id",)),
                         model="qwen3vl-4b", prompt_version=1)
    tagsdb.save_analysis(conn, sha, None, model="qwen3vl-4b", prompt_version=1, status="stale")
    assert tagsdb.analysis_for_sha(conn, sha)["status"] == "stale"
    stats = index_dest(conn, root)
    assert stats.unchanged == 1
    assert tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["status"] == "analyzed"
    assert tagsdb.effective(conn, "DCIM\\Camera\\a.jpg")["category"] == "documents"

    # the hashed path repairs too: blank failed analysis + analyzed file (mtime changed) -> 'new'
    conn.execute("UPDATE content_analysis SET status='failed', category=NULL, tags_json='[]', "
                 "caption='' WHERE sha256=?", (sha,))
    conn.commit()
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    stats = index_dest(conn, root)
    assert stats.rehashed == 1 and stats.unchanged == 0 and stats.new_sha == 0
    assert tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["status"] == "new"

    # ...and re-analyzing that sha turns the file back to analyzed
    tagsdb.save_analysis(conn, sha, Analysis(category="documents", tags=("id",)),
                         model="qwen3vl-4b", prompt_version=1)
    assert tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["status"] == "analyzed"
    assert tagsdb.counts(conn)["by_category"] == {"documents": 1}

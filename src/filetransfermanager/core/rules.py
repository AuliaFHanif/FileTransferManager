"""Pure parity rules for Sync-PhoneMedia.ps1 and filter.py."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping

from .models import Class, Entry


ALLOW_LIST = (
    r"android\data\cn.wps.moffice_eng\.cache\kingsoftoffice\file\download",
    r"android\data\org.telegram.messenger\files",
    r"android\data\com.discord\files",
    r"android\data\com.twitter.android\files",
    r"android\data\xyz.blueskyweb.app\files",
    r"android\data\com.gojek.app\files",
    r"android\data\com.tencent.mm\micromsg",
    r"android\.trash",
)

DOCS = frozenset("pdf doc docx xls xlsx ppt pptx txt rtf odt ods odp csv tsv md epub mobi pages numbers key xps oxps one msg eml pps ppsx crypt14 crypt13".split())
PHOTOS = frozenset("jpg jpeg jfif png gif bmp tif tiff webp heic heif avif svg cr2 cr3 nef arw dng orf rw2 srw raf pef psd".split())
VIDEOS = frozenset("mp4 mov m4v mkv avi wmv flv webm 3gp 3g2 mpg mpeg ts m2ts vob ogv mts asf rm rmvb m2v divx".split())
AUDIO = frozenset("mp3 m4a wav ogg flac aac wma opus amr".split())
ARCHIVES = frozenset("zip rar 7z tar gz tgz bz2 xz z01".split())
EXT_GROUPS = {"docs": DOCS, "photos": PHOTOS, "videos": VIDEOS, "audio": AUDIO, "archives": ARCHIVES}
KEEP_EXTS = DOCS | PHOTOS | VIDEOS | AUDIO | ARCHIVES

N_VARIANT_RE = re.compile(r"^(.*?) ?\((\d+)\)(\.[^.]+)?$")


def _norm_rel(rel: str) -> str:
    norm = unicodedata.normalize("NFC", rel).replace("/", "\\").strip("\\").lower()
    # Windows path semantics: trailing dots/spaces on a path segment are ignored by the
    # filesystem (the CLI's Test-Path found `DOC-...-WA0004.` as an existing `DOC-...-WA0004`).
    # Normalize each segment the same way so dest-index lookups agree with Windows.
    parts = norm.split("\\")
    cleaned = []
    for part in parts:
        trimmed = part.rstrip(" .")
        cleaned.append(trimmed if trimmed else part)
    return "\\".join(cleaned)


def _norm_name(name: str) -> str:
    return unicodedata.normalize("NFC", name).lower()


def _has_hidden_segment(rel: str) -> bool:
    low = _norm_rel(rel)
    return any(part.startswith(".") for part in low.split("\\") if part)


def folder_allowed(rel: str) -> bool:
    """Test-SkipPath allowed-subtree and ancestor-walking parity."""
    low = _norm_rel(rel)
    for allowed in ALLOW_LIST:
        a = allowed.lower()
        if low == a or low.startswith(a + "\\") or a.startswith(low + "\\"):
            return True
    return False


def classify(rel: str, name: str, size: int, is_dir: bool, hidden: bool | None = None) -> Class:
    """Port of Test-SkipPath plus file rules from Sync-PhoneMedia.ps1 Walk-Phone."""
    low_rel = _norm_rel(rel)
    file_name = _norm_name(name or (rel.rsplit("\\", 1)[-1] if "\\" in rel else rel.rsplit("/", 1)[-1]))

    if is_dir:
        if folder_allowed(low_rel):
            return Class.KEEP
        if low_rel == "android\\data" or low_rel.startswith("android\\data\\"):
            return Class.SKIP_DIR
        if low_rel == "android\\obb" or low_rel.startswith("android\\obb\\"):
            return Class.SKIP_DIR
        if low_rel == "lost.dir" or low_rel.startswith("lost.dir\\"):
            return Class.SKIP_DIR
        if _has_hidden_segment(low_rel):
            return Class.SKIP_HIDDEN if hidden is True else Class.SKIP_DIR
        return Class.KEEP

    # Hidden files are checked after folder/allow-list traversal decisions.
    folder_rel = low_rel.rsplit("\\", 1)[0] if "\\" in low_rel else ""
    if not folder_allowed(folder_rel) and _has_hidden_segment(folder_rel):
        return Class.SKIP_DIR
    if low_rel == "android\\data" or low_rel.startswith("android\\data\\"):
        if not folder_allowed(low_rel):
            return Class.SKIP_DIR
    if low_rel == "android\\obb" or low_rel.startswith("android\\obb\\"):
        if not folder_allowed(low_rel):
            return Class.SKIP_DIR
    if low_rel == "lost.dir" or low_rel.startswith("lost.dir\\"):
        if not folder_allowed(low_rel):
            return Class.SKIP_DIR
    if hidden is True or file_name.startswith("."):
        return Class.SKIP_HIDDEN

    if size < 0:
        return Class.SIZE_UNKNOWN
    if size == 0:
        return Class.ZERO

    ext = file_name.rsplit(".", 1)[-1].lower() if "." in file_name and not file_name.startswith(".") else ""
    if ext and ext not in KEEP_EXTS:
        return Class.SKIP_EXT
    return Class.KEEP


def classify_kind(ext: str) -> str:
    """Return docs/photos/videos/audio/archives/other, mirroring filter.py"""
    low = ext.lower().lstrip(".")
    if low in DOCS:
        return "docs"
    if low in PHOTOS:
        return "photos"
    if low in VIDEOS:
        return "videos"
    if low in AUDIO:
        return "audio"
    if low in ARCHIVES:
        return "archives"
    return "other"


def name_size_key(name: str, size: int) -> str:
    return _norm_name(name) + "|" + str(int(size))


def is_n_variant(name: str, sibling_names_sizes: Iterable[tuple[str, int]] | Mapping[str, int], size: int | None = None) -> bool:
    normalized_name = unicodedata.normalize("NFC", name)
    match = N_VARIANT_RE.match(normalized_name)
    if not match:
        return False
    sibling_name = _norm_name(match.group(1) + (match.group(3) or ""))
    if isinstance(sibling_names_sizes, Mapping):
        sibling_items = sibling_names_sizes.items()
    else:
        sibling_items = sibling_names_sizes
    siblings = {_norm_name(str(n)): int(s) for n, s in sibling_items}
    if size is None:
        return sibling_name in siblings
    return siblings.get(sibling_name) == int(size)


def is_staging_rel(rel: str) -> bool:
    """True when any NFC/backslash-normalized path segment is .filetransfermanager-tmp."""
    normalized = unicodedata.normalize("NFC", str(rel)).replace("/", "\\").strip("\\")
    return any(segment.casefold() == ".filetransfermanager-tmp" for segment in normalized.split("\\") if segment)


def build_dest_index(iterable: Iterable[tuple[str, int]]) -> dict[str, object]:
    """Build destination index, excluding staging paths by plan convention."""
    index: dict[str, object] = {}
    for rel, size in iterable:
        if is_staging_rel(rel):
            continue
        index[_norm_rel(rel)] = int(size)
        base_name = unicodedata.normalize("NFC", str(rel).replace("/", "\\").rsplit("\\", 1)[-1])
        index[name_size_key(base_name, int(size))] = True
    return index


def decide(source_item: Entry, dest_index: Mapping[str, object]) -> tuple[str, str]:
    """Phone backup-side duplicate decision from Sync-PhoneMedia.ps1 (Test-SkipPath, dest index)."""
    rel = _norm_rel(source_item.rel or source_item.name)
    exact = dest_index.get(rel)
    if exact is not None and int(exact) == int(source_item.size):
        return "skip_present", "present"
    key = name_size_key(source_item.name, source_item.size)
    if key in dest_index:
        return "skip_duplicate", "duplicate"
    return "copy", "copy"

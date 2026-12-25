"""Qt-free destination duplicate scan + removal (plan §4 dedupe rules R1/R2, E21, a34_dups.py).

Scope: the destination folder tree (``Config.dest_dir_for(device)``). Files are grouped by exact
byte size first; only files whose size collides with another file's size are SHA-256 hashed.
Within each set of identical (size, hash) files:
  * R1 - a ``(n)`` variant of a non-``(n)`` sibling in the SAME folder (same size) is removable;
  * R2 - an identical basename (case-insensitive, same size) anywhere in the tree is removable;
  * identical content with different names/folders is REPORTED as a review group only.
Keeper scoring (lower wins): non-``(n)`` first, then not under ``\\.cache\\``/``\\.trash\\``/
``\\data\\``, then not under ``\\sent\\``, then shorter path, then lexicographic.
Only R1/R2 non-keepers whose group is hash-equal to the keeper are proposed for deletion, and
removal ALWAYS goes to the Windows Recycle Bin (SHFileOperation FO_DELETE + FOF_ALLOWUNDO); a
failed recycle is recorded (E21: continue with the rest) - there is no permanent-delete fallback.
"""
from __future__ import annotations

import hashlib
import json
import os
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

from filetransfermanager.core.rules import N_VARIANT_RE, is_staging_rel

STAGING_DIR = ".filetransfermanager-tmp"
_JUNK_DIRS = frozenset({".cache", ".trash", "data"})


def _norm_rel(rel: str) -> str:
    return unicodedata.normalize("NFC", str(rel).replace("/", "\\")).strip("\\")


def _name(rel: str) -> str:
    return _norm_rel(rel).rsplit("\\", 1)[-1]


def _folder(rel: str) -> str:
    norm = _norm_rel(rel)
    return norm.rsplit("\\", 1)[0] if "\\" in norm else ""


def keeper_key(rel: str) -> tuple:
    """Sort key choosing the file to keep: lower is better."""
    norm = _norm_rel(rel)
    name = _name(norm)
    dirs = [part.lower() for part in _folder(norm).split("\\") if part]
    is_variant = 1 if N_VARIANT_RE.match(unicodedata.normalize("NFC", name)) else 0
    under_junk = 1 if any(part in _JUNK_DIRS for part in dirs) else 0
    under_sent = 1 if any(part == "sent" for part in dirs) else 0
    return (is_variant, under_junk, under_sent, len(norm), norm.lower(), norm)


@dataclass
class DedupeGroup:
    rule: str                      # "R1", "R2", "R1/R2" or "review"
    size: int
    sha256: str
    keeper: str                    # rel chosen by keeper_key
    files: list[str] = field(default_factory=list)   # every rel in the identical group
    remove: list[str] = field(default_factory=list)  # rels proposed for Recycle Bin deletion
    removals: list[dict] = field(default_factory=list)  # [{path, keeper, rule, size, sha256}]

    def to_dict(self) -> dict:
        return {
            "rule": self.rule,
            "size": int(self.size),
            "sha256": self.sha256,
            "keeper": self.keeper,
            "files": list(self.files),
            "remove": list(self.remove),
            "removals": [dict(entry) for entry in self.removals],
        }


@dataclass
class DedupePlan:
    root: str
    files_scanned: int = 0
    candidate_files: int = 0
    hashed_files: int = 0
    groups: list[DedupeGroup] = field(default_factory=list)        # deletable R1/R2 groups
    review_groups: list[DedupeGroup] = field(default_factory=list)  # report-only groups

    def removable_entries(self) -> list[dict]:
        entries: list[dict] = []
        for group in self.groups:
            entries.extend(dict(entry) for entry in group.removals)
        return entries

    @property
    def remove_count(self) -> int:
        return sum(len(group.removals) for group in self.groups)

    @property
    def remove_bytes(self) -> int:
        return sum(int(entry["size"]) for entry in self.removable_entries())

    @property
    def review_count(self) -> int:
        return len(self.review_groups)


@dataclass
class DedupeResult:
    removed: list[dict] = field(default_factory=list)
    failures: list[dict] = field(default_factory=list)
    removed_bytes: int = 0
    json_path: str | None = None
    summary: str = ""


def sha256_file(path: str | os.PathLike[str]) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _default_recycle(path: str) -> None:
    """Send one file to the Windows Recycle Bin via SHFileOperationW (undo allowed, no UI)."""
    import ctypes
    from ctypes import wintypes

    class _SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_ushort),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    abs_path = os.path.abspath(str(path))
    buf = ctypes.create_unicode_buffer(abs_path + "\0")  # double NUL terminated list
    op = _SHFILEOPSTRUCTW()
    op.wFunc = 3  # FO_DELETE
    op.pFrom = ctypes.cast(buf, wintypes.LPCWSTR)
    op.fFlags = 0x0040 | 0x0010 | 0x0004 | 0x0400  # ALLOWUNDO|NOCONFIRMATION|SILENT|NOERRORUI
    result = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if result != 0 or op.fAnyOperationsAborted or os.path.exists(abs_path):
        raise OSError(f"SHFileOperationW failed (0x{result & 0xFFFFFFFF:08x}): {abs_path}")


recycle_path = _default_recycle


def _walk_files(root: Path):
    """Yield (rel, size) for every regular file under root, skipping staging dirs."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d.casefold() != STAGING_DIR]
        for name in filenames:
            full = Path(dirpath) / name
            try:
                rel = os.path.relpath(full, root).replace("/", "\\")
            except ValueError:
                continue
            if is_staging_rel(rel):
                continue
            try:
                if not full.is_file():
                    continue
                size = full.stat().st_size
            except OSError:
                continue
            yield unicodedata.normalize("NFC", rel), int(size)


def scan_destination(root: str | os.PathLike[str], *,
                     hash_file: Callable[[str], str] | None = None,
                     on_progress: Callable[[int, int], None] | None = None,
                     cancel=None) -> DedupePlan:
    """Group the destination tree by size, hash same-size candidates, apply R1/R2 rules.

    Read-only: hashes files, deletes nothing, writes nothing."""
    root_path = Path(root)
    plan = DedupePlan(root=str(root_path))
    if not root_path.is_dir():
        return plan
    hasher = hash_file or sha256_file

    def cancelled() -> bool:
        if cancel is None:
            return False
        if hasattr(cancel, "is_set"):
            return bool(cancel.is_set())
        return bool(cancel)

    by_size: dict[int, list[str]] = {}
    for rel, size in _walk_files(root_path):
        plan.files_scanned += 1
        by_size.setdefault(size, []).append(rel)

    candidates: list[tuple[str, int]] = []
    for size, rels in by_size.items():
        if len(rels) >= 2:
            for rel in rels:
                candidates.append((rel, size))
    plan.candidate_files = len(candidates)

    by_key: dict[tuple[int, str], list[str]] = {}
    total = len(candidates)
    for index, (rel, size) in enumerate(candidates, start=1):
        if cancelled():
            break
        full = root_path.joinpath(*rel.split("\\"))
        try:
            digest = hasher(str(full))
        except OSError:
            digest = None
        plan.hashed_files += 1
        if on_progress is not None:
            try:
                on_progress(index, total)
            except Exception:  # noqa: BLE001
                pass
        if digest is None:
            continue
        by_key.setdefault((size, digest), []).append(rel)

    if cancelled():
        return plan

    for (size, digest), rels in by_key.items():
        if len(rels) < 2:
            continue
        _classify_group(plan, size, digest, rels)
    return plan


def _classify_group(plan: DedupePlan, size: int, digest: str, rels: list[str]) -> None:
    ordered = sorted(rels, key=keeper_key)
    keeper = ordered[0]
    # Index for sibling checks: (folder casefold, basename casefold) -> rels in this group
    by_folder_name: dict[tuple[str, str], list[str]] = {}
    for rel in rels:
        key = (_folder(rel).lower(), _name(rel).lower())
        by_folder_name.setdefault(key, []).append(rel)

    removals: list[dict] = []
    for rel in ordered[1:]:
        name = unicodedata.normalize("NFC", _name(rel))
        rule = None
        match = N_VARIANT_RE.match(name)
        if match:
            sibling_name = (match.group(1) + (match.group(3) or "")).lower()
            siblings = [s for s in by_folder_name.get((_folder(rel).lower(), sibling_name), [])
                        if s != rel]
            if siblings:
                rule = "R1"
        if rule is None:
            same_name = [s for s in rels if s != rel and _name(s).lower() == _name(rel).lower()]
            if same_name:
                rule = "R2"
        if rule is not None:
            removals.append({"path": rel, "keeper": keeper, "rule": rule, "size": int(size),
                             "sha256": digest})

    if removals:
        rules = {entry["rule"] for entry in removals}
        group_rule = rules.pop() if len(rules) == 1 else "R1/R2"
        plan.groups.append(DedupeGroup(rule=group_rule, size=int(size), sha256=digest,
                                       keeper=keeper, files=ordered,
                                       remove=[e["path"] for e in removals], removals=removals))
    else:
        plan.review_groups.append(DedupeGroup(rule="review", size=int(size), sha256=digest,
                                              keeper=keeper, files=ordered, remove=[],
                                              removals=[]))


def _format_bytes(value: int) -> str:
    amount = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if amount < 1024.0 or unit == "TB":
            return f"{int(amount)} {unit}" if unit == "B" else f"{amount:.1f} {unit}"
        amount /= 1024.0
    return f"{int(amount)} B"


def apply_dedupe(plan: DedupePlan, *, state_dir: str | os.PathLike[str],
                 selected: Iterable[str] | None = None,
                 recycle: Callable[[str], None] | None = None,
                 history: Callable[[str, str, object], object] | None = None,
                 now: datetime | None = None,
                 on_progress: Callable[[int, int], None] | None = None) -> DedupeResult:
    """Delete the selected R1/R2 candidates to the Recycle Bin, write the removed JSON + history.

    `selected` (iterable of rel paths) limits which proposed files are processed (UI checkboxes);
    None means every proposed removal. Failures are collected and the rest continue (E21)."""
    recycler = recycle or recycle_path
    root_path = Path(plan.root)
    entries = plan.removable_entries()
    if selected is not None:
        wanted = {_norm_rel(rel).lower() for rel in selected}
        entries = [entry for entry in entries if _norm_rel(entry["path"]).lower() in wanted]

    result = DedupeResult()
    stamp_dt = now or datetime.now()
    for index, entry in enumerate(entries, start=1):
        rel = entry["path"]
        full = root_path.joinpath(*rel.split("\\"))
        try:
            recycler(str(full))
            if os.path.exists(full):
                raise OSError("file still exists after recycle")
        except Exception as exc:  # noqa: BLE001 - E21: record and continue
            result.failures.append({"path": rel, "error": f"{type(exc).__name__}: {exc}",
                                    "keeper": entry["keeper"], "rule": entry["rule"]})
        else:
            result.removed.append({"removed": rel, "kept": entry["keeper"],
                                   "size": int(entry["size"]), "sha256": entry["sha256"],
                                   "rule": entry["rule"]})
            result.removed_bytes += int(entry["size"])
        if on_progress is not None:
            try:
                on_progress(index, len(entries))
            except Exception:  # noqa: BLE001
                pass

    removed_paths = {_norm_rel(r["removed"]).lower() for r in result.removed}
    failed_paths = {_norm_rel(f["path"]).lower() for f in result.failures}
    touched = removed_paths | failed_paths
    groups = []
    for group in plan.groups:
        if any(_norm_rel(p).lower() in touched for p in group.remove):
            groups.append(group.to_dict())

    summary = f"{len(result.removed)} removed, {len(result.failures)} failed"
    if result.failures:
        summary += " (in use)"
    if result.removed:
        summary += f" \u00b7 {_format_bytes(result.removed_bytes)} freed"
    result.summary = summary

    if entries:
        directory = Path(state_dir)
        directory.mkdir(parents=True, exist_ok=True)
        stamp = stamp_dt.strftime("%Y%m%d_%H%M%S")
        target = directory / f"dedupe_removed_{stamp}.json"
        counter = 1
        while target.exists():
            counter += 1
            target = directory / f"dedupe_removed_{stamp}_{counter}.json"
        payload = {
            "timestamp": stamp_dt.isoformat(),
            "root": str(root_path),
            "groups": groups,
            "removed": result.removed,
            "failures": result.failures,
            "counts": {
                "removed": len(result.removed),
                "failed": len(result.failures),
                "bytes_removed": result.removed_bytes,
                "proposed": len(entries),
            },
        }
        tmp = target.with_name(target.name + f".tmp-{uuid.uuid4().hex[:8]}")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, target)
            result.json_path = str(target)
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
    if history is not None:
        try:
            history("dedupe.run", summary, {
                "root": str(root_path),
                "removed": len(result.removed),
                "failed": len(result.failures),
                "bytes_removed": result.removed_bytes,
                "json_path": result.json_path,
                "failures": result.failures[:50],
            })
        except Exception:  # noqa: BLE001
            pass
    return result

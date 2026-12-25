"""Manifest replay test for the pure planner.

Destination index: present/copied rows provide exact rel→size entries and name|size
keys; duplicate rows provide name|size twin keys only.  Unicode keys and names are
NFC-normalized before comparison.
"""

import csv
from collections import Counter
import unicodedata
from pathlib import Path

import pytest

from filetransfermanager.core.models import Entry
from filetransfermanager.core.planner import plan
from filetransfermanager.core.rules import build_dest_index, classify, name_size_key

FIXTURES = Path(__file__).with_name("fixtures")


def _key(rel: str) -> str:
    return unicodedata.normalize("NFC", rel).lower().replace("/", "\\")


def test_21234_manifest_replay_102_duplicates_and_fixture_discrepancies():
    phone_entries = []
    with (FIXTURES / "phone_full_scan.tsv").open("r", encoding="utf-8-sig", newline="") as handle:
        for cls_name, rel, size_text, ext in csv.reader(handle, delimiter="\t"):
            size = int(size_text)
            name = rel.replace("/", "\\").rsplit("\\", 1)[-1]
            phone_entries.append((rel, size, False))

    manifest = []
    with (FIXTURES / "phone_manifest.csv").open("r", encoding="utf-8-sig", newline="") as handle:
        manifest = list(csv.DictReader(handle))

    status_counts = Counter(row["status"] for row in manifest)
    assert len(manifest) == 21234
    assert status_counts == {"present": 21130, "duplicate": 102, "copied": 2}

    exact_and_twins = [(row["path"], int(row["size"])) for row in manifest
                       if row["status"] in ("present", "copied")]
    dest_index = build_dest_index(exact_and_twins)
    duplicate_names = set()
    for row in manifest:
        if row["status"] == "duplicate":
            name = row["path"].replace("/", "\\").rsplit("\\", 1)[-1]
            key = name_size_key(name, int(row["size"]))
            dest_index[key] = True
            duplicate_names.add(key)

    result = plan(phone_entries, dest_index)

    assert result.counters.wanted == 21234
    assert result.counters.duplicate == 102

    got_status = {}
    for item in result.items:
        if item.action == "skip_present":
            got_status[_key(item.rel)] = "present"
        elif item.action == "skip_duplicate":
            got_status[_key(item.rel)] = "duplicate"
        else:
            got_status[_key(item.rel)] = "copied"

    discrepancies = []
    for row in manifest:
        rel = _key(row["path"])
        expected = "present" if row["status"] in ("present", "copied") else "duplicate"
        actual = got_status.get(rel)
        if actual != expected:
            discrepancies.append((row["path"], row["status"], actual))

    extra_items = [(item.rel, item.action) for item in result.items
                   if _key(item.rel) not in {_key(row["path"]) for row in manifest}]

    assert result.counters.duplicate == 102
    assert result.counters.wanted == 21234
    assert discrepancies == []
    assert extra_items == []


def test_minus_one_size_is_excluded_without_negative_counters():
    result = plan([("Download\\unknown.bin", -1, False)], {})
    assert result.counters.wanted == 0
    assert result.counters.needed_bytes == 0
    assert result.counters.to_copy == 0
    assert result.counters.filtered_out_by_reason["size_unknown"] == 1

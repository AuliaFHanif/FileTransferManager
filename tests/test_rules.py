"""Fixture-backed parity tests for the pure phone rules."""

import csv
import json

from collections import Counter
from pathlib import Path

from filetransfermanager.core.config import Config, load
from filetransfermanager.core.models import Class
from filetransfermanager.core.rules import (
    ALLOW_LIST, EXT_GROUPS, KEEP_EXTS, classify, classify_kind,
    folder_allowed, is_n_variant,
)

FIXTURES = Path(__file__).with_name("fixtures")


def test_reclassify_37936_phone_full_scan_rows_with_zero_mismatches():
    mismatches = []
    cls_counts = Counter()
    negative_sizes = 0

    with (FIXTURES / "phone_full_scan.tsv").open("r", encoding="utf-8-sig", newline="") as handle:
        for cls_name, rel, size_text, ext in csv.reader(handle, delimiter="\t"):
            cls_counts[cls_name] += 1
            name = rel.replace("/", "\\").rsplit("\\", 1)[-1]
            actual = classify(rel, name, int(size_text), False, name.startswith("."))
            if int(size_text) < 0:
                negative_sizes += 1
                expected = Class.SIZE_UNKNOWN
            elif cls_name == "COVER":
                expected = Class.KEEP
            elif cls_name == "SKIPDIR_KEEP":
                if folder_allowed(rel):
                    expected = Class.ZERO if int(size_text) == 0 else Class.KEEP
                else:
                    expected = Class.SKIP_DIR
            elif cls_name == "SKIPDIR_OTHER":
                # Folder coverage: outside allow-list/covered data trees is skipped;
                # inside an allow-list subtree, apply hidden/zero/extension normally.
                if folder_allowed(rel):
                    if name.startswith("."):
                        expected = Class.SKIP_HIDDEN
                    elif int(size_text) == 0:
                        expected = Class.ZERO
                    else:
                        expected = Class.SKIP_EXT if ext and ext.lower() not in KEEP_EXTS else Class.KEEP
                else:
                    expected = Class.SKIP_DIR
            elif cls_name == "OTHER":
                # OTHER contains HTML/data/db/grey/no-extension/crypt rows; hidden
                # names are hidden, crypt14/crypt13 and no-extension are wanted.
                if name.startswith("."):
                    expected = Class.SKIP_HIDDEN
                elif ext in ("crypt14", "crypt13", ""):
                    expected = Class.KEEP
                else:
                    expected = Class.SKIP_EXT
            else:  # COVER_HIDDEN
                expected = Class.SKIP_HIDDEN

            if actual != expected:
                mismatches.append((cls_name, rel, actual.value, expected.value))

    assert cls_counts == {"COVER": 21182, "SKIPDIR_KEEP": 8932,
                          "SKIPDIR_OTHER": 7677, "OTHER": 144,
                          "COVER_HIDDEN": 1}
    assert negative_sizes == 0
    assert not mismatches, mismatches[:20]


def test_allow_list_walked_by_ancestry_and_us_zoom_skipped():
    base = r"android\data\cn.wps.moffice_eng\.cache\kingsoftoffice\file\download"
    assert folder_allowed(r"android\data")
    assert folder_allowed(base)
    assert folder_allowed(base + r"\report.pdf")
    assert folder_allowed(r"android\.trash")
    assert folder_allowed(r"android\.trash\photo.jpg")
    assert not folder_allowed(r"android\data\us.zoom.video")
    assert not folder_allowed(r"android\data\cn.wps.moffice_eng\.cache\kingsoftoffice\file\times")


def test_n_variant_regex_no_space_and_article_false():
    sib = [("AUD-20201010-WA0009.m4a", 418789), ("name.ext", 10)]
    assert is_n_variant("AUD-20201010-WA0009(1).m4a", sib, 418789)
    assert not is_n_variant("Artikel ...(24 Maret) (1)-2.pdf", sib, 10)
    assert is_n_variant("name (1).ext", [("name.ext", 10)], 10)


def test_nfc_normalized_nfd_variant_matches_nfc_sibling():
    variant_nfd = "(ブラビジャヤ)パートナーシッププログラム申込み(1).docx"
    sibling_nfc = "(ブラビジャヤ)パートナーシッププログラム申込み.docx"
    assert is_n_variant(variant_nfd, [(sibling_nfc, 12345)], 12345)


def test_size_minus_one_is_size_unknown():
    assert classify("Download\\unknown.bin", "unknown.bin", -1, False) == Class.SIZE_UNKNOWN


def test_extension_groups_total_is_91_plus_crypt14_and_crypt13():
    curated = {
        "docs": "pdf doc docx xls xlsx ppt pptx txt rtf odt ods odp csv tsv md epub mobi pages numbers key xps oxps one msg eml pps ppsx".split(),
        "photos": "jpg jpeg jfif png gif bmp tif tiff webp heic heif avif svg cr2 cr3 nef arw dng orf rw2 srw raf pef psd".split(),
        "videos": "mp4 mov m4v mkv avi wmv flv webm 3gp 3g2 mpg mpeg ts m2ts vob ogv mts asf rm rmvb m2v divx".split(),
        "audio": "mp3 m4a wav ogg flac aac wma opus amr".split(),
        "archives": "zip rar 7z tar gz tgz bz2 xz z01".split(),
    }
    assert set(EXT_GROUPS) == set(curated)
    for kind, exts in curated.items():
        expected = set(exts)
        if kind == "docs":
            expected |= {"crypt14", "crypt13"}
        assert set(EXT_GROUPS[kind]) == expected
    distinct = set().union(*(set(v) for v in curated.values()), {"crypt14", "crypt13"})
    assert len(distinct) == 93
    assert len(set().union(*(set(v) for v in curated.values()))) == 91
    assert classify_kind("CRYPT14") == "docs"
    assert classify_kind("jpg") == "photos"
    print("distinct extension count:", len(distinct), "(91+crypt14+crypt13)")


def test_config_defaults_dest_dir_and_nested_extension_filter(tmp_path):
    cfg = Config()
    assert cfg.dest_root == r"D:\Synology-Filtered"
    assert cfg.dest_dir_for() == Path(cfg.dest_root) / cfg.device

    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({
        "extension_groups": {
            "docs": ["PDF", "definitely-not-an-extension", "doc", "pdf"],
            "bogus": ["x"],
            "photos": ["jpg", "png"],
        }
    }), encoding="utf-8")
    loaded = load(settings)
    assert set(loaded.extension_groups) == set(EXT_GROUPS)
    assert "bogus" not in loaded.extension_groups
    assert loaded.extension_groups["docs"] == ["pdf", "doc"]


"""Phase 4a: inventory/browse table models (offline, offscreen Qt)."""
from __future__ import annotations

from PySide6.QtCore import Qt

from filetransfermanager.ui.models import InventoryTableModel, SimpleFileTableModel, format_size
from conftest import seed_inventory


def _seed_mixed(conn):
    rows = [
        ("Pictures", "", "Pictures", 1, 0, "", "other", "keep"),
        ("Pictures\\a.jpg", "Pictures", "a.jpg", 0, 1000, "jpg", "image", "keep"),
        ("Pictures\\b.png", "Pictures", "b.png", 0, 2000, "png", "image", "keep"),
        ("Pictures\\c.mp4", "Pictures", "c.mp4", 0, 3000, "mp4", "video", "keep"),
        ("Pictures\\d.mp3", "Pictures", "d.mp3", 0, 4000, "mp3", "audio", "dup_n"),
        ("Pictures\\e.pdf", "Pictures", "e.pdf", 0, 5000, "pdf", "document", "keep"),
        ("Pictures\\f.zip", "Pictures", "f.zip", 0, 6000, "zip", "archive", "keep"),
        ("Pictures\\g.xyz", "Pictures", "g.xyz", 0, 7000, "xyz", "other", "keep"),
    ]
    seed_inventory(conn, rows)


def test_format_size():
    assert format_size(0) == "0 B"
    assert format_size(999) == "999 B"
    assert format_size(1024) == "1.0 KB"
    assert format_size(1024 * 1024) == "1.0 MB"


def test_row_count_matches_sql_count(inventory_conn, qtbot):
    _seed_mixed(inventory_conn)
    model = InventoryTableModel(inventory_conn, rel="Pictures")
    expected = inventory_conn.execute(
        "SELECT COUNT(*) n FROM phone_node WHERE parent='Pictures'"
    ).fetchone()["n"]
    assert model.total_count() == expected == 7


def test_kind_filter_counts(inventory_conn, qtbot):
    _seed_mixed(inventory_conn)
    model = InventoryTableModel(inventory_conn, rel="Pictures")
    counts = model.counts_by_kind()
    assert counts["all"] == 7
    assert counts["photos"] == 2
    assert counts["videos"] == 1
    assert counts["audio"] == 1
    assert counts["docs"] == 1
    assert counts["archives"] == 1
    assert counts["other"] == 1

    model.set_kind_filter("photos")
    sql_count = inventory_conn.execute(
        "SELECT COUNT(*) n FROM phone_node WHERE parent='Pictures' AND (is_dir=1 OR kind='image')"
    ).fetchone()["n"]
    assert model.total_count() == sql_count == 2


def test_other_kind_filter_does_not_escape_folder(inventory_conn, qtbot):
    """Regression for review finding 1: the 'other' clause must stay inside the AND group so it
    can't leak unknown-kind files from sibling folders into the current folder's result set."""
    rows = [
        ("A", "", "A", 1, 0, "", "other", "keep"),
        ("B", "", "B", 1, 0, "", "other", "keep"),
        ("A\\weird.xyz", "A", "weird.xyz", 0, 10, "xyz", "other", "keep"),
        ("A\\photo.jpg", "A", "photo.jpg", 0, 20, "jpg", "image", "keep"),
        ("B\\weird.xyz", "B", "weird.xyz", 0, 30, "xyz", "other", "keep"),
    ]
    seed_inventory(inventory_conn, rows)
    model = InventoryTableModel(inventory_conn, rel="A")
    model.set_kind_filter("other")
    names = {model.row_at(r)["name"] for r in range(model.rowCount())}
    assert names == {"weird.xyz"}
    assert model.total_count() == 1
    sql_count = inventory_conn.execute(
        "SELECT COUNT(*) n FROM phone_node WHERE parent='A' AND (is_dir=1 OR kind NOT IN"
        " ('image','video','audio','document','doc','text','archive'))"
    ).fetchone()["n"]
    assert model.total_count() == sql_count == 1


def test_class_filter(inventory_conn, qtbot):
    _seed_mixed(inventory_conn)
    model = InventoryTableModel(inventory_conn, rel="Pictures")
    model.set_class_filter("dup_n")
    assert model.total_count() == 1


def test_sort_order_by_size(inventory_conn, qtbot):
    _seed_mixed(inventory_conn)
    model = InventoryTableModel(inventory_conn, rel="Pictures")
    model.set_kind_filter("photos")
    model.sort(1, Qt.AscendingOrder)
    sizes = [model.row_at(r)["size"] for r in range(model.rowCount())]
    assert sizes == sorted(sizes)
    model.sort(1, Qt.DescendingOrder)
    sizes_desc = [model.row_at(r)["size"] for r in range(model.rowCount())]
    assert sizes_desc == sorted(sizes_desc, reverse=True)


def test_selection_to_action_intent(inventory_conn, qtbot):
    _seed_mixed(inventory_conn)
    model = InventoryTableModel(inventory_conn, rel="Pictures")
    paths = model.selected_paths([0, 1])
    assert len(paths) == 2
    assert all(p.startswith("Pictures\\") for p in paths)


def test_pagination_fetch_more(inventory_conn, qtbot):
    rows = [("Big", "", "Big", 1, 0, "", "other", "keep")]
    for i in range(450):
        rows.append((f"Big\\f{i:04d}.txt", "Big", f"f{i:04d}.txt", 0, i, "txt", "document", "keep"))
    seed_inventory(inventory_conn, rows)
    model = InventoryTableModel(inventory_conn, rel="Big")
    assert model.total_count() == 450
    assert model.rowCount() == InventoryTableModel.PAGE
    assert model.canFetchMore()
    while model.canFetchMore():
        model.fetchMore()
    assert model.rowCount() == 450
    assert not model.canFetchMore()


def test_simple_file_table_model_unicode(qtbot):
    model = SimpleFileTableModel()
    model.set_rows([
        {"name": "\u65e5\u672c\u8a9e.txt", "is_dir": False, "size": 10, "kind": "document", "rel": "a"},
        {"name": "folder", "is_dir": True, "size": 0, "kind": "", "rel": "b"},
    ])
    assert model.rowCount() == 2
    idx0 = model.index(0, 0)
    assert "\u65e5\u672c\u8a9e.txt" in model.data(idx0, Qt.DisplayRole)

import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


@pytest.fixture()
def inventory_conn(tmp_path):
    from filetransfermanager.core import inventory

    conn = inventory.connect(tmp_path / "inventory.db")
    yield conn
    conn.close()


@pytest.fixture()
def jobstore_conn(tmp_path):
    from filetransfermanager.core import jobstore

    conn = jobstore.connect(tmp_path / "jobs.db")
    yield conn
    conn.close()


@pytest.fixture()
def fake_provider():
    from filetransfermanager.mtp.fake import FakeProvider

    return FakeProvider([
        ("Download\\a.txt", 100),
        ("Download\\b.jpg", 2048),
        ("DCIM\\Camera\\img1.jpg", 4096),
        ("DCIM\\Camera\\vid1.mp4", 8192),
    ])


def seed_inventory(conn, rows):
    """rows: list of (rel, parent, name, is_dir, size, ext, kind, cls)."""
    for rel, parent, name, is_dir, size, ext, kind, cls in rows:
        conn.execute(
            "INSERT OR REPLACE INTO phone_node(rel,parent,name,is_dir,size,mtime,ext,kind,cls,scan_id)"
            " VALUES(?,?,?,?,?,?,?,?,?,1)",
            (rel, parent, name, int(is_dir), size, "2025-01-01T00:00:00Z", ext, kind, cls),
        )
    conn.commit()

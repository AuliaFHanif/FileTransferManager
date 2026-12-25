"""Phase 5: dedupe service (R1/R2, sha256 same-size candidates, Recycle Bin) + DedupeDialog."""
from __future__ import annotations

import json
import os
import re
import shutil
import uuid
from pathlib import Path

import pytest

from filetransfermanager.core import history as history_mod
from filetransfermanager.core import inventory, jobstore
from filetransfermanager.core.config import Config
from filetransfermanager.mtp.fake import FakeProvider
from filetransfermanager.services import dedupe as dedupe_mod
from filetransfermanager.services.dedupe import (
    apply_dedupe, keeper_key, scan_destination,
)
from filetransfermanager.services.transfer import TransferService
from filetransfermanager.ui.context import AppContext
from filetransfermanager.ui.dedupe_dialog import DedupeDialog, DedupeConfirmDialog


def write_tree(root: Path, files: dict[str, bytes]) -> None:
    for rel, payload in files.items():
        path = root.joinpath(*rel.split("\\"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)


def make_recycle_spy(tmp_path):
    """Moves files into a fake trash dir and records the paths passed to it."""
    trash = tmp_path / "_trash"
    trash.mkdir(exist_ok=True)
    calls: list[str] = []

    def recycle(path: str) -> None:
        calls.append(path)
        src = Path(path)
        if src.exists():
            shutil.move(str(src), str(trash / f"{uuid.uuid4().hex}_{src.name}"))

    return recycle, calls


def make_ctx(tmp_path, *, dest_root):
    provider = FakeProvider([("Download\\a.txt", 10)])
    cfg = Config(device=provider.device, dest_root=str(dest_root))
    inv = inventory.connect(tmp_path / "inventory.db")
    jobs = jobstore.connect(tmp_path / "jobs.db")
    transfer = TransferService(provider, jobs, cfg, sleep=lambda s: None)
    ctx = AppContext(config=cfg, provider=provider, inventory_conn=inv, jobstore_conn=jobs,
                     transfer=transfer, state_dir=tmp_path / "state", owns_provider=False)
    return ctx


# -- service --------------------------------------------------------------------------------

def test_same_size_different_content_not_removed(tmp_path):
    root = tmp_path / "dest"
    write_tree(root, {"A\\x.jpg": b"aaaa", "B\\y.jpg": b"bbbb"})
    hashed = []

    def spy_hash(path):
        hashed.append(path)
        return dedupe_mod.sha256_file(path)

    plan = scan_destination(root, hash_file=spy_hash)
    assert plan.groups == []
    assert plan.review_groups == []
    assert plan.remove_count == 0
    assert plan.files_scanned == 2
    assert plan.candidate_files == 2  # same size -> both hashed
    assert len(hashed) == 2
    result = apply_dedupe(plan, state_dir=tmp_path / "state")
    assert result.removed == [] and result.failures == []
    assert sorted(p.name for p in root.rglob("*") if p.is_file()) == ["x.jpg", "y.jpg"]


def test_only_same_size_candidates_are_hashed(tmp_path):
    root = tmp_path / "dest"
    write_tree(root, {
        "A\\one.jpg": b"1", "A\\two.jpg": b"22", "A\\three.jpg": b"333",
        "A\\dup1.jpg": b"x" * 10, "B\\dup2.jpg": b"x" * 10,  # same size + content
    })
    hashed = []

    def spy_hash(path):
        hashed.append(Path(path).name)
        return dedupe_mod.sha256_file(path)

    plan = scan_destination(root, hash_file=spy_hash)
    assert sorted(hashed) == ["dup1.jpg", "dup2.jpg"]
    assert plan.files_scanned == 5
    assert plan.candidate_files == 2
    assert plan.hashed_files == 2
    # dup1.jpg / dup2.jpg have different names -> review group, not removable
    assert plan.remove_count == 0
    assert plan.groups == []
    assert len(plan.review_groups) == 1


def test_r1_variant_same_folder_removed_via_recycle(tmp_path):
    root = tmp_path / "dest"
    payload = b"sound" * 100
    write_tree(root, {
        "WhatsApp Audio\\AUD-20201010-WA0009.m4a": payload,
        "WhatsApp Audio\\AUD-20201010-WA0009(1).m4a": payload,
    })
    plan = scan_destination(root)
    assert len(plan.groups) == 1
    group = plan.groups[0]
    assert group.rule == "R1"
    assert group.keeper == "WhatsApp Audio\\AUD-20201010-WA0009.m4a"
    assert group.remove == ["WhatsApp Audio\\AUD-20201010-WA0009(1).m4a"]
    assert plan.review_groups == []
    assert plan.remove_count == 1
    assert plan.remove_bytes == len(payload)

    recycle, calls = make_recycle_spy(tmp_path)
    history = []
    result = apply_dedupe(plan, state_dir=tmp_path / "state", recycle=recycle,
                          history=lambda k, s, d=None: history.append((k, s, d)))
    expected_removed = root / "WhatsApp Audio" / "AUD-20201010-WA0009(1).m4a"
    assert calls == [str(expected_removed)]
    assert result.removed == [{
        "removed": "WhatsApp Audio\\AUD-20201010-WA0009(1).m4a",
        "kept": "WhatsApp Audio\\AUD-20201010-WA0009.m4a",
        "size": len(payload), "sha256": group.sha256, "rule": "R1",
    }]
    assert result.failures == []
    assert not expected_removed.exists()
    assert (root / "WhatsApp Audio" / "AUD-20201010-WA0009.m4a").exists()
    assert history and history[0][0] == "dedupe.run"
    assert "1 removed" in history[0][1]


def test_r2_same_basename_across_folders(tmp_path):
    root = tmp_path / "dest"
    payload = b"pdf-bytes" * 20
    write_tree(root, {"A\\doc.pdf": payload, "B\\nested\\doc.pdf": payload})
    plan = scan_destination(root)
    assert len(plan.groups) == 1
    group = plan.groups[0]
    assert group.rule == "R2"
    # shorter path wins the keeper
    assert group.keeper == "A\\doc.pdf"
    assert group.remove == ["B\\nested\\doc.pdf"]
    recycle, calls = make_recycle_spy(tmp_path)
    result = apply_dedupe(plan, state_dir=tmp_path / "state", recycle=recycle)
    assert len(result.removed) == 1 and result.removed[0]["rule"] == "R2"
    assert (root / "A" / "doc.pdf").exists()
    assert not (root / "B" / "nested" / "doc.pdf").exists()
    assert calls == [str(root / "B" / "nested" / "doc.pdf")]


def test_identical_content_different_names_folders_reported_only(tmp_path):
    root = tmp_path / "dest"
    payload = b"same-content" * 10
    write_tree(root, {"A\\x.jpg": payload, "B\\y.jpg": payload})
    plan = scan_destination(root)
    assert plan.groups == []
    assert plan.remove_count == 0
    assert len(plan.review_groups) == 1
    review = plan.review_groups[0]
    assert review.rule == "review"
    assert set(review.files) == {"A\\x.jpg", "B\\y.jpg"}
    assert review.remove == []
    recycle, calls = make_recycle_spy(tmp_path)
    result = apply_dedupe(plan, state_dir=tmp_path / "state", recycle=recycle)
    assert result.removed == []
    assert calls == []
    assert (root / "A" / "x.jpg").exists() and (root / "B" / "y.jpg").exists()
    assert result.json_path is None  # nothing proposed -> no removal record


def test_group_never_proposes_files_without_r1_or_r2(tmp_path):
    root = tmp_path / "dest"
    payload = b"triple" * 30
    write_tree(root, {
        "A\\same.jpg": payload,
        "B\\same.jpg": payload,
        "C\\other.jpg": payload,
    })
    plan = scan_destination(root)
    assert len(plan.groups) == 1
    group = plan.groups[0]
    assert group.rule == "R2"
    assert group.keeper == "A\\same.jpg"
    assert group.remove == ["B\\same.jpg"]
    assert "C\\other.jpg" in group.files
    assert "C\\other.jpg" not in group.remove
    all_removals = [e["path"] for e in plan.removable_entries()]
    assert "C\\other.jpg" not in all_removals


def test_keeper_scoring_cases():
    # non-(n) beats (n) variant
    assert keeper_key("A\\f.jpg") < keeper_key("A\\f(1).jpg")
    # not under .cache/.trash/data beats being under them
    for junk in (".cache", ".trash", "data"):
        assert keeper_key("Normal\\f.jpg") < keeper_key(f"X\\{junk}\\f.jpg")
    # not under \sent\ beats under \sent\
    assert keeper_key("Normal\\f.jpg") < keeper_key("Sent\\f.jpg")
    # shorter path beats longer
    assert keeper_key("A\\f.jpg") < keeper_key("Long\\Folder\\f.jpg")
    # lexicographic tie-break
    assert keeper_key("A\\a.jpg") < keeper_key("A\\b.jpg")
    # variant + junk: non-variant still wins even if the variant is in a clean folder
    assert keeper_key("data\\f.jpg") < keeper_key("clean\\f(1).jpg")


def test_dry_run_scan_writes_nothing(tmp_path):
    root = tmp_path / "dest"
    payload = b"dup" * 50
    write_tree(root, {"A\\f.txt": payload, "A\\f(1).txt": payload})
    state = tmp_path / "state"
    before = sorted(str(p) for p in root.rglob("*"))
    plan = scan_destination(root)
    assert plan.remove_count == 1
    assert sorted(str(p) for p in root.rglob("*")) == before
    assert not state.exists()


def test_recycle_failure_continues_reports_and_writes_failures(tmp_path):
    root = tmp_path / "dest"
    payload = b"zzz" * 40
    write_tree(root, {
        "A\\f.txt": payload, "A\\f(1).txt": payload, "A\\f(2).txt": payload,
    })
    plan = scan_destination(root)
    assert plan.remove_count == 2
    recycle, calls = make_recycle_spy(tmp_path)
    failing = "A\\f(1).txt"

    def flaky_recycle(path: str) -> None:
        if path.endswith("f(1).txt"):
            raise OSError("in use by another program")
        recycle(path)

    history = []
    result = apply_dedupe(plan, state_dir=tmp_path / "state", recycle=flaky_recycle,
                          history=lambda k, s, d=None: history.append((k, s, d)))
    assert len(result.removed) == 1
    assert len(result.failures) == 1
    assert result.failures[0]["path"] == failing
    assert "in use" in result.failures[0]["error"]
    assert (root / "A" / "f(1).txt").exists()
    assert not (root / "A" / "f(2).txt").exists()
    assert result.summary == "1 removed, 1 failed (in use) \u00b7 120 B freed"
    payload_json = json.loads(Path(result.json_path).read_text(encoding="utf-8"))
    assert payload_json["failures"][0]["path"] == failing
    assert len(payload_json["removed"]) == 1
    assert history[0][1] == result.summary


def test_recycle_reports_file_still_present_as_failure(tmp_path):
    root = tmp_path / "dest"
    payload = b"q" * 20
    write_tree(root, {"A\\g.txt": payload, "A\\g(1).txt": payload})
    plan = scan_destination(root)
    result = apply_dedupe(plan, state_dir=tmp_path / "state", recycle=lambda path: None)
    assert result.removed == []
    assert len(result.failures) == 1
    assert "still exists" in result.failures[0]["error"]
    assert (root / "A" / "g(1).txt").exists()


def test_json_written_with_schema_and_named_with_timestamp(tmp_path):
    from datetime import datetime

    root = tmp_path / "dest"
    payload = b"json-bytes" * 10
    write_tree(root, {"A\\f.jpg": payload, "B\\f.jpg": payload,
                      "A\\f(1).jpg": payload})
    plan = scan_destination(root)
    recycle, _calls = make_recycle_spy(tmp_path)
    when = datetime(2026, 12, 20, 9, 8, 7)
    result = apply_dedupe(plan, state_dir=tmp_path / "state", recycle=recycle, now=when)
    path = Path(result.json_path)
    assert path.name == "dedupe_removed_20261220_090807.json"
    assert path.parent == tmp_path / "state"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["timestamp"].startswith("2026-12-20T09:08:07")
    assert data["root"] == str(root)
    assert isinstance(data["groups"], list) and data["groups"]
    assert data["counts"]["removed"] == len(result.removed)
    assert data["counts"]["failed"] == 0
    for entry in data["removed"]:
        assert set(entry) == {"removed", "kept", "size", "sha256", "rule"}
        assert entry["rule"] in ("R1", "R2")
        assert len(entry["sha256"]) == 64
    for group in data["groups"]:
        assert {"rule", "size", "sha256", "keeper", "files", "remove"} <= set(group)


def test_second_run_is_idempotent_and_finds_zero(tmp_path):
    root = tmp_path / "dest"
    payload = b"idem" * 50
    write_tree(root, {"A\\f.jpg": payload, "A\\f(1).jpg": payload, "B\\sub\\f.jpg": payload})
    plan = scan_destination(root)
    assert plan.remove_count == 2
    recycle, _calls = make_recycle_spy(tmp_path)
    result = apply_dedupe(plan, state_dir=tmp_path / "state", recycle=recycle)
    assert len(result.removed) == 2 and result.failures == []
    again = scan_destination(root)
    assert again.remove_count == 0
    assert again.groups == [] and again.review_groups == []
    assert again.files_scanned == 1


def test_selected_subset_only_removes_chosen(tmp_path):
    root = tmp_path / "dest"
    payload = b"sel" * 30
    write_tree(root, {"A\\f.txt": payload, "A\\f(1).txt": payload, "A\\f(2).txt": payload})
    plan = scan_destination(root)
    recycle, calls = make_recycle_spy(tmp_path)
    chosen = "A\\f(1).txt"
    result = apply_dedupe(plan, state_dir=tmp_path / "state", recycle=recycle, selected=[chosen])
    assert [r["removed"] for r in result.removed] == [chosen]
    assert calls == [str(root / "A" / "f(1).txt")]
    assert (root / "A" / "f(2).txt").exists()


def test_staging_dirs_are_ignored_by_scan(tmp_path):
    root = tmp_path / "dest"
    payload = b"tr" * 30
    write_tree(root, {"A\\f.txt": payload, "A\\.filetransfermanager-tmp\\x\\f.txt": payload})
    plan = scan_destination(root)
    assert plan.groups == [] and plan.review_groups == []
    assert plan.files_scanned == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows Recycle Bin only")
def test_recycle_path_moves_file_to_recycle_bin(tmp_path):
    probe = tmp_path / f"filetransfermanager_recycle_probe_{uuid.uuid4().hex}.txt"
    probe.write_text("probe", encoding="utf-8")
    dedupe_mod.recycle_path(str(probe))
    assert not probe.exists()


# -- dialog ---------------------------------------------------------------------------------

def wait_until(qtbot, predicate, timeout=5000):
    qtbot.waitUntil(predicate, timeout=timeout)


def test_dialog_populates_groups_checkboxes_and_deletes_checked(qtbot, tmp_path):
    dest_root = tmp_path / "dest"
    root = dest_root / "A34 milik Farhan"
    payload = b"dialog" * 40
    payload2 = b"review-only" * 45
    write_tree(root, {
        "A\\f.jpg": payload, "A\\f(1).jpg": payload,
        "B\\g.jpg": payload2, "C\\h.jpg": payload2,  # review group (different names, other size)
    })
    ctx = make_ctx(tmp_path, dest_root=dest_root)
    recycle, calls = make_recycle_spy(tmp_path)
    dialog = DedupeDialog(ctx, recycle=recycle)
    qtbot.addWidget(dialog)
    try:
        dialog.start_scan()
        wait_until(qtbot, lambda: dialog.plan is not None and dialog.confirm_btn.isEnabled())
        plan = dialog.plan
        assert plan.remove_count == 1
        assert dialog.table.rowCount() >= 2
        assert len(dialog._checkboxes) == 1
        cb, rel, size = dialog._checkboxes[0]
        assert rel == "A\\f(1).jpg" and cb.isChecked() and cb.isEnabled()
        assert dialog.selected_rels() == ["A\\f(1).jpg"]
        assert "removable" in dialog.summary_label.text()
        assert "review" in dialog.review_label.text().lower()
        assert "1" in dialog.confirm_btn.text()

        # unchecking everything -> confirm says nothing deleted, no recycle call
        cb.setChecked(False)
        dialog.confirm_btn.click()
        assert dialog.selected_rels() == []
        assert "Nothing selected" in dialog.result_label.text()
        assert calls == []
        cb.setChecked(True)

        # cancel in the confirmation dialog does nothing
        dialog.ask_confirm = lambda count, size: False
        dialog.confirm_btn.click()
        qtbot.wait(50)
        assert calls == []
        assert (root / "A" / "f(1).jpg").exists()

        # confirm -> recycle spy called, result label, history row
        dialog.ask_confirm = lambda count, size: count == 1 and size == len(payload)
        dialog.confirm_btn.click()
        wait_until(qtbot, lambda: dialog.delete_result is not None)
        assert calls == [str(root / "A" / "f(1).jpg")]
        assert not (root / "A" / "f(1).jpg").exists()
        assert (root / "A" / "f.jpg").exists()
        assert dialog.result_label.text().startswith("1 removed, 0 failed")
        rows = history_mod.recent(ctx.jobstore_conn, 10)
        assert any(r["kind"] == "dedupe.run" for r in rows)
        # json written under ctx.state_dir
        assert dialog.delete_result.json_path
        assert Path(dialog.delete_result.json_path).parent == ctx.state_dir
    finally:
        dialog.stop()


def test_dialog_confirm_disabled_when_nothing_to_remove(qtbot, tmp_path):
    dest_root = tmp_path / "dest"
    root = dest_root / "A34 milik Farhan"
    write_tree(root, {"A\\x.jpg": b"aaaa", "B\\y.jpg": b"bbbb"})
    ctx = make_ctx(tmp_path, dest_root=dest_root)
    dialog = DedupeDialog(ctx)
    qtbot.addWidget(dialog)
    try:
        dialog.start_scan()
        wait_until(qtbot, lambda: dialog.plan is not None)
        assert dialog.plan.remove_count == 0
        assert dialog.confirm_btn.isEnabled() is False
        assert dialog._checkboxes == []
        dialog.confirm_btn.click()
        assert dialog.delete_result is None
        assert "0 duplicate group" in dialog.summary_label.text()
    finally:
        dialog.stop()


def test_dialog_reports_recycle_failures(qtbot, tmp_path):
    dest_root = tmp_path / "dest"
    root = dest_root / "A34 milik Farhan"
    payload = b"fail" * 40
    write_tree(root, {"A\\f.jpg": payload, "A\\f(1).jpg": payload, "A\\f(2).jpg": payload})
    ctx = make_ctx(tmp_path, dest_root=dest_root)

    def failing(path: str) -> None:
        raise OSError("in use")

    dialog = DedupeDialog(ctx, recycle=failing)
    qtbot.addWidget(dialog)
    try:
        dialog.start_scan()
        wait_until(qtbot, lambda: dialog.plan is not None and dialog.confirm_btn.isEnabled())
        dialog.ask_confirm = lambda count, size: True
        dialog.confirm_btn.click()
        wait_until(qtbot, lambda: dialog.delete_result is not None)
        assert "0 removed, 2 failed (in use)" in dialog.result_label.text()
        assert "in use" in dialog.failures_label.text()
        assert (root / "A" / "f(1).jpg").exists()
    finally:
        dialog.stop()


def test_confirm_dialog_message_states_count_and_size(qtbot):
    dialog = DedupeConfirmDialog(3, 4096)
    qtbot.addWidget(dialog)
    assert "3 duplicate files" in dialog.message_label.text()
    assert "4.0 KB" in dialog.message_label.text()
    dialog2 = DedupeConfirmDialog(1, 10)
    qtbot.addWidget(dialog2)
    assert "1 duplicate file" in dialog2.message_label.text()

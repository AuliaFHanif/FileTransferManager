"""Stage T5: TaggerService — modes, dedupe, repair retry, failure handling, pause/resume/cancel,
crash resume, progress snapshot, tag_run rows, history, index step, db_locked.

Offline: FakeVlmBackend scripts every reply; images are real tiny JPEGs built with Pillow in
tmp dirs; tags.db is a tmp SQLite file. Concurrency is synchronised with Events/Conditions
(FakeVlmBackend gates + wait_entered, TaggerService.wait_idle), never with polling loops.
"""
from __future__ import annotations

import json
import random
import shutil
import sqlite3
import threading
import time
from pathlib import Path

import pytest
from PIL import Image

from filetransfermanager.core import tagsdb
from filetransfermanager.core.errors import FileTransferManagerError
from filetransfermanager.core.taxonomy import (
    CATEGORY_KEYS,
    PROMPT_VERSION,
    build_messages,
    parse_analysis,
)
from filetransfermanager.services import tagger
from filetransfermanager.services.media_index import IndexStats, index_dest
from filetransfermanager.services.tagger import REPAIR_PROMPT, RATE_WINDOW, TaggerService
from filetransfermanager.services.vision import (
    FakeVlmBackend,
    PreviewError,
    VlmError,
    VlmUnavailable,
    data_uri,
    make_preview,
)

DEFAULT_MODEL = "qwen3-vl-4b-instruct"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
class Clock:
    def __init__(self, start: float = 100.0):
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += float(dt)


def noise_jpeg(path: Path, width: int = 320, height: int = 240, seed: int = 1) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    rnd = random.Random(seed)
    im = Image.frombytes("RGB", (width, height), rnd.randbytes(width * height * 3))
    im.save(path, "JPEG", quality=90)
    return path


def noise_png(path: Path, width: int = 320, height: int = 240, seed: int = 1) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    rnd = random.Random(seed)
    im = Image.frombytes("RGB", (width, height), rnd.randbytes(width * height * 3))
    im.save(path, "PNG")
    return path


def copy_file(src: Path, dst: Path) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    return dst


def reply(category: str = "food", tags=("nasi goreng", "plate of food"),
          caption: str = "A plate of food on a table.", contains_text: bool = False,
          text_kind: str = "none", confidence: float = 0.9) -> str:
    return json.dumps({
        "category": category, "tags": list(tags), "caption": caption,
        "contains_text": contains_text, "text_kind": text_kind, "confidence": confidence,
    })


def history_recorder():
    events: list[dict] = []

    def history(kind, summary, detail):
        events.append({"kind": kind, "summary": summary, "detail": detail})

    return history, events


class FakeServerManager:
    def __init__(self, available: bool = True, kind: str = "vram", detail: str = "not enough free GPU memory"):
        self.available = available
        self.kind = kind
        self.detail = detail
        self.ensure_calls = 0
        self.touches = 0

    def ensure_running(self):
        self.ensure_calls += 1
        if not self.available:
            raise VlmUnavailable(self.kind, self.detail)
        return {"running": True}

    def touch(self):
        self.touches += 1


@pytest.fixture()
def conn(tmp_path):
    connection = tagsdb.connect(tmp_path / "tags.db")
    yield connection
    connection.close()


@pytest.fixture()
def root(tmp_path):
    path = tmp_path / "mirror"
    path.mkdir()
    return path


def index(conn, root: Path) -> IndexStats:
    return index_dest(conn, root)


def make_service(conn, root: Path, backend, **kwargs) -> TaggerService:
    kwargs.setdefault("history", history_recorder()[0])
    return TaggerService(conn, root, backend, **kwargs)


def run_to_completion(service: TaggerService, mode: str = "new", timeout: float = 10.0, **kwargs) -> dict:
    service.start(mode, **kwargs)
    assert service.wait_idle(timeout), f"run did not finish: {service.snapshot()}"
    return service.snapshot()


# ---------------------------------------------------------------------------
# Basic run, dedupe, tag_run, history, counts, on_item
# ---------------------------------------------------------------------------
def test_basic_run_dedupes_content_links_all_files_and_records_everything(conn, root):
    a = noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    copy_file(a, root / "Android" / "media" / "dup.jpg")
    noise_png(root / "DCIM" / "Screenshots" / "s.png", seed=2)
    index(conn, root)

    clock = Clock(100.0)
    backend = FakeVlmBackend([reply(category="food"), reply(category="screenshots")],
                             on_call=lambda: clock.advance(1.0))
    history, events = history_recorder()
    items: list[dict] = []
    service = TaggerService(conn, root, backend, history=history, monotonic=clock, on_item=items.append)

    idle_before = service.snapshot()
    assert idle_before["phase"] == "idle" and idle_before["total"] == 0
    assert idle_before["rate_per_s"] == 0.0 and idle_before["eta_s"] is None
    assert idle_before["elapsed_s"] == 0.0 and idle_before["bytes_read"] == 0

    service.start("new")
    assert service.wait_idle(10)
    snap = service.snapshot()

    assert snap["phase"] == "done" and snap["mode"] == "new"
    assert isinstance(snap["run_id"], int)
    assert snap["total"] == 2 and snap["files_total"] == 3
    assert snap["done"] == 2 and snap["failed"] == 0 and snap["skipped"] == 0
    assert snap["current"] is None
    assert snap["rate_per_s"] == pytest.approx(1.0)
    assert snap["eta_s"] == 0.0
    assert snap["elapsed_s"] == pytest.approx(2.0)
    assert snap["bytes_read"] == 0
    assert snap["error"] is None and snap["error_kind"] is None
    assert snap["model"] == DEFAULT_MODEL and snap["prompt_version"] == PROMPT_VERSION
    assert snap["paused"] is False and snap["cancel_requested"] is False

    # one backend call per unique content, queued DCIM\Camera before DCIM\Screenshots
    assert backend.call_count == 2
    assert [item["rel"] for item in items] == ["DCIM\\Camera\\a.jpg", "DCIM\\Screenshots\\s.png"]
    assert [item["status"] for item in items] == ["ok", "ok"]
    assert [item["category"] for item in items] == ["food", "screenshots"]
    assert all(item["duration_s"] == pytest.approx(1.0) for item in items)
    assert all(item["at"].endswith("Z") for item in items)
    first = items[0]
    assert first["sha256"] and len(first["sha256"]) == 64

    counts = tagsdb.counts(conn)
    assert counts["tagged"] == 3 and counts["untagged"] == 0 and counts["files_total"] == 3
    for rel in ("DCIM\\Camera\\a.jpg", "Android\\media\\dup.jpg"):
        eff = tagsdb.effective(conn, rel)
        assert eff["status"] == "analyzed" and eff["category"] == "food"
        assert eff["tags"] == ["nasi goreng", "plate of food"]
        assert eff["caption"] == "A plate of food on a table."
        assert eff["analysis_status"] == "ok"
    shot = tagsdb.effective(conn, "DCIM\\Screenshots\\s.png")
    assert shot["status"] == "analyzed" and shot["category"] == "screenshots"

    # slot names for shots and dup.jpg share the same analysis by sha
    sha_a = tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["sha256"]
    sha_s = tagsdb.file_row(conn, "DCIM\\Screenshots\\s.png")["sha256"]
    assert tagsdb.file_row(conn, "Android\\media\\dup.jpg")["sha256"] == sha_a
    assert sha_a != sha_s
    for sha in (sha_a, sha_s):
        row = tagsdb.analysis_for_sha(conn, sha)
        assert row["status"] == "ok" and row["model"] == DEFAULT_MODEL
        assert row["model_digest"] == "" and row["prompt_version"] == PROMPT_VERSION
        assert row["input_px"] == 640 and row["elapsed_ms"] == 1000
        assert row["error"] is None and row["last_error"] is None
        assert row["analyzed_at"]

    run = tagsdb.run_row(conn, snap["run_id"])
    assert run["state"] == "done" and run["finished"]
    assert run["total"] == 2 and run["done"] == 2 and run["failed"] == 0 and run["skipped"] == 0
    assert run["cancelled"] == 0 and run["bytes_read"] == 0
    assert run["model"] == DEFAULT_MODEL and run["prompt_version"] == PROMPT_VERSION
    assert json.loads(run["options_json"]) == {"mode": "new", "index": False}

    assert len(events) == 1
    assert events[0]["kind"] == "tags.run"
    assert events[0]["summary"] == "Tagged 2 images (2 unique) · 1.00 img/s · 0 failed"
    detail = events[0]["detail"]
    assert detail["run_id"] == snap["run_id"] and detail["mode"] == "new"
    assert detail["model"] == DEFAULT_MODEL and detail["prompt_version"] == PROMPT_VERSION
    assert detail["total"] == 2 and detail["files_total"] == 3 and detail["done"] == 2
    assert detail["ok"] == 2 and detail["skipped"] == 0 and detail["failed"] == 0
    assert detail["cancelled"] == 0 and detail["state"] == "done"
    assert detail["elapsed_s"] == pytest.approx(2.0)


def test_second_run_with_no_new_files_is_a_clean_noop(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    index(conn, root)
    backend = FakeVlmBackend([reply()])
    history, events = history_recorder()
    service = TaggerService(conn, root, backend, history=history)
    run_to_completion(service)
    assert backend.call_count == 1
    snap = run_to_completion(service)
    assert snap["phase"] == "done" and snap["total"] == 0 and snap["done"] == 0
    assert backend.call_count == 1
    assert len(events) == 2
    assert events[1]["summary"].startswith("Tagged 0 images (0 unique)")


# ---------------------------------------------------------------------------
# Repair retry
# ---------------------------------------------------------------------------
def test_repair_retry_success_sends_previous_reply_and_correction(conn, root):
    path = noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=3)
    index(conn, root)
    backend = FakeVlmBackend(["I think this is a photo of my lunch.", reply(category="food")])
    history, events = history_recorder()
    service = TaggerService(conn, root, backend, history=history)
    snap = run_to_completion(service)

    assert snap["phase"] == "done" and snap["done"] == 1 and snap["failed"] == 0
    assert backend.call_count == 2
    first, second = backend.calls
    assert first["method"] == "analyze"
    assert second["method"] == "analyze_messages"
    assert second["meta"].get("repair") is True
    jpeg, _size = make_preview(path, 640)
    expected_prefix = build_messages(data_uri(jpeg))
    assert second["messages"] == expected_prefix + [
        {"role": "assistant", "content": "I think this is a photo of my lunch."},
        {"role": "user", "content": REPAIR_PROMPT},
    ]
    row = tagsdb.analysis_for_sha(conn, tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["sha256"])
    assert row["status"] == "ok" and row["category"] == "food" and row["error"] is None
    assert "0 failed" in events[0]["summary"]


def test_repair_retry_on_invalid_shape(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=3)
    index(conn, root)
    backend = FakeVlmBackend([json.dumps({"tags": ["x"], "caption": "no category"}), reply(category="nature")])
    service = make_service(conn, root, backend)
    snap = run_to_completion(service)
    assert snap["done"] == 1 and snap["failed"] == 0
    assert backend.call_count == 2
    assert tagsdb.effective(conn, "DCIM\\Camera\\a.jpg")["category"] == "nature"


def test_repair_retry_failure_records_invalid_json_and_continues(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    noise_jpeg(root / "DCIM" / "Camera" / "b.jpg", seed=2)
    index(conn, root)
    backend = FakeVlmBackend(["not json at all", "still not json", reply(category="vehicles")])
    history, events = history_recorder()
    service = TaggerService(conn, root, backend, history=history)
    snap = run_to_completion(service)

    assert snap["phase"] == "done" and snap["total"] == 2 and snap["done"] == 2
    assert snap["failed"] == 1 and snap["skipped"] == 0
    assert backend.call_count == 3
    row_a = tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")
    assert row_a["status"] == "failed" and row_a["reason"] == "invalid_json"
    row_b = tagsdb.file_row(conn, "DCIM\\Camera\\b.jpg")
    assert row_b["status"] == "analyzed"
    analysis_a = tagsdb.analysis_for_sha(conn, row_a["sha256"])
    assert analysis_a["status"] == "failed" and analysis_a["error"] == "invalid_json"
    assert analysis_a["category"] is None and analysis_a["tags_json"] == "[]"
    run = tagsdb.run_row(conn, snap["run_id"])
    assert run["state"] == "done" and run["done"] == 2 and run["failed"] == 1
    assert events[0]["summary"] == "Tagged 1 image (2 unique) · " + events[0]["summary"].split(" · ")[1] + " · 1 failed"
    assert "1 failed" in events[0]["summary"]
    assert events[0]["detail"]["ok"] == 1 and events[0]["detail"]["failed"] == 1


def test_usable_analysis_is_preserved_when_reanalysis_fails(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    index(conn, root)
    rel = "DCIM\\Camera\\a.jpg"
    first = make_service(conn, root, FakeVlmBackend([reply(category="food", tags=["nasi goreng"])]))
    run_to_completion(first)
    old = tagsdb.analysis_for_sha(conn, tagsdb.file_row(conn, rel)["sha256"])
    assert old["status"] == "ok"

    failing = FakeVlmBackend(["garbage", "garbage again"])
    service = make_service(conn, root, failing, model="other-model", prompt_version=2)
    snap = run_to_completion(service, "single", rels=[rel])
    assert snap["done"] == 1 and snap["failed"] == 1

    row = tagsdb.analysis_for_sha(conn, old["sha256"])
    assert row["status"] == "ok"          # usable analysis NOT blanked (T3 H1)
    assert row["category"] == "food" and row["tags_json"] == old["tags_json"]
    assert row["last_error"] == "invalid_json"
    assert row["model"] == DEFAULT_MODEL  # columns of the good analysis untouched
    assert row["prompt_version"] == PROMPT_VERSION
    assert tagsdb.file_row(conn, rel)["status"] == "analyzed"
    eff = tagsdb.effective(conn, rel)
    assert eff["category"] == "food" and eff["tags"] == ["nasi goreng"]
    assert eff["last_error"] == "invalid_json"
    assert tagsdb.counts(conn)["tagged"] == 1


# ---------------------------------------------------------------------------
# PreviewError (truncated image with a valid header)
# ---------------------------------------------------------------------------
def test_preview_error_marks_all_files_of_sha_skipped_not_failed(conn, root):
    full = noise_jpeg(root / "DCIM" / "Camera" / "ok.jpg", seed=5)
    truncated = root / "DCIM" / "Camera" / "t.jpg"
    data = full.read_bytes()
    truncated.write_bytes(data[: int(len(data) * 0.5)])
    copy_file(truncated, root / "Pictures" / "t_copy.jpg")
    stats = index(conn, root)
    assert stats.images == 3 and stats.skipped_invalid == 0  # header was readable
    assert tagsdb.file_row(conn, "DCIM\\Camera\\t.jpg")["status"] == "new"
    assert tagsdb.file_row(conn, "Pictures\\t_copy.jpg")["status"] == "new"

    backend = FakeVlmBackend([reply(category="food")])
    history, events = history_recorder()
    service = TaggerService(conn, root, backend, history=history)
    snap = run_to_completion(service)

    assert snap["phase"] == "done" and snap["total"] == 2
    assert snap["done"] == 2 and snap["skipped"] == 1 and snap["failed"] == 0
    assert backend.call_count == 1
    for rel in ("DCIM\\Camera\\t.jpg", "Pictures\\t_copy.jpg"):
        row = tagsdb.file_row(conn, rel)
        assert row["status"] == "skipped" and row["reason"] == "invalid_image"
        assert tagsdb.analysis_for_sha(conn, row["sha256"]) is None
    assert tagsdb.file_row(conn, "DCIM\\Camera\\ok.jpg")["status"] == "analyzed"
    run = tagsdb.run_row(conn, snap["run_id"])
    assert run["state"] == "done" and run["done"] == 2 and run["skipped"] == 1 and run["failed"] == 0
    assert "0 failed" in events[0]["summary"] and "1 skipped" in events[0]["summary"]
    assert events[0]["detail"]["skipped"] == 1 and events[0]["detail"]["ok"] == 1
    counts = tagsdb.counts(conn)
    assert counts["tagged"] == 1 and counts["skipped"] == 2 and counts["untagged"] == 0


def test_preview_error_also_marks_tag_skipped_twin_and_is_not_requeued(conn, root):
    full = noise_jpeg(root / "DCIM" / "Camera" / "ok.jpg", seed=5)
    bad = root / "DCIM" / "Camera" / "bad.jpg"
    data = full.read_bytes()
    bad.write_bytes(data[: int(len(data) * 0.5)])
    copy_file(bad, root / "Pictures" / "bad_dup.jpg")
    index(conn, root)
    tagsdb.skip_file(conn, "Pictures\\bad_dup.jpg")
    service = make_service(conn, root, FakeVlmBackend([reply()]))
    snap = run_to_completion(service)
    assert snap["skipped"] == 1
    assert tagsdb.file_row(conn, "DCIM\\Camera\\bad.jpg")["status"] == "skipped"
    assert tagsdb.file_row(conn, "Pictures\\bad_dup.jpg")["status"] == "skipped"
    assert tagsdb.file_row(conn, "Pictures\\bad_dup.jpg")["reason"] == "invalid_image"
    # nothing left in the queue
    snap2 = run_to_completion(service)
    assert snap2["total"] == 0


# ---------------------------------------------------------------------------
# VlmUnavailable / VlmError handling
# ---------------------------------------------------------------------------
def test_vlm_unavailable_stops_run_cleanly_and_restart_resumes_remaining(conn, root):
    for i, name in enumerate(("a.jpg", "b.jpg", "c.jpg")):
        noise_jpeg(root / "DCIM" / "Camera" / name, seed=10 + i)
    index(conn, root)
    backend = FakeVlmBackend([reply(category="food"),
                              VlmUnavailable("vram", "not enough free GPU memory: 100 MiB free")])
    history, events = history_recorder()
    service = TaggerService(conn, root, backend, history=history)
    snap = run_to_completion(service)

    assert snap["phase"] == "failed" and snap["mode"] == "new"
    assert snap["error"] == "model_unavailable" and snap["error_kind"] == "model_unavailable"
    assert "vram" in snap["error_detail"]
    assert snap["total"] == 3 and snap["done"] == 1 and snap["failed"] == 0 and snap["skipped"] == 0
    run = tagsdb.run_row(conn, snap["run_id"])
    assert run["state"] == "failed" and run["finished"] and run["done"] == 1 and run["total"] == 3
    assert backend.call_count == 2  # no blind retry without a ServerManager
    statuses = {r["rel"]: r["status"] for r in conn.execute("SELECT rel, status FROM media_file")}
    assert statuses == {"DCIM\\Camera\\a.jpg": "analyzed", "DCIM\\Camera\\b.jpg": "new",
                        "DCIM\\Camera\\c.jpg": "new"}
    assert len(events) == 1
    assert "0 failed" in events[0]["summary"] and "Tagging stopped (model_unavailable)" in events[0]["summary"]
    assert events[0]["detail"]["state"] == "failed" and events[0]["detail"]["error"] == "model_unavailable"
    assert events[0]["detail"]["ok"] == 1 and events[0]["detail"]["total"] == 3

    # a later start resumes the remaining 'new' items without re-analysing the done one
    backend2 = FakeVlmBackend([reply(category="food"), reply(category="food")])
    service2 = TaggerService(conn, root, backend2)
    snap2 = run_to_completion(service2)
    assert snap2["phase"] == "done" and snap2["total"] == 2 and snap2["done"] == 2
    assert snap2["failed"] == 0
    assert backend2.call_count == 2
    assert tagsdb.counts(conn)["tagged"] == 3
    rels = [call["messages"][1]["content"][0]["image_url"]["url"] for call in backend2.calls]
    assert len(set(rels)) == 2


def test_vlm_unavailable_with_server_manager_restarts_once_and_succeeds(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    index(conn, root)
    backend = FakeVlmBackend([VlmUnavailable("refused", "connection refused"), reply(category="food")])
    mgr = FakeServerManager(available=True)
    service = make_service(conn, root, backend, server_manager=mgr)
    snap = run_to_completion(service)
    assert snap["phase"] == "done" and snap["done"] == 1 and snap["failed"] == 0
    assert snap["error"] is None
    assert backend.call_count == 2
    assert mgr.ensure_calls == 2  # once before the loop, once as the restart attempt
    assert mgr.touches >= 2
    assert tagsdb.effective(conn, "DCIM\\Camera\\a.jpg")["category"] == "food"


def test_vlm_unavailable_with_server_manager_down_stops_before_any_request(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    noise_jpeg(root / "DCIM" / "Camera" / "b.jpg", seed=2)
    index(conn, root)
    backend = FakeVlmBackend([reply()])
    mgr = FakeServerManager(available=False, kind="port_busy", detail="port 8091 is already used by another process")
    service = make_service(conn, root, backend, server_manager=mgr)
    snap = run_to_completion(service)
    assert snap["phase"] == "failed" and snap["error"] == "model_unavailable"
    assert "port_busy" in snap["error_detail"]
    assert backend.call_count == 0
    assert mgr.ensure_calls == 1
    assert tagsdb.counts(conn)["untagged"] == 2
    assert all(r["status"] == "new" for r in conn.execute("SELECT status FROM media_file"))


def test_vlm_error_timeout_retried_once_then_failed_others_continue(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    noise_jpeg(root / "DCIM" / "Camera" / "b.jpg", seed=2)
    noise_jpeg(root / "DCIM" / "Camera" / "c.jpg", seed=3)
    index(conn, root)
    backend = FakeVlmBackend([
        VlmError("timeout", "request timed out"), VlmError("timeout", "request timed out"),   # a fails
        VlmError("http", "HTTP 500", status=500), reply(category="food"),                    # b retried ok
        reply(category="food"),                                                                # c ok
    ])
    history, events = history_recorder()
    service = TaggerService(conn, root, backend, history=history)
    snap = run_to_completion(service)

    assert snap["phase"] == "done" and snap["total"] == 3 and snap["done"] == 3
    assert snap["failed"] == 1 and snap["skipped"] == 0 and snap["error"] is None
    assert backend.call_count == 5
    row_a = tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")
    assert row_a["status"] == "failed" and row_a["reason"] == "timeout"
    assert tagsdb.analysis_for_sha(conn, row_a["sha256"])["error"] == "timeout"
    assert tagsdb.file_row(conn, "DCIM\\Camera\\b.jpg")["status"] == "analyzed"
    assert tagsdb.file_row(conn, "DCIM\\Camera\\c.jpg")["status"] == "analyzed"
    run = tagsdb.run_row(conn, snap["run_id"])
    assert run["state"] == "done" and run["done"] == 3 and run["failed"] == 1
    assert events[0]["summary"].endswith("· 1 failed")


def test_vlm_error_http_records_status_code(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    noise_jpeg(root / "DCIM" / "Camera" / "b.jpg", seed=2)
    index(conn, root)
    # 2 files: first -> http_500, second -> bad_response (each retried once)
    backend2 = FakeVlmBackend([
        VlmError("http", "HTTP 500", status=500), VlmError("http", "HTTP 500", status=500),
        VlmError("bad_response", "not json"), VlmError("bad_response", "not json"),
    ])
    service = make_service(conn, root, backend2)
    snap = run_to_completion(service)
    assert snap["failed"] == 2 and snap["done"] == 2
    assert backend2.call_count == 4
    row_a = tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")
    row_b = tagsdb.file_row(conn, "DCIM\\Camera\\b.jpg")
    assert row_a["reason"] == "http_500" and row_b["reason"] == "bad_response"
    assert tagsdb.analysis_for_sha(conn, row_a["sha256"])["error"] == "http_500"
    assert tagsdb.analysis_for_sha(conn, row_b["sha256"])["error"] == "bad_response"


def test_vlm_unavailable_after_restart_attempt_still_stops_run(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    noise_jpeg(root / "DCIM" / "Camera" / "b.jpg", seed=2)
    index(conn, root)
    backend = FakeVlmBackend([reply(), VlmUnavailable("refused", "gone"), VlmUnavailable("refused", "still gone")])
    mgr = FakeServerManager(available=True)
    service = make_service(conn, root, backend, server_manager=mgr)
    snap = run_to_completion(service)
    assert snap["phase"] == "failed" and snap["error_kind"] == "model_unavailable"
    assert snap["done"] == 1 and snap["failed"] == 0
    assert backend.call_count == 3  # item 1 ok, item 2 failed + one server-restart retry
    assert mgr.ensure_calls == 2
    assert tagsdb.file_row(conn, "DCIM\\Camera\\b.jpg")["status"] == "new"


# ---------------------------------------------------------------------------
# Cancel / pause / resume
# ---------------------------------------------------------------------------
def test_cancel_mid_run_finishes_in_flight_item_and_leaves_rest_new(conn, root):
    for i, name in enumerate(("a.jpg", "b.jpg", "c.jpg")):
        noise_jpeg(root / "DCIM" / "Camera" / name, seed=20 + i)
    index(conn, root)
    gate0 = threading.Event()
    backend = FakeVlmBackend([reply(), reply(), reply()], gates=[gate0, None, None])
    history, events = history_recorder()
    service = TaggerService(conn, root, backend, history=history)

    service.start("new")
    assert backend.wait_entered(1, timeout=5)
    assert service.snapshot()["current"] == "DCIM\\Camera\\a.jpg"
    assert service.cancel() is True
    assert service.snapshot()["cancel_requested"] is True
    # in-flight request still running -> the run is not idle yet
    assert service.wait_idle(0.05) is False
    gate0.set()
    assert service.wait_idle(5) is True
    snap = service.snapshot()

    assert snap["phase"] == "cancelled" and snap["total"] == 3 and snap["done"] == 1
    assert snap["failed"] == 0 and snap["skipped"] == 0 and snap["cancel_requested"] is True
    assert snap["error"] is None and snap["error_kind"] is None
    assert backend.call_count == 1  # second item never started
    run = tagsdb.run_row(conn, snap["run_id"])
    assert run["state"] == "cancelled" and run["finished"]
    assert run["done"] == 1 and run["cancelled"] == 2 and run["total"] == 3 and run["failed"] == 0
    statuses = {r["rel"]: r["status"] for r in conn.execute("SELECT rel, status FROM media_file")}
    assert statuses == {"DCIM\\Camera\\a.jpg": "analyzed", "DCIM\\Camera\\b.jpg": "new",
                        "DCIM\\Camera\\c.jpg": "new"}
    assert len(events) == 1
    assert events[0]["summary"].startswith("Tagging cancelled after 1 image (3 unique)")
    assert events[0]["detail"]["cancelled"] == 2 and events[0]["detail"]["state"] == "cancelled"

    # cancel is idempotent / inert once idle, and a new start resumes the remaining two
    assert service.cancel() is False
    backend2 = FakeVlmBackend([reply(category="food"), reply(category="food")])
    service2 = TaggerService(conn, root, backend2)
    snap2 = run_to_completion(service2)
    assert snap2["phase"] == "done" and snap2["total"] == 2 and snap2["done"] == 2
    assert snap2["failed"] == 0 and tagsdb.counts(conn)["tagged"] == 3


def test_cancel_mid_item_saves_in_flight_result(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    noise_jpeg(root / "DCIM" / "Camera" / "b.jpg", seed=2)
    index(conn, root)
    gate0 = threading.Event()
    backend = FakeVlmBackend([reply(category="food"), reply(category="food")], gates=[gate0, None])
    service = make_service(conn, root, backend)
    service.start("new")
    assert backend.wait_entered(1, timeout=5)
    service.cancel()
    gate0.set()
    assert service.wait_idle(5)
    # the in-flight item finished and was persisted; the queued one was never touched
    assert service.snapshot()["done"] == 1
    assert tagsdb.effective(conn, "DCIM\\Camera\\a.jpg")["status"] == "analyzed"
    assert tagsdb.file_row(conn, "DCIM\\Camera\\b.jpg")["status"] == "new"


def test_pause_blocks_progress_until_resume(conn, root):
    for i, name in enumerate(("a.jpg", "b.jpg", "c.jpg")):
        noise_jpeg(root / "DCIM" / "Camera" / name, seed=30 + i)
    index(conn, root)
    gates = [threading.Event(), threading.Event(), threading.Event()]
    backend = FakeVlmBackend([reply(), reply(), reply()], gates=gates)
    service = make_service(conn, root, backend)

    assert service.pause() is False and service.resume() is False  # idle -> no-op
    service.start("new")
    assert backend.wait_entered(1, timeout=5)
    assert service.pause() is True
    gates[0].set()
    time.sleep(0.05)  # one short check that no second call starts while paused
    assert backend.entered == 1
    snap = service.snapshot()
    assert snap["paused"] is True and snap["phase"] == "analyzing"
    assert snap["done"] == 1 and snap["total"] == 3
    assert snap["current"] == "DCIM\\Camera\\a.jpg"
    assert service.wait_idle(0.02) is False

    assert service.resume() is True
    assert backend.wait_entered(2, timeout=5)
    gates[1].set()
    assert backend.wait_entered(3, timeout=5)
    gates[2].set()
    assert service.wait_idle(5) is True
    snap = service.snapshot()
    assert snap["phase"] == "done" and snap["done"] == 3 and snap["failed"] == 0
    assert snap["paused"] is False
    assert backend.call_count == 3
    assert tagsdb.counts(conn)["tagged"] == 3


def test_pause_then_cancel_exits_pause_cleanly(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    noise_jpeg(root / "DCIM" / "Camera" / "b.jpg", seed=2)
    index(conn, root)
    gate0 = threading.Event()
    backend = FakeVlmBackend([reply(), reply()], gates=[gate0, None])
    service = make_service(conn, root, backend)
    service.start("new")
    assert backend.wait_entered(1, timeout=5)
    service.pause()
    gate0.set()
    time.sleep(0.05)
    assert backend.entered == 1 and service.snapshot()["paused"] is True
    service.cancel()
    assert service.wait_idle(5) is True
    snap = service.snapshot()
    assert snap["phase"] == "cancelled" and snap["done"] == 1 and snap["failed"] == 0
    assert snap["paused"] is False
    assert tagsdb.file_row(conn, "DCIM\\Camera\\b.jpg")["status"] == "new"


def test_shutdown_cancels_and_joins_worker(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    noise_jpeg(root / "DCIM" / "Camera" / "b.jpg", seed=2)
    index(conn, root)
    gate0 = threading.Event()
    backend = FakeVlmBackend([reply(), reply()], gates=[gate0, None])
    service = make_service(conn, root, backend)
    service.start("new")
    assert backend.wait_entered(1, timeout=5)
    assert service.shutdown(timeout=0.05) is False  # blocked in flight
    gate0.set()
    assert service.wait_idle(5) is True
    assert service.snapshot()["phase"] == "cancelled"


# ---------------------------------------------------------------------------
# Crash / interrupted runs
# ---------------------------------------------------------------------------
def test_constructor_marks_running_runs_interrupted_and_start_resumes_from_db(conn, root):
    for i, name in enumerate(("a.jpg", "b.jpg", "c.jpg")):
        noise_jpeg(root / "DCIM" / "Camera" / name, seed=40 + i)
    index(conn, root)
    # simulate a process killed after item 1: run row still 'running', one file analyzed
    stale_run = tagsdb.start_run(conn, model=DEFAULT_MODEL, prompt_version=PROMPT_VERSION,
                                 options_json='{"mode":"new"}', total=3)
    a_rel = "DCIM\\Camera\\a.jpg"
    a_sha = tagsdb.file_row(conn, a_rel)["sha256"]
    tagsdb.save_analysis(conn, a_sha, parse_analysis(reply(category="food")), model=DEFAULT_MODEL,
                         prompt_version=PROMPT_VERSION, input_px=640, elapsed_ms=900, status="ok")
    tagsdb.update_run(conn, stale_run, done=1)

    backend = FakeVlmBackend([reply(category="food"), reply(category="food")])
    service = TaggerService(conn, root, backend)
    interrupted = tagsdb.run_row(conn, stale_run)
    assert interrupted["state"] == "interrupted" and interrupted["finished"]
    assert interrupted["done"] == 1  # progress of the dead run is kept

    # idempotent: constructing another service leaves no 'running' rows and changes nothing
    TaggerService(conn, root, FakeVlmBackend())
    assert tagsdb.run_row(conn, stale_run)["state"] == "interrupted"
    assert conn.execute("SELECT COUNT(*) FROM tag_run WHERE state='running'").fetchone()[0] == 0

    snap = run_to_completion(service)
    assert snap["phase"] == "done" and snap["total"] == 2 and snap["done"] == 2
    assert backend.call_count == 2  # only the two remaining contents were analysed
    assert tagsdb.counts(conn)["tagged"] == 3
    run_ids = [r["id"] for r in conn.execute("SELECT id FROM tag_run ORDER BY id")]
    assert run_ids == [stale_run, snap["run_id"]]
    assert tagsdb.run_row(conn, snap["run_id"])["state"] == "done"


# ---------------------------------------------------------------------------
# Modes: single / reanalyze / failed
# ---------------------------------------------------------------------------
def test_single_mode_reanalyses_only_the_given_rel(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    noise_jpeg(root / "DCIM" / "Camera" / "b.jpg", seed=2)
    index(conn, root)
    first = make_service(conn, root, FakeVlmBackend([reply(category="food"), reply(category="food")]),
                         model="model-v1", prompt_version=1)
    run_to_completion(first)
    sha_a = tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["sha256"]
    sha_b = tagsdb.file_row(conn, "DCIM\\Camera\\b.jpg")["sha256"]
    assert tagsdb.analysis_for_sha(conn, sha_a)["category"] == "food"

    backend = FakeVlmBackend([reply(category="documents", tags=["ktp"], contains_text=True, text_kind="id")])
    service = make_service(conn, root, backend, model="model-v2", prompt_version=2)
    snap = run_to_completion(service, "single", rels=["DCIM\\Camera\\a.jpg"])
    assert snap["phase"] == "done" and snap["total"] == 1 and snap["files_total"] == 1
    assert snap["done"] == 1 and snap["failed"] == 0 and snap["mode"] == "single"
    assert backend.call_count == 1
    assert tagsdb.analysis_for_sha(conn, sha_a)["category"] == "documents"
    assert tagsdb.analysis_for_sha(conn, sha_a)["model"] == "model-v2"
    assert tagsdb.analysis_for_sha(conn, sha_a)["prompt_version"] == 2
    assert tagsdb.analysis_for_sha(conn, sha_b)["model"] == "model-v1"
    assert tagsdb.analysis_for_sha(conn, sha_b)["prompt_version"] == 1
    run = tagsdb.run_row(conn, snap["run_id"])
    assert json.loads(run["options_json"]) == {"mode": "single", "rels": ["DCIM\\Camera\\a.jpg"], "index": False}


def test_single_mode_validation_and_filtering(conn, root, monkeypatch):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    noise_jpeg(root / "DCIM" / "Camera" / "b.jpg", seed=2)
    small = root / "Pictures" / "small.jpg"
    small.parent.mkdir(parents=True)
    small.write_bytes(b"tiny" * 100)
    index(conn, root)
    backend = FakeVlmBackend([reply()])
    service = make_service(conn, root, backend)

    # argument validation stays in start() and raises immediately (no DB read)
    with pytest.raises(ValueError):
        service.start("single")
    with pytest.raises(ValueError):
        service.start("single", rels=["", "\\"])
    with pytest.raises(ValueError):
        service.start("bogus-mode")
    assert service.wait_idle(0) is True and service.snapshot()["phase"] == "idle"

    # L5: unknown rels are resolved on the WORKER thread and fail the run cleanly
    threads: list[str] = []
    real_file_row = tagsdb.file_row

    def recording_file_row(connection, rel):
        threads.append(threading.current_thread().name)
        return real_file_row(connection, rel)

    monkeypatch.setattr(tagger.tagsdb, "file_row", recording_file_row)
    history, events = history_recorder()
    service = TaggerService(conn, root, backend, history=history)
    service.start("single", rels=["DCIM\\Camera\\missing.jpg", "DCIM\\Camera\\a.jpg"])
    # start() returned without touching the DB: no file_row call from the caller's thread
    assert threads == []
    assert service.wait_idle(5) is True
    assert threads and all(name == "FileTransferManager-Tagger" for name in threads), threads
    snap = service.snapshot()
    assert snap["phase"] == "failed" and snap["error_kind"] == "unknown_rel"
    assert "DCIM\\Camera\\missing.jpg" in snap["error_detail"]
    assert snap["total"] == 0 and snap["done"] == 0 and backend.call_count == 0
    run = tagsdb.run_row(conn, snap["run_id"])
    assert run["state"] == "failed" and run["finished"] and run["done"] == 0
    assert len(events) == 1 and events[0]["detail"]["state"] == "failed"
    assert events[0]["detail"]["error"].startswith("unknown_rel")
    assert "unknown_rel" in events[0]["summary"]
    assert tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["status"] == "new"  # nothing analysed
    # a later run works (worker cleaned up after the failure)
    monkeypatch.setattr(tagger.tagsdb, "file_row", real_file_row)
    snap2 = run_to_completion(service, "single", rels=["DCIM\\Camera\\a.jpg"])
    assert snap2["phase"] == "done" and snap2["done"] == 1 and tagsdb.counts(conn)["tagged"] == 1

    # tag_skip and rule-skipped rows are dropped from a single queue -> nothing to do
    tagsdb.skip_file(conn, "DCIM\\Camera\\a.jpg")
    snap3 = run_to_completion(service, "single", rels=["DCIM\\Camera\\a.jpg", "Pictures\\small.jpg"])
    assert snap3["phase"] == "done" and snap3["total"] == 0 and snap3["done"] == 0
    assert backend.call_count == 1


def test_single_mode_groups_duplicate_rels_into_one_item(conn, root):
    a = noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    copy_file(a, root / "Pictures" / "copy.jpg")
    index(conn, root)
    backend = FakeVlmBackend([reply(category="food")])
    service = make_service(conn, root, backend)
    snap = run_to_completion(service, "single", rels=["DCIM\\Camera\\a.jpg", "Pictures\\copy.jpg"])
    assert snap["total"] == 1 and snap["files_total"] == 2 and backend.call_count == 1


def test_reanalyze_mode_requeues_all_eligible_content(conn, root):
    for i, name in enumerate(("a.jpg", "b.jpg", "c.jpg")):
        noise_jpeg(root / "DCIM" / "Camera" / name, seed=50 + i)
    index(conn, root)
    first = make_service(conn, root, FakeVlmBackend([reply(category="food")] * 3), model="model-v1", prompt_version=1)
    run_to_completion(first)
    assert all(tagsdb.effective(conn, r["rel"])["analysis_status"] == "ok"
               for r in conn.execute("SELECT rel FROM media_file"))

    backend = FakeVlmBackend([reply(category="nature", tags=["mountain"])] * 3)
    history, events = history_recorder()
    service = TaggerService(conn, root, backend, history=history, model="model-v2", prompt_version=2)
    snap = run_to_completion(service, "reanalyze")
    assert snap["phase"] == "done" and snap["mode"] == "reanalyze"
    assert snap["total"] == 3 and snap["files_total"] == 3 and snap["done"] == 3 and snap["failed"] == 0
    assert backend.call_count == 3
    for row in conn.execute("SELECT * FROM content_analysis"):
        assert row["status"] == "ok" and row["model"] == "model-v2" and row["prompt_version"] == 2
        assert row["category"] == "nature"
    assert json.loads(tagsdb.run_row(conn, snap["run_id"])["options_json"]) == {"mode": "reanalyze", "index": False}
    assert "Tagged 3 images (3 unique)" in events[0]["summary"]
    # a second reanalyze re-does all eligible content again (idempotent in effect)
    backend2 = FakeVlmBackend([reply(category="nature")] * 3)
    service2 = make_service(conn, root, backend2, model="model-v2", prompt_version=2)
    snap2 = run_to_completion(service2, "reanalyze")
    assert snap2["total"] == 3 and snap2["done"] == 3 and backend2.call_count == 3


def test_reanalyze_mode_covers_stale_rows_and_skips_tag_skip(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    noise_jpeg(root / "DCIM" / "Camera" / "b.jpg", seed=2)
    noise_jpeg(root / "DCIM" / "Camera" / "c.jpg", seed=3)
    index(conn, root)
    first = make_service(conn, root, FakeVlmBackend([reply(category="food")] * 3), model="m1", prompt_version=1)
    run_to_completion(first)
    tagsdb.skip_file(conn, "DCIM\\Camera\\c.jpg")
    assert tagsdb.mark_stale(conn, model="m1", prompt_version=1) == 3
    backend = FakeVlmBackend([reply(category="food")] * 2)
    service = make_service(conn, root, backend, model="m2", prompt_version=2)
    snap = run_to_completion(service, "reanalyze")
    assert snap["total"] == 2 and snap["files_total"] == 2 and backend.call_count == 2
    statuses = {r["rel"]: r["status"] for r in conn.execute("SELECT rel, status FROM media_file")}
    assert statuses["DCIM\\Camera\\c.jpg"] == "analyzed"  # tag_skip: not re-analysed
    sha_c = tagsdb.file_row(conn, "DCIM\\Camera\\c.jpg")["sha256"]
    assert tagsdb.analysis_for_sha(conn, sha_c)["status"] == "stale"
    assert tagsdb.analysis_for_sha(conn, sha_c)["model"] == "m1"
    # stale analysis still usable in the effective view until re-analysed
    assert tagsdb.effective(conn, "DCIM\\Camera\\c.jpg")["category"] == "food"


def test_reanalyze_cancel_leaves_old_analysis_usable_and_restart_requeues_all(conn, root):
    for i, name in enumerate(("a.jpg", "b.jpg", "c.jpg")):
        noise_jpeg(root / "DCIM" / "Camera" / name, seed=60 + i)
    index(conn, root)
    run_to_completion(make_service(conn, root, FakeVlmBackend([reply(category="food")] * 3), model="m1"))
    gate0 = threading.Event()
    backend = FakeVlmBackend([reply(category="nature")] * 3, gates=[gate0, None, None])
    service = make_service(conn, root, backend, model="m2", prompt_version=2)
    service.start("reanalyze")
    assert backend.wait_entered(1, timeout=5)
    service.cancel()
    gate0.set()
    assert service.wait_idle(5)
    snap = service.snapshot()
    assert snap["phase"] == "cancelled" and snap["done"] == 1 and snap["total"] == 3
    rows = {r["sha256"]: r for r in conn.execute("SELECT * FROM content_analysis")}
    assert len(rows) == 3
    assert sum(1 for r in rows.values() if r["model"] == "m2") == 1
    for r in rows.values():
        assert r["status"] == "ok" and r["category"] in ("food", "nature")
    # restart re-queues all eligible content (documented reanalyze semantics)
    backend2 = FakeVlmBackend([reply(category="nature")] * 3)
    snap2 = run_to_completion(make_service(conn, root, backend2, model="m2"), "reanalyze")
    assert snap2["total"] == 3 and backend2.call_count == 3


def test_failed_mode_retries_only_failed_contents(conn, root):
    for i, name in enumerate(("a.jpg", "b.jpg", "c.jpg")):
        noise_jpeg(root / "DCIM" / "Camera" / name, seed=70 + i)
    index(conn, root)
    # a ok; b fails twice (invalid_json); c ok
    backend = FakeVlmBackend([reply(category="food"), "nope", "nope again", reply(category="food")])
    first = make_service(conn, root, backend)
    snap = run_to_completion(first)
    assert snap["done"] == 3 and snap["failed"] == 1
    assert tagsdb.file_row(conn, "DCIM\\Camera\\b.jpg")["status"] == "failed"

    backend2 = FakeVlmBackend([reply(category="travel")])
    history, events = history_recorder()
    service = TaggerService(conn, root, backend2, history=history)
    snap2 = run_to_completion(service, "failed")
    assert snap2["phase"] == "done" and snap2["mode"] == "failed"
    assert snap2["total"] == 1 and snap2["files_total"] == 1 and snap2["done"] == 1
    assert snap2["failed"] == 0 and backend2.call_count == 1
    row_b = tagsdb.file_row(conn, "DCIM\\Camera\\b.jpg")
    assert row_b["status"] == "analyzed" and row_b["reason"] is None
    assert tagsdb.effective(conn, "DCIM\\Camera\\b.jpg")["category"] == "travel"
    assert tagsdb.counts(conn)["tagged"] == 3
    assert events[0]["summary"] == "Tagged 1 image (1 unique) · " + events[0]["summary"].split(" · ")[1] + " · 0 failed"
    # nothing failed any more -> empty queue
    snap3 = run_to_completion(service, "failed")
    assert snap3["total"] == 0


# ---------------------------------------------------------------------------
# Queue exclusions: tag_skip / trash / small
# ---------------------------------------------------------------------------
def test_queue_excludes_tag_skip_trash_and_small_files(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    noise_jpeg(root / "Android" / "media" / ".Trash" / "deleted.jpg", seed=2)
    noise_jpeg(root / "Pictures" / "skipped_by_user.jpg", seed=3)
    small = root / "Pictures" / "small.jpg"
    small.write_bytes(b"tiny bytes " * 50)  # < 16 KB
    stats = index(conn, root)
    assert stats.images == 4
    assert tagsdb.file_row(conn, "Android\\media\\.Trash\\deleted.jpg")["status"] == "skipped"
    assert tagsdb.file_row(conn, "Android\\media\\.Trash\\deleted.jpg")["reason"] == "trash_dir"
    assert tagsdb.file_row(conn, "Pictures\\small.jpg")["reason"] == "small"
    tagsdb.skip_file(conn, "Pictures\\skipped_by_user.jpg")

    backend = FakeVlmBackend([reply(category="food")])
    service = make_service(conn, root, backend)
    snap = run_to_completion(service)
    assert snap["total"] == 1 and snap["files_total"] == 1 and backend.call_count == 1
    statuses = {r["rel"]: (r["status"], r["reason"]) for r in conn.execute("SELECT rel, status, reason FROM media_file")}
    assert statuses["DCIM\\Camera\\a.jpg"] == ("analyzed", None)
    assert statuses["Android\\media\\.Trash\\deleted.jpg"] == ("skipped", "trash_dir")
    assert statuses["Pictures\\small.jpg"] == ("skipped", "small")
    # tag_skip leaves the file's status untouched and adds no analysis
    assert statuses["Pictures\\skipped_by_user.jpg"] == ("new", None)
    sha_skipped = tagsdb.file_row(conn, "Pictures\\skipped_by_user.jpg")["sha256"]
    assert tagsdb.analysis_for_sha(conn, sha_skipped) is None
    assert tagsdb.effective(conn, "Pictures\\skipped_by_user.jpg")["tag_skipped"] is True
    counts = tagsdb.counts(conn)
    assert counts["tagged"] == 1 and counts["tag_skip_count"] == 1 and counts["skipped"] == 2
    assert counts["untagged"] == 0


def test_sha_with_one_tag_skipped_twin_is_analysed_through_the_other_file(conn, root):
    a = noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    copy_file(a, root / "Pictures" / "dup.jpg")
    noise_jpeg(root / "DCIM" / "Camera" / "b.jpg", seed=2)
    index(conn, root)
    tagsdb.skip_file(conn, "Pictures\\dup.jpg")
    backend = FakeVlmBackend([reply(category="food"), reply(category="food")])
    service = make_service(conn, root, backend)
    snap = run_to_completion(service)
    assert snap["total"] == 2 and snap["files_total"] == 2  # dup.jpg not counted/queued
    assert backend.call_count == 2
    for rel in ("DCIM\\Camera\\a.jpg", "Pictures\\dup.jpg", "DCIM\\Camera\\b.jpg"):
        assert tagsdb.file_row(conn, rel)["status"] == "analyzed"
    assert tagsdb.effective(conn, "Pictures\\dup.jpg")["tag_skipped"] is True
    counts = tagsdb.counts(conn)
    assert counts["tagged"] == 2 and counts["tag_skip_count"] == 1 and counts["images"] == 3


# ---------------------------------------------------------------------------
# Path hint + user tags
# ---------------------------------------------------------------------------
def test_path_hint_refines_only_other(conn, root):
    noise_png(root / "DCIM" / "Screenshots" / "s_other.png", seed=1)
    noise_png(root / "DCIM" / "Screenshots" / "s_food.png", seed=2)
    noise_jpeg(root / "DCIM" / "Camera" / "c_other.jpg", seed=3)
    noise_jpeg(root / "Android" / "media" / "WhatsApp Images" / "w_other.jpg", seed=4)
    index(conn, root)
    backend = FakeVlmBackend([
        reply(category="other"), reply(category="food"),
        reply(category="other"), reply(category="other"),
    ])
    service = make_service(conn, root, backend)
    snap = run_to_completion(service)
    assert snap["done"] == 4 and snap["failed"] == 0
    assert tagsdb.effective(conn, "DCIM\\Screenshots\\s_other.png")["category"] == "screenshots"
    assert tagsdb.effective(conn, "DCIM\\Screenshots\\s_food.png")["category"] == "food"
    assert tagsdb.effective(conn, "DCIM\\Camera\\c_other.jpg")["category"] == "other"
    assert tagsdb.effective(conn, "Android\\media\\WhatsApp Images\\w_other.jpg")["category"] == "social"


def test_user_tags_and_category_override_survive_reanalysis(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    index(conn, root)
    rel = "DCIM\\Camera\\a.jpg"
    run_to_completion(make_service(conn, root, FakeVlmBackend([reply(category="food", tags=["nasi goreng", "plate of food"])]),
                                   model="m1"))
    tagsdb.set_user_tag(conn, rel, "favorite", kind="tag", op="add")
    tagsdb.set_user_tag(conn, rel, "plate of food", kind="tag", op="remove")
    tagsdb.set_user_tag(conn, rel, "travel", kind="category", op="add")

    backend = FakeVlmBackend([reply(category="food", tags=["rice", "lunch"])])
    service = make_service(conn, root, backend, model="m2", prompt_version=2)
    snap = run_to_completion(service, "single", rels=[rel])
    assert snap["phase"] == "done" and snap["done"] == 1
    row = conn.execute("SELECT * FROM content_analysis").fetchone()
    assert row["model"] == "m2" and row["tags_json"] == json.dumps(["rice", "lunch"])
    eff = tagsdb.effective(conn, rel)
    assert eff["category"] == "travel"          # user override wins
    assert eff["model_category"] == "food"
    assert eff["tags"] == ["rice", "lunch", "favorite"]
    assert "plate of food" not in eff["tags"]


# ---------------------------------------------------------------------------
# Progress snapshot determinism (injected monotonic)
# ---------------------------------------------------------------------------
def test_progress_snapshot_mid_run_is_counted_and_deterministic(conn, root):
    for i, name in enumerate(("a.jpg", "b.jpg", "c.jpg", "d.jpg", "e.jpg")):
        noise_jpeg(root / "DCIM" / "Camera" / name, seed=80 + i)
    index(conn, root)
    clock = Clock(100.0)
    gate2 = threading.Event()
    backend = FakeVlmBackend([reply()] * 5, gates=[None, gate2, None, None, None],
                             on_call=lambda: clock.advance(1.0))
    service = make_service(conn, root, backend, monotonic=clock)
    service.start("new")
    assert backend.wait_entered(2, timeout=5)

    mid = service.snapshot()
    assert mid["phase"] == "analyzing" and mid["mode"] == "new"
    assert mid["total"] == 5 and mid["files_total"] == 5
    assert mid["done"] == 1 and mid["failed"] == 0 and mid["skipped"] == 0
    assert mid["current"] == "DCIM\\Camera\\b.jpg"
    assert mid["rate_per_s"] == pytest.approx(1.0)
    assert mid["eta_s"] == pytest.approx(4.0)
    assert mid["elapsed_s"] == pytest.approx(1.0)
    assert mid["paused"] is False and mid["error"] is None

    gate2.set()
    assert service.wait_idle(5) is True
    final = service.snapshot()
    assert final["phase"] == "done" and final["done"] == 5 and final["current"] is None
    assert final["rate_per_s"] == pytest.approx(1.0)
    assert final["eta_s"] == 0.0
    assert final["elapsed_s"] == pytest.approx(5.0)
    assert service.wait_idle(0.01) is True


def test_rate_is_ema_of_last_ten_durations_and_eta_follows(conn, root):
    for i, name in enumerate(("a.jpg", "b.jpg", "c.jpg")):
        noise_jpeg(root / "DCIM" / "Camera" / name, seed=90 + i)
    index(conn, root)
    clock = Clock(0.0)
    durations = [1.0, 2.0, 1.0]
    counter = {"n": 0}

    def on_call():
        clock.advance(durations[counter["n"]])
        counter["n"] += 1

    backend = FakeVlmBackend([reply()] * 3, on_call=on_call)
    service = make_service(conn, root, backend, monotonic=clock)
    snap = run_to_completion(service)
    alpha = 2.0 / (RATE_WINDOW + 1)
    ema = 1.0
    ema = alpha * 2.0 + (1 - alpha) * ema
    ema = alpha * 1.0 + (1 - alpha) * ema
    assert snap["rate_per_s"] == pytest.approx(1.0 / ema, rel=1e-9)
    assert snap["eta_s"] == 0.0
    assert snap["elapsed_s"] == pytest.approx(4.0)


def test_rate_window_is_last_ten_durations(conn, root):
    for i in range(12):
        noise_jpeg(root / "DCIM" / "Camera" / f"img{i:02d}.jpg", seed=100 + i)
    index(conn, root)
    clock = Clock(0.0)
    counter = {"n": 0}

    def on_call():
        # first two items slow (5 s), the rest 1 s
        clock.advance(5.0 if counter["n"] < 2 else 1.0)
        counter["n"] += 1

    service = make_service(conn, root, FakeVlmBackend([reply()] * 12, on_call=on_call), monotonic=clock)
    snap = run_to_completion(service)
    alpha = 2.0 / (RATE_WINDOW + 1)
    ema = 5.0
    for value in [5.0] + [1.0] * 10:
        ema = alpha * value + (1 - alpha) * ema
    assert snap["rate_per_s"] == pytest.approx(1.0 / ema, rel=1e-9)
    assert snap["done"] == 12 and snap["elapsed_s"] == pytest.approx(20.0)
    # the EMA weight converges well below the slow-start rate
    assert snap["rate_per_s"] > 0.5


# ---------------------------------------------------------------------------
# Index step
# ---------------------------------------------------------------------------
def test_index_step_phase_progress_bytes_and_kwargs(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    noise_png(root / "DCIM" / "Screenshots" / "s.png", seed=2)
    calls: list[dict] = []
    holder: dict = {}

    def fake_indexer(conn_arg, dest_dir, *, progress=None, cancel=None, **kwargs):
        calls.append({"conn": conn_arg, "dest": str(dest_dir), "progress": progress, "cancel": cancel, "kwargs": kwargs})
        stats = index_dest(conn_arg, dest_dir, **kwargs)
        holder["stats"] = stats
        return stats

    backend = FakeVlmBackend([reply(category="food"), reply(category="screenshots")])
    clock = Clock(10.0)
    history, events = history_recorder()
    service = TaggerService(conn, root, backend, history=history, monotonic=clock,
                            indexer=fake_indexer, index_kwargs={"skip_small_kb": 1})
    snap = run_to_completion(service, "new", index=True)

    assert snap["phase"] == "done" and snap["done"] == 2 and snap["total"] == 2
    assert len(calls) == 1
    assert calls[0]["conn"] is conn and calls[0]["dest"] == str(root)
    assert callable(calls[0]["progress"])
    assert isinstance(calls[0]["cancel"], threading.Event)
    assert calls[0]["kwargs"] == {"skip_small_kb": 1}
    stats = holder["stats"]
    assert stats.bytes_read > 0 and stats.images == 2
    assert snap["bytes_read"] == stats.bytes_read
    assert snap["index_done"] == 2 and snap["index_total"] == 2
    run = tagsdb.run_row(conn, snap["run_id"])
    assert run["bytes_read"] == stats.bytes_read
    assert json.loads(run["options_json"]) == {"mode": "new", "index": True}


def test_index_step_snapshot_shows_indexing_phase_with_counted_progress(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    noise_jpeg(root / "DCIM" / "Camera" / "b.jpg", seed=2)
    noise_jpeg(root / "DCIM" / "Camera" / "c.jpg", seed=3)
    observed: list[dict] = []
    service_holder: dict = {}

    def fake_indexer(conn_arg, dest_dir, *, progress=None, cancel=None, **kwargs):
        progress(1, 3)
        observed.append(service_holder["svc"].snapshot())
        progress(2, 3)
        observed.append(service_holder["svc"].snapshot())
        stats = index_dest(conn_arg, dest_dir, progress=progress, cancel=cancel, **kwargs)
        return stats

    backend = FakeVlmBackend([reply()] * 3)
    service = TaggerService(conn, root, backend, indexer=fake_indexer)
    service_holder["svc"] = service
    snap = run_to_completion(service, "new", index=True)
    assert snap["phase"] == "done" and snap["done"] == 3
    assert len(observed) == 2
    first = observed[0]
    assert first["phase"] == "indexing"
    assert first["index_done"] == 1 and first["index_total"] == 3
    assert first["done"] == 0 and first["total"] == 0  # analysis counters not started yet
    assert observed[1]["phase"] == "indexing" and observed[1]["index_done"] == 2


def test_cancel_during_indexing_finishes_cancelled_without_analysing(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    service_holder: dict = {}
    seen_cancel: list[bool] = []

    def fake_indexer(conn_arg, dest_dir, *, progress=None, cancel=None, **kwargs):
        progress(0, 5)
        service_holder["svc"].cancel()
        seen_cancel.append(bool(cancel.is_set()))
        return IndexStats(images=5, bytes_read=0)

    backend = FakeVlmBackend([reply()])
    history, events = history_recorder()
    service = TaggerService(conn, root, backend, history=history, indexer=fake_indexer)
    service_holder["svc"] = service
    snap = run_to_completion(service, "new", index=True)
    assert seen_cancel == [True]  # the cancel Event handed to the indexer is set by cancel()
    assert snap["phase"] == "cancelled" and snap["done"] == 0 and snap["total"] == 0
    assert backend.call_count == 0
    run = tagsdb.run_row(conn, snap["run_id"])
    assert run["state"] == "cancelled"
    assert events[0]["detail"]["state"] == "cancelled"


# ---------------------------------------------------------------------------
# Prefetch / injected preview_fn
# ---------------------------------------------------------------------------
def test_injected_preview_fn_is_used_and_prefetches_ahead(conn, root):
    for i, name in enumerate(("a.jpg", "b.jpg", "c.jpg")):
        noise_jpeg(root / "DCIM" / "Camera" / name, seed=110 + i)
    index(conn, root)
    preview_calls: list[str] = []
    all_previews_built = threading.Event()

    def preview_fn(path, max_px):
        preview_calls.append(path)
        assert max_px == 640
        result = make_preview(path, max_px)
        if len(preview_calls) >= 3:
            all_previews_built.set()
        return result

    gate0 = threading.Event()
    backend = FakeVlmBackend([reply(), reply(), reply()], gates=[gate0, None, None])
    service = make_service(conn, root, backend, preview_fn=preview_fn)
    service.start("new")
    assert backend.wait_entered(1, timeout=5)
    # while item 1 is still generating, the prefetch thread already built the next previews
    assert all_previews_built.wait(5), f"prefetch did not run ahead: {preview_calls}"
    gate0.set()
    assert service.wait_idle(5) is True
    snap = service.snapshot()
    assert snap["phase"] == "done" and snap["done"] == 3 and snap["failed"] == 0
    assert len(preview_calls) == 3 and len(set(preview_calls)) == 3
    assert backend.call_count == 3


def test_preview_fn_blocking_on_event_is_respected(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    index(conn, root)
    entered = threading.Event()
    release = threading.Event()

    def preview_fn(path, max_px):
        entered.set()
        assert release.wait(5)
        return make_preview(path, max_px)

    backend = FakeVlmBackend([reply(category="food")])
    service = make_service(conn, root, backend, preview_fn=preview_fn)
    service.start("new")
    assert entered.wait(5)
    time.sleep(0.02)
    assert backend.call_count == 0  # nothing is sent before the preview exists
    release.set()
    assert service.wait_idle(5) is True
    assert service.snapshot()["done"] == 1
    assert backend.call_count == 1


def test_preview_fn_unexpected_exception_is_treated_as_undecodable(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)

    def boom(path, max_px):
        raise OSError("sharing violation")

    service = make_service(conn, root, FakeVlmBackend([reply()]), preview_fn=boom, indexer=index_dest)
    # index normally first (the injected preview_fn is only for the analysis phase)
    index(conn, root)
    snap = run_to_completion(service)
    assert snap["skipped"] == 1 and snap["failed"] == 0
    assert tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["status"] == "skipped"
    assert tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["reason"] == "invalid_image"


# ---------------------------------------------------------------------------
# Guards / misc
# ---------------------------------------------------------------------------
def test_start_guards_and_sync_mode(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    noise_jpeg(root / "DCIM" / "Camera" / "b.jpg", seed=2)
    index(conn, root)
    gate0 = threading.Event()
    backend = FakeVlmBackend([reply(), reply()] + [reply()] * 5, gates=[gate0, None])
    service = make_service(conn, root, backend)
    service.start("new")
    assert backend.wait_entered(1, timeout=5)
    with pytest.raises(RuntimeError):
        service.start("new")
    gate0.set()
    assert service.wait_idle(5)

    # async_=False runs the whole job inline on the caller's thread
    noise_jpeg(root / "DCIM" / "Camera" / "c.jpg", seed=3)
    index(conn, root)
    backend2 = FakeVlmBackend([reply(category="food")])
    sync_service = make_service(conn, root, backend2)
    sync_service.start("new", async_=False)
    snap = sync_service.snapshot()
    assert snap["phase"] == "done" and snap["done"] == 1
    assert sync_service.wait_idle(0) is True
    assert backend2.call_count == 1


def test_empty_mirror_run_is_done_with_zero_items(conn, root):
    history, events = history_recorder()
    service = TaggerService(conn, root, FakeVlmBackend(), history=history)
    snap = run_to_completion(service)
    assert snap["phase"] == "done" and snap["total"] == 0 and snap["files_total"] == 0
    assert snap["done"] == 0 and snap["eta_s"] is None and snap["rate_per_s"] == 0.0
    assert events[0]["summary"].startswith("Tagged 0 images (0 unique)")
    run = tagsdb.run_row(conn, snap["run_id"])
    assert run["state"] == "done" and run["total"] == 0


def test_missing_sha_file_fails_with_missing_sha(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    index(conn, root)
    rel = "DCIM\\Camera\\a.jpg"
    tagsdb.upsert_file(conn, rel, size=1, mtime=1.0, ext="jpg", status="new", sha256=None)
    backend = FakeVlmBackend([reply()])
    service = make_service(conn, root, backend)
    snap = run_to_completion(service)
    assert snap["total"] == 1 and snap["done"] == 1 and snap["failed"] == 1
    assert backend.call_count == 0
    row = tagsdb.file_row(conn, rel)
    assert row["status"] == "failed" and row["reason"] == "missing_sha"


def test_db_locked_in_constructor_raises_clear_error(tmp_path):
    db_path = tmp_path / "tags.db"
    conn = tagsdb.connect(db_path)
    conn.execute("PRAGMA busy_timeout=0")
    other = sqlite3.connect(str(db_path))
    other.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(FileTransferManagerError) as info:
            TaggerService(conn, tmp_path, FakeVlmBackend())
        assert info.value.code == "db_locked"
        assert "locked" in str(info.value)
    finally:
        other.rollback()
        other.close()
    service = TaggerService(conn, tmp_path, FakeVlmBackend())
    assert service.snapshot()["phase"] == "idle"
    conn.close()


def test_db_locked_mid_run_fails_cleanly_and_resumes(conn, root, tmp_path):
    for i, name in enumerate(("a.jpg", "b.jpg")):
        noise_jpeg(root / "DCIM" / "Camera" / name, seed=120 + i)
    index(conn, root)
    conn.execute("PRAGMA busy_timeout=0")
    gate0 = threading.Event()
    backend = FakeVlmBackend([reply(), reply()], gates=[gate0, None])
    history, events = history_recorder()
    service = TaggerService(conn, root, backend, history=history)
    service.start("new")
    assert backend.wait_entered(1, timeout=5)

    db_path = tmp_path / "tags.db"
    other = sqlite3.connect(str(db_path))
    other.execute("BEGIN IMMEDIATE")  # another writer holds the lock while item 1 completes
    try:
        gate0.set()
        assert service.wait_idle(10) is True
    finally:
        other.rollback()
        other.close()

    snap = service.snapshot()
    assert snap["phase"] == "failed" and snap["error_kind"] == "db_locked"
    assert snap["error"] == "tags database is locked"
    assert snap["done"] == 0 and snap["failed"] == 0  # the item was never committed
    assert backend.call_count == 1
    statuses = {r["rel"]: r["status"] for r in conn.execute("SELECT rel, status FROM media_file")}
    assert statuses == {"DCIM\\Camera\\a.jpg": "new", "DCIM\\Camera\\b.jpg": "new"}
    assert conn.execute("SELECT COUNT(*) FROM content_analysis").fetchone()[0] == 0
    assert len(events) == 1 and events[0]["detail"]["state"] == "failed"
    # the run row could not be finished while locked -> still 'running' until the next startup
    run_row = tagsdb.run_row(conn, snap["run_id"])
    assert run_row["state"] == "running"

    backend2 = FakeVlmBackend([reply(category="food"), reply(category="food")])
    service2 = TaggerService(conn, root, backend2)
    assert tagsdb.run_row(conn, snap["run_id"])["state"] == "interrupted"
    snap2 = run_to_completion(service2)
    assert snap2["phase"] == "done" and snap2["total"] == 2 and snap2["done"] == 2 and snap2["failed"] == 0
    assert tagsdb.counts(conn)["tagged"] == 2


def test_never_fabricates_analysis_for_unexpected_backend_exception(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    noise_jpeg(root / "DCIM" / "Camera" / "b.jpg", seed=2)
    index(conn, root)
    backend = FakeVlmBackend([RuntimeError("boom"), reply(category="food")])
    service = make_service(conn, root, backend)
    snap = run_to_completion(service)
    assert snap["phase"] == "done" and snap["done"] == 2 and snap["failed"] == 1
    row_a = tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")
    assert row_a["status"] == "failed" and row_a["reason"] == "error_RuntimeError"
    assert tagsdb.effective(conn, "DCIM\\Camera\\b.jpg")["category"] == "food"


def test_history_hook_exception_does_not_break_run(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    index(conn, root)

    def bad_history(kind, summary, detail):
        raise RuntimeError("history db down")

    service = TaggerService(conn, root, FakeVlmBackend([reply()]), history=bad_history)
    snap = run_to_completion(service)
    assert snap["phase"] == "done" and snap["done"] == 1
    assert service.snapshot()["error"] is None


def test_on_item_callback_exception_does_not_break_run(conn, root):
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    noise_jpeg(root / "DCIM" / "Camera" / "b.jpg", seed=2)
    index(conn, root)

    def bad_cb(event):
        raise RuntimeError("ui gone")

    service = TaggerService(conn, root, FakeVlmBackend([reply(), reply()]), on_item=bad_cb)
    snap = run_to_completion(service)
    assert snap["phase"] == "done" and snap["done"] == 2


# ---------------------------------------------------------------------------
# Review round 1: finish/start atomicity (M2), cancel during ensure_running (L2),
# best-effort progress writes + no run_id=None history (L6)
# ---------------------------------------------------------------------------
def _tagger_thread_names() -> list[str]:
    return [t.name for t in threading.enumerate() if t.name.startswith("FileTransferManager-Tagger")]


def _wait_no_tagger_threads(timeout: float = 2.0) -> list[str]:
    """Bounded wait for worker/prefetch threads to exit (they return right after _idle.set())."""
    deadline = time.monotonic() + timeout
    while True:
        names = _tagger_thread_names()
        if not names or time.monotonic() >= deadline:
            return names
        time.sleep(0.01)


class GatedIdle:
    """Event stand-in whose next set() blocks until released (simulates preemption inside
    TaggerService._finish right when it publishes the idle state)."""

    def __init__(self):
        self._ev = threading.Event()
        self._ev.set()
        self.entered = threading.Event()
        self.release = threading.Event()
        self._armed = False
        self._lock = threading.Lock()

    def arm(self):
        with self._lock:
            self._armed = True

    def set(self):
        with self._lock:
            block = self._armed
            self._armed = False
        if block:
            self.entered.set()
            self.release.wait(10)
        self._ev.set()

    def clear(self):
        self._ev.clear()

    def is_set(self):
        return self._ev.is_set()

    def wait(self, timeout=None):
        return self._ev.wait(timeout)


def test_finish_is_atomic_with_start(conn, root):
    """M2: while worker 1 is publishing its finished state (inside the lock, _worker cleared +
    _idle set atomically), a concurrent start() must be rejected — never accepted while the
    old _idle.set() is still pending (which would make wait_idle() lie about run 2)."""
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    noise_jpeg(root / "DCIM" / "Camera" / "b.jpg", seed=2)
    index(conn, root)
    backend1 = FakeVlmBackend([reply()])
    service = make_service(conn, root, backend1)
    gated = GatedIdle()
    service._idle = gated
    gated.arm()
    service.start("single", rels=["DCIM\\Camera\\a.jpg"])
    assert gated.entered.wait(5), "run 1 never reached the idle publication point"
    # run 1 is inside _finish, holding _lock between `_worker = None` and the pending set()
    backend2 = FakeVlmBackend([reply()])
    service.backend = backend2
    with pytest.raises(RuntimeError):
        service.start("single", rels=["DCIM\\Camera\\b.jpg"])  # rejected, not accepted
    assert backend2.call_count == 0
    gated.release.set()  # the pending set() from run 1 now lands
    assert service.wait_idle(5) is True
    assert service.snapshot()["phase"] == "done" and service.snapshot()["done"] == 1
    assert service._worker is None and service._idle.is_set()
    # only after run 1 fully finished may a new run start; wait_idle tracks the new run only
    gate = threading.Event()
    backend2.gates = [gate]
    service.start("single", rels=["DCIM\\Camera\\b.jpg"])
    assert backend2.wait_entered(1, timeout=5)
    assert service.snapshot()["phase"] == "analyzing" and service.snapshot()["done"] == 0
    assert service.wait_idle(0) is False  # NOT idle while run 2 is in flight
    gate.set()
    assert service.wait_idle(5) is True
    snap = service.snapshot()
    assert snap["phase"] == "done" and snap["done"] == 1 and backend2.call_count == 1
    assert service._worker is None and service._idle.is_set()
    # no tagger threads left once the run is really over -> safe to close the connection
    assert _wait_no_tagger_threads() == []
    conn.close()


def test_finish_clears_worker_and_sets_idle_under_one_lock(conn, root):
    """M2 structural check: after a normal run finishes (wait_idle True) the state is
    consistent: no worker object, idle set, phase final."""
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    index(conn, root)
    service = make_service(conn, root, FakeVlmBackend([reply()]))
    snap = run_to_completion(service)
    assert snap["phase"] == "done"
    assert service._worker is None
    assert service._idle.is_set()
    assert _wait_no_tagger_threads() == []


class SlowEnsureManager:
    """ServerManager stand-in whose ensure_running() blocks on Events (reviewer L2 probe)."""

    def __init__(self, raise_exc=True):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.raise_exc = raise_exc
        self.ensure_calls = 0
        self.touches = 0

    def ensure_running(self):
        self.ensure_calls += 1
        self.entered.set()
        self.release.wait(10)
        if self.raise_exc:
            raise VlmUnavailable("start_timeout", "llama-server not healthy")
        return {"running": True}

    def touch(self):
        self.touches += 1


@pytest.mark.parametrize("raise_exc", [True, False])
def test_cancel_during_blocking_ensure_running_ends_cancelled(conn, root, raise_exc):
    """L2: cancel() while ensure_running() is blocking -> cancelled (not model_unavailable)
    once ensure returns/raises; items stay new."""
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    noise_jpeg(root / "DCIM" / "Camera" / "b.jpg", seed=2)
    index(conn, root)
    mgr = SlowEnsureManager(raise_exc=raise_exc)
    backend = FakeVlmBackend([reply()])
    history, events = history_recorder()
    service = TaggerService(conn, root, backend, server_manager=mgr, history=history)
    service.start("new")
    assert mgr.entered.wait(5)
    assert service.cancel() is True
    # the worker is stuck inside ensure_running(): not idle yet
    assert service.wait_idle(0.05) is False
    mgr.release.set()
    assert service.wait_idle(5) is True
    snap = service.snapshot()
    assert snap["phase"] == "cancelled"
    assert snap["error"] is None and snap["error_kind"] is None
    assert snap["cancel_requested"] is True
    assert snap["total"] == 2 and snap["done"] == 0 and snap["failed"] == 0
    assert backend.call_count == 0
    run = tagsdb.run_row(conn, snap["run_id"])
    assert run["state"] == "cancelled" and run["cancelled"] == 2
    assert all(r["status"] == "new" for r in conn.execute("SELECT status FROM media_file"))
    assert events[0]["detail"]["state"] == "cancelled"
    # a new run then completes normally
    backend2 = FakeVlmBackend([reply()] * 2)
    mgr2 = SlowEnsureManager(raise_exc=False)
    mgr2.release.set()
    service2 = TaggerService(conn, root, backend2, server_manager=mgr2)
    snap2 = run_to_completion(service2)
    assert snap2["phase"] == "done" and snap2["done"] == 2 and snap2["failed"] == 0


def test_progress_write_lock_is_best_effort(conn, root, monkeypatch):
    """L6: a locked database on a per-item update_run is logged and skipped; the item whose
    analysis committed stays analysed and the run still finishes 'done'."""
    for i, name in enumerate(("a.jpg", "b.jpg", "c.jpg")):
        noise_jpeg(root / "DCIM" / "Camera" / name, seed=130 + i)
    index(conn, root)
    real_update_run = tagsdb.update_run
    calls = {"failed": 0, "total": 0}

    def flaky_update_run(connection, run_id, **fields):
        calls["total"] += 1
        # only the per-item progress writes (done/failed/skipped) — not the total/bytes_read
        # updates nor the final update in _finish (which also passes cancelled/total)
        per_item = "done" in fields and "cancelled" not in fields and "total" not in fields
        if per_item and calls["failed"] < 2:  # the first two per-item progress writes hit a lock
            calls["failed"] += 1
            raise sqlite3.OperationalError("database is locked")
        return real_update_run(connection, run_id, **fields)

    monkeypatch.setattr(tagger.tagsdb, "update_run", flaky_update_run)
    history, events = history_recorder()
    backend = FakeVlmBackend([reply(category="food")] * 3)
    service = TaggerService(conn, root, backend, history=history)
    snap = run_to_completion(service)

    assert snap["phase"] == "done" and snap["done"] == 3 and snap["failed"] == 0
    assert snap["error"] is None and snap["error_kind"] is None
    assert backend.call_count == 3
    assert calls["failed"] == 2  # two per-item progress writes hit the lock and were skipped
    assert calls["total"] == 5   # 1 total update + 3 per-item progress writes + 1 finish update
    assert tagsdb.counts(conn)["tagged"] == 3
    run = tagsdb.run_row(conn, snap["run_id"])
    assert run["state"] == "done" and run["done"] == 3 and run["failed"] == 0
    assert events[0]["detail"]["state"] == "done" and events[0]["detail"]["ok"] == 3


def test_start_run_lock_failure_fails_cleanly_without_history(conn, root, tmp_path):
    """L6: a lock hit before the run row exists (mark_interrupted / start_run) fails the run
    with db_locked and records NO history row with run_id None."""
    noise_jpeg(root / "DCIM" / "Camera" / "a.jpg", seed=1)
    index(conn, root)
    service = make_service(conn, root, FakeVlmBackend([reply()]))
    history, events = history_recorder()
    service.history = history
    conn.execute("PRAGMA busy_timeout=0")
    db_path = tmp_path / "tags.db"
    other = sqlite3.connect(str(db_path))
    other.execute("BEGIN IMMEDIATE")
    try:
        service.start("new")
        assert service.wait_idle(10) is True
    finally:
        other.rollback()
        other.close()
    snap = service.snapshot()
    assert snap["phase"] == "failed" and snap["error_kind"] == "db_locked"
    assert snap["run_id"] is None and snap["total"] == 0 and snap["done"] == 0
    assert events == []  # no history row for a run that never got a tag_run row
    assert conn.execute("SELECT COUNT(*) FROM tag_run").fetchone()[0] == 0
    assert tagsdb.file_row(conn, "DCIM\\Camera\\a.jpg")["status"] == "new"
    # after the lock is gone a fresh run works and records its history
    backend2 = FakeVlmBackend([reply(category="food")])
    service.backend = backend2
    snap2 = run_to_completion(service)
    assert snap2["phase"] == "done" and snap2["done"] == 1
    assert len(events) == 1 and events[0]["detail"]["run_id"] == snap2["run_id"]


def test_module_reexports_and_constants():
    assert tagger.REPAIR_PROMPT.startswith("Your previous reply was not valid JSON.")
    for name in ("REPAIR_PROMPT", "TaggerService", "MODES", "PHASES", "RATE_WINDOW", "DEFAULT_MODEL"):
        assert name in tagger.__all__
    assert set(tagger.MODES) == {"new", "reanalyze", "failed", "single"}
    assert set(tagger.PHASES) == {"idle", "indexing", "analyzing", "done", "cancelled", "failed"}
    assert all(key in CATEGORY_KEYS for key in CATEGORY_KEYS)

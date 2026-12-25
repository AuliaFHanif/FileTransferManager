"""Live model test for stages T4/T5 (marker ``model``): real llama-server + Qwen3-VL-4B-It on
three real images copied read-only from the PC mirror into ``tmp_path``.

Run with:
    QT_QPA_PLATFORM=offscreen .venv/Scripts/python.exe -m pytest tests/test_tagging_model.py -q -m model -s

The test skips cleanly (``pytest.skip`` with the reason) when llama-server.exe / model files
are missing, when free GPU memory is below 4,900 MiB (e.g. the text server on port 11434 holds
it — that server is never touched) or when ports 8091 and 8092 are both in use. It spawns its
own server through ``ServerManager`` on a free port and always stops it in ``finally``.
"""
from __future__ import annotations

import shutil
import time
from pathlib import Path

import pytest

from filetransfermanager.core import tagsdb
from filetransfermanager.core.taxonomy import CATEGORY_KEYS, PROMPT_VERSION, build_messages, parse_analysis
from filetransfermanager.services import tagger, vision
from filetransfermanager.services.tagger import TaggerService
from filetransfermanager.services.vision import (
    LlamaServerBackend,
    ServerManager,
    data_uri,
    make_preview,
)

pytestmark = pytest.mark.model

SERVER_EXE = Path(r"C:\Users\fhani\llama-cuda\llama-server.exe")
MODEL_DIR = Path(r"C:\models\vision\qwen3vl-4b")
MODEL_PATH = MODEL_DIR / "model.gguf"
MMPROJ_PATH = MODEL_DIR / "mmproj.gguf"
MIRROR = Path(r"D:\Synology-Filtered\A34 milik Farhan")
MIN_FREE_VRAM_MIB = 4900.0
MODEL_NAME = "qwen3-vl-4b-instruct"
CANDIDATE_PORTS = (8091, 8092)
RUN_TIMEOUT_S = 300.0

# (mirror rel with forward slashes, rel under the tmp image root)
SAMPLES: tuple[tuple[str, str], ...] = (
    ("DCIM/Camera/20200908_081842.jpg", "DCIM\\Camera\\20200908_081842.jpg"),
    ("DCIM/Screenshots/20201017_223850.jpg", "DCIM\\Screenshots\\20201017_223850.jpg"),
    ("Android/media/com.whatsapp/WhatsApp/Media/WhatsApp Documents/Sent/KTP Farhan 1.jpg",
     "Android\\media\\com.whatsapp\\WhatsApp\\Media\\WhatsApp Documents\\Sent\\KTP Farhan 1.jpg"),
)


def _skip_reason() -> str | None:
    missing = [str(p) for p in (SERVER_EXE, MODEL_PATH, MMPROJ_PATH) if not p.is_file()]
    if missing:
        return "live model test needs the local vision runtime; missing: " + ", ".join(missing)
    free = vision.default_vram_probe()
    if free is not None and free < MIN_FREE_VRAM_MIB:
        return (f"free VRAM {free:.0f} MiB < required {MIN_FREE_VRAM_MIB:.0f} MiB — close other GPU apps "
                "(e.g. the LLM text server on port 11434); it is never touched by this test")
    absent = [str(MIRROR / rel) for rel, _ in SAMPLES if not (MIRROR / rel).is_file()]
    if absent:
        return "mirror sample(s) missing: " + ", ".join(absent)
    return None


def _pick_port() -> int | None:
    for port in CANDIDATE_PORTS:
        if vision.port_free(port):
            return port
    return None


def _wait_port_free(port: int, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if vision.port_free(port):
            return True
        time.sleep(0.2)
    return vision.port_free(port)


def test_live_qwen3vl_tags_three_real_images(tmp_path):
    reason = _skip_reason()
    if reason:
        pytest.skip(reason)
    port = _pick_port()
    if port is None:
        pytest.skip("ports 8091 and 8092 are both in use by other processes")
    free_vram = vision.default_vram_probe()

    images_dir = tmp_path / "images"
    expected_rels: list[str] = []
    for mirror_rel, rel in SAMPLES:
        dst = images_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(MIRROR / mirror_rel, dst)  # read-only copy from the mirror
        expected_rels.append(rel)
        assert dst.stat().st_size > 16 * 1024

    conn = tagsdb.connect(tmp_path / "tags.db")
    log_path = tmp_path / "logs" / "vlm-server.log"
    pid_path = tmp_path / "vlm-server.pid"
    manager = ServerManager(
        str(SERVER_EXE), str(MODEL_PATH), str(MMPROJ_PATH), port=port, ngl=99, ctx=4096,
        host="127.0.0.1", log_path=str(log_path), pid_path=str(pid_path),
        idle_unload_s=600, min_free_vram_mib=MIN_FREE_VRAM_MIB, start_timeout_s=180,
    )
    backend = LlamaServerBackend(f"http://127.0.0.1:{port}", timeout_s=120)
    history_rows: list[tuple] = []
    service = TaggerService(
        conn, images_dir, backend, server_manager=manager, model=MODEL_NAME,
        history=lambda kind, summary, detail: history_rows.append((kind, summary, detail)),
    )
    started = time.monotonic()
    try:
        service.start("new", index=True)
        assert service.wait_idle(RUN_TIMEOUT_S), (
            f"live tagging run did not finish within {RUN_TIMEOUT_S:.0f} s: {service.snapshot()}"
        )
        wall_s = time.monotonic() - started
        snap = service.snapshot()
        print(f"LIVE snapshot: {snap} wall_s={wall_s:.2f} free_vram_before={free_vram}")
        assert snap["phase"] == "done", snap
        assert snap["total"] == 3 and snap["done"] == 3, snap
        assert snap["failed"] == 0 and snap["skipped"] == 0, snap
        assert snap["error"] is None and snap["error_kind"] is None

        counts = tagsdb.counts(conn)
        assert counts["tagged"] == 3 and counts["untagged"] == 0, counts
        for rel in expected_rels:
            eff = tagsdb.effective(conn, rel)
            assert eff is not None, rel
            assert eff["status"] == "analyzed", (rel, eff)
            assert eff["analysis_status"] == "ok", (rel, eff)
            assert eff["category"] in CATEGORY_KEYS, (rel, eff["category"])
            assert eff["tags"], (rel, eff["tags"])
            assert eff["caption"], rel
            row = tagsdb.analysis_for_sha(conn, eff["sha256"])
            assert row is not None and row["elapsed_ms"] > 0, row and dict(row)
            assert row["model"] == MODEL_NAME and row["prompt_version"] == PROMPT_VERSION
            assert row["input_px"] == 640 and row["error"] is None and row["last_error"] is None
            print(f"LIVE {rel}: category={eff['category']} tags={eff['tags']} "
                  f"caption={eff['caption']!r} contains_text={eff['contains_text']} "
                  f"text_kind={eff['text_kind']} elapsed_ms={row['elapsed_ms']}")

        run = tagsdb.run_row(conn, snap["run_id"])
        assert run["state"] == "done" and run["done"] == 3 and run["failed"] == 0
        assert run["model"] == MODEL_NAME and run["prompt_version"] == PROMPT_VERSION
        assert len(history_rows) == 1 and history_rows[0][0] == "tags.run"
        print(f"LIVE history: {history_rows[0][1]}")

        # The repair retry shape on the live server: an assistant turn that was not JSON, then
        # the correction message -> the model answers with a valid JSON object.
        jpeg, _size = make_preview(images_dir / expected_rels[0], 640)
        repair_messages = build_messages(data_uri(jpeg)) + [
            {"role": "assistant", "content": "This looks like a photo of a person."},
            {"role": "user", "content": tagger.REPAIR_PROMPT},
        ]
        repair_started = time.monotonic()
        repaired_raw = backend.analyze_messages(repair_messages)
        repaired = parse_analysis(repaired_raw)
        assert repaired.category in CATEGORY_KEYS
        print(f"LIVE repair path ok in {time.monotonic() - repair_started:.2f} s: "
              f"category={repaired.category} tags={repaired.tags} raw={repaired_raw[:160]!r}")
    finally:
        manager.stop()
        conn.close()

    # the server this test spawned is gone, the port is free and the pid file was removed
    assert _wait_port_free(port), f"port {port} still busy after ServerManager.stop()"
    assert not pid_path.exists()
    assert manager.status()["running"] is False

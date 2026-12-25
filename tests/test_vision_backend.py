"""Stage T4: vision backend (HTTP request shape, errors), ServerManager lifecycle, preview builder.

Everything is offline: the HTTP backend is exercised against a local threaded ``http.server``
stub, and ServerManager runs with injected Popen/health/VRAM/pid/clock seams (no real process,
no real sleep > 0.05 s).
"""
from __future__ import annotations

import base64
import json
import urllib.request
import random
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from PIL import Image

from filetransfermanager.core.taxonomy import SYSTEM_PROMPT, USER_PROMPT, build_prompt_text
from filetransfermanager.services import vision
from filetransfermanager.services.vision import (
    CREATE_NO_WINDOW,
    FakeVlmBackend,
    LlamaServerBackend,
    PreviewError,
    ServerManager,
    VlmBackend,
    VlmError,
    VlmUnavailable,
    data_uri,
    make_preview,
)

OK_CONTENT = '{"category": "food", "tags": ["nasi goreng"], "caption": "A plate of food.", ' \
             '"contains_text": false, "text_kind": "none", "confidence": 0.9}'


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def noise_image(width: int, height: int, seed: int = 1) -> Image.Image:
    rnd = random.Random(seed)
    return Image.frombytes("RGB", (width, height), rnd.randbytes(width * height * 3))


def jpeg_bytes(width: int = 64, height: int = 48, seed: int = 3) -> bytes:
    import io

    buf = io.BytesIO()
    noise_image(width, height, seed).save(buf, "JPEG", quality=85)
    return buf.getvalue()


class _StubServer:
    """Local threaded HTTP server whose POST handler is driven by ``respond(body_dict)``.

    ``respond`` returns ``(status, payload, delay_s)``; payload str/bytes is the raw body.
    """

    def __init__(self, respond):
        self.requests: list[dict] = []
        self.gets: list[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                outer.gets.append(self.path)
                data = b'{"status":"ok"}'
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                body = json.loads(raw.decode("utf-8"))
                outer.requests.append({
                    "path": self.path, "headers": dict(self.headers), "body": body, "raw": raw,
                })
                status, payload, delay = respond(body)
                if delay:
                    time.sleep(delay)
                data = payload if isinstance(payload, bytes) else str(payload).encode("utf-8")
                try:
                    self.send_response(int(status))
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass

            def log_message(self, *args):  # silence
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def ok_reply(content: str = OK_CONTENT):
    return 200, json.dumps({"choices": [{"message": {"role": "assistant", "content": content}}]}), 0


def _closed_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class FakeProc:
    """Popen stand-in recording every call; ``hang_on_terminate`` forces the kill path."""

    def __init__(self, pid: int = 4242, *, alive: bool = True, returncode: int | None = None,
                 hang_on_terminate: bool = False):
        self.pid = pid
        self.alive = alive
        self.returncode = None if alive else (returncode if returncode is not None else 1)
        self.hang_on_terminate = hang_on_terminate
        self.calls: list = []

    def poll(self):
        return None if self.alive else self.returncode

    def terminate(self):
        self.calls.append("terminate")
        if not self.hang_on_terminate:
            self.alive = False
            self.returncode = 0

    def kill(self):
        self.calls.append("kill")
        self.alive = False
        self.returncode = -9

    def wait(self, timeout=None):
        self.calls.append(("wait", timeout))
        if self.alive:
            raise subprocess.TimeoutExpired(cmd="llama-server", timeout=timeout)
        return self.returncode


class FakeClock:
    def __init__(self, start: float = 0.0):
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += float(dt)

    def sleep(self, dt: float) -> None:
        self.t += float(dt)


class HealthStub:
    """Scripted ``health_get(url, timeout)``: tuples returned, exceptions raised."""

    def __init__(self, script=None, default=(200, '{"status":"ok"}')):
        self.script = list(script or [])
        self.default = default
        self.calls: list[str] = []

    def __call__(self, url, timeout=3.0):
        self.calls.append(url)
        item = self.script.pop(0) if self.script else self.default
        if isinstance(item, BaseException):
            raise item
        return item

    @property
    def called(self) -> int:
        return len(self.calls)


REFUSED = ConnectionRefusedError(10061, "connection refused")
LOADING = (503, '{"error":{"message":"Loading model","type":"unavailable_error"}}')

SPAWN_CREATED = 1_700_000_000_000_000  # fake creation time (microseconds) for spawned children


class FakeJob:
    def __init__(self, proc=None):
        self.proc = proc
        self.closed = False
        self.close_calls = 0

    def Close(self):  # noqa: N802 - mirrors the pywin32 handle API
        self.closed = True
        self.close_calls += 1


class JobRecorder:
    """Injectable job_factory: records the proc it was given, returns a FakeJob (or None)."""

    def __init__(self, result=None, exc=None):
        self.result = result
        self.exc = exc
        self.calls: list = []
        self.jobs: list[FakeJob] = []

    def __call__(self, proc):
        self.calls.append(proc)
        if self.exc is not None:
            raise self.exc
        if self.result is None:
            job = FakeJob(proc)
            self.jobs.append(job)
            return job
        return self.result(proc) if callable(self.result) else self.result


def own_pid_payload(exe_path, pid=777, port=8091, created=111_000_000, argv=None, **extra):
    payload = {"pid": pid, "port": port, "host": "127.0.0.1", "exe": str(exe_path),
               "created": created, "started": "2026-12-25T00:00:00Z"}
    if argv is not None:
        payload["argv"] = argv
    payload.update(extra)
    return payload


def touch_runtime_files(tmp_path: Path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    exe = tmp_path / "llama-server.exe"
    model = tmp_path / "model.gguf"
    mmproj = tmp_path / "mmproj.gguf"
    exe.write_bytes(b"MZ")
    model.write_bytes(b"GGUF")
    mmproj.write_bytes(b"GGUF")
    return exe, model, mmproj


class PopenRecorder:
    def __init__(self, proc=None, exc=None):
        self.proc = proc if proc is not None else FakeProc()
        self.exc = exc
        self.calls: list[dict] = []

    def __call__(self, argv, **kwargs):
        self.calls.append({"argv": list(argv), **kwargs})
        if self.exc is not None:
            raise self.exc
        return self.proc


def make_manager(tmp_path: Path, **overrides):
    exe, model, mmproj = touch_runtime_files(tmp_path)
    clock = FakeClock(1000.0)
    popen = PopenRecorder()
    # First health probe answers "connection refused" (the port-free check), then healthy.
    health = overrides.pop("health_get", None)
    if health is None:
        health = HealthStub(script=[REFUSED], default=(200, '{"status":"ok"}'))
    if "popen_factory" in overrides and isinstance(overrides["popen_factory"], PopenRecorder):
        popen = overrides["popen_factory"]
    vram = overrides.pop("vram_probe", lambda: 6000.0)
    kwargs = dict(
        port=8091, ngl=99, ctx=4096, host="127.0.0.1",
        log_path=tmp_path / "logs" / "vlm-server.log",
        pid_path=tmp_path / "vlm-server.pid",
        idle_unload_s=600, min_free_vram_mib=4900, start_timeout_s=5,
        vram_probe=vram, popen_factory=popen, health_get=health,
        now=clock, sleep=clock.sleep, pid_alive=lambda pid: False, signal_pid=lambda pid: None,
        process_created=overrides.pop("process_created", lambda pid: None),
        child_created=overrides.pop("child_created", lambda proc: SPAWN_CREATED),
        job_factory=overrides.pop("job_factory", None),
        poll_interval_s=0.5,  # fixed so fake-clock assertions are exact
    )
    kwargs.update(overrides)
    mgr = ServerManager(exe, model, mmproj, **kwargs)
    return mgr, popen, health, clock, exe, model, mmproj


# ---------------------------------------------------------------------------
# Preview builder
# ---------------------------------------------------------------------------
def test_preview_exif_orientation_6_is_transposed(tmp_path):
    path = tmp_path / "rot.jpg"
    exif = Image.Exif()
    exif[274] = 6
    noise_image(300, 200, seed=5).save(path, "JPEG", quality=90, exif=exif)
    jpeg, size = make_preview(path, 640)
    assert size == (200, 300)  # displayed portrait; below the cap so not scaled
    with Image.open(__import__("io").BytesIO(jpeg)) as im:
        assert im.size == (200, 300)
        assert im.format == "JPEG"


def test_preview_downscales_to_max_side_exactly(tmp_path):
    path = tmp_path / "wide.jpg"
    noise_image(2000, 1000, seed=1).save(path, "JPEG", quality=90)
    jpeg, size = make_preview(path, 640)
    assert size == (640, 320)
    assert max(size) == 640
    with Image.open(__import__("io").BytesIO(jpeg)) as im:
        assert im.size == (640, 320)


def test_preview_never_upscales_smaller_image(tmp_path):
    path = tmp_path / "small.png"
    noise_image(120, 80, seed=2).save(path, "PNG")
    jpeg, size = make_preview(path, 640)
    assert size == (120, 80)
    with Image.open(__import__("io").BytesIO(jpeg)) as im:
        assert im.size == (120, 80)
        assert im.mode == "RGB"


def test_preview_rgba_alpha_is_composited_on_white(tmp_path):
    path = tmp_path / "alpha.png"
    Image.new("RGBA", (100, 100), (0, 0, 0, 0)).save(path, "PNG")
    jpeg, size = make_preview(path, 640)
    assert size == (100, 100)
    with Image.open(__import__("io").BytesIO(jpeg)) as im:
        assert im.mode == "RGB"
        pixel = im.getpixel((50, 50))
        assert all(channel >= 250 for channel in pixel)


def test_preview_palette_with_transparency_is_flattened_on_white(tmp_path):
    path = tmp_path / "pal.png"
    im = Image.new("P", (60, 40), 0)
    im.putpalette([0, 0, 0, 255, 0, 0] + [0] * (256 * 3 - 6))
    im.info["transparency"] = 0
    im.save(path, "PNG", transparency=0)
    jpeg, size = make_preview(path, 640)
    assert size == (60, 40)
    with Image.open(__import__("io").BytesIO(jpeg)) as out:
        assert all(channel >= 250 for channel in out.getpixel((10, 10)))


def test_preview_png_webp_grayscale_la_modes(tmp_path):
    png = tmp_path / "a.png"
    noise_image(220, 110, seed=4).save(png, "PNG")
    webp = tmp_path / "b.webp"
    noise_image(90, 70, seed=4).save(webp, "WEBP", quality=80)
    la = tmp_path / "c.png"
    Image.new("LA", (50, 50), (10, 0)).save(la, "PNG")
    gray = tmp_path / "d.png"
    Image.new("L", (70, 30), 128).save(gray, "PNG")
    assert make_preview(png, 640)[1] == (220, 110)
    assert make_preview(webp, 640)[1] == (90, 70)
    jpeg, size = make_preview(la, 640)
    assert size == (50, 50)
    with Image.open(__import__("io").BytesIO(jpeg)) as im:
        assert im.mode == "RGB"
        assert all(channel >= 250 for channel in im.getpixel((5, 5)))
    jpeg, size = make_preview(gray, 640)
    assert size == (70, 30)
    with Image.open(__import__("io").BytesIO(jpeg)) as im:
        assert 120 <= im.getpixel((5, 5))[0] <= 135


def test_preview_heic_when_encoder_available(tmp_path):
    pillow_heif = pytest.importorskip("pillow_heif")
    path = tmp_path / "photo.heic"
    try:
        pillow_heif.from_pillow(noise_image(300, 225, seed=9)).save(str(path))
    except Exception as exc:  # pragma: no cover - depends on encoder support
        pytest.skip(f"pillow_heif cannot write HEIC here: {exc}")
    jpeg, size = make_preview(path, 640)
    assert size == (300, 225)
    with Image.open(__import__("io").BytesIO(jpeg)) as im:
        assert im.size == (300, 225)
        assert im.format == "JPEG"


def test_preview_accepts_str_and_pathlike(tmp_path):
    path = tmp_path / "x.jpg"
    noise_image(80, 60, seed=6).save(path, "JPEG")
    assert make_preview(str(path), 640)[1] == (80, 60)
    assert make_preview(path, 640)[1] == (80, 60)


def test_preview_corrupt_raises_preview_error(tmp_path):
    garbage = tmp_path / "garbage.jpg"
    garbage.write_bytes(b"this is definitely not a jpeg " * 10)
    with pytest.raises(PreviewError):
        make_preview(garbage, 640)
    truncated = tmp_path / "truncated.jpg"
    truncated.write_bytes(jpeg_bytes(400, 300, seed=7)[:400])
    with pytest.raises(PreviewError):
        make_preview(truncated, 640)


def test_preview_missing_file_raises_preview_error(tmp_path):
    with pytest.raises(PreviewError):
        make_preview(tmp_path / "nope.jpg", 640)


def test_preview_invalid_max_px_raises_value_error(tmp_path):
    path = tmp_path / "x.jpg"
    noise_image(60, 60, seed=8).save(path, "JPEG")
    with pytest.raises(ValueError):
        make_preview(path, 0)


def test_data_uri_roundtrip():
    payload = b"\xff\xd8\xff\xe0hello"
    uri = data_uri(payload)
    assert uri.startswith("data:image/jpeg;base64,")
    assert base64.b64decode(uri.split(",", 1)[1]) == payload


# ---------------------------------------------------------------------------
# LlamaServerBackend against a local HTTP stub
# ---------------------------------------------------------------------------
def test_analyze_request_body_is_exactly_the_t0_shape():
    jpeg = jpeg_bytes()
    with _StubServer(lambda body: ok_reply()) as stub:
        backend = LlamaServerBackend(stub.url, timeout_s=10)
        text = backend.analyze(jpeg, meta={"rel": "DCIM\\Camera\\a.jpg"})
        assert text == OK_CONTENT
        assert len(stub.requests) == 1
        req = stub.requests[0]
        assert req["path"] == "/v1/chat/completions"
        assert req["headers"]["Content-Type"].startswith("application/json")
        body = req["body"]
        assert set(body) == {"messages", "max_tokens", "temperature", "chat_template_kwargs"}
        assert body["max_tokens"] == 220
        assert body["temperature"] == 0
        assert body["chat_template_kwargs"] == {"enable_thinking": False}
        messages = body["messages"]
        assert len(messages) == 2
        assert messages[0] == {"role": "system", "content": SYSTEM_PROMPT}
        user = messages[1]
        assert user["role"] == "user"
        image_part, text_part = user["content"]
        assert image_part["type"] == "image_url"
        uri = image_part["image_url"]["url"]
        assert uri.startswith("data:image/jpeg;base64,")
        assert base64.b64decode(uri.split(",", 1)[1]) == jpeg
        assert text_part["type"] == "text"
        assert text_part["text"] == USER_PROMPT == build_prompt_text()


def test_analyze_model_field_only_when_given():
    with _StubServer(lambda body: ok_reply()) as stub:
        LlamaServerBackend(stub.url, timeout_s=5, model="qwen3-vl-4b-instruct").analyze(jpeg_bytes())
        assert stub.requests[0]["body"]["model"] == "qwen3-vl-4b-instruct"


def test_analyze_messages_sends_repair_conversation_verbatim():
    repair = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}},
            {"type": "text", "text": USER_PROMPT},
        ]},
        {"role": "assistant", "content": "I think this is a photo of food."},
        {"role": "user", "content": "Your previous reply was not valid JSON. Reply with ONLY the JSON object, no prose, no code fences."},
    ]
    with _StubServer(lambda body: ok_reply()) as stub:
        backend = LlamaServerBackend(stub.url, timeout_s=5)
        out = backend.analyze_messages(repair)
        assert out == OK_CONTENT
        body = stub.requests[0]["body"]
        assert body["messages"] == repair
        assert body["max_tokens"] == 220
        assert body["temperature"] == 0
        assert body["chat_template_kwargs"] == {"enable_thinking": False}


def test_analyze_empty_jpeg_rejected_locally():
    backend = LlamaServerBackend("http://127.0.0.1:9", timeout_s=1)
    with pytest.raises(ValueError):
        backend.analyze(b"")
    with pytest.raises(ValueError):
        backend.analyze_messages([])


def test_http_500_raises_vlm_error_http_with_status():
    with _StubServer(lambda body: (500, '{"error": "boom"}', 0)) as stub:
        backend = LlamaServerBackend(stub.url, timeout_s=5)
        with pytest.raises(VlmError) as info:
            backend.analyze(jpeg_bytes())
        err = info.value
        assert type(err) is VlmError
        assert err.kind == "http" and err.status == 500
        assert "500" in str(err)


def test_http_400_raises_vlm_error_http():
    with _StubServer(lambda body: (400, '{"error": "bad request"}', 0)) as stub:
        with pytest.raises(VlmError) as info:
            LlamaServerBackend(stub.url, timeout_s=5).analyze(jpeg_bytes())
        assert info.value.kind == "http" and info.value.status == 400


def test_slow_response_raises_timeout():
    with _StubServer(lambda body: (200, json.dumps({"choices": [{"message": {"content": OK_CONTENT}}]}), 0.5)) as stub:
        backend = LlamaServerBackend(stub.url, timeout_s=0.15)
        with pytest.raises(VlmError) as info:
            backend.analyze(jpeg_bytes())
        assert type(info.value) is VlmError
        assert info.value.kind == "timeout"
        assert info.value.status is None


def test_closed_port_raises_vlm_unavailable_refused():
    port = _closed_port()
    # On Windows a refused localhost connect takes ~2 s (SYN retries), so allow ample timeout.
    backend = LlamaServerBackend(f"http://127.0.0.1:{port}", timeout_s=15)
    with pytest.raises(VlmUnavailable) as info:
        backend.analyze(jpeg_bytes())
    assert info.value.kind == "refused"
    assert isinstance(info.value, VlmError)


def test_unparsable_body_raises_bad_response():
    bodies = [
        (200, "not json at all", 0),
        (200, json.dumps({"choices": []}), 0),
        (200, json.dumps({"nope": 1}), 0),
        (200, json.dumps({"choices": [{"message": {"content": 123}}]}), 0),
        (200, json.dumps([1, 2, 3]), 0),
    ]
    for payload in bodies:
        with _StubServer(lambda body, p=payload: p) as stub:
            with pytest.raises(VlmError) as info:
                LlamaServerBackend(stub.url, timeout_s=5).analyze(jpeg_bytes())
            assert info.value.kind == "bad_response", payload
            assert type(info.value) is VlmError


def test_content_parts_list_is_joined():
    content = [{"type": "text", "text": "{"}, {"type": "text", "text": "}"}]
    with _StubServer(lambda body: (200, json.dumps({"choices": [{"message": {"content": content}}]}), 0)) as stub:
        assert LlamaServerBackend(stub.url, timeout_s=5).analyze(jpeg_bytes()) == "{}"


# ---------------------------------------------------------------------------
# FakeVlmBackend
# ---------------------------------------------------------------------------
def test_fake_backend_script_records_calls_and_errors():
    fake = FakeVlmBackend(["first", VlmError("timeout", "slow"), lambda msgs, meta: "third"])
    assert isinstance(fake, VlmBackend)
    assert fake.analyze(jpeg_bytes()) == "first"
    with pytest.raises(VlmError) as info:
        fake.analyze(jpeg_bytes())
    assert info.value.kind == "timeout"
    assert fake.analyze(jpeg_bytes()) == "third"
    assert fake.call_count == 3
    first = fake.calls[0]
    assert first["method"] == "analyze"
    assert first["messages"][0] == {"role": "system", "content": SYSTEM_PROMPT}
    assert first["messages"][1]["content"][1]["text"] == USER_PROMPT
    assert first["image_bytes"] == len(jpeg_bytes())
    with pytest.raises(VlmError) as exhausted:
        fake.analyze(jpeg_bytes())
    assert exhausted.value.kind == "bad_response"
    assert fake.call_count == 4  # the exhausted call is still recorded


def test_fake_backend_gates_block_and_release():
    gate0, gate1 = threading.Event(), threading.Event()
    fake = FakeVlmBackend(["a", "b"], gates=[gate0, gate1])
    results = []

    def worker():
        results.append(fake.analyze(jpeg_bytes()))

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    assert fake.wait_entered(1, timeout=2)
    assert results == []
    gate0.set()
    t.join(timeout=2)
    assert results == ["a"]


def test_fake_backend_analyze_messages_records_method():
    fake = FakeVlmBackend(["reply"])
    assert fake.analyze_messages([{"role": "user", "content": "hi"}], meta={"repair": True}) == "reply"
    assert fake.calls[0]["method"] == "analyze_messages"
    assert fake.calls[0]["meta"] == {"repair": True}
    assert fake.calls[0]["image_bytes"] is None


# ---------------------------------------------------------------------------
# ServerManager
# ---------------------------------------------------------------------------
def test_server_manager_argv_matches_t0_flags(tmp_path):
    mgr, _popen, _health, _clock, exe, model, mmproj = make_manager(tmp_path)
    assert mgr.argv() == [
        str(exe), "-m", str(model), "--mmproj", str(mmproj), "--host", "127.0.0.1",
        "--port", "8091", "-ngl", "99", "-c", "4096", "--no-webui",
    ]
    assert mgr.health_url == "http://127.0.0.1:8091/health"
    assert mgr.base_url == "http://127.0.0.1:8091"


def test_server_manager_spawns_with_log_file_not_pipe_and_waits_for_health(tmp_path):
    mgr, popen, health, clock, exe, model, mmproj = make_manager(
        tmp_path, health_get=HealthStub(script=[REFUSED, REFUSED, LOADING, (200, '{"status":"ok"}')],
                                        default=(200, '{"status":"ok"}')),
        child_created=lambda proc: SPAWN_CREATED,
    )
    status = mgr.ensure_running()
    assert status["running"] is True and status["pid"] == 4242 and status["port"] == 8091
    assert status["url"] == "http://127.0.0.1:8091"
    assert len(popen.calls) == 1
    call = popen.calls[0]
    assert call["argv"] == mgr.argv()
    assert call["stdout"] is not subprocess.PIPE and call["stdout"] is not subprocess.DEVNULL
    assert call["stdout"].name == str(tmp_path / "logs" / "vlm-server.log")
    assert "b" in call["stdout"].mode and "a" in call["stdout"].mode
    assert call["stderr"] == subprocess.STDOUT
    assert call["stdin"] == subprocess.DEVNULL
    assert call["creationflags"] == CREATE_NO_WINDOW == 0x08000000
    assert Path(call["stdout"].name).exists()
    # health polled (1 port check + 3 polls until ok)
    assert health.called == 4
    assert all(url == "http://127.0.0.1:8091/health" for url in health.calls)
    # pid file written atomically with the full identity: pid/port/host/exe/created/argv/started
    pid_data = json.loads((tmp_path / "vlm-server.pid").read_text(encoding="utf-8"))
    assert set(pid_data) == {"pid", "port", "host", "exe", "created", "argv", "started"}
    assert pid_data["pid"] == 4242
    assert pid_data["port"] == 8091
    assert pid_data["host"] == "127.0.0.1"
    assert pid_data["exe"] == str(exe)
    assert pid_data["created"] == SPAWN_CREATED  # creation time from child_created(proc)
    assert pid_data["argv"] == mgr.argv()
    assert "--port" in pid_data["argv"] and pid_data["argv"][pid_data["argv"].index("--port") + 1] == "8091"
    assert pid_data["started"].endswith("Z")
    assert not (tmp_path / "vlm-server.pid.tmp").exists()  # atomic write: no leftover temp file
    # two health polls slept 0.5 s each on the fake clock before /health answered ok
    assert mgr.status()["uptime_s"] == 1.0
    clock.advance(12.5)
    assert mgr.status()["uptime_s"] == 13.5


def test_server_manager_reuses_live_child_without_respawning(tmp_path):
    mgr, popen, health, _clock, *_ = make_manager(tmp_path)
    first = mgr.ensure_running()
    calls_after_first = health.called
    second = mgr.ensure_running()
    assert len(popen.calls) == 1
    assert second["pid"] == first["pid"] == 4242
    assert health.called == calls_after_first + 1  # just one health probe


def test_server_manager_missing_files_raise_missing_model(tmp_path):
    mgr, popen, _health, _clock, exe, _model, mmproj = make_manager(tmp_path)
    mmproj.unlink()
    with pytest.raises(VlmUnavailable) as info:
        mgr.ensure_running()
    assert info.value.kind == "missing_model" and not popen.calls
    exe.unlink()
    with pytest.raises(VlmUnavailable) as info:
        mgr.ensure_running()
    assert info.value.kind == "missing_model"


def test_server_manager_reuses_own_pid_file_when_alive_and_healthy(tmp_path):
    healthy_call = {"yes": True}
    mgr, popen, health, clock, exe, model, mmproj = make_manager(
        tmp_path, health_get=HealthStub(default=(200, '{"status":"ok"}')),
        pid_alive=lambda pid: pid == 777,
        process_created=lambda pid: 111_000_000 if pid == 777 else None,
    )
    (tmp_path / "vlm-server.pid").write_text(json.dumps(
        own_pid_payload(exe, pid=777, created=111_000_000)), encoding="utf-8")
    status = mgr.ensure_running()
    assert popen.calls == []
    assert status["running"] is True and status["pid"] == 777
    assert status["starts"] == 0
    # it was adopted: stop() re-verifies the creation time, terminates the pid from OUR pid
    # file and removes the record
    signalled = []
    mgr.signal_pid = lambda pid: (signalled.append(pid), healthy_call.update(yes=False))
    mgr.pid_alive = lambda pid: pid == 777 and healthy_call["yes"]
    assert mgr.stop() is True
    assert signalled == [777]
    assert not (tmp_path / "vlm-server.pid").exists()
    assert mgr.status()["running"] is False


def test_server_manager_adopts_with_argv_and_created_matching(tmp_path):
    mgr, popen, health, clock, exe, model, mmproj = make_manager(
        tmp_path, health_get=HealthStub(default=(200, '{"status":"ok"}')),
        pid_alive=lambda pid: pid == 777,
        process_created=lambda pid: 111_000_000 if pid == 777 else None,
    )
    argv = mgr.argv()
    (tmp_path / "vlm-server.pid").write_text(json.dumps(
        own_pid_payload(exe, pid=777, created=111_000_000, argv=argv)), encoding="utf-8")
    status = mgr.ensure_running()
    assert status["pid"] == 777 and status["starts"] == 0 and popen.calls == []
    # repeated ensure_running keeps the first adoption time for uptime_s (L4)
    clock.advance(60.0)
    assert mgr.status()["uptime_s"] == 60.0
    assert mgr.ensure_running()["pid"] == 777
    assert mgr.status()["uptime_s"] == 60.0
    clock.advance(5.0)
    assert mgr.status()["uptime_s"] == 65.0


def test_server_manager_pid_file_for_other_port_or_exe_is_stale(tmp_path):
    mgr, popen, _health, _clock, exe, _model, _mmproj = make_manager(tmp_path)
    signalled: list[int] = []
    mgr.signal_pid = lambda pid: signalled.append(pid)
    # different port -> not ours: the pid is alive but is never signalled and never reused
    (tmp_path / "vlm-server.pid").write_text(json.dumps(
        {"pid": 777, "port": 9999, "exe": str(exe), "started": "x"}), encoding="utf-8")
    mgr.pid_alive = lambda pid: True
    status = mgr.ensure_running()
    assert status["pid"] == 4242 and len(popen.calls) == 1
    assert signalled == []  # pid 777 was never signalled
    # different exe -> not ours
    img = tmp_path / "other.exe"
    img.write_bytes(b"MZ")
    mgr2, popen2, *_ = make_manager(tmp_path / "second", pid_alive=lambda pid: True)
    signalled2: list[int] = []
    mgr2.signal_pid = lambda pid: signalled2.append(pid)
    (tmp_path / "second" / "vlm-server.pid").write_text(json.dumps(
        {"pid": 778, "port": 8091, "exe": str(img), "started": "x"}), encoding="utf-8")
    assert mgr2.ensure_running()["pid"] == 4242 and len(popen2.calls) == 1
    assert signalled2 == []


def test_server_manager_dead_pid_file_never_signals_and_is_replaced(tmp_path):
    mgr, popen, _health, _clock, exe, _model, _mmproj = make_manager(tmp_path)
    (tmp_path / "vlm-server.pid").write_text(json.dumps(
        {"pid": 555, "port": 8091, "exe": str(exe), "started": "x"}), encoding="utf-8")
    signalled = []
    mgr.signal_pid = lambda pid: signalled.append(pid)
    mgr.pid_alive = lambda pid: False  # 555 is dead
    # binary garbage pid file must not crash either
    (tmp_path / "vlm-server.pid").write_text("not json", encoding="utf-8")
    status = mgr.ensure_running()
    assert signalled == [] and status["pid"] == 4242
    assert json.loads((tmp_path / "vlm-server.pid").read_text(encoding="utf-8"))["pid"] == 4242


def test_server_manager_alive_but_unhealthy_own_pid_is_not_signalled(tmp_path):
    mgr, popen, health, _clock, exe, _model, _mmproj = make_manager(
        tmp_path,
        health_get=HealthStub(script=[REFUSED, REFUSED], default=(200, '{"status":"ok"}')),
        pid_alive=lambda pid: pid == 888,
        process_created=lambda pid: 222_000_000 if pid == 888 else None,
    )
    (tmp_path / "vlm-server.pid").write_text(json.dumps(
        own_pid_payload(exe, pid=888, created=222_000_000)), encoding="utf-8")
    signalled = []
    mgr.signal_pid = lambda pid: signalled.append(pid)
    status = mgr.ensure_running()
    # health probe for pid 888 -> refused, so it is not adopted; it is alive but unhealthy:
    # never signalled, our own (content-matching) pid file is dropped and a fresh server spawns
    assert signalled == []
    assert len(popen.calls) == 1 and status["pid"] == 4242
    assert json.loads((tmp_path / "vlm-server.pid").read_text(encoding="utf-8"))["pid"] == 4242


def test_server_manager_port_busy_when_foreign_http_answers(tmp_path):
    for reply in ((200, '{"status":"ok"}'), LOADING, (200, "not even json")):
        mgr, popen, _health, _clock, *_ = make_manager(
            tmp_path / f"case{abs(hash(reply))}", health_get=HealthStub(default=reply))
        with pytest.raises(VlmUnavailable) as info:
            mgr.ensure_running()
        assert info.value.kind == "port_busy"
        assert popen.calls == []
        assert not Path(mgr.pid_path).exists()


def test_server_manager_vram_guard_blocks_spawn(tmp_path):
    mgr, popen, _health, _clock, *_ = make_manager(tmp_path, vram_probe=lambda: 4899.0)
    with pytest.raises(VlmUnavailable) as info:
        mgr.ensure_running()
    assert info.value.kind == "vram"
    assert "4899" in str(info.value)
    assert popen.calls == []
    # exactly at the threshold -> allowed
    mgr2, popen2, *_ = make_manager(tmp_path / "ok", vram_probe=lambda: 4900.0)
    mgr2.ensure_running()
    assert len(popen2.calls) == 1
    # probe unavailable (nvidia-smi missing / unparseable) -> guard skipped, spawn proceeds
    mgr3, popen3, *_ = make_manager(tmp_path / "none", vram_probe=lambda: None)
    mgr3.ensure_running()
    assert len(popen3.calls) == 1
    # probe raising -> treated as unavailable, spawn proceeds
    def boom():
        raise RuntimeError("nvidia-smi missing")
    mgr4, popen4, *_ = make_manager(tmp_path / "boom", vram_probe=boom)
    mgr4.ensure_running()
    assert len(popen4.calls) == 1


def test_server_manager_start_timeout_kills_own_child_and_cleans_up(tmp_path):
    mgr, popen, health, clock, *_ = make_manager(
        tmp_path, health_get=HealthStub(script=[REFUSED], default=LOADING),
        start_timeout_s=2.0, poll_interval_s=0.5,
    )
    with pytest.raises(VlmUnavailable) as info:
        mgr.ensure_running()
    assert info.value.kind == "start_timeout"
    proc = popen.proc
    assert proc.calls[0] == "terminate"
    assert ("wait", 5.0) in proc.calls
    assert not Path(mgr.pid_path).exists()
    assert mgr.status()["running"] is False
    # fake clock: 1 port check + 5 health polls (t=0, .5, 1, 1.5, then t=2.0 >= deadline)
    assert health.called == 6
    assert clock.t == 1002.0


def test_server_manager_early_exit_raises_spawn_failed(tmp_path):
    proc = FakeProc(pid=4343, alive=False, returncode=3)
    mgr, popen, health, _clock, *_ = make_manager(tmp_path, popen_factory=PopenRecorder(proc=proc),
                                                 health_get=HealthStub(script=[REFUSED]))
    with pytest.raises(VlmUnavailable) as info:
        mgr.ensure_running()
    assert info.value.kind == "spawn_failed"
    assert "rc=3" in str(info.value)
    assert proc.calls == []  # already dead: nothing to terminate
    assert not Path(mgr.pid_path).exists()
    assert mgr.status()["running"] is False


def test_server_manager_popen_exception_raises_spawn_failed(tmp_path):
    mgr, popen, _health, *_ = make_manager(tmp_path, popen_factory=PopenRecorder(exc=OSError("no such binary")))
    with pytest.raises(VlmUnavailable) as info:
        mgr.ensure_running()
    assert info.value.kind == "spawn_failed"
    assert not Path(mgr.pid_path).exists()


def test_server_manager_stop_terminates_then_kills_and_is_idempotent(tmp_path):
    proc = FakeProc(pid=5151, hang_on_terminate=True)
    mgr, popen, _health, _clock, *_ = make_manager(tmp_path, popen_factory=PopenRecorder(proc=proc))
    mgr.ensure_running()
    assert Path(mgr.pid_path).exists()
    assert mgr.stop() is True
    assert proc.calls == ["terminate", ("wait", 5.0), "kill", ("wait", 5.0)]
    assert not Path(mgr.pid_path).exists()
    assert mgr.status()["running"] is False
    # idempotent: second stop does nothing and returns False
    assert mgr.stop() is False
    assert proc.calls == ["terminate", ("wait", 5.0), "kill", ("wait", 5.0)]


def test_server_manager_stop_graceful_does_not_kill(tmp_path):
    proc = FakeProc(pid=6161)
    mgr, popen, _health, _clock, *_ = make_manager(tmp_path, popen_factory=PopenRecorder(proc=proc))
    mgr.ensure_running()
    assert mgr.stop() is True
    assert proc.calls == ["terminate", ("wait", 5.0)]
    assert not Path(mgr.pid_path).exists()
    assert mgr.stop() is False


def test_server_manager_stop_without_running_is_noop(tmp_path):
    mgr, popen, _health, _clock, exe, *_ = make_manager(tmp_path)
    signalled = []
    mgr.signal_pid = lambda pid: signalled.append(pid)
    # a stale pid file that is ours by content (exe+port+created) is cleaned up, never signalled
    (tmp_path / "vlm-server.pid").write_text(json.dumps(own_pid_payload(exe, pid=999)), encoding="utf-8")
    assert mgr.stop() is False
    assert signalled == []
    assert not Path(mgr.pid_path).exists()
    assert popen.calls == []
    # foreign pid files are left untouched by stop()
    for payload in (
        {"pid": 999, "port": 8091},                                  # no exe, no created
        {"pid": 999, "port": 8092, "exe": str(exe), "created": 1},   # another port
        {"pid": 999, "port": 8091, "exe": str(exe)},                 # no created
        "not json",
    ):
        text = payload if isinstance(payload, str) else json.dumps(payload)
        (tmp_path / "vlm-server.pid").write_text(text, encoding="utf-8")
        assert mgr.stop() is False
        assert signalled == []
        assert Path(mgr.pid_path).read_text(encoding="utf-8") == text


def test_server_manager_idle_unload_with_fake_clock_and_touch(tmp_path):
    proc = FakeProc(pid=7171)
    clock_holder = FakeClock(500.0)
    mgr, popen, _health, clock, *_ = make_manager(
        tmp_path, popen_factory=PopenRecorder(proc=proc), now=clock_holder, sleep=clock_holder.sleep,
        idle_unload_s=600,
    )
    mgr.ensure_running()
    assert mgr.maybe_unload_idle(500.0 + 600.0) is False  # exactly at the limit: still running
    assert mgr.maybe_unload_idle(500.0 + 601.0) is True
    assert not proc.alive
    assert not Path(mgr.pid_path).exists()
    assert mgr.maybe_unload_idle(5000.0) is False  # nothing running

    # touch() resets the idle clock
    proc2 = FakeProc(pid=7272)
    clock2 = FakeClock(10.0)
    mgr2, _popen2, _health2, _c2, *_ = make_manager(
        tmp_path / "b", popen_factory=PopenRecorder(proc=proc2), now=clock2,
        sleep=clock2.sleep, idle_unload_s=100,
    )
    mgr2.ensure_running()  # last_used = 10.0
    clock2.advance(90)     # t = 100
    mgr2.touch()  # last_used = 100
    assert mgr2.maybe_unload_idle(155.0) is False  # 55 s since touch
    assert mgr2.maybe_unload_idle(200.0) is False  # exactly 100 s since touch
    assert mgr2.maybe_unload_idle(201.0) is True   # 101 s since touch
    assert not proc2.alive


def test_server_manager_context_manager_starts_and_stops(tmp_path):
    proc = FakeProc(pid=8181)
    mgr, popen, _health, _clock, *_ = make_manager(tmp_path, popen_factory=PopenRecorder(proc=proc))
    with mgr as active:
        assert active is mgr
        assert active.status()["running"] is True
        assert Path(mgr.pid_path).exists()
    assert mgr.status()["running"] is False
    assert proc.calls[0] == "terminate"
    assert not Path(mgr.pid_path).exists()


def test_server_manager_unhealthy_own_child_is_restarted(tmp_path):
    first = FakeProc(pid=1111)
    second = FakeProc(pid=2222)
    procs = [first, second]
    started = []

    def factory(argv, **kwargs):
        started.append(list(argv))
        return procs.pop(0)

    mgr, _unused, _health, _clock, *_ = make_manager(tmp_path, popen_factory=factory)
    assert mgr.ensure_running()["pid"] == 1111
    # child 1111 is still alive but /health stops answering -> it is stopped and replaced
    # (liveness probe first, then the port check, then the new child's health poll)
    mgr.health_get = HealthStub(script=[REFUSED, REFUSED, (200, '{"status":"ok"}')],
                                default=(200, '{"status":"ok"}'))
    status = mgr.ensure_running()
    assert "terminate" in first.calls
    assert status["pid"] == 2222
    assert len(started) == 2
    assert json.loads(Path(mgr.pid_path).read_text(encoding="utf-8"))["pid"] == 2222


def test_health_timeout_with_frozen_clock_is_still_bounded(tmp_path):
    # injected sleep advances nothing: the poll loop must still give up (no infinite loop)
    mgr, popen, health, _clock, *_ = make_manager(
        tmp_path, health_get=HealthStub(script=[REFUSED], default=LOADING),
        start_timeout_s=1.0, poll_interval_s=0.25, sleep=lambda dt: None,
    )
    with pytest.raises(VlmUnavailable) as info:
        mgr.ensure_running()
    assert info.value.kind == "start_timeout"
    assert health.called <= 1 + int(1.0 / 0.25) + 2
    assert "terminate" in popen.proc.calls
    assert not Path(mgr.pid_path).exists()


def test_stop_adopted_pid_that_never_dies_is_bounded_and_kept_for_retry(tmp_path):
    mgr, popen, _health, _clock, exe, _model, _mmproj = make_manager(
        tmp_path, sleep=lambda dt: None, stop_grace_s=1.0, poll_interval_s=0.25,
        health_get=HealthStub(default=(200, '{"status":"ok"}')),
        pid_alive=lambda pid: pid == 999,
        process_created=lambda pid: 333_000_000 if pid == 999 else None,
    )
    (tmp_path / "vlm-server.pid").write_text(json.dumps(
        own_pid_payload(exe, pid=999, created=333_000_000)), encoding="utf-8")
    signalled = []
    state = {"alive": True}
    mgr.pid_alive = lambda pid: pid == 999 and state["alive"]  # injected sleep never advances clock
    mgr.signal_pid = lambda pid: signalled.append(pid)
    status = mgr.ensure_running()  # own pid file alive + healthy -> adopted (no spawn)
    assert status["pid"] == 999 and status["starts"] == 0 and popen.calls == []
    # L1: it survives terminate + grace -> stop() returns False but keeps ownership + pid file
    assert mgr.stop() is False
    assert signalled == [999, 999]  # terminate, grace expired, signalled again
    assert mgr._owned_pid == 999 and mgr._owned_created == 333_000_000
    assert Path(mgr.pid_path).exists()  # still tracked for a later retry
    assert mgr.status()["running"] is True
    # a later stop() retries; once the process dies the record is cleaned up
    state["alive"] = False  # it finally died on its own: the next stop() cleans up (nothing left to stop)
    assert mgr.stop() is False
    assert mgr._owned_pid is None
    assert not Path(mgr.pid_path).exists()
    assert mgr.status()["running"] is False
    assert mgr.stop() is False  # idempotent


def test_server_manager_log_file_is_appended(tmp_path):
    log = tmp_path / "logs" / "vlm-server.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_bytes(b"old line\n")
    mgr, popen, _health, _clock, *_ = make_manager(tmp_path)
    mgr.ensure_running()
    handle = popen.calls[0]["stdout"]
    handle.write(b"new line\n")
    handle.flush()
    assert log.read_bytes() == b"old line\nnew line\n"
    mgr.stop()
    assert handle.closed


# ---------------------------------------------------------------------------
# Review round 1: pid identity (H1), Job Object (M1), stop failures (L1), pid-file ownership (L3),
# no-proxy HTTP (L7)
# ---------------------------------------------------------------------------
def test_recycled_pid_is_not_adopted_and_never_signalled(tmp_path):
    """H1: the pid in the pid file is alive but belongs to a different process (its actual
    creation time differs from the recorded one) -> never adopted, never signalled."""
    mgr, popen, health, _clock, exe, _model, _mmproj = make_manager(
        tmp_path, pid_alive=lambda pid: pid == 777,
        process_created=lambda pid: 999_999  # actual process is NOT the recorded one
    )
    argv = mgr.argv()
    (tmp_path / "vlm-server.pid").write_text(
        json.dumps(own_pid_payload(exe, pid=777, created=111_000_000, argv=argv)), encoding="utf-8")
    signalled = []
    mgr.signal_pid = lambda pid: signalled.append(pid)
    status = mgr.ensure_running()
    # not adopted: a fresh child was spawned instead (port check refused -> health ok after)
    assert len(popen.calls) == 1
    assert status["pid"] == 4242 and status["starts"] == 1
    assert signalled == []
    assert mgr.stop() is True
    assert signalled == []  # pid 777 was never signalled
    assert popen.proc.calls[0] == "terminate"  # only our own child was stopped


def test_pid_file_without_exe_or_created_is_foreign(tmp_path):
    """H1/L3: missing exe or created fields -> foreign: never adopted, never deleted."""
    mgr, popen, health, _clock, exe, _model, _mmproj = make_manager(
        tmp_path, pid_alive=lambda pid: True, process_created=lambda pid: 111_000_000,
    )
    argv = mgr.argv()
    cases = [
        {"pid": 777, "port": 8091, "created": 111_000_000, "argv": argv},       # no exe
        {"pid": 777, "port": 8091, "exe": str(exe), "argv": argv},              # no created
        {"pid": 777, "port": 8091, "exe": str(exe), "created": None, "argv": argv},
        {"pid": 777, "port": 8091, "exe": str(exe), "created": "", "argv": argv},
        {"pid": 777, "port": 8091, "exe": str(exe), "created": "not-a-time"},
        {"pid": 0, "port": 8091, "exe": str(exe), "created": 111_000_000},
        {"pid": 777, "port": 8091, "exe": "", "created": 111_000_000},
    ]
    for payload in cases:
        (tmp_path / "vlm-server.pid").write_text(json.dumps(payload), encoding="utf-8")
        assert mgr._own_pid_from_file(mgr._read_pid_file()) is None, payload
        assert mgr._remove_pid_file() is False, payload
        assert Path(mgr.pid_path).exists(), payload
    # ensure_running does not adopt any of them either: it drops only its own content and spawns
    (tmp_path / "vlm-server.pid").write_text(
        json.dumps({"pid": 777, "port": 8091, "exe": str(exe)}), encoding="utf-8")
    status = mgr.ensure_running()
    assert status["pid"] == 4242 and status["starts"] == 1 and len(popen.calls) == 1


def test_pid_file_argv_must_name_our_port(tmp_path):
    mgr, popen, health, _clock, exe, _model, _mmproj = make_manager(
        tmp_path, pid_alive=lambda pid: pid == 777, process_created=lambda pid: 111_000_000,
        health_get=HealthStub(default=(200, '{"status":"ok"}')),
    )
    good = own_pid_payload(exe, pid=777, created=111_000_000, argv=["x.exe", "--port", "8091"])
    bad_port = own_pid_payload(exe, pid=777, created=111_000_000, argv=["x.exe", "--port", "9999"])
    not_list = own_pid_payload(exe, pid=777, created=111_000_000, argv="x.exe --port 8091")
    no_argv = own_pid_payload(exe, pid=777, created=111_000_000)
    for payload, expected in ((good, 777), (bad_port, None), (not_list, None), (no_argv, 777)):
        assert mgr._own_pid_from_file(payload) == expected, payload
    # argv match + created match -> adopted
    (tmp_path / "vlm-server.pid").write_text(json.dumps(good), encoding="utf-8")
    status = mgr.ensure_running()
    assert status["pid"] == 777 and status["starts"] == 0 and popen.calls == []


def test_same_session_creation_mismatch_at_stop_never_signals(tmp_path):
    """H1: the adopted pid is recycled by another process before stop() -> no signal."""
    created = {"value": 111_000_000}
    mgr, popen, _health, _clock, exe, _model, _mmproj = make_manager(
        tmp_path, health_get=HealthStub(default=(200, '{"status":"ok"}')),
        pid_alive=lambda pid: pid == 777, process_created=lambda pid: created["value"],
    )
    (tmp_path / "vlm-server.pid").write_text(
        json.dumps(own_pid_payload(exe, pid=777, created=111_000_000)), encoding="utf-8")
    assert mgr.ensure_running()["pid"] == 777  # adopted
    signalled = []
    mgr.signal_pid = lambda pid: signalled.append(pid)
    created["value"] = 222_000_000  # pid 777 now belongs to an unrelated process
    assert mgr.stop() is False
    assert signalled == []  # never signalled the recycled pid
    assert mgr._owned_pid is None
    assert mgr.status()["running"] is False
    assert not Path(mgr.pid_path).exists()  # our own stale record is cleaned up


def test_ensure_and_stop_leave_foreign_pid_files_untouched(tmp_path):
    """L3: a pid file for another config/port is neither adopted, deleted nor signalled."""
    mgr, popen, _health, _clock, exe, _model, _mmproj = make_manager(
        tmp_path, health_get=HealthStub(default=(200, '{"status":"ok"}')),
        pid_alive=lambda pid: True, process_created=lambda pid: 111_000_000,
    )
    signalled = []
    mgr.signal_pid = lambda pid: signalled.append(pid)
    foreign = own_pid_payload(exe, pid=777, port=8092, created=111_000_000)
    (tmp_path / "vlm-server.pid").write_text(json.dumps(foreign), encoding="utf-8")
    with pytest.raises(VlmUnavailable) as info:
        mgr.ensure_running()  # own-pid skipped (other port), port answers -> port_busy
    assert info.value.kind == "port_busy"
    assert Path(mgr.pid_path).exists()
    assert json.loads(Path(mgr.pid_path).read_text(encoding="utf-8")) == foreign
    assert signalled == [] and popen.calls == []
    assert mgr.stop() is False
    assert Path(mgr.pid_path).exists()  # still untouched


def test_job_object_is_assigned_on_spawn_and_closed_on_stop(tmp_path):
    """M1: the spawned child is bound to a kill-on-close Job Object; the handle is kept for
    the manager lifetime and closed on stop."""
    jobs = JobRecorder()
    proc = FakeProc(pid=4242)
    mgr, popen, _health, _clock, *_ = make_manager(
        tmp_path, popen_factory=PopenRecorder(proc=proc), job_factory=jobs)
    mgr.ensure_running()
    assert jobs.calls == [proc]  # job_factory received the Popen child
    job = jobs.jobs[0]
    assert mgr._job is job and job.closed is False
    assert mgr.stop() is True
    assert job.closed is True and job.close_calls == 1
    assert mgr._job is None
    # idempotent second stop does not double-close
    assert mgr.stop() is False
    assert job.close_calls == 1


def test_job_object_closed_on_failed_spawn(tmp_path):
    """M1: a failed start (timeout / early exit) closes the Job Object handle too."""
    jobs = JobRecorder()
    mgr, popen, _health, _clock, *_ = make_manager(
        tmp_path, health_get=HealthStub(script=[REFUSED], default=LOADING),
        start_timeout_s=0.5, poll_interval_s=0.25, job_factory=jobs,
    )
    with pytest.raises(VlmUnavailable) as info:
        mgr.ensure_running()
    assert info.value.kind == "start_timeout"
    assert len(jobs.jobs) == 1 and jobs.jobs[0].closed is True
    assert mgr._job is None
    # job_factory raising does not fail the spawn
    jobs2 = JobRecorder(exc=RuntimeError("job api refused"))
    proc = FakeProc(pid=4343)
    mgr2, popen2, _h2, _c2, *_ = make_manager(
        tmp_path / "raise", popen_factory=PopenRecorder(proc=proc), job_factory=jobs2)
    assert mgr2.ensure_running()["pid"] == 4343 and mgr2._job is None
    assert mgr2.stop() is True and proc.calls[0] == "terminate"
    # job_factory explicitly disabled
    mgr3, popen3, _h3, _c3, *_ = make_manager(tmp_path / "none", job_factory=None)
    mgr3.ensure_running()
    assert mgr3._job is None


def test_default_job_factory_returns_none_without_real_handle():
    """The default (real) job factory is a no-op when the Popen object has no OS handle —
    offline test doubles are never touched by win32job."""
    assert vision._default_job_factory(FakeProc()) is None
    assert vision._default_job_factory(object()) is None


def test_wedged_child_survives_stop_and_is_retried_not_forgotten(tmp_path):
    """L1: terminate + kill both fail during a failed start -> the child stays tracked (child,
    owned pid, pid file, Job Object), the error says 'could not stop pid N', a later stop()
    retries and cleans up once it dies."""
    class WedgedProc(FakeProc):
        def __init__(self, pid=8123):
            super().__init__(pid=pid)
            self.fail_term = True
            self.fail_kill = True

        def terminate(self):
            if self.fail_term:
                self.calls.append("terminate")
                raise OSError("access denied")
            super().terminate()

        def kill(self):
            if self.fail_kill:
                self.calls.append("kill")
                raise OSError("access denied")
            super().kill()

    proc = WedgedProc()
    jobs = JobRecorder()
    mgr, popen, health, clock, *_ = make_manager(
        tmp_path, popen_factory=PopenRecorder(proc=proc), job_factory=jobs,
        health_get=HealthStub(script=[REFUSED], default=LOADING),
        start_timeout_s=1.0, poll_interval_s=0.25,
    )
    with pytest.raises(VlmUnavailable) as info:
        mgr.ensure_running()
    assert info.value.kind == "start_timeout"
    assert "could not stop pid 8123" in str(info.value)
    assert mgr._child is proc and mgr._owned_pid == 8123
    assert Path(mgr.pid_path).exists()
    assert mgr._job is jobs.jobs[0] and mgr._job.closed is False
    assert mgr.status()["running"] is True
    # a later ensure_running() retries the stop and reports the same failure (no spawn)
    with pytest.raises(VlmUnavailable) as again:
        mgr.ensure_running()
    assert again.value.kind == "spawn_failed" and "could not stop pid 8123" in str(again.value)
    assert len(popen.calls) == 1
    # a later stop() retries; once the process can be killed everything is cleaned up
    assert mgr.stop() is False
    assert mgr._child is proc and Path(mgr.pid_path).exists()
    proc.fail_term = False
    proc.fail_kill = False
    assert mgr.stop() is True
    assert mgr._child is None and mgr._owned_pid is None
    assert not Path(mgr.pid_path).exists()
    assert mgr._job is None and jobs.jobs[0].closed is True
    assert mgr.status()["running"] is False


def test_proxy_env_is_ignored_for_backend_and_health_get(monkeypatch):
    """L7: HTTP_PROXY / http_proxy never route localhost VLM traffic through a proxy."""
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.setattr(vision, "_OPENER", None)  # rebuild the opener with the env poisoned
    opener = vision.no_proxy_opener()
    # ProxyHandler({}) registers no *_open methods, so the opener carries no proxy handler at
    # all; a default opener built with the same env DOES get a ProxyHandler (test discriminates)
    assert not any(type(h).__name__ == "ProxyHandler" for h in opener.handlers)
    default_opener = urllib.request.build_opener()
    assert any(type(h).__name__ == "ProxyHandler" for h in default_opener.handlers)
    with _StubServer(lambda body: ok_reply()) as stub:
        backend = LlamaServerBackend(stub.url, timeout_s=5)
        assert backend.analyze(jpeg_bytes()) == OK_CONTENT  # would fail via the proxy
        code, body = vision._default_health_get(stub.url + "/health", 2.0)
        assert code == 200 and json.loads(body)["status"] == "ok"
        assert stub.gets == ["/health"]
    # a poisoned _OPENER is rebuilt lazily on next use
    monkeypatch.setattr(vision, "_OPENER", None)
    with _StubServer(lambda body: ok_reply()) as stub:
        assert LlamaServerBackend(stub.url, timeout_s=5).analyze(jpeg_bytes()) == OK_CONTENT


def test_default_vram_probe_and_health_get_are_callable():
    # Smoke only: never spawns anything. nvidia-smi may or may not exist on this host.
    value = vision.default_vram_probe()
    assert value is None or value >= 0
    port = _closed_port()
    with pytest.raises(Exception):
        vision._default_health_get(f"http://127.0.0.1:{port}/health", 1.0)
    assert vision.port_free(port) is True

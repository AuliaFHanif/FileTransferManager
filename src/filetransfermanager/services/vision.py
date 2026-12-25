"""Qt-free vision backend, local llama-server lifecycle and preview builder (plan §3.3, T4).

Public surface
- Errors: ``VlmError`` (``.kind`` in {'http','timeout','bad_response'}, ``.status`` for HTTP),
  ``VlmUnavailable(VlmError)`` (``.kind`` in {'refused','vram','port_busy','spawn_failed',
  'start_timeout','missing_model'}), ``PreviewError`` (undecodable / unreadable image).
- ``make_preview(path, max_px=640) -> (jpeg_bytes, (w, h))`` and ``data_uri(jpeg)``.
  Mirrors the T0 spike (``spikes/t0_vlm_bench.py``): Pillow + pillow-heif, EXIF transpose
  (``ImageOps.exif_transpose``), ``thumbnail`` to the max side with LANCZOS (never upscales),
  JPEG quality 85, ``optimize=True``. One documented deviation: alpha modes (RGBA / LA / PA,
  and palette images with transparency) are composited **onto white** before converting to RGB
  (the spike called ``convert("RGB")`` directly, which drops alpha); opaque images are identical.
- ``VlmBackend`` protocol: ``analyze(image_jpeg, *, meta=None) -> raw_text`` and
  ``analyze_messages(messages, *, meta=None) -> raw_text`` (the second is used by the tagger's
  repair retry). ``FakeVlmBackend`` is a scripted in-memory backend for tests.
- ``LlamaServerBackend(base_url='http://127.0.0.1:8091', timeout_s=120)``: POSTs
  ``/v1/chat/completions`` with the T0 request shape verbatim — ``messages`` =
  ``taxonomy.build_messages(data_uri)``, ``max_tokens=220``, ``temperature=0``,
  ``chat_template_kwargs={"enable_thinking": false}`` and **no** ``model`` field (T0 sent none;
  pass ``model=...`` to add one). Parses ``choices[0].message.content``.
- ``ServerManager(...)``: owns at most one spawned ``llama-server.exe`` process. Spawn flags are
  the T0 ones: ``-m model --mmproj mmproj --host 127.0.0.1 --port <p> -ngl 99 -c 4096 --no-webui``
  with ``CREATE_NO_WINDOW`` and stdout/stderr appended to a log **file** (never a pipe). The
  child is bound to a Windows **Job Object** with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` so a
  hard crash/kill of this process cannot leave a hung ``llama-server.exe`` holding VRAM.
  Identity: the pid file records ``{pid, port, host, exe, created, argv, started}`` where
  ``created`` is the process creation time (microseconds since the Unix epoch, from
  ``GetProcessTimes``) and ``argv`` the exact spawn command line. A pid file is adopted only
  when its contents match this manager's config AND the live pid's *actual* creation time
  equals the recorded one (Windows PID-reuse guard); the same creation-time check is repeated
  in ``stop()`` before the adopted pid is signalled. A pid file that is not provably this
  manager's own record is never deleted; a foreign pid is never signalled (``os.kill`` is never
  used on Windows: ``os.kill(pid, 0)`` terminates there). If a child/adopted pid survives every
  stop attempt it is kept tracked (with the pid file) and the next ``stop()``/``ensure_running()``
  retries; errors carry ``could not stop pid N``.

All HTTP is stdlib (``urllib.request``) through an opener with proxies disabled
(``ProxyHandler({})``) — the local VLM must never be routed through an ``HTTP_PROXY``; the venv
has no ``requests``.
"""
from __future__ import annotations

import base64
import errno
import http.client
import io
import json
import logging
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol, runtime_checkable

from filetransfermanager.core.taxonomy import build_messages
from filetransfermanager.services.media_index import register_heif_opener

logger = logging.getLogger(__name__)

__all__ = [
    "CREATE_NO_WINDOW",
    "DEFAULT_MAX_PX",
    "DEFAULT_PORT",
    "DEFAULT_BASE_URL",
    "DEFAULT_MAX_TOKENS",
    "THINK_OFF_KWARGS",
    "VLM_KINDS",
    "VLM_UNAVAILABLE_KINDS",
    "VlmError",
    "VlmUnavailable",
    "PreviewError",
    "make_preview",
    "data_uri",
    "VlmBackend",
    "FakeVlmBackend",
    "build_request_body",
    "LlamaServerBackend",
    "ServerManager",
    "default_vram_probe",
    "port_free",
    "no_proxy_opener",
]

CREATE_NO_WINDOW = 0x08000000
DEFAULT_MAX_PX = 640
PREVIEW_QUALITY = 85
DEFAULT_PORT = 8091
DEFAULT_HOST = "127.0.0.1"
DEFAULT_BASE_URL = f"http://{DEFAULT_HOST}:{DEFAULT_PORT}"
DEFAULT_MAX_TOKENS = 220
# Qwen3 templates: disable thinking tokens (T0 sent this exact dict and got no 400s).
THINK_OFF_KWARGS: dict[str, Any] = {"enable_thinking": False}

VLM_KINDS = frozenset({"http", "timeout", "bad_response"})
VLM_UNAVAILABLE_KINDS = frozenset({
    "refused", "vram", "port_busy", "spawn_failed", "start_timeout", "missing_model",
})


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------
class VlmError(Exception):
    """A vision request failed. ``.kind`` is 'http', 'timeout' or 'bad_response'.

    ``.status`` carries the HTTP status code for ``kind == 'http'`` (None when the request
    failed before an HTTP response, e.g. a non-timeout transport error).
    """

    def __init__(self, kind: str, detail: str = "", *, status: int | None = None) -> None:
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind
        self.detail = detail
        self.status = status


class VlmUnavailable(VlmError):
    """The vision server cannot be used. ``.kind`` is one of ``VLM_UNAVAILABLE_KINDS``."""

    def __init__(self, kind: str, detail: str = "", *, status: int | None = None) -> None:
        super().__init__(kind, detail, status=status)


class PreviewError(Exception):
    """An image could not be decoded into a preview JPEG (corrupt/truncated/unreadable)."""


# ---------------------------------------------------------------------------
# Preview builder
# ---------------------------------------------------------------------------
def _to_rgb(im):
    """Convert any Pillow image to RGB, compositing alpha onto a white background."""
    from PIL import Image

    has_alpha = im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info)
    if has_alpha:
        rgba = im.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    if im.mode != "RGB":
        return im.convert("RGB")
    return im


def make_preview(path: str | os.PathLike[str], max_px: int = DEFAULT_MAX_PX) -> tuple[bytes, tuple[int, int]]:
    """Decode ``path`` into a preview JPEG (bytes) plus its stored ``(width, height)``.

    EXIF orientation is applied first (``ImageOps.exif_transpose``), alpha is flattened onto
    white, the image is scaled down to fit ``max_px`` on its longest side with LANCZOS and
    **never upscaled**, then encoded as JPEG quality 85. Raises ``PreviewError`` for anything
    that cannot be decoded (corrupt, truncated, unreadable, missing).
    """
    try:
        max_side = int(max_px)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"max_px must be a positive int: {max_px!r}") from exc
    if max_side < 1:
        raise ValueError(f"max_px must be a positive int: {max_px!r}")
    register_heif_opener()
    from PIL import Image, ImageOps

    try:
        with Image.open(path) as src:
            try:
                im = ImageOps.exif_transpose(src)
            except Exception:
                im = src  # broken EXIF block: keep the raw orientation rather than failing
            rgb = _to_rgb(im)
            rgb.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            size = (int(rgb.size[0]), int(rgb.size[1]))
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=PREVIEW_QUALITY, optimize=True)
            jpeg = buf.getvalue()
    except PreviewError:
        raise
    except Exception as exc:
        raise PreviewError(f"{type(exc).__name__}: {exc}") from exc
    if not jpeg:
        raise PreviewError("encoder produced an empty preview")
    return jpeg, size


def data_uri(jpeg: bytes) -> str:
    """``data:image/jpeg;base64,…`` for the OpenAI-style ``image_url`` content part."""
    return "data:image/jpeg;base64," + base64.b64encode(bytes(jpeg)).decode("ascii")


# ---------------------------------------------------------------------------
# Backend protocol + fakes
# ---------------------------------------------------------------------------
@runtime_checkable
class VlmBackend(Protocol):
    """A source of raw model replies (text that ``taxonomy.parse_analysis`` validates)."""

    def analyze(self, image_jpeg: bytes, *, meta: dict | None = None) -> str:
        """Analyse one preview JPEG and return the raw reply text."""
        ...

    def analyze_messages(self, messages: list[dict], *, meta: dict | None = None) -> str:
        """Send an explicit chat ``messages`` list (used for the repair retry) and return text."""
        ...


class FakeVlmBackend:
    """Scripted in-memory ``VlmBackend`` for tests.

    - ``responses``: iterable consumed one item per call. An item may be a ``str`` (returned),
      a ``BaseException`` instance (raised) or a callable ``fn(messages, meta)`` whose result is
      used the same way.
    - When the script is exhausted, ``default`` is used (same item types); with no default a
      ``VlmError('bad_response')`` is raised.
    - ``gates``: optional list of ``threading.Event`` indexed by call number. Before replying,
      call *n* sets ``entered = n + 1`` (notifying ``wait_entered``) and then blocks on
      ``gates[n].wait()`` — lets tests hold an in-flight request while calling pause/cancel.
    - ``on_call``: optional callable invoked after the gate opens, before the reply is returned
      (e.g. to advance a fake clock by a fixed per-item cost).
    - ``calls`` records every call: ``{"method", "messages", "meta", "image_bytes"}``.
    """

    def __init__(self, responses: Iterable[Any] | None = None, *, default: Any = None,
                 gates: list[threading.Event | None] | None = None,
                 on_call: Callable[[], None] | None = None) -> None:
        self._responses: deque[Any] = deque(responses or [])
        self.default = default
        self.gates = list(gates) if gates is not None else []
        self.on_call = on_call
        self.calls: list[dict[str, Any]] = []
        self.entered = 0
        self._cond = threading.Condition()

    # -- test helpers -------------------------------------------------------
    def wait_entered(self, count: int, timeout: float = 5.0) -> bool:
        """Block until at least ``count`` calls have started (Event/Condition barrier)."""
        with self._cond:
            return self._cond.wait_for(lambda: self.entered >= count, timeout)

    @property
    def call_count(self) -> int:
        with self._cond:
            return len(self.calls)

    # -- VlmBackend ---------------------------------------------------------
    def analyze(self, image_jpeg: bytes, *, meta: dict | None = None) -> str:
        if not isinstance(image_jpeg, (bytes, bytearray)) or not image_jpeg:
            raise ValueError("image_jpeg must be non-empty bytes")
        messages = build_messages(data_uri(bytes(image_jpeg)))
        return self._invoke("analyze", messages, meta, len(image_jpeg))

    def analyze_messages(self, messages: list[dict], *, meta: dict | None = None) -> str:
        return self._invoke("analyze_messages", messages, meta, None)

    # -- internals ----------------------------------------------------------
    def _invoke(self, method: str, messages: list[dict], meta: dict | None,
                image_bytes: int | None) -> str:
        with self._cond:
            index = len(self.calls)
            self.calls.append({
                "method": method,
                "messages": messages,
                "meta": dict(meta or {}),
                "image_bytes": image_bytes,
            })
            self.entered = index + 1
            self._cond.notify_all()
        gate = self.gates[index] if index < len(self.gates) else None
        if gate is not None:
            gate.wait()
        if self.on_call is not None:
            self.on_call()
        item = self._next_item(messages, meta or {})
        if isinstance(item, BaseException):
            raise item
        return item

    def _next_item(self, messages: list[dict], meta: dict) -> Any:
        if self._responses:
            item: Any = self._responses.popleft()
        elif self.default is not None:
            item = self.default
        else:
            raise VlmError("bad_response", "FakeVlmBackend script exhausted")
        if callable(item) and not isinstance(item, type):
            item = item(messages, meta)
        if isinstance(item, BaseException):
            return item
        if item is None:
            raise VlmError("bad_response", "FakeVlmBackend script returned None")
        return item if isinstance(item, str) else str(item)


# ---------------------------------------------------------------------------
# llama-server HTTP backend
# ---------------------------------------------------------------------------
def build_request_body(messages: list[dict], *, max_tokens: int = DEFAULT_MAX_TOKENS,
                       model: str | None = None) -> dict[str, Any]:
    """The T0 request body: messages + max_tokens 220 + temperature 0 + thinking off.

    No ``model`` key by default (T0 sent none and llama-server accepted it); pass ``model`` to
    add one explicitly.
    """
    body: dict[str, Any] = {
        "messages": messages,
        "max_tokens": int(max_tokens),
        "temperature": 0,
        "chat_template_kwargs": dict(THINK_OFF_KWARGS),
    }
    if model:
        body["model"] = str(model)
    return body


def _extract_message_content(parsed: Any) -> str:
    if not isinstance(parsed, dict):
        raise VlmError("bad_response", "response body is not a JSON object")
    choices = parsed.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise VlmError("bad_response", "response has no choices")
    message = choices[0].get("message")
    if not isinstance(message, dict):
        raise VlmError("bad_response", "response choice has no message")
    content = message.get("content")
    if content is None:
        content = ""
    if isinstance(content, list):
        content = "".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    if not isinstance(content, str):
        raise VlmError("bad_response", f"message content is not text: {type(content).__name__}")
    return content


# ---------------------------------------------------------------------------
# HTTP opener (proxies disabled)
# ---------------------------------------------------------------------------
_OPENER: Any = None
_OPENER_LOCK = threading.Lock()


def no_proxy_opener() -> Any:
    """Process-wide ``urllib`` opener with ``ProxyHandler({})`` — never uses a proxy.

    Built once (lazily). Used for both the completions POST and the ``/health`` GET so a
    system/``HTTP_PROXY`` setting can never route localhost VLM traffic to a proxy.
    """
    global _OPENER
    if _OPENER is None:
        with _OPENER_LOCK:
            if _OPENER is None:
                _OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return _OPENER


class LlamaServerBackend:
    """OpenAI-compatible multimodal client for a local ``llama-server`` (stdlib HTTP only)."""

    def __init__(self, base_url: str = DEFAULT_BASE_URL, timeout_s: float = 120.0, *,
                 max_tokens: int = DEFAULT_MAX_TOKENS, model: str | None = None) -> None:
        self.base_url = str(base_url).rstrip("/")
        self.timeout_s = float(timeout_s)
        self.max_tokens = int(max_tokens)
        self.model = model
        self.url = self.base_url + "/v1/chat/completions"

    def analyze(self, image_jpeg: bytes, *, meta: dict | None = None) -> str:
        if not isinstance(image_jpeg, (bytes, bytearray)) or not image_jpeg:
            raise ValueError("image_jpeg must be non-empty bytes")
        return self._post(build_messages(data_uri(bytes(image_jpeg))))

    def analyze_messages(self, messages: list[dict], *, meta: dict | None = None) -> str:
        if not isinstance(messages, (list, tuple)) or not messages:
            raise ValueError("messages must be a non-empty list")
        return self._post([dict(m) for m in messages])

    def _post(self, messages: list[dict]) -> str:
        payload = build_request_body(messages, max_tokens=self.max_tokens, model=self.model)
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.url, data=data, method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        try:
            with no_proxy_opener().open(req, timeout=self.timeout_s) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:500]
            except Exception:
                pass
            raise VlmError("http", f"HTTP {exc.code}: {detail}".strip(), status=int(exc.code)) from exc
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, (TimeoutError, OSError)) and (
                isinstance(reason, TimeoutError) or getattr(reason, "errno", None) == errno.ETIMEDOUT
            ):
                raise VlmError("timeout", f"request timed out after {self.timeout_s:g}s") from exc
            if isinstance(reason, ConnectionError) or getattr(reason, "errno", None) in (
                errno.ECONNREFUSED, errno.ECONNRESET, errno.ECONNABORTED,
            ):
                raise VlmUnavailable("refused", f"connection refused/reset: {reason}") from exc
            raise VlmError("http", f"request failed: {reason}") from exc
        except TimeoutError as exc:
            raise VlmError("timeout", f"request timed out after {self.timeout_s:g}s") from exc
        except ConnectionError as exc:
            raise VlmUnavailable("refused", f"connection refused/reset: {exc}") from exc
        except (http.client.HTTPException, OSError) as exc:
            raise VlmError("bad_response", f"response read failed: {type(exc).__name__}: {exc}") from exc
        try:
            parsed = json.loads(raw.decode("utf-8", "replace"))
        except ValueError as exc:
            raise VlmError("bad_response", f"response body is not JSON: {raw[:120]!r}") from exc
        return _extract_message_content(parsed)


# ---------------------------------------------------------------------------
# ServerManager
# ---------------------------------------------------------------------------
def _utc_stamp() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _default_health_get(url: str, timeout: float = 3.0) -> tuple[int, str]:
    """GET ``url``; returns ``(status, body)`` for any HTTP response. Raises when no HTTP
    answer arrived (connection refused, timeout, ...). Uses the no-proxy opener."""
    req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
    try:
        with no_proxy_opener().open(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200)), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:
            body = ""
        return int(exc.code), body


def default_vram_probe() -> float | None:
    """Free VRAM of GPU 0 in MiB via ``nvidia-smi`` (5 s timeout); None when unavailable."""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except Exception:
        return None
    if out.returncode != 0:
        return None
    for line in out.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            return float(line)
        except ValueError:
            continue
    return None


def _default_pid_alive(pid: int) -> bool:
    """True when ``pid`` is a live process. Never signals the process (Windows-safe)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        # On Windows os.kill(pid, 0) calls TerminateProcess(pid, 0) — NEVER use it to probe.
        try:
            import pywintypes
            import win32api
            import win32con
            import win32process
        except Exception:
            return False
        try:
            handle = win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        except Exception:
            return False
        try:
            return int(win32process.GetExitCodeProcess(handle)) == 259  # STILL_ACTIVE
        except Exception:
            return False
        finally:
            try:
                win32api.CloseHandle(handle)
            except Exception:
                pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _default_signal_pid(pid: int) -> None:
    """Terminate a process by id. ONLY called for the pid in the manager's own pid file."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return
    if pid <= 0:
        return
    if os.name == "nt":
        try:
            import win32api
            import win32con
        except Exception:
            return
        try:
            handle = win32api.OpenProcess(win32con.PROCESS_TERMINATE, False, pid)
        except Exception:
            return
        try:
            win32api.TerminateProcess(handle, 1)
        finally:
            try:
                win32api.CloseHandle(handle)
            except Exception:
                pass
        return
    import signal

    try:
        os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass


def port_free(port: int, host: str = DEFAULT_HOST) -> bool:
    """True when nothing accepts TCP connections on ``host:port`` (connect probe)."""
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(0.5)
    try:
        return sock.connect_ex((host, int(port))) != 0
    finally:
        sock.close()


# ---------------------------------------------------------------------------
# Process identity (creation time) + Job Object helpers
# ---------------------------------------------------------------------------
def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(round(value)) if value == value else None  # NaN guard
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            try:
                return int(float(text))
            except ValueError:
                return None
    return None


def created_to_int(value: Any) -> int | None:
    """Normalize a process creation time to integer microseconds since the Unix epoch.

    Accepts an int/float already in microseconds, a numeric string, or a datetime-like object
    (``pywintypes.datetime`` from ``GetProcessTimes``). Missing/unusable -> None.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return _int_or_none(value)
    if isinstance(value, str):
        return _int_or_none(value)
    timestamp = getattr(value, "timestamp", None)
    if callable(timestamp):
        try:
            return int(round(float(timestamp()) * 1_000_000))
        except Exception:
            return None
    return None


def _same_path(left: str, right: str) -> bool:
    try:
        return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))
    except Exception:
        return False


def _default_process_created(pid: int) -> int | None:
    """Creation time (int microseconds) of the live process ``pid``, or None when it cannot
    be queried. Windows: OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION) + GetProcessTimes;
    never signals the process. POSIX: None (the identity guard is Windows-only)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0 or os.name != "nt":
        return None
    try:
        import win32api
        import win32con
        import win32process
    except Exception:
        return None
    try:
        handle = win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    except Exception:
        return None
    try:
        times = win32process.GetProcessTimes(handle)
        return created_to_int(times.get("CreationTime") if isinstance(times, dict) else None)
    except Exception:
        return None
    finally:
        try:
            win32api.CloseHandle(handle)
        except Exception:
            pass


def _default_child_created(proc: Any) -> int | None:
    """Creation time of a freshly spawned Popen child (via its own handle, falling back to a
    pid lookup)."""
    handle = getattr(proc, "_handle", None)
    if handle is not None and os.name == "nt":
        try:
            import win32process
            times = win32process.GetProcessTimes(handle)
            value = created_to_int(times.get("CreationTime") if isinstance(times, dict) else None)
            if value is not None:
                return value
        except Exception:
            pass
    return _default_process_created(getattr(proc, "pid", 0))


def _default_job_factory(proc: Any) -> Any:
    """Bind a spawned child to a Windows Job Object with ``KILL_ON_JOB_CLOSE`` so a hard
    crash/kill of this process cannot leave ``llama-server.exe`` holding VRAM. Returns the
    job handle (keep it for the manager's lifetime; closing it kills the child) or None when
    unsupported/unavailable. Assignment failures are logged and ignored (spawn still succeeds);
    the machine or a test runner may already hold the process in a job."""
    if os.name != "nt":
        return None
    handle = getattr(proc, "_handle", None)
    if handle is None:
        return None
    try:
        import win32job
    except Exception:
        logger.warning("win32job unavailable; llama-server will not be job-bound", exc_info=True)
        return None
    job = None
    try:
        job = win32job.CreateJobObject(None, "")
        info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        flags = int(info["BasicLimitInformation"]["LimitFlags"]) | int(
            win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
        info["BasicLimitInformation"]["LimitFlags"] = flags
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
        win32job.AssignProcessToJobObject(job, handle)
        return job
    except Exception:
        logger.warning("could not bind llama-server to a Job Object; continuing without it",
                       exc_info=True)
        if job is not None:
            try:
                job.Close()
            except Exception:
                pass
        return None



class ServerManager:
    """Spawns, reuses and stops one local ``llama-server.exe`` (plan §3.3).

    ``ensure_running()`` order: (1) missing exe/model/mmproj -> ``VlmUnavailable('missing_model')``;
    (2) own pid file naming a live process whose creation time matches the record + ``/health``
    ok -> reuse (adopt the pid); (3) something HTTP-answers on the port ->
    ``VlmUnavailable('port_busy')``; (4) free VRAM (``vram_probe``) below ``min_free_vram_mib``
    -> ``VlmUnavailable('vram')``; (5) spawn with ``CREATE_NO_WINDOW`` and stdout/stderr
    appended to ``log_path`` (a file, never a pipe), bind the child to a Job Object with
    ``KILL_ON_JOB_CLOSE`` and write the pid file ``{pid, port, host, exe, created, argv,
    started}`` atomically; (6) poll ``GET /health`` until ``{"status":"ok"}`` or
    ``start_timeout_s`` -> early exit ``VlmUnavailable('spawn_failed')``, timeout stops the own
    child and raises ``VlmUnavailable('start_timeout')``.

    Ownership rules: the only processes ever signalled are (a) the Popen child this manager
    spawned (guarded by its handle) and (b) the pid recorded in this manager's own pid file
    *and* whose live creation time still equals the recorded one (re-checked in ``stop()`` —
    Windows PID-reuse guard). A pid file that is not provably this manager's record (foreign
    port/exe, missing exe/created, corrupt) is never adopted and never deleted. If a child or
    adopted pid survives every stop attempt, it stays tracked with its pid file so a later
    ``stop()``/``ensure_running()`` retries, and failure details say ``could not stop pid N``.

    ``stop()`` terminates the child (grace ``stop_grace_s``) then kills it (or signals the
    adopted pid, bounded), removes the pid file only when it is still that pid's own record,
    closes the log and Job Object handles, and is idempotent. ``maybe_unload_idle()`` stops the
    server after ``idle_unload_s`` without ``touch()``. Injectable seams for tests:
    ``vram_probe``, ``popen_factory``, ``health_get``, ``now``, ``sleep``, ``pid_alive``,
    ``signal_pid``, ``process_created`` (pid -> creation time), ``child_created`` (Popen ->
    creation time), ``job_factory`` (Popen -> job handle).
    """

    def __init__(self, server_exe: str | os.PathLike[str], model_path: str | os.PathLike[str],
                 mmproj_path: str | os.PathLike[str], *, port: int = DEFAULT_PORT, ngl: int = 99,
                 ctx: int = 4096, host: str = DEFAULT_HOST,
                 log_path: str | os.PathLike[str] | None = None,
                 pid_path: str | os.PathLike[str] | None = None,
                 idle_unload_s: float = 600, min_free_vram_mib: float = 4900,
                 start_timeout_s: float = 180,
                 vram_probe: Callable[[], float | None] | None = None,
                 popen_factory: Callable[..., Any] = subprocess.Popen,
                 health_get: Callable[[str, float], tuple[int, str]] | None = None,
                 now: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep,
                 pid_alive: Callable[[int], bool] | None = None,
                 signal_pid: Callable[[int], None] | None = None,
                 process_created: Callable[[int], Any] | None = None,
                 child_created: Callable[[Any], Any] | None = None,
                 job_factory: Callable[[Any], Any] | None = _default_job_factory,
                 poll_interval_s: float = 0.25, stop_grace_s: float = 5.0,
                 health_timeout_s: float = 1.0) -> None:
        self.server_exe = str(server_exe)
        self.model_path = str(model_path)
        self.mmproj_path = str(mmproj_path)
        self.port = int(port)
        self.ngl = int(ngl)
        self.ctx = int(ctx)
        self.host = str(host)
        self.log_path = str(log_path) if log_path is not None else None
        self.pid_path = str(pid_path) if pid_path is not None else None
        self.idle_unload_s = float(idle_unload_s)
        self.min_free_vram_mib = float(min_free_vram_mib)
        self.start_timeout_s = float(start_timeout_s)
        self.vram_probe = vram_probe if vram_probe is not None else default_vram_probe
        self.popen_factory = popen_factory
        self.health_get = health_get if health_get is not None else _default_health_get
        self.now = now
        self.sleep = sleep
        self.pid_alive = pid_alive if pid_alive is not None else _default_pid_alive
        self.signal_pid = signal_pid if signal_pid is not None else _default_signal_pid
        self.process_created = process_created if process_created is not None else _default_process_created
        self.child_created = child_created if child_created is not None else _default_child_created
        self.job_factory = job_factory
        self.poll_interval_s = float(poll_interval_s)
        self.stop_grace_s = float(stop_grace_s)
        self.health_timeout_s = float(health_timeout_s)
        # _op_lock serialises ensure/stop/maybe_unload; _state_lock guards the small state
        # fields so status() never blocks behind a slow spawn.
        self._op_lock = threading.RLock()
        self._state_lock = threading.Lock()
        self._child: Any = None
        self._owned_pid: int | None = None
        self._owned_created: int | None = None
        self._log_handle: Any = None
        self._job: Any = None
        self._started_mono: float | None = None
        self._last_used: float | None = None
        self._starts = 0
        # pid we last wrote into pid_path ourselves (lets cleanup recognise a file we wrote
        # even if no creation time could be recorded for it)
        self._spawned_file_pid: int | None = None

    # -- URLs / argv --------------------------------------------------------
    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def health_url(self) -> str:
        return self.base_url + "/health"

    def argv(self) -> list[str]:
        """Exact T0 spawn flags."""
        return [
            self.server_exe, "-m", self.model_path, "--mmproj", self.mmproj_path,
            "--host", self.host, "--port", str(self.port),
            "-ngl", str(self.ngl), "-c", str(self.ctx), "--no-webui",
        ]

    # -- health / port probes ----------------------------------------------
    def _probe_health(self) -> tuple[bool, str]:
        try:
            res = self.health_get(self.health_url, self.health_timeout_s)
        except Exception as exc:
            return False, f"no response: {type(exc).__name__}: {exc}"
        if not (isinstance(res, (tuple, list)) and len(res) == 2):
            return False, f"unexpected health response: {res!r}"
        code, body = res
        try:
            code = int(code)
        except (TypeError, ValueError):
            return False, f"bad health status: {code!r}"
        if code != 200:
            return False, f"health HTTP {code}"
        try:
            data = json.loads(body)
        except Exception:
            return False, f"health body is not JSON: {str(body)[:80]!r}"
        status = data.get("status") if isinstance(data, dict) else None
        return (status == "ok"), f"health status={status!r}"

    def _port_answers(self) -> bool:
        """True when *anything* HTTP-answers on the port (probes ``GET /health``)."""
        try:
            res = self.health_get(self.health_url, self.health_timeout_s)
        except Exception:
            return False
        return isinstance(res, (tuple, list)) and len(res) == 2

    def _free_vram_mib(self) -> float | None:
        probe = self.vram_probe
        try:
            value = probe() if callable(probe) else probe
        except Exception:
            return None
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    # -- pid file -----------------------------------------------------------
    def _read_pid_file(self) -> dict | None:
        if not self.pid_path:
            return None
        try:
            with open(self.pid_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    def _write_pid_file(self, pid: int, *, created: int | None = None,
                        argv: list[str] | None = None) -> None:
        if not self.pid_path:
            return
        path = Path(self.pid_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "pid": int(pid), "port": self.port, "host": self.host, "exe": self.server_exe,
            "created": created, "argv": list(argv) if argv is not None else [],
            "started": _utc_stamp(),
        }
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp, path)  # atomic
        self._spawned_file_pid = int(pid)

    def _pid_file_config_matches(self, data: Any) -> bool:
        """Content check: the record names this manager's config (pid > 0, our port, our exe)."""
        if not isinstance(data, dict):
            return False
        pid = _int_or_none(data.get("pid"))
        if pid is None or pid <= 0:
            return False
        if _int_or_none(data.get("port")) != self.port:
            return False
        exe = data.get("exe")
        if not isinstance(exe, str) or not exe.strip():
            return False
        return _same_path(exe, self.server_exe)

    def _pid_file_is_ours(self, data: Any) -> bool:
        """Provable ownership by content: config match + a recorded creation time. A file
        without ``exe`` or ``created`` is treated as foreign."""
        if not isinstance(data, dict) or not self._pid_file_config_matches(data):
            return False
        return created_to_int(data.get("created")) is not None

    def _remove_pid_file(self, *, only_pid: int | None = None) -> bool:
        """Delete the pid file only when it is provably this manager's own record (exe + port
        match and a creation time recorded, plus the pid match when ``only_pid`` is given, or
        a file this manager wrote itself). Foreign / corrupt / other-config files are left
        untouched. Returns True when a file was removed."""
        if not self.pid_path:
            return False
        data = self._read_pid_file()
        if not self._pid_file_config_matches(data):
            return False
        pid = _int_or_none(data.get("pid"))
        if only_pid is not None and pid != int(only_pid):
            return False
        if not self._pid_file_is_ours(data) and pid != self._spawned_file_pid:
            return False  # no creation time and not written by this manager: not provably ours
        try:
            os.remove(self.pid_path)
        except OSError:
            return False
        if pid == self._spawned_file_pid:
            self._spawned_file_pid = None
        return True

    def _argv_matches_port(self, argv: Any) -> bool:
        if not isinstance(argv, (list, tuple)):
            return False
        try:
            items = [str(item) for item in argv]
        except Exception:
            return False
        return any(items[i] == "--port" and items[i + 1] == str(self.port)
                   for i in range(len(items) - 1))

    def _identity_ok(self, pid: int, recorded_created: int | None) -> bool:
        """True when the live process ``pid`` has the recorded creation time (same process)."""
        if recorded_created is None:
            return False
        try:
            actual = created_to_int(self.process_created(pid))
        except Exception:
            actual = None
        return actual is not None and actual == recorded_created

    def _own_pid_from_file(self, data: dict | None) -> int | None:
        """pid of *our* running server as proven by the pid file record, or None.

        Requires: this manager's config (pid > 0, port, exe) + a recorded creation time; when
        ``argv`` is recorded it must contain ``--port <port>``; the pid must be alive; and the
        live process's actual creation time must equal the recorded one (Windows PID-reuse
        guard). Anything else -> None: never adopted, never signalled."""
        if not self._pid_file_is_ours(data):
            return None
        pid = _int_or_none(data.get("pid"))
        recorded = created_to_int(data.get("created"))
        if pid is None or recorded is None:
            return None
        if "argv" in data and not self._argv_matches_port(data.get("argv")):
            return None
        if not self._pid_alive_safe(pid):
            return None
        return pid if self._identity_ok(pid, recorded) else None

    # -- spawn / health wait / stop ----------------------------------------
    def _spawn(self) -> tuple[Any, Any, Any]:
        argv = self.argv()
        handle = None
        if self.log_path:
            log_dir = os.path.dirname(os.path.abspath(self.log_path))
            if log_dir:
                os.makedirs(log_dir, exist_ok=True)
            handle = open(self.log_path, "ab")  # append to a log file, never a pipe
        kwargs: dict[str, Any] = {
            "stdout": handle if handle is not None else subprocess.DEVNULL,
            "stderr": subprocess.STDOUT if handle is not None else subprocess.DEVNULL,
            "stdin": subprocess.DEVNULL,
        }
        if os.name == "nt":
            kwargs["creationflags"] = CREATE_NO_WINDOW
        try:
            proc = self.popen_factory(argv, **kwargs)
        except Exception as exc:
            if handle is not None:
                try:
                    handle.close()
                except Exception:
                    pass
            raise VlmUnavailable("spawn_failed", f"could not start llama-server: {type(exc).__name__}: {exc}") from exc
        job = None
        factory = self.job_factory
        if factory is not None:
            try:
                job = factory(proc)
            except Exception:
                logger.warning("job_factory raised; continuing without a Job Object", exc_info=True)
                job = None
        return proc, handle, job

    def _wait_health(self, proc: Any) -> tuple[bool, str]:
        deadline = self.now() + self.start_timeout_s
        max_polls = max(1, int(self.start_timeout_s / max(self.poll_interval_s, 0.01)) + 2)
        detail = ""
        for _ in range(max_polls):  # bounded, so a frozen injected clock can never loop forever
            rc = proc.poll()
            if rc is not None:
                return False, f"server exited early rc={rc}"
            ok, detail = self._probe_health()
            if ok:
                return True, detail
            if self.now() >= deadline:
                break
            self.sleep(self.poll_interval_s)
        return False, f"health timeout after {self.start_timeout_s:g}s ({detail})"

    def _stop_child(self, proc: Any) -> None:
        """terminate -> wait(grace) -> kill -> wait. Swallows errors; callers must re-check
        liveness with ``_child_alive``."""
        if proc is None:
            return
        try:
            if proc.poll() is not None:
                return
        except Exception:
            pass
        try:
            proc.terminate()
        except Exception:
            logger.debug("terminate() failed for llama-server child", exc_info=True)
        try:
            proc.wait(timeout=self.stop_grace_s)
            return
        except subprocess.TimeoutExpired:
            pass
        except Exception:
            pass
        try:
            proc.kill()
        except Exception:
            logger.debug("kill() failed for llama-server child", exc_info=True)
        try:
            proc.wait(timeout=self.stop_grace_s)
        except Exception:
            pass

    @staticmethod
    def _child_alive(proc: Any) -> bool:
        if proc is None:
            return False
        try:
            return proc.poll() is None
        except Exception:
            return True

    def _close_log_locked(self) -> None:
        """Close the parent's log handle. Caller holds ``_state_lock`` (or is single-threaded)."""
        handle = self._log_handle
        self._log_handle = None
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass

    def _close_job_locked(self) -> None:
        """Close the Job Object handle (KILL_ON_JOB_CLOSE kills any survivor). Caller holds
        ``_state_lock`` or is in a single-threaded cleanup path."""
        job = self._job
        self._job = None
        if job is None:
            return
        try:
            closer = getattr(job, "Close", None)
            if callable(closer):
                closer()
            else:
                import win32api
                win32api.CloseHandle(job)
        except Exception:
            logger.debug("closing the Job Object handle failed", exc_info=True)

    def _log_tail(self, limit: int = 600) -> str:
        if not self.log_path:
            return ""
        try:
            with open(self.log_path, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - limit))
                text = fh.read().decode("utf-8", "replace").strip()
        except OSError:
            return ""
        return f" | log tail: {text[-limit:]}" if text else ""

    def _is_running_locked(self) -> bool:
        child = self._child
        if child is not None:
            try:
                if child.poll() is None:
                    return True
            except Exception:
                pass
        if self._owned_pid is not None:
            try:
                return bool(self.pid_alive(self._owned_pid))
            except Exception:
                return False
        return False

    def _forget_child(self, pid: int | None) -> None:
        """Drop all state for a child that is confirmed dead."""
        if pid is not None:
            self._remove_pid_file(only_pid=int(pid))
        with self._state_lock:
            self._child = None
            self._owned_pid = None
            self._owned_created = None
            self._started_mono = None
            self._close_log_locked()
            self._close_job_locked()

    def _clear_owned(self) -> None:
        with self._state_lock:
            if self._child is None:
                self._owned_pid = None
                self._owned_created = None
                self._started_mono = None

    def _cleanup_failed_child(self, proc: Any, pid: int) -> str:
        """Stop and forget a child whose start failed. If the process survives every stop
        attempt its ownership, pid file and Job Object handle are KEPT so a later
        ``stop()``/``ensure_running()`` retries, and the returned suffix says so."""
        self._stop_child(proc)
        if self._child_alive(proc):
            logger.warning("could not stop llama-server pid %s after a failed start; keeping it for retry", pid)
            return f" | could not stop pid {pid}"
        self._forget_child(pid)
        return ""

    # -- public API ---------------------------------------------------------
    def ensure_running(self) -> dict:
        """Make sure our server is up (see class docstring for the ordered checks)."""
        with self._op_lock:
            with self._state_lock:
                child = self._child
                owned_pid = self._owned_pid
                owned_created = self._owned_created

            # a child we spawned earlier in this manager
            if child is not None:
                if self._child_alive(child) and self._probe_health()[0]:
                    self.touch()
                    return self.status()
                # our own child is alive but unhealthy (hung) or dead: stop it and respawn
                pid: int | None = None
                try:
                    pid = int(child.pid)
                except Exception:
                    pid = None
                self._stop_child(child)
                if self._child_alive(child):
                    # it survived terminate + kill: keep tracking it (L1) and report it
                    raise VlmUnavailable(
                        "spawn_failed", f"could not stop pid {pid}{self._log_tail()}")
                self._forget_child(pid)
            elif owned_pid is not None:
                if not self._pid_alive_safe(owned_pid):
                    self._clear_owned()  # adopted server is gone; the pid file is dropped below
                elif not self._identity_ok(owned_pid, owned_created):
                    # the adopted pid now belongs to another process (Windows PID reuse): never
                    # signal it; drop our record and the (own, stale) pid file
                    logger.warning("adopted pid %s no longer matches the recorded process "
                                   "(creation time); dropping it without signalling", owned_pid)
                    self._remove_pid_file(only_pid=owned_pid)
                    self._clear_owned()

            # (1) prerequisites
            missing = [
                label for label, path in (
                    ("server", self.server_exe), ("model", self.model_path), ("mmproj", self.mmproj_path),
                ) if not os.path.isfile(path)
            ]
            if missing:
                raise VlmUnavailable("missing_model", "missing vision runtime file(s): " + ", ".join(missing))

            # (2) our own pid file from an earlier manager instance + healthy -> reuse
            pid_info = self._read_pid_file()
            own_pid = self._own_pid_from_file(pid_info)
            if own_pid is not None:
                if self._probe_health()[0]:
                    created = created_to_int(pid_info.get("created") if isinstance(pid_info, dict) else None)
                    with self._state_lock:
                        already = (self._owned_pid == own_pid and self._started_mono is not None)
                        self._owned_pid = own_pid
                        self._owned_created = created
                        if not already:
                            self._started_mono = self.now()  # keep the first adoption time (L4)
                    self.touch()
                    return self.status()
                # alive but not healthy: never signal a pid we did not spawn here; our own
                # stale pid file is dropped so a fresh server can be started
            self._remove_pid_file()

            # (3) foreign process answering on the port
            if self._port_answers():
                raise VlmUnavailable("port_busy", f"port {self.port} is already used by another process")

            # (4) VRAM guard (None from the probe = nvidia-smi missing/unparseable -> skip)
            free_mib = self._free_vram_mib()
            if free_mib is not None and free_mib < self.min_free_vram_mib:
                raise VlmUnavailable(
                    "vram",
                    f"not enough free GPU memory: {free_mib:.0f} MiB free, need >= {self.min_free_vram_mib:.0f} MiB "
                    "— close other GPU apps: a stray or leftover llama-server.exe (check Task Manager) or the "
                    "LLM text server on port 11434, or lower ngl",
                )

            # (5) spawn
            proc, log_handle, job = self._spawn()
            pid = int(proc.pid)
            try:
                created = created_to_int(self.child_created(proc))
            except Exception:
                created = None
            with self._state_lock:
                self._child = proc
                self._owned_pid = pid
                self._owned_created = created
                self._log_handle = log_handle
                self._job = job
                self._started_mono = self.now()
                self._starts += 1
            try:
                self._write_pid_file(pid, created=created, argv=self.argv())
                ok, detail = self._wait_health(proc)
            except BaseException:
                self._cleanup_failed_child(proc, pid)
                raise
            if not ok:
                early = proc.poll() is not None
                early_rc = proc.returncode
                suffix = self._cleanup_failed_child(proc, pid)
                if early:
                    raise VlmUnavailable(
                        "spawn_failed", f"llama-server exited early rc={early_rc}{self._log_tail()}{suffix}")
                raise VlmUnavailable(
                    "start_timeout", f"llama-server not healthy: {detail}{self._log_tail()}{suffix}")
            self.touch()
            return self.status()

    def touch(self) -> None:
        """Record that the server was just used (resets the idle-unload clock)."""
        with self._state_lock:
            self._last_used = self.now()

    def stop(self) -> bool:
        """Stop the server we own.

        Returns True when a running server was stopped. False when nothing was running or the
        process survived every attempt — in that case its ownership, the pid file and the Job
        Object handle are KEPT so a later ``stop()``/``ensure_running()`` retries. Idempotent.
        """
        with self._op_lock:
            with self._state_lock:
                child = self._child
                owned_pid = self._owned_pid
                owned_created = self._owned_created
            if child is not None:
                alive_before = self._child_alive(child)
                try:
                    pid = int(child.pid)
                except Exception:
                    pid = None
                self._stop_child(child)
                if self._child_alive(child):
                    logger.warning("could not stop llama-server child pid %s; keeping it tracked for retry", pid)
                    return False
                self._forget_child(pid)
                return bool(alive_before)
            if owned_pid is not None and self._pid_alive_safe(owned_pid):
                if not self._identity_ok(owned_pid, owned_created):
                    # the adopted pid is now another process (PID reuse): never signal it
                    logger.warning("pid %s no longer matches the recorded process (creation time); "
                                   "not signalling", owned_pid)
                    self._remove_pid_file(only_pid=owned_pid)
                    self._clear_owned()
                    return False
                self._signal_pid_safe(owned_pid)
                deadline = self.now() + self.stop_grace_s
                max_polls = max(1, int(self.stop_grace_s / max(self.poll_interval_s, 0.01)) + 1)
                for _ in range(max_polls):  # bounded (frozen injected clock can never spin)
                    if not self._pid_alive_safe(owned_pid) or self.now() >= deadline:
                        break
                    self.sleep(self.poll_interval_s)
                if self._pid_alive_safe(owned_pid):
                    self._signal_pid_safe(owned_pid)
                if self._pid_alive_safe(owned_pid):
                    logger.warning("could not stop adopted llama-server pid %s; keeping it tracked for retry",
                                   owned_pid)
                    return False
                self._remove_pid_file(only_pid=owned_pid)
                self._clear_owned()
                return True
            # nothing we own is running: drop our own stale pid file (foreign files untouched)
            self._remove_pid_file()
            with self._state_lock:
                self._child = None
                self._owned_pid = None
                self._owned_created = None
                self._started_mono = None
                self._close_log_locked()
                self._close_job_locked()
            return False

    def _pid_alive_safe(self, pid: int) -> bool:
        try:
            return bool(self.pid_alive(pid))
        except Exception:
            return False

    def _signal_pid_safe(self, pid: int) -> None:
        try:
            self.signal_pid(pid)
        except Exception:
            logger.debug("signal_pid(%s) failed", pid, exc_info=True)

    def maybe_unload_idle(self, now: float | None = None) -> bool:
        """Stop the server when it has not been used for more than ``idle_unload_s``."""
        with self._op_lock:
            with self._state_lock:
                running = self._is_running_locked()
                last_used = self._last_used
            if not running or last_used is None:
                return False
            current = self.now() if now is None else float(now)
            if (current - last_used) <= self.idle_unload_s:
                return False
            return self.stop()

    def status(self) -> dict:
        """Snapshot of the manager state (never blocks behind a spawn).

        Keys: running, pid, port, host, url (base url), health_url, uptime_s (None when not
        running; an adopted server counts from the first adoption in this manager and keeps
        that time across repeated ``ensure_running()`` calls), last_used, idle_s, log_path,
        pid_path, starts (number of children spawned by this manager).
        """
        with self._state_lock:
            running = self._is_running_locked()
            pid: int | None = None
            if running:
                if self._child is not None:
                    try:
                        if self._child.poll() is None:
                            pid = int(self._child.pid)
                    except Exception:
                        pid = None
                if pid is None:
                    pid = self._owned_pid
            started = self._started_mono
            last_used = self._last_used
            starts = self._starts
        now = self.now()
        return {
            "running": bool(running),
            "pid": pid,
            "port": self.port,
            "host": self.host,
            "url": self.base_url,
            "health_url": self.health_url,
            "uptime_s": (max(0.0, now - started) if (running and started is not None) else None),
            "last_used": last_used,
            "idle_s": (max(0.0, now - last_used) if last_used is not None else None),
            "log_path": self.log_path,
            "pid_path": self.pid_path,
            "starts": starts,
        }

    # -- context manager: ensure running on enter, stop on exit -------------
    def __enter__(self) -> "ServerManager":
        self.ensure_running()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.stop()
        return False

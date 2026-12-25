#!/usr/bin/env python3
"""T0 spike — benchmark a local VLM (llama-server + GGUF + mmproj) on real FileTransferManager images.

Not product code: the prompt string and parser here are the T1 prototype of
`core/taxonomy.py` (prompt v1, strict JSON parse/validate/alias/normalize).

For one model directory (<model>/model.gguf + <model>/mmproj.gguf) and one preview
size it:
  1. builds EXIF-transposed JPEG previews (Pillow, max side --px, q85, base64 data URI)
     cached under <previews-dir>/<px>/<sample>.jpg
  2. starts `llama-server.exe` in the background on --port (log to file, never a pipe)
  3. waits for /health (<= --health-timeout), records load seconds and VRAM
  4. sends prompt v1 (system + image + text) sequentially to /v1/chat/completions
  5. parses/validates each reply, records status, wall ms, raw text, parsed fields
  6. repeats the first image once (cache / latency check)
  7. stops the server (terminate -> kill), verifies the port is free
  8. writes a results JSON (per-image rows + summary: median/p90, valid %, VRAM, hit rates)

Usage (run from the project root):
  .venv/Scripts/python.exe spikes/t0_vlm_bench.py \
      --server C:/Users/fhani/llama-cuda/llama-server.exe \
      --model-dir C:/models/vision/qwen3vl-4b --model-name qwen3vl-4b --px 640 \
      --samples-dir C:/Users/fhani/AppData/Local/hermes/cache/scratch/t0/samples \
      --out C:/Users/fhani/AppData/Local/hermes/cache/scratch/t0/results/qwen3vl-4b_640.json \
      --port 8092 --limit 0
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import socket
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# Taxonomy v1 + prompt v1 (verbatim from the plan §3.4; T1 moves this to core/taxonomy.py)
# ---------------------------------------------------------------------------
PROMPT_VERSION = 1

CATEGORIES = [
    "documents", "receipts", "screenshots", "people", "family", "food", "travel",
    "nature", "vehicles", "pets", "shopping", "home", "events", "work_study",
    "memes", "social", "other",
]
CATEGORY_ALIASES = {
    "document": "documents", "docs": "documents", "paper": "documents", "papers": "documents",
    "receipt": "receipts", "receipts_bills": "receipts", "invoice": "receipts", "bills": "receipts",
    "screenshot": "screenshots", "screen_capture": "screenshots",
    "people_selfie": "people", "selfie": "people", "person": "people", "portrait": "people",
    "friends": "family", "family_friends": "family",
    "food_drink": "food", "drink": "food", "foods": "food",
    "travel_places": "travel", "place": "travel", "places": "travel", "landscape": "travel",
    "nature_outdoors": "nature", "outdoors": "nature",
    "vehicle": "vehicles", "car": "vehicles", "cars": "vehicles",
    "pet": "pets", "animals": "pets", "animal": "pets",
    "shopping_products": "shopping", "product": "shopping", "products": "shopping",
    "home_interior": "home", "interior": "home",
    "event": "events", "celebration": "events", "celebrations": "events",
    "work_study": "work_study", "work": "work_study", "study": "work_study", "workstudy": "work_study",
    "meme": "memes", "art": "memes", "art_memes": "memes", "sticker": "memes", "stickers": "memes",
    "social_media": "social", "chat": "social", "messaging": "social",
    "misc": "other", "unknown": "other",
}
TEXT_KINDS = ["none", "receipt", "document", "id", "screenshot", "handwriting", "sign"]
TEXT_KIND_ALIASES = {"": "none", "null": "none", "no": "none", "text": "document", "printed": "document",
                     "photo": "none", "id_card": "id", "identity": "id", "card": "id"}

SYSTEM_PROMPT = "You are a precise image cataloguer. Reply with ONE JSON object only."

USER_PROMPT = """Classify this image for a personal photo/document library.
Return ONLY JSON: {"category": "<one of the categories>", "tags": ["<3-12 lowercase tags, 1-3 words>"],
 "caption": "<one English sentence, max 20 words>", "contains_text": true|false,
 "text_kind": "<none|receipt|document|id|screenshot|handwriting|sign>", "confidence": 0.0-1.0}
Categories: documents, receipts, screenshots, people, family, food, travel, nature, vehicles, pets,
shopping, home, events, work_study, memes, social, other
Rules: use screenshots only if the image is a screen capture; use memes for memes/stickers;
documents for photographed or scanned papers, forms, certificates, cards (KTP, KK, ijazah, passport);
receipts for invoices, receipts, payment proofs; tags describe visible things/places/activities/text topics."""


class AnalysisError(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def normalize_tag(tag) -> str | None:
    if not isinstance(tag, str):
        return None
    t = tag.strip().lower().lstrip("#").strip()
    t = re.sub(r"\s+", " ", t)
    if not t:
        return None
    if len(t.split(" ")) > 3:
        return None
    return t[:40]


def _find_json_object(text: str) -> str | None:
    """First balanced {...} in text (string-aware), or None."""
    start = text.find("{")
    while start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start:i + 1]
        start = text.find("{", start + 1)
    return None


def parse_analysis(text: str) -> dict:
    """Strict parse/validate/normalize of a model reply. Raises AnalysisError(code)."""
    if not isinstance(text, str) or not text.strip():
        raise AnalysisError("empty", "empty reply")
    cleaned = text.strip()
    # strip ``` fences
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned.strip())
    obj_str = _find_json_object(cleaned)
    if obj_str is None:
        raise AnalysisError("invalid_json", "no {...} object found")
    try:
        data = json.loads(obj_str)
    except json.JSONDecodeError as ex:
        raise AnalysisError("invalid_json", f"json decode: {ex}")
    if not isinstance(data, dict):
        raise AnalysisError("invalid_json", "not an object")

    # category
    cat_raw = data.get("category")
    if not isinstance(cat_raw, str) or not cat_raw.strip():
        raise AnalysisError("invalid_category", f"missing category: {cat_raw!r}")
    ckey = re.sub(r"[\s\-]+", "_", cat_raw.strip().lower())
    cat = ckey if ckey in CATEGORIES else CATEGORY_ALIASES.get(ckey)
    if cat is None:
        # display-style values like "Documents & Certificates": try the first word
        toks = [t for t in re.split(r"[^a-z]+", ckey) if t]
        first = toks[0] if toks else ""
        cat = first if first in CATEGORIES else CATEGORY_ALIASES.get(first, "other")

    # tags
    tags_raw = data.get("tags")
    if isinstance(tags_raw, str):
        tags_raw = [t for t in re.split(r"[,\n]", tags_raw)]
    if not isinstance(tags_raw, list):
        tags_raw = []
    tags, seen = [], set()
    for t in tags_raw:
        nt = normalize_tag(t)
        if nt and nt not in seen:
            seen.add(nt)
            tags.append(nt)
    tags = tags[:12]

    # caption
    caption = data.get("caption")
    if not isinstance(caption, str):
        caption = "" if caption is None else str(caption)
    caption = re.sub(r"\s+", " ", caption).strip()
    caption = caption[:140]

    # contains_text
    ct = data.get("contains_text")
    if isinstance(ct, str):
        ct = ct.strip().lower() in ("true", "yes", "1", "y")
    elif isinstance(ct, (int, float)):
        ct = bool(ct)
    elif not isinstance(ct, bool):
        ct = False

    # text_kind
    tk = data.get("text_kind")
    if not isinstance(tk, str):
        tk = "none"
    tk = tk.strip().lower()
    if tk not in TEXT_KINDS:
        tk = TEXT_KIND_ALIASES.get(tk)
        if tk is None:
            tk = "none" if not ct else "document"

    # confidence
    conf = data.get("confidence")
    try:
        conf = float(conf)
    except (TypeError, ValueError):
        conf = 0.0
    conf = max(0.0, min(1.0, conf))

    return {
        "valid": True,
        "category": cat,
        "category_raw": cat_raw,
        "tags": tags,
        "caption": caption,
        "contains_text": ct,
        "text_kind": tk,
        "confidence": conf,
        "json": obj_str,
    }


# ---------------------------------------------------------------------------
# Preview builder (Pillow + pillow-heif)
# ---------------------------------------------------------------------------
def make_preview_jpeg(path: str, max_px: int, quality: int = 85) -> bytes:
    from PIL import Image, ImageOps
    try:
        import pillow_heif  # noqa: F401
        pillow_heif.register_heif_opener()
    except Exception:
        pass
    with Image.open(path) as im:
        try:
            im = ImageOps.exif_transpose(im)
        except Exception:
            pass
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGB")
        elif im.mode != "RGB":
            im = im.convert("RGB")
        im.thumbnail((max_px, max_px), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=quality, optimize=True)
        return buf.getvalue()


def preview_size(im: "object") -> tuple[int, int]:
    return getattr(im, "size", (0, 0))


# ---------------------------------------------------------------------------
# GPU / process helpers
# ---------------------------------------------------------------------------
def vram_used_mib() -> float | None:
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        vals = [float(x.strip()) for x in out.stdout.strip().splitlines() if x.strip()]
        return max(vals) if vals else None
    except Exception:
        return None


def port_free(port: int, host: str = "127.0.0.1") -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(1.0)
    try:
        return s.connect_ex((host, port)) != 0
    finally:
        s.close()


def http_json(url: str, method: str = "GET", payload: dict | None = None, timeout: float = 10.0):
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as ex:
        body = ""
        try:
            body = ex.read().decode("utf-8", "replace")
        except Exception:
            pass
        return ex.code, body


def start_server(server: str, model_dir: str, port: int, log_path: str, ngl: int, ctx: int):
    model = os.path.join(model_dir, "model.gguf")
    mmproj = os.path.join(model_dir, "mmproj.gguf")
    if not os.path.isfile(server):
        raise RuntimeError(f"server binary missing: {server}")
    if not os.path.isfile(model) or not os.path.isfile(mmproj):
        raise RuntimeError(f"model/mmproj missing in {model_dir}")
    if not port_free(port):
        raise RuntimeError(f"port {port} is already in use (refusing to start)")
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    args = [
        server, "-m", model, "--mmproj", mmproj,
        "--host", "127.0.0.1", "--port", str(port),
        "-ngl", str(ngl), "-c", str(ctx), "--no-webui",
    ]
    logf = open(log_path, "wb")
    proc = subprocess.Popen(
        args, stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return proc, args, logf


def wait_health(port: int, proc: subprocess.Popen, timeout_s: float = 180.0):
    t0 = time.time()
    last = ""
    while time.time() - t0 < timeout_s:
        if proc.poll() is not None:
            return False, time.time() - t0, f"server exited early rc={proc.returncode}"
        try:
            code, body = http_json(f"http://127.0.0.1:{port}/health", timeout=3.0)
            last = f"{code} {body[:200]}"
            if code == 200:
                try:
                    if json.loads(body).get("status") in ("ok", "no slot available", None):
                        return True, time.time() - t0, body[:200]
                except Exception:
                    pass
        except Exception as ex:
            last = str(ex)
        time.sleep(0.5)
    return False, time.time() - t0, with_log_tail(f"health timeout after {timeout_s}s; last={last}")


def with_log_tail(msg: str, log_path: str | None = None, n: int = 1200) -> str:
    if not log_path or not os.path.isfile(log_path):
        return msg
    try:
        with open(log_path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - n))
            tail = f.read().decode("utf-8", "replace")
        return f"{msg} | log tail: {tail[-n:]}"
    except Exception:
        return msg


def stop_server(proc: subprocess.Popen, port: int, logf=None, grace_s: float = 5.0):
    stopped = False
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=grace_s)
            stopped = True
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=5)
                stopped = True
            except Exception:
                stopped = False
    else:
        stopped = True
    if logf is not None:
        try:
            logf.close()
        except Exception:
            pass
    # wait for the port to clear (up to 10 s)
    t0 = time.time()
    while time.time() - t0 < 10 and not port_free(port):
        time.sleep(0.3)
    return stopped, port_free(port)


# ---------------------------------------------------------------------------
# Request
# ---------------------------------------------------------------------------
def build_messages(data_uri: str) -> list:
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": data_uri}},
            {"type": "text", "text": USER_PROMPT},
        ]},
    ]


def ask(port: int, data_uri: str, timeout_s: float, extra_kwargs: dict | None, max_tokens: int = 220):
    body = {
        "messages": build_messages(data_uri),
        "max_tokens": max_tokens,
        "temperature": 0,
    }
    if extra_kwargs:
        body["chat_template_kwargs"] = extra_kwargs
    t0 = time.time()
    status, raw = http_json(f"http://127.0.0.1:{port}/v1/chat/completions", "POST", body, timeout=timeout_s)
    wall_ms = int(round((time.time() - t0) * 1000))
    if status == 400 and extra_kwargs:
        # server may reject chat_template_kwargs: retry without
        body.pop("chat_template_kwargs", None)
        t0 = time.time()
        status, raw = http_json(f"http://127.0.0.1:{port}/v1/chat/completions", "POST", body, timeout=timeout_s)
        wall_ms = int(round((time.time() - t0) * 1000))
    return status, raw, wall_ms


def extract_content(raw: str) -> tuple[str, dict]:
    """Returns (content_text, meta) from an /v1/chat/completions response body."""
    meta = {}
    try:
        data = json.loads(raw)
    except Exception:
        return "", {"parse_error": "response body is not JSON"}
    choices = data.get("choices") or []
    if not choices:
        return "", {"parse_error": "no choices", "body": raw[:300]}
    msg = choices[0].get("message") or {}
    content = msg.get("content") or ""
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    if msg.get("reasoning_content"):
        meta["reasoning_content"] = msg["reasoning_content"][:400]
        meta["had_reasoning"] = True
    if choices[0].get("finish_reason"):
        meta["finish_reason"] = choices[0]["finish_reason"]
    if data.get("usage"):
        meta["usage"] = data["usage"]
    meta["model"] = data.get("model")
    return content, meta


# ---------------------------------------------------------------------------
# Summary + heuristic hit rates
# ---------------------------------------------------------------------------
HITS = {
    "screenshots": (lambda m: m["label_group"] in ("screenshots", "screenshots_text"), {"screenshots"}),
    "screenshots_text": (lambda m: m["label_group"] == "screenshots_text", {"screenshots"}),
    "memes_social": (lambda m: m["label_group"] in ("memes_social", "memes", "twitter", "instagram", "telegram"),
                     {"memes", "social"}),
    "documents_papers": (lambda m: m["label_group"] in ("documents_papers", "photoscans", "photoscans_ja"),
                         {"documents"}),
    "documents_papers_receipts": (lambda m: m["label_group"] in ("documents_papers", "photoscans", "photoscans_ja"),
                                  {"documents", "receipts"}),
}


def _safe_cat(text: str):
    try:
        return parse_analysis(text)["category"]
    except Exception:
        return None


def summarize(rows: list, manifest_by_name: dict) -> dict:
    times = [r["wall_ms"] for r in rows if r.get("http_status") == 200]
    valid = [r for r in rows if r.get("valid_json")]
    out = {
        "n": len(rows),
        "n_ok": sum(1 for r in rows if r.get("http_status") == 200 and r.get("valid_json")),
        "n_http_200": sum(1 for r in rows if r.get("http_status") == 200),
        "valid_json": len(valid),
        "valid_json_pct": round(100.0 * len(valid) / len(rows), 1) if rows else 0.0,
        "http_errors": sum(1 for r in rows if r.get("http_status") != 200),
        "parse_errors": sum(1 for r in rows if r.get("http_status") == 200 and not r.get("valid_json")),
    }
    if times:
        st = sorted(times)
        out.update({
            "median_s": round(statistics.median(st) / 1000.0, 2),
            "p90_s": round(st[min(len(st) - 1, int(round(0.9 * (len(st) - 1))))] / 1000.0, 2),
            "mean_s": round(sum(st) / len(st) / 1000.0, 2),
            "min_s": round(st[0] / 1000.0, 2),
            "max_s": round(st[-1] / 1000.0, 2),
        })
    cats = {}
    for r in rows:
        if r.get("valid_json"):
            cats[r.get("category")] = cats.get(r.get("category"), 0) + 1
    out["category_distribution"] = dict(sorted(cats.items(), key=lambda kv: -kv[1]))
    # heuristic hit rates by label group
    hit_rates = {}
    for name, (pred, accept) in HITS.items():
        grp = [r for r in rows if pred(manifest_by_name.get(r["sample_file"], {}))]
        if grp:
            hits = sum(1 for r in grp if r.get("valid_json") and r.get("category") in accept)
            hit_rates[name] = {"hits": hits, "n": len(grp), "rate_pct": round(100.0 * hits / len(grp), 1)}
    out["hit_rates"] = hit_rates
    # per-group category breakdown
    by_group = {}
    for r in rows:
        g = manifest_by_name.get(r["sample_file"], {}).get("label_group", "?")
        d = by_group.setdefault(g, {})
        c = r.get("category") if r.get("valid_json") else "(invalid)"
        d[c] = d.get(c, 0) + 1
    out["by_label_group"] = by_group
    # text-doc specifics
    doc_rows = [r for r in rows if r.get("note") or manifest_by_name.get(r["sample_file"], {}).get("note")]
    out["noted_samples"] = [
        {"sample_file": r["sample_file"], "note": manifest_by_name.get(r["sample_file"], {}).get("note"),
         "category": r.get("category"), "contains_text": r.get("contains_text"),
         "text_kind": r.get("text_kind"), "tags": r.get("tags"), "caption": r.get("caption"),
         "valid_json": r.get("valid_json")}
        for r in doc_rows
    ]
    return out


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(description="T0 VLM benchmark spike")
    ap.add_argument("--server", default=r"C:\Users\fhani\llama-cuda\llama-server.exe")
    ap.add_argument("--model-dir", required=True)
    ap.add_argument("--model-name", required=True)
    ap.add_argument("--px", type=int, default=640)
    ap.add_argument("--samples-dir", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--preview-dir", default="")
    ap.add_argument("--port", type=int, default=8092)
    ap.add_argument("--limit", type=int, default=0, help="0 = all samples")
    ap.add_argument("--timeout", type=float, default=120.0, help="per-request timeout, seconds")
    ap.add_argument("--health-timeout", type=float, default=180.0)
    ap.add_argument("--ngl", type=int, default=99)
    ap.add_argument("--ctx", type=int, default=4096)
    ap.add_argument("--max-tokens", type=int, default=220)
    ap.add_argument("--think", choices=["off", "on", "default"], default="off",
                    help="chat_template_kwargs enable_thinking (qwen3 templates); default relates to off")
    ap.add_argument("--no-think-kwargs", action="store_true",
                    help="do not send chat_template_kwargs at all")
    ap.add_argument("--log", default="")
    args = ap.parse_args(argv)

    px = args.px
    samples_dir = os.path.abspath(args.samples_dir)
    manifest_path = os.path.join(samples_dir, "manifest.json")
    with open(manifest_path, encoding="utf-8") as f:
        manifest = json.load(f)
    if args.limit and args.limit > 0:
        manifest = manifest[:args.limit]
    manifest_by_name = {m["sample_file"]: m for m in manifest}
    preview_dir = args.preview_dir or os.path.join(os.path.dirname(samples_dir), "previews", str(px))
    os.makedirs(preview_dir, exist_ok=True)

    log_path = args.log or os.path.join(os.path.dirname(samples_dir), "logs", f"{args.model_name}_{px}.log")
    out_dir = os.path.dirname(os.path.abspath(args.out))
    os.makedirs(out_dir, exist_ok=True)

    result = {
        "meta": {
            "stage": "T0",
            "model_name": args.model_name,
            "model_dir": os.path.abspath(args.model_dir),
            "server": os.path.abspath(args.server),
            "px": px,
            "prompt_version": PROMPT_VERSION,
            "max_tokens": args.max_tokens,
            "temperature": 0,
            "timeout_s": args.timeout,
            "port": args.port,
            "samples": len(manifest),
            "started_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "server_args": None,
            "server_log": log_path,
            "think_kwargs": None if args.no_think_kwargs else {"enable_thinking": args.think == "on"},
        },
        "status": "starting",
        "rows": [],
    }

    # 1. previews
    t_prev = time.time()
    previews: list[dict] = []
    for m in manifest:
        src = os.path.join(samples_dir, m["sample_file"])
        cache = os.path.join(preview_dir, os.path.splitext(m["sample_file"])[0] + ".jpg")
        err = None
        size = (0, 0)
        try:
            if not os.path.isfile(cache):
                jpg = make_preview_jpeg(src, px)
                with open(cache, "wb") as f:
                    f.write(jpg)
            else:
                with open(cache, "rb") as f:
                    jpg = f.read()
            try:
                from PIL import Image
                with Image.open(cache) as im:
                    size = im.size
            except Exception:
                pass
            previews.append({"sample_file": m["sample_file"], "jpg": jpg, "preview_px": size, "error": None})
        except Exception as ex:
            previews.append({"sample_file": m["sample_file"], "jpg": b"", "preview_px": (0, 0), "error": f"invalid_image: {ex}"})
    result["meta"]["preview_build_s"] = round(time.time() - t_prev, 2)

    vram_before = vram_used_mib()
    result["meta"]["vram_before_load_mib"] = vram_before

    proc = logf = None
    vram_samples: list[float] = []
    try:
        proc, server_args, logf = start_server(args.server, args.model_dir, args.port, log_path, args.ngl, args.ctx)
        result["meta"]["server_args"] = server_args
        ok, load_s, hmsg = wait_health(args.port, proc, args.health_timeout)
        result["load_s"] = round(load_s, 2)
        result["health"] = hmsg
        if not ok:
            result["status"] = "server_start_failed"
            result["error"] = with_log_tail(hmsg, log_path)
            result["summary"] = summarize(result["rows"], manifest_by_name)
            stopped, free = stop_server(proc, args.port, logf)
            result["server_stopped"] = stopped
            result["port_free_after_stop"] = free
            proc = logf = None
            return _write_and_return(result, args.out)
        result["status"] = "running"

        vram_after = vram_used_mib()
        if vram_after is not None:
            vram_samples.append(vram_after)
        result["vram_after_load_mib"] = vram_after

        # server props
        try:
            code, body = http_json(f"http://127.0.0.1:{args.port}/props", timeout=10)
            if code == 200:
                props = json.loads(body)
                result["server_props"] = {
                    k: props.get(k) for k in ("model_path", "default_generation_settings", "modalities", "total_slots")
                    if k in props
                }
        except Exception:
            pass

        extra_kwargs = None if args.no_think_kwargs else {"enable_thinking": args.think == "on"}

        # 2. sequential requests
        for idx, (m, p) in enumerate(zip(manifest, previews)):
            row = {
                "index": idx,
                "sample_file": m["sample_file"],
                "rel": m.get("rel"),
                "label_group": m.get("label_group"),
                "note": m.get("note", ""),
                "preview_px": list(p["preview_px"]),
                "preview_bytes": len(p["jpg"]),
            }
            if p["error"]:
                row.update({"http_status": None, "wall_ms": None, "raw": "", "valid_json": False, "error": p["error"]})
                result["rows"].append(row)
                continue
            data_uri = "data:image/jpeg;base64," + base64.b64encode(p["jpg"]).decode("ascii")
            try:
                status, raw, wall_ms = ask(args.port, data_uri, args.timeout, extra_kwargs, args.max_tokens)
            except Exception as ex:
                row.update({"http_status": None, "wall_ms": None, "raw": "", "valid_json": False,
                            "error": f"request_exception: {type(ex).__name__}: {ex}"})
                result["rows"].append(row)
                continue
            row.update({"http_status": status, "wall_ms": wall_ms})
            if status != 200:
                row.update({"raw": raw[:2000], "valid_json": False, "error": f"http_{status}"})
                result["rows"].append(row)
                continue
            content, meta = extract_content(raw)
            row["raw"] = content[:4000]
            row["response_meta"] = meta
            row["error"] = None
            try:
                parsed = parse_analysis(content)
                row.update({
                    "valid_json": True,
                    "category": parsed["category"],
                    "category_raw": parsed["category_raw"],
                    "tags": parsed["tags"],
                    "caption": parsed["caption"],
                    "contains_text": parsed["contains_text"],
                    "text_kind": parsed["text_kind"],
                    "confidence": parsed["confidence"],
                })
            except AnalysisError as ex:
                row.update({"valid_json": False, "error": ex.code, "error_detail": ex.detail})
            except Exception as ex:
                row.update({"valid_json": False, "error": "parse_exception", "error_detail": str(ex)})
            result["rows"].append(row)
            if idx % 5 == 0 or idx == len(manifest) - 1:
                v = vram_used_mib()
                if v is not None:
                    vram_samples.append(v)
                print(f"  [{args.model_name}@{px}] {idx + 1}/{len(manifest)} "
                      f"cat={row.get('category')} {row.get('wall_ms')}ms valid={row.get('valid_json')} "
                      f"vram={v}", flush=True)

        # 3. repeat first image (cache/latency check)
        if previews and not previews[0]["error"]:
            data_uri = "data:image/jpeg;base64," + base64.b64encode(previews[0]["jpg"]).decode("ascii")
            try:
                status, raw, wall_ms = ask(args.port, data_uri, args.timeout, extra_kwargs, args.max_tokens)
                content, _ = extract_content(raw) if status == 200 else ("", {})
                result["repeat_first"] = {
                    "sample_file": manifest[0]["sample_file"], "http_status": status,
                    "wall_ms": wall_ms, "raw": content[:1000],
                    "matches_first": re.sub(r"\s+", " ", content).strip() == re.sub(r"\s+", " ", (result["rows"][0].get("raw") or "")).strip(),
                    "same_category": _safe_cat(content) == result["rows"][0].get("category"),
                }
            except Exception as ex:
                result["repeat_first"] = {"error": f"{type(ex).__name__}: {ex}"}
            v = vram_used_mib()
            if v is not None:
                vram_samples.append(v)

        result["vram_samples_mib"] = vram_samples
        result["vram_peak_mib"] = max(vram_samples) if vram_samples else None
        result["vram_delta_mib"] = round(result["vram_peak_mib"] - vram_before, 0) if (vram_samples and vram_before is not None) else None
        result["status"] = "completed"
    except SystemExit:
        pass
    except Exception as ex:
        result["status"] = "error"
        result["error"] = f"{type(ex).__name__}: {ex}"
        result["error_log_tail"] = with_log_tail("", log_path)
    finally:
        stopped, free = stop_server(proc, args.port, logf)
        result["server_stopped"] = stopped
        result["port_free_after_stop"] = free

    result["summary"] = summarize(result["rows"], manifest_by_name)
    _write_and_return(result, args.out)


def _write_and_return(result: dict, out: str):
    result["meta"]["finished_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    tmp = out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)
    os.replace(tmp, out)
    s = result.get("summary") or {}
    print(f"RESULT {out}: status={result['status']} load_s={result.get('load_s')} "
          f"valid_json={s.get('valid_json_pct')}% n_ok={s.get('n_ok')}/{s.get('n')} "
          f"median_s={s.get('median_s')} p90_s={s.get('p90_s')} vram_peak={result.get('vram_peak_mib')} "
          f"port_free={result.get('port_free_after_stop')}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

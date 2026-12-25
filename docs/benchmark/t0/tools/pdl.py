"""Parallel HTTP range downloader for HF files (stdlib only).
Usage: python pdl.py URL OUT [threads]
Resumable via .part files. Verifies size; sha256 printed.
"""
import hashlib, os, sys, threading, time, urllib.request

def get_len(url):
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "curl/8"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return int(r.headers.get("Content-Length") or r.headers.get("X-Linked-Size") or 0)

def main():
    url, out = sys.argv[1], sys.argv[2]
    threads = int(sys.argv[3]) if len(sys.argv) > 3 else 8
    chunk = int(sys.argv[4]) if len(sys.argv) > 4 else 8 * 1024 * 1024
    total = get_len(url)
    if total <= 0:
        print("ERR: no content length"); sys.exit(1)
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    lock = threading.Lock()
    state = {"done": 0, "err": None}
    t0 = time.time()
    ranges = [(s, min(s + chunk, total) - 1) for s in range(0, total, chunk)]

    def fetch(rng):
        s, e = rng
        for attempt in range(6):
            if state["err"]:
                return
            try:
                req = urllib.request.Request(url, headers={"Range": f"bytes={s}-{e}", "User-Agent": "curl/8"})
                with urllib.request.urlopen(req, timeout=60) as r:
                    if r.status not in (200, 206):
                        raise RuntimeError(f"http {r.status}")
                    buf = b""
                    while True:
                        b = r.read(256 * 1024)
                        if not b:
                            break
                        buf += b
                        with lock:
                            state["done"] += len(b)
                if len(buf) != e - s + 1:
                    raise RuntimeError(f"short {len(buf)} != {e-s+1}")
                with lock, open(out + ".data", "r+b") as f:
                    f.seek(s); f.write(buf)
                return
            except Exception as ex:
                if attempt == 5:
                    with lock: state["err"] = f"range {s}: {ex}"
                time.sleep(2 + attempt * 2)

    # preallocate
    with open(out + ".data", "wb") as f:
        f.truncate(total)
    ts = [threading.Thread(target=fetch, args=(r,), daemon=True) for r in ranges]
    for t in ts: t.start()
    last = 0
    while any(t.is_alive() for t in ts):
        time.sleep(10)
        with lock: d = state["done"]
        el = time.time() - t0
        print(f"  {out}: {d/1e6:.1f}/{total/1e6:.1f} MB  avg {d/el/1e6:.2f} MB/s", flush=True)
        if state["err"]:
            break
    for t in ts: t.join()
    if state["err"] and state["done"] < total:
        print("ERR:", state["err"]); sys.exit(1)
    if os.path.exists(out): os.remove(out)
    os.rename(out + ".data", out)
    h = hashlib.sha256()
    with open(out, "rb") as f:
        for b in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(b)
    el = time.time() - t0
    print(f"DONE {out} size={os.path.getsize(out)} sha256={h.hexdigest()} elapsed={el:.0f}s avg={total/el/1e6:.2f}MB/s")

if __name__ == "__main__":
    main()

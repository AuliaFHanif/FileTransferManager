"""Split/parallel downloader using curl.exe workers (resumable).
Usage: python split_dl.py URL OUT [parts=8] [expected_sha256] [expected_size]
Writes OUT after all parts complete, verifies size and sha256.
"""
import hashlib, json, os, subprocess, sys, threading, time

def head_len(url):
    r = subprocess.run(["curl.exe", "-sIL", "--max-time", "40", url], capture_output=True, text=True)
    n = 0
    for ln in r.stdout.splitlines():
        if ln.lower().startswith("content-length:"):
            try: n = max(n, int(ln.split(":", 1)[1].strip()))
            except ValueError: pass
    return n

def main():
    url, out = sys.argv[1], sys.argv[2]
    parts = int(sys.argv[3]) if len(sys.argv) > 3 else 8
    exp_sha = sys.argv[4] if len(sys.argv) > 4 and sys.argv[4] != "-" else None
    total = int(sys.argv[5]) if len(sys.argv) > 5 else 0
    if not total:
        total = head_len(url)
    if total <= 0:
        print("ERR no total size"); sys.exit(1)
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    # chunk boundaries: equal splits, 1 MB aligned
    chunk = ((total // parts) + (1 << 20) - 1) // (1 << 20) * (1 << 20)
    ranges = []
    s = 0
    while s < total:
        e = min(s + chunk, total) - 1
        ranges.append((s, e)); s = e + 1
    pfiles = [f"{out}.part{i}" for i in range(len(ranges))]
    t0 = time.time()
    stop = threading.Event()
    errs = []

    def worker(i):
        s, e = ranges[i]
        pf = pfiles[i]
        want = e - s + 1
        for attempt in range(8):
            have = os.path.getsize(pf) if os.path.exists(pf) else 0
            if have == want:
                return
            if have > want:
                os.remove(pf); have = 0
            cmd = ["curl.exe", "-sL", "--retry", "5", "--retry-delay", "3", "--connect-timeout", "30",
                   "--speed-time", "90", "--speed-limit", "500", "-r", f"{s + have}-{e}", "-o", pf, url]
            # curl append to existing partial: use -C - semantics by requesting adjusted range and appending
            if have:
                cmd = ["curl.exe", "-sL", "--retry", "5", "--retry-delay", "3", "--connect-timeout", "30",
                       "--speed-time", "90", "--speed-limit", "500", "-r", f"{s + have}-{e}", "-o", pf + ".tmp", url]
            else:
                cmd = ["curl.exe", "-sL", "--retry", "5", "--retry-delay", "3", "--connect-timeout", "30",
                       "--speed-time", "90", "--speed-limit", "500", "-r", f"{s}-{e}", "-o", pf, url]
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if have and os.path.exists(pf + ".tmp"):
                with open(pf, "ab") as fo, open(pf + ".tmp", "rb") as fi:
                    while True:
                        b = fi.read(16 * 1024 * 1024)
                        if not b: break
                        fo.write(b)
                os.remove(pf + ".tmp")
            got = os.path.getsize(pf) if os.path.exists(pf) else 0
            if got == want:
                return
        errs.append(f"part{i} incomplete {os.path.getsize(pf) if os.path.exists(pf) else 0}/{want}")

    def prog():
        while not stop.is_set():
            got = sum(os.path.getsize(p) for p in pfiles if os.path.exists(p))
            el = max(time.time() - t0, 0.001)
            print(f"  {os.path.basename(out)}: {got/1e6:.0f}/{total/1e6:.0f} MB  {got/el/1e6:.2f} MB/s  elapsed {el:.0f}s", flush=True)
            stop.wait(30)

    threading.Thread(target=prog, daemon=True).start()
    threads = []
    queue = list(range(len(ranges)))
    qlock = threading.Lock()
    def runner():
        while True:
            with qlock:
                if not queue: return
                i = queue.pop(0)
            worker(i)
    nthreads = min(parts, len(ranges))
    for _ in range(nthreads):
        t = threading.Thread(target=runner); t.start(); threads.append(t)
    for t in threads: t.join()
    stop.set()
    if errs:
        print("ERR", errs); sys.exit(1)
    # verify sizes then concat
    with open(out, "wb") as fo:
        for i, pf in enumerate(pfiles):
            s, e = ranges[i]
            if os.path.getsize(pf) != e - s + 1:
                print("ERR size mismatch", pf); sys.exit(1)
            with open(pf, "rb") as fi:
                while True:
                    b = fi.read(32 * 1024 * 1024)
                    if not b: break
                    fo.write(b)
    for pf in pfiles:
        os.remove(pf)
    el = time.time() - t0
    h = hashlib.sha256()
    with open(out, "rb") as f:
        for b in iter(lambda: f.read(32 * 1024 * 1024), b""):
            h.update(b)
    ok = (os.path.getsize(out) == total) and (exp_sha is None or h.hexdigest() == exp_sha)
    print(f"DONE {out} size={os.path.getsize(out)} sha256={h.hexdigest()} elapsed={el:.0f}s avg={total/el/1e6:.2f}MB/s verify={'OK' if ok else 'FAIL'}", flush=True)
    sys.exit(0 if ok else 3)

if __name__ == "__main__":
    main()

"""T0 sample copier: READ-ONLY from the Synology mirror into scratch/t0/samples.
Deterministic spread: sort by name, pick evenly spaced indices, skip files < 16 KB.
Writes samples/manifest.json with index, rel path, size, label_group, expected_hint.
"""
import json, os, shutil, sys
from pathlib import Path

ROOT = Path(r"D:\Synology-Filtered\A34 milik Farhan")
OUT = Path(r"C:\Users\fhani\AppData\Local\hermes\cache\scratch\t0\samples")
IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".gif", ".bmp", ".tif", ".tiff"}
MIN_BYTES = 16 * 1024


def list_imgs(rel_dir, recursive=False, exclude_stickers=True, exts=None):
    base = ROOT / rel_dir
    out = []
    if not base.exists():
        return out
    if recursive:
        for dp, dn, fn in os.walk(base):
            if exclude_stickers and "sticker" in dp.lower():
                continue
            for f in fn:
                e = os.path.splitext(f)[1].lower()
                if e in (exts or IMG_EXT):
                    p = Path(dp) / f
                    try:
                        if p.stat().st_size >= MIN_BYTES:
                            out.append(p)
                    except OSError:
                        pass
    else:
        for p in base.iterdir():
            if p.is_file() and p.suffix.lower() in (exts or IMG_EXT):
                try:
                    if p.stat().st_size >= MIN_BYTES:
                        out.append(p)
                except OSError:
                    pass
    out.sort(key=lambda p: str(p.relative_to(ROOT)).lower())
    return out


def spread(paths, n, start_frac=0.0, end_frac=1.0):
    """Deterministically pick n paths evenly spaced inside [start_frac, end_frac] of the sorted list."""
    if not paths or n <= 0:
        return []
    lo = int(len(paths) * start_frac)
    hi = max(lo + n, int(len(paths) * end_frac))
    sub = paths[lo:min(hi, len(paths))]
    if len(sub) <= n:
        return sub
    out = []
    for k in range(n):
        idx = (k * 2 + 1) * len(sub) // (2 * n)
        out.append(sub[idx])
    # dedupe preserving order
    seen, res = set(), []
    for p in out:
        if p not in seen:
            seen.add(p); res.append(p)
    return res


specs = [
    # (label_group, rel_dir, recursive, count, start, end, expected_hint)
    ("camera_photo",        r"DCIM\Camera",      False, 8, 0.00, 1.00, "photo/people/food/travel"),
    ("screenshots",         r"DCIM\Screenshots", False, 6, 0.00, 1.00, "screenshots"),
    ("android_media",       r"Android\media\com.whatsapp\WhatsApp\Media\WhatsApp Images", False, 6, 0.00, 0.67, "social/people/meme"),
    ("pictures_download",   r"Pictures\Download", False, 4, 0.00, 1.00, "mixed/downloaded"),
    ("twitter",             r"Pictures\Twitter", False, 2, 0.00, 1.00, "meme/social"),
    ("line",                r"Pictures\LINE",    False, 2, 0.00, 1.00, "social/meme"),
    ("sdcard",              r"SdCardBackUp\Download", False, 4, 0.00, 1.00, "mixed"),
    ("memes_social",        r"Android\media\com.whatsapp\WhatsApp\Media\WhatsApp Images\Sent", False, 4, 0.00, 1.00, "memes/social"),
    ("people_food_travel",  r"DCIM\Camera",      False, 4, 0.55, 1.00, "photo/people/food/travel"),
    ("screenshots_text",    r"DCIM\Screenshots", False, 4, 0.55, 1.00, "screenshots"),
    ("instagram",           r"Pictures\Instagram", False, 2, 0.00, 1.00, "meme/social"),
    ("telegram",            r"Android\data\org.telegram.messenger\files\Telegram\Telegram Images", False, 2, 0.00, 1.00, "social/meme"),
    ("camera_photo2",       r"DCIM\Camera",      False, 0, 0.20, 0.55, "photo/people/food/travel"),
    ("sdcard_camera",       r"SdCardBackUp\Camera", False, 2, 0.00, 1.00, "photo"),
    ("photoscans",          r"DCIM\PhotoScan",   False, 2, 0.00, 0.80, "documents"),
    ("photoscans_ja",       r"DCIM\PhotoScan",   False, 2, 0.80, 1.00, "documents"),
]

manifest = []
used = set()


def add(path, group, hint, note=""):
    rel = str(path.relative_to(ROOT))
    if rel in used:
        return False
    used.add(rel)
    manifest.append({
        "index": len(manifest),
        "rel": rel.replace("\\", "/"),
        "name": f"{len(manifest):02d}_{path.name}",
        "size": path.stat().st_size,
        "label_group": group,
        "expected_hint": hint,
        "note": note,
    })
    return True


# 1. explicit documents: KTP (ID card) + Japanese doc photo, if present
ktp = ROOT / r"Android\media\com.whatsapp\WhatsApp\Media\WhatsApp Documents\Sent\KTP Farhan 1.jpg"
if ktp.exists() and ktp.stat().st_size >= MIN_BYTES:
    add(ktp, "documents_papers", "documents", "ID card (KTP), Indonesian")
ja_doc = ROOT / r"DCIM\PhotoScan\もし1000万円当ったら.jpg"
if ja_doc.exists() and ja_doc.stat().st_size >= MIN_BYTES:
    add(ja_doc, "documents_papers", "documents", "Japanese document photo")
# fill documents_papers to 4 from PhotoScan spread
ps = list_imgs(r"DCIM\PhotoScan")
for p in spread(ps, 4):
    if len([m for m in manifest if m["label_group"] == "documents_papers"]) >= 4:
        break
    add(p, "documents_papers", "documents", "PhotoScan scan/photo of paper")

# 2. HEIC (all present)
heics = []
for dp, dn, fn in os.walk(ROOT):
    for f in fn:
        if os.path.splitext(f)[1].lower() in (".heic", ".heif"):
            p = Path(dp) / f
            if p.stat().st_size >= MIN_BYTES:
                heics.append(p)
heics.sort(key=lambda p: str(p.relative_to(ROOT)).lower())
for p in heics:
    add(p, "heic", "photo", "HEIC")

# 3. the rest from specs
for group, rel_dir, rec, count, s, e, hint in specs:
    existing = len([m for m in manifest if m["label_group"] == group])
    # avoid double-adding docs already used
    paths = [p for p in list_imgs(rel_dir, rec) if str(p.relative_to(ROOT)) not in used]
    for p in spread(paths, count - existing, s, e):
        add(p, group, hint)

# Report counts
from collections import Counter
c = Counter(m["label_group"] for m in manifest)
print("total selected:", len(manifest))
for k, v in c.items():
    print(f"  {k}: {v}")
print("label sums:", sum(c.values()))

OUT.mkdir(parents=True, exist_ok=True)
for m in manifest:
    src = ROOT / Path(*m["rel"].split("/"))
    dst = OUT / m["name"]
    shutil.copy2(src, dst)
    m["sample_file"] = m["name"]

(OUT / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
print("copied", len(manifest), "->", OUT)

"""Build contact sheets for the user's visual review of a T0 result JSON.
Usage: python gen_contact.py <results.json> <samples_dir> <out_prefix> [group_filter]
Writes <out_prefix>_1.png and _2.png (30 cells per page, 6 cols x 5 rows, 220x220 cells).
Each cell: thumbnail + overlay: index, category (color-coded ok/invalid), first 3 tags.
"""
import json, os, sys
from PIL import Image, ImageDraw, ImageFont, ImageOps
try:
    import pillow_heif
    pillow_heif.register_heif_opener()
except Exception:
    pass

FONT = r"C:\Windows\Fonts\segoeui.ttf"
FONT_B = r"C:\Windows\Fonts\segoeuib.ttf"


def main():
    res_path, samples_dir, out_prefix = sys.argv[1], sys.argv[2], sys.argv[3]
    res = json.load(open(res_path, encoding="utf-8"))
    rows = res["rows"]
    per_page = 30
    cols, rows_per = 6, 5
    cell = 220
    pad = 6
    label_h = 46
    title_h = 54
    W = cols * cell + (cols + 1) * pad
    H = title_h + rows_per * (cell + label_h + pad) + pad
    try:
        f_title = ImageFont.truetype(FONT_B, 16)
        f_idx = ImageFont.truetype(FONT_B, 12)
        f_cat = ImageFont.truetype(FONT_B, 12)
        f_tag = ImageFont.truetype(FONT, 10)
    except Exception:
        f_title = f_idx = f_cat = f_tag = ImageFont.load_default()

    pages = [rows[i:i + per_page] for i in range(0, len(rows), per_page)]
    for pi, page in enumerate(pages, 1):
        sheet = Image.new("RGB", (W, H), (245, 245, 247))
        d = ImageDraw.Draw(sheet)
        meta = res["meta"]
        s = res.get("summary", {})
        title = (f"T0 contact sheet — {meta['model_name']} @ {meta['px']}px  |  page {pi}/{len(pages)}  |  "
                 f"valid JSON {s.get('valid_json_pct')}%  median {s.get('median_s')}s  |  "
                 f"cell: #idx [category] tags")
        d.text((pad + 2, 8), title, fill=(20, 20, 20), font=f_title)
        d.text((pad + 2, 31), "green border = parsed JSON; red = invalid/parse error; caption visible in the results JSON",
               fill=(90, 90, 90), font=f_tag)
        for k, r in enumerate(page):
            cx = pad + (k % cols) * (cell + pad)
            cy = title_h + (k // cols) * (cell + label_h + pad)
            # image
            src = os.path.join(samples_dir, r["sample_file"])
            try:
                with Image.open(src) as im:
                    im = ImageOps.exif_transpose(im).convert("RGB")
                    im.thumbnail((cell - 8, cell - 8), Image.LANCZOS)
                    bg = Image.new("RGB", (cell, cell), (225, 225, 228))
                    ox = (cell - im.width) // 2
                    oy = (cell - im.height) // 2
                    bg.paste(im, (ox, oy))
                    sheet.paste(bg, (cx, cy))
            except Exception as ex:
                d.rectangle([cx, cy, cx + cell, cy + cell], fill=(210, 200, 200))
                d.text((cx + 8, cy + 8), f"img error: {str(ex)[:30]}", fill=(120, 0, 0), font=f_tag)
            # border + label block
            if r.get("valid_json"):
                border = (30, 140, 60)
            else:
                border = (200, 40, 40)
            d.rectangle([cx, cy, cx + cell - 1, cy + cell - 1], outline=border, width=2)
            ly = cy + cell - 2
            d.rectangle([cx, ly, cx + cell - 1, ly + label_h], fill=(255, 255, 255), outline=border)
            cat = r.get("category") if r.get("valid_json") else (r.get("error") or "invalid")
            d.text((cx + 4, ly + 2), f"#{r['index']:02d}  {cat}", fill=(10, 10, 10), font=f_cat)
            tags = ", ".join((r.get("tags") or [])[:3]) if r.get("valid_json") else (r.get("raw") or "")[:34]
            tags = " ".join(tags.split())  # collapse newlines/tabs so textlength() never sees multiline text
            # wrap tags to 2 lines max
            words = tags.split(", ")
            line1, line2 = "", ""
            for w in words:
                cand = (line1 + ", " + w) if line1 else w
                if d.textlength(cand, font=f_tag) <= cell - 8:
                    line1 = cand
                else:
                    cand2 = (line2 + ", " + w) if line2 else w
                    if d.textlength(cand2, font=f_tag) <= cell - 8:
                        line2 = cand2
            if not line2 and d.textlength(line1, font=f_tag) > cell - 8:
                while d.textlength(line1 + "…", font=f_tag) > cell - 8 and len(line1) > 1:
                    line1 = line1[:-1]
            d.text((cx + 4, ly + 17), line1, fill=(60, 60, 60), font=f_tag)
            if line2:
                if d.textlength(line2, font=f_tag) > cell - 8:
                    while d.textlength(line2 + "…", font=f_tag) > cell - 8 and len(line2) > 1:
                        line2 = line2[:-1]
                d.text((cx + 4, ly + 30), line2, fill=(60, 60, 60), font=f_tag)
        out = f"{out_prefix}_{pi}.png"
        sheet.save(out, optimize=True)
        print("wrote", out, sheet.size)


if __name__ == "__main__":
    main()

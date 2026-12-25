"""Aggregate T0 result JSONs into summary.json and summary.md.
Usage: python agg_summary.py <results_dir> <out_dir>
"""
import glob, json, os, sys

def main():
    res_dir, out_dir = sys.argv[1], sys.argv[2]
    items = []
    for p in sorted(glob.glob(os.path.join(res_dir, "*.json"))):
        try:
            d = json.load(open(p, encoding="utf-8"))
        except Exception:
            continue
        if "meta" not in d or "rows" not in d:
            continue
        if d["meta"].get("stage") != "T0":
            continue
        if os.path.basename(p).startswith("summary"):
            continue
        s = d.get("summary") or {}
        items.append({
            "file": os.path.basename(p),
            "model": d["meta"]["model_name"],
            "px": d["meta"]["px"],
            "status": d.get("status"),
            "load_s": d.get("load_s"),
            "vram_after_load_mib": d.get("vram_after_load_mib"),
            "vram_peak_mib": d.get("vram_peak_mib"),
            "vram_delta_mib": d.get("vram_delta_mib"),
            "valid_json_pct": s.get("valid_json_pct"),
            "n_ok": s.get("n_ok"),
            "n": s.get("n"),
            "http_errors": s.get("http_errors"),
            "parse_errors": s.get("parse_errors"),
            "median_s": s.get("median_s"),
            "p90_s": s.get("p90_s"),
            "mean_s": s.get("mean_s"),
            "min_s": s.get("min_s"),
            "max_s": s.get("max_s"),
            "category_distribution": s.get("category_distribution"),
            "hit_rates": s.get("hit_rates"),
            "by_label_group": s.get("by_label_group"),
            "repeat_first": d.get("repeat_first"),
            "noted_samples": s.get("noted_samples"),
        })
    items.sort(key=lambda x: (x["model"], x["px"]))
    json.dump(items, open(os.path.join(out_dir, "summary.json"), "w", encoding="utf-8"), indent=2, ensure_ascii=False)

    lines = []
    lines.append("# T0 benchmark summary (auto-generated)\n")
    lines.append("| model | px | status | load s | VRAM peak MiB | VRAM delta MiB | valid JSON % | ok/n | http err | parse err | median s/img | p90 s/img | mean s/img |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for it in items:
        lines.append("| {model} | {px} | {status} | {load_s} | {vram_peak_mib} | {vram_delta_mib} | {valid_json_pct} | {n_ok}/{n} | {http_errors} | {parse_errors} | {median_s} | {p90_s} | {mean_s} |".format(**{k: ("" if v is None else v) for k, v in it.items()}))
    lines.append("\n## Heuristic hit rates (hint only; visual review is the acceptance)\n")
    lines.append("| model | px | screenshots | screenshots_text | memes_social | documents_papers | documents|receipts |")
    lines.append("|---|---|---|---|---|---|---|")
    for it in items:
        hr = it.get("hit_rates") or {}
        def f(k):
            v = hr.get(k)
            return f"{v['hits']}/{v['n']} ({v['rate_pct']}%)" if v else ""
        lines.append(f"| {it['model']} | {it['px']} | {f('screenshots')} | {f('screenshots_text')} | {f('memes_social')} | {f('documents_papers')} | {f('documents_papers_receipts')} |")
    lines.append("\n## Category distributions\n")
    for it in items:
        lines.append(f"### {it['model']} @ {it['px']}px\n")
        cd = it.get("category_distribution") or {}
        lines.append("| category | n |")
        lines.append("|---|---|")
        for k, v in cd.items():
            lines.append(f"| {k} | {v} |")
        lines.append("")
        bl = it.get("by_label_group") or {}
        lines.append("Per label group: " + "; ".join(f"{g}: {dict(sorted(d.items(), key=lambda kv: -kv[1]))}" for g, d in bl.items()) + "\n")
        for ns in it.get("noted_samples") or []:
            lines.append(f"- noted `{ns['sample_file']}` ({ns['note']}): category={ns['category']} contains_text={ns['contains_text']} text_kind={ns['text_kind']} tags={ns['tags']} caption={ns['caption']!r} valid={ns['valid_json']}")
        lines.append("")
    open(os.path.join(out_dir, "summary.md"), "w", encoding="utf-8").write("\n".join(lines))
    print(f"aggregated {len(items)} result(s) -> {out_dir}/summary.json, summary.md")

if __name__ == "__main__":
    main()

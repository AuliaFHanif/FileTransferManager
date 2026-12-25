# PhoneBridge Stage T0 — local VLM benchmark report

**Date:** 2026-12-24/25 (run 00:02–01:35 local, UTC+7) · **Plan:** `C:\Users\fhani\.hermes\plans\2026-12-24_183537-phonebridge-ai-tagging-sorting.md` §7 T0
**Status:** benchmark complete, all numbers measured on this machine; **user visual review of contact sheets still pending** (that is the acceptance gate for category accuracy ≥ 85 %).

---

## 1. Recommendation

**Use Qwen3-VL-4B-Instruct (GGUF Q4_K_M + mmproj F16) at preview max side 640 px, served by the existing CUDA `llama-server.exe` (build 11000).**

| Why | Number |
|---|---|
| Valid JSON | **60/60 = 100 %** (no repair retries needed) |
| Speed @640 | median **1.05 s/img**, p90 1.15 s (all 60, concurrency 1) |
| VRAM @640 | peak **6,150 MiB total used** on the card (delta **+4,339 MiB** over the ~1.8 GB baseline; card has 8,188 MiB) |
| Load time | 2.55 s cold (`/health` ready) |
| Heuristic hit rates @640 | screenshots **10/10**, documents **8/8**, ID + Japanese docs **4/4** correct (`documents`, `contains_text=true`) |
| vs Qwen2.5-VL-3B @640 | 98.3 % valid (1 degenerate repetition loop hit `max_tokens` → invalid JSON), worse screenshots 7/10 & memes/social 3/10; only 0.15 s/img faster (0.90 s) |
| vs Gemma-3-4B @640 | 100 % valid but **2.20 s/img** (2.1× slower) and weaker cats (screenshots 6/10) |
| Preview px | 512 = 1.01 s, 640 = 1.05 s, 768 = 1.11 s; hit rates identical at all three, so keep the plan default **640** (best text legibility for documents for only 4 % cost over 512) |

Projected full run (from measured median, ~1.05–1.15 s/img incl. request overhead, preview build measured 0.07 s/img): **~5.0–5.4 h per 17,000 unique images** (and ~5.8 h if there are ~20k uniques) on GPU while the 11434 text server is idle/loaded as during the test. Comfortably inside the T0 gate (valid ≥ 95 %, median ≤ 2.5 s, peak VRAM ≤ 6.5 GB).

Keeping only `C:\models\vision\qwen3vl-4b\` (3.2 GB). Losers `qwen25vl-3b` and `gemma3-4b` were deleted after results were saved (re-downloadable in ~20–25 min each at the measured 2 MB/s).

---

## 2. Runtime

- **Binary:** `C:\Users\fhani\llama-cuda\llama-server.exe` — `version: 0.4.1-dev (build 11000, commit 60199339b)`, built with Clang 20.1.8 for Windows x86_64; has `ggml-cuda.dll` + cublas/cudart DLLs and mtmd (`--mmproj`, `--mmproj-offload`). CUDA offload confirmed by VRAM delta (+3.7–4.4 GB) and ~78 tok/s generation / ~2,000 tok/s prompt eval on a 4B Q4 model.
- **Exact flags used** (bench port 8092; product default will be 8091):
  `llama-server.exe -m <model_dir>/model.gguf --mmproj <model_dir>/mmproj.gguf --host 127.0.0.1 --port 8092 -ngl 99 -c 4096 --no-webui`
  stdout/stderr redirected to a **log file** (`scratch\t0\logs\<model>_<px>.log`), never a pipe. Server started via `subprocess.Popen` (CREATE_NO_WINDOW), waited on `GET /health` (all runs ready in 2.0–2.6 s, timeout was 180 s), stopped with `terminate()` → `wait(5)` → `kill()`; port verified free after every run (`port_free_after_stop=true` in all 5 result JSONs). Foreign servers were never touched; port 11434 / 8080 never used.
- **Request:** `POST /v1/chat/completions`, `max_tokens=220`, `temperature=0`, messages = system prompt v1 + user content `[image_url data:image/jpeg;base64…, text]` with prompt v1 **verbatim** from plan §3.4 (PROMPT_VERSION=1). Also sent `chat_template_kwargs: {"enable_thinking": false}` (no 400s). Per-request timeout 120 s; none hit it. Sequential, concurrency 1.
- **GPU baseline during tests:** 1,797–1,816 MiB used before each load (system/desktop ~1.8 GB; the text server on 11434 was not holding memory during the runs). Peak total after load 5,539–6,181 MiB — headroom ≥ 2.0 GB on the 8,188 MiB card.
- **Python:** venv `.venv\Scripts\python.exe` (3.12), Pillow 13 + pillow-heif, stdlib only (`urllib.request`, no `requests` in the venv, nothing installed).

---

## 3. Candidates (all downloaded from Hugging Face, sizes + sha256 verified)

| Short name | Repo @ revision | Files | Size (bytes) | sha256 (verified) |
|---|---|---|---|---|
| **qwen3vl-4b** (kept) | `unsloth/Qwen3-VL-4B-Instruct-GGUF` @ `00c00da0690c4b14b5539b02c4ea5d7c9102b35e` | `Qwen3-VL-4B-Instruct-Q4_K_M.gguf` → `model.gguf` | 2,497,282,336 | `d4dcd426bfba75752a312b266b80fec8136fbaca13c62d93b7ac41fa67f0492b` ✓ |
| | | `mmproj-F16.gguf` → `mmproj.gguf` | 836,180,640 | `1b9f4e92f0fbda14d7d7b58baed86039b8a980fe503d9d6a9393f25c0028f1fc` ✓ |
| qwen25vl-3b (deleted) | `ggml-org/Qwen2.5-VL-3B-Instruct-GGUF` @ `5037fcf163dd95d1e41d1974465f0898ed108ca2` | `Qwen2.5-VL-3B-Instruct-Q4_K_M.gguf` → `model.gguf` | 1,929,901,056 | `d02fe9b69ad8cadbbd228e387667af66612c44bed29ffc8eb1e7caf9ac486c12` ✓ |
| | | `mmproj-Qwen2.5-VL-3B-Instruct-Q8_0.gguf` → `mmproj.gguf` | 844,757,728 | `980c9b2f78c04e6cff93d277ada09e768394f112d75db3b4e9dea8a69f9fb904` ✓ |
| gemma3-4b (deleted) | `ggml-org/gemma-3-4b-it-GGUF` @ `d0976223747697cb51e056d85c532013931fe52e` | `gemma-3-4b-it-Q4_K_M.gguf` → `model.gguf` | 2,489,757,856 | `882e8d2db44dc554fb0ea5077cb7e4bc49e7342a1f0da57901c0802ea21a0863` ✓ |
| | | `mmproj-model-f16.gguf` → `mmproj.gguf` | 851,251,104 | `8c0fb064b019a6972856aaae2c7e4792858af3ca4561be2dbf649123ba6c40cb` ✓ |

- Qwen3-VL-4B GGUF **does exist** (official `Qwen/Qwen3-VL-4B-Instruct-GGUF` and `unsloth/...`); unsloth was used because it publishes Q4_K_M + mmproj-F16 in one repo under one revision.
- **Download note (important for the product's "Download model…" step):** the HF `hf download` CLI stalled at 0 bytes in this environment (huggingface_hub 1.33 xet path, locks held, no progress in 5 min). Plain single-stream HTTP downloads ran at only **0.1–0.6 MB/s**; 8 parallel range connections (curl workers, `split_dl.py` in scratch) gave a steady **1.5–2.9 MB/s** aggregate. All 9.45 GB took 00:13–01:29 (~76 min). Each file was verified against the repo's LFS sha256 and exact byte size (`verify=OK`), first 4 bytes checked as `GGUF` by llama-server loading it.
- **Florence-2-large was skipped** as instructed (no torch/transformers, no installs).
- `C:\models\vision\` was created for this stage; disk C: had 108 GB free before (102 GB after, models accounted for).

---

## 4. Measured results (60 real images, 5 runs)

| model | px | status | load s | VRAM peak MiB (total used) | VRAM delta MiB | valid JSON % | ok/n | HTTP err | parse err | median s/img | p90 s/img | mean s/img | repeat-1st ms |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| qwen3vl-4b | 512 | completed | 2.59 | 6,120 | +4,313 | **100.0** | 60/60 | 0 | 0 | **1.01** | 1.08 | 1.02 | 949 |
| **qwen3vl-4b** | **640** | completed | 2.55 | 6,150 | +4,339 | **100.0** | 60/60 | 0 | 0 | **1.05** | 1.15 | 1.06 | 1,001 |
| qwen3vl-4b | 768 | completed | 2.57 | 6,181 | +4,375 | 100.0 | 60/60 | 0 | 0 | 1.11 | 1.22 | 1.12 | 986 |
| qwen25vl-3b | 640 | completed | 2.05 | 5,539 | +3,723 | 98.3 | 59/60 | 0 | 1 | 0.90 | 1.01 | 0.94 | 766 |
| gemma3-4b | 640 | completed | 2.55 | 5,958 | +4,161 | 100.0 | 60/60 | 0 | 0 | 2.20 | 2.33 | 2.20 | 1,599 |

- The repeat of image #00 gave the same category in every run (and byte-identical text after whitespace normalisation). Wall time ~= first-run time → **no prompt-cache speedup** for this request shape (the image is re-encoded each call); budget plain per-image latency, no "warm" discount.
- Category distributions and per-label-group breakdowns are in `scratch\t0\summary.md` / `summary.json`.

### Category distributions (60 images)

| category | qwen3-4b@640 | qwen25-3b@640 | gemma3-4b@640 |
|---|---|---|---|
| screenshots | 20 | 18 | 17 |
| documents | 11 | 14 | 14 |
| people | 17 | 9 | 12 |
| memes | 2 | 9 | 4 |
| nature | 3 | 3 | 3 |
| family | 2 | 0 | 0 |
| pets | 1 | 1 | 1 |
| travel | 1 | 0 | 2 |
| vehicles / events / food | 1 / 1 / 1 | 1 / 2 / 1 | 1 / 1 / 1 |
| receipts | 0 | 1 | 1 |
| other | 0 | 0 | 3 |

### Heuristic hit rates (hint only — visual review is the acceptance)

| model @640 | DCIM\Screenshots → screenshots | screenshots_text → screenshots | memes/social group → memes\|social | documents/papers → documents | → documents\|receipts |
|---|---|---|---|---|---|
| **qwen3vl-4b** | **10/10 (100 %)** | **4/4 (100 %)** | 1/10 (10 %) | **8/8 (100 %)** | 8/8 |
| qwen25vl-3b | 7/10 (70 %) | 3/4 (75 %) | 3/10 (30 %) | 7/8 (87.5 %) | 7/8 |
| gemma3-4b | 6/10 (60 %) | 3/4 (75 %) | 1/10 (10 %) | 8/8 (100 %) | 8/8 |

The low "memes/social" rate is **mostly a labelling artefact, not a model failure**: that group is the deterministic spread of `WhatsApp Images\Sent`, `Pictures\Twitter/Instagram`, `Telegram Images`, and most of those 10 images turned out to be ordinary photos, chat screenshots (`screenshots` — legitimate: they are screen captures) or group photos; only a couple are actual memes/stickers. E.g. Qwen3 labels #30/#31 as `memes` and the two Telegram chat captures as `screenshots`, which matches what is visibly on the contact sheet. Do not read 10 % as meme accuracy; the user's visual review on the contact sheet is the real check.

### Document / ID checks (the ones the plan asks about)

| sample | qwen3vl-4b | qwen25vl-3b | gemma3-4b |
|---|---|---|---|
| `00_KTP Farhan 1.jpg` (Indonesian ID card) | documents / contains_text ✓ / text_kind=id / tags `id, ktp, indonesia` | documents / ✓ / id / tags `id card, personal information, …` | documents / ✓ / document / tags `indonesian id, ktp card, …` |
| `01_もし1000万円当ったら.jpg` (Japanese doc) | documents / ✓ / handwriting | documents / ✓ / handwriting | documents / ✓ / handwriting |
| `02_…japanese/handwritten` PhotoScan | documents / ✓ / handwriting | documents / ✓ / handwriting | documents / ✓ / handwriting |
| `03_…` PhotoScan | documents / ✓ / handwriting | documents / ✓ / handwriting | documents / ✓ / handwriting |
| `58`, `59` Japanese workbook pages | documents for both | **#59 invalid JSON** (see quirks) | documents for both |
| HEIC `04`, `05` (beach group photo) | people / people, contains_text=false | events / people | people / travel |

All three models got the ID card and Japanese documents right (category + `contains_text=true` + sensible tags). Qwen3 was the most consistent on the screenshots (10/10) and on ordinary photo categories (`family`, `food`, `people`).

### Quality observations from the contact sheets (my review; user still to confirm)

- **qwen3vl-4b**: strongest. KTP → `documents`/`id`/tags `ktp, indonesia`; Japanese handwriting → `documents`/`handwriting`; game/manga/chat captures → `screenshots`; cat → `pets`; mountain → `nature`; graduation → `events`; beach group → `people`. Error I noticed: **#21** (photo of a handwritten page on a desk in `DCIM\Camera`) labelled `screenshots` with tags `writing, question, text` — should be `documents`/`handwriting`. Manga panel pages (#14–16) labelled `screenshots` (defensible, borderline `memes`). Anime wallpapers in `Pictures\Download` → `people` (they are characters; `memes`/art would arguably fit).
- **qwen25vl-3b**: mostly right but: #18 (WhatsApp chat screenshot) → `documents`, #12 (photo of a screen) → `documents`, #14–16 → some `memes`; **one hard failure** (#59 Japanese worksheet: output degenerated into a repeating tag loop `war-high, war-low, …` until `max_tokens=220`, truncated → invalid JSON). Tags are verbose (`personal information`, `date of birth`, 5+ tags often).
- **gemma3-4b**: 2.1× slower for similar-or-worse labels: #18 chat screenshot → `documents`, #19 similar → `receipts`, screenshots 6/10; often emits `other` (3) for downloaded art. Captions are noticeably more detailed ("A close-up image of an Indonesian national identification card (KTP) displaying personal details.").
- Average tag count per image: qwen3 **3.1** (often exactly 3 — the low end of the prompt's 3–12 range), qwen25 3.8, gemma 4.5. If richer search tags are wanted, T1 can tweak the prompt wording (e.g. "5–8 tags"); no parse issue.

---

## 5. Prompt / model quirks recorded

1. **Thinking mode:** none of the models produced `<think>` text or a `reasoning_content` field in any of the 300 replies (all 5 result JSONs grep-clean). `chat_template_kwargs: {"enable_thinking": false}` was sent on every request and accepted (no 400). Qwen3-VL-4B-**Instruct** is non-thinking by default, so no `/no_think` suffix was needed and prompt v1 stayed verbatim.
2. **Qwen3-VL log warning:** llama.cpp prints `Qwen-VL models require at minimum 1024 image tokens to function correctly on grounding tasks … --image-min-tokens 1024` on load. It did not hurt classification here (100 % valid, all doc hits), so the flag was **not** set; worth testing if grounding/bbox prompts are ever added. At 640 px an image is ~350–400 tokens; prompt totals were 490–640 tokens — well inside `-c 4096`.
3. **Degenerate repetition** (Qwen2.5-VL-3B, sample #59): tag-array loop until `max_tokens` → truncated JSON. Confirms the plan's design: keep `max_tokens = 220`, one repair retry, then `status='failed', error='invalid_json'`. Not seen on Qwen3-VL-4B or Gemma in 180 replies.
4. **JSON shape:** all valid replies were pretty-printed multi-line JSON, mostly plain (no markdown fences); the parser (strip fences → first balanced `{…}` → `json.loads` → category alias → tag normalize/dedupe/≤12/≤3 words) handled all 60×5. `contains_text` sometimes came back as the string `"false"` (Qwen2.5, Gemma) — parser coerces. Display-style categories ("People & Selfies") → alias to canonical key implemented in the prototype parser.
5. **Gemma-3 requires its own mmproj (`mmproj-model-f16.gguf`)** and loaded fine in build 11000 at 2.55 s; no template/format issues with the OpenAI endpoint.
6. **Preview builder:** Pillow 13 + pillow-heif opened all 60 samples including the 2 HEIC (EXIF transpose, RGB, max side, JPEG q85); JPEG sizes 5–131 KB; 60 previews in 4.1 s single-threaded. One Qwen2.5 sample (#59) is a large 4.9 MB JPEG source; PNG/HEIC handled.
7. **Server capacity:** `-c 4096` with the server's default 4 slots → `n_ctx_slot = 4096` reported per slot, fine. `--no-webui` logs an info line about the deprecated alias; harmless.

---

## 6. Artifacts (all under `C:\Users\fhani\AppData\Local\hermes\cache\scratch\t0\`)

| Path | What |
|---|---|
| `C:\Users\fhani\Documents\Code\SynologyInterface\spikes\t0_vlm_bench.py` | The spike (CLI: `--server --model-dir --model-name --px --samples-dir --out --port --limit --timeout ...`). Contains the prompt-v1 strings, taxonomy, alias map, strict parser and preview builder as the T1 prototype. No product code touched. |
| `scratch\t0\samples\` (149 MB) + `samples\manifest.json` | 60 real images copied read-only from `D:\Synology-Filtered\A34 milik Farhan` (mirror never written; copies only). Groups: 4 documents/ID/Japanese docs (KTP + `DCIM\PhotoScan`), 2 HEIC, 8 `DCIM\Camera` + 4 more Camera (people/food/travel), 10 `DCIM\Screenshots` (6 + 4 text-heavy), 6 `Android\media` WhatsApp Images, 4 WhatsApp `Sent`, 4 `Pictures\Download`, 2 `Pictures\Twitter` + 2 `Pictures\LINE`, 4 `SdCardBackUp\Download`, 2 `SdCardBackUp\Camera`, 2 Instagram, 2 Telegram, 4 PhotoScan. |
| `scratch\t0\results\<model>_<px>.json` | Full per-image raw + parsed results (5 files: qwen3vl-4b 512/640/768, qwen25vl-3b 640, gemma3-4b 640). |
| `scratch\t0\contact_<model>[_1/_2].png` | Contact sheets (6×5 cells per page, 220 px cells, index + category + first 3 tags) for qwen3vl-4b, qwen25vl-3b, gemma3-4b at the favourite 640 px. |
| `scratch\t0\summary.md`, `summary.json` | Aggregate table + hit rates + per-group distributions. |
| `scratch\t0\logs\` | `llama-server` logs per model×px, download log `dl_split.log` (verify lines), sample copy script, split downloader, contact-sheet generator, aggregator. |
| `C:\models\vision\qwen3vl-4b\{model.gguf, mmproj.gguf}` | Recommended model (3.2 GB, sha256-verified). |

---

## 7. Not verified / open items

- **User visual review pending** — the acceptance gate "user-approved category accuracy ≥ 85 %" is not signed yet; contact sheets `contact_qwen3vl-4b_1.png` / `_2.png` are ready (also the other two for comparison).
- Only quant Q4_K_M was tested (no Q5/Q6/IQ4 comparison); single-run timings per configuration (n=60, p90 reported; no inter-run variance study). Benchmarks ran while the user's other background work was on the machine; GPU baseline was ~1.8 GB, so **the app's VRAM pre-check should use ~4.4 GB + 0.5 GB headroom ≈ 4.9 GB free required**, and the 11434 text server (if it reloads a big model) would conflict with that budget.
- Prompt v1 was not tuned (tags count on Qwen3 is at the low end; optional T1 tweak). Repair-retry path was not executed against a live model (only the parser is prototyped; repair retry is T1/T5 code).
- Florence-2 fallback not evaluated (no torch, per instructions).
- `-ngl 99` full offload used everywhere; no reduced-ngl run. CPU build not tested.

## 8. Cleanup state

- **Models kept:** `C:\models\vision\qwen3vl-4b\` (3.2 GB). **Deleted:** `qwen25vl-3b`, `gemma3-4b` (5.8 GB freed), all `.part`/cache/incomplete files, HF cache (`scratch\t0\cache`), and the raw previews (`scratch\t0\previews`, 8.4 MB).
- **Scratch retained:** 156 MB total — `samples` 149 MB, `results` 472 KB, `logs` 271 KB, 6 contact PNGs ~7 MB, summary files, small helper scripts.
- **Processes/ports:** no `llama-server.exe` processes are running (checked `Get-Process` / `Win32_Process`), port **8092** has no listeners (only kernel TIME_WAIT entries from closed client sockets; bind-tested free after every run — `port_free_after_stop=true` in all result JSONs). The 11434 text server was never touched.
- **Disk:** C: 102 GB free (was 108 GB before downloads; 3.2 GB model retained, losers removed).
- Nothing was written to `D:\Synology-Filtered` (samples were copied read-only; no file in the mirror was opened for write).

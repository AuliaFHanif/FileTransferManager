# FileTransferManager

Phone ↔ PC file sync, transfer, dedupe and local AI image tagging for Windows.

A PySide6 desktop app that manages an Android phone over MTP (Windows Shell COM + WPD
upload), mirrors it into a per-device backup folder, keeps an inventory/history in SQLite,
and can tag images locally with a small vision model — no cloud calls.

## Features

- **Phone inventory** — full-tree MTP scan into SQLite, searchable, classify/keep rules.
- **Sync** — scan → plan → copy new files into `D:\Synology-Filtered\<device>` with a
  manifest CSV, staging under `.filetransfermanager-tmp`, crash-safe job recovery.
- **Transfers** — phone→PC and PC→phone queue with retries, conflicts, pause/cancel,
  speed/ETA; PC→phone uploads go through a killable WPD worker.
- **Browse & housekeeping** — dual-pane Browse page with thumbnails/preview, new folder,
  rename, delete (phone + PC backup).
- **Dedupe** — sha256 same-size duplicate detection with Recycle Bin removal of copies in
  the mirror.
- **AI image tagging** — local vision model tags mirror images into 17 categories + open
  tags (`%LOCALAPPDATA%\FileTransferManager\tags.db`); user tag edits survive re-analysis.
- **Tray** — close-to-tray, notifications, "Sync now".

## Requirements

- Windows 11, Python 3.12 (uv project, venv `.venv`)
- PySide6 6.12+, pywin32, comtypes, Pillow + pillow-heif (see `pyproject.toml`)
- For AI tagging: the local **Qwen3-VL-4B-Instruct** GGUF + mmproj at
  `C:\models\vision\qwen3vl-4b\` served by `llama-server.exe` (CUDA build). Placement,
  flags and measured results are in `docs/reports/t0_benchmark_report.md`; the app needs
  ≥ 4.9 GB free VRAM for the model.

## Setup

```bash
uv sync                # creates/updates .venv from uv.lock
uv pip install -e .    # editable install of the `filetransfermanager` package
```

## Run

```bash
.venv\Scripts\python.exe -m filetransfermanager
# or the console script
.venv\Scripts\filetransfermanager.exe
```

State, settings (`settings.json`), databases and the tag store live in
`%LOCALAPPDATA%\FileTransferManager`. `FILETRANSFERMANAGER_STATE_DIR` and
`FILETRANSFERMANAGER_CONFIG` override those locations (the deprecated pre-rename environment
variables with the old brand prefix — `_STATE_DIR` / `_CONFIG` — still work as a fallback).

## Tests

```bash
# offline suite (no phone, no model)
.venv\Scripts\python.exe -m pytest tests/ -q -m "not phone and not model"

# live AI tagging test (needs the local vision model + ≥ 4.9 GB free VRAM)
.venv\Scripts\python.exe -m pytest tests/ -q -m model
```

`-m phone` tests need the A34 connected and unlocked; they are not part of the offline
suite.

## Legacy

`legacy/PhoneSync` holds the original PowerShell sync script (`Sync-PhoneMedia.ps1`) and
its state; it is kept for reference and parity checks only.

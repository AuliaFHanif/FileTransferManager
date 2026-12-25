PHONESYNC CLI  -  phone (MTP) -> D:\Synology-Filtered\<phone>\
==============================================================

FILES
  Sync-PhoneMedia.cmd     the CLI (double-click = "run", or call it from a terminal with a command)
  Sync-PhoneMedia.ps1     the worker script (PowerShell 5.1, uses the Windows shell / MTP, no adb needed)
  state\                  progress.json (live state), sync.log, phone_manifest.csv, failed.txt

COMMANDS
  Sync-PhoneMedia.cmd run     [-DryRun] [-ScanSubpath DCIM] [-MaxCopy N] [-DeviceName "..."] [-DestRoot "D:\..."]
  Sync-PhoneMedia.cmd status
  Sync-PhoneMedia.cmd stop    [-Force]
  Sync-PhoneMedia.cmd logs    [-Lines 40]
  Sync-PhoneMedia.cmd list    [-Status all|present|pending|copied|failed|deferred] [-Top 50]
  Sync-PhoneMedia.cmd help

run      Scans the phone (This PC\A34 milik Farhan\Internal storage\...) and copies documents, photos, videos,
         audio and archives into D:\Synology-Filtered\A34 milik Farhan\<same relative path>.
         Shows a live progress line:
           [copy] [#######.............] 12,340/21,059  9.1/22.2 GB  18.4 MB/s  ETA 00:11:42  DCIM\Camera\IMG_....jpg
         Ctrl+C stops it cleanly.
status   Shows RUNNING/not running (pid), phase, files done, GB, speed, ETA, current file - works from another
         terminal (or after closing the sync window).
stop     Writes a stop request: the running sync finishes the file it is on and exits cleanly (waits up to 90 s).
         stop -Force kills the process immediately (next run re-copies the half-written file).
logs     Tail of state\sync.log (every run appends).
list     Table from state\phone_manifest.csv (path, size, status) - e.g. list -Status pending.

HOW IT STAYS RESTARTABLE
  Every run rescans the phone. A file is skipped when the destination copy already exists with the SAME BYTE SIZE.
  Missing files, partially-copied files (size mismatch -> deleted and re-copied) and brand-new phone photos/docs
  are copied. Deleting a destination file makes the next run bring it back. Safe to stop/unplug anytime.

BEFORE RUNNING
  Phone must be plugged in with USB file transfer ("Allow access to phone data") and unlocked.
  If MTP goes to sleep mid-run: re-run. 'stop' can take a few seconds because a single phone folder listing can
  block for ~30 s. A copy that stops growing for 45 s is treated as stalled, retried up to 3x, then logged as failed.
  8 consecutive copy failures abort the run with a hint (phone locked/disconnected?).

OPTIONS (defaults in the [string] param lines of Sync-PhoneMedia.ps1)
  -DeviceName "A34 milik Farhan"   device label under "This PC"
  -DestRoot   "D:\Synology-Filtered"   -> destination = <DestRoot>\<DeviceName>
  -DryRun, -ScanSubpath <rel folder>, -MaxCopy N, -Retries N

EXTENSION RULES  (edit the $docExt/$photoExt/$videoExt/$audioExt/$archExt lines in Sync-PhoneMedia.ps1)
  docs    pdf doc docx xls xlsx ppt pptx txt rtf odt ods odp csv tsv md epub mobi pages numbers key xps oxps one msg eml pps ppsx
  photos  jpg jpeg jfif png gif bmp tif tiff webp heic heif avif svg cr2 cr3 nef arw dng orf rw2 srw raf pef psd
  videos  mp4 mov m4v mkv avi wmv flv webm 3gp 3g2 mpg mpeg ts m2ts vob ogv mts asf rm rmvb m2v divx
  audio   mp3 m4a wav ogg flac aac wma opus amr
  arch    zip rar 7z tar gz tgz bz2 xz z01
  skipped dirs: any hidden (dot) folder (Android\.Trash, .thumbnails, ...), Android\data, Android\obb, LOST.DIR

DASHBOARD (Unicode)
  Both "run" (live) and "status" draw the same panel:

    ╭─ PhoneSync · A34 milik Farhan ────────────────────────────────────────────────╮
    │ Phase   copying  ⠋                                                          │
    │ Files   ████████████████▏░░░░░░░  67.4%   1,273/1,888                       │
    │ Data    ████████████████▋░░░░░░░  69.6%   4.95/7.11 GB                      │
    │ Speed   ▂▃▄▅▇█▇▇████▇████▇    20.7 MB/s   ETA 00:02:40                      │
    │ Now     DCIM\Camera\20251018_205901.jpg                                    │
    ├──────────────────────────────────────────────────────────────────────────────┤
    │ .. copied 1260 files (5365.1 MB) elapsed 245s, last: ...                   │
    ╰──────────────────────────────────────────────────────────────────────────────╯

  bars are half/quarter block precision (▏▎▍▌▋▊▉█ filled, ░ empty), Speed is a sparkline of
  1-second speed samples, the spinner animates while scanning/copying, the bottom line is the latest log event.
  The file is saved as UTF-8 with BOM (PowerShell 5.1 needs it for the box/bar glyphs).

DEDUPE RULE (added after A34 merge)
  A phone file named like '<name> (1).jpg' is skipped when the same folder on the phone also has
  '<name>.jpg' with the SAME byte size (WhatsApp duplicate variants). First sync after this rule
  removes nothing by itself - the old copies of such files in the destination stay unless deleted.

COVERAGE (audited against a full inventory of the phone: 37,936 files total -> 21,234 wanted)
  scanned: every folder except the skips below; extensions:
    docs pdf doc docx xls xlsx ppt pptx txt rtf odt ods odp csv tsv md epub mobi pages numbers key xps oxps one msg eml pps ppsx crypt14 crypt13
    photos/videos/audio/archives as listed above; PLUS files with NO extension (WhatsApp DOC-2026..., AUD-2024..., Proposal MMD...)
  additionally walked inside normally-skipped areas (allow-list):
    Android\data\cn.wps.moffice_eng\.cache\KingsoftOffice\file\download   (WPS Office documents)
    Android\data\org.telegram.messenger\files, com.discord\files, com.twitter.android\files,
    xyz.blueskyweb.app\files, com.gojek.app\files, com.tencent.mm\MicroMsg               (chat app files)
    Android\.Trash                                                                      (gallery / My Files trash)
  skipped: ".thumbnails" folders, Android\data everywhere else (app caches), Android\obb, LOST.DIR, hidden files
           (.nomedia, .thumbcache_*, .temp-*.mp4), 0-byte files.
  duplicates: a phone file named "name (1).ext" whose "name.ext" sibling (same folder, same size) exists is skipped;
              a phone file whose destination is missing but an identical (same file name + byte size) file is already
              somewhere in the destination folder is recorded as status "duplicate" and not copied again.

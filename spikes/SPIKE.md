# FileTransferManager Phase 0 Spike Report

## Toolchain
- Windows 11; Python 3.12.10; uv 0.12.18
- PySide6 6.12.1; pywin32 311/312; pytest 9.2.0; pytest-qt 4.5.0; PyInstaller 6.22.3
- Venv: `C:\Users\fhani\Documents\Code\FileTransferManager\.venv`
- State/log recommendation: `%LOCALAPPDATA%\FileTransferManager`, with `--state-dir` override.

## Probe results

| Probe | Works? | Exact API call | Timing/outcome |
|---|---|---|---|
| Namespace(17) / exact device | Yes | `shell.NameSpace(17).Items()`; match Name | 0.066 s; found `A34 milik Farhan` |
| Resolve device/Internal storage/Download | Yes | `shell.NameSpace(deviceFolderItem)`, then storage/download FolderItems | Internal storage 34 items; Download 133 items |
| Download size/mtime | Yes | Dynamic `item.ExtendedProperty('System.Size')`, `System.DateModified` | Real integer sizes and UTC mtimes |
| Phone -> PC | Yes | `shell.NameSpace(localDir).CopyHere(srcFolderItem, 0x14)` | 186607-byte PNG copied and verified, 0.297 s |
| PC -> phone path string, 0x14 | **Yes** | `phoneFolder.CopyHere(pathString, 0x14)` | Focused poll found unique file after ~27.733 s; 30-byte local/phone size verified |
| PC -> phone local FolderItem, 0x14 | **Yes** | `phoneFolder.CopyHere(localFolderItem, 0x14)` | Unique 30-byte file appeared and phone size matched; ~27.538 s |
| FileTransferManagerTest2 target | Not proven for CopyHere | `test2Folder.CopyHere(localFolderItem, 0x14)` | 90 s poll, no unique test2 file identified |
| Bigger PNG copy | Inconclusive | `downloadFolder.CopyHere(pngFolderItem, 0x14)` | PNG name already existed before attempt |
| 0x0 / 0x10 / 0x200 / 0x400 | Not settled | Separate 60 s subprocess CopyHere | All subprocesses reached the 60 s hard timeout |
| Clipboard CF_HDROP paste | No | Set-Clipboard -LiteralPath + dynamic folder Paste verb | Dynamic phone folder exposed no Verbs API; Paste not invoked |
| Folder/file verb inventory | Folder: no; file: limited | Dynamic `Verbs()` | Folder verbs unavailable; file verbs included Open, Print, Copy, but no Delete |
| Rename | Yes | `item.Name = 'filetransfermanager_spike_renamed.txt'` | Verified in Download and original FileTransferManagerTest2 round |
| Create FileTransferManagerTest2 | Yes | `storageFolder.NewFolder('FileTransferManagerTest2')` | Created in 3.073 s |
| Cleanup delete | **Works when phone is unlocked** (re-tested 2026-12-19; earlier hangs happened while phone was locked/screen off) | Dynamic `FolderItem.InvokeVerb('Delete')` returned per item (~10 s each) on 3 files + `FileTransferManagerTest2` folder; re-list confirmed 0 leftovers (Download 132 items, no `filetransfermanager*` items in Download or Internal storage). Design: still run deletes under a timeout guard + confirm in UI because a locked phone makes the call hang |

## Focused PC→phone verdict

- **PC→phone copy is possible** using both path-string and local FolderItem arguments with `CopyHere(..., 0x14)`.
- MTP writes are slow: early 14 s polls were false negatives; focused copies appeared around 27–28 s.
- Unique verification files `filetransfermanager_copy_path.txt` and `filetransfermanager_copy_item.txt` both had local size 30 bytes and phone size 30 bytes.
- Copying into `FileTransferManagerTest2` was not conclusively proven by a unique filename.
- The 186607-byte PNG copy was inconclusive because the exact PNG name existed before the attempt.
- Flag variants `0x0`, `0x10`, `0x200`, `0x400` all hit a 60 s timeout; possible prompt/dialog remains unknown.
- Clipboard route was not possible: dynamic phone folder has no accessible `Verbs` API.
- **Rename works** by dynamic item `Name` assignment.
- **Cleanup status:** not clean. Verified remains: `Download/filetransfermanager_copy_item.txt`, `Download/filetransfermanager_copy_path.txt`, `Download/filetransfermanager_copy_path_renamed.txt`, and `Internal storage/FileTransferManagerTest2`.

## Pitfalls
- MTP FolderItem resolution: use `shell.NameSpace(FolderItem)`; `GetFolder()`/name-string Namespace calls are unreliable.
- Cast early-bound items with `win32com.client.Dispatch(item._oleobj_)` to obtain `ExtendedProperty`, `Verbs`, and `InvokeVerb`.
- `item.Size` is unreliable for MTP; use `ExtendedProperty('System.Size')`.
- Poll for before/after item lists and real ExtendedProperty sizes; do not treat an existing name as proof of a copy.
- Call COM in STA; use `pythoncom.CoInitialize()`.
- Run destructive verbs in subprocesses with hard timeout. A confirmation prompt may block and is why cleanup could not be completed reliably.
- PyInstaller: `--windowed --onedir --noconfirm --hidden-import=win32com.shell`; pywin32 runtime hooks included automatically.

## Artifacts
- `C:\Users\fhani\Documents\Code\FileTransferManager\spikes\s2_mtp.py`
- `C:\Users\fhani\Documents\Code\FileTransferManager\spikes\s2_focused_pc_to_phone.py`
- `C:\Users\fhani\Documents\Code\FileTransferManager\spikes\s2_pc_to_phone_verify.py`
- `C:\Users\fhani\Documents\Code\FileTransferManager\spikes\s2_result.json`
- `C:\Users\fhani\Documents\Code\FileTransferManager\spikes\SPIKE.md`
- `C:\Users\fhani\Documents\Code\FileTransferManager\spikes\tmp\filetransfermanager_spike.txt`
- `C:\Users\fhani\Documents\Code\FileTransferManager\spikes\tmp\filetransfermanager_copy_path.txt`
- `C:\Users\fhani\Documents\Code\FileTransferManager\spikes\tmp\filetransfermanager_copy_item.txt`
- `C:\Users\fhani\Documents\Code\FileTransferManager\spikes\tmp\名刺(他人)-Aulia Farhan Hanif.png`

## Phone artifacts left behind
- `Internal storage/FileTransferManagerTest2`
- `Download/filetransfermanager_copy_item.txt`
- `Download/filetransfermanager_copy_path.txt`
- `Download/filetransfermanager_copy_path_renamed.txt`

Cleanup RESOLVED 2026-12-19: with the phone unlocked, dynamic `InvokeVerb('Delete')` returned cleanly for the 3 test files and `FileTransferManagerTest2`; re-list verified no `filetransfermanager*` items remain in `Internal storage` or `Download`. Conclusion: delete hangs when the phone is locked/screen off — treat as a resilience case (timeout + `delete_pending`, prompt user to unlock), not an unsupported verb.

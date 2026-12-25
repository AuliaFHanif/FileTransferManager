import json
import sys
import time
import subprocess
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
TMP = PROJECT / "spikes" / "tmp"
TMP.mkdir(parents=True, exist_ok=True)
OUT = PROJECT / "spikes" / "s2_result.json"

import pythoncom
import win32com.client

result = {
    "device_present": False,
    "device_name": "A34 milik Farhan",
    "enum_seconds": None,
    "download_folder_seconds": None,
    "download_items": None,
    "download_listing": [],
    "phone_to_pc": {},
    "pc_to_phone": {},
    "delete": {},
    "create_folder": {},
    "rename": {},
    "phone_artifacts_left": [],
}

pythoncom.CoInitialize()
shell = win32com.client.gencache.EnsureDispatch("Shell.Application")

def dynamic_item(item):
    try:
        return win32com.client.Dispatch(item._oleobj_)
    except Exception:
        return item


items = []
start = time.perf_counter()
for attempt in range(3):
    try:
        ns17 = shell.NameSpace(17)
        children = ns17.Items()
        items = [children.Item(i) for i in range(children.Count)]
    except Exception as exc:
        items = []
        result["enumeration_error"] = repr(exc)
    names = [getattr(x, "Name", "") for x in items]
    print("Namespace(17) attempt", attempt + 1, names)
    if any(n == result["device_name"] for n in names):
        break
    if attempt < 2:
        time.sleep(20)
result["enum_seconds"] = round(time.perf_counter() - start, 3)

device = next((x for x in items if getattr(x, "Name", "") == result["device_name"]), None)
if device is None:
    print("Phone absent or inaccessible")
    OUT.write_text(json.dumps(result, indent=2), encoding="utf-8")
    sys.exit(2)
result["device_present"] = True

try:
    root = shell.NameSpace(device)
except Exception as exc:
    print("NameSpace(device) failed:", repr(exc))
    result["root_error"] = repr(exc)
    OUT.write_text(json.dumps(result, indent=2), encoding="utf-8")
    sys.exit(3)

storage = None
for i in range(root.Items().Count):
    x = root.Items().Item(i)
    if getattr(x, "Name", "") == "Internal storage":
        storage = x
        break
if storage is None:
    print("Internal storage not found")
    OUT.write_text(json.dumps(result, indent=2), encoding="utf-8")
    sys.exit(4)

try:
    storage_folder = shell.NameSpace(storage)
except Exception as exc:
    print("NameSpace(storage) failed:", repr(exc))
    result["storage_error"] = repr(exc)
    OUT.write_text(json.dumps(result, indent=2), encoding="utf-8")
    sys.exit(5)

folder = None
start = time.perf_counter()
for i in range(storage_folder.Items().Count):
    x = storage_folder.Items().Item(i)
    if getattr(x, "Name", "") in ("Download", "Documents"):
        folder = x
        break
result["download_folder_seconds"] = round(time.perf_counter() - start, 3)
result["download_folder_name"] = getattr(folder, "Name", None) if folder else None
if folder is None:
    print("Download/Documents folder not found")
    OUT.write_text(json.dumps(result, indent=2), encoding="utf-8")
    sys.exit(6)
phone_folder = shell.NameSpace(folder)

phone_items = phone_folder.Items()
count = phone_items.Count
result["download_items"] = count
listing = []
for i in range(min(count, 5)):
    item = dynamic_item(phone_items.Item(i))
    raw_size = item.ExtendedProperty("System.Size")
    raw_mtime = item.ExtendedProperty("System.DateModified")
    try:
        size_int = int(raw_size or 0)
    except Exception:
        size_int = None
    listing.append({
        "name": getattr(item, "Name", ""),
        "size": size_int,
        "size_type": type(raw_size).__name__,
        "size_is_real_int": isinstance(size_int, int),
        "date_modified": str(raw_mtime),
    })
result["download_listing"] = listing
print("Download items:", count)
for entry in listing:
    print(" ", entry)

# Phone -> PC: copy one existing file <= 200 KB.
src = None
expected_size = 0
for i in range(count):
    item = dynamic_item(phone_items.Item(i))
    try:
        size = int(item.ExtendedProperty("System.Size") or 0)
    except Exception:
        size = 0
    if 0 < size <= 200 * 1024:
        src = item
        expected_size = size
        break

if src:
    name = str(src.Name)
    local = TMP / name
    if local.exists():
        local.unlink()
    start = time.perf_counter()
    try:
        shell.NameSpace(str(TMP)).CopyHere(src, 0x14)
        deadline = time.time() + 8
        while time.time() < deadline:
            if local.exists() and local.stat().st_size == expected_size:
                break
            time.sleep(0.25)
        success = local.exists() and local.stat().st_size == expected_size
        result["phone_to_pc"] = {
            "name": name,
            "phone_size": expected_size,
            "local_size": local.stat().st_size if local.exists() else None,
            "success": success,
            "seconds": round(time.perf_counter() - start, 3),
            "api": "shell.Namespace(localDir).CopyHere(srcFolderItem, 0x14)",
        }
    except Exception as exc:
        result["phone_to_pc"] = {"name": name, "success": False, "error": repr(exc),
                                 "api": "shell.Namespace(localDir).CopyHere(srcFolderItem, 0x14)"}
    print("Phone->PC:", result["phone_to_pc"])
else:
    result["phone_to_pc"] = {"success": False, "reason": "no suitable <=200KB file",
                             "api": "copy skipped"}

# PC -> phone: try exact path string, then a local FolderItem.
spike_name = "filetransfermanager_spike.txt"
local_file = TMP / spike_name
local_file.write_bytes(b"FileTransferManager MTP spike\n")
local_file_size = local_file.stat().st_size
pc_folder = shell.NameSpace(str(TMP))
pc_item = pc_folder.ParseName(spike_name)
methods = []


def find_item(folder_obj, name):
    for i in range(folder_obj.Items().Count):
        item = dynamic_item(folder_obj.Items().Item(i))
        if getattr(item, "Name", "") == name:
            return item
    return None

for label, arg in (("string_path", str(local_file)), ("FolderItem", pc_item)):
    try:
        start = time.perf_counter()
        phone_folder.CopyHere(arg, 0x14)
        deadline = time.time() + 8
        found = None
        while time.time() < deadline:
            found = find_item(phone_folder, spike_name)
            if found:
                break
            time.sleep(0.25)
        raw_size = found.ExtendedProperty("System.Size") if found else None
        try:
            phone_size = int(raw_size or 0)
        except Exception:
            phone_size = None
        entry = {
            "method": label,
            "argument": str(arg),
            "success": bool(found),
            "size": phone_size,
            "right_size": bool(found and phone_size == local_file_size),
            "seconds": round(time.perf_counter() - start, 3),
            "api": "phone_folder.CopyHere(arg, 0x14)",
        }
        methods.append(entry)
        print("PC->phone:", entry)
        if found:
            break
    except Exception as exc:
        methods.append({"method": label, "argument": str(arg), "success": False,
                        "error": repr(exc), "api": "phone_folder.CopyHere(arg, 0x14)"})
        print("PC->phone:", methods[-1])
result["pc_to_phone"] = {"local_size": local_file_size, "methods": methods}

phone_spike = find_item(phone_folder, spike_name)

# Rename via dynamic Name property.
if phone_spike:
    try:
        phone_spike.Name = "filetransfermanager_spike_renamed.txt"
        time.sleep(1)
        renamed = find_item(phone_folder, "filetransfermanager_spike_renamed.txt")
        result["rename"] = {
            "api": "item.Name = 'filetransfermanager_spike_renamed.txt'",
            "success": bool(renamed),
            "original_absent": find_item(phone_folder, spike_name) is None,
        }
    except Exception as exc:
        result["rename"] = {"api": "item.Name = ...", "success": False, "error": repr(exc)}
else:
    result["rename"] = {"success": False, "reason": "test file not present"}
print("Rename:", result["rename"])

# Create FileTransferManagerTest in Internal storage: local empty directory CopyHere, NewFolder, then verb inspection/attempt.
folder_results = []
empty_dir = TMP / "FileTransferManagerTest"
empty_dir.mkdir(exist_ok=True)

# Method 1: CopyHere with path and FolderItem.
for label, arg in (("string_path", str(empty_dir)), ("FolderItem", shell.NameSpace(str(TMP)).ParseName("FileTransferManagerTest"))):
    try:
        start = time.perf_counter()
        storage_folder.CopyHere(arg, 0x14)
        deadline = time.time() + 5
        created = find_item(storage_folder, "FileTransferManagerTest")
        while time.time() < deadline and created is None:
            time.sleep(0.25)
            created = find_item(storage_folder, "FileTransferManagerTest")
        folder_results.append({"method": "CopyHere_" + label,
                               "api": "storage_folder.CopyHere(arg, 0x14)",
                               "argument": str(arg), "success": bool(created),
                               "seconds": round(time.perf_counter() - start, 3)})
        if created:
            break
    except Exception as exc:
        folder_results.append({"method": "CopyHere_" + label,
                               "api": "storage_folder.CopyHere(arg, 0x14)",
                               "argument": str(arg), "success": False, "error": repr(exc)})

# Method 2: dynamic NewFolder.
if find_item(storage_folder, "FileTransferManagerTest") is None:
    try:
        start = time.perf_counter()
        storage_folder.NewFolder("FileTransferManagerTest")
        time.sleep(1)
        created = find_item(storage_folder, "FileTransferManagerTest")
        folder_results.append({"method": "NewFolder",
                               "api": "storage_folder.NewFolder('FileTransferManagerTest')",
                               "success": bool(created),
                               "seconds": round(time.perf_counter() - start, 3)})
    except Exception as exc:
        folder_results.append({"method": "NewFolder",
                               "api": "storage_folder.NewFolder('FileTransferManagerTest')",
                               "success": False, "error": repr(exc)})

# Method 3: inspect and try standard new-folder verbs in a subprocess.
verb_script = r'''import pythoncom, win32com.client, json
pythoncom.CoInitialize()
sh=win32com.client.gencache.EnsureDispatch("Shell.Application")
n17=sh.NameSpace(17)
dev=None
for i in range(n17.Items().Count):
    x=n17.Items().Item(i)
    if getattr(x,"Name","")=="A34 milik Farhan": dev=x; break
out={"attempted":False,"methods":[],"error":None}
try:
    root=sh.NameSpace(dev)
    storage=None
    for i in range(root.Items().Count):
        x=root.Items().Item(i)
        if getattr(x,"Name","")=="Internal storage": storage=x; break
    sf=sh.NameSpace(storage) if storage else None
    if sf:
        target=sf.Self if hasattr(sf,"Self") else sf
        verbs=[]
        try:
            for j in range(target.Verbs().Count): verbs.append(str(target.Verbs().Item(j).Name))
        except Exception as exc:
            verbs=["verbs_error:"+repr(exc)]
        applicable=[v for v in verbs if any(k in v.lower() for k in ("new","folder","create"))]
        out["verbs"]=[str(v) for v in verbs]
        out["applicable_verbs"]=[str(v) for v in applicable]
        for verb in applicable:
            out["attempted"]=True
            try:
                target.InvokeVerb(verb)
                out["methods"].append({"verb":verb,"invoked":True})
            except Exception as exc:
                out["methods"].append({"verb":verb,"invoked":False,"error":repr(exc)})
except Exception as exc:
    out["error"]=repr(exc)
print(json.dumps(out))
'''
try:
    proc = subprocess.run([sys.executable, "-c", verb_script], capture_output=True, text=True, timeout=45)
    if proc.stdout.strip():
        verb_result = json.loads(proc.stdout.strip())
    else:
        verb_result = {"attempted": False, "error": "no output", "stderr": proc.stderr}
except subprocess.TimeoutExpired:
    verb_result = {"attempted": True, "timeout": True,
                   "api": "storage_folder.Self.InvokeVerb(applicable verb)",
                   "method": "Items()/Self InvokeVerb in 45s subprocess exceeded timeout"}
except Exception as exc:
    verb_result = {"attempted": False, "error": repr(exc)}
folder_results.append({"method": "InvokeVerb",
                       "api": "storage_folder.Self.Verbs()/InvokeVerb(applicable verb)",
                       **verb_result})
result["create_folder"] = folder_results
print("Create folder:", folder_results)

# Delete test file(s) and created test folder in a subprocess with a hard 45 s timeout.
delete_script = r'''import pythoncom,win32com.client,json
pythoncom.CoInitialize()
sh=win32com.client.gencache.EnsureDispatch("Shell.Application")
out={"events":[],"prompts_or_modal_risk":"unknown"}
n17=sh.NameSpace(17)
dev=None
for i in range(n17.Items().Count):
    x=n17.Items().Item(i)
    if getattr(x,"Name","")=="A34 milik Farhan": dev=x; break
if dev:
    root=sh.NameSpace(dev)
    storage=None
    for i in range(root.Items().Count):
        x=root.Items().Item(i)
        if getattr(x,"Name","")=="Internal storage": storage=x; break
    sf=sh.NameSpace(storage) if storage else None
    if sf:
        dl=None
        for i in range(sf.Items().Count):
            x=sf.Items().Item(i)
            if getattr(x,"Name","") in ("Download","Documents"): dl=x; break
        df=sh.NameSpace(dl) if dl else None
        if df:
            for name in ("filetransfermanager_spike.txt","filetransfermanager_spike_renamed.txt"):
                item=None
                for i in range(df.Items().Count):
                    x=df.Items().Item(i)
                    if getattr(x,"Name","")==name: item=x; break
                if item:
                    item=win32com.client.Dispatch(item._oleobj_) 
                    verbs=[]
                    try:
                        for j in range(item.Verbs().Count): verbs.append(str(item.Verbs().Item(j).Name))
                    except Exception as exc: verbs=["verbs_error:"+repr(exc)]
                    try:
                        item.InvokeVerb("Delete")
                        method="Delete"
                    except Exception as exc:
                        try:
                            item.InvokeVerb("")
                            method="default verb"
                        except Exception as exc2:
                            method="failed: "+repr(exc2)
                    out["events"].append({"name":name,"verbs":verbs,"invoke_method":method})
        folder=None
        for i in range(sf.Items().Count):
            x=sf.Items().Item(i)
            if getattr(x,"Name","")=="FileTransferManagerTest": folder=x; break
        if folder:
            folder=win32com.client.Dispatch(folder._oleobj_) 
            verbs=[]
            try:
                for j in range(folder.Verbs().Count): verbs.append(str(folder.Verbs().Item(j).Name))
            except Exception as exc: verbs=["verbs_error:"+repr(exc)]
            try:
                folder.InvokeVerb("Delete")
                method="Delete"
            except Exception as exc:
                method="failed: "+repr(exc)
            out["events"].append({"name":"FileTransferManagerTest","kind":"folder","verbs":verbs,"invoke_method":method})
print(json.dumps(out))
'''
try:
    proc = subprocess.run([sys.executable, "-c", delete_script], capture_output=True, text=True, timeout=45)
    if proc.stdout.strip():
        delete_events = json.loads(proc.stdout.strip())
    else:
        delete_events = {"events": [], "error": "no output", "stderr": proc.stderr}
except subprocess.TimeoutExpired:
    delete_events = {"events": [{"timeout": True,
                                "api": "item.InvokeVerb('Delete')",
                                "method": "delete subprocess exceeded 45 s"}]}
except Exception as exc:
    delete_events = {"events": [], "error": repr(exc)}
result["delete"] = {"api": "item.InvokeVerb('Delete') in 45 s subprocess",
                    **delete_events}
print("Delete:", result["delete"])

# Allow shell operations to settle, then re-list and report leftovers.
time.sleep(5)
left = []
try:
    phone_spike_check = find_item(phone_folder, spike_name)
    renamed_check = find_item(phone_folder, "filetransfermanager_spike_renamed.txt")
    if phone_spike_check:
        left.append("Download/filetransfermanager_spike.txt")
    if renamed_check:
        left.append("Download/filetransfermanager_spike_renamed.txt")
    if find_item(storage_folder, "FileTransferManagerTest"):
        left.append("Internal storage/FileTransferManagerTest")
except Exception as exc:
    result["cleanup_relist_error"] = repr(exc)
result["phone_artifacts_left"] = left
print("Phone artifacts left:", left)

OUT.write_text(json.dumps(result, indent=2), encoding="utf-8")
print("Wrote", OUT)

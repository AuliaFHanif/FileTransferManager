"""WPD-direct upload: one COM-backed core, subprocess launcher, and fake seam."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from threading import Thread
import ctypes
import json
import queue
import subprocess
import sys
import time
import unicodedata

from filetransfermanager.core.errors import FileTransferManagerError


def name_key(value: str) -> str:
    return unicodedata.normalize("NFC", str(value).replace("/", "\\")).casefold()


@dataclass(frozen=True)
class WpdUploadResult:
    bytes_written: int
    elapsed_s: float
    optimal_chunk: int
    commit_hresult: int
    new_object_id: str = ""
    baseline_ids: list[str] | None = None
    deleted_partials: list[str] | None = None


def _error(code: str, detail: str, *, retryable: bool = False,
           stage: str = "pre_commit", hresult: int | None = None) -> FileTransferManagerError:
    exc = FileTransferManagerError(code, detail, retryable)
    exc.stage = stage
    exc.hresult = hresult
    return exc


def _validate_write(written: int, requested: int) -> None:
    if written <= 0 or written != requested:
        raise _error("io_error", f"short WPD write: wrote {written}, expected {requested}", retryable=True, stage="pre_commit")


def _validate_commit_hresult(hresult: int) -> None:
    hresult = int(hresult) & 0xffffffff
    if hresult:
        raise _error("io_error", f"WPD Commit HRESULT 0x{hresult:08x}",
                     retryable=False, stage="post_commit", hresult=hresult)


def _run_wpd_core(com_backend, device_name: str, rel_dir: str, local_path: str,
                  target_name: str | None = None, on_progress=None,
                  cancel_check=None, timeout_s=None) -> WpdUploadResult:
    started = time.monotonic()
    session = stream = None
    baseline_ids: set[str] = set()
    new_object_id = ""
    committed = success = False
    cleanup_allowed = False
    deleted: list[str] = []

    def deadline():
        if timeout_s is not None and time.monotonic() - started >= timeout_s:
            raise _error("timeout", "WPD upload deadline exceeded", retryable=True)

    try:
        session = com_backend.open(device_name)
        deadline()
        folder_id = session.resolve_folder(rel_dir)
        children = session.enum_children(folder_id)
        baseline_ids = {str(oid) for oid in children}
        name = target_name or Path(local_path).name
        if any(name_key(str(row.get("name", ""))) == name_key(name) for row in children.values()):
            raise _error("target_exists", name, retryable=False)

        local = Path(local_path)
        if not local.is_file():
            raise _error("source_gone", str(local), retryable=True)
        declared = local.stat().st_size
        stream = session.create_stream(folder_id, name, declared)
        chunk = max(65536, int(getattr(stream, "optimal_chunk", 262144) or 262144))
        written = 0

        with local.open("rb") as handle:
            while True:
                deadline()
                if cancel_check and cancel_check():
                    raise _error("cancelled", "cancelled during WPD upload")
                part = handle.read(chunk)
                if not part:
                    break
                n = int(stream.write(part))
                _validate_write(n, len(part))
                written += n
                if on_progress:
                    on_progress(written, declared)
                if local.stat().st_size != declared:
                    raise _error("size_mismatch", "source size changed during WPD upload", retryable=True)

        if local.stat().st_size != declared or written != declared:
            raise _error("size_mismatch", f"source/stream size mismatch: {written} vs {declared}", retryable=True)
        deadline()
        if cancel_check and cancel_check():
            raise _error("cancelled", "cancelled before WPD commit")

        hr = int(stream.commit()) & 0xffffffff
        _validate_commit_hresult(hr)
        committed = True
        try:
            new_object_id = str(stream.get_object_id() or "").strip()
        except Exception:
            new_object_id = ""

        if new_object_id:
            props = session.read_object_props(new_object_id)
            oid_name = str(props.get("name", "") or "")
            oid_parent = str(props.get("parent", "") or "")
            oid_size = int(props.get("size", -1))
            if oid_parent != folder_id or name_key(oid_name) != name_key(name):
                raise _error("needs_cleanup", f"direct object identity mismatch: {new_object_id}",
                             retryable=False, stage="post_commit")
            if oid_size != declared:
                cleanup_allowed = True
                try:
                    session.delete_object(new_object_id)
                    deleted.append(new_object_id)
                except Exception:
                    cleanup_allowed = False
                    raise _error("needs_cleanup", f"wrong-size object {new_object_id} could not be deleted",
                                 retryable=False, stage="post_commit")
                raise _error("size_mismatch", f"new object {new_object_id} size mismatch: got {oid_size}, expected {declared}",
                             retryable=False, stage="post_commit")
        else:
            # GetObjectID unavailable (Samsung A34 evidence: IPortableDeviceDataStream QI
            # succeeded, GetObjectID returned 0x80070490). Derive identity from folder diff.
            after = {}
            for _ in range(20):
                after = session.enum_children(folder_id)
                new_ids = [oid for oid in after if str(oid) not in baseline_ids]
                if new_ids:
                    break
                time.sleep(0.05)
            new_ids = [oid for oid in after if str(oid) not in baseline_ids]
            matches = [oid for oid in new_ids
                       if name_key(str(after[oid].get("name", ""))) == name_key(name)]
            if len(matches) == 0:
                raise _error("io_error", "WPD Commit outcome unverified: no new matching object",
                             retryable=False, stage="post_commit")
            if len(matches) > 1:
                raise _error("needs_cleanup", f"multiple new objects match target name: {name}",
                             retryable=False, stage="post_commit")
            new_object_id = str(matches[0])
            props = session.read_object_props(new_object_id)
            oid_name = str(props.get("name", "") or "")
            oid_parent = str(props.get("parent", "") or "")
            oid_size = int(props.get("size", -1))
            if oid_parent != folder_id or name_key(oid_name) != name_key(name):
                raise _error("needs_cleanup", f"fallback object identity mismatch: {new_object_id}",
                             retryable=False, stage="post_commit")
            if oid_size != declared:
                cleanup_allowed = True
                try:
                    session.delete_object(new_object_id)
                    deleted.append(new_object_id)
                except Exception:
                    cleanup_allowed = False
                    raise _error("needs_cleanup", f"wrong-size object {new_object_id} could not be deleted",
                                 retryable=False, stage="post_commit")
                raise _error("size_mismatch", f"new object {new_object_id} size mismatch: got {oid_size}, expected {declared}",
                             retryable=False, stage="post_commit")

        success = True
        return WpdUploadResult(written, time.monotonic() - started, chunk, 0,
                               new_object_id, sorted(baseline_ids), deleted)
    except FileTransferManagerError:
        raise
    except Exception as exc:
        raise _error("io_error", repr(exc), retryable=True)
    finally:
        if (cleanup_allowed and committed and new_object_id and not success
                and new_object_id not in deleted and session is not None):
            try:
                session.delete_object(new_object_id)
                deleted.append(new_object_id)
            except Exception:
                pass
        if session is not None:
            try:
                session.close()
            except Exception:
                pass


class ComtypesStream:
    def __init__(self, unknown, istream, data_stream_interface, optimal_chunk: int):
        self.unknown = unknown
        self.istream = istream
        self.data_stream_interface = data_stream_interface
        self.optimal_chunk = optimal_chunk

    def write(self, data: bytes) -> int:
        buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
        result = self.istream.Write(ctypes.cast(buf, ctypes.c_void_p), len(data))
        if isinstance(result, tuple):
            return int(result[-1])
        return int(result)

    def commit(self) -> int:
        try:
            result = self.istream.Commit(0)
            if result is None:
                return 0
            return int(result[-1] if isinstance(result, tuple) else result) & 0xffffffff
        except Exception as exc:
            hr = getattr(exc, "hresult", getattr(exc, "error_code", None))
            if hr is not None:
                return int(hr) & 0xffffffff
            raise

    def get_object_id(self) -> str:
        try:
            ds = self.unknown.QueryInterface(self.data_stream_interface)
            value = ds.GetObjectID()
        except Exception:
            return ""
        if isinstance(value, (tuple, list)):
            value = value[0] if value else ""
        return str(value or "").strip()


class ComtypesBackend:
    def open(self, device_name: str):
        try:
            import comtypes
            import comtypes.client
            import pythoncom
            from comtypes import COMMETHOD, GUID, HRESULT, IUnknown
        except Exception as exc:
            raise _error("unsupported", f"WPD/COM unavailable: {exc}")
        try:
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        except Exception:
            try:
                pythoncom.CoInitializeEx(pythoncom.COINIT_MULTITHREADED)
            except Exception:
                pass
        return ComtypesSession(comtypes, comtypes.client, device_name)


class ComtypesSession:
    def __init__(self, comtypes, client, device_name: str):
        from comtypes import COMMETHOD, GUID, HRESULT, IUnknown
        from ctypes import POINTER, c_longlong, c_ulong, c_ulonglong, c_void_p, c_wchar_p

        class IStream(IUnknown):
            _iid_ = GUID("{0000000C-0000-0000-C000-000000000046}")
            _methods_ = [
                COMMETHOD([], HRESULT, "Read", (["in"], c_void_p, "pv"), (["in"], c_ulong, "cb"), (["out"], POINTER(c_ulong), "pcbRead")),
                COMMETHOD([], HRESULT, "Write", (["in"], c_void_p, "pv"), (["in"], c_ulong, "cb"), (["out"], POINTER(c_ulong), "pcbWritten")),
                COMMETHOD([], HRESULT, "Seek", (["in"], c_longlong, "dlibMove"), (["in"], c_ulong, "dwOrigin"), (["out"], POINTER(c_ulonglong), "plibNewPosition")),
                COMMETHOD([], HRESULT, "SetSize", (["in"], c_ulonglong, "libNewSize")),
                COMMETHOD([], HRESULT, "CopyTo", (["in"], c_void_p, "pstm"), (["in"], c_ulonglong, "cb"), (["out"], POINTER(c_ulonglong), "pcbRead"), (["out"], POINTER(c_ulonglong), "pcbWritten")),
                COMMETHOD([], HRESULT, "Commit", (["in"], c_ulong, "grfCommitFlags")),
                COMMETHOD([], HRESULT, "Revert"),
                COMMETHOD([], HRESULT, "LockRegion", (["in"], c_ulonglong, "libOffset"), (["in"], c_ulonglong, "cb"), (["in"], c_ulong, "dwLockType")),
                COMMETHOD([], HRESULT, "UnlockRegion", (["in"], c_ulonglong, "libOffset"), (["in"], c_ulonglong, "cb"), (["in"], c_ulong, "dwLockType")),
                COMMETHOD([], HRESULT, "Stat", (["out"], c_void_p, "pstatstg"), (["in"], c_ulong, "grfStatFlag")),
                COMMETHOD([], HRESULT, "Clone", (["out"], POINTER(POINTER(IUnknown)), "ppstm")),
            ]

        class IPortableDeviceDataStream(IStream):
            _iid_ = GUID("{88E04DB3-1012-4D64-9996-F703A950D3F4}")
            _methods_ = IStream._methods_ + [
                COMMETHOD([], HRESULT, "GetObjectID", (["out"], POINTER(c_wchar_p), "ppszObjectID"))
            ]

        self._comtypes = comtypes
        self._client = client
        self._IStream = IStream
        self._IDataStream = IPortableDeviceDataStream
        self._api = client.GetModule("PortableDeviceApi.dll")
        self._types = client.GetModule("PortableDeviceTypes.dll")
        self._device_name = device_name
        self._device = None
        self._content = None
        self._props = None
        self.FMT_OBJECT = "{EF6B490D-5CD8-437A-AFFC-DA8B60EE4A3C}"
        self.FMT_CLIENT = "{26D4979A-E643-4626-9E2B-736DC0C92FDC}"
        self.key_name = self.key(self.FMT_OBJECT, 4)
        self.key_original = self.key(self.FMT_OBJECT, 12)
        self.key_type = self.key(self.FMT_OBJECT, 7)
        self.key_parent = self.key(self.FMT_OBJECT, 3)
        self.key_size = self.key(self.FMT_OBJECT, 11)
        self.key_client_name = self.key(self.FMT_CLIENT, 12)
        self.folder_guid = comtypes.GUID("{27E2E392-A111-48E0-AB0C-E17705A05F85}")
        self.storage_guid = comtypes.GUID("{ECAC4DA7-3B9A-6D40-A8C5-1F1F7C7A4D8D}")
        self.file_guid = comtypes.GUID("{0085E0A6-8D34-45D7-BC5C-447E4DE1E5B1}")
        self._open_matches()

    def key(self, fmtid: str, pid: int):
        k = self._api._tagpropertykey()
        k.fmtid = self._comtypes.GUID(fmtid)
        k.pid = pid
        return k

    def kc(self, keys):
        coll = self._client.CreateObject(self._types.PortableDeviceKeyCollection,
                                         interface=self._api.IPortableDeviceKeyCollection)
        for k in keys:
            coll.Add(k)
        return coll

    def safe_string(self, vals, key) -> str:
        try:
            return vals.GetStringValue(key)
        except Exception:
            return ""

    def safe_guid(self, vals, key):
        try:
            return vals.GetGuidValue(key)
        except Exception:
            return None

    def setup_paths(self) -> list[str]:
        class GS(ctypes.Structure):
            _fields_ = [("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort),
                        ("Data3", ctypes.c_ushort), ("Data4", ctypes.c_ubyte * 8)]
        class IFACE(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_ulong), ("InterfaceClassGuid", GS),
                        ("Flags", ctypes.c_ulong), ("Reserved", ctypes.c_size_t)]
        wpd = GS(0x6AC27878, 0xA6FA, 0x4155,
                 (ctypes.c_ubyte * 8)(0xBA, 0x85, 0xF9, 0x8F, 0x49, 0x1D, 0x4F, 0x33))
        setup = ctypes.WinDLL("setupapi", use_last_error=True)
        gd = setup.SetupDiGetClassDevsW
        gd.argtypes = [ctypes.POINTER(GS), ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_ulong]
        gd.restype = ctypes.c_void_p
        ei = setup.SetupDiEnumDeviceInterfaces
        ei.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(GS), ctypes.c_ulong, ctypes.POINTER(IFACE)]
        ei.restype = ctypes.c_int
        det = setup.SetupDiGetDeviceInterfaceDetailW
        det.argtypes = [ctypes.c_void_p, ctypes.POINTER(IFACE), ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p]
        det.restype = ctypes.c_int
        h = gd(ctypes.byref(wpd), None, None, 0x12)
        if not h or h == ctypes.c_void_p(-1).value:
            return []
        out = []
        try:
            i = 0
            while True:
                iface = IFACE(); iface.cbSize = ctypes.sizeof(IFACE)
                if not ei(h, None, ctypes.byref(wpd), i, ctypes.byref(iface)):
                    break
                i += 1
                req = ctypes.c_ulong()
                det(h, ctypes.byref(iface), None, 0, ctypes.byref(req), None)
                if req.value <= ctypes.sizeof(ctypes.c_ulong):
                    continue
                buf = ctypes.create_string_buffer(req.value)
                ctypes.cast(buf, ctypes.POINTER(ctypes.c_ulong))[0] = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
                if det(h, ctypes.byref(iface), buf, req.value, None, None):
                    addr = ctypes.addressof(buf) + ctypes.sizeof(ctypes.c_ulong)
                    path = ctypes.wstring_at(addr)
                    if path:
                        out.append(path)
        finally:
            setup.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
            setup.SetupDiDestroyDeviceInfoList(h)
        return list(dict.fromkeys(out))

    def _open_matches(self):
        matches = []
        for path in self.setup_paths():
            candidate = self._client.CreateObject(self._api.PortableDevice, interface=self._api.IPortableDevice)
            vals = self._client.CreateObject(self._types.PortableDeviceValues, interface=self._api.IPortableDeviceValues)
            vals.SetStringValue(self.key(self.FMT_CLIENT, 2), "FileTransferManager")
            vals.SetUnsignedIntegerValue(self.key(self.FMT_CLIENT, 3), 0)
            vals.SetUnsignedIntegerValue(self.key(self.FMT_CLIENT, 4), 1)
            vals.SetUnsignedIntegerValue(self.key(self.FMT_CLIENT, 5), 0)
            vals.SetUnsignedIntegerValue(self.key(self.FMT_CLIENT, 8), 0x80000000 | 0x40000000)
            try:
                candidate.Open(path, vals)
                friendly = ""
                try:
                    pv = candidate.Content().Properties().GetValues("DEVICE", self.kc([self.key_client_name, self.key_name, self.key_original]))
                    friendly = self.safe_string(pv, self.key_client_name) or self.safe_string(pv, self.key_original) or self.safe_string(pv, self.key_name)
                except Exception:
                    pass
                if not friendly:
                    try:
                        mgr = self._client.CreateObject(self._api.PortableDeviceManager, interface=self._api.IPortableDeviceManager)
                        friendly = mgr.GetDeviceFriendlyName(path, 1024, 0)[0]
                    except Exception:
                        pass
                if name_key(friendly) == name_key(self._device_name):
                    matches.append(candidate)
                else:
                    candidate.Close()
            except Exception:
                try:
                    candidate.Close()
                except Exception:
                    pass
        if not matches:
            raise _error("device_gone", f"device not found: {self._device_name}", retryable=True)
        if len(matches) > 1:
            for candidate in matches:
                try:
                    candidate.Close()
                except Exception:
                    pass
            raise _error("device_ambiguous", f"multiple devices match: {self._device_name}")
        self._device = matches[0]
        self._content = self._device.Content()
        self._props = self._content.Properties()

    def enum_ids(self, parent: str) -> list[str]:
        enum = self._content.EnumObjects(0, parent, None)
        ids = []
        while True:
            arr, count = enum.Next(1)
            if count == 0 or not arr:
                break
            oid = arr if isinstance(arr, str) else (arr[0] if len(arr) > 0 else None)
            if not oid:
                break
            oid = unicodedata.normalize("NFC", oid)
            if oid not in ids:
                ids.append(oid)
        return ids

    def resolve_folder(self, rel_dir: str) -> str:
        storages = []
        for oid in self.enum_ids("DEVICE"):
            pv = self._props.GetValues(oid, self.kc([self.key_name, self.key_original, self.key_type]))
            name = self.safe_string(pv, self.key_original) or self.safe_string(pv, self.key_name)
            ctype = self.safe_guid(pv, self.key_type)
            if ctype == self.storage_guid or name_key(name) in ("internal storage", "phone", "phone storage", "sd card"):
                storages.append((oid, name))
        if not storages:
            raise _error("not_found", "storage root")
        current = next((oid for oid, name in storages if name_key(name) == "internal storage"), storages[0][0])
        for part in [p for p in rel_dir.replace("/", "\\").strip("\\").split("\\") if p]:
            found = None
            for oid in self.enum_ids(current):
                pv = self._props.GetValues(oid, self.kc([self.key_name, self.key_original, self.key_type]))
                name = self.safe_string(pv, self.key_original) or self.safe_string(pv, self.key_name)
                if name_key(name) == name_key(part) and self.safe_guid(pv, self.key_type) == self.folder_guid:
                    found = oid
                    break
            if found is None:
                raise _error("not_found", rel_dir)
            current = found
        return current

    def enum_children(self, folder_id: str) -> dict:
        result = {}
        for oid in self.enum_ids(folder_id):
            pv = self._props.GetValues(oid, self.kc([self.key_name, self.key_original, self.key_size, self.key_parent]))
            name = self.safe_string(pv, self.key_original) or self.safe_string(pv, self.key_name)
            try:
                size = int(pv.GetUnsignedLargeIntegerValue(self.key_size))
            except Exception:
                size = None
            result[oid] = {"name": name, "size": size}
        return result

    def create_stream(self, folder_id: str, name: str, size: int):
        vals = self._client.CreateObject(self._types.PortableDeviceValues, interface=self._api.IPortableDeviceValues)
        vals.SetStringValue(self.key_parent, folder_id)
        vals.SetStringValue(self.key_name, name)
        vals.SetStringValue(self.key_original, name)
        vals.SetGuidValue(self.key_type, self.file_guid)
        vals.SetUnsignedLargeIntegerValue(self.key_size, size)
        unknown, optimal, *rest = self._content.CreateObjectWithPropertiesAndData(vals, 0)
        istream = unknown.QueryInterface(self._IStream)
        return ComtypesStream(unknown, istream, self._IDataStream, int(optimal or 262144))

    def read_object_props(self, object_id: str) -> dict:
        pv = self._props.GetValues(object_id,
                                   self.kc([self.key_name, self.key_original, self.key_size, self.key_parent]))
        name = self.safe_string(pv, self.key_original) or self.safe_string(pv, self.key_name)
        try:
            size = int(pv.GetUnsignedLargeIntegerValue(self.key_size))
        except Exception:
            size = -1
        try:
            parent = pv.GetStringValue(self.key_parent)
        except Exception:
            parent = ""
        return {"name": name, "size": size, "parent": parent}

    def delete_object(self, object_id: str) -> None:
        coll = self._client.CreateObject(self._types.PortableDevicePropVariantCollection,
                                         interface=self._types.IPortableDevicePropVariantCollection)
        coll.Add(object_id)
        self._content.Delete(coll)

    def close(self) -> None:
        if self._device is not None:
            try:
                self._device.Close()
            except Exception:
                pass
        try:
            import pythoncom
            pythoncom.CoUninitialize()
        except Exception:
            try:
                self._comtypes.CoUninitialize()
            except Exception:
                pass


def _real_wpd_upload(device_name, rel_dir, local_path, target_name=None,
                     on_progress=None, cancel_check=None, timeout_s=None,
                     com_backend=None):
    backend = com_backend if com_backend is not None else ComtypesBackend()
    return _run_wpd_core(backend, device_name, rel_dir, local_path,
                         target_name, on_progress, cancel_check, timeout_s)




def _reap_or_kill(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
    else:
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
    for pipe in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
        if pipe is not None:
            try:
                pipe.close()
            except Exception:
                pass

def upload_file(device_name, rel_dir, local_path, target_name=None, *,
                on_progress=None, cancel_check=None, timeout_s=None,
                backend=None, com_backend=None, _worker_cmd=None) -> WpdUploadResult:
    if backend is not None:
        value = backend.upload_file(device_name, rel_dir, local_path, target_name,
                                    on_progress, cancel_check, timeout_s) if hasattr(backend, "upload_file") else backend(
                                        device_name, rel_dir, local_path, target_name,
                                        on_progress, cancel_check, timeout_s)
        return WpdUploadResult(**value) if isinstance(value, dict) else value
    if com_backend is not None:
        return _real_wpd_upload(device_name, rel_dir, local_path, target_name,
                                on_progress, cancel_check, timeout_s, com_backend)

    args = json.dumps({"device_name": device_name, "rel_dir": rel_dir,
                       "local_path": str(local_path), "target_name": target_name,
                       "timeout_s": timeout_s})
    cmd = ([sys.executable, "--wpd-worker", args] if getattr(sys, "frozen", False)
           else [sys.executable, "-m", "filetransfermanager.mtp.wpd_upload", "--worker", args])
    if _worker_cmd is not None:
        cmd = list(_worker_cmd)
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW") else 0
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace", creationflags=flags)
    lines: queue.Queue = queue.Queue()
    deadline = time.monotonic() + (timeout_s or 240.0)

    def reader():
        assert proc.stdout is not None
        for line in proc.stdout:
            if line.strip():
                lines.put(line.strip())

    Thread(target=reader, name="FileTransferManager-WPD-stdout", daemon=True).start()
    try:
        while True:
            if cancel_check and cancel_check():
                proc.terminate()
                raise _error("cancelled", "WPD subprocess cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                proc.terminate()
                raise _error("stalled", "WPD subprocess timeout; COM session terminated", retryable=True)
            try:
                line = lines.get(timeout=min(0.1, remaining))
            except queue.Empty:
                continue
            try:
                event = json.loads(line)
            except Exception:
                continue
            if event.get("event") == "progress":
                if on_progress:
                    on_progress(int(event.get("bytes", 0)), int(event.get("total", 0)))
            elif event.get("event") == "result":
                hr_text = str(event.get("commit_hresult", "0x00000000")).lower()
                hr = int(hr_text.replace("0x", ""), 16) if hr_text.startswith("0x") else int(hr_text)
                return WpdUploadResult(int(event.get("bytes", 0)), float(event.get("elapsed_s", 0)),
                                       int(event.get("optimal_chunk", 65536)), hr,
                                       str(event.get("new_object_id", "")),
                                       list(event.get("baseline_ids", []) or []),
                                       list(event.get("deleted_partials", []) or []))
            elif event.get("event") == "error":
                stage = event.get("stage", "pre_commit")
                code = event.get("code", "io_error")
                retryable = bool(stage == "pre_commit" and code in ("timeout", "stalled", "io_error", "device_gone", "size_mismatch"))
                raise _error(code, event.get("detail", "WPD upload failed"),
                             retryable=retryable, stage=stage, hresult=event.get("hresult"))
    finally:
        _reap_or_kill(proc)


def _worker(args: dict) -> int:
    def progress(done: int, total: int) -> None:
        print(json.dumps({"event": "progress", "bytes": done, "total": total}), flush=True)
    started = time.monotonic()
    try:
        result = _real_wpd_upload(args["device_name"], args["rel_dir"], args["local_path"],
                                  args.get("target_name"), progress, lambda: False, args.get("timeout_s"))
        print(json.dumps({"event": "result", "bytes": result.bytes_written,
                          "elapsed_s": round(time.monotonic() - started, 3),
                          "optimal_chunk": result.optimal_chunk,
                          "commit_hresult": f"0x{result.commit_hresult:08x}",
                          "new_object_id": result.new_object_id,
                          "baseline_ids": result.baseline_ids or [],
                          "deleted_partials": result.deleted_partials or []}), flush=True)
        return 0
    except FileTransferManagerError as exc:
        print(json.dumps({"event": "error", "code": exc.code,
                          "stage": getattr(exc, "stage", "pre_commit"),
                          "hresult": getattr(exc, "hresult", None),
                          "detail": exc.detail}), flush=True)
        return 2


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--worker":
        raise SystemExit(_worker(json.loads(sys.argv[2])))

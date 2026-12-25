import ctypes
import sys
import time
import unicodedata
import uuid
import subprocess
from ctypes import POINTER, c_longlong, c_ulong, c_ulonglong, c_void_p, c_wchar_p

import comtypes
import comtypes.client
import pythoncom
from comtypes import COMMETHOD, GUID, HRESULT, IUnknown

sys.path.insert(0, r'C:\Users\fhani\Documents\Code\FileTransferManager')
from spikes.s4_wpd_upload import setupapi_device_paths, key, create_key_collection, enum_ids, safe_string, safe_guid, safe_u64, IStream

DEVICE='A34 milik Farhan'; PROJECT=r'C:\Users\fhani\Documents\Code\FileTransferManager'; VENV=PROJECT+r'\.venv\Scripts\python.exe'

class IPortableDeviceDataStream(IStream):
    _iid_=GUID('{88e04db3-1012-4d64-9996-f703a950d3f4}')
    _methods_=IStream._methods_+[COMMETHOD([],HRESULT,'GetObjectID',(['out'],POINTER(c_wchar_p),'ppszObjectID'))]

print('PROBE start')
try:
    comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
except Exception:
    pass
api=comtypes.client.GetModule('PortableDeviceApi.dll')
types=comtypes.client.GetModule('PortableDeviceTypes.dll')
dev=content=props=None
FMT_CLIENT='{26D4979A-E643-4626-9E2B-736DC0C92FDC}'; FMT_OBJECT='{EF6B490D-5CD8-437A-AFFC-DA8B60EE4A3C}'; FMT_STORAGE='{01A3057A-74D6-4E80-BEA7-DC4C212CE50A}'
kn=key(api,FMT_OBJECT,4); ko=key(api,FMT_OBJECT,12); kt=key(api,FMT_OBJECT,7); kp=key(api,FMT_OBJECT,3); ks=key(api,FMT_OBJECT,11); kcn=key(api,FMT_CLIENT,12)
FOLDER=comtypes.GUID('{27E2E392-A111-48E0-AB0C-E17705A05F85}'); STORAGE=comtypes.GUID('{ECAC4DA7-3B9A-6D40-A8C5-1F1F7C7A4D8D}'); FILE=comtypes.GUID('{0085E0A6-8D34-45D7-BC5C-447E4DE1E5B1}')

for did in setupapi_device_paths():
    candidate=comtypes.client.CreateObject(api.PortableDevice,interface=api.IPortableDevice)
    vals=comtypes.client.CreateObject(types.PortableDeviceValues,interface=api.IPortableDeviceValues)
    vals.SetStringValue(key(api,FMT_CLIENT,2),'FileTransferManager probe'); vals.SetUnsignedIntegerValue(key(api,FMT_CLIENT,3),0); vals.SetUnsignedIntegerValue(key(api,FMT_CLIENT,4),1); vals.SetUnsignedIntegerValue(key(api,FMT_CLIENT,5),0); vals.SetUnsignedIntegerValue(key(api,FMT_CLIENT,8),0x80000000|0x40000000)
    try:
        candidate.Open(did,vals)
        friendly=''
        try:
            pv=candidate.Content().Properties().GetValues('DEVICE',create_key_collection(types,api,[kcn,kn,ko]))
            friendly=safe_string(pv,kcn) or safe_string(pv,ko) or safe_string(pv,kn)
        except Exception:
            try:
                mgr=comtypes.client.CreateObject(api.PortableDeviceManager,interface=api.IPortableDeviceManager)
                friendly=mgr.GetDeviceFriendlyName(did,1024,0)[0]
            except Exception: pass
        print('DEVICE',repr(friendly),repr(did))
        if unicodedata.normalize('NFC',friendly).casefold()==unicodedata.normalize('NFC',DEVICE).casefold():
            dev=candidate; content=candidate.Content(); props=content.Properties(); break
        candidate.Close()
    except Exception as exc:
        print('OPEN_FAIL',repr(exc));
        try:candidate.Close()
        except Exception:pass

if dev is None:
    print('RESULT device_not_found'); sys.exit(2)

root_ids=enum_ids(content,'DEVICE'); storage_ids=[]
for oid in root_ids:
    pv=props.GetValues(oid,create_key_collection(types,api,[kn,ko,kt]))
    name=safe_string(pv,ko) or safe_string(pv,kn); ctype=safe_guid(pv,kt)
    if ctype==STORAGE or name.casefold()=='internal storage': storage_ids.append((oid,name))
print('STORAGE_IDS',storage_ids)
storage=next((oid for oid,name in storage_ids if name.casefold()=='internal storage'),storage_ids[0][0])

def find_folder(parent):
    q=[parent]
    while q:
        cur=q.pop(0)
        for oid in enum_ids(content,cur):
            pv=props.GetValues(oid,create_key_collection(types,api,[kn,ko,kt]))
            name=safe_string(pv,ko) or safe_string(pv,kn); ctype=safe_guid(pv,kt)
            if name.casefold()=='download': return oid
            if ctype==FOLDER: q.append(oid)
    return None
folder=find_folder(storage); print('DOWNLOAD_ID',folder)

def snapshot():
    out={}
    for oid in enum_ids(content,folder):
        pv=props.GetValues(oid,create_key_collection(types,api,[kn,ko,ks,kp]))
        name=safe_string(pv,ko) or safe_string(pv,kn)
        size=safe_u64(pv,ks)
        parent=safe_string(pv,kp)
        out[oid]=(unicodedata.normalize('NFC',name),size,parent)
    return out
before=snapshot(); print('BASELINE_COUNT',len(before)); print('BASELINE_FILETRANSFERMANAGER',[k+'=>'+repr(v) for k,v in before.items() if v[0].startswith('filetransfermanager_')])
name='filetransfermanager_wpd_'+uuid.uuid4().hex[:8]+'.bin'; payload=b'probe'
vals=comtypes.client.CreateObject(types.PortableDeviceValues,interface=api.IPortableDeviceValues)
vals.SetStringValue(kp,folder); vals.SetStringValue(kn,name); vals.SetStringValue(ko,name); vals.SetGuidValue(kt,FILE); vals.SetUnsignedLargeIntegerValue(ks,len(payload))
unknown,optimal,*rest=content.CreateObjectWithPropertiesAndData(vals,0)
print('CREATE_OPTIMAL',optimal)
istream=unknown.QueryInterface(IStream)
buf=ctypes.create_string_buffer(payload)
wr=istream.Write(ctypes.cast(buf,c_void_p),len(payload)); print('WRITE',repr(wr))
try:
    hri=istream.Commit(0); print('COMMIT_NOEXC',hex(int(hri)&0xffffffff) if hri is not None else '0x00000000')
except Exception as exc:
    hr=getattr(exc,'hresult',getattr(exc,'error_code',None)); print('COMMIT_EXC',hex(hr&0xffffffff) if isinstance(hr,int) else repr(hr)); hri=hr

qi_h='not_attempted'; oid=''; oid_exc=''
try:
    ds=unknown.QueryInterface(IPortableDeviceDataStream); qi_h='s_ok'
    print('DATASTREAM_QI success');
    try:
        oid_result=ds.GetObjectID()
        print('GETOBJECTID_RESULT',repr(oid_result))
        if isinstance(oid_result,(tuple,list)):
            oid=oid_result[0] if oid_result else ''
        else:
            oid=str(oid_result or '')
    except Exception as exc:
        hr=getattr(exc,'hresult',getattr(exc,'error_code',None)); oid_exc=hex(hr&0xffffffff) if isinstance(hr,int) else repr(exc); print('GETOBJECTID_EXC',oid_exc)
except Exception as exc:
    hr=getattr(exc,'hresult',getattr(exc,'error_code',None)); qi_h=hex(hr&0xffffffff) if isinstance(hr,int) else repr(exc); print('DATASTREAM_QI_FAIL',qi_h)

print('GETOBJECTID_STRING',repr(oid))
after=snapshot(); newids=[oid2 for oid2 in after if oid2 not in before]
print('NEW_IDS',[(oid2,after[oid2]) for oid2 in newids])
print('NEW_NAME_MATCH',[(oid2,after[oid2]) for oid2 in newids if after[oid2][0].casefold()==name.casefold()])

try:
    dev.Close(); print('DEVICE_CLOSED')
except Exception as exc: print('CLOSE_FAIL',repr(exc))

cp=subprocess.run([VENV,'-c',"from filetransfermanager.mtp.shell_com import ShellComProvider; p=ShellComProvider('A34 milik Farhan'); p.delete_on_phone('Download\\\\"+name+"')"],cwd=PROJECT,text=True,capture_output=True,timeout=90)
print('SHELL_DELETE_RC',cp.returncode); print('SHELL_DELETE_OUT',cp.stdout.strip(),cp.stderr.strip())
cp=subprocess.run([VENV,'-c',"from filetransfermanager.mtp.shell_com import ShellComProvider; p=ShellComProvider('A34 milik Farhan'); print([e.name for e in p.list_dir('Download') if e.name.startswith('filetransfermanager_wpd_')])"],cwd=PROJECT,text=True,capture_output=True,timeout=90)
print('CLEAN_LEFTOVERS',cp.stdout.strip())

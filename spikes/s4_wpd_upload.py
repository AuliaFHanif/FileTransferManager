import ctypes
import json
import os
import subprocess
import sys
import time
import unicodedata
import uuid
from ctypes import POINTER, c_longlong, c_ulong, c_ulonglong, c_void_p

import comtypes
import comtypes.client
import pythoncom
from comtypes import COMMETHOD, GUID, HRESULT, IUnknown

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VENV_PY = os.path.join(PROJECT, '.venv', 'Scripts', 'python.exe')
DEVICE_NAME = 'A34 milik Farhan'

FMTID_OBJECT = '{EF6B490D-5CD8-437A-AFFC-DA8B60EE4A3C}'
FMTID_STORAGE = '{01A3057A-74D6-4E80-BEA7-DC4C212CE50A}'
FMTID_CLIENT = '{26D4979A-E643-4626-9E2B-736DC0C92FDC}'
WPD_DEVICE_OBJECT_ID = 'DEVICE'
WPD_CONTENT_TYPE_FOLDER = comtypes.GUID('{27E2E392-A111-48E0-AB0C-E17705A05F85}')
WPD_CONTENT_TYPE_GENERIC_FILE = comtypes.GUID('{0085E0A6-8D34-45D7-BC5C-447E4DE1E5B1}')
WPD_CONTENT_TYPE_STORAGE = comtypes.GUID('{ECAC4DA7-3B9A-6D40-A8C5-1F1F7C7A4D8D}')
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000

class IStream(IUnknown):
    _iid_ = GUID('{0000000C-0000-0000-C000-000000000046}')
    _methods_ = [
        COMMETHOD([], HRESULT, 'Read', (["in"], c_void_p, 'pv'), (["in"], c_ulong, 'cb'), (["out"], POINTER(c_ulong), 'pcbRead')),
        COMMETHOD([], HRESULT, 'Write', (["in"], c_void_p, 'pv'), (["in"], c_ulong, 'cb'), (["out"], POINTER(c_ulong), 'pcbWritten')),
        COMMETHOD([], HRESULT, 'Seek', (["in"], c_longlong, 'dlibMove'), (["in"], c_ulong, 'dwOrigin'), (["out"], POINTER(c_ulonglong), 'plibNewPosition')),
        COMMETHOD([], HRESULT, 'SetSize', (["in"], c_ulonglong, 'libNewSize')),
        COMMETHOD([], HRESULT, 'CopyTo', (["in"], c_void_p, 'pstm'), (["in"], c_ulonglong, 'cb'), (["out"], POINTER(c_ulonglong), 'pcbRead'), (["out"], POINTER(c_ulonglong), 'pcbWritten')),
        COMMETHOD([], HRESULT, 'Commit', (["in"], c_ulong, 'grfCommitFlags')),
        COMMETHOD([], HRESULT, 'Revert'),
        COMMETHOD([], HRESULT, 'LockRegion', (["in"], c_ulonglong, 'libOffset'), (["in"], c_ulonglong, 'cb'), (["in"], c_ulong, 'dwLockType')),
        COMMETHOD([], HRESULT, 'UnlockRegion', (["in"], c_ulonglong, 'libOffset'), (["in"], c_ulonglong, 'cb'), (["in"], c_ulong, 'dwLockType')),
        COMMETHOD([], HRESULT, 'Stat', (["out"], c_void_p, 'pstatstg'), (["in"], c_ulong, 'grfStatFlag')),
        COMMETHOD([], HRESULT, 'Clone', (["out"], POINTER(POINTER(IUnknown)), 'ppstm')),
    ]


def hresult_info(exc):
    hr = getattr(exc, 'hresult', None)
    if hr is None:
        hr = getattr(exc, 'error_code', None)
    text = str(exc)
    return {'hresult': hex(hr & 0xffffffff) if isinstance(hr, int) else None,
            'text': text}


def key(api, fmtid, pid):
    k = api._tagpropertykey()
    k.fmtid = comtypes.GUID(fmtid)
    k.pid = pid
    return k


def setupapi_device_paths():
    class GUID(ctypes.Structure):
        _fields_=[('Data1',ctypes.c_ulong),('Data2',ctypes.c_ushort),('Data3',ctypes.c_ushort),('Data4',ctypes.c_ubyte*8)]
    class IFACE(ctypes.Structure):
        _fields_= [('cbSize',ctypes.c_ulong),('InterfaceClassGuid',GUID),('Flags',ctypes.c_ulong),('Reserved',ctypes.c_size_t)]
    wpd=GUID(0x6AC27878,0xA6FA,0x4155,(ctypes.c_ubyte*8)(0xBA,0x85,0xF9,0x8F,0x49,0x1D,0x4F,0x33))
    setup=ctypes.WinDLL('setupapi',use_last_error=True)
    SetupDiGetClassDevsW=setup.SetupDiGetClassDevsW
    SetupDiGetClassDevsW.argtypes=[ctypes.POINTER(GUID),ctypes.c_wchar_p,ctypes.c_void_p,ctypes.c_ulong]
    SetupDiGetClassDevsW.restype=ctypes.c_void_p
    SetupDiEnumDeviceInterfaces=setup.SetupDiEnumDeviceInterfaces
    SetupDiEnumDeviceInterfaces.argtypes=[ctypes.c_void_p,ctypes.c_void_p,ctypes.POINTER(GUID),ctypes.c_ulong,ctypes.POINTER(IFACE)]
    SetupDiEnumDeviceInterfaces.restype=ctypes.c_int
    SetupDiGetDeviceInterfaceDetailW=setup.SetupDiGetDeviceInterfaceDetailW
    SetupDiGetDeviceInterfaceDetailW.argtypes=[ctypes.c_void_p,ctypes.POINTER(IFACE),ctypes.c_void_p,ctypes.c_ulong,ctypes.POINTER(ctypes.c_ulong),ctypes.c_void_p]
    SetupDiGetDeviceInterfaceDetailW.restype=ctypes.c_int
    h=SetupDiGetClassDevsW(ctypes.byref(wpd),None,None,0x12)
    if not h or h == ctypes.c_void_p(-1).value:
        return []
    out=[]
    try:
        i=0
        while True:
            iface=IFACE(); iface.cbSize=ctypes.sizeof(IFACE)
            if not SetupDiEnumDeviceInterfaces(h,None,ctypes.byref(wpd),i,ctypes.byref(iface)): break
            i+=1
            req=ctypes.c_ulong()
            SetupDiGetDeviceInterfaceDetailW(h,ctypes.byref(iface),None,0,ctypes.byref(req),None)
            if req.value<=ctypes.sizeof(ctypes.c_ulong): continue
            buf=ctypes.create_string_buffer(req.value)
            cb_size=8 if ctypes.sizeof(ctypes.c_void_p)==8 else 6
            ctypes.cast(buf,ctypes.POINTER(ctypes.c_ulong))[0]=cb_size
            if SetupDiGetDeviceInterfaceDetailW(h,ctypes.byref(iface),buf,req.value,None,None):
                addr=ctypes.addressof(buf)+ctypes.sizeof(ctypes.c_ulong)
                path=ctypes.wstring_at(addr)
                if path: out.append(path)
    finally:
        setup.SetupDiDestroyDeviceInfoList.argtypes=[ctypes.c_void_p]
        setup.SetupDiDestroyDeviceInfoList(h)
    return list(dict.fromkeys(out))


def create_key_collection(types, api, keys):
    kc=comtypes.client.CreateObject(types.PortableDeviceKeyCollection,interface=api.IPortableDeviceKeyCollection)
    for k in keys: kc.Add(k)
    return kc


def enum_ids(content, parent):
    """Enumerate object IDs one at a time to avoid comtypes bulk-array corruption."""
    en=content.EnumObjects(0,parent,None)
    result=[]
    while True:
        try:
            arr,n=en.Next(1)
        except Exception as e:
            raise RuntimeError('IEnumPortableDeviceObjectIDs.Next(1) failed: '+hresult_info(e)['text'])
        if n==0 or not arr:
            break
        if isinstance(arr,str):
            oid=arr
        else:
            try:
                oid=arr[0] if len(arr)>0 else None
            except Exception:
                oid=None
        if isinstance(oid,str) and oid:
            oid=unicodedata.normalize('NFC',oid)
            if oid not in result:
                result.append(oid)
        else:
            break
    return result


def vals_for(props, oid, keys):
    kc=create_key_collection(types,api,keys)
    return props.GetValues(oid,kc)


def safe_string(vals,k):
    try: return vals.GetStringValue(k)
    except Exception: return ''

def safe_guid(vals,k):
    try: return vals.GetGuidValue(k)
    except Exception: return None

def safe_u64(vals,k):
    try: return vals.GetUnsignedLargeIntegerValue(k)
    except Exception: return None


def shell_verify(name):
    code=("from filetransfermanager.mtp.shell_com import ShellComProvider; "
          "p=ShellComProvider('A34 milik Farhan'); "
          "items=p.list_dir('Download'); print([(e.name,e.size) for e in items if e.name=='"+name.replace("'","\\'")+"'])")
    cp=subprocess.run([VENV_PY,'-c',code],cwd=PROJECT,text=True,capture_output=True,timeout=90)
    rows=[]
    for line in cp.stdout.splitlines():
        if line.strip().startswith('[('):
            try: rows=eval(line.strip())
            except Exception: pass
    return {'rc':cp.rc if hasattr(cp,'rc') else cp.returncode,'stdout':cp.stdout.strip(),'stderr':cp.stderr.strip(),'match':rows}


def shell_delete(name):
    code=("from filetransfermanager.mtp.shell_com import ShellComProvider; "
          "p=ShellComProvider('A34 milik Farhan'); p.delete_on_phone('Download\\\\"+name+"')")
    cp=subprocess.run([VENV_PY,'-c',code],cwd=PROJECT,text=True,capture_output=True,timeout=90)
    return {'rc':cp.returncode,'stdout':cp.stdout.strip(),'stderr':cp.stderr.strip()}


def shell_cleanup_created():
    code=("from filetransfermanager.mtp.shell_com import ShellComProvider; "
          "p=ShellComProvider('A34 milik Farhan'); "
          "items=p.list_dir('Download'); "
          "names=[e.name for e in items if e.name.startswith('filetransfermanager_wpd_') and e.name.endswith('.txt')]; "
          "out=[]\n"
          "for n in names:\n"
          " out.append(n)\n"
          " p.delete_on_phone('Download\\\\'+n)\n"
          "print(out)")
    cp=subprocess.run([VENV_PY,'-c',code],cwd=PROJECT,text=True,capture_output=True,timeout=120)
    return {'rc':cp.returncode,'stdout':cp.stdout.strip(),'stderr':cp.stderr.strip()}


def main():
    result={'device_ids':[],'a34_device_id':None,'friendly_names':{},'download_object_id':None,
            'property_names':{},'hresults':[],'uploads':[],'storage':{},'cleanup':{},'result':'unknown'}
    # MTA COM. Importing pythoncom before this is harmless; it only exposes the constant/mode helper.
    try:
        pythoncom.CoInitializeEx(pythoncom.COINIT_MULTITHREADED)
    except Exception:
        try: comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        except Exception as e: result['hresults'].append({'step':'CoInitializeEx','hresult':hresult_info(e)})

    global api,types
    try:
        api=comtypes.client.GetModule('PortableDeviceApi.dll')
        types=comtypes.client.GetModule('PortableDeviceTypes.dll')
    except Exception as e:
        result['hresults'].append({'step':'GetModule','error':hresult_info(e)}); print(json.dumps(result,ensure_ascii=False)); return

    ids=setupapi_device_paths()
    result['device_ids']=ids
    a34=None
    for did in ids:
        try:
            dev=comtypes.client.CreateObject(api.PortableDevice,interface=api.IPortableDevice)
            vals=comtypes.client.CreateObject(types.PortableDeviceValues,interface=api.IPortableDeviceValues)
            vals.SetStringValue(key(api,FMTID_CLIENT,2),'FileTransferManager spike')
            vals.SetUnsignedIntegerValue(key(api,FMTID_CLIENT,3),0)
            vals.SetUnsignedIntegerValue(key(api,FMTID_CLIENT,4),1)
            vals.SetUnsignedIntegerValue(key(api,FMTID_CLIENT,5),0)
            vals.SetUnsignedIntegerValue(key(api,FMTID_CLIENT,8),GENERIC_READ|GENERIC_WRITE)
            dev.Open(did,vals)
            print('PROGRESS device_open_ok '+did,flush=True)
            try:
                content=dev.Content(); props=content.Properties()
                friendly=''
                keys=create_key_collection(types,api,[key(api,FMTID_CLIENT,12),key(api,FMTID_OBJECT,4),key(api,FMTID_OBJECT,12)])
                try:
                    pv=props.GetValues(WPD_DEVICE_OBJECT_ID,keys)
                    friendly=safe_string(pv,key(api,FMTID_CLIENT,12)) or safe_string(pv,key(api,FMTID_OBJECT,12)) or safe_string(pv,key(api,FMTID_OBJECT,4))
                except Exception: pass
                if not friendly:
                    try:
                        mgr=comtypes.client.CreateObject(api.PortableDeviceManager,interface=api.IPortableDeviceManager)
                        friendly=mgr.GetDeviceFriendlyName(did,1024,0)[0]
                    except Exception: pass
            except Exception: friendly=''
            result['friendly_names'][did]=friendly
            if DEVICE_NAME.casefold() in unicodedata.normalize('NFC',friendly).casefold():
                a34=(did,dev,content,props)
                break
            dev.Close()
        except Exception as e:
            result['hresults'].append({'step':'open/enumerate '+did,'error':hresult_info(e)})
    if not a34:
        result['result']='device_not_found'; print(json.dumps(result,ensure_ascii=False,indent=2)); return

    did,dev,content,props=a34
    result['a34_device_id']=did

    key_name=key(api,FMTID_OBJECT,4); key_orig=key(api,FMTID_OBJECT,12); key_type=key(api,FMTID_OBJECT,7); key_size=key(api,FMTID_OBJECT,11)
    key_parent=key(api,FMTID_OBJECT,3); key_capacity=key(api,FMTID_STORAGE,4); key_free=key(api,FMTID_STORAGE,5)
    storage_ids=[]
    print('PROGRESS enumerating root objects',flush=True)
    try:
        root_ids=enum_ids(content,WPD_DEVICE_OBJECT_ID)
        print('PROGRESS root_object_count '+str(len(root_ids)),flush=True)
        for oid in root_ids:
            try:
                pv=props.GetValues(oid,create_key_collection(types,api,[key_name,key_orig,key_type,key_capacity,key_free]))
                name=unicodedata.normalize('NFC',safe_string(pv,key_orig) or safe_string(pv,key_name))
                ctype=safe_guid(pv,key_type)
                cap=safe_u64(pv,key_capacity); free=safe_u64(pv,key_free)
                is_storage=(ctype==WPD_CONTENT_TYPE_STORAGE or name.casefold() in ('internal storage','phone','phone storage','sd card'))
                print('PROGRESS root_object '+oid+' name='+name+' storage='+str(is_storage),flush=True)
                if is_storage:
                    storage_ids.append(oid)
                if cap is not None or free is not None:
                    result['storage'][oid]={'name':name,'capacity':cap,'free':free}
            except Exception as e:
                result['hresults'].append({'step':'read_storage_property '+oid,'error':hresult_info(e)})
    except Exception as e:
        result['hresults'].append({'step':'enumerate_root','error':hresult_info(e)})
    print('PROGRESS storage_ids '+repr(storage_ids),flush=True)

    download_id=None
    def find_download(parent,depth=0,seen=None):
        # Breadth-first: check direct storage children first, then folders.
        if seen is None:
            seen=set()
        queue=[(parent,0)]
        while queue:
            current,level=queue.pop(0)
            if level>8 or current in seen:
                continue
            seen.add(current)
            try:
                children=enum_ids(content,current)
            except Exception as e:
                result['hresults'].append({'step':'enum_children '+current,'error':hresult_info(e)})
                continue
            for oid in children:
                try:
                    pv=props.GetValues(oid,create_key_collection(types,api,[key_name,key_orig,key_type]))
                    name=unicodedata.normalize('NFC',safe_string(pv,key_orig) or safe_string(pv,key_name))
                    ctype=safe_guid(pv,key_type)
                    print('PROGRESS child '+oid+' name='+name+' depth='+str(level),flush=True)
                    if name.casefold()=='download':
                        return oid
                    if ctype==WPD_CONTENT_TYPE_FOLDER:
                        queue.append((oid,level+1))
                except Exception as e:
                    result['hresults'].append({'step':'read_child_property '+oid,'error':hresult_info(e)})
        return None

    for storage_oid in storage_ids:
        download_id=find_download(storage_oid)
        if download_id:
            break
    print('PROGRESS download_id '+str(download_id),flush=True)
    result['download_object_id']=download_id
    if not download_id:
        result['result']='download_not_found'; print(json.dumps(result,ensure_ascii=False,indent=2)); dev.Close(); return

    def upload_once():
        print('PROGRESS upload_start',flush=True)
        local_name='filetransfermanager_wpd_'+uuid.uuid4().hex[:6]+'.txt'
        payload=('FileTransferManager WPD spike '+uuid.uuid4().hex+'\n').encode('utf-8')
        up={'name':local_name,'bytes':len(payload),'hresults':[],'started':time.time(),'elapsed_s':None,'bytes_written':0,'committed':False,'commit_hresult':None,'created_object_id':None,'optimal_transfer_size':None}
        vals=comtypes.client.CreateObject(types.PortableDeviceValues,interface=api.IPortableDeviceValues)
        vals.SetStringValue(key_parent,download_id)
        vals.SetStringValue(key_orig,local_name)
        vals.SetGuidValue(key_type,WPD_CONTENT_TYPE_GENERIC_FILE)
        vals.SetUnsignedLargeIntegerValue(key_size,len(payload))
        result['property_names']={'WPD_OBJECT_PARENT_ID':str(key_parent),'WPD_OBJECT_ORIGINAL_NAME':str(key_orig),'WPD_OBJECT_CONTENT_TYPE':str(key_type),'WPD_OBJECT_SIZE':str(key_size),'name_used':'WPD_OBJECT_ORIGINAL_NAME(pid12)','generic_file_guid':str(WPD_CONTENT_TYPE_GENERIC_FILE)}
        started=time.monotonic(); p_stream=None
        try:
            returned=content.CreateObjectWithPropertiesAndData(vals,0)
            up['elapsed_create_s']=round(time.monotonic()-started,3)
            p_unknown,optimal,*rest=returned
            up['optimal_transfer_size']=int(optimal) if optimal else None
            print('PROGRESS Create returned; optimal_transfer_size='+str(up['optimal_transfer_size']),flush=True)
            p_stream=p_unknown.QueryInterface(IStream)
            chunk=up['optimal_transfer_size'] or 1024*1024
            for off in range(0,len(payload),chunk):
                part=payload[off:off+chunk]
                buf=ctypes.create_string_buffer(part)
                written=p_stream.Write(ctypes.cast(buf,c_void_p),len(part))
                if isinstance(written,tuple): written=written[-1] if written else 0
                up['bytes_written']+=int(written)
            print('PROGRESS Write bytes='+str(up['bytes_written']),flush=True)
            try:
                p_stream.Commit(0)
                up['committed']=True
                up['commit_hresult']='0x00000000'
                print('PROGRESS Commit HRESULT=0x00000000',flush=True)
            except Exception as e:
                hi=hresult_info(e)
                up['commit_hresult']=hi['hresult']
                up['hresults'].append({'step':'Commit','error':hi})
                print('PROGRESS Commit HRESULT='+str(hi['hresult'])+' text='+hi['text'],flush=True)
            up['elapsed_s']=round(time.monotonic()-started,3)
        except Exception as e:
            up['hresults'].append({'step':'Create/Write','error':hresult_info(e)})
            up['elapsed_s']=round(time.monotonic()-started,3)
            print('PROGRESS Create/Write failed '+hresult_info(e)['text'],flush=True)
        p_stream=None
        print('PROGRESS stream released',flush=True)
        try:
            dev.Close()
            print('PROGRESS device closed',flush=True)
        except Exception as e:
            result['hresults'].append({'step':'device.Close','error':hresult_info(e)})
            print('PROGRESS device close failed '+hresult_info(e)['text'],flush=True)

        appeared=False
        verify={'match':[]}
        deadline=time.monotonic()+30.0
        while time.monotonic()<deadline:
            verify=shell_verify(local_name)
            appeared=bool(verify.get('match'))
            if appeared:
                break
            time.sleep(1.0)
        up['shell_verify']=verify
        up['appeared']=appeared
        up['phone_size']=verify['match'][0][1] if appeared else None
        print('PROGRESS post-close verify appeared='+str(appeared)+' size='+str(up['phone_size']),flush=True)
        if appeared:
            delres=shell_delete(local_name)
            up['shell_delete']=delres
            print('PROGRESS shell delete rc='+str(delres['rc']),flush=True)
            deadline=time.monotonic()+30.0
            gone=False
            while time.monotonic()<deadline:
                gone_verify=shell_verify(local_name)
                gone=not bool(gone_verify.get('match'))
                if gone:
                    break
                time.sleep(1.0)
            up['gone_after_shell_delete']=gone
            print('PROGRESS post-delete gone='+str(gone),flush=True)
        return up

    up=upload_once(); result['uploads'].append(up)
    if up['appeared'] and up.get('gone_after_shell_delete'):
        result['cleanup']={'name':up['name'],'shell_delete':True,'gone':True}
        result['result']='success'
    elif up['appeared']:
        result['cleanup']={'name':up['name'],'shell_delete':up.get('gone_after_shell_delete'),'wpd_delete':up.get('gone_after_wpd_delete')}
        result['result']='leftover_or_partial_cleanup'
    else:
        result['cleanup']={'name':up['name'],'appeared':False}
        result['result']='upload_failed_or_not_visible'

    print('PROGRESS cleanup_sweep_start',flush=True)
    result['cleanup']['sweep']=shell_cleanup_created()
    deadline=time.monotonic()+30.0
    all_left=[]
    while time.monotonic()<deadline:
        try:
            code=("from filetransfermanager.mtp.shell_com import ShellComProvider; p=ShellComProvider('A34 milik Farhan'); print([e.name for e in p.list_dir('Download') if e.name.startswith('filetransfermanager_wpd_')])")
            cp=subprocess.run([VENV_PY,'-c',code],cwd=PROJECT,text=True,capture_output=True,timeout=90)
            text=cp.stdout.strip()
            all_left=text
            if text=='[]':
                break
        except Exception as e:
            all_left=repr(e)
        time.sleep(1.0)
    result['cleanup']['leftovers_after_sweep']=all_left
    print('PROGRESS cleanup_sweep_done '+str(all_left),flush=True)
    print(json.dumps(result,ensure_ascii=False,indent=2))

if __name__=='__main__':
    main()

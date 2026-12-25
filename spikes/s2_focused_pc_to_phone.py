import json, time, subprocess, os, sys
from pathlib import Path
import pythoncom, win32com.client

PROJECT=Path(__file__).resolve().parents[1]
TMP=PROJECT/'spikes'/'tmp'
TEST=TMP/'filetransfermanager_spike.txt'
PNG=TMP/'名刺(他人)-Aulia Farhan Hanif.png'
OUT=PROJECT/'spikes'/'s2_result.json'
TEST.write_bytes(b'FileTransferManager MTP spike\n')

pythoncom.CoInitialize()
sh=win32com.client.gencache.EnsureDispatch('Shell.Application')
ns=sh.NameSpace(17)
byname=lambda items,name: next((items.Item(i) for i in range(items.Count) if getattr(items.Item(i),'Name','')==name),None)
try:
    dev=byname(ns.Items(),'A34 milik Farhan')
except Exception:
    dev=None
if not dev:
    print(json.dumps({'error':'phone absent'})); sys.exit(2)
root=sh.NameSpace(dev)
st=byname(root.Items(),'Internal storage')
sf=sh.NameSpace(st)

def dy(item):
    return win32com.client.Dispatch(item._oleobj_)

# Create fresh test folder.
folder2=byname(sf.Items(),'FileTransferManagerTest2')
folder_create={'method':"storageFolder.NewFolder('FileTransferManagerTest2')",'success':False}
if not folder2:
    start=time.perf_counter()
    try:
        sf.NewFolder('FileTransferManagerTest2')
        time.sleep(3)
        folder2=byname(sf.Items(),'FileTransferManagerTest2')
        folder_create.update(success=bool(folder2),seconds=round(time.perf_counter()-start,3))
    except Exception as ex:
        folder_create.update(success=False,error=repr(ex))
else:
    folder_create.update(success=True,already_present=True)

download=byname(sf.Items(),'Download')
download_folder=dy(sh.NameSpace(download))
test2_folder=dy(sh.NameSpace(folder2)) if folder2 else None

pcdir=sh.NameSpace(str(TMP))
pcfile=dy(pcdir.ParseName('filetransfermanager_spike.txt'))


def listing(folder):
    names=[]
    for i in range(folder.Items().Count):
        try:
            item=folder.Items().Item(i)
            x=dy(item)
            try: size=int(x.ExtendedProperty('System.Size') or 0)
            except Exception: size=None
            names.append({'name':getattr(x,'Name',''),'size':size})
        except Exception as ex:
            names.append({'error':repr(ex)})
    return names

def poll(folder, names_expected, deadline=90):
    start=time.perf_counter(); before=listing(folder)
    appeared=[]
    while time.perf_counter()-start < deadline:
        now=listing(folder)
        for entry in now:
            if entry.get('name') in names_expected:
                appeared.append(entry)
        if appeared:
            break
        time.sleep(.5)
    return {'wait_seconds':round(time.perf_counter()-start,3),'before':before,'after':listing(folder),'appeared':appeared}

attempts=[]
# A and B: Download, string and local FolderItem.
for label,arg,target in (
    ('A_download_path',str(TEST),download_folder),
    ('B_download_folderitem',pcfile,download_folder),
    ('C_test2_folderitem',pcfile,test2_folder),
    ('D_download_png',dy(pcdir.ParseName(PNG.name)),download_folder),
):
    before=listing(target)
    start=time.perf_counter()
    try:
        target.CopyHere(arg,0x14)
        call='target.CopyHere('+('pathString' if isinstance(arg,str) else 'localFolderItem')+', 0x14)'
        error=None
    except Exception as ex:
        call='target.CopyHere(..., 0x14)'
        error=repr(ex)
    pol=poll(target,{TEST.name,PNG.name},90)
    attempts.append({'id':label,'target':'FileTransferManagerTest2' if target is test2_folder else 'Download','exact_call':call,
                     'argument':str(arg),'wait_seconds':pol['wait_seconds'],'success':bool(pol['appeared']),
                     'appeared':pol['appeared'],'before':before,'after':pol['after'],'error':error})

# Flag variants in separate subprocesses, 60-second hard timeout.
flag_attempts=[]
flag_script=r'''import json,time,sys,pythoncom,win32com.client
pythoncom.CoInitialize()
sh=win32com.client.gencache.EnsureDispatch("Shell.Application")
ns=sh.NameSpace(17)
dev=next((ns.Items().Item(i) for i in range(ns.Items().Count) if ns.Items().Item(i).Name=="A34 milik Farhan"),None)
out={"return":None,"appeared":[],"prompt_or_modal_risk":"unknown"}
if dev:
 root=sh.NameSpace(dev); st=next((root.Items().Item(i) for i in range(root.Items().Count) if root.Items().Item(i).Name=="Internal storage"),None); sf=sh.NameSpace(st)
 dl=next((sf.Items().Item(i) for i in range(sf.Items().Count) if sf.Items().Item(i).Name=="Download"),None); pf=sh.NameSpace(dl)
 local=sh.NameSpace(r"C:\Users\fhani\Documents\Code\FileTransferManager\spikes\tmp")
 fi=win32com.client.Dispatch(local.ParseName("filetransfermanager_spike.txt")._oleobj_) if local.ParseName("filetransfermanager_spike.txt") else None
 before={pf.Items().Item(i).Name for i in range(pf.Items().Count)}
 flag=int(sys.argv[1])
 try: pf.CopyHere(r"C:\Users\fhani\Documents\Code\FileTransferManager\spikes\tmp\filetransfermanager_spike.txt",flag); out["return"]="returned"
 except Exception as ex: out["return"]="error:"+repr(ex)
 deadline=time.time()+60
 while time.time()<deadline:
  now={pf.Items().Item(i).Name for i in range(pf.Items().Count)}
  new=now-before
  if "filetransfermanager_spike.txt" in now:
   out["appeared"]=sorted(now); break
  time.sleep(.5)
 out["before_count"]=len(before); out["after_count"]=len(now)
print(json.dumps(out))
'''
for flag in (0x0,0x10,0x200,0x400):
    try:
        proc=subprocess.run([sys.executable,'-c',flag_script,str(flag)],capture_output=True,text=True,timeout=60)
        data=json.loads(proc.stdout.strip()) if proc.stdout.strip() else {'return':'no output','stderr':proc.stderr}
    except subprocess.TimeoutExpired:
        data={'timeout':True,'prompt_or_modal_risk':'hard 60 s timeout reached'}
    flag_attempts.append({'flag':hex(flag),'exact_call':"downloadFolder.CopyHere(pathString, "+hex(flag)+')','timeout_seconds':60,**data})

# Verb inventory and clipboard paste route.
folder_verbs=[]
file_verbs=[]
try:
    for i in range(download_folder.Verbs().Count): folder_verbs.append(str(download_folder.Verbs().Item(i).Name))
except Exception as ex:
    folder_verbs=['error:'+repr(ex)]
# Find existing file item.
sample=download_folder.Items().Item(0) if download_folder.Items().Count else None
if sample:
    sample=dy(sample)
    try:
        for i in range(sample.Verbs().Count): file_verbs.append(str(sample.Verbs().Item(i).Name))
    except Exception as ex:
        file_verbs=['error:'+repr(ex)]

clipboard={'attempted':False}
try:
    ps=subprocess.run(['powershell.exe','-NoProfile','-Command',f"Set-Clipboard -LiteralPath '{TEST}'"],capture_output=True,text=True,timeout=20)
    clipboard['set_clipboard_returncode']=ps.returncode
    clipboard['attempted']=ps.returncode==0
    if clipboard['attempted']:
        paste_script=r'''import json,time,pythoncom,win32com.client
pythoncom.CoInitialize()
sh=win32com.client.gencache.EnsureDispatch("Shell.Application")
ns=sh.NameSpace(17); dev=next((ns.Items().Item(i) for i in range(ns.Items().Count) if ns.Items().Item(i).Name=="A34 milik Farhan"),None)
out={"invoked":[],"appeared":False}
if dev:
 root=sh.NameSpace(dev); st=next((root.Items().Item(i) for i in range(root.Items().Count) if root.Items().Item(i).Name=="Internal storage"),None); sf=sh.NameSpace(st)
 dl=next((sf.Items().Item(i) for i in range(sf.Items().Count) if sf.Items().Item(i).Name=="Download"),None); pf=sh.NameSpace(dl); dyn=win32com.client.Dispatch(pf._oleobj_)
 verbs=[str(dyn.Verbs().Item(i).Name) for i in range(dyn.Verbs().Count)]
 for v in verbs:
  if 'paste' in v.lower():
   try: dyn.InvokeVerb(v); out['invoked'].append({'verb':v,'ok':True})
   except Exception as ex: out['invoked'].append({'verb':v,'ok':False,'error':repr(ex)})
 out['verbs']=verbs
 deadline=time.time()+60
 while time.time()<deadline:
  if any(pf.Items().Item(i).Name=='filetransfermanager_spike.txt' for i in range(pf.Items().Count)): out['appeared']=True; break
  time.sleep(.5)
print(json.dumps(out))
'''
        try:
            pr=subprocess.run([sys.executable,'-c',paste_script],capture_output=True,text=True,timeout=60)
            clipboard.update(json.loads(pr.stdout.strip()) if pr.stdout.strip() else {'error':'no stdout','stderr':pr.stderr})
        except subprocess.TimeoutExpired:
            clipboard['timeout']=True
except Exception as ex:
    clipboard['error']=repr(ex)

# Rename anything newly created in the Download/test2 folder.
rename=[]
for target_label,target in [('Download',download_folder),('FileTransferManagerTest2',test2_folder)]:
    if not target:
        continue
    for desired in ('filetransfermanager_spike.txt','名刺(他人)-Aulia Farhan Hanif.png'):
        item=next((dy(target.Items().Item(i)) for i in range(target.Items().Count) if getattr(target.Items().Item(i),'Name','')==desired),None)
        if item:
            new='filetransfermanager_spike_renamed.txt' if desired=='filetransfermanager_spike.txt' else 'filetransfermanager_png_renamed.png'
            try:
                item.Name=new
                time.sleep(1)
                works=any(target.Items().Item(i).Name==new for i in range(target.Items().Count))
                rename.append({'target':target_label,'from':desired,'to':new,'api':"item.Name = '...'+",'success':works})
            except Exception as ex:
                rename.append({'target':target_label,'from':desired,'api':'item.Name = ...','success':False,'error':repr(ex)})

# Cleanup all created names with dynamic InvokeVerb(Delete).
cleanup=[]
for target_label,target,names in (
    ('Download',download_folder,['filetransfermanager_spike.txt','filetransfermanager_spike_renamed.txt','名刺(他人)-Aulia Farhan Hanif.png','filetransfermanager_png_renamed.png']),
    ('FileTransferManagerTest2',test2_folder,['filetransfermanager_spike.txt','filetransfermanager_spike_renamed.txt','名刺(他人)-Aulia Farhan Hanif.png','filetransfermanager_png_renamed.png']),
):
    if not target:
        continue
    for name in names:
        for i in range(target.Items().Count):
            try:
                raw=target.Items().Item(i)
                if raw.Name==name:
                    item=dy(raw)
                    try:
                        item.InvokeVerb('Delete')
                        cleanup.append({'name':name,'target':target_label,'method':"dynamicItem.InvokeVerb('Delete')",'invoked':True})
                    except Exception as ex:
                        cleanup.append({'name':name,'target':target_label,'method':"dynamicItem.InvokeVerb('Delete')",'invoked':False,'error':repr(ex)})
                    time.sleep(1)
            except Exception:
                pass
# Delete test2 folder.
if folder2:
    try:
        dy(folder2).InvokeVerb('Delete'); cleanup.append({'name':'FileTransferManagerTest2','target':'Internal storage','method':"dynamicItem.InvokeVerb('Delete')",'invoked':True})
    except Exception as ex:
        cleanup.append({'name':'FileTransferManagerTest2','target':'Internal storage','invoked':False,'error':repr(ex)})
time.sleep(5)
# Fresh namespace re-list.
ns=sh.NameSpace(17); dev=next((ns.Items().Item(i) for i in range(ns.Items().Count) if ns.Items().Item(i).Name=='A34 milik Farhan'),None)
left=[]
if dev:
    root=sh.NameSpace(dev); st=byname(root.Items(),'Internal storage'); sf=sh.NameSpace(st)
    if byname(sf.Items(),'FileTransferManagerTest2'): left.append('Internal storage/FileTransferManagerTest2')
    dl=byname(sf.Items(),'Download'); dl_folder=sh.NameSpace(dl)
    for name in ('filetransfermanager_spike.txt','filetransfermanager_spike_renamed.txt','名刺(他人)-Aulia Farhan Hanif.png','filetransfermanager_png_renamed.png'):
        if byname(dl_folder.Items(),name): left.append('Download/'+name)

# Merge focused round into prior result.
try:
    prior=json.loads(OUT.read_text(encoding='utf-8'))
except Exception:
    prior={}
prior['pc_to_phone_focused_round']={
    'folder_create':folder_create,
    'attempts':attempts,
    'flag_attempts':flag_attempts,
    'folder_verbs':folder_verbs,
    'file_verbs':file_verbs,
    'clipboard_paste':clipboard,
    'rename':rename,
    'cleanup':cleanup,
    'phone_artifacts_left':left,
}
prior['phone_artifacts_left']=left
OUT.write_text(json.dumps(prior,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps(prior['pc_to_phone_focused_round'],ensure_ascii=False,indent=2))

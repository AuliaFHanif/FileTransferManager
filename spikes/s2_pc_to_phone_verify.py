import json,time,pythoncom,win32com.client
from pathlib import Path
pythoncom.CoInitialize()
PROJECT=Path(__file__).resolve().parents[1]
TMP=PROJECT/'spikes'/'tmp'
sh=win32com.client.gencache.EnsureDispatch('Shell.Application')
def dy(x): return win32com.client.Dispatch(x._oleobj_)
def find(folder,name):
    for i in range(folder.Items().Count):
        x=folder.Items().Item(i)
        if getattr(x,'Name','')==name: return dy(x)
    return None
ns=sh.NameSpace(17); dev=find(ns,'A34 milik Farhan')
root=sh.NameSpace(dev); st=find(root,'Internal storage'); sf=sh.NameSpace(st)
dl=find(sf,'Download'); pf=sh.NameSpace(dl)
folder=find(sf,'FileTransferManagerTest2')
if not folder:
    sf.NewFolder('FileTransferManagerTest2'); time.sleep(3); folder=find(sf,'FileTransferManagerTest2')
pf2=sh.NameSpace(folder)

# Unique files so they cannot be confused with pre-existing data.
files=[]
for name,data in [('filetransfermanager_copy_path.txt',b'PC path CopyHere verification\n'),('filetransfermanager_copy_item.txt',b'PC item CopyHere verification\n')]:
    p=TMP/name; p.write_bytes(data); files.append((name,p,data))
pcdir=sh.NameSpace(str(TMP))
results=[]
for name,p,data in files:
    before={x.Name for x in []}
    before_names={pf.Items().Item(i).Name for i in range(pf.Items().Count)}
    arg=str(p)
    method='path_string'
    if name.endswith('_item.txt'):
        arg=dy(pcdir.ParseName(name)); method='FolderItem'
    start=time.perf_counter()
    try:
        pf.CopyHere(arg,0x14); call_return='returned'
    except Exception as ex:
        call_return='error:'+repr(ex)
    deadline=start+90
    found=None
    while time.perf_counter()<deadline:
        found=find(pf,name)
        if found:
            try:
                size=int(found.ExtendedProperty('System.Size') or 0)
            except Exception:
                size=None
            if size==len(data): break
        time.sleep(.5)
    elapsed=time.perf_counter()-start
    results.append({'name':name,'method':method,'call':"downloadFolder.CopyHere(pathString,0x14)" if method=='path_string' else "downloadFolder.CopyHere(localFolderItem,0x14)",'call_return':call_return,'wait_seconds':round(elapsed,3),'appeared':bool(found),'phone_size':size if found else None,'local_size':len(data),'right_size':bool(found and size==len(data)),'before_present':name in before_names})

# Rename and delete unique file if it exists.
rename=[]
cleanup=[]
for r in results:
    if r['appeared']:
        item=find(pf,r['name'])
        new=r['name'].replace('.txt','_renamed.txt')
        try:
            item.Name=new; time.sleep(1)
            works=bool(find(pf,new))
        except Exception as ex:
            works=False
        rename.append({'from':r['name'],'to':new,'success':works})
        for target_name,target_folder in ((new,pf),(r['name'],pf)):
            item=find(target_folder,target_name)
            if item:
                try:
                    item.InvokeVerb('Delete'); cleanup.append({'name':target_name,'invoked':True})
                except Exception as ex:
                    cleanup.append({'name':target_name,'invoked':False,'error':repr(ex)})

# Delete test folder.
if folder:
    try:
        dy(folder).InvokeVerb('Delete'); cleanup.append({'name':'FileTransferManagerTest2','invoked':True})
    except Exception as ex:
        cleanup.append({'name':'FileTransferManagerTest2','invoked':False,'error':repr(ex)})
time.sleep(5)
# Fresh re-list.
ns=sh.NameSpace(17); dev=find(ns,'A34 milik Farhan'); root=sh.NameSpace(dev); st=find(root,'Internal storage'); sf=sh.NameSpace(st)
left=[]
if find(sf,'FileTransferManagerTest2'): left.append('Internal storage/FileTransferManagerTest2')
dl=find(sf,'Download'); pf=sh.NameSpace(dl)
for name in ('filetransfermanager_copy_path.txt','filetransfermanager_copy_path_renamed.txt','filetransfermanager_copy_item.txt','filetransfermanager_copy_item_renamed.txt'):
    if find(pf,name): left.append('Download/'+name)
print(json.dumps({'copy_results':results,'rename':rename,'cleanup':cleanup,'left':left},ensure_ascii=False,indent=2))

import pythoncom,win32com.client,time,json
pythoncom.CoInitialize()
sh=win32com.client.gencache.EnsureDispatch('Shell.Application')
def dy(x): return win32com.client.Dispatch(x._oleobj_)
def find(folder,name):
 for i in range(folder.Items().Count):
  x=folder.Items().Item(i)
  if getattr(x,'Name','')==name:return dy(x)
 return None
ns=sh.NameSpace(17); dev=find(ns,'A34 milik Farhan'); out={'events':[]}
if dev:
 root=sh.NameSpace(dev); st=find(root,'Internal storage'); sf=sh.NameSpace(st); dl=find(sf,'Download'); pf=sh.NameSpace(dl)
 for name in ('filetransfermanager_copy_item.txt','filetransfermanager_copy_path.txt','filetransfermanager_copy_path_renamed.txt','filetransfermanager_copy_item_renamed.txt','filetransfermanager_spike.txt','filetransfermanager_spike_renamed.txt','filetransfermanager_png_renamed.png'):
  item=find(pf,name)
  if item:
   try:item.InvokeVerb('Delete');out['events'].append({'name':name,'invoked':True})
   except Exception as ex:out['events'].append({'name':name,'invoked':False,'error':repr(ex)})
 folder=find(sf,'FileTransferManagerTest2')
 if folder:
  try:folder.InvokeVerb('Delete');out['events'].append({'name':'FileTransferManagerTest2','invoked':True})
  except Exception as ex:out['events'].append({'name':'FileTransferManagerTest2','invoked':False,'error':repr(ex)})
 time.sleep(8)
 ns=sh.NameSpace(17);dev=find(ns,'A34 milik Farhan');left=[]
 if dev:
  root=sh.NameSpace(dev);st=find(root,'Internal storage');sf=sh.NameSpace(st);dl=find(sf,'Download');pf=sh.NameSpace(dl)
  if find(sf,'FileTransferManagerTest2'):left.append('Internal storage/FileTransferManagerTest2')
  for name in ('filetransfermanager_copy_item.txt','filetransfermanager_copy_path.txt','filetransfermanager_copy_path_renamed.txt','filetransfermanager_copy_item_renamed.txt','filetransfermanager_spike.txt','filetransfermanager_spike_renamed.txt','filetransfermanager_png_renamed.png'):
   if find(pf,name):left.append('Download/'+name)
 out['left']=left
print(json.dumps(out))

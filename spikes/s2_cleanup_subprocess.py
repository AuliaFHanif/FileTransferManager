import pythoncom,win32com.client,time,json,ctypes
pythoncom.CoInitialize()
sh=win32com.client.gencache.EnsureDispatch('Shell.Application')
def dy(x):return win32com.client.Dispatch(x._oleobj_)
def find(folder,name):
 for i in range(folder.Items().Count):
  x=folder.Items().Item(i)
  if getattr(x,'Name','')==name:return dy(x)
ns=sh.NameSpace(17);dev=find(ns,'A34 milik Farhan');out=[]
if dev:
 root=sh.NameSpace(dev);st=find(root,'Internal storage');sf=sh.NameSpace(st);dl=find(sf,'Download');pf=sh.NameSpace(dl)
 for name in ('filetransfermanager_copy_item.txt','filetransfermanager_copy_path.txt','filetransfermanager_copy_path_renamed.txt','filetransfermanager_copy_item_renamed.txt','filetransfermanager_spike.txt','filetransfermanager_spike_renamed.txt','filetransfermanager_png_renamed.png'):
  item=find(pf,name)
  if item:
   try:item.InvokeVerb('&Delete');out.append([name,'returned'])
   except Exception as ex:out.append([name,repr(ex)])
 folder=find(sf,'FileTransferManagerTest2')
 if folder:
  try:folder.InvokeVerb('&Delete');out.append(['FileTransferManagerTest2','returned'])
  except Exception as ex:out.append(['FileTransferManagerTest2',repr(ex)])
 time.sleep(1)
 ctypes.windll.user32.keybd_event(0x0D,0,0,0);time.sleep(.1);ctypes.windll.user32.keybd_event(0x0D,0,2,0)
 time.sleep(15)
print(json.dumps(out))

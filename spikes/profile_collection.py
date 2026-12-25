import time, pythoncom, win32com.client
DEVICE='A34 milik Farhan'
pythoncom.CoInitialize(); sh=win32com.client.gencache.EnsureDispatch('Shell.Application')
root=sh.NameSpace(17).Items(); dev=next(root.Item(i) for i in range(root.Count) if str(getattr(root.Item(i),'Name',''))==DEVICE)
cur=sh.NameSpace(dev)
for i in range(cur.Items().Count):
 x=cur.Items().Item(i)
 if str(getattr(x,'Name',''))=='Internal storage': cur=sh.NameSpace(x); break
folder=cur
for part in ('DCIM','Camera'):
 found=next(cur.Items().Item(i) for i in range(cur.Items().Count) if str(getattr(cur.Items().Item(i),'Name',''))==part)
 cur=sh.NameSpace(found); folder=cur
items=folder.Items()
for n in range(3):
 t=time.perf_counter(); c=items.Count; dt=time.perf_counter()-t
 print('count repeat',n,c,dt)
 t=time.perf_counter(); first=None; cnt=0
 try:
  for x in items:
   cnt+=1
   if cnt<=3: first=(getattr(x,'Name',''),cnt)
 except Exception as e:
  print('iteration_error',repr(e))
 print('python iteration',cnt,time.perf_counter()-t,'first',first)
pythoncom.CoUninitialize()

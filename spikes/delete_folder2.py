import pythoncom,win32com.client,json
pythoncom.CoInitialize();s=win32com.client.gencache.EnsureDispatch('Shell.Application')
def dy(x):return win32com.client.Dispatch(x._oleobj_)
n=s.NameSpace(17);d=next(n.Items().Item(i) for i in range(n.Items().Count) if n.Items().Item(i).Name=='A34 milik Farhan');r=s.NameSpace(d);st=next(r.Items().Item(i) for i in range(r.Items().Count) if r.Items().Item(i).Name=='Internal storage');sf=s.NameSpace(st)
for i in range(sf.Items().Count):
 x=sf.Items().Item(i)
 if x.Name=='FileTransferManagerTest2':dy(x).InvokeVerb('&Delete')
print(json.dumps({'called':True}))

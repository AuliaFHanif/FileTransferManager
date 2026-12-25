import time, unicodedata
import pythoncom, win32com.client

DEVICE='A34 milik Farhan'
pythoncom.CoInitialize()
sh=win32com.client.gencache.EnsureDispatch('Shell.Application')

def resolve(rel):
    root=sh.NameSpace(17)
    dev=next(root.Items().Item(i) for i in range(root.Items().Count) if str(getattr(root.Items().Item(i),'Name',''))==DEVICE)
    cur=sh.NameSpace(dev)
    for i in range(cur.Items().Count):
        x=cur.Items().Item(i)
        if str(getattr(x,'Name',''))=='Internal storage':
            cur=sh.NameSpace(x); break
    if rel:
        for part in rel.replace('/','\\').strip('\\').split('\\'):
            curitems=cur.Items(); found=None
            for i in range(curitems.Count):
                x=curitems.Item(i)
                if str(getattr(x,'Name',''))==part:
                    found=x; break
            if found is None: raise RuntimeError('folder missing '+rel)
            cur=sh.NameSpace(found)
    return cur

for rel in ('Download','DCIM\\Camera'):
    t=time.perf_counter(); folder=resolve(rel); resolve_s=time.perf_counter()-t
    items=folder.Items(); t=time.perf_counter(); count=items.Count; items_s=time.perf_counter()-t
    sample=[items.Item(i) for i in range(min(100,count))]
    print('FOLDER',rel,'resolve',resolve_s,'items_count',count,'count_s',items_s)

    t=time.perf_counter();
    for it in sample:
        d=win32com.client.Dispatch(it._oleobj_)
        n=d.Name
    dispatch_s=time.perf_counter()-t
    print('  dynamic_dispatch_100',dispatch_s,'per',dispatch_s/max(1,len(sample)))

    t=time.perf_counter();
    for it in sample:
        d=win32com.client.Dispatch(it._oleobj_)
        s=d.ExtendedProperty('System.Size')
        m=d.ExtendedProperty('System.DateModified')
    props_s=time.perf_counter()-t
    print('  extprops_100',props_s,'per',props_s/max(1,len(sample)))

    print('  folder object reuse: yes')
    t=time.perf_counter()
    cols=[]
    for c in range(40):
        try:
            name=folder.GetDetailsOf(None,c)
            if name: cols.append((c,str(name)))
        except Exception:
            pass
    details_s=time.perf_counter()-t
    print('  enumerate_columns_40',details_s,'cols',cols)
    size_cols=[c for c,n in cols if 'size' in n.lower()]
    date_cols=[c for c,n in cols if 'date' in n.lower() or 'modified' in n.lower()]
    print('  candidate_size_cols',size_cols,'date_cols',date_cols)
    if size_cols or date_cols:
        t=time.perf_counter(); vals=[]
        for it in sample:
            s=folder.GetDetailsOf(it,size_cols[0]) if size_cols else ''
            m=folder.GetDetailsOf(it,date_cols[0]) if date_cols else ''
            vals.append((s,m))
        detail100=time.perf_counter()-t
        print('  GetDetailsOf_100',detail100,'per',detail100/max(1,len(sample)),'first',vals[:2])
pythoncom.CoUninitialize()

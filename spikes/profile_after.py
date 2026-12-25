import time
from filetransfermanager.mtp.shell_com import ShellComProvider
p=ShellComProvider()
print('devices',p.devices())
for rel in ('Download','DCIM\\Camera'):
 t=time.perf_counter(); rows=p.list_dir(rel); dt=time.perf_counter()-t
 print('list_dir',rel,'items',len(rows),'seconds',dt,'per_item',dt/max(1,len(rows)))
p.close()

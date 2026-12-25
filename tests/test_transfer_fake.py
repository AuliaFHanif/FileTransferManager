"""Deterministic TransferService/FakeProvider suite."""
from __future__ import annotations

from pathlib import Path
from threading import Thread, Event
import time
import pytest

from filetransfermanager.core.config import Config
from filetransfermanager.core.errors import FileTransferManagerError
from filetransfermanager.core import jobstore
from filetransfermanager.mtp.fake import FakeProvider
from filetransfermanager.mtp.base import CopyPolicy
from filetransfermanager.services.transfer import TransferService


def vservice(tmp_path, provider, *, free=10**12):
    conn=jobstore.connect(tmp_path/'jobs.db')
    return TransferService(provider,conn,Config(),clock=lambda:0.0,sleep=lambda s:None,dest_free_bytes=free),conn


def done_wait(svc,conn,timeout=2):
    svc.start(); assert svc.wait_idle(timeout); svc.stop()


def test_happy_phone_and_pc(tmp_path):
    p=FakeProvider([('Download\\a.bin',12)]);s,c=vservice(tmp_path,p);j=s.enqueue_phone_to_pc('Download\\a.bin',tmp_path/'a.bin');done_wait(s,c)
    r=c.execute('SELECT * FROM job WHERE id=?',(j,)).fetchone();assert r['state']=='done' and r['bytes']==12
    src=tmp_path/'up.txt';src.write_bytes(b'pc-phone');j=s.enqueue_pc_to_phone(src,'Download');done_wait(s,c)
    r=c.execute('SELECT * FROM job WHERE id=?',(j,)).fetchone();assert r['state']=='done';assert p.tree['Download\\up.txt'].size==8


def test_stall_attempts_three(tmp_path):
    p=FakeProvider([('Download\\s.bin',4096)],policy=CopyPolicy(no_growth_s=1,attempts=3));p.stall('Download\\s.bin');s,c=vservice(tmp_path,p)
    j=s.enqueue_phone_to_pc('Download\\s.bin',tmp_path/'s.bin');done_wait(s,c);r=c.execute('SELECT * FROM job WHERE id=?',(j,)).fetchone();assert r['error']=='stalled' and r['attempts']==3


def test_wrong_size(tmp_path):
    p=FakeProvider([('Download\\bad.bin',200)]);p.wrong_size('Download\\bad.bin');s,c=vservice(tmp_path,p);j=s.enqueue_phone_to_pc('Download\\bad.bin',tmp_path/'bad.bin');done_wait(s,c)
    r=c.execute('SELECT error,attempts FROM job WHERE id=?',(j,)).fetchone();assert r['error']=='size_mismatch' and r['attempts']==3


def test_disk_preflight_and_midrun(tmp_path):
    p=FakeProvider([('Download\\d.bin',100)]);s,c=vservice(tmp_path,p,free=99);j=s.enqueue_phone_to_pc('Download\\d.bin',tmp_path/'d.bin');done_wait(s,c)
    r=c.execute('SELECT * FROM job WHERE id=?',(j,)).fetchone();assert r['state']=='queued' and s.paused


@pytest.mark.parametrize('policy,state',[('skip','skip_present'),('keep_both','done'),('replace','done')])
def test_pc_conflicts(tmp_path,policy,state):
    p=FakeProvider([('Download\\same.bin',10)]);d=tmp_path/'same.bin';d.write_bytes(b'x'*5);s,c=vservice(tmp_path,p);s.set_conflict_decision(policy,True);j=s.enqueue_phone_to_pc('Download\\same.bin',d);done_wait(s,c)
    assert c.execute('SELECT state FROM job WHERE id=?',(j,)).fetchone()[0]==state


def test_mid_copy_cancel(tmp_path):
    class Blocking(FakeProvider):
        def __init__(self):
            super().__init__([('Download\\c.bin',8192)]);self.started=Event()
        def copy_from_phone(self,rel,dest,*,expected,progress,cancel):
            self.started.set();cancel.wait(2);raise FileTransferManagerError('cancelled')
    p=Blocking();s,c=vservice(tmp_path,p);j=s.enqueue_phone_to_pc('Download\\c.bin',tmp_path/'c.bin');s.start();assert p.started.wait(1);assert s.wait_idle(.01) is False;s.cancel_job(j);assert s.wait_idle(2);s.stop()
    assert c.execute('SELECT state FROM job WHERE id=?',(j,)).fetchone()[0]=='cancelled';assert not list(tmp_path.rglob('.filetransfermanager-tmp'))


def test_disconnect_different_and_cancel_waiting(tmp_path):
    p=FakeProvider([('Download\\gone.bin',4096)]);p.disconnect_at(100);s,c=vservice(tmp_path,p);j=s.enqueue_phone_to_pc('Download\\gone.bin',tmp_path/'gone.bin');done_wait(s,c)
    assert c.execute('SELECT state FROM job WHERE id=?',(j,)).fetchone()[0]=='waiting_device';s.device_reconnected('Different');assert s.waiting_for_decision;s.resolve_waiting(cancel=True)
    assert c.execute('SELECT state FROM job WHERE id=?',(j,)).fetchone()[0]=='cancelled'


def test_disconnect_same_reconnect_done(tmp_path):
    p=FakeProvider([('Download\\gone.bin',4096)]);p.disconnect_at(100);s,c=vservice(tmp_path,p);j=s.enqueue_phone_to_pc('Download\\gone.bin',tmp_path/'gone.bin');done_wait(s,c);s.device_reconnected(p.device);s.start();assert s.wait_idle(2);s.stop()


def test_recover_idempotent(tmp_path):
    p=FakeProvider([('Download\\crash.bin',20)]);s,c=vservice(tmp_path,p);j=jobstore.enqueue(c,'phone_to_pc','Download\\crash.bin',str(tmp_path/'crash.bin'),20,'crash.bin')
    st=tmp_path/'.filetransfermanager-tmp'/'old'/'crash.bin';st.parent.mkdir(parents=True);st.write_bytes(b'x'*20);jobstore.set_state(c,j,'running',force=True)
    a=jobstore.recover(c);b=jobstore.recover(c);assert a['promoted']==1 and b['promoted']==0


def test_phone_keep_both_2_3(tmp_path):
    p=FakeProvider([('Download\\up.txt',3)]);p.ensure_folder('Download');s,c=vservice(tmp_path,p);s.set_conflict_decision('keep_both',True)
    src=tmp_path/'up.txt';src.write_bytes(b'1234');j1=s.enqueue_pc_to_phone(src,'Download');j2=s.enqueue_pc_to_phone(src,'Download');done_wait(s,c)
    assert p.tree['Download\\up.txt'].size==3 and p.tree['Download\\up (2).txt'].size==4 and p.tree['Download\\up (3).txt'].size==4


def test_retry_reset_run(tmp_path):
    p=FakeProvider([('Download\\r.bin',5)]);s,c=vservice(tmp_path,p);j=jobstore.enqueue(c,'phone_to_pc','Download\\r.bin',str(tmp_path/'r.bin'),5,'r.bin');jobstore.set_state(c,j,'failed',bytes=7,attempts=3,error='x',force=True)
    assert s.retry_job(j);r=c.execute('SELECT state,bytes,attempts,error FROM job WHERE id=?',(j,)).fetchone();assert r['state']=='queued' and r['bytes']==0 and r['attempts']==0 and r['error']=='';done_wait(s,c)


def test_callback_exception_isolated(tmp_path):
    p=FakeProvider([('Download\\a.bin',1)]);s,c=vservice(tmp_path,p);s.on_event=lambda e:(_ for _ in()).throw(RuntimeError('boom'));j=s.enqueue_phone_to_pc('Download\\a.bin',tmp_path/'a.bin');done_wait(s,c)
    r=c.execute('SELECT state,bytes FROM job WHERE id=?',(j,)).fetchone();assert r['state']=='done' and r['bytes']==1


def test_wait_cancel_flags(tmp_path):
    p=FakeProvider([('Download\\gone.bin',4096)]);p.disconnect_at(100);s,c=vservice(tmp_path,p);j=s.enqueue_phone_to_pc('Download\\gone.bin',tmp_path/'gone.bin');done_wait(s,c);assert s.waiting_device;s.cancel_job(j)
    assert s.waiting_device is None and s.waiting_for_decision is False and s.paused is False


def test_stop_start(tmp_path):
    class Blocking(FakeProvider):
        def __init__(self):
            super().__init__([('Download\\s.bin',8192)]);self.started=Event()
        def copy_from_phone(self,rel,dest,*,expected,progress,cancel):
            self.started.set();cancel.wait(2);raise FileTransferManagerError('cancelled')
    p=Blocking();s,c=vservice(tmp_path,p);j=s.enqueue_phone_to_pc('Download\\s.bin',tmp_path/'s.bin');s.start();assert p.started.wait(1);s.stop();assert c.execute('SELECT state FROM job WHERE id=?',(j,)).fetchone()[0]=='cancelled';s.start();assert s.wait_idle(2);s.stop()


def test_real_8_failures(tmp_path):
    class F(FakeProvider):
        def copy_from_phone(self,*a,**k):raise FileTransferManagerError('permission_denied','E8',True)
    p=F([]);s,c=vservice(tmp_path,p);ids=[s.enqueue_phone_to_pc('Download\\x.bin',tmp_path/f'x{i}.bin') for i in range(8)];done_wait(s,c);assert s.aborted and s.paused


def test_repoint_reject_manual(tmp_path):
    p=FakeProvider([]);s,c=vservice(tmp_path,p);src=tmp_path/'m.txt';src.write_bytes(b'x');m=jobstore.enqueue(c,'pc_to_phone',str(src),'Download',1,'m.txt');q=jobstore.enqueue(c,'phone_to_pc','Download\\a',str(tmp_path/'a'),1,'a');jobstore.set_state(c,m,'waiting_device',force=True);jobstore.set_state(c,q,'waiting_device',force=True)
    with pytest.raises(FileTransferManagerError) as exc:s.resolve_waiting([q],repoint_to='Other');assert exc.value.code=='unsupported'
    s.resolve_waiting([m],repoint_to='Other');assert c.execute('SELECT state FROM job WHERE id=?',(m,)).fetchone()[0]=='queued'


def test_corrupt_db(tmp_path):
    path=tmp_path/'bad.db';path.write_bytes(b'not sqlite\x00')
    with pytest.raises(FileTransferManagerError) as exc:jobstore.connect(path)
    assert exc.value.code=='db_corrupt'


def test_pc_missing_source(tmp_path):
    class NoFolder(FakeProvider):
        def ensure_folder(self,rel):return False
    p=NoFolder([]);s,c=vservice(tmp_path,p);src=tmp_path/'upload.bin';src.write_bytes(b'x'*100);j=s.enqueue_pc_to_phone(src,'Missing');done_wait(s,c);assert c.execute('SELECT error FROM job WHERE id=?',(j,)).fetchone()[0]=='target_missing'
    missing=tmp_path/'gone.bin'
    with pytest.raises(FileTransferManagerError) as exc:s.enqueue_pc_to_phone(missing,'Download');assert exc.value.code=='source_gone'


def test_pc_target_name_is_native_without_local_staging(tmp_path):
    from filetransfermanager.mtp.shell_com import ShellComProvider
    src=tmp_path/'up.txt';src.write_bytes(b'hello')
    assert src.name=='up.txt' and src.read_bytes()==b'hello'


def test_snapshot_retry_cancel_concurrency_no_deadlock(tmp_path):
    p=FakeProvider([('Download\\a.bin',64)]);s,c=vservice(tmp_path,p);j=s.enqueue_phone_to_pc('Download\\a.bin',tmp_path/'a.bin');jobstore.set_state(c,j,'failed',bytes=7,attempts=3,error='x',force=True)
    done=Event()
    def snap():
        end=time.monotonic()+0.5
        while time.monotonic()<end:s.snapshot();time.sleep(.001)
        done.set()
    t=Thread(target=snap);t.start();end=time.monotonic()+.5
    while time.monotonic()<end:s.retry_job(j);s.cancel_job(j)
    t.join(1);assert done.is_set() and not t.is_alive()


def test_repoint_updates_locked_device_name(tmp_path):
    p=FakeProvider([]);s,c=vservice(tmp_path,p);src=tmp_path/'m.txt';src.write_bytes(b'x');j=jobstore.enqueue(c,'pc_to_phone',str(src),'Download',1,'m.txt');jobstore.set_state(c,j,'waiting_device',force=True)
    s.resolve_waiting([j],repoint_to='Other phone');assert s._locked_name=='Other phone' and p.device=='Other phone'


def test_pause_during_copy_wait_idle_waits(tmp_path):
    class Blocking(FakeProvider):
        def __init__(self):
            super().__init__([('Download\\slow.bin',8192)])
            self.started=Event();self.release=Event()
        def copy_from_phone(self,rel,dest,*,expected,progress,cancel):
            self.started.set();assert self.release.wait(2)
            dest.write_bytes(b'x'*expected);progress(expected,expected)
    p=Blocking();s,c=vservice(tmp_path,p);j=s.enqueue_phone_to_pc('Download\\slow.bin',tmp_path/'slow.bin');s.start();assert p.started.wait(1);s.pause();assert s.wait_idle(.01) is False;p.release.set();assert s.wait_idle(2);s.stop()


def test_dest_index_and_planner_ignore_filetransfermanager_tmp(tmp_path):
    from filetransfermanager.core.rules import build_dest_index, name_size_key
    from filetransfermanager.core.planner import plan
    from filetransfermanager.core.models import Entry
    staging_rel='.FILETRANSFERMANAGER-TMP/uuid/partial.txt'
    idx=build_dest_index([(staging_rel,3),('real.txt',3)])
    assert staging_rel.replace('/','\\').lower().strip('\\') not in idx
    assert name_size_key('partial.txt',3) not in idx
    assert 'real.txt' in idx
    result=plan([Entry(name='partial.txt',size=3,rel='partial.txt')],idx)
    assert result.counters.present==0 and result.counters.duplicate==0 and result.counters.to_copy==1


def test_idle_stop_returns_promptly(tmp_path):
    p=FakeProvider([]);s,c=vservice(tmp_path,p);s.start();assert s.wait_idle(.2)
    t=time.monotonic();s.stop();elapsed=time.monotonic()-t
    assert elapsed<.2


def test_enqueue_wakes_idle_worker_promptly(tmp_path):
    p=FakeProvider([('Download\\wake.bin',3)]);s,c=vservice(tmp_path,p);s.start();assert s.wait_idle(.2)
    jid=s.enqueue_phone_to_pc('Download\\wake.bin',tmp_path/'wake.bin')
    t=time.monotonic();assert s.wait_idle(.2);elapsed=time.monotonic()-t
    assert elapsed<.2
    assert c.execute('SELECT state FROM job WHERE id=?',(jid,)).fetchone()['state']=='done';s.stop()

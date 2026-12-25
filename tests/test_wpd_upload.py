"""Offline WPD orchestration and subprocess boundary tests."""
from pathlib import Path
from threading import Event
import os
import subprocess
import sys
import time
import pytest

from filetransfermanager.core.errors import FileTransferManagerError
from filetransfermanager.mtp.wpd_upload import (
    WpdUploadResult, name_key, upload_file, _run_wpd_core,
    _validate_write, _validate_commit_hresult,
)


class FakeStream:
    optimal_chunk = 65536
    def __init__(self, commit_hr=0, short=False, oid="o2", missing_oid=False,
                 on_write=None, on_commit=None):
        self.commit_hr=commit_hr;self.short=short;self.oid=oid
        self.missing_oid=missing_oid;self.on_write=on_write;self.on_commit=on_commit
        self.commits=0
    def write(self,data):
        if self.on_write:self.on_write()
        return len(data)-1 if self.short else len(data)
    def commit(self):
        self.commits+=1
        if self.on_commit:self.on_commit()
        return self.commit_hr
    def get_object_id(self):return None if self.missing_oid else self.oid


class FakeSession:
    def __init__(self, commit_hr=0, short=False, missing_oid=False,
                 props=None, stream=None, concurrent=True):
        self.commit_hr=commit_hr;self.short=short;self.missing_oid=missing_oid
        self.props=props or {"parent":"folder","name":"new.bin","size":4}
        self.objects={"o1":{"name":"old.bin","size":2,"parent":"folder"}}
        if concurrent:self.objects["o9"]={"name":"concurrent.bin","size":9,"parent":"folder"}
        self.deleted=[];self.closed=False;self.stream=stream
    def resolve_folder(self,rel):return "folder"
    def enum_children(self,folder):return dict(self.objects)
    def create_stream(self,folder,name,size):
        if self.stream is None:
            self.stream=FakeStream(self.commit_hr,self.short,"o2",self.missing_oid)
            def committed():
                self.objects.setdefault("o2",{"name":name,"size":size,"parent":folder})
            self.stream.on_commit=committed
        return self.stream
    def read_object_props(self,oid):return dict(self.props)
    def delete_object(self,oid):self.deleted.append(oid);self.objects.pop(oid,None)
    def close(self):self.closed=True


class FakeComBackend:
    def __init__(self,session):self.session=session
    def open(self,device):return self.session


def test_chunking_progress_target_exact_bytes(tmp_path):
    src=tmp_path/'source.bin';payload=bytes((i*7)%256 for i in range(200000));src.write_bytes(payload)
    class Backend:
        def upload_file(self,*args,**kwargs):
            on=kwargs.get("on_progress") or args[4]
            if on:on(65536,len(payload));on(131072,len(payload));on(196608,len(payload));on(200000,len(payload))
            return WpdUploadResult(len(payload),0.01,65536,0,"o-new",[],[])
    seen=[]
    r=upload_file('A34','Download',str(src),'target.bin',on_progress=lambda d,t:seen.append((d,t)),backend=Backend())
    assert r.bytes_written==len(payload) and r.new_object_id=='o-new'
    assert seen==[(65536,len(payload)),(131072,len(payload)),(196608,len(payload)),(200000,len(payload))]


def test_real_core_preflight_collision_and_zero_byte(tmp_path):
    src=tmp_path/'new.bin';src.write_bytes(b'')
    session=FakeSession(props={"parent":"folder","name":"new.bin","size":0})
    session.objects={"o1":{"name":"new.bin","size":0,"parent":"folder"}}
    with pytest.raises(FileTransferManagerError) as exc:
        _run_wpd_core(FakeComBackend(session),'A34','Download',str(src),'new.bin')
    assert exc.value.code=='target_exists' and session.closed


def test_real_core_commit_sok_identity_and_concurrent_preserved(tmp_path):
    src=tmp_path/'new.bin';src.write_bytes(b'abcd')
    session=FakeSession(props={"parent":"folder","name":"new.bin","size":4},concurrent=True)
    r=_run_wpd_core(FakeComBackend(session),'A34','Download',str(src),'new.bin')
    assert r.new_object_id=='o2' and r.baseline_ids==['o1','o9']
    assert session.deleted==[] and 'o1' in session.objects and 'o9' in session.objects and session.closed


def test_real_core_commit_nonzero_and_short_write(tmp_path):
    src=tmp_path/'x.bin';src.write_bytes(b'abc')
    session=FakeSession(commit_hr=0x80004005,props={"parent":"folder","name":"x.bin","size":3})
    with pytest.raises(FileTransferManagerError) as exc:
        _run_wpd_core(FakeComBackend(session),'A34','Download',str(src),'x.bin')
    assert exc.value.stage=='post_commit' and not exc.value.retryable

    src.write_bytes(b'abcd')
    session=FakeSession(short=True,props={"parent":"folder","name":"x.bin","size":4})
    with pytest.raises(FileTransferManagerError) as exc:
        _run_wpd_core(FakeComBackend(session),'A34','Download',str(src),'x.bin')
    assert exc.value.stage=='pre_commit' and session.deleted==[]


def test_real_core_missing_oid_fallback_and_property_mismatch(tmp_path):
    src=tmp_path/'x.bin';src.write_bytes(b'abcd')
    session=FakeSession(missing_oid=True,props={"parent":"folder","name":"x.bin","size":4},concurrent=True)
    r=_run_wpd_core(FakeComBackend(session),'A34','Download',str(src),'x.bin')
    assert r.new_object_id=='o2' and session.deleted==[] and 'o9' in session.objects

    session=FakeSession(props={"parent":"wrong","name":"x.bin","size":4},concurrent=True)
    with pytest.raises(FileTransferManagerError) as exc:
        _run_wpd_core(FakeComBackend(session),'A34','Download',str(src),'x.bin')
    assert exc.value.stage=='post_commit'
    assert session.deleted==[] and 'o1' in session.objects and 'o9' in session.objects


def test_real_core_fallback_zero_wrong_multiple(tmp_path):
    src=tmp_path/'y.bin';src.write_bytes(b'abcd')

    # zero new match
    session=FakeSession(missing_oid=True,props={"parent":"folder","name":"y.bin","size":4},concurrent=True)
    def no_new_commit():
        pass
    session.stream=FakeStream(missing_oid=True,on_commit=no_new_commit)
    with pytest.raises(FileTransferManagerError) as exc:
        _run_wpd_core(FakeComBackend(session),'A34','Download',str(src),'y.bin')
    assert exc.value.stage=='post_commit' and session.deleted==[]

    # wrong size fallback: o2 is added and then deleted
    session=FakeSession(missing_oid=True,props={"parent":"folder","name":"y.bin","size":3},concurrent=True)
    with pytest.raises(FileTransferManagerError) as exc:
        _run_wpd_core(FakeComBackend(session),'A34','Download',str(src),'y.bin')
    assert exc.value.code=='size_mismatch' and session.deleted==['o2'] and 'o9' in session.objects

    # multiple name matches: no delete/blind cleanup
    session=FakeSession(missing_oid=True,props={"parent":"folder","name":"y.bin","size":4},concurrent=True)
    def multiple_on_commit():
        session.objects['o2']= {'name':'y.bin','size':4,'parent':'folder'}
        session.objects['oA']={'name':'y.bin','size':4,'parent':'folder'}
    session.stream=FakeStream(missing_oid=True,on_commit=multiple_on_commit)
    with pytest.raises(FileTransferManagerError) as exc:
        _run_wpd_core(FakeComBackend(session),'A34','Download',str(src),'y.bin')
    assert exc.value.code=='needs_cleanup' and session.deleted==[]


def test_cleanup_allowed_fallback_ambiguity_and_direct_size(tmp_path):
    src=tmp_path/'own.bin';src.write_bytes(b'abcd')

    # Fallback unique ID + wrong parent: needs_cleanup, no delete.
    session=FakeSession(missing_oid=True,props={"parent":"wrong","name":"own.bin","size":4},concurrent=True)
    with pytest.raises(FileTransferManagerError) as exc:
        _run_wpd_core(FakeComBackend(session),'A34','Download',str(src),'own.bin')
    assert exc.value.code=='needs_cleanup' and session.deleted==[]

    # Fallback unique ID + wrong name: needs_cleanup, no delete.
    session=FakeSession(missing_oid=True,props={"parent":"folder","name":"other.bin","size":4},concurrent=True)
    with pytest.raises(FileTransferManagerError) as exc:
        _run_wpd_core(FakeComBackend(session),'A34','Download',str(src),'own.bin')
    assert exc.value.code=='needs_cleanup' and session.deleted==[]

    # Fallback unique name match + wrong size: delete o2 only.
    session=FakeSession(missing_oid=True,props={"parent":"folder","name":"own.bin","size":3},concurrent=True)
    with pytest.raises(FileTransferManagerError) as exc:
        _run_wpd_core(FakeComBackend(session),'A34','Download',str(src),'own.bin')
    assert exc.value.code=='size_mismatch'
    assert session.deleted==['o2'] and 'o1' in session.objects and 'o9' in session.objects

    # Direct GetObjectID present + wrong size: delete own o2 only.
    session=FakeSession(props={"parent":"folder","name":"own.bin","size":3},concurrent=True)
    with pytest.raises(FileTransferManagerError) as exc:
        _run_wpd_core(FakeComBackend(session),'A34','Download',str(src),'own.bin')
    assert exc.value.code=='size_mismatch'
    assert session.deleted==['o2'] and 'o1' in session.objects and 'o9' in session.objects
    src=tmp_path/'changing.bin';src.write_bytes(b'x'*131072)
    session=FakeSession()
    cancel=Event();cancel.set()
    with pytest.raises(FileTransferManagerError) as exc:
        _run_wpd_core(FakeComBackend(session),'A34','Download',str(src),'change.bin',cancel_check=cancel.is_set)
    assert exc.value.code=='cancelled' and session.deleted==[]

    src.write_bytes(b'x'*131072)
    changed=False
    def modify():
        nonlocal changed
        if not changed:
            src.write_bytes(b"short")
            changed=True
    stream=FakeStream(on_write=modify)
    session=FakeSession(stream=stream)
    with pytest.raises(FileTransferManagerError) as exc:
        _run_wpd_core(FakeComBackend(session),'A34','Download',str(src),'change.bin')
    assert exc.value.code=='size_mismatch'
    assert stream.commits==0 and session.deleted==[]


def test_validate_write_and_commit_helpers():
    with pytest.raises(FileTransferManagerError) as short:_validate_write(1,65536)
    assert short.value.stage=='pre_commit'
    with pytest.raises(FileTransferManagerError) as commit:_validate_commit_hresult(0x80004005)
    assert commit.value.stage=='post_commit' and not commit.value.retryable


def _assert_pid_gone(pid, timeout=2.0):
    end=time.monotonic()+timeout
    while time.monotonic()<end:
        try:os.kill(pid,0)
        except (ProcessLookupError,PermissionError,OSError):return
        time.sleep(.05)
    raise AssertionError(f"worker pid {pid} is still alive")


def test_launcher_result_progress_reaped(tmp_path):
    pid_file=tmp_path/'worker.pid'
    script=("import os,time,json; open(r'%s','w').write(str(os.getpid())); print(json.dumps({'event':'progress','bytes':3,'total':3}),flush=True); print(json.dumps({'event':'result','bytes':3,'elapsed_s':0.01,'optimal_chunk':65536,'commit_hresult':'0x00000000','new_object_id':'o1','baseline_ids':[],'deleted_partials':[]}),flush=True); time.sleep(.5)" % str(pid_file).replace('\\','\\\\'))
    seen=[]
    r=upload_file('A34','Download',str(tmp_path/'x'),on_progress=lambda d,t:seen.append((d,t)),timeout_s=2,_worker_cmd=[sys.executable,'-c',script])
    assert r.new_object_id=='o1' and seen==[(3,3)]
    _assert_pid_gone(int(pid_file.read_text()))


def test_launcher_timeout_and_cancel_reaped(tmp_path):
    pid_file=tmp_path/'sleep.pid'
    script=("import os,time; open(r'%s','w').write(str(os.getpid())); time.sleep(30)" % str(pid_file).replace('\\','\\\\'))
    with pytest.raises(FileTransferManagerError) as exc:
        upload_file('A34','Download',str(tmp_path/'x'),timeout_s=.1,_worker_cmd=[sys.executable,'-c',script])
    assert exc.value.code=='stalled';_assert_pid_gone(int(pid_file.read_text()))

    pid_file=tmp_path/'cancel.pid'
    script=("import os,time; open(r'%s','w').write(str(os.getpid())); time.sleep(30)" % str(pid_file).replace('\\','\\\\'))
    def started():return pid_file.exists()
    with pytest.raises(FileTransferManagerError) as exc:
        upload_file('A34','Download',str(tmp_path/'x'),cancel_check=started,_worker_cmd=[sys.executable,'-c',script])
    assert exc.value.code=='cancelled';_assert_pid_gone(int(pid_file.read_text()))

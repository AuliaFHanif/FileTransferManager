"""Qt-free transfer worker (plan §2/§4b E3-E15).
Lock order: `_lock` (and `_wake` Condition lock) is outermost; `_db_lock` may be acquired while `_lock` is held; never acquire `_lock` while `_db_lock` is held. Event callbacks run after locks are released.
Stable event schemas: job_changed, progress, queue_paused, waiting_device, conflict, aborted.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from threading import Event, RLock, Thread, Condition
from typing import Callable, Iterable
from collections import deque
import logging
import os
import shutil
import time
import uuid

from filetransfermanager.core.errors import FileTransferManagerError
from filetransfermanager.core.config import Config
from filetransfermanager.core import jobstore

logger = logging.getLogger(__name__)

@dataclass(frozen=True)
class ConflictDecision:
    policy: str = "skip_identical"
    apply_to_all: bool = False

class TransferService:
    def __init__(self, provider, jobstore_conn, settings: Config, *, clock=time.monotonic,
                 sleep=time.sleep, dest_free_bytes=None, history=None,
                 on_event: Callable[[dict], None] | None = None,
                 on_conflict: Callable[[dict], ConflictDecision | str | None] | None = None) -> None:
        self.provider=provider; self.conn=jobstore_conn; self.settings=settings
        self.clock=clock; self.sleep=sleep; self.dest_free_bytes=dest_free_bytes; self.history=history
        self.on_event=on_event; self.on_conflict=on_conflict
        self._lock=RLock(); self._db_lock=RLock(); self._wake=Condition(self._lock)
        self._idle=Event(); self._idle.set()
        self._worker=None; self._stop_requested=False; self._job_events={}
        self._conflict=ConflictDecision(settings.conflict_policy,False); self.pending_conflict=None
        self.paused=False; self.waiting_device=None; self.waiting_for_decision=False
        self.consecutive_failures=0; self.aborted=False; self._locked_name=None
        self._user_paused=False
        self._progress_samples=[]
        # Monotonic completion log: every job that reaches a terminal state (done/failed/
        # cancelled/skip_present) appends (seq, job_id, state). snapshot() exposes it so the UI
        # can detect batch end even when a job finishes between two snapshot polls.
        self._completion_seq=0
        self._completion_log=deque(maxlen=1000)

    def _record_completion_locked(self, job_id, state):
        """Append a terminal-state event. Caller must hold self._lock."""
        self._completion_seq += 1
        self._completion_log.append((self._completion_seq, int(job_id), str(state)))

    def _emit(self,event):
        cb=None
        with self._lock: cb=self.on_event
        if cb:
            try: cb(dict(event))
            except Exception: logger.exception("Transfer event callback raised")

    def _emit_job(self,job_id):
        with self._db_lock:
            row=self.conn.execute("SELECT * FROM job WHERE id=?",(job_id,)).fetchone()
        if row: self._emit({"type":"job_changed","job":dict(row)})

    def _history(self, kind, summary, detail=None):
        """Invoke the optional history hook (callable(kind, summary, detail)); never raises."""
        hook = self.history
        if hook is None:
            return
        try:
            if callable(hook):
                hook(kind, summary, detail)
        except Exception:
            logger.exception("history hook raised")

    def _notify_worker(self) -> None:
        with self._wake:
            self._wake.notify_all()

    def snapshot(self):
        with self._lock:
            with self._db_lock: rows=[dict(r) for r in jobstore.list_jobs(self.conn)]
            counts={}
            for r in rows: counts[r["state"]]=counts.get(r["state"],0)+1
            active=next((r for r in rows if r["state"] in ("running","verifying")),None)
            speed=0.0
            if len(self._progress_samples)>=2:
                t1,b1,_=self._progress_samples[-2]; t2,b2,_=self._progress_samples[-1]
                speed=max(0.0,(b2-b1)/max(0.001,t2-t1))
            eta=None
            if active and speed>0: eta=max(0.0,(int(active["size"])-int(active["bytes"]))/speed)
            return {"jobs":tuple(rows),"counts":dict(counts),"active":dict(active) if active else None,
                    "paused":self.paused,"waiting_device":self.waiting_device,
                    "waiting_for_decision":self.waiting_for_decision,
                    "consecutive_failures":self.consecutive_failures,"aborted":self.aborted,
                    "speed_bps":speed,"eta_seconds":eta,
                    "completion_seq":self._completion_seq,
                    "recent_completions":tuple(self._completion_log),
                    "pending_conflict":dict(self.pending_conflict) if self.pending_conflict else None}

    def enqueue_phone_to_pc(self,phone_rel,dest_path,size=None):
        """Enqueue a phone→PC job. No provider I/O here (keeps GUI/caller threads non-blocking):
        pass `size` from an already-listed entry when known; if omitted/unknown (0), the worker
        thread resolves it via `provider.list_dir()` in `_phone_to_pc` before the copy starts."""
        dest=Path(dest_path)
        known_size=int(size) if size is not None else 0
        with self._lock:
            with self._db_lock:
                job_id=jobstore.enqueue(self.conn,"phone_to_pc",phone_rel,str(dest),known_size,dest.name)
            self._idle.clear()
            self._wake.notify_all()
        return job_id

    def enqueue_pc_to_phone(self,local_path,phone_dir_rel):
        src=Path(local_path)
        try: size=src.stat().st_size
        except OSError as exc: raise FileTransferManagerError("source_gone",str(exc),True)
        with self._lock:
            with self._db_lock:
                job_id=jobstore.enqueue(self.conn,"pc_to_phone",str(src),phone_dir_rel,size,src.name)
            self._idle.clear()
            self._wake.notify_all()
        return job_id

    def set_conflict_decision(self,policy,apply_to_all=False):
        if policy not in ("skip_identical","skip","keep_both","replace"): raise ValueError(policy)
        with self._lock: self._conflict=ConflictDecision(policy,apply_to_all)

    def decide_conflict(self,choice,apply_to_all=False):
        if choice not in ("skip","keep_both","replace"): raise ValueError(choice)
        with self._lock: self.pending_conflict=None; self._conflict=ConflictDecision(choice,apply_to_all)
        self._notify_worker()

    def retry_job(self,job_id):
        with self._lock:
            with self._db_lock: changed=jobstore.retry_job(self.conn,job_id)
            if changed:self._idle.clear()
        self._notify_worker()
        return changed

    def retry_jobs(self,ids):
        with self._lock:
            with self._db_lock: count=jobstore.retry_jobs(self.conn,ids)
            if count:self._idle.clear()
        self._notify_worker(); return count

    def start(self):
        with self._lock:
            if self._worker and self._worker.is_alive(): raise RuntimeError("transfer worker already running")
            self._stop_requested=False; self._idle.clear()
            self._worker=Thread(target=self._run,name="FileTransferManager-Transfers",daemon=True)
            self._worker.start()
        self._notify_worker()

    def pause(self):
        with self._lock:
            self.paused=True; self._user_paused=True
            active=bool(self._job_events)
            with self._db_lock: jobstore.pause_all(self.conn)
            if not active:self._idle.set()
            self._wake.notify_all()
        self._emit({"type":"queue_paused","reason":"paused_by_user","paused":True})

    def resume(self):
        with self._lock:
            if self.waiting_for_decision:return
            self.paused=False;self.aborted=False;self._user_paused=False
            with self._db_lock:jobstore.resume_all(self.conn)
            self._idle.clear();self._wake.notify_all()
        self._emit({"type":"queue_paused","reason":"resumed","paused":False})

    def cancel_job(self,job_id):
        with self._lock:
            event=self._job_events.get(job_id)
            if event:event.set()
            with self._db_lock:
                row=self.conn.execute("SELECT state FROM job WHERE id=?",(job_id,)).fetchone()
                if row and row["state"] in ("queued","paused","waiting_device","running","verifying"):
                    jobstore.set_state(self.conn,job_id,"cancelled",force=True)
                    self._record_completion_locked(job_id, "cancelled")
                waiting=list(jobstore.list_jobs(self.conn,("waiting_device",)))
                if not waiting:
                    self.waiting_device=None;self.waiting_for_decision=False
                    if not jobstore.list_jobs(self.conn,("queued","running","verifying","paused")):
                        self.paused=False; self._user_paused=False
            self._wake.notify_all()
        self._emit_job(job_id)
        self._emit({"type":"queue_paused","reason":"job_cancelled","paused":self.paused,"waiting_device":self.waiting_device})


    def wait_idle(self,timeout=None): return self._idle.wait(timeout)

    def stop(self):
        with self._lock:
            self._stop_requested=True
            events=list(self._job_events.values())
            worker=self._worker
            for e in events:e.set()
            self._wake.notify_all()
        if worker:
            worker.join(timeout=2.0)
            if worker.is_alive(): raise RuntimeError("transfer worker did not stop within timeout")
        self._idle.set()

    def device_reconnected(self,device_name):
        with self._db_lock: waiting=jobstore.list_jobs(self.conn,("waiting_device",))
        with self._lock:
            expected=self._locked_name or getattr(self.provider,"device",device_name)
            if device_name!=expected:
                self.waiting_for_decision=True; self.paused=True; self.waiting_device=self._locked_name or expected
                self._emit({"type":"waiting_device","waiting_name":self.waiting_device,"different_device":True,"device":device_name}); return
            was_waiting=bool(waiting) or self.waiting_device is not None or self.waiting_for_decision
            if hasattr(self.provider,"set_device"): self.provider.set_device(device_name)
            else: setattr(self.provider,"device",device_name)
            self._locked_name=device_name
            self.provider.connected=True
            if hasattr(self.provider,"_disconnect_at"): self.provider._disconnect_at=None
            self.waiting_for_decision=False; self.waiting_device=None
            # Only clear a pause that existed because we were waiting for the device. A
            # user-initiated pause (pause()) and other pauses (disk_full, aborted) must survive
            # a device reconnect.
            if was_waiting and not self._user_paused:
                self.paused=False
        with self._db_lock: jobstore.requeue(self.conn,[r["id"] for r in waiting])
        if waiting:
            self._history("transfer.resumed",
                          f"Resumed {len(waiting)} waiting transfer(s) on {device_name}",
                          {"device": device_name, "job_ids": [r["id"] for r in waiting]})
        self._idle.clear(); self._notify_worker(); self._emit({"type":"waiting_device","waiting_name":None,"reconnected":True})

    def set_device(self,name):
        if hasattr(self.provider,"set_device"): self.provider.set_device(name)
        elif hasattr(self.provider,"device_name"):
            self.provider.device_name=name
        elif hasattr(self.provider,"device"):
            self.provider.device=name
        with self._lock:
            self._locked_name=name

    def resolve_waiting(self,job_ids_to_repoint=None,*,cancel=False,repoint_to=None):
        with self._db_lock:
            waiting=jobstore.list_jobs(self.conn,("waiting_device",)); ids=[r["id"] for r in waiting] if job_ids_to_repoint is None else list(job_ids_to_repoint)
            rows={r["id"]:r for r in waiting}
        for job_id in ids:
            row=rows.get(job_id)
            if row is None:
                with self._db_lock: row=self.conn.execute("SELECT * FROM job WHERE id=?",(job_id,)).fetchone()
            if cancel:
                with self._db_lock: jobstore.set_state(self.conn,job_id,"cancelled",force=True)
                with self._lock: self._record_completion_locked(job_id, "cancelled")
            elif repoint_to:
                if row and row["direction"]!="pc_to_phone": raise FileTransferManagerError("unsupported","sync/phone-to-PC jobs cannot be re-pointed",False)
                self.set_device(repoint_to)
                with self._db_lock: jobstore.requeue(self.conn,[job_id])
            else:
                with self._db_lock: jobstore.requeue(self.conn,[job_id])
        with self._lock:
            with self._db_lock: remaining=jobstore.list_jobs(self.conn,("waiting_device",))
            if not remaining:self.waiting_device=None;self.waiting_for_decision=False;self.paused=False;self._user_paused=False
        self._idle.clear();self._notify_worker();self._emit({"type":"queue_paused","reason":"waiting_resolved","paused":self.paused})

    def _free_bytes(self,dest):
        if self.dest_free_bytes is not None:
            v=self.dest_free_bytes(dest) if callable(self.dest_free_bytes) else self.dest_free_bytes
            if isinstance(v,(tuple,list)): used,total=int(v[0]),int(v[1]); return max(0,total-used)
            return int(v)
        try:
            # dest.parent may not exist yet (a queued job for a new folder, e.g. after a crash
            # resume): walk up to the nearest existing ancestor instead of reporting 0 free.
            probe = dest.parent if dest.parent != Path(".") else dest
            while not probe.exists() and probe.parent != probe:
                probe = probe.parent
            return shutil.disk_usage(str(probe)).free
        except OSError:
            return 0

    def _batch_disk_preflight(self):
        with self._db_lock: queued=jobstore.list_jobs(self.conn,("queued",))
        pc=[r for r in queued if r["direction"]=="phone_to_pc"]
        if not pc:return
        # enqueue_phone_to_pc() does no provider I/O (keeps the GUI/caller thread non-blocking);
        # resolve any still-unknown (0) sizes here, on the worker thread, before summing.
        need=0
        for row in pc:
            size=int(row["size"] or 0)
            if size<=0:
                size=self._resolve_phone_size(row["src"])
                if size>0:
                    with self._db_lock:
                        self.conn.execute("UPDATE job SET size=? WHERE id=?",(size,row["id"]))
                        self.conn.commit()
            need+=size
        free=self._free_bytes(Path(pc[0]["dst"]))
        if need>free:
            with self._lock:self.paused=True
            self._emit({"type":"queue_paused","reason":"disk_full","detail":f"Need {need/1e9:.1f} GB, {free/1e9:.1f} GB free","need_bytes":need,"free_bytes":free,"paused":True})

    def _resolve_phone_size(self,phone_rel):
        try:
            rel=phone_rel.replace("/","\\").strip("\\"); parent=rel.rsplit("\\",1)[0] if "\\" in rel else ""; name=rel.rsplit("\\",1)[-1]
            for e in self.provider.list_dir(parent):
                if e.name.casefold()==name.casefold(): return int(e.size)
        except FileTransferManagerError: pass
        return 0

    def _run(self):
        try:
            self._batch_disk_preflight()
            while True:
                with self._wake:
                    if self._stop_requested:
                        break
                    if self.paused or self.aborted or self.waiting_for_decision:
                        self._idle.set()
                        self._wake.wait(timeout=0.5)
                        continue
                    with self._db_lock:
                        row=jobstore.claim_next(self.conn)
                    if row is not None:
                        pass
                    else:
                        self._idle.set()
                        self._wake.wait(timeout=0.5)
                        continue
                self._idle.clear(); job_id=int(row["id"]); cancel=Event()
                with self._lock:self._job_events[job_id]=cancel
                try:
                    if row["direction"]=="phone_to_pc":self._phone_to_pc(row,cancel)
                    else:self._pc_to_phone(row,cancel)
                except FileTransferManagerError as exc:self._handle_error(row,exc,cancel)
                except (PermissionError,OSError) as exc:
                    code="permission_denied" if isinstance(exc,PermissionError) else "io_error"; self._handle_error(row,FileTransferManagerError(code,str(exc),True),cancel)
                except Exception as exc:self._handle_error(row,FileTransferManagerError("unknown",repr(exc),True),cancel)
                finally:
                    with self._lock:self._job_events.pop(job_id,None)
                    with self._db_lock:active=jobstore.list_jobs(self.conn,("queued","running","verifying"))
                    if not active:self._idle.set()
                    self._notify_worker()
        finally:
            self._idle.set()

    def _phone_to_pc(self,row,cancel):
        dest=Path(row["dst"]); expected=int(row["size"])
        if expected<=0:
            rel=row["src"].replace("/","\\").strip("\\"); parent=rel.rsplit("\\",1)[0] if "\\" in rel else ""; name=rel.rsplit("\\",1)[-1]
            found=next((e for e in self.provider.list_dir(parent) if e.name.casefold()==name.casefold()),None)
            if found:expected=int(found.size)
        if expected<=0:raise FileTransferManagerError("size_unknown","phone size unavailable",False)
        dest.parent.mkdir(parents=True,exist_ok=True)
        if self._free_bytes(dest)<expected:raise FileTransferManagerError("disk_full",f"need {expected} bytes",True)
        if dest.exists():
            got=dest.stat().st_size
            if got==expected:
                with self._db_lock:jobstore.set_state(self.conn,row["id"],"skip_present",bytes=got,error="skip_identical",force=True)
                self._emit_job(row["id"])
                with self._lock:
                    self.consecutive_failures=0
                    self._record_completion_locked(row["id"], "skip_present")
                return
            policy=self._decide_conflict(row["id"],dest,"local")
            if policy=="skip":
                with self._db_lock:jobstore.set_state(self.conn,row["id"],"skip_present",bytes=got,error="skip_different_size",force=True)
                self._emit_job(row["id"])
                with self._lock:
                    self.consecutive_failures=0
                    self._record_completion_locked(row["id"], "skip_present")
                return
            if policy=="keep_both":dest=self._keep_both(dest)
        staging_root=dest.parent/".filetransfermanager-tmp"; staging_root.mkdir(parents=True,exist_ok=True)
        staged_dir=staging_root/uuid.uuid4().hex; staged_dir.mkdir(parents=True,exist_ok=True); staged=staged_dir/dest.name
        try:
            with self._db_lock:jobstore.set_state(self.conn,row["id"],"running",bytes=0,force=True)
            self._emit_job(row["id"])
            def progress(done,total):
                now=time.monotonic()
                with self._db_lock:jobstore.set_state(self.conn,row["id"],"running",bytes=int(done),force=True)
                with self._lock:self._progress_samples.append((now,int(done),int(total)));self._progress_samples=self._progress_samples[-20:]
                self._emit({"type":"progress","job_id":row["id"],"bytes":int(done),"total":int(total)})
            self.provider.copy_from_phone(row["src"],staged,expected=expected,progress=progress,cancel=cancel)
            if cancel.is_set():raise FileTransferManagerError("cancelled")
            with self._db_lock:jobstore.set_state(self.conn,row["id"],"verifying",bytes=staged.stat().st_size if staged.exists() else 0,force=True)
            self._emit_job(row["id"])
            if cancel.is_set():raise FileTransferManagerError("cancelled")
            if not staged.exists():raise FileTransferManagerError("size_mismatch","staging file missing",True)
            got=staged.stat().st_size
            if got!=expected:raise FileTransferManagerError("size_mismatch",f"got {got}, expected {expected}",True)
            if cancel.is_set():raise FileTransferManagerError("cancelled")
            os.replace(staged,dest)
            with self._db_lock:jobstore.set_state(self.conn,row["id"],"done",bytes=expected,error="",force=True)
            with self._lock:
                self.consecutive_failures=0
                self._record_completion_locked(row["id"], "done")
            self._emit_job(row["id"])
        finally:
            try:
                if staged.exists():staged.unlink()
            except OSError:pass
            try:staged_dir.rmdir()
            except OSError:pass
            try:staging_root.rmdir()
            except OSError:pass

    def _keep_both(self,dest):
        suffix=dest.suffix;stem=dest.name[:-len(suffix)] if suffix else dest.name;n=2
        candidate=dest.with_name(f"{stem} ({n}){suffix}")
        while candidate.exists():n+=1;candidate=dest.with_name(f"{stem} ({n}){suffix}")
        return candidate

    def _phone_keep_name(self,name,entries):
        suffix=Path(name).suffix;stem=name[:-len(suffix)] if suffix else name;n=2
        names={e.name.casefold() for e in entries};candidate=f"{stem} ({n}){suffix}"
        while candidate.casefold() in names:n+=1;candidate=f"{stem} ({n}){suffix}"
        return candidate

    def _decide_conflict(self,job_id,path,kind):
        with self._lock:
            policy=self._conflict.policy;apply_all=self._conflict.apply_to_all
            self.pending_conflict={"job_id":job_id,"kind":"phone_target" if kind=="phone" else "local_destination","path":str(path)}
            decision=dict(self.pending_conflict)
        if self.on_conflict:
            try:
                result=self.on_conflict(decision)
                if isinstance(result,ConflictDecision):policy=result.policy;apply_all=result.apply_to_all
                elif isinstance(result,str):policy=result
            except Exception:logger.exception("Conflict callback raised")
        self._emit({"type":"conflict","job_id":job_id,"kind":decision["kind"],"path":str(path),"policy":policy})
        with self._lock:
            if not apply_all:self._conflict=ConflictDecision(self.settings.conflict_policy,False)
            self.pending_conflict=None
        return "skip" if policy=="skip_identical" else policy

    def _pc_to_phone(self,row,cancel):
        src=Path(row["src"])
        try:expected=src.stat().st_size
        except OSError as exc:raise FileTransferManagerError("source_gone",str(exc),True)
        phone_dir=str(row["dst"])
        try:entries=self.provider.list_dir(phone_dir)
        except FileTransferManagerError as exc:
            if exc.code=="not_found":
                if hasattr(self.provider,"ensure_folder") and self.provider.ensure_folder(phone_dir):entries=self.provider.list_dir(phone_dir)
                else:raise FileTransferManagerError("target_missing",phone_dir,False)
            else:raise
        target=next((e for e in entries if e.name.casefold()==src.name.casefold()),None);target_name=src.name
        if target:
            if target.size==expected:
                with self._db_lock:jobstore.set_state(self.conn,row["id"],"skip_present",bytes=expected,error="skip_identical",force=True)
                self._emit_job(row["id"])
                with self._lock:
                    self.consecutive_failures=0
                    self._record_completion_locked(row["id"], "skip_present")
                return
            policy=self._decide_conflict(row["id"],phone_dir+"\\"+src.name,"phone")
            if policy=="skip":
                with self._db_lock:jobstore.set_state(self.conn,row["id"],"skip_present",bytes=target.size,error="skip_different_size",force=True)
                self._emit_job(row["id"])
                with self._lock:
                    self.consecutive_failures=0
                    self._record_completion_locked(row["id"], "skip_present")
                return
            if policy=="keep_both":target_name=self._phone_keep_name(src.name,entries)
            if policy=="replace":
                self.provider.delete_on_phone(phone_dir+"\\"+src.name)
        with self._db_lock:jobstore.set_state(self.conn,row["id"],"running",bytes=0,force=True)
        self._emit_job(row["id"])
        def progress(done,total):
            now=time.monotonic()
            with self._db_lock:jobstore.set_state(self.conn,row["id"],"running",bytes=int(done),force=True)
            with self._lock:self._progress_samples.append((now,int(done),int(total)));self._progress_samples=self._progress_samples[-20:]
            self._emit({"type":"progress","job_id":row["id"],"bytes":int(done),"total":int(total)})
        self.provider.copy_to_phone(src,phone_dir,progress=progress,cancel=cancel,target_name=target_name)
        if cancel.is_set():raise FileTransferManagerError("cancelled")
        with self._db_lock:jobstore.set_state(self.conn,row["id"],"verifying",bytes=expected,force=True)
        self._emit_job(row["id"])
        listed=self.provider.list_dir(phone_dir);verified=next((e for e in listed if e.name.casefold()==target_name.casefold()),None)
        if verified is None:raise FileTransferManagerError("size_mismatch",f"phone file missing: {target_name}",True)
        if verified.size!=expected:raise FileTransferManagerError("size_mismatch",f"got {verified.size}, expected {expected}",True)
        if cancel.is_set():raise FileTransferManagerError("cancelled")
        with self._db_lock:jobstore.set_state(self.conn,row["id"],"done",bytes=expected,error="",force=True)
        with self._lock:
            self.consecutive_failures=0
            self._record_completion_locked(row["id"], "done")
        self._emit_job(row["id"])

    def _handle_error(self,row,exc,cancel):
        job_id=int(row["id"])
        if exc.code=="cancelled" or cancel.is_set():
            with self._db_lock:jobstore.set_state(self.conn,job_id,"cancelled",error="cancelled",force=True)
            with self._lock: self._record_completion_locked(job_id, "cancelled")
            self._emit_job(job_id);return
        if exc.code in ("device_gone","device_locked"):
            with self._lock:self._locked_name=getattr(self.provider,"device",None) or getattr(self.settings,"device",None);self.paused=True;self.waiting_device=self._locked_name
            with self._db_lock:jobstore.set_state(self.conn,job_id,"waiting_device",error=exc.code,force=True)
            self._emit({"type":"waiting_device","waiting_name":self.waiting_device,"job_id":job_id,"reason":exc.code});self._emit_job(job_id);return
        if exc.code=="disk_full":
            with self._db_lock:jobstore.set_state(self.conn,job_id,"failed",error="disk_full",force=True)
            with self._lock:self.paused=True
            self._emit({"type":"queue_paused","reason":"disk_full","job_id":job_id,"paused":True})
        else:
            attempts=3 if exc.code in ("stalled","timeout","size_mismatch") else int(row["attempts"] or 0)+1
            with self._db_lock:jobstore.set_state(self.conn,job_id,"failed",attempts=attempts,error=exc.code,force=True)
        self._emit_job(job_id)
        with self._lock:
            self.consecutive_failures+=1
            self._record_completion_locked(job_id, "failed")
            if self.consecutive_failures>=8:self.aborted=True;self.paused=True
        if self.consecutive_failures>=8:
            self._emit({"type":"aborted","reason":"too_many_failures","consecutive_failures":self.consecutive_failures})
            self._history("transfer.aborted",
                          f"Transfers stopped after {self.consecutive_failures} consecutive failures",
                          {"job_id": job_id, "error": exc.code, "consecutive_failures": self.consecutive_failures})

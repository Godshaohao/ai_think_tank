"""Fail-closed goal orchestration. Adapter must supply authoritative host evidence."""
import json, hashlib, os, time, subprocess, uuid, fcntl
from pathlib import Path

TERMINAL={'PASS','BLOCKED','STALLED','BUDGET_LIMIT','RETHINK','USER_REVIEW'}
def digest(p):
    with open(p,'rb') as f: return hashlib.file_digest(f,'sha256').hexdigest()
def atomic(p,x):
    t=p.with_name(p.name+'.'+uuid.uuid4().hex)
    with t.open('x') as f:
        os.chmod(t,0o600); json.dump(x,f,ensure_ascii=False,indent=2); f.flush(); os.fsync(f.fileno())
    os.replace(t,p)
    fd=os.open(p.parent,os.O_RDONLY); os.fsync(fd); os.close(fd)
def load_contract(path,root):
    c=json.loads(path.read_text()); assert c['status']=='APPROVED'
    assert isinstance(c['goal_id'],str) and c['goal_id'] and isinstance(c['version'],int)
    ac=c['acceptance']; assert ac and len({a['id'] for a in ac})==len(ac)
    for a in ac:
        assert isinstance(a['required'],bool) and a['kind'] in ('command','human')
        if a['kind']=='command': assert isinstance(a['argv'],list) and a['argv'] and all(isinstance(x,str) and x for x in a['argv'])
    assert any(a['required'] for a in ac)
    for k in ('max_rounds','max_seconds','max_recorded_input','stall_rounds','verify_timeout'):
        assert type(c['budget'][k]) is int and c['budget'][k]>0
    files=[path,Path(c['goal_file']),*[Path(x) for x in c['verify_assets']]]
    assert all(p.is_absolute() and p.is_file() and not p.resolve().is_relative_to(root) for p in files)
    return c,{str(p.resolve()):digest(p) for p in files}

class Controller:
    def __init__(self,root,contract,adapter):
        if not __debug__: raise RuntimeError('optimized Python unsupported')
        self.root=Path(root).resolve(); self.c,self.fp=load_contract(Path(contract).resolve(),self.root); self.a=adapter
        self.dir=self.root/'.thinktank'/'goal-runtime'; self.dir.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.path=self.dir/'state.json'
    def save(self,phase,**kw):
        self.s.update(kw,phase=phase); atomic(self.path,self.s)
        with (self.dir/'events.jsonl').open('a') as f: f.write(json.dumps({'at':time.time(),'phase':phase,'round':self.s['round']})+'\n')
    def intact(self): return all(Path(p).is_file() and digest(p)==h for p,h in self.fp.items())
    def verify(self):
        result={}
        for a in self.c['acceptance']:
            if not self.intact(): raise RuntimeError('protected input changed')
            if a['kind']=='human': result[a['id']]='PENDING'; continue
            p=self.dir/f"verify-{self.s['round']}-{len(result)}.log"
            with p.open('xb') as f:
                r=subprocess.run(a['argv'],cwd=self.root,stdout=f,stderr=subprocess.STDOUT,timeout=self.c['budget']['verify_timeout'],check=False)
            result[a['id']]={0:'PASS',1:'FAIL'}.get(r.returncode,'BLOCKED')
        if not self.intact(): raise RuntimeError('protected input changed')
        return result
    def run(self):
        with (self.dir/'lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            if self.path.exists():
                self.s=json.loads(self.path.read_text())
                if self.s['fingerprints']!=self.fp: raise RuntimeError('goal version changed; reconcile/archive')
                if self.s['phase'] in TERMINAL:return self.s['phase']
                # Ambiguous dispatch/verification is never automatically repeated.
                if self.s['phase']!='READY': return 'RECONCILE_REQUIRED'
            else:
                self.s={'round':0,'fingerprints':self.fp,'started':time.time(),'sessions':[],'previous':None,'stall':0,'chief':None}; self.save('READY')
            try: return self.loop()
            except Exception as e:
                self.save('BLOCKED',reason=type(e).__name__+': '+str(e)[:500]); return 'BLOCKED'
    def stop(self,phase,reason): self.save(phase,reason=reason); return phase
    def loop(self):
        b=self.c['budget']
        while True:
            if not self.intact(): return self.stop('BLOCKED','protected inputs changed')
            if self.a.quiescent(self.s['sessions']) is not True:return self.stop('BLOCKED','writers not confirmed stopped')
            if time.time()-self.s['started']>=b['max_seconds']:return self.stop('BUDGET_LIMIT','elapsed')
            self.save('VERIFYING'); result=self.verify(); required={a['id']:result[a['id']] for a in self.c['acceptance'] if a['required']}
            prev=self.s['previous']; regression=bool(prev and any(prev.get(k)=='PASS' and v!='PASS' for k,v in required.items()))
            improved=bool(prev and not regression and any(v=='PASS' and prev.get(k)!='PASS' for k,v in required.items()))
            stall=0 if improved or prev is None else self.s['stall']+1
            self.save('EVALUATED',verification=result,previous=required,stall=stall,regression=regression)
            if not self.intact():return self.stop('BLOCKED','protected inputs changed')
            if 'BLOCKED' in required.values():return self.stop('BLOCKED','verifier error')
            if all(v=='PASS' for v in required.values()):
                usage=self.a.recorded_input(self.s['sessions'])
                elapsed=time.time()-self.s['started']
                budget_status=('UNKNOWN' if type(usage) is not int or usage<0 else 'EXCEEDED' if usage>b['max_recorded_input'] or elapsed>b['max_seconds'] else 'WITHIN')
                self.save('EVALUATED',functional_status='PASS',budget_status=budget_status,recorded_input=usage,elapsed_seconds=elapsed)
                return self.stop('PASS' if budget_status=='WITHIN' else 'BUDGET_LIMIT' if budget_status=='EXCEEDED' else 'BLOCKED','functional acceptance passed; budget '+budget_status)
            if 'FAIL' not in required.values():return self.stop('USER_REVIEW','human AC pending')
            if self.s['round']>=b['max_rounds']:return self.stop('BUDGET_LIMIT','rounds')
            if stall>=b['stall_rounds']:return self.stop('STALLED','no required AC improvement; decision review')
            usage=self.a.recorded_input(self.s['sessions'])
            if type(usage) is not int or usage<0:return self.stop('BLOCKED','task usage unknown')
            if usage>=b['max_recorded_input']:return self.stop('BUDGET_LIMIT','recorded input')
            advice=self.a.context_advice(self.s['chief']) if self.s['chief'] else 'CONTINUE'
            if advice in ('COMPACT_AT_BOUNDARY','RISK_REVIEW','CAPACITY_REVIEW','CHECKPOINT_AT_BOUNDARY'):
                self.save('CHECKPOINT',advice=advice)
                if self.a.boundary(self.s,advice) is not True:return self.stop('BLOCKED','boundary requires reconciliation')
            elif advice not in ('CONTINUE','OBSERVE'):return self.stop('BLOCKED','unknown context advice')
            packet={'goal_id':self.c['goal_id'],'version':self.c['version'],'goal_file':self.c['goal_file'],'round':self.s['round']+1,'verification':result,'regression':regression,'decision_review':regression or stall>0,'evidence_dir':str(self.dir),'chief':self.s['chief']}
            if len(json.dumps(packet).encode())>12000:return self.stop('BLOCKED','handoff too large')
            self.save('DISPATCHING',packet=packet)
            receipt=self.a.dispatch(packet)
            chief=receipt['chief']; children=receipt['children']; builders=receipt['builders']
            if not isinstance(chief,str) or not chief or not isinstance(children,list) or not all(isinstance(x,str) and x for x in children) or not isinstance(builders,list) or len(set(children))!=len(children) or chief in children or not set(builders)<=set(children):raise RuntimeError('invalid receipt')
            sessions=list(dict.fromkeys(self.s['sessions']+[chief]+children)); self.save('WAITING',chief=chief,sessions=sessions,receipt=receipt)
            outcome=self.a.wait(receipt,max(0,b['max_seconds']-(time.time()-self.s['started'])))
            children=receipt['children']; builders=receipt['builders']
            if not isinstance(children,list) or not all(isinstance(x,str) and x for x in children) or chief in children or not isinstance(builders,list) or not set(builders)<=set(children):raise RuntimeError('invalid final receipt')
            sessions=list(dict.fromkeys(sessions+children)); self.save('WAITING',sessions=sessions,receipt=receipt)
            if outcome not in ('COMPLETED','RETHINK','BLOCKED'):return self.stop('BLOCKED','completion unknown')
            if self.a.quiescent(sessions) is not True:return self.stop('BLOCKED','active writers')
            if outcome!='COMPLETED':return self.stop(outcome,'chief decision')
            if not builders or self.a.completed_builders(receipt) is not True:return self.stop('BLOCKED','no authoritative Builder completion')
            self.save('READY',round=self.s['round']+1)

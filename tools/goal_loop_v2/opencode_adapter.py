"""Opt-in V2 HTTP candidate. Requires isolated server and independently verified writer check."""
import json, os, time, subprocess, urllib.request, urllib.parse, urllib.error
from pathlib import Path

class Adapter:
    def __init__(self, config):
        self.c=config; self.root=Path(config['workspace']).resolve(); self.base=config['base_url'].rstrip('/')
        u=urllib.parse.urlsplit(self.base)
        if u.scheme!='http' or u.hostname not in ('127.0.0.1','::1') or u.username or u.password or u.path or u.query or u.fragment: raise ValueError('isolated loopback HTTP only')
        if config.get('host_contract_verified') is not True: raise RuntimeError('host contract not verified')
        if config.get('usage_mode') not in ('inclusive','exclusive'): raise ValueError('verify usage mode first')
        self.opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
        self.known=set(); self.before={}; self.latest={}
        self.admin_cli=Path(__file__).resolve().parents[2]/'.opencode/plugins/thinktank-runtime/admin.mjs'
    def bind_session_task(self,session_id,task_id,goal_id=None,agent=None,parent_session_id=None):
        """Trusted pre-binding hook for strict reject mode; never inferred from model input."""
        argv=['node',str(self.admin_cli),str(self.root),'bind',session_id,task_id]
        if goal_id: argv+=['--goal',str(goal_id)]
        if agent: argv+=['--agent',str(agent)]
        if parent_session_id: argv+=['--parent',str(parent_session_id)]
        r=subprocess.run(argv,cwd=self.root,timeout=10,capture_output=True,text=True)
        if r.returncode!=0: raise RuntimeError('task guard bind failed: '+(r.stderr or r.stdout).strip())
        return json.loads(r.stdout)
    def task_guard_status(self,task_id=None):
        """Read-only inspection of runtime-v2 task-guard ledger."""
        argv=['node',str(self.admin_cli),str(self.root),'status']
        if task_id: argv.append(str(task_id))
        r=subprocess.run(argv,cwd=self.root,timeout=10,capture_output=True,text=True)
        if r.returncode!=0: raise RuntimeError('task guard status failed: '+(r.stderr or r.stdout).strip())
        return json.loads(r.stdout)
    def call(self,path,body=None):
        headers={'Content-Type':'application/json'}
        if os.getenv('THINKTANK_HOST_AUTH'): headers['Authorization']=os.environ['THINKTANK_HOST_AUTH']
        req=urllib.request.Request(self.base+path,data=None if body is None else json.dumps(body).encode(),headers=headers)
        with self.opener.open(req,timeout=10) as r:
            data=r.read(16*1024*1024+1)
            if len(data)>16*1024*1024:raise RuntimeError('host response too large')
            return json.loads(data) if data else None
    def path(self,s):return '/api/session/'+urllib.parse.quote(s,safe='')
    def pages(self,path,query=None):
        q=dict(query or {}); seen=set(); out=[]
        for _ in range(100):
            p=self.call(path+'?'+urllib.parse.urlencode(q)); out.extend(p['data']); nxt=p['cursor'].get('next')
            if not nxt:return out
            if nxt in seen:raise RuntimeError('pagination cycle')
            seen.add(nxt);q={'cursor':nxt}
        raise RuntimeError('pagination limit')
    def tree(self,ids):
        found=set(ids); todo=list(found)
        while todo:
            for x in self.pages('/api/session',{'parentID':todo.pop()}):
                s=x['id']
                if s not in found:found.add(s);todo.append(s)
            if len(found)>1000:raise RuntimeError('too many sessions')
        return found
    def active(self):
        a=self.call('/api/session/active')
        if not isinstance(a,list):raise RuntimeError('unknown active response')
        return {x if isinstance(x,str) else x['id'] for x in a}
    def quiescent(self,ids):
        # Dedicated server: any active session blocks. External jobs checked separately.
        if self.active():return False
        argv=self.c['writer_check_argv']
        if not isinstance(argv,list) or not argv or not all(isinstance(x,str) for x in argv):return False
        return subprocess.run(argv,cwd=self.root,timeout=10,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode==0
    def recorded_input(self,ids):
        total=0
        for s in self.tree(ids):
            for m in self.pages(self.path(s)+'/message'):
                if m.get('type') not in ('assistant','compaction'):continue
                t=m.get('tokens');n=self.input(t)
                if n is None:return None
                total+=n
        return total
    def input(self,t):
        if not isinstance(t,dict) or type(t.get('input')) is not int or t['input']<=0:return None
        n=t['input']
        if self.c['usage_mode']=='exclusive':
            for k in ('read','write'):
                v=t.get('cache',{}).get(k)
                if type(v) is not int or v<0:return None
                n+=v
        return n
    def context_advice(self,chief):
        # Read latest completed assistant record; no fabricated token estimate.
        messages=self.pages(self.path(chief)+'/message',{'order':'desc','limit':20})
        m=next((m for m in messages if m.get('type')=='assistant'),None)
        n=self.input(m.get('tokens')) if m else None
        if n is None:return 'UNKNOWN'
        policy=json.loads((Path(__file__).resolve().parents[2]/'.opencode/plugins/thinktank-runtime/policy.json').read_text())['context']
        if n>=policy['capacity']-policy['reserve']:return 'CAPACITY_REVIEW'
        if n>=policy['risk']:return 'RISK_REVIEW'
        w,k,c=policy['profiles']['chief'];return 'COMPACT_AT_BOUNDARY' if n>=c else 'CHECKPOINT_AT_BOUNDARY' if n>=k else 'OBSERVE' if n>=w else 'CONTINUE'
    def boundary(self,state,advice):
        # No unverified compaction or automatic session replacement.
        return False
    def reconcile_child_dispatch(self, chief, before_children, expected_agent='builder'):
        """Chief ECONNRESET reconciliation: inspect real child sessions before deciding whether to adopt, re-dispatch, or pause."""
        before_set = set(before_children or ())
        try:
            current = self.tree([chief])
        except Exception as exc:
            return {
                'state': 'DISPATCH_UNKNOWN',
                'action': 'PAUSE_UNCERTAIN',
                'can_redispatch': False,
                'reason': 'host_query_failed: ' + str(exc)[:200],
            }
        new_children = sorted(current - {chief} - before_set)
        if not new_children:
            return {
                'state': 'DISPATCH_FAILED',
                'action': 'SAFE_TO_REDISPATCH',
                'can_redispatch': True,
                'reason': 'confirmed_no_child_created',
            }
        matched = []
        for s in new_children:
            try:
                info = self.call(self.path(s))
            except Exception as exc:
                return {
                    'state': 'DISPATCH_UNKNOWN',
                    'action': 'PAUSE_UNCERTAIN',
                    'can_redispatch': False,
                    'reason': f'child_inspect_failed({s}): ' + str(exc)[:160],
                }
            if not expected_agent or info.get('agent') == expected_agent:
                matched.append((s, info))
        if len(matched) == 1:
            child_id, info = matched[0]
            outcome = info.get('outcome')
            state = 'COMPLETED' if outcome == 'succeeded' else 'RUNNING'
            return {
                'state': state,
                'action': 'ADOPT_EXISTING',
                'can_redispatch': False,
                'child': child_id,
                'agent': info.get('agent'),
                'outcome': outcome,
            }
        return {
            'state': 'DISPATCH_UNKNOWN',
            'action': 'PAUSE_UNCERTAIN',
            'can_redispatch': False,
            'reason': 'ambiguous_new_children',
            'children': new_children,
        }
    def dispatch(self,packet):
        chief=packet['chief']
        if not chief:
            chief=self.call('/api/session',{'title':'ThinkTank '+packet['goal_id'],'agent':'chief'})['id']
        info=self.call(self.path(chief))
        if info.get('agent')!='chief':raise RuntimeError('Chief not confirmed')
        if self.c.get('task_guard_strict') is True:
            self.bind_session_task(chief,f"{packet['goal_id']}_chief",goal_id=packet['goal_id'],agent='chief')
        self.before={s:self.call(self.path(s)).get('time') for s in self.tree([chief]) if s!=chief}
        # Single retry authority: never auto-retry POST /prompt inside Adapter.
        # On transport disconnect (e.g. ECONNRESET), query real child sessions before deciding.
        try:
            self.call(self.path(chief)+'/prompt',{'text':'Follow approved Goal. Delegate implementation to Builder; return RETHINK if strategy invalid. '+json.dumps(packet,ensure_ascii=False)})
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as exc:
            rec=self.reconcile_child_dispatch(chief,self.before.keys(),expected_agent='builder')
            if rec['action']=='ADOPT_EXISTING':
                child=rec['child']
                return {'chief':chief,'children':[child],'builders':[child] if rec.get('agent')=='builder' else [],'adopted':True,'dispatch_state':rec['state']}
            raise RuntimeError(f"dispatch_transport_error state={rec['state']} action={rec['action']}: {exc}") from exc
        return {'chief':chief,'children':[],'builders':[],'dispatch_state':'DISPATCHED'}
    def wait(self,receipt,remaining):
        end=time.monotonic()+remaining; chief=receipt['chief']
        while time.monotonic()<end:
            ids=self.tree([chief]); active=self.active()
            if not active and self.quiescent(ids):
                info=self.call(self.path(chief)); children=sorted(ids-{chief}); builders=[]
                for s in children:
                    x=self.call(self.path(s))
                    # Only newly created Builder sessions are accepted in this candidate.
                    if s not in self.before and x.get('agent')=='builder' and x.get('outcome')=='succeeded':builders.append(s)
                if info.get('outcome')=='succeeded' and builders:
                    receipt.update(children=children,builders=builders);return 'COMPLETED'
                if info.get('outcome') in ('failed','interrupted'):return 'BLOCKED'
            time.sleep(min(1,max(0,end-time.monotonic())))
        return 'BLOCKED'
    def completed_builders(self,r):
        return bool(r['builders']) and all(self.call(self.path(s)).get('outcome')=='succeeded' and self.call(self.path(s)).get('agent')=='builder' for s in r['builders'])
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None

def create_adapter():
    return Adapter(json.loads(Path(os.environ['THINKTANK_HOST_CONFIG']).read_text()))

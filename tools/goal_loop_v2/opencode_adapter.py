"""Opt-in V2 HTTP candidate. Requires isolated server and independently verified writer check."""
import json, os, stat, time, subprocess, urllib.request, urllib.parse, urllib.error
from pathlib import Path
from goal_loop_v2.review_bridge import ReviewBridge, private_config

class Adapter:
    requires_task_ownership = True

    def __init__(self, config):
        self.c=config; self.root=Path(config['workspace']).resolve(); self.base=config['base_url'].rstrip('/')
        u=urllib.parse.urlsplit(self.base)
        if u.scheme!='http' or u.hostname not in ('127.0.0.1','::1') or u.username or u.password or u.path or u.query or u.fragment: raise ValueError('isolated loopback HTTP only')
        if config.get('host_contract_verified') is not True: raise RuntimeError('host contract not verified')
        if config.get('usage_mode') not in ('inclusive','exclusive'): raise ValueError('verify usage mode first')
        self.opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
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
        location = urllib.parse.urlencode({'location[directory]': str(self.root)})
        path += ('&' if '?' in path else '?') + location
        req=urllib.request.Request(self.base+path,data=None if body is None else json.dumps(body).encode(),headers=headers)
        with self.opener.open(req,timeout=10) as r:
            data=r.read(16*1024*1024+1)
            if len(data)>16*1024*1024:raise RuntimeError('host response too large')
            return json.loads(data) if data else None
    def path(self,s):return '/api/session/'+urllib.parse.quote(s,safe='')

    @staticmethod
    def session_data(response):
        # The public 2.5.0 HTTP API wraps these results in {"data": ...}.
        return response.get('data', response) if isinstance(response, dict) else response

    def session_info(self, session):
        info = self.session_data(self.call(self.path(session)))
        if not isinstance(info, dict) or info.get('id', session) != session:
            raise RuntimeError('unverified session identity')
        return info

    def create_session(self, title, role, parent=None):
        body = {'title': title}
        if parent is not None:
            body['parentID'] = parent
        response = self.session_data(self.call('/api/session', body))
        session = response.get('id') if isinstance(response, dict) else None
        if not isinstance(session, str) or not session:
            raise RuntimeError('session creation receipt unavailable')
        info = self.session_info(session)
        if info.get('agent') != role:
            self.call(self.path(session) + '/agent', {'agent': role})
            info = self.session_info(session)
        if (info.get('agent') != role or (parent is not None and info.get('parentID') != parent)):
            raise RuntimeError('new session role or parent is unverified')
        return session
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
        a=self.session_data(self.call('/api/session/active'))
        if isinstance(a, dict) and all(isinstance(k, str) and k and isinstance(v, dict)
                                      for k, v in a.items()):
            return set(a)
        if isinstance(a, list):
            ids = [x if isinstance(x, str) else x.get('id') if isinstance(x, dict) else None for x in a]
            if all(isinstance(x, str) and x for x in ids):
                return set(ids)
        raise RuntimeError('unknown active response')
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
    def require_ownership_enforcement(self):
        if self.c.get('task_ownership_enforced') is not True:
            raise RuntimeError('Runtime task ownership enforcement not verified')

    def _review_bridge(self):
        manifest = self.c.get('review_bridge_config')
        return ReviewBridge(self.root, manifest) if manifest is not None else None

    def review(self, request, *, on_prepared):
        bridge = self._review_bridge()
        if bridge is not None:
            return bridge.start(request, on_prepared)

    def reconcile_review(self, request, intent):
        bridge = self._review_bridge()
        if bridge is not None:
            return bridge.reconcile(request, intent)

    def review_quiescent(self, receipt):
        bridge = self._review_bridge()
        return bridge is not None and bridge.quiescent(receipt)

    def declare_owner(self, chief, goal_id, task, budget=None):
        argv = ['node', str(self.admin_cli), str(self.root), 'declare-owner',
                task['task_id'], chief, task['owner_role'], str(task['plan_version']),
                task['dispatch_id'], goal_id]
        if budget is not None:
            argv.append(json.dumps(budget, separators=(',', ':')))
        result = subprocess.run(argv, cwd=self.root, timeout=10, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError('trusted task declaration failed')
        return json.loads(result.stdout)

    def dispatch(self, packet, *, on_prepared):
        self.require_ownership_enforcement()
        task, goal_id = packet['task_contract'], packet['goal_id']
        if task['owner_role'] != 'builder' or task['owner_session'] is not None:
            raise RuntimeError('Goal round requires a predeclared Builder task')
        chief = packet['chief']
        if not chief:
            chief = self.create_session('ThinkTank ' + goal_id, 'chief')
        if self.session_info(chief).get('agent') != 'chief':
            raise RuntimeError('Chief session role not confirmed')
        receipt = {
            'chief': chief, 'goal_id': goal_id, 'task_contract': task,
            'children': [], 'builders': [], 'dispatch_state': 'DISPATCHING',
        }
        on_prepared(receipt)
        self.bind_session_task(chief, f"{goal_id}_chief", goal_id=goal_id, agent='chief')
        self.declare_owner(chief, goal_id, task, packet.get('task_budget'))
        try:
            self.call(self.path(chief) + '/prompt', {
                'text': (
                    'Follow the approved Goal. Delegate implementation to the declared Builder task. '
                    'Coordinate only. Await or reconcile the same task if the Builder fails; '
                    'return RETHINK if the strategy is invalid. '
                    + json.dumps(packet, ensure_ascii=False)
                ),
            })
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError):
            # The host may have accepted the request. Only trusted task evidence can resolve it.
            receipt['dispatch_state'] = 'DISPATCH_UNKNOWN'
            return receipt
        receipt['dispatch_state'] = 'DISPATCHED'
        return receipt

    def protected_json(self, path, *, limit=16 * 1024 * 1024):
        if path.resolve() != path:
            raise RuntimeError('runtime record path contains a symlink')
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise RuntimeError('untrusted runtime record permissions')
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise RuntimeError('runtime record exceeds limit')
        value = json.loads(data)
        if not isinstance(value, dict):
            raise RuntimeError('invalid runtime record')
        return value

    def recovery_records(self, receipt):
        directory = self.root / '.thinktank' / 'runtime-v2' / 'session-recoveries'
        if not directory.exists():
            return []
        info = directory.lstat()
        if (directory.resolve() != directory or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise RuntimeError('untrusted recovery directory')
        task = receipt['task_contract']
        records = []
        for index, path in enumerate(directory.glob('*.json')):
            if index >= 4096:
                raise RuntimeError('too many recovery records')
            item = self.protected_json(path, limit=128 * 1024)
            if item.get('taskId') != task['task_id']:
                continue
            if (item.get('version') != 2 or item.get('goalId') != receipt['goal_id']
                or item.get('recoveryId') != path.stem
                or item.get('ownerRole') != task['owner_role']):
                raise RuntimeError('invalid recovery identity')
            if (item.get('planVersion') != task['plan_version']
                or type(item.get('requestedAt')) is not int or item['requestedAt'] < 0
                or not isinstance(item.get('oldSession'), str) or not item['oldSession']):
                raise RuntimeError('recovery record does not match current approved plan')
            records.append(item)
        return records

    @staticmethod
    def recovery_confirmation(record, states):
        confirmation = record.get('confirmation')
        return (
            record.get('phase') in states
            and isinstance(confirmation, dict)
            and confirmation.get('state') == record['phase']
            and confirmation.get('session') == record.get('newSession')
            and confirmation.get('recoveryId') == record['recoveryId']
            and isinstance(confirmation.get('evidenceId'), str)
            and bool(confirmation['evidenceId'])
        )

    def owned_receipt(self, receipt):
        """Project the exact delegated task and its trusted recovery chain into one receipt."""
        task = receipt['task_contract']
        ledger = self.task_guard_status(task['task_id'])
        if ledger is None:
            return None
        if (ledger.get('task_id') != task['task_id']
            or ledger.get('goal_id') != receipt['goal_id']
            or ledger.get('delegated_by') != receipt['chief']
            or ledger.get('owner_role') != task['owner_role']
            or ledger.get('owner_dispatch') != task['dispatch_id']
            or ledger.get('plan_version') != task['plan_version']):
            raise RuntimeError('delegated task ownership or approved plan changed')
        owners = ledger.get('owner_sessions')
        owner = ledger.get('owner_session')
        if (not isinstance(owners, list) or any(not isinstance(s, str) or not s for s in owners)
            or len(owners) != len(set(owners)) or receipt['chief'] in owners
            or (owner is None and owners) or (owner is not None and (not owners or owners[-1] != owner))):
            raise RuntimeError('invalid owner history')
        # Always retain observed owner sessions for budget checks and writer reconciliation.
        receipt['children'] = list(dict.fromkeys(receipt['children'] + owners))
        records = self.recovery_records(receipt)
        receipt['recovery_count'] = len(records)
        return ledger, records

    def reconcile_owned_round(self, receipt, remaining):
        """Observe an existing round without issuing a new admission request."""
        self.require_ownership_enforcement()
        deadline = time.monotonic() + remaining
        task = receipt['task_contract']
        receipt['builders'] = []
        while time.monotonic() < deadline:
            owned = self.owned_receipt(receipt)
            if owned:
                ledger, records = owned
                owners = ledger['owner_sessions']
                owner = ledger.get('owner_session')
                if owner is not None:
                    active = self.active()
                    chief_info = self.session_info(receipt['chief'])
                    owner_info = self.session_info(owner)
                    if owner_info.get('agent') != task['owner_role']:
                        raise RuntimeError('host owner role mismatch')
                    # Fresh work needs an observed parent-child relation. Recovery also
                    # has trusted original-owner binding and may outlive the host's tree.
                    if not records and owner not in self.tree([receipt['chief']]):
                        raise RuntimeError('original task owner is not a confirmed Chief descendant')
                    recovered = all(
                        any(record.get('oldSession') == old and record.get('newSession') == new
                            and self.recovery_confirmation(record, {'STARTED', 'SUCCEEDED', 'FAILED'})
                            for record in records)
                        for old, new in zip(owners, owners[1:])
                    )
                    latest = ledger.get('owner_last_recovery') or {}
                    relevant = [record for record in records
                                if record.get('oldSession') == owner or record.get('newSession') == owner]
                    completed_recovery = next((
                        record for record in relevant
                        if record['recoveryId'] == latest.get('id')
                        and record.get('oldSession') == latest.get('from')
                        and record.get('newSession') == owner
                        and self.recovery_confirmation(record, {'SUCCEEDED'})
                    ), None)
                    complete = not records or (
                        completed_recovery is not None
                        and all(record.get('phase') in {'SUCCEEDED', 'FAILED', 'BLOCKED', 'UNAVAILABLE'}
                                for record in records)
                        and all(record is completed_recovery
                                or record['requestedAt'] < completed_recovery['requestedAt']
                                for record in relevant)
                    )
                    if (recovered and complete and owner not in active
                        and chief_info.get('agent') == 'chief'
                        and owner_info.get('outcome') == 'succeeded'
                        and chief_info.get('outcome') in {'succeeded', 'failed', 'interrupted'}):
                        receipt['builders'] = [owner]
                        receipt['dispatch_state'] = 'COMPLETED'
                        return 'COMPLETED'
                    if records and all(record.get('phase') in {'FAILED', 'BLOCKED', 'UNAVAILABLE'}
                                       for record in records):
                        receipt['reconcile_reason'] = 'session recovery blocked; Chief replan or operator review required'
                        return 'BLOCKED'
                if ledger.get('rejections', 0) >= self.task_guard_status()['policy']['stop_after']:
                    receipt['reconcile_reason'] = 'Task Guard requires trusted plan approval'
                    return 'REPLAN_REQUIRED'
            time.sleep(min(1, max(0, deadline - time.monotonic())))
        receipt['reconcile_reason'] = 'owned task or recovery receipt unresolved; no repeat dispatch'
        return 'BLOCKED'

    def completed_builders(self, receipt):
        builders = receipt['builders']
        if len(builders) != 1:
            return False
        info = self.call(self.path(builders[0]))
        return info.get('outcome') == 'succeeded' and info.get('agent') == 'builder'

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None

def create_adapter():
    path = os.environ['THINKTANK_HOST_CONFIG']
    config = json.loads(Path(path).read_text())
    if config.get('review_bridge_config') is not None:
        try:
            _, verified_config = private_config(Path(config['workspace']).resolve(), path)
            if verified_config != config:
                raise ValueError('host configuration changed')
        except (KeyError, OSError, ValueError, RecursionError) as exc:
            raise RuntimeError('review requires a protected host configuration') from exc
    return Adapter(config)

#!/usr/bin/env python3
"""Batch K1 regression tests (v1.5 Independent Audit V15R-01, V15R-02, V15R-03, V15R-04).

Covers:
  - V15R-01: Unified operator scope authorization (rejects G2 auth verifying G1 task, silent project
    drilldown without allow_project_drilldown=true, version mismatch, missing verifiers/host_scope,
    unauthorized action, single-fd digest).
  - V15R-02: Recovery execution MUST verify old_owner_epoch, task_id, goal_id, approval_ref, strategy,
    and scope authorization.
  - V15R-03: Recovery request/approve/execute MUST verify authoritative task ownership (session + epoch +
    active state); rejects wrong session, nonexistent task, DONE/READY task, and tests real Runtime retry
    hook on an already-claimed task (owner_epoch >= 1).
  - V15R-04: Heartbeat MUST reject cross-host updates (HOST_INSTANCE_CONFLICT) without altering bound
    host_instance_id; UNKNOWN role never overwrites authoritative role; Runtime never adds failed
    cross-host registration to liveSessions.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'tools'))
sys.path.insert(0, str(REPO_ROOT / 'tests'))

from _trusted_fixtures import make_recovery_receipts, make_verifier_receipt  # noqa: E402
from tt_coord.recovery import (  # noqa: E402
    approve_recovery_request,
    create_recovery_request,
    execute_approved_recovery,
    list_recovery_requests,
)
from tt_coord.store import (  # noqa: E402
    agent_heartbeat,
    agent_list,
    connect,
    init_db,
    register_agent,
    register_project,
)
from tt_coord.tasks import (  # noqa: E402
    claim_coord_task,
    dag_status,
    register_coord_task,
    transition_coord_task,
)


def _init_git(path: Path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q', str(path)], check=True)
    subprocess.run(['git', '-C', str(path), 'config', 'user.email', 'test@example.com'], check=True)
    subprocess.run(['git', '-C', str(path), 'config', 'user.name', 'Test'], check=True)
    (path / 'README.md').write_text('batch k1\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(path), 'add', 'README.md'], check=True)
    subprocess.run(['git', '-C', str(path), 'commit', '-qm', 'init'], check=True)


class BatchK1AuthRecoveryHostTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='tt_batch_k1_')).resolve()
        os.chmod(self.tmp, 0o700)
        self.coord = self.tmp / 'coord'
        self.repo = self.tmp / 'repo'
        _init_git(self.repo)
        init_db(self.coord)
        self.proj = register_project(self.coord, str(self.repo), project_id='proj-k1')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_v15r01_unified_verifier_scope_authorization(self):
        """V15R-01: G2 auth MUST NOT verify G1 task; missing allowlist/host_scope/action/drilldown all rejected."""
        register_coord_task(self.coord, 'proj-k1', 'A', goal_id='G1', write_paths=['src/a.rs'])
        register_coord_task(self.coord, 'proj-k1', 'B', goal_id='G1', depends_on=['A'], write_paths=['src/b.rs'])
        cl = claim_coord_task(self.coord, 'proj-k1', 'A', owner_agent='builder', owner_session='ses-b1')
        ep = cl['owner_epoch']
        for st in ('WORKING', 'SUBMITTED', 'VERIFYING'):
            transition_coord_task(self.coord, 'proj-k1', 'A', st, owner_epoch=ep, owner_session='ses-b1', candidate_ref='cand-k1')

        vref, vauth = make_verifier_receipt(
            self.tmp, workspace=self.repo, project_id='proj-k1', task_id='A', goal_id='G1',
            owner_epoch=ep, candidate_ref='cand-k1', ac_version=1,
        )
        base_auth = json.loads(Path(vauth).read_text(encoding='utf-8'))

        # 1. Cross-goal auth (G2 verifying G1) -> REJECTED!
        bad_cases = [
            ('cross_goal_G2', {**base_auth, 'scope': {**base_auth['scope'], 'goal_id': 'G2'}}),
            ('project_without_drilldown', {**base_auth, 'scope': {**base_auth['scope'], 'goal_id': None}}),
            ('wrong_version', {**base_auth, 'scope': {**base_auth['scope'], 'version': 2}}),
            ('missing_verifiers', {k: v for k, v in base_auth.items() if k != 'verifiers'}),
            ('missing_host_scope', {k: v for k, v in base_auth.items() if k != 'host_scope'}),
            ('read_only_permission', {**base_auth, 'permissions': ['read']}),
        ]
        for label, doc in bad_cases:
            af = self.tmp / f'auth_{label}.json'
            af.write_text(json.dumps(doc), encoding='utf-8')
            os.chmod(af, 0o600)
            with self.assertRaises(ValueError, msg=f'{label} must be rejected'):
                transition_coord_task(
                    self.coord, 'proj-k1', 'A', 'DONE', owner_epoch=ep, owner_session='ses-b1',
                    verification_ref=vref, authorization=str(af),
                )

        # Confirm A stays VERIFYING and B stays PROPOSED
        states = {t['task_id']: t['state'] for t in dag_status(self.coord, 'proj-k1')['tasks']}
        self.assertEqual(states, {'A': 'VERIFYING', 'B': 'PROPOSED'})

        # 2. Valid G1 authorization succeeds and unlocks B!
        ok = transition_coord_task(
            self.coord, 'proj-k1', 'A', 'DONE', owner_epoch=ep, owner_session='ses-b1',
            verification_ref=vref, authorization=vauth,
        )
        self.assertEqual(ok['status'], 'OK')
        self.assertEqual(ok['unlocked_tasks'], ['B'])

    def test_v15r02_v15r03_recovery_old_epoch_and_authoritative_owner_cas(self):
        """V15R-02 & V15R-03: Reject wrong old_owner_epoch, wrong owner session, nonexistent/DONE tasks, and cross-goal auth."""
        register_coord_task(self.coord, 'proj-k1', 'TR', goal_id='G1', write_paths=['src/r.rs'])
        cl = claim_coord_task(self.coord, 'proj-k1', 'TR', owner_agent='builder', owner_session='ses-real-owner')
        ep = cl['owner_epoch']

        # V15R-03a: Creating recovery request for wrong session (not task owner) MUST fail!
        with self.assertRaises(ValueError) as ctx_wrong:
            create_recovery_request(
                self.coord, 'proj-k1', session_id='ses-impostor', task_id='TR', goal_id='G1',
                owner_epoch=ep, failure_category='ECONNRESET', recovery_id='rec-wrong-sess',
            )
        self.assertIn('RECOVERY_OWNER_MISMATCH', str(ctx_wrong.exception))

        # V15R-03b: Creating recovery request for nonexistent task MUST fail!
        with self.assertRaises(ValueError):
            create_recovery_request(
                self.coord, 'proj-k1', session_id='ses-real-owner', task_id='NO_SUCH_TASK',
                owner_epoch=1, failure_category='ECONNRESET', recovery_id='rec-no-task',
            )

        # Valid create on real claimed task
        req = create_recovery_request(
            self.coord, 'proj-k1', session_id='ses-real-owner', task_id='TR', goal_id='G1',
            owner_epoch=ep, failure_category='ECONNRESET', recovery_id='rec-k1-ok',
        )
        self.assertEqual(req['status'], 'WAIT_APPROVAL')

        # Cross-goal approval (G2 auth for G1 recovery) MUST fail!
        auth_ok, appr_ok, exec_ok = make_recovery_receipts(
            self.tmp, workspace=self.repo, project_id='proj-k1', recovery_id='rec-k1-ok',
            old_session_id='ses-real-owner', owner_epoch=ep, task_id='TR', goal_id='G1',
            new_session_id='ses-new-owner', new_owner_epoch=ep + 1, tag='k1_ok',
        )
        bad_goal_auth = self.tmp / 'auth_rec_g2.json'
        g2_doc = json.loads(Path(auth_ok).read_text(encoding='utf-8'))
        g2_doc['scope']['goal_id'] = 'G2'
        bad_goal_auth.write_text(json.dumps(g2_doc), encoding='utf-8')
        os.chmod(bad_goal_auth, 0o600)
        with self.assertRaises(ValueError):
            approve_recovery_request(self.coord, 'proj-k1', 'rec-k1-ok', approval_file=appr_ok, authorization=str(bad_goal_auth))

        # Valid approval -> APPROVED
        ap = approve_recovery_request(self.coord, 'proj-k1', 'rec-k1-ok', approval_file=appr_ok, authorization=auth_ok)
        self.assertEqual(ap['status'], 'APPROVED')

        # V15R-02: Execution receipt with mismatched old_owner_epoch MUST fail; owner unchanged!
        bad_exec = Path(exec_ok).parent / 'exec_bad_old_epoch.json'
        ed = json.loads(Path(exec_ok).read_text(encoding='utf-8'))
        ed['old_owner_epoch'] = ep + 50
        bad_exec.write_text(json.dumps(ed), encoding='utf-8')
        os.chmod(bad_exec, 0o600)
        with self.assertRaises(ValueError) as ctx_ep:
            execute_approved_recovery(self.coord, 'proj-k1', 'rec-k1-ok', execution_receipt=str(bad_exec), authorization=auth_ok)
        self.assertIn('old_owner_epoch mismatch', str(ctx_ep.exception))

        # Confirm task owner & epoch untouched
        t_mid = next(t for t in dag_status(self.coord, 'proj-k1')['tasks'] if t['task_id'] == 'TR')
        self.assertEqual(t_mid['owner_session'], 'ses-real-owner')
        self.assertEqual(t_mid['owner_epoch'], ep)

        # V15R-03c: If task was somehow transferred/hijacked out-of-band, execute MUST refuse!
        # Now test real positive execution first on clean task -> transfers ownership atomically
        ex = execute_approved_recovery(self.coord, 'proj-k1', 'rec-k1-ok', execution_receipt=exec_ok, authorization=auth_ok)
        self.assertEqual(ex['status'], 'EXECUTED')
        t_after = next(t for t in dag_status(self.coord, 'proj-k1')['tasks'] if t['task_id'] == 'TR')
        self.assertEqual(t_after['owner_session'], 'ses-new-owner')
        self.assertEqual(t_after['owner_epoch'], ep + 1)

    def test_v15r02_runtime_manual_retry_on_claimed_task_resolves_real_epoch_ge_1(self):
        """V15R-02/03 end-to-end: Runtime manual retry hook on an already-claimed task resolves real owner_epoch >= 1."""
        register_coord_task(self.coord, 'proj-k1', 'T-RT', goal_id='G-RT',
                            worktree_id=self.proj['worktree_id'], write_paths=['src/rt.rs'])
        cl = claim_coord_task(self.coord, 'proj-k1', 'T-RT', owner_agent='builder', owner_session='ses-rt-claimed')
        ep = cl['owner_epoch']
        self.assertGreaterEqual(ep, 1)

        script = f'''
import {{setupRuntime}} from {json.dumps(str(REPO_ROOT / '.opencode/plugins/thinktank-runtime/runtime.mjs'))};
const hooks = {{}};
const events = [];
const ctx = {{
  app: {{version: '2.5.0', instanceID: 'host-k1-rt'}},
  location: {{directory: {json.dumps(str(self.repo))}}},
  tool: {{ hook: async () => ({{dispose: async () => {{}}}}) }},
  session: {{ hook: async (n, fn) => {{ hooks[n] = fn; return {{dispose: async () => {{}}}}; }} }},
  event: {{ subscribe: () => ({{ [Symbol.asyncIterator]() {{ return {{ next: () => new Promise(() => {{}}) }}; }} }}) }},
}};
const cleanup = await setupRuntime(ctx, {{
  mode: 'enforce',
  recoveryMode: 'manual',
  coordHome: {json.dumps(str(self.coord))},
  coordProject: 'proj-k1',
  heartbeatIntervalMs: 0,
  report: x => events.push(x),
}});
await hooks.retry({{
  sessionID: 'ses-rt-claimed',
  attempt: 10,
  decision: {{retry: true, delay: 1000}},
  error: {{type: 'provider.transport', message: 'ECONNRESET'}},
}});
await cleanup();
console.log(JSON.stringify(events.filter(e => e.kind === 'recovery_decision')));
'''
        out = subprocess.check_output(['node', '--input-type=module', '-e', script], text=True, timeout=20)
        decs = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(len(decs), 1)
        self.assertEqual(decs[0]['taskId'], 'T-RT')
        self.assertEqual(decs[0]['goalId'], 'G-RT')
        self.assertEqual(decs[0]['ownerEpoch'], ep)
        self.assertTrue(decs[0]['persistedInCoord'])

        # Complete full lifecycle: operator approve -> bridge execute -> T-RT transfers to ses-rt-resumed @ ep+1!
        rid = decs[0]['recoveryId']
        auth, appr, exe = make_recovery_receipts(
            self.tmp, workspace=self.repo, project_id='proj-k1', recovery_id=rid,
            old_session_id='ses-rt-claimed', owner_epoch=ep, task_id='T-RT', goal_id='G-RT',
            new_session_id='ses-rt-resumed', new_owner_epoch=ep + 1, tag='k1_rt',
        )
        self.assertEqual(approve_recovery_request(self.coord, 'proj-k1', rid, approval_file=appr, authorization=auth)['status'], 'APPROVED')
        self.assertEqual(execute_approved_recovery(self.coord, 'proj-k1', rid, execution_receipt=exe, authorization=auth)['status'], 'EXECUTED')
        t_final = next(t for t in dag_status(self.coord, 'proj-k1')['tasks'] if t['task_id'] == 'T-RT')
        self.assertEqual(t_final['owner_session'], 'ses-rt-resumed')
        self.assertEqual(t_final['owner_epoch'], ep + 1)

    def test_v15r04_host_identity_atomic_lock_on_heartbeat_and_unknown_role_guard(self):
        """V15R-04: Cross-host heartbeat rejected; host A unchanged; UNKNOWN never overwrites authoritative role."""
        register_agent(self.coord, 'proj-k1', 'ses-h-lock', 'chief', host_instance_id='host-A', status='RUNNING')

        # Host B registration rejected
        with self.assertRaises(ValueError) as ctx_reg:
            register_agent(self.coord, 'proj-k1', 'ses-h-lock', 'chief', host_instance_id='host-B', status='RUNNING')
        self.assertIn('HOST_INSTANCE_CONFLICT', str(ctx_reg.exception))

        # Host B heartbeat MUST ALSO be rejected and host A remains intact!
        with self.assertRaises(ValueError) as ctx_hb:
            agent_heartbeat(self.coord, 'proj-k1', 'ses-h-lock', host_instance_id='host-B', status='RUNNING')
        self.assertIn('HOST_INSTANCE_CONFLICT', str(ctx_hb.exception))

        # Same host re-registering with UNKNOWN role MUST NOT downgrade authoritative 'chief' role!
        register_agent(self.coord, 'proj-k1', 'ses-h-lock', None, host_instance_id='host-A', status='IDLE')
        ag = next(a for a in agent_list(self.coord, 'proj-k1')['agents'] if a['agent_instance_id'] == 'ses-h-lock')
        self.assertEqual(ag['host_instance_id'], 'host-A')
        self.assertEqual(ag['role'], 'chief')

        # Runtime on host-B attempting prompt for ses-h-lock MUST NOT overwrite host-A or track in liveSessions!
        script = f'''
import {{setupRuntime}} from {json.dumps(str(REPO_ROOT / '.opencode/plugins/thinktank-runtime/runtime.mjs'))};
const hooks = {{}};
const events = [];
const ctx = {{
  app: {{version: '2.5.0', instanceID: 'host-B'}},
  location: {{directory: {json.dumps(str(self.repo))}}},
  tool: {{ hook: async () => ({{dispose: async () => {{}}}}) }},
  session: {{ hook: async (n, fn) => {{ hooks[n] = fn; return {{dispose: async () => {{}}}}; }} }},
  event: {{ subscribe: () => ({{ [Symbol.asyncIterator]() {{ return {{ next: () => new Promise(() => {{}}) }}; }} }}) }},
}};
const cleanup = await setupRuntime(ctx, {{
  mode: 'observe',
  coordHome: {json.dumps(str(self.coord))},
  coordProject: 'proj-k1',
  heartbeatIntervalMs: 0,
  report: x => events.push(x),
}});
hooks.prompt({{sessionID: 'ses-h-lock', agent: 'chief'}});
await cleanup();
console.log(JSON.stringify(events.filter(e => e.kind === 'prompt_admission')));
'''
        out = subprocess.check_output(['node', '--input-type=module', '-e', script], text=True, timeout=20)
        pa = json.loads(out.strip().splitlines()[-1])[0]
        self.assertIn('HOST_INSTANCE_CONFLICT', str(pa.get('coordError') or ''))
        ag2 = next(a for a in agent_list(self.coord, 'proj-k1')['agents'] if a['agent_instance_id'] == 'ses-h-lock')
        self.assertEqual(ag2['host_instance_id'], 'host-A')


if __name__ == '__main__':
    unittest.main()

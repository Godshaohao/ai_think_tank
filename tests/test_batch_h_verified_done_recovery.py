#!/usr/bin/env python3
"""Batch H integration & security-boundary tests (CL-02, CL-03, H01-H07).

Verifies:
  - H01/H02: Operator-authorized Verifier & Cargo v2 receipts for DONE; zero acceptance of plain arbitrary JSON,
    missing fields, caller candidate overwrite, symlinks, cross-project/task, or receipt reuse.
  - H03-H07: Recovery approval (WAIT_APPROVAL -> APPROVED) strictly separated from verified bridge execution
    (APPROVED -> EXECUTED), plus live Runtime V2 manual-mode persistence visible in Monitor Chief panel.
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
from tt_coord.importer import import_build_receipt  # noqa: E402
from tt_coord.recovery import (  # noqa: E402
    approve_recovery_request,
    create_recovery_request,
    execute_approved_recovery,
    list_recovery_requests,
    reject_recovery_request,
)
from tt_coord.store import connect, init_db, register_agent, register_project  # noqa: E402
from tt_coord.tasks import (  # noqa: E402
    claim_coord_task,
    dag_status,
    register_coord_task,
    transition_coord_task,
)
from tt_coord.tui_view import build_panel_snapshot  # noqa: E402


def _init_git_repo(path: Path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q', str(path)], check=True)
    subprocess.run(['git', '-C', str(path), 'config', 'user.email', 'test@example.com'], check=True)
    subprocess.run(['git', '-C', str(path), 'config', 'user.name', 'Test'], check=True)
    (path / 'README.md').write_text('batch h repo\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(path), 'add', 'README.md'], check=True)
    subprocess.run(['git', '-C', str(path), 'commit', '-qm', 'init'], check=True)


class BatchHVerifiedDoneAndRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='tt_batch_h_')).resolve()
        os.chmod(self.tmp, 0o700)
        self.coord = self.tmp / 'coord'
        self.repo = self.tmp / 'repo'
        _init_git_repo(self.repo)
        init_db(self.coord)
        register_project(self.coord, str(self.repo), project_id='proj-h')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _setup_verifying_pair(self, task_a='A', task_b='B', goal_id='G1', cand='commit-aaa'):
        register_coord_task(self.coord, 'proj-h', task_a, goal_id=goal_id, write_paths=['src/a.rs'])
        register_coord_task(self.coord, 'proj-h', task_b, goal_id=goal_id, depends_on=[task_a], write_paths=['src/b.rs'])
        c = claim_coord_task(self.coord, 'proj-h', task_a, owner_agent='builder', owner_session='ses-builder')
        ep = c['owner_epoch']
        transition_coord_task(self.coord, 'proj-h', task_a, 'WORKING', owner_epoch=ep, owner_session='ses-builder')
        transition_coord_task(self.coord, 'proj-h', task_a, 'SUBMITTED', owner_epoch=ep, owner_session='ses-builder', candidate_ref=cand)
        transition_coord_task(self.coord, 'proj-h', task_a, 'VERIFYING', owner_epoch=ep, owner_session='ses-builder')
        return ep

    def test_h01_reject_all_untrusted_forged_incomplete_and_reused_done_receipts(self):
        """H01: Every untrusted/missing-field/forged/symlink/reused receipt MUST keep A=VERIFYING and B=PROPOSED."""
        ep = self._setup_verifying_pair()
        good_rec, good_auth = make_verifier_receipt(
            self.tmp, workspace=self.repo, project_id='proj-h', task_id='A',
            goal_id='G1', owner_epoch=ep, candidate_ref='commit-aaa', ac_version=1,
            verifier_session='ses-ver-trusted',
        )
        vdir = Path(good_rec).parent

        # 1. Plain arbitrary JSON outside operator verifier_dir (CL-02 exact repro!)
        plain = self.tmp / 'plain_untrusted.json'
        plain.write_text(json.dumps({
            'receipt_type': 'verifier_acceptance', 'verdict': 'PASS',
            'project_id': 'proj-h', 'task_id': 'A',
            'verifier_role': 'verifier', 'verifier_session': 'ses-unregistered',
        }), encoding='utf-8')
        os.chmod(plain, 0o600)
        with self.assertRaises(ValueError):
            transition_coord_task(self.coord, 'proj-h', 'A', 'DONE', owner_epoch=ep,
                                  owner_session='ses-builder', verification_ref=str(plain))

        # 2. Valid receipt file without operator authorization
        with self.assertRaises(ValueError):
            transition_coord_task(self.coord, 'proj-h', 'A', 'DONE', owner_epoch=ep,
                                  owner_session='ses-builder', verification_ref=good_rec)

        # 3. Receipt inside candidate workspace (untrusted!)
        ws_rec = self.repo / 'ws_receipt.json'
        ws_rec.write_text(Path(good_rec).read_text(encoding='utf-8'), encoding='utf-8')
        os.chmod(ws_rec, 0o600)
        with self.assertRaises(ValueError):
            transition_coord_task(self.coord, 'proj-h', 'A', 'DONE', owner_epoch=ep,
                                  owner_session='ses-builder', verification_ref=str(ws_rec),
                                  authorization=good_auth)

        # 4. Symlink inside verifier_dir pointing to real receipt
        sym = vdir / 'symlink_receipt.json'
        sym.symlink_to(good_rec)
        with self.assertRaises(ValueError):
            transition_coord_task(self.coord, 'proj-h', 'A', 'DONE', owner_epoch=ep,
                                  owner_session='ses-builder', verification_ref=str(sym),
                                  authorization=good_auth)

        # 5. Mutations inside protected verifier_dir: missing goal_id, missing owner_epoch, missing candidate_ref,
        #    missing ac_version, missing evidence_digest, self-verification, fake role, unauthorized verifier
        base_doc = json.loads(Path(good_rec).read_text(encoding='utf-8'))
        bad_variants = [
            ('no_goal', {**base_doc, 'goal_id': None}),
            ('no_epoch', {k: v for k, v in base_doc.items() if k != 'owner_epoch'}),
            ('stale_epoch', {**base_doc, 'owner_epoch': ep + 9}),
            ('no_cand', {k: v for k, v in base_doc.items() if k != 'candidate_ref'}),
            ('wrong_cand', {**base_doc, 'candidate_ref': 'commit-other'}),
            ('no_ac', {k: v for k, v in base_doc.items() if k != 'ac_version'}),
            ('wrong_ac', {**base_doc, 'ac_version': 99}),
            ('no_digest', {k: v for k, v in base_doc.items() if k != 'evidence_digest'}),
            ('self_verify', {**base_doc, 'verifier_session': 'ses-builder'}),
            ('fake_role', {**base_doc, 'verifier_role': 'builder'}),
            ('unauth_verifier', {**base_doc, 'verifier_session': 'ses-random-verifier'}),
            ('wrong_task', {**base_doc, 'task_id': 'OTHER'}),
            ('wrong_proj', {**base_doc, 'project_id': 'proj-other'}),
            ('fail_verdict', {**base_doc, 'verdict': 'FAIL'}),
        ]
        for label, doc in bad_variants:
            bad_p = vdir / f'bad_{label}.json'
            bad_p.write_text(json.dumps(doc), encoding='utf-8')
            os.chmod(bad_p, 0o600)
            with self.assertRaises(ValueError, msg=f'variant {label} should have been rejected'):
                transition_coord_task(
                    self.coord, 'proj-h', 'A', 'DONE', owner_epoch=ep, owner_session='ses-builder',
                    verification_ref=str(bad_p), authorization=good_auth,
                )

        # 6. Registered non-verifier agent masquerading as verifier
        register_agent(self.coord, 'proj-h', 'ses-ver-trusted', 'builder')
        with self.assertRaises(ValueError):
            transition_coord_task(
                self.coord, 'proj-h', 'A', 'DONE', owner_epoch=ep, owner_session='ses-builder',
                verification_ref=good_rec, authorization=good_auth,
            )

        # 7. Caller trying to replace already-pinned candidate_ref MUST fail!
        with self.assertRaises(ValueError):
            transition_coord_task(
                self.coord, 'proj-h', 'A', 'DONE', owner_epoch=ep, owner_session='ses-builder',
                verification_ref=good_rec, candidate_ref='commit-forged', authorization=good_auth,
            )

        # Confirm A is STILL VERIFYING and B is STILL PROPOSED!
        states = {t['task_id']: t['state'] for t in dag_status(self.coord, 'proj-h')['tasks']}
        self.assertEqual(states, {'A': 'VERIFYING', 'B': 'PROPOSED'})

    def test_h02_trusted_verifier_and_cargo_v2_positive_and_no_reuse(self):
        """H02: Valid operator-authorized Verifier & Cargo v2 receipts succeed once; replay is idempotent; reuse rejected."""
        ep = self._setup_verifying_pair(task_a='A2', task_b='B2', goal_id='G2', cand='commit-222')
        register_agent(self.coord, 'proj-h', 'ses-ver-ok', 'verifier')
        good_rec, good_auth = make_verifier_receipt(
            self.tmp, workspace=self.repo, project_id='proj-h', task_id='A2',
            goal_id='G2', owner_epoch=ep, candidate_ref='commit-222', ac_version=1,
            verifier_session='ses-ver-ok',
        )

        # Positive path unlocks B2 once
        d1 = transition_coord_task(
            self.coord, 'proj-h', 'A2', 'DONE', owner_epoch=ep, owner_session='ses-builder',
            verification_ref=good_rec, authorization=good_auth,
        )
        self.assertEqual(d1['status'], 'OK')
        self.assertEqual(d1['unlocked_tasks'], ['B2'])

        # Idempotent replay
        d2 = transition_coord_task(
            self.coord, 'proj-h', 'A2', 'DONE', owner_epoch=ep, owner_session='ses-builder',
            verification_ref=good_rec, authorization=good_auth,
        )
        self.assertEqual(d2['status'], 'ALREADY_DONE_IDEMPOTENT')
        self.assertEqual(d2['unlocked_tasks'], [])

        # Cargo v2 build receipt positive path on B2
        cb = claim_coord_task(self.coord, 'proj-h', 'B2', owner_agent='builder', owner_session='ses-builder-2')
        ep_b = cb['owner_epoch']
        transition_coord_task(self.coord, 'proj-h', 'B2', 'WORKING', owner_epoch=ep_b, owner_session='ses-builder-2')
        transition_coord_task(self.coord, 'proj-h', 'B2', 'SUBMITTED', owner_epoch=ep_b, owner_session='ses-builder-2', candidate_ref='sha-cargo-v2')
        transition_coord_task(self.coord, 'proj-h', 'B2', 'VERIFYING', owner_epoch=ep_b, owner_session='ses-builder-2')

        # Reusing A2's Verifier receipt on B2 MUST fail!
        with self.assertRaises(ValueError):
            transition_coord_task(
                self.coord, 'proj-h', 'B2', 'DONE', owner_epoch=ep_b, owner_session='ses-builder-2',
                verification_ref=good_rec, authorization=good_auth,
            )

        from tt_coord.store import register_source
        cargo_root = self.tmp / 'cargo_receipts'
        cargo_root.mkdir(mode=0o700)
        cargo_file = cargo_root / 'cargo_v2.json'
        cargo_file.write_text(json.dumps({
            'schema_version': 2,
            'run_id': 'rcpt-b2-ok',
            'task': 'B2',
            'commit': 'sha-cargo-v2',
            'candidate_fingerprint': 'sha-cargo-v2',
            'execution_status': 'PASS',
            'candidate_status': 'MATCH',
            'evidence_status': 'VERIFIED',
            'acceptance_eligible': True,
        }), encoding='utf-8')
        os.chmod(cargo_file, 0o600)
        src_res = register_source(self.coord, 'proj-h', str(cargo_root), 'build_receipt_root')
        import_build_receipt(self.coord, 'proj-h', str(cargo_file), source_id=src_res['source']['source_id'])

        db_done = transition_coord_task(
            self.coord, 'proj-h', 'B2', 'DONE', owner_epoch=ep_b, owner_session='ses-builder-2',
            verification_ref='build_receipt:rcpt-b2-ok',
        )
        self.assertEqual(db_done['status'], 'OK')
        self.assertEqual(db_done['verification']['kind'], 'cargo_v2_receipt')

    def test_h03_h04_h05_h06_recovery_approval_separated_from_verified_bridge_execution(self):
        """H03-H06: Approval != Execution; reject forged/bare/stale/active-writer; bind new epoch ONLY on verified bridge receipt."""
        register_coord_task(self.coord, 'proj-h', 'T-REC', goal_id='G-REC', write_paths=['src/r.rs'])
        cl = claim_coord_task(self.coord, 'proj-h', 'T-REC', owner_agent='builder', owner_session='ses-dead')
        ep = cl['owner_epoch']

        rec = create_recovery_request(
            self.coord, 'proj-h', session_id='ses-dead', task_id='T-REC', goal_id='G-REC',
            owner_epoch=ep, failure_category='PROVIDER_TRANSPORT_ERROR',
            recovery_mode='manual', recovery_id='rec-h-1',
        )
        self.assertEqual(rec['status'], 'WAIT_APPROVAL')

        # H04: Idempotent duplicate create returns same request without duplicating
        rec_dup = create_recovery_request(
            self.coord, 'proj-h', session_id='ses-dead', task_id='T-REC', goal_id='G-REC',
            owner_epoch=ep, failure_category='PROVIDER_TRANSPORT_ERROR',
            recovery_mode='manual', recovery_id='rec-h-1',
        )
        self.assertEqual(rec_dup['status'], 'IDEMPOTENT_REPLAY')

        # H03: Bare string approval_ref + fake new_session_id MUST BE REJECTED (CL-03 exact repro!)
        with self.assertRaises(ValueError):
            approve_recovery_request(
                self.coord, 'proj-h', 'rec-h-1', approval_ref='fake', approver='fake',
                new_session_id='ses-fake',
            )
        with self.assertRaises(ValueError):
            approve_recovery_request(
                self.coord, 'proj-h', 'rec-h-1', approval_ref='fake', approver='fake',
            )

        # H03: Valid operator approval transitions WAIT_APPROVAL -> APPROVED ONLY (NEVER EXECUTED!)
        auth, appr_file, exec_file = make_recovery_receipts(
            self.tmp, workspace=self.repo, project_id='proj-h', recovery_id='rec-h-1',
            old_session_id='ses-dead', owner_epoch=ep, task_id='T-REC', goal_id='G-REC',
            new_session_id='ses-new-alive', new_owner_epoch=ep + 1, tag='h03',
        )
        ap = approve_recovery_request(
            self.coord, 'proj-h', 'rec-h-1', approval_file=appr_file, authorization=auth,
        )
        self.assertEqual(ap['status'], 'APPROVED')
        self.assertIsNone(ap['recovery']['new_session_id'])

        # H05: Execution while old writer still active or fencing not enforced MUST BE REJECTED; stays APPROVED!
        auth_act, _, exec_active_writer = make_recovery_receipts(
            self.tmp, workspace=self.repo, project_id='proj-h', recovery_id='rec-h-1',
            old_session_id='ses-dead', owner_epoch=ep, task_id='T-REC', goal_id='G-REC',
            new_session_id='ses-new-alive', new_owner_epoch=ep + 1,
            old_writer_stopped=False, tag='h05_active',
        )
        with self.assertRaises(ValueError) as ctx_act:
            execute_approved_recovery(
                self.coord, 'proj-h', 'rec-h-1', execution_receipt=exec_active_writer, authorization=auth_act,
            )
        self.assertIn('OLD_WRITER_STILL_ACTIVE', str(ctx_act.exception))

        auth_unf, _, exec_no_fence = make_recovery_receipts(
            self.tmp, workspace=self.repo, project_id='proj-h', recovery_id='rec-h-1',
            old_session_id='ses-dead', owner_epoch=ep, task_id='T-REC', goal_id='G-REC',
            new_session_id='ses-new-alive', new_owner_epoch=ep + 1,
            fencing_enforced=False, tag='h05_nofence',
        )
        with self.assertRaises(ValueError) as ctx_f:
            execute_approved_recovery(
                self.coord, 'proj-h', 'rec-h-1', execution_receipt=exec_no_fence, authorization=auth_unf,
            )
        self.assertIn('FENCING_NOT_ENFORCED', str(ctx_f.exception))

        # H06: Verified bridge execution receipt transitions APPROVED -> EXECUTED and binds new session/epoch to coord_tasks!
        ex = execute_approved_recovery(
            self.coord, 'proj-h', 'rec-h-1', execution_receipt=exec_file, authorization=auth,
        )
        self.assertEqual(ex['status'], 'EXECUTED')
        self.assertTrue(ex['task_bound'])
        self.assertEqual(ex['recovery']['new_session_id'], 'ses-new-alive')
        self.assertEqual(ex['recovery']['owner_epoch'], ep + 1)

        # Verify coord_tasks now holds new_session_id + new_owner_epoch (old writer fenced!)
        t_state = next(t for t in dag_status(self.coord, 'proj-h')['tasks'] if t['task_id'] == 'T-REC')
        self.assertEqual(t_state['owner_session'], 'ses-new-alive')
        self.assertEqual(t_state['owner_epoch'], ep + 1)

        # H04: Replaying same execution receipt is idempotent
        ex_dup = execute_approved_recovery(
            self.coord, 'proj-h', 'rec-h-1', execution_receipt=exec_file, authorization=auth,
        )
        self.assertEqual(ex_dup['status'], 'IDEMPOTENT_REPLAY')

        # H03: Rejected recovery cannot be approved or executed
        create_recovery_request(
            self.coord, 'proj-h', session_id='ses-rej', failure_category='TIMEOUT',
            recovery_mode='manual', recovery_id='rec-h-rej', owner_epoch=1,
        )
        reject_recovery_request(self.coord, 'proj-h', 'rec-h-rej', approver='human-owner', reason='superseded')
        auth_r, appr_r, exec_r = make_recovery_receipts(
            self.tmp, workspace=self.repo, project_id='proj-h', recovery_id='rec-h-rej',
            old_session_id='ses-rej', owner_epoch=1, tag='h03_rej',
        )
        with self.assertRaises(ValueError):
            approve_recovery_request(self.coord, 'proj-h', 'rec-h-rej', approval_file=appr_r, authorization=auth_r)
        with self.assertRaises(ValueError):
            execute_approved_recovery(self.coord, 'proj-h', 'rec-h-rej', execution_receipt=exec_r, authorization=auth_r)

    def test_h07_runtime_manual_recovery_persists_wait_approval_visible_in_monitor_panel(self):
        """H07: Production Runtime V2 retry exhaustion in manual mode persists WAIT_APPROVAL in SQLite visible in Monitor panel."""
        script = f'''
import {{setupRuntime}} from {json.dumps(str(REPO_ROOT / '.opencode/plugins/thinktank-runtime/runtime.mjs'))};
const hooks = {{}};
const events = [];
const ctx = {{
  app: {{version: '2.5.0', instanceID: 'host-h07'}},
  location: {{directory: {json.dumps(str(self.repo))}}},
  tool: {{ hook: async () => ({{dispose: async () => {{}}}}) }},
  session: {{
    hook: async (name, fn) => {{ hooks[name] = fn; return {{dispose: async () => {{}}}}; }},
  }},
  event: {{
    subscribe: () => ({{ [Symbol.asyncIterator]() {{ return {{ next: () => new Promise(() => {{}}) }}; }} }}),
  }},
}};
const cleanup = await setupRuntime(ctx, {{
  mode: 'enforce',
  recoveryMode: 'manual',
  coordHome: {json.dumps(str(self.coord))},
  coordProject: 'proj-h',
  report: x => events.push(x),
}});
// Simulate retry exhaustion on transient transport error (attempt > max_retries)
const retryEv = {{
  sessionID: 'ses-h07-builder',
  attempt: 10,
  decision: {{retry: true, delay: 1000}},
  error: {{type: 'provider.transport', message: 'ECONNRESET'}},
}};
await hooks.retry(retryEv);
await hooks.retry(retryEv);  // duplicate exhaustion -> idempotent replay!
await cleanup();
console.log(JSON.stringify(events.filter(e => e.kind === 'recovery_decision')));
'''
        out = subprocess.check_output(['node', '--input-type=module', '-e', script], text=True, timeout=20)
        dec_events = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(len(dec_events), 2, dec_events)
        self.assertTrue(dec_events[0]['persistedInCoord'])
        self.assertEqual(dec_events[0]['durableStatus'], 'WAIT_APPROVAL')
        self.assertEqual(dec_events[1]['durableStatus'], 'IDEMPOTENT_REPLAY')

        # SQLite has exactly 1 durable WAIT_APPROVAL row
        pending = list_recovery_requests(self.coord, 'proj-h', status='WAIT_APPROVAL')['requests']
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]['session_id'], 'ses-h07-builder')

        # Monitor Chief panel shows pending_recovery_requests == 1 and ATTENTION_REQUIRED!
        snap = build_panel_snapshot(self.coord, 'proj-h')
        self.assertEqual(snap['status'], 'ATTENTION_REQUIRED')
        self.assertEqual(snap['views']['runtime_storage']['pending_recovery_requests'], 1)


if __name__ == '__main__':
    unittest.main()

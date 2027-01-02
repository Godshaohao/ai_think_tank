"""v1.6.1 Production Closure tests (Batches A, B, D, E, F):
- Batch A: Scope derivation & anti-escalation (cross-goal G10+goal_id=G1, project-wide under goal-restricted policy,
  omitted worktree_id under worktree-restricted policy, read-only authorization file, evaluate_decision_route parity)
- Batch B: Full DE verification chain (nonexistent dispatch_receipt_id, fake/nonexistent evidence_refs,
  fabricated decider_role_revision=999, exited decider_session, wrong caller_session, real chain activation)
- Batch D: Mailbox handler_epoch fencing across claim-handler, respond_task_request & ack_message (stale epoch 1 rejected
  after epoch 2 takeover; unclaimed member message rejected)
- Batch E: Controlled shell-free MCP `coord_policy_decision_submit` (exposed ONLY to decision-expert, rejects non-DE,
  runs full Batch A/B/F verification, activates POLICY_AUTHORIZED & notifies Chiefs, human override supersedes)
- Batch F: Behavioral 3-axis policy differences (`consultative` vs `delegated` vs `autonomous`, `conservative` vs `aggressive`,
  `performance` vs `stability` evidence gates + Context Pack behavioral_requirements)
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'tools'))
sys.path.insert(0, str(REPO_ROOT / 'tests'))

from goal_loop_v2.review_records import AUTHORIZATION_ENV, verify_policy_authorized_decision_record
from _trusted_fixtures import make_trusted_approval
from test_v16_batch_c_policy_and_decisions import _make_policy_fixture, _seed_real_de_review, _write_de_decision
from tt_coord.context_pack import build_context_pack
from tt_coord.mailbox import (
    ack_message,
    claim_member_message_handler,
    inbox,
    respond_task_request,
    send_message,
    sync_decision_from_review_record,
)
from tt_coord.mcp_server import _tool_defs, dispatch_tool
from tt_coord.policy import (
    activate_decision_policy,
    activate_policy_decision,
    evaluate_decision_route,
)
from tt_coord.store import (
    agent_heartbeat,
    bind_member_session,
    create_member,
    init_db,
    register_agent,
    register_project,
)


def _init_git(path: Path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q', str(path)], check=True)
    subprocess.run(['git', '-C', str(path), 'config', 'user.email', 't@example.com'], check=True)
    subprocess.run(['git', '-C', str(path), 'config', 'user.name', 'Test'], check=True)
    (path / 'README.md').write_text('v1.6.1 closure\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(path), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(path), 'commit', '-qm', 'init'], check=True)
    sha = subprocess.check_output(['git', '-C', str(path), 'rev-parse', 'HEAD'], text=True).strip()
    (path / 'bench.json').write_text(json.dumps({
        'command': 'python3 bench.py --samples 10',
        'exit_code': 0,
        'samples': 10,
        'commit_sha': sha,
        'metrics': {'p99_ms': 12.0},
    }), encoding='utf-8')
    subprocess.run(['git', '-C', str(path), 'add', 'bench.json'], check=True)
    subprocess.run(['git', '-C', str(path), 'commit', '-qm', 'add bench.json'], check=True)


class TestV161ProductionClosure(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix='tt_v161_')
        self.tmp = Path(self._td.name).resolve()
        os.chmod(self.tmp, 0o700)
        self.coord = self.tmp / 'coord'
        self.repo = self.tmp / 'repo'
        _init_git(self.repo)
        init_db(self.coord)
        self.proj = register_project(self.coord, str(self.repo), project_id='proj-161')
        self.wt_id = self.proj['worktree_id']
        register_agent(self.coord, 'proj-161', 'ses-chief-1', 'chief', host_instance_id='h1',
                       worktree_id=self.wt_id, role_revision=1, role_status='VERIFIED')
        register_agent(self.coord, 'proj-161', 'ses-de-1', 'decision-expert', host_instance_id='h1',
                       worktree_id=self.wt_id, role_revision=2, role_status='VERIFIED')

    def tearDown(self):
        self._td.cleanup()

    def test_batch_a_scope_derivation_and_anti_escalation(self):
        auth, pfile, rdir = _make_policy_fixture(
            self.tmp / 'ba', self.repo, project_id='proj-161', revision=1,
            autonomy='autonomous', risk_appetite='balanced', arch_priority='balanced',
            allowed_goals=['G1'], allowed_worktrees=[self.wt_id], tag='ba',
        )
        pol = activate_decision_policy(self.coord, 'proj-161', pfile, authorization=auth, workspace=str(self.repo))['policy']
        rid = _seed_real_de_review(self.coord, 'proj-161', 'goal:G1', 'ses-de-1', evidence_digest='ba-1')

        # 1. Policy G1, decision scope_ref=G10 with declared goal_id=G1 -> REJECTED (SCOPE_MISMATCH)
        c1 = _write_de_decision(
            rdir, project_id='proj-161', decision_id='D-A1', revision=1,
            scope_level='goal', scope_ref='G10', goal_id='G1', worktree_id=self.wt_id,
            operation='in_scope_technical_design', selected='cross-goal spoof',
            decider_session='ses-de-1', decider_role_revision=2, dispatch_receipt_id=rid,
            policy_row=pol, filename='a1.json',
        )
        with self.assertRaisesRegex(ValueError, 'SCOPE_MISMATCH'):
            verify_policy_authorized_decision_record(c1, expected_project='proj-161', policy_record=pol,
                                                     authorization=auth, workspace=str(self.repo))

        # 2. Policy G1, decision escalates scope_level='project' -> REJECTED (SCOPE_OUT_OF_POLICY)
        c2 = _write_de_decision(
            rdir, project_id='proj-161', decision_id='D-A2', revision=1,
            scope_level='project', scope_ref='proj-161', goal_id='G1', worktree_id=self.wt_id,
            operation='in_scope_technical_design', selected='project-wide escalation',
            decider_session='ses-de-1', decider_role_revision=2, dispatch_receipt_id=rid,
            policy_row=pol, filename='a2.json',
        )
        with self.assertRaisesRegex(ValueError, 'SCOPE_OUT_OF_POLICY'):
            verify_policy_authorized_decision_record(c2, expected_project='proj-161', policy_record=pol,
                                                     authorization=auth, workspace=str(self.repo))

        # 3. Policy W1, decision omits worktree_id -> REJECTED (SCOPE_OUT_OF_POLICY)
        c3 = _write_de_decision(
            rdir, project_id='proj-161', decision_id='D-A3', revision=1,
            scope_level='goal', scope_ref='G1', worktree_id=None,
            operation='in_scope_technical_design', selected='missing worktree',
            decider_session='ses-de-1', decider_role_revision=2, dispatch_receipt_id=rid,
            policy_row=pol, filename='a3.json',
        )
        with self.assertRaisesRegex(ValueError, 'worktree_id is required'):
            verify_policy_authorized_decision_record(c3, expected_project='proj-161', policy_record=pol,
                                                     authorization=auth, workspace=str(self.repo))

        # 4. Read-only authorization file (`permissions: ['read']`) -> REJECTED
        ro_auth = self.tmp / 'ba' / 'auth_ro.json'
        ro_cfg = json.loads(Path(auth).read_text(encoding='utf-8'))
        ro_cfg['permissions'] = ['read']
        ro_auth.write_text(json.dumps(ro_cfg), encoding='utf-8')
        os.chmod(ro_auth, 0o600)
        c4 = _write_de_decision(
            rdir, project_id='proj-161', decision_id='D-A4', revision=1,
            scope_level='goal', scope_ref='G1', worktree_id=self.wt_id,
            operation='in_scope_technical_design', selected='read-only auth spoof',
            decider_session='ses-de-1', decider_role_revision=2, dispatch_receipt_id=rid,
            policy_row=pol, filename='a4.json',
        )
        with self.assertRaisesRegex(ValueError, 'lacks required permission'):
            verify_policy_authorized_decision_record(c4, expected_project='proj-161', policy_record=pol,
                                                     authorization=str(ro_auth), workspace=str(self.repo))

        # 5. evaluate_decision_route parity: project escalation & missing worktree both rejected
        ev_proj = evaluate_decision_route(
            self.coord, 'proj-161', operation='in_scope_technical_design',
            scope_level='project', scope_ref='proj-161', worktree_id=self.wt_id, caller_session='ses-de-1',
        )
        self.assertFalse(ev_proj['allowed'])
        self.assertEqual(ev_proj['reason_code'], 'SCOPE_OUT_OF_POLICY_PROJECT_ESCALATION')

        ev_nowt = evaluate_decision_route(
            self.coord, 'proj-161', operation='in_scope_technical_design',
            scope_level='goal', scope_ref='G1', worktree_id=None, caller_session='ses-de-1',
        )
        self.assertFalse(ev_nowt['allowed'])
        self.assertEqual(ev_nowt['reason_code'], 'SCOPE_WORKTREE_REQUIRED')

    def test_batch_b_full_receipt_identity_and_evidence_chain(self):
        auth, pfile, rdir = _make_policy_fixture(
            self.tmp / 'bb', self.repo, project_id='proj-161', revision=1,
            autonomy='autonomous', risk_appetite='balanced', arch_priority='balanced',
            allowed_goals=['G1'], allowed_worktrees=[self.wt_id], tag='bb',
        )
        pol = activate_decision_policy(self.coord, 'proj-161', pfile, authorization=auth, workspace=str(self.repo))['policy']
        real_rid = _seed_real_de_review(self.coord, 'proj-161', 'goal:G1', 'ses-de-1', evidence_digest='bb-1')

        # 1. Nonexistent dispatch_receipt_id -> REJECTED
        b1 = _write_de_decision(
            rdir, project_id='proj-161', decision_id='D-B1', revision=1,
            scope_level='goal', scope_ref='G1', worktree_id=self.wt_id,
            operation='in_scope_technical_design', selected='fake dispatch',
            decider_session='ses-de-1', decider_role_revision=2, dispatch_receipt_id='nonexistent-receipt-999',
            evidence_refs=[f'review:{real_rid}'], policy_row=pol, filename='b1.json',
        )
        with self.assertRaisesRegex(ValueError, 'UNVERIFIED_DISPATCH_RECEIPT'):
            activate_policy_decision(self.coord, 'proj-161', b1, authorization=auth, workspace=str(self.repo))

        # 2. Fake untyped evidence ref AND nonexistent review evidence ref -> REJECTED
        b2a = _write_de_decision(
            rdir, project_id='proj-161', decision_id='D-B2A', revision=1,
            scope_level='goal', scope_ref='G1', worktree_id=self.wt_id,
            operation='in_scope_technical_design', selected='fake ev',
            decider_session='ses-de-1', decider_role_revision=2, dispatch_receipt_id=real_rid,
            evidence_refs=['totally-fake-ev'], policy_row=pol, filename='b2a.json',
        )
        with self.assertRaisesRegex(ValueError, 'UNVERIFIED_EVIDENCE_REF'):
            activate_policy_decision(self.coord, 'proj-161', b2a, authorization=auth, workspace=str(self.repo))

        b2b = _write_de_decision(
            rdir, project_id='proj-161', decision_id='D-B2B', revision=1,
            scope_level='goal', scope_ref='G1', worktree_id=self.wt_id,
            operation='in_scope_technical_design', selected='missing review ev',
            decider_session='ses-de-1', decider_role_revision=2, dispatch_receipt_id=real_rid,
            evidence_refs=['review:does-not-exist'], policy_row=pol, filename='b2b.json',
        )
        with self.assertRaisesRegex(ValueError, 'UNVERIFIED_EVIDENCE_REF'):
            activate_policy_decision(self.coord, 'proj-161', b2b, authorization=auth, workspace=str(self.repo))

        # 3. Fabricated decider_role_revision=999 (SQLite has role_revision=2) -> REJECTED!
        b3 = _write_de_decision(
            rdir, project_id='proj-161', decision_id='D-B3', revision=1,
            scope_level='goal', scope_ref='G1', worktree_id=self.wt_id,
            operation='in_scope_technical_design', selected='fabricated role rev',
            decider_session='ses-de-1', decider_role_revision=999, dispatch_receipt_id=real_rid,
            evidence_refs=[f'review:{real_rid}', 'file:README.md'], policy_row=pol, filename='b3.json',
        )
        with self.assertRaisesRegex(ValueError, 'DECIDER_ROLE_REVISION_MISMATCH'):
            activate_policy_decision(self.coord, 'proj-161', b3, authorization=auth, workspace=str(self.repo))

        # 4. Caller mismatch -> REJECTED; Valid full chain -> ACTIVATED!
        b4 = _write_de_decision(
            rdir, project_id='proj-161', decision_id='D-B4', revision=1,
            scope_level='goal', scope_ref='G1', worktree_id=self.wt_id,
            operation='in_scope_technical_design', selected='verified full chain',
            decider_session='ses-de-1', decider_role_revision=2, dispatch_receipt_id=real_rid,
            evidence_refs=[f'review:{real_rid}', 'file:README.md'], policy_row=pol, filename='b4.json',
        )
        with self.assertRaisesRegex(ValueError, 'CALLER_DECIDER_MISMATCH'):
            activate_policy_decision(self.coord, 'proj-161', b4, authorization=auth, workspace=str(self.repo),
                                     caller_session='ses-chief-1')
        ok = activate_policy_decision(self.coord, 'proj-161', b4, authorization=auth, workspace=str(self.repo),
                                      caller_session='ses-de-1')
        self.assertEqual(ok['status'], 'ACTIVATED')
        self.assertEqual(ok['dispatch_kind'], 'review_request')
        self.assertEqual(ok['decider_role_revision'], 2)

        # 5. EXITED decider session cannot activate new decisions
        agent_heartbeat(self.coord, 'proj-161', 'ses-de-1', status='EXITED', host_instance_id='h1')
        b5 = _write_de_decision(
            rdir, project_id='proj-161', decision_id='D-B5', revision=1,
            scope_level='goal', scope_ref='G1', worktree_id=self.wt_id,
            operation='in_scope_technical_design', selected='exited decider',
            decider_session='ses-de-1', decider_role_revision=2, dispatch_receipt_id=real_rid,
            evidence_refs=[f'review:{real_rid}'], policy_row=pol, filename='b5.json',
        )
        with self.assertRaisesRegex(ValueError, 'EXITED_DECIDER_SESSION'):
            activate_policy_decision(self.coord, 'proj-161', b5, authorization=auth, workspace=str(self.repo))

    def test_batch_d_mailbox_handler_epoch_fencing_across_ack_and_respond(self):
        mem = create_member(self.coord, 'proj-161', 'chief-core')['member']
        mid_mem = mem['member_id']
        register_agent(self.coord, 'proj-161', 'ses-a', 'chief', host_instance_id='ha', member_id=mid_mem)
        register_agent(self.coord, 'proj-161', 'ses-b', 'chief', host_instance_id='hb')
        bind_member_session(self.coord, 'proj-161', mid_mem, 'ses-b', bound_role='chief')

        sent = send_message(
            self.coord, 'proj-161', sender_instance='ses-chief-1', sender_role='chief',
            recipients=[mid_mem], recipient_kind='member', kind='TASK_REQUEST',
            subject='Handoff module X', body={'task_id': 'T-X'},
        )
        msg_id = sent['message_id']

        # Unclaimed member message cannot be acked or responded to!
        with self.assertRaisesRegex(ValueError, 'HANDLER_CLAIM_REQUIRED'):
            ack_message(self.coord, 'proj-161', msg_id, mid_mem, handler_session='ses-a', handler_epoch=1)
        with self.assertRaisesRegex(ValueError, 'HANDLER_CLAIM_REQUIRED'):
            respond_task_request(self.coord, 'proj-161', msg_id, mid_mem, decision='ACCEPTED',
                                 handler_session='ses-a', handler_epoch=1)

        # Session A claims epoch 1, exits, Session B takes over epoch 2
        c1 = claim_member_message_handler(self.coord, 'proj-161', msg_id, member_id=mid_mem, handler_session='ses-a')
        self.assertEqual(c1['handler_epoch'], 1)
        agent_heartbeat(self.coord, 'proj-161', 'ses-a', status='EXITED', host_instance_id='ha')
        c2 = claim_member_message_handler(self.coord, 'proj-161', msg_id, member_id=mid_mem, handler_session='ses-b')
        self.assertEqual(c2['handler_epoch'], 2)

        # Stale Session A (epoch 1) MUST be rejected by BOTH respond_task_request AND ack_message!
        with self.assertRaisesRegex(ValueError, 'STALE_HANDLER_EPOCH'):
            respond_task_request(self.coord, 'proj-161', msg_id, mid_mem, decision='ACCEPTED',
                                 handler_session='ses-a', handler_epoch=1)
        with self.assertRaisesRegex(ValueError, 'STALE_HANDLER_EPOCH'):
            ack_message(self.coord, 'proj-161', msg_id, mid_mem, handler_session='ses-a', handler_epoch=1)

        # Active Session B (epoch 2) succeeds and records (handler_session, handler_epoch) in RESPONSE!
        resp = respond_task_request(self.coord, 'proj-161', msg_id, mid_mem, decision='ACCEPTED',
                                    reason='Owned by ses-b', handler_session='ses-b', handler_epoch=2)
        self.assertEqual(resp['status'], 'RECORDED')
        self.assertEqual(resp['handler_session'], 'ses-b')
        self.assertEqual(resp['handler_epoch'], 2)
        sender_ib = inbox(self.coord, 'proj-161', 'ses-chief-1')
        self.assertEqual(sender_ib['messages'][0]['sender_instance'], 'ses-b')
        self.assertEqual(sender_ib['messages'][0]['body']['handler_epoch'], 2)

        # Even after ACKED, stale Session A (epoch 1) is STILL rejected by ack_message (not ALREADY_ACKED)!
        with self.assertRaisesRegex(ValueError, 'STALE_HANDLER_EPOCH'):
            ack_message(self.coord, 'proj-161', msg_id, mid_mem, handler_session='ses-a', handler_epoch=1)

        # Inbox exposes handler_session & handler_epoch cleanly
        ib = inbox(self.coord, 'proj-161', mid_mem)
        self.assertEqual(ib['messages'][0]['handler_session'], 'ses-b')
        self.assertEqual(ib['messages'][0]['handler_epoch'], 2)

    def test_batch_e_and_f_mcp_de_submit_channel_and_behavioral_three_axes(self):
        # Tool visibility: coord_policy_decision_submit ONLY exposed to decision-expert, NEVER chief or monitor!
        de_tools = {t['name'] for t in _tool_defs(mode='execution', actor_role='decision-expert')}
        chief_tools = {t['name'] for t in _tool_defs(mode='execution', actor_role='chief')}
        mon_tools = {t['name'] for t in _tool_defs(mode='monitor', actor_role='decision-expert')}
        self.assertIn('coord_policy_decision_submit', de_tools)
        self.assertNotIn('coord_policy_decision_submit', chief_tools)
        self.assertNotIn('coord_policy_decision_submit', mon_tools)
        self.assertIn('coord_policy_status', mon_tools)

        # Activate conservative + stability policy first -> verify behavioral gates!
        auth_cons, pfile_cons, _ = _make_policy_fixture(
            self.tmp / 'cons', self.repo, project_id='proj-161', revision=1,
            autonomy='delegated', risk_appetite='conservative', arch_priority='stability',
            allowed_goals=['G1'], allowed_worktrees=[self.wt_id], tag='cons',
        )
        activate_decision_policy(self.coord, 'proj-161', pfile_cons, authorization=auth_cons, workspace=str(self.repo))
        ev_cons = evaluate_decision_route(
            self.coord, 'proj-161', operation='in_scope_technical_design',
            scope_level='goal', scope_ref='G1', worktree_id=self.wt_id, caller_session='ses-de-1',
        )
        self.assertTrue(ev_cons['allowed'])
        self.assertFalse(ev_cons['behavioral_requirements']['autonomy']['auto_dispatch_after_decision'])
        self.assertTrue(ev_cons['behavioral_requirements']['risk']['require_challenger_or_review_evidence'])
        self.assertFalse(ev_cons['behavioral_requirements']['risk']['allow_parallel_candidate_exploration'])
        self.assertEqual(ev_cons['behavioral_requirements']['architecture']['evidence_gate'],
                         'REQUIRE_REGRESSION_AND_RECOVERY_EVIDENCE')

        rid = _seed_real_de_review(self.coord, 'proj-161', 'goal:G1', 'ses-de-1', evidence_digest='ef-1')

        old_env = os.environ.get(AUTHORIZATION_ENV)
        os.environ[AUTHORIZATION_ENV] = auth_cons
        try:
            # Non-DE calling MCP submit MUST raise PermissionError
            with self.assertRaisesRegex(PermissionError, 'UNAUTHORIZED_DECIDER_ROLE'):
                dispatch_tool(self.coord, 'proj-161', 'ses-chief-1', 'chief', 'coord_policy_decision_submit', {
                    'decision_id': 'DEC-MCP', 'revision': 1, 'scope_level': 'goal', 'scope_ref': 'G1',
                    'operation': 'in_scope_technical_design', 'selected': 'spoof',
                    'dispatch_receipt_id': rid, 'evidence_refs': [f'review:{rid}'], 'worktree_id': self.wt_id,
                })

            # Conservative risk_appetite REJECTS decision that only supplies file:README.md without review/receipt/objection!
            with self.assertRaisesRegex(ValueError, 'POLICY_BEHAVIORAL_EVIDENCE_MISSING'):
                dispatch_tool(self.coord, 'proj-161', 'ses-de-1', 'decision-expert', 'coord_policy_decision_submit', {
                    'decision_id': 'DEC-MCP', 'revision': 1, 'scope_level': 'goal', 'scope_ref': 'G1',
                    'operation': 'in_scope_technical_design', 'selected': 'missing independent review',
                    'dispatch_receipt_id': rid, 'evidence_refs': ['file:README.md'], 'worktree_id': self.wt_id,
                })

            # Switch to autonomous + aggressive + performance policy -> verify different behavioral requirements!
            auth_perf, pfile_perf, _ = _make_policy_fixture(
                self.tmp / 'perf', self.repo, project_id='proj-161', revision=2,
                autonomy='autonomous', risk_appetite='aggressive', arch_priority='performance',
                allowed_goals=['G1'], allowed_worktrees=[self.wt_id], tag='perf',
            )
            activate_decision_policy(self.coord, 'proj-161', pfile_perf, authorization=auth_perf, workspace=str(self.repo))
            os.environ[AUTHORIZATION_ENV] = auth_perf

            ev_perf = evaluate_decision_route(
                self.coord, 'proj-161', operation='selection_between_verified_candidates',
                scope_level='goal', scope_ref='G1', worktree_id=self.wt_id, caller_session='ses-de-1',
            )
            self.assertTrue(ev_perf['behavioral_requirements']['autonomy']['auto_dispatch_after_decision'])
            self.assertTrue(ev_perf['behavioral_requirements']['risk']['allow_parallel_candidate_exploration'])
            self.assertEqual(ev_perf['behavioral_requirements']['risk']['max_parallel_isolated_candidates'], 3)
            self.assertEqual(ev_perf['behavioral_requirements']['architecture']['evidence_gate'],
                             'REQUIRE_BENCHMARK_OR_BUILD_EVIDENCE')

            # Performance candidate selection REJECTS review-only evidence without receipt/experiment/benchmark file!
            with self.assertRaisesRegex(ValueError, 'POLICY_BEHAVIORAL_EVIDENCE_MISSING'):
                dispatch_tool(self.coord, 'proj-161', 'ses-de-1', 'decision-expert', 'coord_policy_decision_submit', {
                    'decision_id': 'DEC-PERF', 'revision': 1, 'scope_level': 'goal', 'scope_ref': 'G1',
                    'operation': 'selection_between_verified_candidates', 'selected': 'Candidate A',
                    'dispatch_receipt_id': rid, 'evidence_refs': [f'review:{rid}'], 'worktree_id': self.wt_id,
                })

            # Valid shell-free MCP submit with real review + real benchmark file succeeds & notifies Chief!
            sub_ok = dispatch_tool(self.coord, 'proj-161', 'ses-de-1', 'decision-expert', 'coord_policy_decision_submit', {
                'decision_id': 'DEC-PERF', 'revision': 1, 'scope_level': 'goal', 'scope_ref': 'G1',
                'operation': 'selection_between_verified_candidates', 'selected': 'Candidate A (p99=12ms)',
                'dispatch_receipt_id': rid, 'evidence_refs': [f'review:{rid}', 'file:bench.json'],
                'worktree_id': self.wt_id,
            })
            self.assertEqual(sub_ok['status'], 'ACTIVATED')
            self.assertEqual(sub_ok['proof_kind'], 'POLICY_AUTHORIZED')
            self.assertIn('ses-chief-1', sub_ok['targets'])

            # Context Pack includes behavioral_requirements & active_policy 3 axes
            cp = build_context_pack(self.coord, 'proj-161', goal_id='G1', persist=False)['pack']
            self.assertEqual(cp['active_policy']['effective_priority'], 'performance')
            self.assertTrue(cp['active_policy']['behavioral_requirements']['autonomy']['auto_dispatch_after_decision'])

            # Human override supersedes MCP-submitted POLICY_AUTHORIZED r1 cleanly!
            au_h, rc_h, _ = make_trusted_approval(
                self.tmp / 'hum', self.repo, project_id='proj-161', goal_id='G1',
                decision_id='DEC-PERF', decision_text='Human prefers Candidate B', version=2, approval_ref='APR-H2',
            )
            sh = sync_decision_from_review_record(self.coord, 'proj-161', rc_h, authorization=au_h, workspace=str(self.repo))
            self.assertEqual(sh['trust_status'], 'VERIFIED_HUMAN')
        finally:
            if old_env is None:
                os.environ.pop(AUTHORIZATION_ENV, None)
            else:
                os.environ[AUTHORIZATION_ENV] = old_env


if __name__ == '__main__':
    unittest.main()

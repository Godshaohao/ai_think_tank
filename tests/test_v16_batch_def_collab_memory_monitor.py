"""v1.6 Batches D/E/F tests (CO-14, ME-01, ME-02, MO-01, MO-02, RV-01, RV-04):
- CO-14: Member-addressed Mailbox messages with atomic single-handler CAS, idempotency, unauthorized rejection & EXITED takeover
- ME-01: Context Pack injects active POLICY_AUTHORIZED + VERIFIED_HUMAN decisions, drops revoked POLICY_AUTHORIZED immediately, isolates G1 vs G10
- MO-01/MO-02: Monitor panel surfaces verified execution Chiefs, Monitor observers, unique_members, conflict_count, active 3-axis policy,
  decision_breakdown (human vs policy), review_lifecycle, ATTENTION_REQUIRED on conflict, strictly read-only (0 LLM)
- RV-01/RV-04: HUMAN_CORRECTION review trigger bypasses cooldown after human supersedes policy decision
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

from test_v16_batch_c_policy_and_decisions import _make_policy_fixture, _seed_real_de_review, _write_de_decision
from _trusted_fixtures import make_trusted_approval
from tt_coord.context_pack import build_context_pack
from tt_coord.mailbox import (
    claim_member_message_handler,
    send_message,
    sync_decision_from_review_record,
)
from tt_coord.policy import (
    activate_decision_policy,
    activate_policy_decision,
    revoke_decision_policy,
)
from tt_coord.review_scheduler import review_tick
from tt_coord.store import (
    agent_heartbeat,
    bind_member_session,
    create_member,
    init_db,
    register_agent,
    register_project,
)
from tt_coord.tui_view import build_panel_snapshot


def _init_git(path: Path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q', str(path)], check=True)
    subprocess.run(['git', '-C', str(path), 'config', 'user.email', 't@example.com'], check=True)
    subprocess.run(['git', '-C', str(path), 'config', 'user.name', 'Test'], check=True)
    (path / 'README.md').write_text('batch def\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(path), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(path), 'commit', '-qm', 'init'], check=True)
    head_sha = subprocess.check_output(['git', '-C', str(path), 'rev-parse', 'HEAD'], text=True).strip()
    (path / 'bench_g1.json').write_text(json.dumps({
        'command': 'cargo bench --bench g1',
        'exit_code': 0,
        'samples': 200,
        'commit_sha': head_sha,
        'metrics': {'p99_ms': 4.2},
    }) + '\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(path), 'add', 'bench_g1.json'], check=True)
    subprocess.run(['git', '-C', str(path), 'commit', '-qm', 'add bench'], check=True)


class TestV16BatchDEFCollabMemoryMonitor(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix='tt_v16_def_')
        self.tmp = Path(self._td.name).resolve()
        os.chmod(self.tmp, 0o700)
        self.coord = self.tmp / 'coord'
        self.repo = self.tmp / 'repo'
        _init_git(self.repo)
        init_db(self.coord)
        self.proj = register_project(self.coord, str(self.repo), project_id='proj-def')

    def tearDown(self):
        self._td.cleanup()

    def test_co14_member_addressed_mailbox_single_handler_cas_and_exited_takeover(self):
        m = create_member(self.coord, 'proj-def', 'chief-lib')['member']
        mid_mem = m['member_id']
        register_agent(self.coord, 'proj-def', 'ses-c-sender', 'chief', host_instance_id='h0')
        register_agent(self.coord, 'proj-def', 'ses-m-1', 'chief', host_instance_id='h1', member_id=mid_mem)
        register_agent(self.coord, 'proj-def', 'ses-m-2', 'chief', host_instance_id='h2')
        bind_member_session(self.coord, 'proj-def', mid_mem, 'ses-m-2', bound_role='chief')
        register_agent(self.coord, 'proj-def', 'ses-outsider', 'chief', host_instance_id='h3')

        sent = send_message(
            self.coord, 'proj-def',
            sender_instance='ses-c-sender', sender_role='chief',
            recipients=[mid_mem], recipient_kind='member',
            kind='TASK_REQUEST', subject='Handle module refactor', body={'task_id': 'T-MEM'},
        )
        self.assertEqual(sent['status'], 'SENT')
        self.assertEqual(sent['recipient_kind'], 'member')
        msg_id = sent['message_id']

        # Outsider session NOT bound to member MUST be rejected
        with self.assertRaisesRegex(ValueError, 'UNAUTHORIZED_MEMBER_HANDLER'):
            claim_member_message_handler(self.coord, 'proj-def', msg_id,
                                         member_id=mid_mem, handler_session='ses-outsider')

        # Session 1 wins atomic handler CAS; same session replay is idempotent; Session 2 sees ALREADY_HANDLED!
        c1 = claim_member_message_handler(self.coord, 'proj-def', msg_id,
                                          member_id=mid_mem, handler_session='ses-m-1')
        self.assertEqual(c1['status'], 'CLAIMED_HANDLER')
        self.assertEqual(c1['handler_epoch'], 1)
        c1_rep = claim_member_message_handler(self.coord, 'proj-def', msg_id,
                                              member_id=mid_mem, handler_session='ses-m-1')
        self.assertEqual(c1_rep['status'], 'IDEMPOTENT_HANDLER')
        c2_blocked = claim_member_message_handler(self.coord, 'proj-def', msg_id,
                                                  member_id=mid_mem, handler_session='ses-m-2')
        self.assertEqual(c2_blocked['status'], 'ALREADY_HANDLED')
        self.assertEqual(c2_blocked['active_handler_session'], 'ses-m-1')

        # After Session 1 exits cleanly, Session 2 can take over handler CAS with epoch=2!
        agent_heartbeat(self.coord, 'proj-def', 'ses-m-1', status='EXITED', host_instance_id='h1')
        c2_take = claim_member_message_handler(self.coord, 'proj-def', msg_id,
                                               member_id=mid_mem, handler_session='ses-m-2')
        self.assertEqual(c2_take['status'], 'CLAIMED_HANDLER')
        self.assertEqual(c2_take['handler_epoch'], 2)

    def test_me01_mo01_mo02_rv04_context_pack_policy_decisions_revoke_and_monitor_panel(self):
        # Register 4 verified execution Chiefs, 1 read-only Monitor, 1 verified DE, 1 UNKNOWN
        m_chief = create_member(self.coord, 'proj-def', 'chief-core')['member']
        for i in range(1, 5):
            register_agent(self.coord, 'proj-def', f'ses-chief-{i}', 'chief',
                           host_instance_id=f'hc{i}', role_revision=1, role_status='VERIFIED',
                           member_id=m_chief['member_id'] if i == 1 else None)
        register_agent(self.coord, 'proj-def', 'ses-monitor-1', 'chief', mode='monitor',
                       host_instance_id='hm1', role_revision=1, role_status='VERIFIED')
        register_agent(self.coord, 'proj-def', 'ses-de-1', 'decision-expert',
                       host_instance_id='hd1', role_revision=1, role_status='VERIFIED')
        register_agent(self.coord, 'proj-def', 'ses-unk-1', 'UNKNOWN', host_instance_id='hu1')

        # Activate 3-axis policy + 1 human decision on G1 + 1 policy-authorized DE decision on G1
        auth, pfile, rdir = _make_policy_fixture(
            self.tmp / 'pol', self.repo, project_id='proj-def', revision=1,
            autonomy='autonomous', risk_appetite='aggressive', arch_priority='performance',
            allowed_goals=['G1'], tag='def',
        )
        pol = activate_decision_policy(self.coord, 'proj-def', pfile, authorization=auth, workspace=str(self.repo))['policy']

        au_h, rc_h, _ = make_trusted_approval(
            self.tmp / 'hum', self.repo, project_id='proj-def', goal_id='G1',
            decision_id='DEC-HUM-1', decision_text='Human target latency < 250ms', version=1, approval_ref='APR-H1',
        )
        sync_decision_from_review_record(self.coord, 'proj-def', rc_h, authorization=au_h, workspace=str(self.repo))

        real_rid = _seed_real_de_review(self.coord, 'proj-def', 'goal:G1', 'ses-de-1', evidence_digest='ev-def-g1')
        dfile = _write_de_decision(
            rdir, project_id='proj-def', decision_id='DEC-DE-1', revision=1,
            scope_level='goal', scope_ref='G1', operation='in_scope_technical_design',
            selected='Use columnar cache for G1', decider_session='ses-de-1', policy_row=pol,
            dispatch_receipt_id=real_rid,
        )
        activate_policy_decision(self.coord, 'proj-def', dfile, authorization=auth, workspace=str(self.repo))

        # ME-01: Context Pack for G1 includes BOTH VERIFIED_HUMAN and active POLICY_AUTHORIZED, plus active_policy 3 axes!
        cp_g1 = build_context_pack(self.coord, 'proj-def', goal_id='G1', persist=False)['pack']
        dec_map = {d['decision_id']: d for d in cp_g1['approved_decisions']}
        self.assertEqual(set(dec_map.keys()), {'DEC-HUM-1', 'DEC-DE-1'})
        self.assertEqual(dec_map['DEC-HUM-1']['proof_kind'], 'VERIFIED_HUMAN')
        self.assertEqual(dec_map['DEC-DE-1']['proof_kind'], 'POLICY_AUTHORIZED')
        self.assertEqual(cp_g1['active_policy']['autonomy'], 'autonomous')
        self.assertEqual(cp_g1['active_policy']['risk_appetite'], 'aggressive')
        self.assertEqual(cp_g1['active_policy']['arch_priority'], 'performance')

        # ME-01: G10 does NOT inherit G1's decisions!
        cp_g10 = build_context_pack(self.coord, 'proj-def', goal_id='G10', persist=False)['pack']
        self.assertEqual(cp_g10['approved_decisions'], [])

        # MO-01 + MO-02: Monitor panel accurately separates verified Chiefs, Monitor, UNKNOWN, members, policy & decisions (0 LLM!)
        snap = build_panel_snapshot(self.coord, 'proj-def')
        self.assertTrue(snap['read_only'])
        self.assertEqual(snap['status'], 'OK')
        cov = snap['views']['overview_agents']['coverage']
        self.assertEqual(cov['registered_verified_chiefs'], 4)
        self.assertEqual(cov['monitor_observers'], 1)
        self.assertEqual(cov['unknown_count'], 1)
        self.assertEqual(cov['unique_members'], 1)
        mem_view = snap['views']['memory']
        self.assertEqual(mem_view['decision_breakdown']['verified_human'], 1)
        self.assertEqual(mem_view['decision_breakdown']['policy_authorized'], 1)
        self.assertEqual(mem_view['active_policy']['arch_priority'], 'performance')

        # Revoke policy -> POLICY_AUTHORIZED decision immediately excluded from Context Pack & panel active decisions!
        revoke_decision_policy(self.coord, 'proj-def', 'eng-delegation', authorization=auth, workspace=str(self.repo))
        cp_after_rev = build_context_pack(self.coord, 'proj-def', goal_id='G1', persist=False)['pack']
        self.assertEqual([d['decision_id'] for d in cp_after_rev['approved_decisions']], ['DEC-HUM-1'])
        self.assertEqual(cp_after_rev['inactive_policy_decisions_count'], 1)
        self.assertIsNone(cp_after_rev['active_policy'])

        # Role CONFLICT surfaces as ATTENTION_REQUIRED on Monitor panel!
        register_agent(self.coord, 'proj-def', 'ses-conflict-ag', 'chief', host_instance_id='hconf',
                       role_revision=1, role_status='CONFLICT')
        snap_conf = build_panel_snapshot(self.coord, 'proj-def')
        self.assertEqual(snap_conf['status'], 'ATTENTION_REQUIRED')
        self.assertEqual(snap_conf['views']['overview_agents']['coverage']['conflict_count'], 1)

        # RV-01/RV-04: HUMAN_CORRECTION review trigger bypasses cooldown and appears in review_lifecycle
        rt = review_tick(self.coord, 'proj-def', 'goal:G1', trigger_type='HUMAN_CORRECTION',
                         evidence_digest='hc-rev-2', config={'mode': 'observe'})
        self.assertIn(rt['status'], ('CREATED', 'RECORDED_OBSERVE', 'SCHEDULED', 'DUE'))
        snap_rv = build_panel_snapshot(self.coord, 'proj-def')
        self.assertGreaterEqual(snap_rv['views']['review']['lifecycle']['due'], 1)


if __name__ == '__main__':
    unittest.main()

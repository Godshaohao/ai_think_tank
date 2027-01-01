#!/usr/bin/env python3
"""Batch J end-to-end Monitor Chief collaboration workflow tests (CL-07, J1-J2 offline/integration).

Simulates the full 4-Chief + 1-Monitor Chief topology against a real shared SQLite WAL database,
real Git worktrees (2 Chiefs on shared worktree with disjoint/conflicting paths + 2 Chiefs on separate
worktrees), real ReviewBridge executable fixture, operator-authorized decisions (v1->v2), durable manual
recovery approval/execution, and zero-LLM `tt panel --watch` observation.

Honest boundary: Exercises real Python domain APIs + real Node production `setupRuntime` + real SQLite WAL
and Git worktrees locally (`INTEGRATION_PASS`); company intranet OpenCode 2.5.0 CLI, real DeepSeek gateway,
4-way HPC Cargo, and live Superhao terminal remain `NOT_TESTED` until executed on target intranet host.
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

from _trusted_fixtures import (  # noqa: E402
    make_real_review_bridge_fixture,
    make_recovery_receipts,
    make_trusted_approval,
    make_verifier_receipt,
)
from tt_coord.context_pack import build_context_pack  # noqa: E402
from tt_coord.mailbox import (  # noqa: E402
    ack_message,
    flush_decision_outbox,
    inbox,
    post_blackboard,
    send_message,
    sync_decision_from_review_record,
)
from tt_coord.recovery import (  # noqa: E402
    approve_recovery_request,
    create_recovery_request,
    execute_approved_recovery,
)
from tt_coord.review_scheduler import (  # noqa: E402
    dispatch_review_via_bridge,
    promote_observe_review,
    review_tick,
)
from tt_coord.store import (  # noqa: E402
    agent_heartbeat,
    init_db,
    register_agent,
    register_project,
    register_worktree,
)
from tt_coord.tasks import (  # noqa: E402
    claim_coord_task,
    register_coord_task,
    transition_coord_task,
)
from tt_coord.tui_view import (  # noqa: E402
    build_panel_snapshot,
    render_panel_markdown,
    run_panel_watch,
)


def _init_git(path: Path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q', str(path)], check=True)
    subprocess.run(['git', '-C', str(path), 'config', 'user.email', 'test@example.com'], check=True)
    subprocess.run(['git', '-C', str(path), 'config', 'user.name', 'Test'], check=True)
    (path / 'README.md').write_text('batch j\n', encoding='utf-8')
    (path / 'src').mkdir(exist_ok=True)
    (path / 'src' / 'a.rs').write_text('fn a() {}\n', encoding='utf-8')
    (path / 'src' / 'b.rs').write_text('fn b() {}\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(path), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(path), 'commit', '-qm', 'init'], check=True)


class BatchJMonitorChiefE2ETests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='tt_batch_j_')).resolve()
        os.chmod(self.tmp, 0o700)
        self.coord = self.tmp / 'coord'
        self.wt_shared = self.tmp / 'wt-shared'
        self.wt_c = self.tmp / 'wt-c'
        self.wt_d = self.tmp / 'wt-d'
        _init_git(self.wt_shared)
        subprocess.run(['git', '-C', str(self.wt_shared), 'worktree', 'add', '-q', '-b', 'branch-c', str(self.wt_c)], check=True)
        subprocess.run(['git', '-C', str(self.wt_shared), 'worktree', 'add', '-q', '-b', 'branch-d', str(self.wt_d)], check=True)
        init_db(self.coord)
        self.p_main = register_project(self.coord, str(self.wt_shared), project_id='ai-lib-j')
        self.p_c = register_worktree(self.coord, 'ai-lib-j', str(self.wt_c))
        self.p_d = register_worktree(self.coord, 'ai-lib-j', str(self.wt_d))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_j1_j2_four_chiefs_plus_monitor_end_to_end_collaboration(self):
        wt_ab = self.p_main['worktree_id']
        wt_c = self.p_c['worktree_id']
        wt_d = self.p_d['worktree_id']

        # 1. Register 4 execution Chiefs + 1 read-only Monitor Chief
        register_agent(self.coord, 'ai-lib-j', 'chief-a', 'chief', mode='execution', worktree_id=wt_ab, status='RUNNING')
        register_agent(self.coord, 'ai-lib-j', 'chief-b', 'chief', mode='execution', worktree_id=wt_ab, status='RUNNING')
        register_agent(self.coord, 'ai-lib-j', 'chief-c', 'chief', mode='execution', worktree_id=wt_c, status='RUNNING')
        register_agent(self.coord, 'ai-lib-j', 'chief-d', 'chief', mode='execution', worktree_id=wt_d, status='RUNNING')
        register_agent(self.coord, 'ai-lib-j', 'chief-monitor', 'chief', mode='monitor', worktree_id=wt_ab, status='IDLE')

        # 2. Disjoint tasks in shared worktree + parallel same-path tasks in separate worktrees
        register_coord_task(self.coord, 'ai-lib-j', 'TA', goal_id='G1', worktree_id=wt_ab, write_paths=['src/a.rs'])
        register_coord_task(self.coord, 'ai-lib-j', 'TB', goal_id='G1', worktree_id=wt_ab, write_paths=['src/b.rs'])
        register_coord_task(self.coord, 'ai-lib-j', 'TC', goal_id='G2', worktree_id=wt_c, write_paths=['src/a.rs'])
        register_coord_task(self.coord, 'ai-lib-j', 'TD', goal_id='G2', worktree_id=wt_d, write_paths=['src/a.rs'])
        ca = claim_coord_task(self.coord, 'ai-lib-j', 'TA', owner_agent='chief', owner_session='chief-a')
        cb = claim_coord_task(self.coord, 'ai-lib-j', 'TB', owner_agent='chief', owner_session='chief-b')
        cc = claim_coord_task(self.coord, 'ai-lib-j', 'TC', owner_agent='chief', owner_session='chief-c')
        cd = claim_coord_task(self.coord, 'ai-lib-j', 'TD', owner_agent='chief', owner_session='chief-d')
        self.assertEqual([ca['status'], cb['status'], cc['status'], cd['status']], ['CLAIMED'] * 4)

        # 3. Chief B sends BLOCKED message to Chief A; A inspects & explicitly ACKs (read != ack)
        msg = send_message(
            self.coord, 'ai-lib-j', sender_instance='chief-b', sender_role='chief',
            recipients=['chief-a'], kind='BLOCKED', subject='Need schema alignment on parser',
            body={'task': 'TB', 'detail': 'Waiting for A schema'},
        )
        post_blackboard(
            self.coord, 'ai-lib-j', sender_instance='chief-b', sender_role='chief',
            kind='OBSERVATION', topic='architecture', subject='Parser interface note',
            body={'note': 'Keep read-only projection'},
        )
        self.assertEqual(len(inbox(self.coord, 'ai-lib-j', 'chief-a', pending_only=True)['messages']), 1)
        ack_message(self.coord, 'ai-lib-j', msg['message_id'], 'chief-a', note='acknowledged')
        self.assertEqual(len(inbox(self.coord, 'ai-lib-j', 'chief-a', pending_only=True)['messages']), 0)

        # 4. Real ReviewBridge review execution -> records independent child sessions + material objection
        manifest, state_file, _ = make_real_review_bridge_fixture(
            self.tmp, self.wt_shared, host_scope='j2-host', tag='j2',
        )
        cfg = json.loads(state_file.read_text(encoding='utf-8'))
        cfg['start_mode'] = 'COMPLETED'
        cfg['include_objection'] = True
        state_file.write_text(json.dumps(cfg), encoding='utf-8')
        rt = review_tick(self.coord, 'ai-lib-j', 'goal:G1', trigger_type='MILESTONE',
                         evidence_digest='dig-j1', candidate_ref='cand-j1', config={'mode': 'observe'})
        promote_observe_review(self.coord, 'ai-lib-j', rt['review_id'], expected_candidate_ref='cand-j1')
        rev_done = dispatch_review_via_bridge(self.coord, 'ai-lib-j', rt['review_id'], str(self.wt_shared), manifest)
        self.assertEqual(rev_done['status'], 'DISPATCHED_AND_COMPLETED')
        self.assertEqual(len(rev_done['child_sessions']), 3)

        # 5. Human decision revision v1 -> v2; all G1 Chiefs see v2 only
        auth1, rec1, _ = make_trusted_approval(
            self.tmp, self.wt_shared, project_id='ai-lib-j', goal_id='G1',
            decision_id='DEC-J1', decision_text='Option A (initial)', version=1, approval_ref='OP-V1',
        )
        sync_decision_from_review_record(self.coord, 'ai-lib-j', rec1, authorization=auth1)
        auth2, rec2, _ = make_trusted_approval(
            self.tmp, self.wt_shared, project_id='ai-lib-j', goal_id='G1',
            decision_id='DEC-J1', decision_text='Option B (human override)', version=2, approval_ref='OP-V2',
        )
        sync_decision_from_review_record(self.coord, 'ai-lib-j', rec2, authorization=auth2)
        flush_decision_outbox(self.coord, 'ai-lib-j')
        cp_a = build_context_pack(self.coord, 'ai-lib-j', goal_id='G1', recipient='chief-a', persist=False)
        self.assertEqual(len(cp_a['pack']['approved_decisions']), 1)
        self.assertEqual(cp_a['pack']['approved_decisions'][0]['revision'], 2)

        # 6. Manual recovery: WAIT_APPROVAL visible in Monitor -> Operator APPROVED -> Bridge EXECUTED!
        r_req = create_recovery_request(
            self.coord, 'ai-lib-j', session_id='chief-d', task_id='TD', goal_id='G2',
            owner_epoch=cd['owner_epoch'], failure_category='PROVIDER_TRANSPORT_ERROR',
            recovery_mode='manual', recovery_id='rec-j-d1',
        )
        self.assertEqual(r_req['status'], 'WAIT_APPROVAL')
        snap_before = build_panel_snapshot(self.coord, 'ai-lib-j')
        self.assertEqual(snap_before['status'], 'ATTENTION_REQUIRED')
        self.assertEqual(snap_before['coverage']['registered_chiefs'], 4)
        self.assertEqual(snap_before['coverage']['monitor_observers'], 1)
        self.assertEqual(snap_before['views']['runtime_storage']['pending_recovery_requests'], 1)

        r_auth, r_appr, r_exec = make_recovery_receipts(
            self.tmp, workspace=self.wt_shared, project_id='ai-lib-j', recovery_id='rec-j-d1',
            old_session_id='chief-d', owner_epoch=cd['owner_epoch'], task_id='TD', goal_id='G2',
            new_session_id='chief-d-v2', new_owner_epoch=cd['owner_epoch'] + 1, tag='j2_rec',
        )
        self.assertEqual(
            approve_recovery_request(self.coord, 'ai-lib-j', 'rec-j-d1', approval_file=r_appr, authorization=r_auth)['status'],
            'APPROVED',
        )
        self.assertEqual(
            execute_approved_recovery(self.coord, 'ai-lib-j', 'rec-j-d1', execution_receipt=r_exec, authorization=r_auth)['status'],
            'EXECUTED',
        )

        # 7. Chief D shuts down -> EXITED; Verified Verifier completes TA; Markdown panel & zero-LLM watch render cleanly!
        agent_heartbeat(self.coord, 'ai-lib-j', 'chief-d', status='EXITED')
        for st in ('WORKING', 'SUBMITTED', 'VERIFYING'):
            transition_coord_task(self.coord, 'ai-lib-j', 'TA', st, owner_epoch=ca['owner_epoch'], owner_session='chief-a')
        vref, vauth = make_verifier_receipt(
            self.tmp, workspace=self.wt_shared, project_id='ai-lib-j', task_id='TA',
            goal_id='G1', owner_epoch=ca['owner_epoch'], candidate_ref='cand-ta-final',
        )
        self.assertEqual(
            transition_coord_task(
                self.coord, 'ai-lib-j', 'TA', 'DONE', owner_epoch=ca['owner_epoch'],
                owner_session='chief-a', verification_ref=vref, authorization=vauth,
            )['status'],
            'OK',
        )

        snap_after = build_panel_snapshot(self.coord, 'ai-lib-j')
        self.assertTrue(snap_after['read_only'])
        self.assertEqual(snap_after['coverage']['observed_active_chiefs'], 3)  # chief-d EXITED!
        md = render_panel_markdown(snap_after)
        self.assertIn('THINK TANK / `ai-lib-j`', md)
        self.assertIn('EXITED', md)

        watch_frames = run_panel_watch(self.coord, 'ai-lib-j', max_ticks=2, interval=0.05, fmt='json', sleep_fn=lambda _: None)
        self.assertEqual(len(watch_frames), 2)
        for wf in watch_frames:
            parsed = json.loads(wf)
            self.assertTrue(parsed['read_only'])
            self.assertEqual(parsed['render']['llm_calls'], 0)


if __name__ == '__main__':
    unittest.main()

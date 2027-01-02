"""v1.6.3 Batch D & E: Substantive evidence gates, Human v2 supersession & Zero-LLM Monitor lifecycle (EVID-01..03, HUMAN-01..02, OBS-01)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'tools'))
sys.path.insert(0, str(REPO_ROOT / 'tests'))

from _trusted_fixtures import make_trusted_approval  # noqa: E402
from tt_coord.context_pack import build_context_pack  # noqa: E402
from tt_coord.importer import import_dispatch_ledger  # noqa: E402
from tt_coord.mailbox import raise_objection, respond_objection, sync_decision_from_review_record  # noqa: E402
from tt_coord.policy import activate_captured_proposal, activate_decision_policy  # noqa: E402
from tt_coord.proposals import capture_decision_proposal  # noqa: E402
from tt_coord.review_scheduler import review_tick  # noqa: E402
from tt_coord.store import (  # noqa: E402
    agent_heartbeat,
    connect,
    init_db,
    register_agent,
    register_project,
    register_source,
    write_tx,
)
from tt_coord.tui_view import build_panel_snapshot  # noqa: E402


def _git_init(repo: Path):
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    subprocess.run(['git', '-C', str(repo), 'config', 'user.email', 't@example.com'], check=True)
    subprocess.run(['git', '-C', str(repo), 'config', 'user.name', 'Test'], check=True)
    (repo / 'README.md').write_text('Just prose, no measurements.\n', encoding='utf-8')
    (repo / 'empty.txt').write_text('', encoding='utf-8')
    (repo / 'bench_probe.py').write_text('print("script only, 10ms budget")\n', encoding='utf-8')
    (repo / 'prose_bench.txt').write_text('p99 latency 0.92us budget 10ms\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'init'], check=True)
    head_sha = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip()
    (repo / 'bench_measured.json').write_text(
        json.dumps({
            'command': 'python3 bench_probe.py --samples 500',
            'exit_code': 0,
            'samples': 500,
            'commit_sha': head_sha,
            'candidate_ref': 'cand-b',
            'metrics': {'p99_us': 0.92, 'budget_us': 10.0},
        }),
        encoding='utf-8',
    )
    subprocess.run(['git', '-C', str(repo), 'add', 'bench_measured.json'], check=True)
    subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'add structured bench'], check=True)


def _proposal_md(decision_id, rev, selected, evidence_refs):
    return '```json\n' + json.dumps({
        'schema_version': 1,
        'kind': 'DECISION_PROPOSAL',
        'decision_id': decision_id,
        'requested_revision': rev,
        'selected': selected,
        'operation': 'in_scope_technical_design',
        'decision_summary': f'Selected {selected}',
        'evidence_refs': evidence_refs,
        'alternative': 'cand-a',
        'crux': 'AC2 vs latency',
        'flip_conditions': ['AC2 failure'],
        'residual_risks': ['Minor dict overhead'],
        'disposition': 'PROPOSED',
    }, indent=2) + '\n```\n'


class TestV163BatchDEEvidenceHumanMonitor(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='tt-v163-de-'))
        os.chmod(self.tmp, 0o700)
        self.home = self.tmp / 'coord'
        self.home.mkdir(mode=0o700)
        self.repo = self.tmp / 'repo'
        _git_init(self.repo)
        self.state_home = self.tmp / 'runtime-state'
        self.state_home.mkdir(mode=0o700)
        os.chmod(self.state_home, 0o700)
        self._old_sh = os.environ.get('TT_STATE_HOME')
        os.environ['TT_STATE_HOME'] = str(self.state_home)

        init_db(self.home)
        self.proj = register_project(self.home, str(self.repo), project_id='proj-de')
        self.wt = self.proj['worktree_id']

        pdir = self.tmp / 'pol'
        pdir.mkdir(mode=0o700)
        os.chmod(pdir, 0o700)
        self.auth = str(pdir / 'auth.json')
        Path(self.auth).write_text(json.dumps({
            'schema_version': 1, 'workspace': str(self.repo),
            'scope': {'project': 'proj-de', 'principal': 'op', 'goal_id': None, 'version': 1},
            'allow_project_drilldown': True, 'permissions': ['minutes', 'decision', 'policy', 'read'],
            'records_dir': str(pdir), 'approval_dir': str(pdir), 'policy_dir': str(pdir),
            'approvers': ['human-owner'],
        }), encoding='utf-8')
        os.chmod(self.auth, 0o600)
        self.pfile = str(pdir / 'pol.json')
        Path(self.pfile).write_text(json.dumps({
            'schema_version': 1, 'policy_id': 'pol-de', 'policy_revision': 1, 'project_id': 'proj-de',
            'approver': 'human-owner', 'autonomy': 'autonomous', 'risk_appetite': 'conservative',
            'architecture': {'priority': 'performance', 'scope_preferences': []},
            'authority': {
                'allowed_roles': ['chief', 'decision-expert'],
                'delegated_decisions': ['in_scope_technical_design', 'selection_between_verified_candidates'],
                'allowed_scope': {'goal_ids': ['G1', 'G10'], 'worktree_ids': [self.wt]},
                'reserved_actions': [], 'valid_until': '2029-01-01T00:00:00Z',
            },
        }), encoding='utf-8')
        os.chmod(self.pfile, 0o600)
        activate_decision_policy(self.home, 'proj-de', self.pfile, authorization=self.auth, workspace=str(self.repo))

        register_agent(self.home, 'proj-de', 'ses-chief-1', 'chief', worktree_id=self.wt, role_revision=1, role_status='VERIFIED')
        register_agent(self.home, 'proj-de', 'ses-de-1', 'decision-expert', worktree_id=self.wt, role_revision=1, role_status='VERIFIED')
        register_agent(self.home, 'proj-de', 'ses-chal-1', 'challenger', worktree_id=self.wt, role_revision=1, role_status='VERIFIED')

    def tearDown(self):
        if self._old_sh is None:
            os.environ.pop('TT_STATE_HOME', None)
        else:
            os.environ['TT_STATE_HOME'] = self._old_sh
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _seed_dispatch(self, did, state='COMPLETED', goal='G1'):
        dpath = self.state_home / 'dispatch-state.json'
        cur = json.loads(dpath.read_text(encoding='utf-8')) if dpath.exists() else {'version': 2, 'dispatches': {}}
        cur['dispatches'][did] = {
            'dispatch_id': did, 'task_id': f'T-{did}', 'goal_id': goal,
            'parent_session_id': 'ses-chief-1', 'child_session_id': 'ses-de-1',
            'agent': 'decision-expert', 'state': state, 'attempts': 1,
        }
        dpath.write_text(json.dumps(cur), encoding='utf-8')
        src = register_source(self.home, 'proj-de', str(dpath), 'dispatch_state', worktree_id=self.wt)
        import_dispatch_ledger(self.home, 'proj-de', source_id=src['source']['source_id'])

    def _seed_review(self, scope_key, status, participants, claimed_by, evidence_digest='ed-1'):
        self._rev_seq = getattr(self, '_rev_seq', 0) + 1
        rid = f'rev-v163-{self._rev_seq}'
        con = connect(self.home, readonly=False)
        try:
            def op(c):
                c.execute(
                    'INSERT INTO review_requests(review_id, project_id, scope_key, work_key, trigger_type, '
                    'evidence_digest, mode, status, claimed_by, child_sessions_json, participants_json, '
                    'created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (rid, 'proj-de', scope_key, f'wk-{rid}', 'MANUAL', evidence_digest, 'observe',
                     status, claimed_by, json.dumps(participants), json.dumps(participants),
                     '2027-01-02T00:00:00Z', '2027-01-02T00:00:00Z'),
                )
            write_tx(con, op)
        finally:
            con.close()
        return rid

    def test_evid01_evid02_evid03_substantive_gates_and_blocking_precedence(self):
        rev_due = self._seed_review('goal:G1', 'DUE', ['ses-chal-1'], 'ses-chal-1', 'ed-due')
        rev_self = self._seed_review('goal:G1', 'COMPLETED', ['ses-de-1'], 'ses-de-1', 'ed-self')
        rev_ok = self._seed_review('goal:G1', 'COMPLETED', ['ses-chal-1'], 'ses-chal-1', 'ed-ok')
        rev_other_goal = self._seed_review('goal:G10', 'COMPLETED', ['ses-chal-1'], 'ses-chal-1', 'ed-g10')

        # EVID-02a: Empty file -> rejected!
        self._seed_dispatch('disp-e1')
        p_empty = capture_decision_proposal(
            self.home, 'proj-de', raw_output=_proposal_md('D-E', 1, 'cand-b', [f'review:{rev_ok}', 'file:empty.txt']),
            parent_session_id='ses-chief-1', decider_session='ses-de-1', dispatch_id='disp-e1', goal_id='G1', worktree_id=self.wt,
        )['proposal']['proposal_id']
        with self.assertRaisesRegex(ValueError, 'empty'):
            activate_captured_proposal(self.home, 'proj-de', p_empty, submitter_session='ses-chief-1', authorization=self.auth, workspace=str(self.repo))

        # EVID-02b: Bare .py script (bench_probe.py) under performance -> REJECTED!
        self._seed_dispatch('disp-e2')
        p_py = capture_decision_proposal(
            self.home, 'proj-de', raw_output=_proposal_md('D-E', 1, 'cand-b', [f'review:{rev_ok}', 'file:bench_probe.py']),
            parent_session_id='ses-chief-1', decider_session='ses-de-1', dispatch_id='disp-e2', goal_id='G1', worktree_id=self.wt,
        )['proposal']['proposal_id']
        with self.assertRaisesRegex(ValueError, 'POLICY_BEHAVIORAL_EVIDENCE_MISSING'):
            activate_captured_proposal(self.home, 'proj-de', p_py, submitter_session='ses-chief-1', authorization=self.auth, workspace=str(self.repo))

        # EVID-02c: Review exists but is DUE (not COMPLETED) under conservative -> REJECTED!
        self._seed_dispatch('disp-e3')
        p_due = capture_decision_proposal(
            self.home, 'proj-de', raw_output=_proposal_md('D-E', 1, 'cand-b', [f'review:{rev_due}', 'file:bench_measured.json']),
            parent_session_id='ses-chief-1', decider_session='ses-de-1', dispatch_id='disp-e3', goal_id='G1', worktree_id=self.wt,
        )['proposal']['proposal_id']
        with self.assertRaisesRegex(ValueError, 'POLICY_BEHAVIORAL_EVIDENCE_MISSING'):
            activate_captured_proposal(self.home, 'proj-de', p_due, submitter_session='ses-chief-1', authorization=self.auth, workspace=str(self.repo))

        # EVID-02d: Same-author self-review (DE reviewing itself) under conservative -> REJECTED!
        self._seed_dispatch('disp-e4')
        p_self = capture_decision_proposal(
            self.home, 'proj-de', raw_output=_proposal_md('D-E', 1, 'cand-b', [f'review:{rev_self}', 'file:bench_measured.json']),
            parent_session_id='ses-chief-1', decider_session='ses-de-1', dispatch_id='disp-e4', goal_id='G1', worktree_id=self.wt,
        )['proposal']['proposal_id']
        with self.assertRaisesRegex(ValueError, 'POLICY_BEHAVIORAL_EVIDENCE_MISSING'):
            activate_captured_proposal(self.home, 'proj-de', p_self, submitter_session='ses-chief-1', authorization=self.auth, workspace=str(self.repo))

        # EVID-02e: Review from another Goal (G10) -> EVIDENCE_SCOPE_MISMATCH!
        self._seed_dispatch('disp-e5')
        p_g10 = capture_decision_proposal(
            self.home, 'proj-de', raw_output=_proposal_md('D-E', 1, 'cand-b', [f'review:{rev_other_goal}', 'file:bench_measured.json']),
            parent_session_id='ses-chief-1', decider_session='ses-de-1', dispatch_id='disp-e5', goal_id='G1', worktree_id=self.wt,
        )['proposal']['proposal_id']
        with self.assertRaisesRegex(ValueError, 'EVIDENCE_SCOPE_MISMATCH'):
            activate_captured_proposal(self.home, 'proj-de', p_g10, submitter_session='ses-chief-1', authorization=self.auth, workspace=str(self.repo))

        # EVID-03: Valid measured benchmark + independent Challenger review STILL blocked by OPEN BLOCKING objection!
        raise_objection(
            self.home, 'proj-de', raised_by_role='challenger', raised_by_session='ses-chal-1',
            severity='BLOCKING', claim='Candidate violates mandatory AC2', evidence_refs=['file:bench_measured.json'],
            impact_refs=['goal:G1'], minimal_check='verify AC2 mutation test', objection_id='obj-ac2',
        )
        self._seed_dispatch('disp-e6')
        p_ok = capture_decision_proposal(
            self.home, 'proj-de', raw_output=_proposal_md('D-E', 1, 'cand-b', [f'review:{rev_ok}', 'file:bench_measured.json']),
            parent_session_id='ses-chief-1', decider_session='ses-de-1', dispatch_id='disp-e6', goal_id='G1', worktree_id=self.wt,
        )['proposal']['proposal_id']
        with self.assertRaisesRegex(ValueError, 'BLOCKING_OBJECTION_UNRESOLVED'):
            activate_captured_proposal(self.home, 'proj-de', p_ok, submitter_session='ses-chief-1', authorization=self.auth, workspace=str(self.repo))

        # EVID-01: Resolve blocking objection -> substantive evidence passes cleanly!
        respond_objection(self.home, 'proj-de', 'obj-ac2', disposition='ACCEPTED',
                          responder_role='decision-expert', responder_session='ses-de-1',
                          reason='Switched to AC2-safe candidate B', evidence_refs=['file:bench_measured.json'])
        act = activate_captured_proposal(self.home, 'proj-de', p_ok, submitter_session='ses-chief-1', authorization=self.auth, workspace=str(self.repo))
        self.assertEqual(act['status'], 'ACTIVATED')
        self.assertIn('file_measured', act['verified_evidence_kinds'])
        self.assertIn('review_completed_independent', act['verified_evidence_kinds'])

        # HUMAN-01 & HUMAN-02: Trusted Human v2 supersedes POLICY_AUTHORIZED v1; Context Pack injects ONLY v2; G10 isolated!
        au_h, rc_h, _ = make_trusted_approval(
            self.tmp / 'hum-v2', self.repo, project_id='proj-de', goal_id='G1',
            decision_id='D-E', decision_text='Human operator overrides to cand-c', version=2, approval_ref='APR-H2',
        )
        hum = sync_decision_from_review_record(self.home, 'proj-de', rc_h, authorization=au_h, workspace=str(self.repo))
        self.assertEqual(hum['trust_status'], 'VERIFIED_HUMAN')
        cp_g1 = build_context_pack(self.home, 'proj-de', goal_id='G1', persist=False)['pack']
        self.assertEqual(len(cp_g1['approved_decisions']), 1)
        self.assertEqual(cp_g1['approved_decisions'][0]['revision'], 2)
        self.assertEqual(cp_g1['approved_decisions'][0]['trust_status'], 'VERIFIED_HUMAN')
        cp_g10 = build_context_pack(self.home, 'proj-de', goal_id='G10', persist=False)['pack']
        self.assertEqual(cp_g10['approved_decisions'], [], 'Human correction on G1 must not bleed into G10')

        # Policy v3 CANNOT silently overwrite VERIFIED_HUMAN v2!
        self._seed_dispatch('disp-e7')
        p_r3 = capture_decision_proposal(
            self.home, 'proj-de', raw_output=_proposal_md('D-E', 3, 'cand-b', [f'review:{rev_ok}', 'file:bench_measured.json']),
            parent_session_id='ses-chief-1', decider_session='ses-de-1', dispatch_id='disp-e7', goal_id='G1', worktree_id=self.wt,
        )['proposal']['proposal_id']
        with self.assertRaisesRegex(ValueError, 'HUMAN_DECISION_PROTECTED'):
            activate_captured_proposal(self.home, 'proj-de', p_r3, submitter_session='ses-chief-1', authorization=self.auth, workspace=str(self.repo))

    def test_obs01_zero_llm_monitor_lifecycle_and_attention_states(self):
        self._seed_dispatch('disp-ok', state='COMPLETED')
        self._seed_dispatch('disp-fail', state='DISPATCH_FAILED')
        agent_heartbeat(self.home, 'proj-de', 'ses-de-1', status='EXITED', worktree_id=self.wt)
        capture_decision_proposal(
            self.home, 'proj-de', raw_output=_proposal_md('D-OBS', 1, 'cand-b', ['file:bench_measured.json']),
            parent_session_id='ses-chief-1', decider_session='ses-de-1', dispatch_id='disp-ok', goal_id='G1', worktree_id=self.wt,
        )
        snap = build_panel_snapshot(self.home, 'proj-de')
        self.assertTrue(snap['read_only'])
        self.assertEqual(snap['status'], 'ATTENTION_REQUIRED', 'DISPATCH_FAILED must never show false OK/green')
        rev_v = snap['views']['review']
        self.assertEqual(rev_v['decision_proposals']['total'], 1)
        self.assertEqual(rev_v['decision_proposals']['pending_activation'], 1)
        self.assertIn('decision-ref submit', rev_v['decision_proposals']['recent'][0]['next_action'])
        self.assertEqual(rev_v['dispatch_summary'].get('DISPATCH_FAILED'), 1)
        self.assertEqual(rev_v['dispatch_summary'].get('COMPLETED'), 1)
        de_ag = [a for a in snap['views']['overview_agents']['agents'] if a['agent_instance_id'] == 'ses-de-1'][0]
        self.assertEqual(de_ag['display_status'], 'EXITED', 'EXITED must stay distinct from STALE')


if __name__ == '__main__':
    unittest.main()

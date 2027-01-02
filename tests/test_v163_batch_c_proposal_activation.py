"""v1.6.3 Batch C (P0-C): Controlled proposal activation, delayed EXITED DE, content-addressed immutable files, CAS & crash recovery (PROP-03..05, ACT-01..05)."""
import concurrent.futures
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

from goal_loop_v2.review_records import AUTHORIZATION_ENV  # noqa: E402
from tt_coord.importer import import_dispatch_ledger  # noqa: E402
from tt_coord.policy import (  # noqa: E402
    activate_captured_proposal,
    activate_decision_policy,
    revoke_decision_policy,
    submit_policy_decision,
)
from tt_coord.proposals import capture_decision_proposal  # noqa: E402
from tt_coord.store import (  # noqa: E402
    agent_heartbeat,
    connect,
    init_db,
    register_agent,
    register_project,
    register_source,
)

TT = str(REPO_ROOT / 'tools' / 'tt')


def _git_init(repo: Path):
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    subprocess.run(['git', '-C', str(repo), 'config', 'user.email', 't@example.com'], check=True)
    subprocess.run(['git', '-C', str(repo), 'config', 'user.name', 'Test'], check=True)
    (repo / 'README.md').write_text('demo\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'init'], check=True)
    head_sha = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip()
    (repo / 'bench_result.json').write_text(
        json.dumps({
            'command': 'python3 bench.py --candidate candidate-b',
            'exit_code': 0,
            'samples': 1000,
            'commit_sha': head_sha,
            'candidate_ref': 'candidate-b',
            'metrics': {'p99_us': 0.85, 'budget_us': 10.0},
        }),
        encoding='utf-8',
    )
    subprocess.run(['git', '-C', str(repo), 'add', 'bench_result.json'], check=True)
    subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'add structured bench'], check=True)


def _make_policy_fixture(pdir: Path, repo: Path, *, project_id: str, worktree_id: str,
                         policy_id='pol-c', revision=1, autonomy='autonomous',
                         risk_appetite='balanced', arch_priority='performance',
                         allowed_goals=('G1',), valid_until='2029-01-01T00:00:00Z'):
    pdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(pdir, 0o700)
    auth = pdir / f'auth-{policy_id}-r{revision}.json'
    auth.write_text(json.dumps({
        'schema_version': 1,
        'workspace': str(repo),
        'scope': {'project': project_id, 'principal': 'op', 'goal_id': None, 'version': 1},
        'allow_project_drilldown': True,
        'permissions': ['minutes', 'decision', 'policy', 'read'],
        'records_dir': str(pdir),
        'approval_dir': str(pdir),
        'policy_dir': str(pdir),
        'approvers': ['human-owner'],
    }), encoding='utf-8')
    os.chmod(auth, 0o600)
    pfile = pdir / f'policy-{policy_id}-r{revision}.json'
    pfile.write_text(json.dumps({
        'schema_version': 1,
        'policy_id': policy_id,
        'policy_revision': revision,
        'project_id': project_id,
        'approver': 'human-owner',
        'autonomy': autonomy,
        'risk_appetite': risk_appetite,
        'architecture': {'priority': arch_priority, 'scope_preferences': []},
        'authority': {
            'allowed_roles': ['chief', 'decision-expert'],
            'delegated_decisions': ['in_scope_technical_design', 'selection_between_verified_candidates'],
            'allowed_scope': {'goal_ids': list(allowed_goals), 'worktree_ids': [worktree_id]},
            'reserved_actions': [],
            'valid_until': valid_until,
        },
    }), encoding='utf-8')
    os.chmod(pfile, 0o600)
    return str(auth), str(pfile)


def _proposal_text(decision_id='D-C1', rev=1, selected='candidate-b', ev_refs=None):
    return '```json\n' + json.dumps({
        'schema_version': 1,
        'kind': 'DECISION_PROPOSAL',
        'decision_id': decision_id,
        'requested_revision': rev,
        'selected': selected,
        'operation': 'in_scope_technical_design',
        'decision_summary': f'Select {selected} based on measured benchmark.',
        'evidence_refs': ev_refs if ev_refs is not None else ['file:bench_result.json'],
        'alternative': 'candidate-a',
        'crux': 'Latency vs mutability',
        'flip_conditions': ['Regression > 10us'],
        'residual_risks': ['Cache miss'],
        'disposition': 'PROPOSED',
    }, indent=2) + '\n```\n'


class TestV163BatchCProposalActivation(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='tt-v163-c-'))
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
        self.proj = register_project(self.home, str(self.repo), project_id='proj-c')
        self.wt = self.proj['worktree_id']
        self.auth, self.pfile = _make_policy_fixture(
            self.tmp / 'pol', self.repo, project_id='proj-c', worktree_id=self.wt,
        )
        activate_decision_policy(self.home, 'proj-c', self.pfile, authorization=self.auth, workspace=str(self.repo))
        register_agent(self.home, 'proj-c', 'ses-chief-1', 'chief', worktree_id=self.wt,
                       role_revision=1, role_status='VERIFIED')
        register_agent(self.home, 'proj-c', 'ses-de-1', 'decision-expert', worktree_id=self.wt,
                       role_revision=1, role_status='VERIFIED')

    def tearDown(self):
        if self._old_sh is None:
            os.environ.pop('TT_STATE_HOME', None)
        else:
            os.environ['TT_STATE_HOME'] = self._old_sh
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _seed_dispatch(self, dispatch_id='disp-c-1', child='ses-de-1', parent='ses-chief-1',
                       goal='G1', task='T-DE-C1', state='COMPLETED', attempt=1):
        dpath = self.state_home / 'dispatch-state.json'
        cur = json.loads(dpath.read_text(encoding='utf-8')) if dpath.exists() else {'version': 2, 'dispatches': {}}
        cur['dispatches'][dispatch_id] = {
            'dispatch_id': dispatch_id, 'task_id': task, 'goal_id': goal,
            'parent_session_id': parent, 'child_session_id': child,
            'agent': 'decision-expert', 'state': state, 'attempts': attempt,
        }
        dpath.write_text(json.dumps(cur), encoding='utf-8')
        src = register_source(self.home, 'proj-c', str(dpath), 'dispatch_state', worktree_id=self.wt)
        import_dispatch_ledger(self.home, 'proj-c', source_id=src['source']['source_id'])

    def test_prop04_act01_act03_delayed_exited_de_and_cli_submit_idempotent(self):
        self._seed_dispatch('disp-c-1', child='ses-de-1', state='COMPLETED')
        cap = capture_decision_proposal(
            self.home, 'proj-c',
            raw_output=_proposal_text('D-C1', 1, 'candidate-b'),
            parent_session_id='ses-chief-1', decider_session='ses-de-1',
            dispatch_id='disp-c-1', attempt_no=1, goal_id='G1', task_id='T-DE-C1',
            worktree_id=self.wt, completion_status='COMPLETED',
        )
        pid = cap['proposal']['proposal_id']

        # PROP-04: DE exits cleanly BEFORE Chief requests activation!
        agent_heartbeat(self.home, 'proj-c', 'ses-de-1', status='EXITED', worktree_id=self.wt)

        # PROP-05: Online direct MCP submit MUST still reject EXITED DE!
        with self.assertRaisesRegex(ValueError, 'EXITED_DECIDER_SESSION'):
            submit_policy_decision(
                self.home, 'proj-c', decider_session='ses-de-1',
                decision_id='D-ONLINE', revision=1, scope_level='goal', scope_ref='G1',
                operation='in_scope_technical_design', selected='candidate-b',
                dispatch_receipt_id='disp-c-1', evidence_refs=['file:bench_result.json'],
                worktree_id=self.wt, authorization=self.auth, workspace=str(self.repo),
            )

        # ACT-01: Controlled CLI `decision-ref submit --proposal-id` activates cleanly!
        env = {**os.environ, 'TT_COORD_HOME': str(self.home), AUTHORIZATION_ENV: self.auth}
        proc = subprocess.run(
            ['python3', '-B', TT, 'coord', 'decision-ref', 'submit',
             '--project', 'proj-c', '--proposal-id', pid,
             '--submitter-session', 'ses-chief-1', '--workspace', str(self.repo)],
            env=env, capture_output=True, text=True, check=True,
        )
        res = json.loads(proc.stdout)
        self.assertEqual(res['status'], 'ACTIVATED', res)
        self.assertEqual(res['proof_kind'], 'POLICY_AUTHORIZED')
        self.assertEqual(res['proposal_id'], pid)
        win_path = Path(res['authority_path'])
        self.assertTrue(win_path.is_file())
        win_bytes = win_path.read_bytes()

        # ACT-03: Repeat same submit -> IDEMPOTENT_REPLAY with exact same durable receipt & unchanged file!
        res2 = activate_captured_proposal(
            self.home, 'proj-c', pid, submitter_session='ses-chief-1',
            authorization=self.auth, workspace=str(self.repo),
        )
        self.assertEqual(res2['status'], 'IDEMPOTENT_REPLAY')
        self.assertEqual(res2['content_sha256'], res['content_sha256'])
        self.assertEqual(res2['authority_path'], res['authority_path'])
        self.assertEqual(win_path.read_bytes(), win_bytes)

        # CLI MUST reject any attempt to inject raw decision/caller args into `decision-ref submit`!
        bad_cli = subprocess.run(
            ['python3', '-B', TT, 'coord', 'decision-ref', 'submit',
             '--project', 'proj-c', '--proposal-id', pid, '--caller-session', 'ses-de-1'],
            env=env, capture_output=True, text=True,
        )
        self.assertNotEqual(bad_cli.returncode, 0)
        self.assertIn('CONTROLLED_SUBMIT_FORBIDS_RAW_DECISION_ARGS', bad_cli.stdout)

    def test_prop05_act02_abnormal_de_uncompleted_dispatch_consultative_and_revoked_policy(self):
        # Uncompleted dispatch (DISPATCHED, not COMPLETED) rejected on delayed activation
        self._seed_dispatch('disp-incomplete', child='ses-de-1', state='DISPATCHED')
        cap_inc = capture_decision_proposal(
            self.home, 'proj-c', raw_output=_proposal_text('D-INC', 1, 'candidate-b'),
            parent_session_id='ses-chief-1', decider_session='ses-de-1',
            dispatch_id='disp-incomplete', goal_id='G1', worktree_id=self.wt,
        )
        with self.assertRaisesRegex(ValueError, 'DISPATCH_NOT_COMPLETED'):
            activate_captured_proposal(
                self.home, 'proj-c', cap_inc['proposal']['proposal_id'],
                submitter_session='ses-chief-1', authorization=self.auth, workspace=str(self.repo),
            )

        # Abnormal BLOCKED DE status rejected even with COMPLETED dispatch
        self._seed_dispatch('disp-abn', child='ses-de-1', state='COMPLETED')
        cap_abn = capture_decision_proposal(
            self.home, 'proj-c', raw_output=_proposal_text('D-ABN', 1, 'candidate-b'),
            parent_session_id='ses-chief-1', decider_session='ses-de-1',
            dispatch_id='disp-abn', goal_id='G1', worktree_id=self.wt,
        )
        agent_heartbeat(self.home, 'proj-c', 'ses-de-1', status='BLOCKED', worktree_id=self.wt)
        with self.assertRaisesRegex(ValueError, 'DE_ABNORMAL_TERMINATION'):
            activate_captured_proposal(
                self.home, 'proj-c', cap_abn['proposal']['proposal_id'],
                submitter_session='ses-chief-1', authorization=self.auth, workspace=str(self.repo),
            )
        agent_heartbeat(self.home, 'proj-c', 'ses-de-1', status='EXITED', worktree_id=self.wt)

        # Revoked policy -> rejected
        revoke_decision_policy(self.home, 'proj-c', 'pol-c', authorization=self.auth, workspace=str(self.repo))
        with self.assertRaisesRegex(ValueError, 'POLICY_UNAVAILABLE'):
            activate_captured_proposal(
                self.home, 'proj-c', cap_abn['proposal']['proposal_id'],
                submitter_session='ses-chief-1', authorization=self.auth, workspace=str(self.repo),
            )

        # Consultative policy -> rejected (AUTONOMY_INSUFFICIENT)
        auth_cons, pfile_cons = _make_policy_fixture(
            self.tmp / 'pol-cons', self.repo, project_id='proj-c', worktree_id=self.wt,
            policy_id='pol-cons', revision=1, autonomy='consultative',
        )
        activate_decision_policy(self.home, 'proj-c', pfile_cons, authorization=auth_cons, workspace=str(self.repo))
        with self.assertRaisesRegex(ValueError, 'AUTONOMY_INSUFFICIENT'):
            activate_captured_proposal(
                self.home, 'proj-c', cap_abn['proposal']['proposal_id'],
                submitter_session='ses-chief-1', policy_id='pol-cons', authorization=auth_cons, workspace=str(self.repo),
            )

    def test_act04_act05_immutable_winner_preserved_on_conflict_and_crash_recovery(self):
        self._seed_dispatch('disp-win', child='ses-de-1', state='COMPLETED')
        self._seed_dispatch('disp-lose', child='ses-de-1', state='COMPLETED')

        cap_win = capture_decision_proposal(
            self.home, 'proj-c', raw_output=_proposal_text('D-CAS', 1, 'candidate-b'),
            parent_session_id='ses-chief-1', decider_session='ses-de-1',
            dispatch_id='disp-win', goal_id='G1', worktree_id=self.wt,
        )
        cap_lose = capture_decision_proposal(
            self.home, 'proj-c', raw_output=_proposal_text('D-CAS', 1, 'candidate-a'),
            parent_session_id='ses-chief-1', decider_session='ses-de-1',
            dispatch_id='disp-lose', goal_id='G1', worktree_id=self.wt,
        )

        # ACT-05: Crash point BEFORE DB commit -> no ghost APPROVED row, orphan temp cleaned up, retry succeeds!
        def crash_before_commit(point):
            if point == 'before_db_commit':
                raise RuntimeError('SIMULATED_CRASH_BEFORE_COMMIT')

        with self.assertRaisesRegex(RuntimeError, 'SIMULATED_CRASH_BEFORE_COMMIT'):
            activate_captured_proposal(
                self.home, 'proj-c', cap_win['proposal']['proposal_id'],
                submitter_session='ses-chief-1', authorization=self.auth, workspace=str(self.repo),
                _fault_hook=crash_before_commit,
            )
        con = connect(self.home, readonly=True)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM decision_refs WHERE decision_id='D-CAS'").fetchone()[0], 0)
        con.close()

        # Retry after crash succeeds cleanly (without re-dispatching DE!)
        win_res = activate_captured_proposal(
            self.home, 'proj-c', cap_win['proposal']['proposal_id'],
            submitter_session='ses-chief-1', authorization=self.auth, workspace=str(self.repo),
        )
        self.assertEqual(win_res['status'], 'ACTIVATED')
        win_file = Path(win_res['authority_path'])
        win_content = win_file.read_bytes()

        # ACT-04: Conflicting proposal for SAME (D-CAS, r1) MUST return DECISION_CONFLICT
        # and MUST NOT overwrite or delete the winner's immutable file!
        lose_res = activate_captured_proposal(
            self.home, 'proj-c', cap_lose['proposal']['proposal_id'],
            submitter_session='ses-chief-1', authorization=self.auth, workspace=str(self.repo),
        )
        self.assertEqual(lose_res['status'], 'DECISION_CONFLICT')
        self.assertTrue(win_file.is_file(), 'Conflicting submission must NEVER delete winner file!')
        self.assertEqual(win_file.read_bytes(), win_content, 'Conflicting submission must NEVER overwrite winner file!')

        # Stale expected_revision fails without touching winner file
        self._seed_dispatch('disp-r2', child='ses-de-1', state='COMPLETED')
        cap_r2 = capture_decision_proposal(
            self.home, 'proj-c', raw_output=_proposal_text('D-CAS', 2, 'candidate-b-v2'),
            parent_session_id='ses-chief-1', decider_session='ses-de-1',
            dispatch_id='disp-r2', goal_id='G1', worktree_id=self.wt,
        )
        with self.assertRaisesRegex(ValueError, 'CAS_REVISION_CONFLICT'):
            activate_captured_proposal(
                self.home, 'proj-c', cap_r2['proposal']['proposal_id'],
                submitter_session='ses-chief-1', expected_revision=0, authorization=self.auth, workspace=str(self.repo),
            )
        self.assertTrue(win_file.is_file())

        # ACT-04 concurrent race on r2 from two threads -> exactly one ACTIVATED, one DECISION_CONFLICT, winner intact!
        self._seed_dispatch('disp-r2b', child='ses-de-1', state='COMPLETED')
        cap_r2b = capture_decision_proposal(
            self.home, 'proj-c', raw_output=_proposal_text('D-CAS', 2, 'candidate-c-v2'),
            parent_session_id='ses-chief-1', decider_session='ses-de-1',
            dispatch_id='disp-r2b', goal_id='G1', worktree_id=self.wt,
        )
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(
                activate_captured_proposal, self.home, 'proj-c', cap_r2['proposal']['proposal_id'],
                submitter_session='ses-chief-1', expected_revision=1, authorization=self.auth, workspace=str(self.repo),
            )
            f2 = pool.submit(
                activate_captured_proposal, self.home, 'proj-c', cap_r2b['proposal']['proposal_id'],
                submitter_session='ses-chief-1', expected_revision=1, authorization=self.auth, workspace=str(self.repo),
            )
            r_a, r_b = f1.result(), f2.result()
        statuses = sorted([r_a['status'], r_b['status']])
        self.assertEqual(statuses, ['ACTIVATED', 'DECISION_CONFLICT'], (r_a, r_b))
        r2_winner = r_a if r_a['status'] == 'ACTIVATED' else r_b
        self.assertTrue(Path(r2_winner['authority_path']).is_file())


if __name__ == '__main__':
    unittest.main()

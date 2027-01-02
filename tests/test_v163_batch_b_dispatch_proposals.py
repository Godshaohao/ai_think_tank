"""v1.6.3 Batch B (P0-B): Schema v7 migration, monotonic dispatch sync & strict Proposal capture (DISP-01..03, PROP-01..05)."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'tools'))

from tt_coord.importer import import_dispatch_ledger  # noqa: E402
from tt_coord.migrate import migrate_v1_to_v2  # noqa: E402
from tt_coord.proposals import (  # noqa: E402
    capture_decision_proposal,
    get_decision_proposal,
    list_decision_proposals,
    parse_decision_proposal_block,
)
from tt_coord.store import (  # noqa: E402
    SCHEMA_VERSION,
    connect,
    init_db,
    register_agent,
    register_project,
    register_source,
)


def _git_init(repo: Path):
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    subprocess.run(['git', '-C', str(repo), 'config', 'user.email', 't@example.com'], check=True)
    subprocess.run(['git', '-C', str(repo), 'config', 'user.name', 'Test'], check=True)
    (repo / 'README.md').write_text('demo\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'init'], check=True)


def _valid_proposal_md(decision_id='D-B1', selected='candidate-b', extra=None):
    obj = {
        'schema_version': 1,
        'kind': 'DECISION_PROPOSAL',
        'decision_id': decision_id,
        'requested_revision': 1,
        'selected': selected,
        'operation': 'in_scope_technical_design',
        'decision_summary': 'Select candidate-b because AC2 requires preserving mutable DATA semantics.',
        'evidence_refs': ['experiment:EXP-001', 'review:REV-001'],
        'alternative': 'candidate-a',
        'crux': 'Mutable DATA invalidation cost',
        'flip_conditions': ['Measured benchmark violates AC3 budget'],
        'residual_risks': ['Cache invalidation overhead'],
        'disposition': 'PROPOSED',
    }
    if extra:
        obj.update(extra)
    return f"Deliberation complete.\n\n```json\n{json.dumps(obj, indent=2)}\n```\n"


class TestV163BatchBDispatchAndProposals(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='tt-v163-b-'))
        os.chmod(self.tmp, 0o700)
        self.home = self.tmp / 'coord'
        self.home.mkdir(mode=0o700)
        self.repo = self.tmp / 'repo'
        _git_init(self.repo)
        init_db(self.home)
        self.proj = register_project(self.home, str(self.repo), project_id='proj-b')
        self.wt = self.proj['worktree_id']

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _register_verified_de(self, sid='ses-de-1', rev=2):
        register_agent(
            self.home, 'proj-b', sid, 'decision-expert',
            worktree_id=self.wt, status='IDLE',
            role_revision=rev, role_status='VERIFIED',
            role_provenance={'source': 'session.context'},
        )

    def test_schema_v6_to_v7_additive_migration_preserves_data(self):
        self.assertEqual(SCHEMA_VERSION, 7)
        # Simulate a v6 DB (drop decision_proposals & set user_version=6)
        con = connect(self.home, readonly=False)
        con.execute('DROP TABLE decision_proposals')
        con.execute('PRAGMA user_version = 6')
        con.commit()
        con.close()

        mig = migrate_v1_to_v2(self.home, backup_dir=self.tmp / 'backups')
        self.assertEqual(mig['status'], 'MIGRATED')
        self.assertEqual(mig['from_version'], 6)
        self.assertEqual(mig['schema_version'], 7)
        self.assertTrue(Path(mig['backup_path']).is_file())

        con2 = connect(self.home, readonly=True)
        tbl = con2.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='decision_proposals'"
        ).fetchone()
        self.assertIsNotNone(tbl)
        con2.close()

    def test_disp02_disp03_monotonic_state_and_cross_source_conflict(self):
        # Verify private local TT_STATE_HOME outside repo works securely for dispatch_state sources
        state_home = self.tmp / 'runtime-state'
        state_home.mkdir(mode=0o700)
        os.chmod(state_home, 0o700)
        old_sh = os.environ.get('TT_STATE_HOME')
        os.environ['TT_STATE_HOME'] = str(state_home)
        try:
            d1 = state_home / 'state-a' / 'dispatch-state.json'
            d1.parent.mkdir(mode=0o700)
            d1.write_text(json.dumps({
                'version': 2,
                'dispatches': {
                    'disp-1': {
                        'dispatch_id': 'disp-1',
                        'task_id': 'T-DE-1',
                        'goal_id': 'G1',
                        'parent_session_id': 'ses-chief-1',
                        'child_session_id': 'ses-de-1',
                        'agent': 'decision-expert',
                        'state': 'COMPLETED',
                        'attempts': 1,
                    }
                }
            }), encoding='utf-8')
            s1 = register_source(self.home, 'proj-b', str(d1), 'dispatch_state', worktree_id=self.wt)
            res1 = import_dispatch_ledger(self.home, 'proj-b', source_id=s1['source']['source_id'])
            self.assertEqual(res1['status'], 'OK')
            self.assertEqual(res1['attempts_recorded'], 1)

            # DISP-02: Older snapshot trying to regress COMPLETED -> DISPATCHED must be ignored!
            d1.write_text(json.dumps({
                'version': 2,
                'dispatches': {
                    'disp-1': {
                        'dispatch_id': 'disp-1',
                        'task_id': 'T-DE-1',
                        'goal_id': 'G1',
                        'parent_session_id': 'ses-chief-1',
                        'child_session_id': 'ses-de-1',
                        'agent': 'decision-expert',
                        'state': 'DISPATCHED',
                        'attempts': 1,
                    }
                }
            }), encoding='utf-8')
            res2 = import_dispatch_ledger(self.home, 'proj-b', source_id=s1['source']['source_id'])
            self.assertEqual(res2['status'], 'OK')
            self.assertEqual(res2['regressed_skipped'], 1)
            con = connect(self.home, readonly=True)
            row = con.execute("SELECT state, child_session_id FROM dispatch_attempts WHERE dispatch_id='disp-1'").fetchone()
            self.assertEqual(row['state'], 'COMPLETED', 'Stale snapshot must never regress COMPLETED -> DISPATCHED')
            self.assertEqual(row['child_session_id'], 'ses-de-1')
            con.close()

            # DISP-03: Different source claiming same (disp-1, attempt 1) with conflicting child_session_id -> DEGRADED conflict!
            d2 = state_home / 'state-b' / 'dispatch-state.json'
            d2.parent.mkdir(mode=0o700)
            d2.write_text(json.dumps({
                'version': 2,
                'dispatches': {
                    'disp-1': {
                        'dispatch_id': 'disp-1',
                        'task_id': 'T-DE-1',
                        'goal_id': 'G1',
                        'parent_session_id': 'ses-chief-2',
                        'child_session_id': 'ses-de-forged',
                        'agent': 'decision-expert',
                        'state': 'COMPLETED',
                        'attempts': 1,
                    }
                }
            }), encoding='utf-8')
            s2 = register_source(self.home, 'proj-b', str(d2), 'dispatch_state', worktree_id=self.wt)
            res3 = import_dispatch_ledger(self.home, 'proj-b', source_id=s2['source']['source_id'])
            self.assertEqual(res3['status'], 'DEGRADED')
            self.assertTrue(any(c['code'] == 'DISPATCH_CROSS_SOURCE_CONFLICT' for c in res3['conflicts']))
        finally:
            if old_sh is None:
                os.environ.pop('TT_STATE_HOME', None)
            else:
                os.environ['TT_STATE_HOME'] = old_sh

    def test_prop01_prop02_strict_parser_and_capture_provenance(self):
        self._register_verified_de('ses-de-1', rev=3)
        raw = _valid_proposal_md('D-B1', 'candidate-b')
        cap = capture_decision_proposal(
            self.home, 'proj-b',
            raw_output=raw,
            parent_session_id='ses-chief-1',
            decider_session='ses-de-1',
            dispatch_id='disp-de-1',
            attempt_no=1,
            host_instance_id='host-1',
            call_id='call-1',
            goal_id='G1',
            task_id='T-DE-1',
            worktree_id=self.wt,
            candidate_ref='cand-sha-1',
            completion_status='COMPLETED',
        )
        self.assertEqual(cap['status'], 'CAPTURED', cap)
        prop = cap['proposal']
        self.assertTrue(prop['proposal_id'].startswith('PROP-'))
        self.assertEqual(prop['decider_role'], 'decision-expert')
        self.assertEqual(prop['decider_role_revision'], 3)
        self.assertEqual(prop['scope_level'], 'goal')
        self.assertEqual(prop['scope_ref'], 'G1')

        # Replay exact same proposal -> IDEMPOTENT_REPLAY
        cap_rep = capture_decision_proposal(
            self.home, 'proj-b',
            raw_output=raw,
            parent_session_id='ses-chief-1',
            decider_session='ses-de-1',
            dispatch_id='disp-de-1',
            attempt_no=1,
            host_instance_id='host-1',
            call_id='call-1',
            goal_id='G1',
            task_id='T-DE-1',
            worktree_id=self.wt,
            candidate_ref='cand-sha-1',
            completion_status='COMPLETED',
        )
        self.assertEqual(cap_rep['status'], 'IDEMPOTENT_REPLAY')
        self.assertEqual(cap_rep['proposal']['proposal_id'], prop['proposal_id'])

        # PROP-03: Attempting to overwrite same dispatch_id#attempt with modified selected -> PROPOSAL_IMMUTABLE_CONFLICT
        tampered = _valid_proposal_md('D-B1', 'candidate-a')
        cap_conflict = capture_decision_proposal(
            self.home, 'proj-b',
            raw_output=tampered,
            parent_session_id='ses-chief-1',
            decider_session='ses-de-1',
            dispatch_id='disp-de-1',
            attempt_no=1,
            host_instance_id='host-1',
            call_id='call-1',
            goal_id='G1',
            task_id='T-DE-1',
            worktree_id=self.wt,
            completion_status='COMPLETED',
        )
        self.assertEqual(cap_conflict['status'], 'REJECTED')
        self.assertEqual(cap_conflict['code'], 'PROPOSAL_IMMUTABLE_CONFLICT')

        # Verify query APIs
        got = get_decision_proposal(self.home, 'proj-b', prop['proposal_id'])
        self.assertEqual(got['status'], 'OK')
        self.assertEqual(got['proposal']['selected'], 'candidate-b')
        lst = list_decision_proposals(self.home, 'proj-b', decision_id='D-B1')
        self.assertEqual(lst['total'], 1)

        # PROP-02 negative parser cases
        self.assertEqual(parse_decision_proposal_block('<｜DSML｜invoke name="read">')['code'], 'PROPOSAL_RAW_DSML_REJECTED')
        self.assertEqual(parse_decision_proposal_block(_valid_proposal_md('D-1') + _valid_proposal_md('D-2'))['code'], 'PROPOSAL_AMBIGUOUS_MULTIPLE')
        self.assertEqual(parse_decision_proposal_block('```json\n{"schema_version": 1, "kind": "DECISION_PROPOSAL"\n```')['code'], 'PROPOSAL_INVALID_JSON')
        self.assertEqual(parse_decision_proposal_block(_valid_proposal_md('D-1', extra={'decider_session': 'ses-fake'}))['code'], 'PROPOSAL_FORGED_IDENTITY_FIELD')
        self.assertEqual(parse_decision_proposal_block(_valid_proposal_md('D-1', extra={'disposition': 'POLICY_AUTHORIZED'}))['code'], 'PROPOSAL_INVALID_DISPOSITION')

        # Non-completed DE or non-DE role rejected
        not_done = capture_decision_proposal(
            self.home, 'proj-b', raw_output=raw,
            parent_session_id='ses-chief-1', decider_session='ses-de-1',
            completion_status='TIMEOUT',
        )
        self.assertEqual(not_done['code'], 'DE_NOT_COMPLETED')

        register_agent(self.home, 'proj-b', 'ses-chief-1', 'chief', role_revision=1, role_status='VERIFIED')
        wrong_role = capture_decision_proposal(
            self.home, 'proj-b', raw_output=raw,
            parent_session_id='ses-chief-2', decider_session='ses-chief-1',
            completion_status='COMPLETED',
        )
        self.assertEqual(wrong_role['code'], 'DECIDER_ROLE_NOT_VERIFIED')


if __name__ == '__main__':
    unittest.main()

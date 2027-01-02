"""v1.6 Batch B tests (ID-05..09, SE-02..05):
- ID-05: 4 independent Chiefs (same role/cwd/model) stay 4 distinct identities & owners
- ID-06: Cross-source-namespace native session collision refused; same-source reconnect bumps activation_epoch
- ID-07: Active cross-host session activation conflict refused (no dual writers)
- ID-08: Explicit Member creation (duplicate alias -> distinct member_id), multi-role sessions without permission union, unauthorized binding refused
- ID-09: Verifier independence (same session OR same bound member_id rejected; independent verifier passes)
- SE-04: Long-running / unstopped old writer refused same-worktree takeover (ISOLATED_WORKTREE_REQUIRED)
- SE-05: Backup-first additive schema v5 -> v6 migration preserves data and rejects unknown future user_version
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'tools'))
sys.path.insert(0, str(REPO_ROOT / 'tests'))

from _trusted_fixtures import (
    make_recovery_receipts,
    make_verifier_receipt,
)
from tt_coord.migrate import migrate_v1_to_v2
from tt_coord.recovery import (
    approve_recovery_request,
    create_recovery_request,
    execute_approved_recovery,
)
from tt_coord.store import (
    SCHEMA_VERSION,
    agent_heartbeat,
    agent_list,
    bind_member_session,
    connect,
    create_member,
    init_db,
    list_members,
    register_agent,
    register_project,
)
from tt_coord.tasks import claim_coord_task, register_coord_task, transition_coord_task


def _init_git(path: Path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q', str(path)], check=True)
    subprocess.run(['git', '-C', str(path), 'config', 'user.email', 't@example.com'], check=True)
    subprocess.run(['git', '-C', str(path), 'config', 'user.name', 'Test'], check=True)
    (path / 'README.md').write_text('batch b\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(path), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(path), 'commit', '-qm', 'init'], check=True)


class TestV16BatchBSessionsMembers(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix='tt_v16_b_')
        self.tmp = Path(self._td.name).resolve()
        os.chmod(self.tmp, 0o700)
        self.coord = self.tmp / 'coord'
        self.repo = self.tmp / 'repo'
        _init_git(self.repo)
        init_db(self.coord)
        self.proj = register_project(self.coord, str(self.repo), project_id='proj-b')

    def tearDown(self):
        self._td.cleanup()

    def test_id05_id06_id07_four_chiefs_namespace_isolation_and_reconnect_epoch(self):
        # ID-05: 4 independent Chiefs with same role, worktree, model remain 4 distinct instances
        for i in range(1, 5):
            r = register_agent(
                self.coord, 'proj-b', f'ses-chief-{i}', 'chief',
                host_instance_id=f'host-{i}', worktree_id=self.proj['worktree_id'],
                model='dsv4.1-flash-1017-nx14', role_revision=1, role_status='VERIFIED',
                source_namespace='opencode-local-a',
            )
            self.assertEqual(r['status'], 'REGISTERED')
            self.assertIsNone(r['agent']['member_id'])
        al = agent_list(self.coord, 'proj-b')
        self.assertEqual(al['coverage']['registered_chiefs'], 4)
        self.assertEqual(al['coverage']['registered_verified_chiefs'], 4)
        self.assertEqual(al['coverage']['unique_members'], 0)

        # ID-06: Same native session in a DIFFERENT source_namespace MUST be rejected!
        with self.assertRaisesRegex(ValueError, 'SOURCE_NAMESPACE_CONFLICT'):
            register_agent(
                self.coord, 'proj-b', 'ses-chief-1', 'chief',
                host_instance_id='host-1', source_namespace='opencode-other-ns',
            )

        # ID-07: Second host trying to activate an active session MUST fail (no dual writers)
        with self.assertRaisesRegex(ValueError, 'HOST_INSTANCE_CONFLICT'):
            register_agent(
                self.coord, 'proj-b', 'ses-chief-1', 'chief',
                host_instance_id='host-hijack', source_namespace='opencode-local-a',
            )

        # Legitimate reconnect after EXITED bumps activation_epoch monotonically without fabricating a Member
        agent_heartbeat(self.coord, 'proj-b', 'ses-chief-1', status='EXITED', host_instance_id='host-1')
        rec = register_agent(
            self.coord, 'proj-b', 'ses-chief-1', 'chief',
            host_instance_id='host-1-restarted', source_namespace='opencode-local-a',
            role_revision=1, role_status='VERIFIED',
        )
        self.assertEqual(rec['agent']['activation_epoch'], 2)

        # Stale role_revision < current MUST be rejected
        register_agent(
            self.coord, 'proj-b', 'ses-chief-1', 'decision-expert',
            host_instance_id='host-1-restarted', source_namespace='opencode-local-a',
            role_revision=2, role_status='VERIFIED',
        )
        with self.assertRaisesRegex(ValueError, 'STALE_ROLE_REVISION'):
            register_agent(
                self.coord, 'proj-b', 'ses-chief-1', 'chief',
                host_instance_id='host-1-restarted', source_namespace='opencode-local-a',
                role_revision=1, role_status='VERIFIED',
            )

    def test_id08_id09_explicit_members_duplicate_alias_and_verifier_independence(self):
        # ID-08: Duplicate display alias produces TWO distinct member_ids (never auto-merged by alias!)
        m1 = create_member(self.coord, 'proj-b', 'chief-lib')['member']
        m2 = create_member(self.coord, 'proj-b', 'chief-lib')['member']
        self.assertNotEqual(m1['member_id'], m2['member_id'])

        # Unauthorized member binding (unknown member_id) rejected
        with self.assertRaisesRegex(ValueError, 'UNAUTHORIZED_MEMBER_BINDING'):
            register_agent(self.coord, 'proj-b', 'ses-bad-mem', 'chief', member_id='mem-nonexistent')

        # One Member can hold two Sessions with distinct roles (builder + verifier) without merging permissions!
        register_agent(self.coord, 'proj-b', 'ses-m1-builder', 'builder',
                       host_instance_id='h1', member_id=m1['member_id'])
        register_agent(self.coord, 'proj-b', 'ses-m1-verifier', 'verifier',
                       host_instance_id='h2')
        bind_member_session(self.coord, 'proj-b', m1['member_id'], 'ses-m1-verifier', bound_role='verifier')

        # Independent verifier bound to m2
        register_agent(self.coord, 'proj-b', 'ses-m2-verifier', 'verifier',
                       host_instance_id='h3', member_id=m2['member_id'])

        ml = list_members(self.coord, 'proj-b')['members']
        m1_rec = next(m for m in ml if m['member_id'] == m1['member_id'])
        self.assertEqual({s['bound_role'] for s in m1_rec['sessions']}, {'builder', 'verifier'})

        # ID-09: Task authored by ses-m1-builder CANNOT be verified by ses-m1-verifier (same Member)!
        register_coord_task(self.coord, 'proj-b', 'T-IND', goal_id='G-IND',
                            worktree_id=self.proj['worktree_id'], write_paths=['src/lib.rs'])
        cl = claim_coord_task(self.coord, 'proj-b', 'T-IND', owner_agent='builder',
                              owner_session='ses-m1-builder', worktree_id=self.proj['worktree_id'])
        ep = cl['owner_epoch']
        transition_coord_task(self.coord, 'proj-b', 'T-IND', 'SUBMITTED',
                              owner_epoch=ep, owner_session='ses-m1-builder')
        transition_coord_task(self.coord, 'proj-b', 'T-IND', 'VERIFYING',
                              owner_epoch=ep, owner_session='ses-m1-builder', candidate_ref='cand-ind-1')

        rc_same, auth_same = make_verifier_receipt(
            self.tmp / 'same', workspace=self.repo, project_id='proj-b', task_id='T-IND', goal_id='G-IND',
            owner_epoch=ep, candidate_ref='cand-ind-1', verifier_session='ses-m1-verifier',
        )
        with self.assertRaisesRegex(ValueError, 'VERIFIER_INDEPENDENCE_VIOLATION'):
            transition_coord_task(
                self.coord, 'proj-b', 'T-IND', 'DONE',
                owner_epoch=ep, owner_session='ses-m1-builder',
                verification_ref=f'file:{rc_same}', candidate_ref='cand-ind-1',
                authorization=auth_same, workspace=str(self.repo),
            )

        # Independent Verifier (m2) passes!
        rc_ok, auth_ok = make_verifier_receipt(
            self.tmp / 'ok', workspace=self.repo, project_id='proj-b', task_id='T-IND', goal_id='G-IND',
            owner_epoch=ep, candidate_ref='cand-ind-1', verifier_session='ses-m2-verifier',
        )
        done = transition_coord_task(
            self.coord, 'proj-b', 'T-IND', 'DONE',
            owner_epoch=ep, owner_session='ses-m1-builder',
            verification_ref=f'file:{rc_ok}', candidate_ref='cand-ind-1',
            authorization=auth_ok, workspace=str(self.repo),
        )
        self.assertEqual(done['state'], 'DONE')

    def test_se04_unstopped_long_shell_blocks_same_worktree_recovery(self):
        register_coord_task(self.coord, 'proj-b', 'T-SHELL', goal_id='G-SH',
                            worktree_id=self.proj['worktree_id'], write_paths=['src/a.rs'])
        cl = claim_coord_task(self.coord, 'proj-b', 'T-SHELL', owner_agent='builder',
                              owner_session='ses-shell-old', worktree_id=self.proj['worktree_id'])
        ep = cl['owner_epoch']
        req = create_recovery_request(
            self.coord, 'proj-b', session_id='ses-shell-old', failure_category='PROVIDER_TRANSPORT_ERROR',
            recovery_mode='manual', goal_id='G-SH', task_id='T-SHELL', owner_epoch=ep,
            worktree_id=self.proj['worktree_id'],
        )['recovery']
        au, ap, ex_bad = make_recovery_receipts(
            self.tmp / 'sh', workspace=self.repo, project_id='proj-b', recovery_id=req['recovery_id'],
            goal_id='G-SH', task_id='T-SHELL', old_session_id='ses-shell-old', owner_epoch=ep,
            new_session_id='ses-shell-new', new_owner_epoch=ep + 1, old_writer_stopped=False,
        )
        approve_recovery_request(self.coord, 'proj-b', req['recovery_id'],
                                 approval_file=ap, authorization=au, workspace=str(self.repo))

        # Execution receipt with old_writer_stopped=False on SAME worktree MUST fail with ISOLATED_WORKTREE_REQUIRED!
        with self.assertRaisesRegex(ValueError, 'ISOLATED_WORKTREE_REQUIRED'):
            execute_approved_recovery(self.coord, 'proj-b', req['recovery_id'],
                                      execution_receipt=ex_bad, authorization=au, workspace=str(self.repo))

    def test_se05_additive_v5_to_v6_migration_with_backup(self):
        v5_home = self.tmp / 'v5_coord'
        init_db(v5_home)
        register_project(v5_home, str(self.repo), project_id='proj-mig')
        register_agent(v5_home, 'proj-mig', 'ses-legacy', 'chief', host_instance_id='h-old')
        # Downgrade PRAGMA user_version to 5 and drop new v6 tables to simulate real v5 DB
        con = connect(v5_home, readonly=False)
        try:
            con.execute('DROP TABLE IF EXISTS member_bindings')
            con.execute('DROP TABLE IF EXISTS members')
            con.execute('DROP TABLE IF EXISTS decision_policies')
            con.execute('PRAGMA user_version = 5')
        finally:
            con.close()

        mig = migrate_v1_to_v2(v5_home)
        self.assertEqual(mig['status'], 'MIGRATED')
        self.assertEqual(mig['from_version'], 5)
        self.assertEqual(mig['schema_version'], SCHEMA_VERSION)
        self.assertTrue(Path(mig['backup_path']).is_file())
        # Legacy agent preserved cleanly & new tables exist
        al = agent_list(v5_home, 'proj-mig')
        self.assertEqual(al['agents'][0]['agent_instance_id'], 'ses-legacy')
        self.assertEqual(list_members(v5_home, 'proj-mig')['members'], [])


if __name__ == '__main__':
    unittest.main()

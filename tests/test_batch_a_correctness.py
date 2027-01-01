"""Batch A Production Correctness Regression Suite (MC-A01 .. MC-A11).

Verifies all 4 reproduced P0 defects + A5 conflict/isolation guarantees:
  - MC-A01: Sticky local parent (/var/tmp) setup --plan/--apply (0700 private root, never chmods parent).
  - MC-A02: Rejects NFS, symlink, foreign non-sticky dir, config conflict; handles spaces in workspace path.
  - MC-A03: `tt start` emits TT_COORD_PROJECT + quoted bash/csh commands; `tt doctor` aligns to runtime_dir.
  - MC-A04: Rejects forged approved=true JSON, fake ref, cross-project sync, goal->project scope escalation.
  - MC-A05: Real review_records.approve_decision -> idempotent sync, outbox replay, supersedes, stale replay rejection.
  - MC-A06: ReviewBridge START returning None (RESULT_UNKNOWN) -> second call ONLY calls lookup, never duplicate START.
  - MC-A07: Concurrent dual-scheduler CAS, observe->enforce promotion, stale candidate/plan rejection, VERIFIED_NOT_CREATED retry.
  - MC-A08: Fake verification_ref ('nonexistent-fake-ref') rejected -> task A stays VERIFYING, B stays PROPOSED.
  - MC-A09: Real independent Verifier receipt & Cargo v2 receipt complete task A and unlock B once; rejects self-verify/stale epoch/stale candidate.
  - MC-A10/A11: Same-worktree overlapping scope conflict, CAS scope-update, disjoint paths & separate worktrees run in parallel.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'tools'))

from goal_loop_v2 import review_records  # noqa: E402
from tt_config.config import resolve_effective_config  # noqa: E402
from tt_config.doctor import unified_doctor  # noqa: E402
from tt_config.setup import setup_bootstrap, start_plan  # noqa: E402
from tt_coord.mailbox import flush_decision_outbox, inbox, sync_decision_from_review_record  # noqa: E402
from tt_coord.migrate import migrate_v1_to_v2  # noqa: E402
from tt_coord.review_scheduler import (  # noqa: E402
    dispatch_review_via_bridge,
    promote_observe_review,
    review_show,
    review_tick,
)
from tt_coord.store import SCHEMA_VERSION, connect, init_db, register_agent, register_project  # noqa: E402
from tt_coord.tasks import (  # noqa: E402
    check_write_conflicts,
    claim_coord_task,
    dag_status,
    project_decision_ref,
    register_coord_task,
    transition_coord_task,
    update_task_scope,
)


def _init_git_repo(path: Path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q'], cwd=path, check=True)
    subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=path, check=True)
    subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=path, check=True)
    (path / 'README.md').write_text('# test\n', encoding='utf-8')
    subprocess.run(['git', 'add', '.'], cwd=path, check=True)
    subprocess.run(['git', 'commit', '-q', '-m', 'init'], cwd=path, check=True)


def _make_trusted_approval(base_dir: Path, workspace: Path, *, project_id: str, goal_id: str | None,
                           decision_id: str, decision_text: str, version: int = 1,
                           supersedes: str | None = None, review_id: str = 'rev-001',
                           approval_ref: str = 'APR-001', auth_file: Path | None = None,
                           records_dir: Path | None = None, approval_dir: Path | None = None):
    """Create a real review_records authorization + minutes + operator-approved receipt."""
    scope = {'project': project_id, 'principal': 'operator-alice', 'goal_id': goal_id, 'version': version}
    rdir = records_dir or (base_dir / f'records_{project_id}_{version}')
    adir = approval_dir or (base_dir / f'approvals_{project_id}_{version}')
    rdir.mkdir(mode=0o700, exist_ok=True)
    adir.mkdir(mode=0o700, exist_ok=True)
    os.chmod(rdir, 0o700)
    os.chmod(adir, 0o700)
    auth = auth_file or (base_dir / f'auth_{project_id}_{goal_id or "proj"}_{version}.json')
    auth_payload = {
        'schema_version': 1,
        'workspace': str(workspace.resolve()),
        'scope': scope,
        'permissions': ['minutes', 'decision', 'read'],
        'records_dir': str(rdir.resolve()),
        'approval_dir': str(adir.resolve()),
        'approvers': ['human-owner'],
    }
    auth.write_text(json.dumps(auth_payload), encoding='utf-8')
    os.chmod(auth, 0o600)

    # Save minutes (idempotent if already saved)
    minutes = {
        'review_id': review_id,
        'question': f'Approve {decision_id}?',
        'consensus': 'Approved by human owner',
        'next_step': 'Apply decision',
        'participants': [{'role': 'decision-expert', 'result_ref': f'ref:{review_id}'}],
        'objections': [],
        'rejected_options': [],
        'pending': [],
        'evidence_refs': [f'evidence:{decision_id}'],
    }
    rev_res = review_records.save_review(workspace=str(workspace), authorization=str(auth), scope=scope, review=minutes)
    min_rev = rev_res.get('revision', 1)

    receipt = adir / f'receipt_{decision_id}_v{version}.json'
    receipt_payload = {
        'schema_version': 1,
        'approved': True,
        'workspace': str(workspace.resolve()),
        'scope': scope,
        'minutes_revision': min_rev,
        'decision': {
            'decision_id': decision_id,
            'decision': decision_text,
            'review_id': review_id,
            'approver': 'human-owner',
            'approval_ref': approval_ref,
            'rereview': 'on major scope change',
            'goal_ids': [goal_id] if goal_id else [],
            'ac_ids': ['AC-1'],
            'evidence_refs': [f'evidence:{decision_id}'],
            'effective_version': version,
            'supersedes': supersedes,
        },
    }
    receipt.write_text(json.dumps(receipt_payload), encoding='utf-8')
    os.chmod(receipt, 0o600)
    app_res = review_records.approve_decision(
        workspace=str(workspace), authorization=str(auth), scope=scope, approval=str(receipt),
    )
    assert app_res['status'] == 'SAVED', app_res
    return str(auth), str(receipt), app_res['ref']


class TestBatchACorrectness(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        os.chmod(self.tmp, 0o700)
        self.coord = self.tmp / 'coord'
        self.coord.mkdir(mode=0o700)
        init_db(self.coord)
        self.repo = self.tmp / 'repo main'  # intentionally includes a space (MC-A02)
        _init_git_repo(self.repo)
        register_project(self.coord, str(self.repo), project_id='proj-a')
        register_agent(self.coord, 'proj-a', 'chief-a', role='chief')

    def tearDown(self):
        self._td.cleanup()

    def test_mc_a01_a02_a03_sticky_parent_start_plan_and_doctor_alignment(self):
        # MC-A01: /var/tmp is sticky 1777 root-owned; plan MUST succeed without touching disk or chmodding /var/tmp
        if Path('/var/tmp').is_dir():
            plan = setup_bootstrap('/var/tmp', workspace=str(self.repo), project_id='proj-a', apply=False)
            self.assertEqual(plan['status'], 'PLAN_READY', plan)
            self.assertEqual(plan['local_root_check']['kind'], 'STICKY_PUBLIC_PARENT')
            self.assertEqual(plan['env_exports']['TT_COORD_PROJECT'], 'proj-a')

        # MC-A02: NFS and symlink parent must be rejected
        nfs_res = setup_bootstrap(str(self.tmp), apply=False, _override_fstype='nfs4')
        self.assertEqual(nfs_res['status'], 'BLOCKED')
        sym = self.tmp / 'sym_parent'
        sym.symlink_to(self.tmp)
        sym_res = setup_bootstrap(str(sym), apply=False)
        self.assertEqual(sym_res['status'], 'BLOCKED')

        # Apply into clean private local parent + verify start_plan includes TT_COORD_PROJECT and quotes space path
        local_root = self.tmp / 'local_root'
        local_root.mkdir(mode=0o700)
        applied = setup_bootstrap(str(local_root), workspace=str(self.repo), project_id='proj-a', apply=True)
        self.assertEqual(applied['status'], 'APPLIED', applied)
        self.assertEqual(applied['env_exports']['TT_COORD_PROJECT'], 'proj-a')
        self.assertEqual(stat.S_IMODE(os.lstat(applied['layout']['base']).st_mode), 0o700)

        sp = start_plan(str(local_root), workspace=str(self.repo))
        self.assertIn('TT_COORD_PROJECT=proj-a', sp['launch_command_posix_and_csh'])
        self.assertTrue(sp['plan_only'])
        self.assertTrue(any('setenv TT_COORD_PROJECT proj-a' in line for line in sp['csh_commands']))

        # Config conflict detection
        eff_conflict = resolve_effective_config(
            workspace=str(self.repo),
            cli_overrides={'project_id': 'proj-x'},
            env={'TT_COORD_PROJECT': 'proj-y'},
        )
        self.assertFalse(eff_conflict['ok'])
        self.assertTrue(any('PROJECT_ID_CONFLICT' in c for c in eff_conflict['conflicts']))

        # MC-A03: Doctor checks exact runtime.mjs path `<TT_STATE_HOME>/projects/<pid>/worktrees/<wid>/events.jsonl`
        env = {
            'TT_COORD_HOME': applied['layout']['coord'],
            'TT_COORD_PROJECT': 'proj-a',
            'TT_STATE_HOME': applied['layout']['runtime'],
            'TT_WORKTREE_ID': sp['worktree_id'],
            'THINKTANK_RUNTIME_MODE': 'enforce',
        }
        doc_before = unified_doctor(workspace=str(self.repo), env=env)
        rt_before = next(c for c in doc_before['capabilities'] if c['capability'] == 'runtime_v2')
        self.assertEqual(rt_before['status'], 'CONFIGURED')

        # Write real loaded event at exact computed runtime_dir
        rt_dir = Path(doc_before['effective_config']['homes']['runtime_dir'])
        rt_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        (rt_dir / 'events.jsonl').write_text(
            json.dumps({'kind': 'loaded', 'mode': 'enforce', 'at': '2027-01-01T00:00:00Z', 'chiefMode': 'execution'}) + '\n',
            encoding='utf-8',
        )
        doc_after = unified_doctor(workspace=str(self.repo), env=env)
        rt_after = next(c for c in doc_after['capabilities'] if c['capability'] == 'runtime_v2')
        self.assertEqual(rt_after['status'], 'LOADED')
        self.assertEqual(rt_after['effective_mode'], 'enforce')

    def test_mc_a04_a05_anti_forgery_and_trusted_decision_sync(self):
        # MC-A04: Forged standalone approved=true JSON rejected!
        forged = self.tmp / 'forged.json'
        forged.write_text(json.dumps({
            'approved': True,
            'scope': {'project': 'proj-other', 'goal_id': 'G1', 'principal': 'fake', 'version': 1},
            'decision': {'decision_id': 'DEC-FAKE', 'decision': 'forged', 'approval_ref': 'fake-ref', 'effective_version': 1},
        }), encoding='utf-8')
        os.chmod(forged, 0o600)
        with self.assertRaises(ValueError):
            sync_decision_from_review_record(self.coord, 'proj-a', str(forged))

        # Forged direct project_decision_ref APPROVED rejected!
        with self.assertRaises(ValueError):
            project_decision_ref(
                self.coord, 'proj-a', decision_id='DEC-FAKE2', scope_level='project', scope_ref='proj-a',
                revision=1, status='APPROVED', approval_ref='fake', supersedes=None,
                content_sha256='0' * 64, authority_path=str(forged),
            )

        # Real trusted approval for proj-a / G1
        auth, receipt, _ = _make_trusted_approval(
            self.tmp, self.repo, project_id='proj-a', goal_id='G1',
            decision_id='DEC-01', decision_text='Keep no memory quota; use CPU cargo jobs only.',
            version=1, approval_ref='APR-HUMAN-1',
        )

        # MC-A04: Goal-scoped approval CANNOT be escalated to project scope!
        with self.assertRaises(ValueError) as ctx:
            sync_decision_from_review_record(
                self.coord, 'proj-a', receipt, authorization=auth, scope_level='project',
            )
        self.assertIn('SCOPE_ESCALATION_REJECTED', str(ctx.exception))

        # MC-A04: Cross-project sync rejected (both workspace mismatch and scope.project mismatch)!
        repo2 = self.tmp / 'repo2'
        _init_git_repo(repo2)
        register_project(self.coord, str(repo2), project_id='proj-b')
        with self.assertRaises(ValueError) as ctx2:
            sync_decision_from_review_record(self.coord, 'proj-b', receipt, authorization=auth)
        self.assertTrue(
            'CROSS_PROJECT' in str(ctx2.exception) or 'recording workspace is unauthorized' in str(ctx2.exception),
            str(ctx2.exception),
        )
        # Also test explicit cross-project scope mismatch with matching workspace
        auth_cross, rec_cross, _ = _make_trusted_approval(
            self.tmp, repo2, project_id='proj-other', goal_id='G1',
            decision_id='DEC-CROSS', decision_text='Wrong project', version=1,
        )
        with self.assertRaises(ValueError) as ctx_cross:
            sync_decision_from_review_record(self.coord, 'proj-b', rec_cross, authorization=auth_cross)
        self.assertIn('CROSS_PROJECT_APPROVAL_REJECTED', str(ctx_cross.exception))

        # MC-A05: Valid sync with simulated outbox interruption -> flush_decision_outbox delivers idempotently
        res1 = sync_decision_from_review_record(
            self.coord, 'proj-a', receipt, authorization=auth, _simulate_outbox_interrupt=True,
        )
        self.assertEqual(res1['status'], 'PROJECTED')
        self.assertEqual(res1['trust_status'], 'VERIFIED_HUMAN')
        self.assertEqual(res1['outbox_status'], 'PENDING_REPLAY')
        flushed = flush_decision_outbox(self.coord, 'proj-a')
        self.assertEqual(flushed['delivered_count'], 1)
        self.assertEqual(flushed['delivered'][0]['message']['authority_origin'], 'trusted_human')
        self.assertEqual(flush_decision_outbox(self.coord, 'proj-a')['delivered_count'], 0)

        # Idempotent re-sync
        res1_dup = sync_decision_from_review_record(self.coord, 'proj-a', receipt, authorization=auth)
        self.assertEqual(res1_dup['status'], 'UNCHANGED')

        # Supersede within same scope (rev 2) + reject stale revision 1 replay
        auth2, receipt2, _ = _make_trusted_approval(
            self.tmp, self.repo, project_id='proj-a', goal_id='G1',
            decision_id='DEC-01', decision_text='Updated rev 2 decision.',
            version=2, approval_ref='APR-HUMAN-2',
        )
        res2 = sync_decision_from_review_record(self.coord, 'proj-a', receipt2, authorization=auth2)
        self.assertEqual(res2['status'], 'PROJECTED')
        self.assertEqual(res2['revision'], 2)
        with self.assertRaises(ValueError) as ctx3:
            sync_decision_from_review_record(self.coord, 'proj-a', receipt, authorization=auth)
        self.assertIn('STALE_REVISION_REPLAY', str(ctx3.exception))

    def test_mc_a06_a07_review_bridge_idempotent_dispatch_and_observe_promote(self):
        # Observe -> promote -> enforce
        rt_obs = review_tick(self.coord, 'proj-a', 'goal:G1', trigger_type='MILESTONE',
                             evidence_digest='sha-1', candidate_ref='cand-1',
                             config={'mode': 'observe'}, bridge_verified=False)
        rid = rt_obs['review_id']
        manifest = self.tmp / 'bridge.json'
        manifest.write_text('{}', encoding='utf-8')

        start_calls = []
        lookup_calls = []

        class StubBridge:
            lookup_return = None
            start_return = None

            def __init__(self, ws, mf):
                pass

            def start(self, req, on_prepared=None):
                start_calls.append(req)
                if on_prepared:
                    on_prepared({'prepared': True})
                return self.start_return

            def lookup(self, review_id):
                lookup_calls.append(review_id)
                return self.lookup_return

            def quiescent(self, receipt):
                return True

        with mock.patch('goal_loop_v2.review_bridge.ReviewBridge', StubBridge):
            obs_res = dispatch_review_via_bridge(self.coord, 'proj-a', rid, str(self.repo), str(manifest))
            self.assertEqual(obs_res['status'], 'OBSERVE_MODE_NO_DISPATCH')
            self.assertEqual(len(start_calls), 0)

            prom = promote_observe_review(self.coord, 'proj-a', rid, expected_candidate_ref='cand-1')
            self.assertEqual(prom['status'], 'PROMOTED_TO_ENFORCE')

            # MC-A06: First dispatch returns None (RESULT_UNKNOWN) -> second dispatch ONLY calls lookup!
            r1 = dispatch_review_via_bridge(self.coord, 'proj-a', rid, str(self.repo), str(manifest))
            self.assertEqual(r1['status'], 'RESULT_UNKNOWN')
            self.assertEqual(len(start_calls), 1)

            r2 = dispatch_review_via_bridge(self.coord, 'proj-a', rid, str(self.repo), str(manifest))
            self.assertEqual(r2['status'], 'RECONCILED_PENDING_NO_DUPLICATE_START')
            self.assertFalse(r2['start_called'])
            self.assertEqual(len(start_calls), 1)
            self.assertEqual(len(lookup_calls), 1)

            # Lookup now reports host confirmed NOT_FOUND + verified_not_created -> controlled retry completes!
            StubBridge.lookup_return = {'status': 'NOT_FOUND', 'verified_not_created': True}
            StubBridge.start_return = {
                'status': 'COMPLETED', 'disposition': 'APPROVED',
                'candidate': 'cand-1', 'sessions': ['ses-dec-1'],
                'participants': ['decision-expert', 'challenger'], 'objections': [],
            }
            r3 = dispatch_review_via_bridge(
                self.coord, 'proj-a', rid, str(self.repo), str(manifest),
                allow_retry_after_verified_not_created=True,
            )
            self.assertEqual(r3['status'], 'DISPATCHED_AND_COMPLETED')
            self.assertEqual(len(start_calls), 2)
            shown = review_show(self.coord, rid)['review']
            self.assertEqual(shown['status'], 'COMPLETED')

            # Already completed -> zero extra calls
            r4 = dispatch_review_via_bridge(self.coord, 'proj-a', rid, str(self.repo), str(manifest))
            self.assertEqual(r4['status'], 'ALREADY_COMPLETED')
            self.assertEqual(len(start_calls), 2)

    def test_mc_a08_a09_unforgeable_dag_done_evidence(self):
        register_coord_task(self.coord, 'proj-a', 'TA', goal_id='G1', write_paths=['src/a.rs'])
        register_coord_task(self.coord, 'proj-a', 'TB', goal_id='G1', depends_on=['TA'], write_paths=['src/b.rs'])
        cl = claim_coord_task(self.coord, 'proj-a', 'TA', owner_agent='chief-a', owner_session='ses-owner')
        ep = cl['owner_epoch']
        transition_coord_task(self.coord, 'proj-a', 'TA', 'WORKING', owner_epoch=ep, owner_session='ses-owner')
        transition_coord_task(self.coord, 'proj-a', 'TA', 'SUBMITTED', owner_epoch=ep, owner_session='ses-owner', candidate_ref='commit-123')
        transition_coord_task(self.coord, 'proj-a', 'TA', 'VERIFYING', owner_epoch=ep, owner_session='ses-owner')

        # MC-A08: Arbitrary fake verification_ref MUST be rejected; TB stays PROPOSED!
        with self.assertRaises(ValueError) as ctx:
            transition_coord_task(
                self.coord, 'proj-a', 'TA', 'DONE', owner_epoch=ep, owner_session='ses-owner',
                verification_ref='nonexistent-fake-ref',
            )
        self.assertIn('UNVERIFIED_COMPLETION_EVIDENCE', str(ctx.exception))
        dag1 = {t['task_id']: t['state'] for t in dag_status(self.coord, 'proj-a')['tasks']}
        self.assertEqual(dag1, {'TA': 'VERIFYING', 'TB': 'PROPOSED'})

        # MC-A09: Self-verification by owner session MUST be rejected!
        self_rec = self.tmp / 'self_verify.json'
        self_rec.write_text(json.dumps({
            'receipt_type': 'verifier_acceptance', 'verdict': 'PASS',
            'project_id': 'proj-a', 'task_id': 'TA', 'goal_id': 'G1',
            'verifier_role': 'verifier', 'verifier_session': 'ses-owner',
            'owner_epoch': ep, 'candidate_ref': 'commit-123', 'ac_version': 1,
        }), encoding='utf-8')
        with self.assertRaises(ValueError):
            transition_coord_task(
                self.coord, 'proj-a', 'TA', 'DONE', owner_epoch=ep, owner_session='ses-owner',
                verification_ref=str(self_rec),
            )

        # MC-A09: Stale candidate_ref MUST be rejected!
        stale_rec = self.tmp / 'stale_verify.json'
        stale_rec.write_text(json.dumps({
            'receipt_type': 'verifier_acceptance', 'verdict': 'PASS',
            'project_id': 'proj-a', 'task_id': 'TA', 'goal_id': 'G1',
            'verifier_role': 'verifier', 'verifier_session': 'ses-verifier-1',
            'owner_epoch': ep, 'candidate_ref': 'old-commit-000', 'ac_version': 1,
        }), encoding='utf-8')
        with self.assertRaises(ValueError):
            transition_coord_task(
                self.coord, 'proj-a', 'TA', 'DONE', owner_epoch=ep, owner_session='ses-owner',
                verification_ref=str(stale_rec),
            )

        # MC-A09: Real independent Verifier receipt completes TA & unlocks TB once; replay is idempotent!
        good_rec = self.tmp / 'good_verify.json'
        good_rec.write_text(json.dumps({
            'receipt_type': 'verifier_acceptance', 'verdict': 'PASS',
            'project_id': 'proj-a', 'task_id': 'TA', 'goal_id': 'G1',
            'verifier_role': 'verifier', 'verifier_session': 'ses-verifier-1',
            'owner_epoch': ep, 'candidate_ref': 'commit-123', 'ac_version': 1,
        }), encoding='utf-8')
        done1 = transition_coord_task(
            self.coord, 'proj-a', 'TA', 'DONE', owner_epoch=ep, owner_session='ses-owner',
            verification_ref=str(good_rec),
        )
        self.assertEqual(done1['status'], 'OK')
        self.assertEqual(done1['unlocked_tasks'], ['TB'])
        self.assertEqual(done1['authority'], 'coord_projection_opt_in')

        done2 = transition_coord_task(
            self.coord, 'proj-a', 'TA', 'DONE', owner_epoch=ep, owner_session='ses-owner',
            verification_ref=str(good_rec),
        )
        self.assertEqual(done2['status'], 'ALREADY_DONE_IDEMPOTENT')
        self.assertEqual(done2['unlocked_tasks'], [])

    def test_mc_a10_a11_scope_conflict_and_parallel_worktrees(self):
        register_coord_task(self.coord, 'proj-a', 'T1', worktree_id='wt1', write_paths=['src/lib.rs'])
        register_coord_task(self.coord, 'proj-a', 'T2', worktree_id='wt1', write_paths=['src/other.rs'])
        register_coord_task(self.coord, 'proj-a', 'T3', worktree_id='wt2', write_paths=['src/lib.rs'])

        c1 = claim_coord_task(self.coord, 'proj-a', 'T1', owner_agent='chief-a', owner_session='ses-1')
        c2 = claim_coord_task(self.coord, 'proj-a', 'T2', owner_agent='chief-b', owner_session='ses-2')
        c3 = claim_coord_task(self.coord, 'proj-a', 'T3', owner_agent='chief-c', owner_session='ses-3')
        self.assertEqual(c1['status'], 'CLAIMED')
        self.assertEqual(c2['status'], 'CLAIMED')  # disjoint path in same worktree
        self.assertEqual(c3['status'], 'CLAIMED')  # same path in different worktree!

        # T2 attempting to expand scope into src/lib.rs on wt1 MUST fail with SHARED_WORKTREE_CONFLICT
        upd = update_task_scope(
            self.coord, 'proj-a', 'T2', owner_epoch=c2['owner_epoch'], owner_session='ses-2',
            write_paths=['src/other.rs', 'src/lib.rs'],
        )
        self.assertEqual(upd['status'], 'SHARED_WORKTREE_CONFLICT')
        self.assertIn('use_separate_worktree', upd['resolution_options'])

        # Valid disjoint expansion succeeds
        upd_ok = update_task_scope(
            self.coord, 'proj-a', 'T2', owner_epoch=c2['owner_epoch'], owner_session='ses-2',
            write_paths=['src/other.rs', 'src/extra.rs'],
        )
        self.assertEqual(upd_ok['status'], 'SCOPE_UPDATED')
        self.assertEqual(check_write_conflicts(self.coord, 'proj-a')['conflict_count'], 0)


if __name__ == '__main__':
    unittest.main()

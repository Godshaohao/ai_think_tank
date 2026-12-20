"""M01-M03 exercise task-scoped minutes and explicit decisions on disk."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
from goal_loop_v2 import review_records


class ReviewRecordsTest(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.base = Path(sandbox.name).resolve()
        self.workspace = self.base / 'candidate'
        self.workspace.mkdir()
        self.records = self.base / 'task-records'
        self.records.mkdir(mode=0o700)
        self.approvals = self.base / 'approvals'
        self.approvals.mkdir(mode=0o700)
        self.scope = dict(project='project-one', principal='user-one', goal_id='G1', version=2)
        self.authorization = self.configure()
        self.minutes = dict(review_id='R1', question='Which candidate meets AC1?',
                            participants=[{'role': 'decision-expert', 'result_ref': 'host:event-1'}],
                            consensus=['A fits existing interfaces'], objections=['Check the load profile'],
                            rejected_options=[{'option': 'C', 'reason': 'exceeds scope'}],
                            pending=[{'question': 'Check AC1', 'owner': 'operator'}],
                            next_step='Re-run AC1', status='COMPLETE', candidate='commit-a',
                            evidence_refs=['host:event-1', 'host:event-1', 'host:event-2'])

    def configure(self, *, name='authorization.json', scope=None, workspace=None, permissions=None):
        path = self.base / name
        config = dict(schema_version=1, workspace=str(workspace or self.workspace),
                      scope=scope or self.scope, records_dir=str(self.records), approval_dir=str(self.approvals),
                      approvers=['operator'], permissions=permissions or ['minutes', 'read', 'decision'])
        path.write_text(json.dumps(config), encoding='utf-8')
        path.chmod(0o600)
        return path

    def options(self, **overrides):
        return {**dict(workspace=self.workspace, scope=self.scope, authorization=self.authorization), **overrides}

    def save(self, review=None, **options):
        return review_records.save_review(review=self.minutes if review is None else review, **self.options(**options))

    def read(self, **options):
        return review_records.read_handoff(**self.options(**options))

    def receipt(self, identifier='A', *, supersedes=None, approval=True, approver='operator',
                revision=1, scope=None, name=None):
        decision = dict(decision_id=identifier, decision=f'Adopt {identifier}', approver=approver,
                        approval_ref=f'operator-confirmation-{identifier}', review_id='R1',
                        effective_version=2, goal_ids=['G1'], ac_ids=['AC1'], rereview='AC1 changes',
                        evidence_refs=['host:event-2'], supersedes=supersedes)
        path = self.approvals / (name or f'{identifier}.json')
        payload = dict(schema_version=1, workspace=str(self.workspace), scope=scope or self.scope,
                       approved=approval, minutes_revision=revision, decision=decision)
        path.write_text(json.dumps(payload), encoding='utf-8')
        path.chmod(0o600)
        return path

    def approve(self, receipt, **options):
        return review_records.approve_decision(approval=receipt, **self.options(**options))

    def test_m01_save_draft_and_atomic_retry(self):
        self.assertEqual(self.save(authorization=None)['status'], 'DRAFT')
        self.assertEqual(self.save(read_only=True)['status'], 'DRAFT')
        self.assertEqual(list(self.records.iterdir()), [])
        self.records.chmod(0o500)
        self.assertEqual(self.save()['status'], 'DRAFT')
        self.records.chmod(0o700)
        self.assertEqual(list(self.records.iterdir()), [])
        first = self.save()
        self.assertEqual(first['status'], 'SAVED')
        self.assertEqual(self.save(), first)
        path = Path(first['ref'])
        previous = path.read_bytes()
        changed = {**self.minutes, 'next_step': 'Measure a newer candidate'}
        with patch.object(review_records.os, 'replace', side_effect=OSError('interrupted replacement')):
            failed = self.save(changed, expected_revision=1)
        self.assertEqual((failed['status'], failed['draft']), ('FAILED', changed))
        self.assertEqual(path.read_bytes(), previous)
        self.assertEqual(list(self.records.glob('*.tmp')), [])
        second = self.save(changed, expected_revision=1)
        self.assertEqual((second['status'], second['revision']), ('SAVED', 2))
        self.assertEqual(json.loads(path.read_text())['minutes']['R1']['revision'], 2)
        self.assertEqual(self.read()['evidence_refs'], ['host:event-1', 'host:event-2'])
        self.assertFalse(list(self.workspace.iterdir()))

    def test_m01_interruption_after_atomic_replace_resyncs_on_replay(self):
        with patch.object(review_records, '_sync_directory', side_effect=[OSError('interrupted directory sync'), None]) as sync:
            self.assertEqual(self.save()['status'], 'FAILED')
            saved = self.save()
            self.assertEqual((saved['status'], saved['revision'], sync.call_count), ('SAVED', 1, 2))

    def test_m02_only_explicit_approval_and_latest_active_across_sessions(self):
        self.save()
        self.assertEqual(self.read()['active_decisions'], [])
        self.assertEqual(self.approve(None)['status'], 'DRAFT')
        self.assertEqual(self.approve(self.receipt(approval='What about A?', name='question.json'))['status'], 'FAILED')
        self.assertEqual(self.approve(self.receipt(approver='chief', name='self-approval.json'))['status'], 'FAILED')
        self.assertEqual(self.read()['active_decisions'], [])
        a = self.receipt()
        approve_command = [sys.executable, '-B', '-m', 'goal_loop_v2', 'review-approve', '--workspace',
                           str(self.workspace), '--authorization', str(self.authorization), '--scope',
                           json.dumps(self.scope), '--approval', str(a)]
        env = {**os.environ, 'PYTHONPATH': str(ROOT / 'tools')}
        approved = subprocess.run(approve_command, env=env, check=True, capture_output=True, text=True)
        self.assertEqual(json.loads(approved.stdout)['status'], 'SAVED')
        self.assertEqual(self.approve(a)['revision'], 1)
        self.assertEqual(self.approve(self.receipt('B', supersedes='A'))['status'], 'SAVED')
        command = [sys.executable, '-B', '-m', 'goal_loop_v2', 'review-handoff', '--workspace',
                   str(self.workspace), '--authorization', str(self.authorization), '--scope', json.dumps(self.scope)]
        fresh = subprocess.run(command, env=env, check=True, capture_output=True, text=True)
        self.assertEqual([item['content']['decision_id'] for item in json.loads(fresh.stdout)['active_decisions']], ['B'])
        old = self.read(decision_id='A')['decision']
        self.assertEqual((old['replaced_by'], old['content']['approval_ref']), ('B', 'operator-confirmation-A'))
        self.assertEqual(self.approve(self.receipt('C', supersedes='A'))['status'], 'CONFLICT')
        self.assertEqual(self.approve(self.receipt('B'))['status'], 'CONFLICT')
        self.assertEqual(self.read()['active_decisions'][0]['content']['ac_ids'], ['AC1'])

    def test_m02_reject_outside_approval_directory_and_stale_minutes(self):
        self.save()
        copy = self.base / 'externally-supplied.json'
        copy.write_bytes(self.receipt().read_bytes())
        self.assertEqual(self.approve(copy)['status'], 'FAILED')
        self.save({**self.minutes, 'next_step': 'new candidate'}, expected_revision=1)
        self.assertEqual(self.approve(self.receipt())['status'], 'CONFLICT')
        self.assertEqual(self.approve(self.receipt(revision=2))['status'], 'SAVED')

    def test_handoff_reader_cannot_save_or_apply_approval(self):
        self.save()
        reader = self.configure(name='read-only.json', permissions=['read'])
        self.assertEqual(self.read(authorization=reader)['status'], 'LOADED')
        self.assertEqual(self.save(authorization=reader)['status'], 'DRAFT')
        self.assertEqual(self.approve(self.receipt(), authorization=reader)['status'], 'DRAFT')
        self.assertEqual(self.read()['active_decisions'], [])

    def test_m03_scope_isolated_under_concurrent_writes(self):
        other_workspace = self.base / 'other-project'
        other_workspace.mkdir()
        other_scope = dict(self.scope, principal='user-two')
        other_project_scope = dict(self.scope, project='project-two')
        other_user_auth = self.configure(name='other-user.json', scope=other_scope)
        other_project_auth = self.configure(name='other-project.json', scope=other_project_scope, workspace=other_workspace)
        other_user = dict(scope=other_scope, authorization=other_user_auth)
        other_project = dict(scope=other_project_scope, authorization=other_project_auth, workspace=other_workspace)
        contexts = [{}, other_user, other_project]
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda opt: self.save(**opt), contexts))
        self.assertEqual({result['status'] for result in results}, {'SAVED'})
        self.assertEqual(len({result['ref'] for result in results}), 3)
        self.assertEqual(self.read(scope=other_scope)['status'], 'FAILED')
        self.assertEqual(self.read(workspace=other_workspace)['status'], 'FAILED')
        changed_works = [{**self.minutes, 'next_step': f'Candidate {number}'} for number in range(2)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda review: self.save(review, expected_revision=1), changed_works))
        self.assertCountEqual([result['status'] for result in results], ['SAVED', 'CONFLICT'])
        self.assertEqual(self.read()['pending'][0]['revision'], 2)
        self.assertEqual(self.read(**other_user)['pending'][0]['revision'], 1)
        self.assertEqual(self.read(**other_project)['pending'][0]['revision'], 1)

    def test_launcher_scope_is_pinned_and_paths_are_protected(self):
        with patch.dict(os.environ, {review_records.AUTHORIZATION_ENV: str(self.authorization)}):
            self.assertEqual(review_records.record_authority_from_environment(self.workspace, 'G1', 2),
                             (str(self.authorization), self.scope))
            self.assertEqual(review_records.record_authority_from_environment(self.workspace, 'G1', 3),
                             (str(self.authorization), None))
        inside = self.workspace / 'candidate-owned.json'
        inside.write_bytes(self.authorization.read_bytes())
        self.assertEqual(self.save(authorization=inside)['status'], 'FAILED')
        alias = self.base / 'symlink.json'
        alias.symlink_to(self.authorization)
        self.assertEqual(self.save(authorization=alias)['status'], 'FAILED')
        self.authorization.chmod(0o666)
        self.assertEqual(self.save()['status'], 'FAILED')


if __name__ == '__main__':
    unittest.main()

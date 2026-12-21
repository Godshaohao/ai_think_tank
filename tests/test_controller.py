import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'tools'))
from goal_loop_v2.controller import Controller, get_status, verify_once


class Fake:
    def __init__(self, root):
        self.root = root
        self.active = False
        self.fix = True
        self.calls = 0
        self.usage = 0
        self.done = True
        self.outcome = 'COMPLETED'

    def quiescent(self, s):
        return not self.active

    def recorded_input(self, s):
        return self.usage

    def context_advice(self, s):
        return 'CONTINUE'

    def boundary(self, s, a):
        return True

    def dispatch(self, p):
        self.calls += 1
        return {
            'chief': 'chief',
            'children': ['builder' + str(self.calls)],
            'builders': ['builder' + str(self.calls)],
        }

    def wait(self, r, t):
        if self.fix and self.outcome == 'COMPLETED':
            (self.root / 'ok').touch()
        return self.outcome

    def completed_builders(self, r):
        return self.done


class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = Path(self.tmp.name)
        self.root = p / 'work'
        self.root.mkdir()
        self.goal = p / 'GOAL.md'
        self.goal.write_text('approved\n', encoding='utf-8')
        self.path = p / 'contract.json'
        self.c = {
            'status': 'APPROVED',
            'goal_id': 'G1',
            'version': 1,
            'goal_file': str(self.goal),
            'verify_assets': [],
            'acceptance': [{
                'id': 'AC1',
                'required': True,
                'kind': 'command',
                'argv': [sys.executable, '-c', 'import pathlib,sys;sys.exit(0 if pathlib.Path("ok").exists() else 1)'],
            }],
            'budget': {
                'max_rounds': 3,
                'max_seconds': 60,
                'max_recorded_input': 100,
                'stall_rounds': 2,
                'verify_timeout': 5,
            },
        }
        self.a = Fake(self.root)

    def write_contract(self):
        self.path.write_text(json.dumps(self.c), encoding='utf-8')

    def runloop(self):
        self.write_contract()
        return Controller(self.root, self.path, self.a).run()

    def cli(self, *args):
        env = dict(os.environ, PYTHONPATH=str(REPO / 'tools'))
        return subprocess.run(
            [sys.executable, '-B', '-m', 'goal_loop_v2', *args],
            env=env,
            capture_output=True,
            text=True,
        )

    def setup_review(self, *, stall=3):
        self.c['review_mode'] = 'enforce'
        self.c['budget']['stall_rounds'] = stall
        self.c['budget']['max_rounds'] = 4
        self.a.fix = False
        self.a.review_calls = []
        self.a.reconcile_calls = []
        self.a.order = []
        self.a.completion = self.review_receipt
        dispatch = self.a.dispatch

        def record_dispatch(packet):
            self.a.order.append('Builder')
            self.a.packet_sent = packet
            return dispatch(packet)

        def review(request, *, on_prepared):
            self.a.review_calls.append(request)
            self.a.order.append('Review')
            self.a.intent = {key: request[key] for key in ('review_id', 'candidate', 'scope')}
            self.a.intent.update(state='INTENT', host_scope='isolated-test')
            on_prepared(self.a.intent)
            return self.a.completion(request)

        def reconcile(request, intent):
            self.a.reconcile_calls.append(intent)
            self.assertEqual(intent, self.a.intent)
            return self.a.completion(request)

        self.a.dispatch = record_dispatch
        self.a.review = review
        self.a.reconcile_review = reconcile
        self.a.review_quiescent = lambda receipt: True

    def review_receipt(self, request):
        roles = ['chief', *request['required_roles']]
        sessions = [{'session_id': 'review-' + role, 'role': role, 'recorded_input': 2} for role in roles]
        return {
            **{k: request[k] for k in ('review_id', 'candidate', 'scope')},
            'host_scope': 'isolated-test', 'status': 'COMPLETED', 'isolated_read_only': True,
            'quiescent': True, 'sessions': sessions, 'chief_session_id': 'review-chief',
            'chief_evidence_ref': 'evidence-chief', 'recommendation': 'Reproduce using fixed inputs',
            'participants': [
                {**row, 'status': 'COMPLETED', 'result_ref': 'result-' + row['role'],
                 'evidence_ref': 'evidence-' + row['role']} for row in sessions
            ],
            'objections': [{'id': 'O1', 'material': True}],
            'chief_response': {'O1': {'disposition': 'ACCEPTED', 'reason': 'recorded reproduction'}},
            'disposition': 'CONTINUE',
        }

    def test_review_before_builder_on_required_ac_regression(self):
        self.setup_review()
        self.c['acceptance'].append({
            'id': 'AC2', 'required': True, 'kind': 'command',
            'argv': [sys.executable, '-c', 'import pathlib,sys;sys.exit(int(pathlib.Path("regression").exists()))'],
        })

        def change_candidate(receipt, timeout):
            if self.a.calls == 1:
                (self.root / 'regression').touch()
            else:
                (self.root / 'regression').unlink()
                (self.root / 'ok').touch()
            return 'COMPLETED'

        self.a.wait = change_candidate
        self.assertEqual(self.runloop(), 'PASS')
        self.assertEqual(self.a.order, ['Builder', 'Review', 'Builder'])
        self.assertEqual(self.a.review_calls[0]['regressed_ac'], ['AC2'])
        self.assertEqual(self.a.packet_sent['review_ref'], self.a.review_calls[0]['review_id'])
        self.assertEqual(get_status(self.root)['recorded_input'], 6)

    def test_stall_threshold_and_reuses_same_evidence(self):
        for threshold, expected_reviews, expected_stall in [
            (1, ['Review'], 2),
            (2, ['Review'], 2),
            (3, ['Review'], 3),
        ]:
            with self.subTest(threshold=threshold):
                self.setup_review(stall=threshold)
                from shutil import rmtree
                rmtree(self.root / '.thinktank', ignore_errors=True)
                self.a.calls = 0
                self.assertEqual(self.runloop(), 'STALLED')
                self.assertEqual([item for item in self.a.order if item == 'Review'], expected_reviews)
                status = get_status(self.root)
                self.assertEqual(status['stall'], expected_stall)
                self.assertIn('NO_IMPROVEMENT', status['review_due']['triggers'])
                self.assertEqual(status['review']['status'], 'COMPLETED')

    def test_stall_threshold_one_observe_stops_and_enforce_allows_one_fresh_rework(self):
        from shutil import rmtree
        # Observe mode: stall_rounds=1 stops immediately after 1 failed round without review
        self.setup_review(stall=1)
        self.c['review_mode'] = 'observe'
        self.assertEqual(self.runloop(), 'STALLED')
        self.assertEqual(self.a.order, ['Builder'])
        self.assertEqual(get_status(self.root)['review']['status'], 'NOT_DISPATCHED')

        # Enforce mode: stall_rounds=1 consults review_gate before stopping, allowing 1 bounded rework to PASS
        rmtree(self.root / '.thinktank', ignore_errors=True)
        self.a = Fake(self.root)
        self.setup_review(stall=1)

        def fix_on_second_round(receipt, timeout):
            if self.a.calls == 2:
                (self.root / 'ok').touch()
            return 'COMPLETED'

        self.a.wait = fix_on_second_round
        self.assertEqual(self.runloop(), 'PASS')
        self.assertEqual(self.a.order, ['Builder', 'Review', 'Builder'])
        self.assertEqual(self.a.packet_sent['review_ref'], self.a.review_calls[0]['review_id'])

    def test_enforce_blocks_unavailable_and_observe_does_not_dispatch_review(self):
        self.setup_review(stall=2)
        self.a.review = None
        self.assertEqual(self.runloop(), 'BLOCKED')
        self.assertEqual(self.a.calls, 1)
        self.assertEqual(get_status(self.root)['review']['status'], 'NOT_DISPATCHED')

        from shutil import rmtree
        rmtree(self.root / '.thinktank')
        self.a.calls = 0
        self.c['review_mode'] = 'observe'
        self.assertEqual(self.runloop(), 'STALLED')
        self.assertEqual(self.a.calls, 2)
        self.assertEqual(get_status(self.root)['review']['status'], 'NOT_DISPATCHED')

    def test_review_rejects_untrusted_or_incomplete_receipts(self):
        from shutil import rmtree
        for replacement in (
            {'chief_response': {}}, {'candidate': 'stale'}, {'host_scope': 'wrong'},
            {'participants': []}, {'isolated_read_only': False}, {'sessions': []},
            {'chief_response': {'O1': {'disposition': 'DEFERRED', 'reason': 'needs approval'}}},
        ):
            with self.subTest(replacement=replacement):
                self.setup_review()
                rmtree(self.root / '.thinktank', ignore_errors=True)
                self.a.calls = 0
                self.a.completion = lambda request: {**self.review_receipt(request), **replacement}
                self.assertEqual(self.runloop(), 'BLOCKED')
                self.assertEqual(self.a.calls, 1)
                self.assertEqual(get_status(self.root)['review']['status'], 'RESULT_UNKNOWN')

    def test_review_lost_receipt_reconciles_without_restart_or_duplicate_charge(self):
        self.setup_review()
        self.a.completion = lambda request: None
        self.assertEqual(self.runloop(), 'BLOCKED')
        self.assertEqual(self.a.order, ['Builder', 'Review'])
        controller = Controller(self.root, self.path, self.a)
        self.assertEqual(controller.resume(), 'RECONCILE_REQUIRED')
        self.a.completion = self.review_receipt
        self.assertEqual(controller.resume(confirm_reconciled=True), 'STALLED')
        self.assertEqual(self.a.order, ['Builder', 'Review', 'Builder', 'Builder'])
        # Round 1 resume + Round 2 + Round 3 stall review_gate check all reconcile the same review without restarting it
        self.assertEqual(len(self.a.reconcile_calls), 3)
        self.assertEqual(len(self.a.review_calls), 1)
        state = json.loads(controller.path.read_text())
        self.assertEqual(sum(state['review_usage'].values()), 6)
        self.assertEqual(state['round'], 3)

    def test_strict_ownership_uses_separate_review_and_builder_receipts(self):
        self.setup_review(stall=2)
        self.a.requires_task_ownership = True

        def dispatch(packet, *, on_prepared):
            self.a.calls += 1
            self.a.order.append('Builder')
            receipt = {
                'goal_id': packet['goal_id'], 'task_contract': packet['task_contract'],
                'chief': 'chief', 'children': [], 'builders': [],
            }
            on_prepared(receipt)
            return receipt

        def finish(receipt, _remaining):
            builder = f'owned-builder-{self.a.calls}'
            receipt.update(children=[builder], builders=[builder])
            return 'COMPLETED'

        self.a.dispatch = dispatch
        self.a.reconcile_owned_round = finish
        self.assertEqual(self.runloop(), 'STALLED')
        self.assertEqual(self.a.order, ['Builder', 'Review', 'Builder'])
        status = get_status(self.root)
        self.assertIsNone(status['pending_round'])
        self.assertEqual(status['sessions'], ['chief', 'owned-builder-1', 'owned-builder-2'])
        self.assertEqual(status['recorded_input'], 6)

    def test_authorized_minutes_interruption_and_resume_update_one_record(self):
        from unittest.mock import patch
        self.setup_review(stall=2)
        protected = self.root.parent / 'authority'
        protected.mkdir(mode=0o700)
        records = protected / 'records'
        records.mkdir(mode=0o700)
        authority = protected / 'records.json'
        scope = {'project': 'synthetic', 'principal': 'operator', 'goal_id': 'G1', 'version': 1}
        authority.write_text(json.dumps({
            'schema_version': 1, 'workspace': str(self.root), 'scope': scope,
            'records_dir': str(records), 'permissions': ['minutes', 'read'],
        }))
        authority.chmod(0o600)
        with patch.dict(os.environ, {'THINKTANK_REVIEW_AUTHORIZATION': str(authority)}):
            self.a.completion = lambda request: None
            self.assertEqual(self.runloop(), 'BLOCKED')
            status = get_status(self.root)
            self.assertEqual(status['review']['minutes_status'], 'SAVED')
            record_path = Path(status['review']['minutes_ref'])
            self.a.completion = self.review_receipt
            self.assertEqual(Controller(self.root, self.path, self.a).resume(confirm_reconciled=True), 'STALLED')
        records = json.loads(record_path.read_text())['minutes']
        self.assertEqual(len(records), 1)
        entry = next(iter(records.values()))
        self.assertEqual(entry['revision'], 2)
        self.assertEqual(entry['content']['status'], 'COMPLETED')
        self.assertEqual(len(entry['content']['participants']), 3)
        self.assertEqual(len(self.a.review_calls), 1)

    def test_read_only_review_disposition_ends_before_next_builder(self):
        self.setup_review()
        self.a.completion = lambda request: {
            **self.review_receipt(request), 'disposition': 'RETHINK',
            'recommendation': 'Try a different repair strategy',
        }
        self.assertEqual(self.runloop(), 'RETHINK')
        self.assertEqual(self.a.order, ['Builder', 'Review'])
        self.assertEqual(get_status(self.root)['review']['disposition'], 'RETHINK')

    def test_review_rechecks_candidate_writers_and_cumulative_input(self):
        from shutil import rmtree
        for change, expected in [('candidate', 'BLOCKED'), ('writer', 'BLOCKED'), ('usage', 'BUDGET_LIMIT')]:
            with self.subTest(change=change):
                self.setup_review()
                rmtree(self.root / '.thinktank', ignore_errors=True)
                self.a.calls = 0
                self.a.active = False
                self.a.usage = 0

                def completion(request):
                    if change == 'candidate':
                        (self.root / 'changed').touch()
                    elif change == 'writer':
                        self.a.active = True
                    else:
                        self.a.usage = 95
                    return self.review_receipt(request)

                self.a.completion = completion
                self.assertEqual(self.runloop(), expected)
                self.assertEqual(self.a.calls, 1)

    def test_review_does_not_overflow_builder_packet_with_large_chinese_recommendation(self):
        self.setup_review(stall=2)
        self.a.completion = lambda request: {**self.review_receipt(request), 'recommendation': '审议' * 600}
        self.assertEqual(self.runloop(), 'STALLED')
        self.assertEqual(self.a.calls, 2)
        self.assertLess(len(json.dumps(self.a.packet_sent, ensure_ascii=False).encode()), 12000)
        self.assertNotIn('recommendation', self.a.packet_sent)

    def test_record_failure_does_not_relaunch_or_allow_unverified_receipt(self):
        self.setup_review()
        self.write_contract()
        controller = Controller(self.root, self.path, self.a)

        attempts = []
        def record(review, receipt):
            attempts.append(review['review_id'])
            if len(attempts) == 1:
                raise OSError('write failed')
            return {'minutes_status': 'SAVED', 'minutes_ref': 'minutes:review'}

        controller.record_minutes = record
        self.assertEqual(controller.run(), 'STALLED')
        self.assertEqual(len(self.a.review_calls), 1)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])
        self.assertEqual(get_status(self.root)['review']['minutes_status'], 'SAVED')

    def test_candidate_fingerprint_non_git_under_chinese_locale(self):
        from goal_loop_v2.deliberation import candidate_fingerprint
        old_lang, old_lc = os.environ.get('LANG'), os.environ.get('LC_ALL')
        try:
            os.environ['LANG'] = 'zh_CN.UTF-8'
            os.environ.pop('LC_ALL', None)
            fp1 = candidate_fingerprint(self.root, 5.0)
            self.assertEqual(len(fp1), 64)
            (self.root / 'locale_probe.txt').write_text('中文\n', encoding='utf-8')
            fp2 = candidate_fingerprint(self.root, 5.0)
            self.assertNotEqual(fp1, fp2)
        finally:
            if old_lang is None:
                os.environ.pop('LANG', None)
            else:
                os.environ['LANG'] = old_lang
            if old_lc is not None:
                os.environ['LC_ALL'] = old_lc

    # --- Existing V2 controller tests ---
    def test_pass(self):
        self.assertEqual(self.runloop(), 'PASS')
        self.assertEqual(self.a.calls, 1)
        events = [json.loads(l)['phase'] for l in (self.root / '.thinktank/goal-runtime/events.jsonl').read_text().splitlines()]
        self.assertIn('REWORK', events)
        self.assertEqual(self.runloop(), 'PASS')
        self.assertEqual(self.a.calls, 1)

    def test_final_budget(self):
        orig = self.a.wait
        self.a.wait = lambda r, t: (setattr(self.a, 'usage', 101), orig(r, t))[1]
        self.assertEqual(self.runloop(), 'BUDGET_LIMIT')
        state = json.loads((self.root / '.thinktank/goal-runtime/state.json').read_text())
        self.assertEqual(state['functional_status'], 'PASS')
        self.assertEqual(state['budget_status'], 'EXCEEDED')

    def test_stall(self):
        self.a.fix = False
        self.assertEqual(self.runloop(), 'STALLED')
        self.assertEqual(self.a.calls, 2)

    def test_unknown_usage(self):
        self.a.usage = None
        self.assertEqual(self.runloop(), 'BLOCKED')
        self.assertEqual(self.a.calls, 0)

    def test_budget(self):
        self.a.usage = 100
        self.assertEqual(self.runloop(), 'BUDGET_LIMIT')

    def test_active(self):
        self.a.active = True
        self.assertEqual(self.runloop(), 'BLOCKED')

    def test_no_builder(self):
        self.a.done = False
        self.assertEqual(self.runloop(), 'BLOCKED')

    def test_human(self):
        self.c['acceptance'].append({'id': 'H', 'required': True, 'kind': 'human'})
        self.assertEqual(self.runloop(), 'USER_REVIEW')

    def test_round_limit(self):
        self.a.fix = False
        self.c['budget']['max_rounds'] = 1
        self.assertEqual(self.runloop(), 'BUDGET_LIMIT')

    def test_ambiguous(self):
        self.write_contract()
        c = Controller(self.root, self.path, self.a)
        c.s = {'fingerprints': c.fp, 'round': 0, 'sessions': [], 'goal_id': 'G1', 'version': 1}
        c.save('DISPATCHING')
        self.assertEqual(c.run(), 'RECONCILE_REQUIRED')
        self.assertEqual(self.a.calls, 0)

    def test_tamper(self):
        orig = self.a.wait
        self.a.wait = lambda r, t: (Path(self.c['goal_file']).write_text('changed'), orig(r, t))[1]
        self.assertEqual(self.runloop(), 'BLOCKED')

    # --- Migrated V1 regression tests + unified V2 CLI subcommands ---
    def test_verify_cli_fail_then_pass_no_adapter(self):
        self.write_contract()
        r1 = self.cli('verify', '--workspace', str(self.root), '--contract', str(self.path), '--json')
        self.assertEqual(r1.returncode, 1, r1.stderr)
        d1 = json.loads(r1.stdout)
        self.assertEqual(d1['phase'], 'FAIL')
        self.assertEqual(d1['seq'], 1)
        self.assertTrue(Path(d1['logs'][0]).is_file())

        (self.root / 'ok').touch()
        r2 = self.cli('verify', '--workspace', str(self.root), '--contract', str(self.path), '--json')
        self.assertEqual(r2.returncode, 0, r2.stderr)
        d2 = json.loads(r2.stdout)
        self.assertEqual(d2['phase'], 'PASS')
        self.assertEqual(d2['seq'], 2)

    def test_verify_timeout_and_tamper_blocked(self):
        self.c['budget']['verify_timeout'] = 1
        self.c['acceptance'][0]['argv'] = [sys.executable, '-c', 'import time; time.sleep(3)']
        self.write_contract()
        rec = verify_once(self.root, self.path)
        self.assertEqual(rec['phase'], 'BLOCKED')
        self.assertIn('timed out', rec['reason'])

        # Tampering with goal_file during AC execution -> BLOCKED
        self.c['budget']['verify_timeout'] = 5
        self.c['acceptance'][0]['argv'] = [
            sys.executable, '-c', f'import pathlib; pathlib.Path({str(self.goal)!r}).write_text("tampered")'
        ]
        self.write_contract()
        rec2 = verify_once(self.root, self.path)
        self.assertEqual(rec2['phase'], 'BLOCKED')
        self.assertIn('protected input changed', rec2['reason'])

    def test_chief_rethink(self):
        self.a.outcome = 'RETHINK'
        self.assertEqual(self.runloop(), 'RETHINK')

    def test_incomplete_background_receipt(self):
        # Missing builders in receipt (e.g., only background launch without builder completion) -> BLOCKED
        self.a.dispatch = lambda p: {'chief': 'chief', 'children': ['c1'], 'builders': []}
        self.assertEqual(self.runloop(), 'BLOCKED')

    def test_resume_safe_recovery_without_duplicate_dispatch(self):
        self.write_contract()
        c = Controller(self.root, self.path, self.a)
        c.s = {
            'goal_id': 'G1',
            'version': 1,
            'mode': 'run',
            'round': 2,
            'fingerprints': c.fp,
            'started': 1e12,  # won't time out
            'sessions': ['chief', 'builder1'],
            'previous': {'AC1': 'FAIL'},
            'stall': 0,
            'chief': 'chief',
        }
        c.save('WAITING')
        # Without --confirm-reconciled: refuses to repeat uncertain dispatch
        self.assertEqual(c.resume(confirm_reconciled=False), 'RECONCILE_REQUIRED')
        self.assertEqual(self.a.calls, 0)

        # Workspace already satisfies AC after manual reconciliation -> resume verifies PASS with 0 new dispatches
        (self.root / 'ok').touch()
        c.s['started'] = __import__('time').time()
        c.save('WAITING')
        self.assertEqual(c.resume(confirm_reconciled=True, note='checked disk; builder1 finished'), 'PASS')
        self.assertEqual(self.a.calls, 0)
        events = [json.loads(l)['phase'] for l in (self.root / '.thinktank/goal-runtime/events.jsonl').read_text().splitlines()]
        self.assertIn('RECOVERING', events)

    def test_status_cli_and_task_guard_replan_required(self):
        self.write_contract()
        # Create a paused Task Guard ledger entry for G1
        tg_dir = self.root / '.thinktank' / 'runtime-v2'
        tg_dir.mkdir(parents=True, mode=0o700)
        ledger = tg_dir / 'task-guard.json'
        ledger.write_text(json.dumps({
            'version': 2,
            'tasks': {
                'G1_b1': {
                    'task_id': 'G1_b1', 'goal_id': 'G1', 'agent': 'builder',
                    'plan': 1, 'rejections': 3, 'total_rejections': 3, 'progress': 0,
                },
            },
            'sessions': {},
            'seen_events': [],
        }), encoding='utf-8')
        os.chmod(ledger, 0o600)

        # Controller stops cleanly at REPLAN_REQUIRED instead of dispatching again
        self.assertEqual(Controller(self.root, self.path, self.a).run(), 'REPLAN_REQUIRED')
        self.assertEqual(self.a.calls, 0)

        # Status CLI reports both Goal phase and Task Guard summary without adapter
        r = self.cli('status', '--workspace', str(self.root), '--contract', str(self.path), '--json')
        self.assertEqual(r.returncode, 0, r.stderr)
        st = json.loads(r.stdout)
        self.assertEqual(st['phase'], 'REPLAN_REQUIRED')
        self.assertEqual(st['task_guard']['status'], 'REPLAN_REQUIRED')
        self.assertEqual(st['task_guard']['paused_tasks'], ['G1_b1'])

        # Resume refuses while Task Guard is still paused
        self.assertEqual(Controller(self.root, self.path, self.a).resume(confirm_reconciled=True), 'REPLAN_REQUIRED')

        # After trusted approval clears rejections and increments plan, resume succeeds!
        data = json.loads(ledger.read_text(encoding='utf-8'))
        data['tasks']['G1_b1']['plan'] = 2
        data['tasks']['G1_b1']['rejections'] = 0
        ledger.write_text(json.dumps(data), encoding='utf-8')
        self.assertEqual(Controller(self.root, self.path, self.a).resume(confirm_reconciled=True, note='plan 2 approved'), 'PASS')
        self.assertEqual(self.a.calls, 1)

    def test_status_uninitialized_workspace(self):
        info = get_status(self.root)
        self.assertEqual(info['phase'], 'NOT_INITIALIZED')

    def test_resume_cumulative_recovery_budget_limit(self):
        self.c['budget']['max_recoveries'] = 2
        self.write_contract()
        c = Controller(self.root, self.path, self.a)
        c.s = {
            'goal_id': 'G1',
            'version': 1,
            'mode': 'run',
            'round': 1,
            'fingerprints': c.fp,
            'started': __import__('time').time(),
            'sessions': ['chief'],
            'previous': {'AC1': 'FAIL'},
            'stall': 1,
            'recoveries': 2,
            'last_recovery_round': 1,
            'chief': 'chief',
        }
        c.save('WAITING')
        # Exceeding max_recoveries stops with BUDGET_LIMIT and zero new dispatches
        self.assertEqual(c.resume(confirm_reconciled=True, note='3rd recovery'), 'BUDGET_LIMIT')
        self.assertEqual(self.a.calls, 0)

        # No progress between recoveries stops with STALLED
        c.s['recoveries'] = 1
        c.save('WAITING')
        self.assertEqual(c.resume(confirm_reconciled=True, note='no progress'), 'STALLED')
        self.assertEqual(self.a.calls, 0)


    def owned_adapter(self):
        adapter = self.a
        adapter.requires_task_ownership = True
        adapter.stage = 'BLOCKED'
        adapter.metered_sessions = []
        adapter.usage = 25

        def dispatch(packet, *, on_prepared):
            adapter.calls += 1
            adapter.packet = packet
            receipt = {
                'goal_id': packet['goal_id'], 'task_contract': packet['task_contract'],
                'chief': 'chief', 'children': [], 'builders': [],
            }
            on_prepared(receipt)
            # Emulate the caller losing the return receipt after the write intent was saved.
            raise ConnectionResetError('lost receipt')

        def reconcile(receipt, remaining):
            self.assertGreater(remaining, 0)
            receipt['children'] = ['original', 'replacement']
            receipt['recovery_count'] = 1
            if adapter.stage == 'COMPLETED':
                receipt['builders'] = ['replacement']
                (self.root / 'ok').touch()
            return adapter.stage

        def usage(sessions):
            adapter.metered_sessions.append(list(sessions))
            return adapter.usage

        adapter.dispatch = dispatch
        adapter.reconcile_owned_round = reconcile
        adapter.recorded_input = usage
        return adapter

    def test_resume_owned_round_reconciles_lost_receipt_without_new_dispatch(self):
        self.write_contract()
        adapter = self.owned_adapter()
        c = Controller(self.root, self.path, adapter)
        self.assertEqual(c.run(), 'BLOCKED')
        self.assertEqual(c.s['pending_round'], 1)
        packet = adapter.packet
        self.assertEqual(packet['task_contract']['owner_role'], 'builder')
        self.assertEqual(packet['task_budget']['recorded_input_before_round'], 25)
        self.assertEqual(c.resume(), 'RECONCILE_REQUIRED')
        self.assertEqual(c.resume(confirm_reconciled=True), 'BLOCKED')
        self.assertEqual(adapter.calls, 1)
        adapter.stage = 'COMPLETED'
        self.assertEqual(c.resume(confirm_reconciled=True), 'PASS')
        self.assertEqual(adapter.calls, 1)
        self.assertIsNone(c.s['pending_round'])
        self.assertEqual(c.s['recoveries'], 1)
        self.assertEqual(adapter.metered_sessions[-1], ['chief', 'original', 'replacement'])

    def test_owned_round_does_not_accept_over_budget_recovery_chain(self):
        self.write_contract()
        adapter = self.owned_adapter()
        c = Controller(self.root, self.path, adapter)
        self.assertEqual(c.run(), 'BLOCKED')
        adapter.stage = 'COMPLETED'
        adapter.usage = 101
        self.assertEqual(c.resume(confirm_reconciled=True), 'BUDGET_LIMIT')
        self.assertEqual(adapter.calls, 1)
        self.assertEqual(adapter.metered_sessions[-1], ['chief', 'original', 'replacement'])

    def test_contract_cannot_assign_builder_work_to_chief(self):
        self.c['task_contract'] = {'task_id': 'BUILD', 'owner_role': 'chief', 'plan_version': 1}
        self.write_contract()
        with self.assertRaisesRegex(AssertionError, 'owner must be Builder'):
            Controller(self.root, self.path, self.a)


if __name__ == '__main__':
    unittest.main()

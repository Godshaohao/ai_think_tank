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

import json, unittest, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from goal_loop_v2.opencode_adapter import Adapter


TASK = {
    'task_id': 'G8-v1-r1', 'owner_role': 'builder', 'owner_session': None,
    'plan_version': 1, 'dispatch_id': 'G8-v1-r1-dispatch',
}


class TestAdapter(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.a = Adapter({
            'workspace': self.tmp.name,
            'base_url': 'http://127.0.0.1:12345',
            'host_contract_verified': True,
            'task_ownership_enforced': True,
            'usage_mode': 'inclusive',
        })

    def test_gate(self):
        with self.assertRaises(RuntimeError):
            Adapter({'workspace': self.tmp.name, 'base_url': 'http://127.0.0.1:12345'})
        with self.assertRaises(ValueError):
            Adapter({'workspace': self.tmp.name, 'base_url': 'http://example.com'})

    def test_ownership_enforcement_must_be_verified_before_admission(self):
        self.a.c.pop('task_ownership_enforced')
        self.a.call = lambda *args: self.fail('must not contact host')
        with self.assertRaisesRegex(RuntimeError, 'enforcement not verified'):
            self.a.dispatch({'chief': None, 'goal_id': 'G8', 'task_contract': TASK},
                            on_prepared=lambda _: self.fail('must not prepare dispatch'))

    def test_v250_session_envelopes_and_explicit_role_selection(self):
        calls = []
        selected = {}
        def call(path, body=None):
            calls.append((path, body))
            if path == '/api/session':
                return {'data': {'id': 'new'}}
            if path == '/api/session/active':
                return {'data': {'busy': {'status': 'running'}}}
            if path == '/api/session/new/agent':
                selected.update(body)
                return None
            if path == '/api/session/new':
                return {'data': {'id': 'new', 'parentID': 'parent', **selected}}
            raise AssertionError(path)
        self.a.call = call
        self.assertEqual(self.a.create_session('test', 'builder', 'parent'), 'new')
        self.assertEqual(calls[0][1], {'title': 'test', 'parentID': 'parent'})
        self.assertIn(('/api/session/new/agent', {'agent': 'builder'}), calls)
        self.assertEqual(self.a.active(), {'busy'})
        self.a.call = lambda *_: {'data': {'unknown': False}}
        with self.assertRaisesRegex(RuntimeError, 'unknown active response'):
            self.a.active()

    def test_pages(self):
        self.a.call = lambda path: {'data': [{'id': 'b'}], 'cursor': {}} if 'cursor=' in path else {'data': [{'id': 'a'}], 'cursor': {'next': 'p'}}
        self.assertEqual([x['id'] for x in self.a.pages('/api/session')], ['a', 'b'])

    def test_tree(self):
        self.a.pages = lambda path, q: [{'id': x} for x in {'a': ['b'], 'b': ['c'], 'c': []}[q['parentID']]]
        self.assertEqual(self.a.tree(['a']), {'a', 'b', 'c'})

    def test_usage(self):
        self.a.tree = lambda ids: {'a', 'b'}
        self.a.pages = lambda *a: [{'type': 'assistant', 'tokens': {'input': 100}}]
        self.assertEqual(self.a.recorded_input(['a']), 200)
        self.a.pages = lambda *a: [{'type': 'assistant'}]
        self.assertIsNone(self.a.recorded_input(['a']))

    def test_boundary(self):
        self.assertFalse(self.a.boundary({}, 'COMPACT_AT_BOUNDARY'))

    def test_task_guard_prebind_and_isolation(self):
        strict = Adapter({
            'workspace': self.tmp.name,
            'base_url': 'http://127.0.0.1:12345',
            'host_contract_verified': True,
            'task_ownership_enforced': True,
            'usage_mode': 'inclusive',
            'task_guard_strict': True,
        })
        prompts = []

        def fake_call(path, body=None):
            if path == '/api/session' and body is not None:
                return {'id': 'chief_s1'}
            if path == '/api/session/chief_s1':
                return {'id': 'chief_s1', 'agent': 'chief'}
            if path.startswith('/api/session?'):
                return {'data': [], 'cursor': {}}
            if path == '/api/session/chief_s1/prompt':
                prompts.append(body)
                return {'ok': True}
            raise AssertionError(path)

        strict.call = fake_call
        task = dict(TASK, task_id='G7-v1-r1')
        declared = []
        strict.declare_owner = lambda chief, goal, spec, budget: declared.append((chief, goal, spec, budget))
        receipt = strict.dispatch(
            {'goal_id': 'G7', 'version': 1, 'chief': None, 'task_contract': task},
            on_prepared=lambda record: self.assertEqual(record['dispatch_state'], 'DISPATCHING'),
        )
        self.assertEqual(declared, [('chief_s1', 'G7', task, None)])
        self.assertEqual(receipt['chief'], 'chief_s1')
        self.assertEqual(len(prompts), 1)
        st = strict.task_guard_status('G7_chief')
        self.assertEqual(st['goal_id'], 'G7')
        self.assertEqual(st['agent'], 'chief')
        # Independent Builder bound separately under same Goal ID
        strict.bind_session_task('builder_s1', 'G7_b1', goal_id='G7', agent='builder', parent_session_id='chief_s1')
        strict.bind_session_task('builder_s2', 'G7_b2', goal_id='G7', agent='builder', parent_session_id='chief_s1')
        full = strict.task_guard_status()
        self.assertEqual(full['sessions']['builder_s1']['goal_id'], 'G7')
        self.assertEqual(full['sessions']['builder_s2']['goal_id'], 'G7')
        self.assertNotEqual(full['sessions']['builder_s1']['task_id'], full['sessions']['builder_s2']['task_id'])

    def test_dispatch_records_intent_before_prompt_and_never_reposts(self):
        events = []

        def call(path, body=None):
            if path == '/api/session/chief':
                return {'agent': 'chief'}
            self.assertEqual(path, '/api/session/chief/prompt')
            events.append('prompt')
            raise ConnectionResetError('lost acknowledgement')

        self.a.call = call
        self.a.bind_session_task = lambda *args, **kwargs: events.append('bind')
        self.a.declare_owner = lambda *args: events.append('declare')
        packet = {'chief': 'chief', 'goal_id': 'G8', 'task_contract': TASK}
        receipt = self.a.dispatch(packet, on_prepared=lambda _: events.append('persist'))
        self.assertEqual(events, ['persist', 'bind', 'declare', 'prompt'])
        self.assertEqual(receipt['dispatch_state'], 'DISPATCH_UNKNOWN')
        self.assertEqual(receipt['children'], [])
        self.assertEqual(receipt['builders'], [])

    def ownership_fixture(self, sessions):
        receipt = {
            'chief': 'chief', 'goal_id': 'G8', 'task_contract': TASK,
            'children': [], 'builders': [], 'dispatch_state': 'DISPATCH_UNKNOWN',
        }
        task = {
            'task_id': TASK['task_id'], 'goal_id': 'G8', 'delegated_by': 'chief',
            'owner_role': 'builder', 'plan_version': 1, 'owner_sessions': sessions,
            'owner_dispatch': TASK['dispatch_id'],
            'owner_session': sessions[-1] if sessions else None,
        }
        self.a.task_guard_status = lambda key=None: task if key else {'policy': {'stop_after': 3}}
        self.a.tree = lambda ids: {'chief', 'original', 'unrelated'}
        self.a.active = lambda: set()
        self.a.call = lambda path: {
            'agent': 'chief' if path.endswith('/chief') else 'builder',
            'outcome': 'succeeded',
        }
        return receipt, task

    def test_recovery_needs_confirmed_continuity(self):
        receipt, task = self.ownership_fixture(['original', 'replacement'])
        task['owner_last_recovery'] = {'id': 'attempt', 'from': 'original'}
        directory = Path(self.tmp.name) / '.thinktank/runtime-v2/session-recoveries'
        directory.mkdir(parents=True, mode=0o700)
        path = directory / 'attempt.json'
        record = {
            'version': 2, 'recoveryId': 'attempt', 'taskId': TASK['task_id'], 'goalId': 'G8',
            'planVersion': 1, 'ownerRole': 'builder', 'oldSession': 'original', 'requestedAt': 10,
            'newSession': 'replacement', 'phase': 'SUBMITTED',
        }
        path.write_text(json.dumps(record))
        path.chmod(0o600)
        self.assertEqual(self.a.reconcile_owned_round(receipt, 0.01), 'BLOCKED')
        self.assertEqual(receipt['children'], ['original', 'replacement'])
        self.assertEqual(receipt['recovery_count'], 1)
        self.assertEqual(receipt['builders'], [])
        record['phase'] = 'SUCCEEDED'
        record['confirmation'] = {
            'state': 'SUCCEEDED', 'session': 'unrelated', 'recoveryId': 'attempt',
            'evidenceId': 'proof',
        }
        path.write_text(json.dumps(record))
        self.assertEqual(self.a.reconcile_owned_round(receipt, 0.01), 'BLOCKED')
        record['confirmation']['session'] = 'replacement'
        path.write_text(json.dumps(record))
        self.assertEqual(self.a.reconcile_owned_round(receipt, 0.1), 'COMPLETED')
        self.assertEqual(receipt['builders'], ['replacement'])
        # A later recovery attempt on the same owner must not reuse an earlier success.
        later = directory / 'later.json'
        later.write_text(json.dumps(dict(
            record, recoveryId='later', requestedAt=11, oldSession='replacement',
            newSession=None, phase='BLOCKED',
        )))
        later.chmod(0o600)
        self.assertEqual(self.a.reconcile_owned_round(receipt, 0.01), 'BLOCKED')
        self.assertEqual(receipt['builders'], [])

    def test_ownership_rejects_role_changes_and_limits_pause_to_current_task(self):
        receipt, task = self.ownership_fixture(['original'])
        self.assertEqual(self.a.reconcile_owned_round(receipt, 0.1), 'COMPLETED')
        task['owner_role'] = 'chief'
        with self.assertRaisesRegex(RuntimeError, 'ownership or approved plan changed'):
            self.a.reconcile_owned_round(receipt, 0.1)
        task['owner_role'] = 'builder'
        task['rejections'] = 3
        self.a.active = lambda: {'original'}
        self.assertEqual(self.a.reconcile_owned_round(receipt, 0.1), 'REPLAN_REQUIRED')


if __name__ == '__main__':
    unittest.main()

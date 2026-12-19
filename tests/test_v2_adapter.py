import unittest, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from goal_loop_v2.opencode_adapter import Adapter


class TestAdapter(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.a = Adapter({
            'workspace': self.tmp.name,
            'base_url': 'http://127.0.0.1:12345',
            'host_contract_verified': True,
            'usage_mode': 'inclusive',
        })

    def test_gate(self):
        with self.assertRaises(RuntimeError):
            Adapter({'workspace': self.tmp.name, 'base_url': 'http://127.0.0.1:12345'})
        with self.assertRaises(ValueError):
            Adapter({'workspace': self.tmp.name, 'base_url': 'http://example.com'})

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
        receipt = strict.dispatch({'goal_id': 'G7', 'version': 1, 'chief': None})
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

    def test_dispatch_econnreset_reconciliation_adopt_vs_failed_vs_unknown(self):
        # Case A: ECONNRESET after host already created child Builder -> adopt existing without re-dispatching
        prompt_calls = []

        def fake_call_adopt(path, body=None):
            if path == '/api/session/chief_1':
                return {'id': 'chief_1', 'agent': 'chief'}
            if path.startswith('/api/session?parentID=chief_1'):
                if not prompt_calls:
                    return {'data': [], 'cursor': {}}
                return {'data': [{'id': 'builder_created'}], 'cursor': {}}
            if path.startswith('/api/session?parentID=builder_created'):
                return {'data': [], 'cursor': {}}
            if path == '/api/session/builder_created':
                return {'id': 'builder_created', 'agent': 'builder', 'outcome': 'running'}
            if path == '/api/session/chief_1/prompt':
                prompt_calls.append(body)
                raise ConnectionResetError('ECONNRESET after host accepted')
            raise AssertionError(path)

        self.a.call = fake_call_adopt
        receipt = self.a.dispatch({'goal_id': 'G8', 'version': 1, 'chief': 'chief_1'})
        self.assertEqual(len(prompt_calls), 1)
        self.assertTrue(receipt['adopted'])
        self.assertEqual(receipt['children'], ['builder_created'])
        self.assertEqual(receipt['builders'], ['builder_created'])
        self.assertEqual(receipt['dispatch_state'], 'RUNNING')

        # Case B: ECONNRESET before child was created -> DISPATCH_FAILED (no blind retry inside Adapter)
        prompt_calls.clear()

        def fake_call_not_created(path, body=None):
            if path == '/api/session/chief_1':
                return {'id': 'chief_1', 'agent': 'chief'}
            if path.startswith('/api/session?parentID=chief_1'):
                return {'data': [], 'cursor': {}}
            if path == '/api/session/chief_1/prompt':
                prompt_calls.append(body)
                raise ConnectionResetError('ECONNRESET before creation')
            raise AssertionError(path)

        self.a.call = fake_call_not_created
        with self.assertRaisesRegex(RuntimeError, 'state=DISPATCH_FAILED action=SAFE_TO_REDISPATCH'):
            self.a.dispatch({'goal_id': 'G8', 'version': 1, 'chief': 'chief_1'})
        self.assertEqual(len(prompt_calls), 1)

        # Case C: Host query fails during reconciliation -> DISPATCH_UNKNOWN (pause, never duplicate)
        rec = self.a.reconcile_child_dispatch('chief_1', [], expected_agent='builder')
        self.assertEqual(rec['state'], 'DISPATCH_FAILED')
        self.a.tree = lambda ids: (_ for _ in ()).throw(ConnectionResetError('host down'))
        rec_unknown = self.a.reconcile_child_dispatch('chief_1', [], expected_agent='builder')
        self.assertEqual(rec_unknown['state'], 'DISPATCH_UNKNOWN')
        self.assertFalse(rec_unknown['can_redispatch'])


if __name__ == '__main__':
    unittest.main()

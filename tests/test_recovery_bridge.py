"""Offline bridge HTTP contract checks with a recording adapter."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from goal_loop_v2 import recovery_bridge


class Recorder:
    root = Path('/synthetic')
    agent = 'builder'

    def __init__(self):
        self.calls = []
        self.busy = set()

    def path(self, session):
        return '/api/session/' + session

    def session_info(self, session):
        return self.call(self.path(session))

    def create_session(self, title, role, parent=None):
        return self.call('/api/session', {'title': title, 'agent': role, 'parentID': parent})['id']

    def active(self):
        return self.busy

    def call(self, route, data=None):
        self.calls.append((route, data))
        return {'id': 'replacement', 'agent': self.agent, 'parentID': 'chief'}


class RecoveryBridgeTest(unittest.TestCase):
    def setUp(self):
        self.adapter = Recorder()
        self.task = dict(version=2, workspace='/synthetic', taskId='T', recoveryId='R',
                         ownerRole='builder', planVersion=3, parentSession='chief',
                         newSession='replacement', checkpoint={'next': 'continue'},
                         recordedInput=9, elapsedMs=20)

    def run_operation(self, name, **values):
        return recovery_bridge.handle(self.adapter, {}, {**self.task, 'operation': name, **values})

    def test_create_and_admit_one_same_role_session(self):
        receipt = self.run_operation('create')
        self.assertEqual((receipt['session'], receipt['idle']), ('replacement', True))
        self.assertEqual(self.adapter.calls[0][1]['parentID'], 'chief')
        self.assertTrue(self.run_operation('submit')['accepted'])
        self.assertEqual(len([path for path, _ in self.adapter.calls if path.endswith('/prompt')]), 1)

    def test_no_submit_without_idle_same_role(self):
        for role, busy in [('chief', set()), ('builder', {'replacement'})]:
            self.adapter.agent, self.adapter.busy = role, busy
            with self.assertRaises(RuntimeError):
                self.run_operation('submit')
        self.assertFalse(any(path.endswith('/prompt') for path, _ in self.adapter.calls))

    def test_read_operations_use_observer_and_workspace_must_match(self):
        with patch.object(recovery_bridge, 'observer', return_value=None) as observer:
            self.assertIsNone(self.run_operation('confirm'))
            observer.assert_called_once()
        self.assertEqual(self.adapter.calls, [])
        with self.assertRaises(ValueError):
            self.run_operation('create', workspace='/other')


if __name__ == '__main__':
    unittest.main()

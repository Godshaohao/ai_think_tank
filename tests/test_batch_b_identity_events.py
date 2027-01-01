"""Batch B Identity, Unified Event Contract, Heartbeat & Status Normalization Tests (MC-B01 .. MC-B03)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'tools'))

from tt_coord.importer import import_events_jsonl, import_task_guard  # noqa: E402
from tt_coord.store import (  # noqa: E402
    agent_heartbeat,
    agent_list,
    connect,
    events_query,
    init_db,
    normalize_agent_status,
    register_agent,
    register_project,
    register_source,
    sanitize_untrusted_text,
)


def _init_repo(p: Path):
    p.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q'], cwd=p, check=True)
    subprocess.run(['git', 'config', 'user.email', 't@e.c'], cwd=p, check=True)
    subprocess.run(['git', 'config', 'user.name', 'T'], cwd=p, check=True)
    (p / 'README.md').write_text('# repo\n', encoding='utf-8')
    subprocess.run(['git', 'add', '.'], cwd=p, check=True)
    subprocess.run(['git', 'commit', '-q', '-m', 'init'], cwd=p, check=True)


class TestBatchBIdentityAndEvents(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        os.chmod(self.tmp, 0o700)
        self.coord = self.tmp / 'coord'
        self.coord.mkdir(mode=0o700)
        init_db(self.coord)
        self.repo_a = self.tmp / 'repo_a'
        self.repo_b = self.tmp / 'repo_b'
        _init_repo(self.repo_a)
        _init_repo(self.repo_b)
        self.pa = register_project(self.coord, str(self.repo_a), project_id='proj-a')
        self.pb = register_project(self.coord, str(self.repo_b), project_id='proj-b')

    def tearDown(self):
        self._td.cleanup()

    def test_mc_b01_composite_identity_unknown_role_and_cross_project_isolation(self):
        # Missing role MUST default to UNKNOWN (never 'chief'!)
        reg_unk = register_agent(self.coord, 'proj-a', 'agent-no-role', None, host_instance_id='host-1')
        self.assertEqual(reg_unk['agent']['role'], 'UNKNOWN')

        # Register 4 Chiefs + 1 read-only Monitor Chief
        for idx in range(1, 5):
            register_agent(
                self.coord, 'proj-a', f'chief-{idx}', 'chief',
                host_instance_id=f'host-{idx}', worktree_id=self.pa['worktree_id'],
                mode='execution', model='dsv4.1-flash',
            )
        reg_mon = register_agent(
            self.coord, 'proj-a', 'chief-monitor', 'chief',
            host_instance_id='host-5', mode='monitor',
        )
        self.assertEqual(reg_mon['agent']['read_only'], 1)
        self.assertEqual(reg_mon['agent']['mode'], 'monitor')

        # Two different sources with the SAME raw session_id stay distinct via composite key (project, source, session)
        tg1 = self.repo_a / 'tg1.json'
        tg2 = self.repo_a / 'tg2.json'
        tg1.write_text(json.dumps({'sessions': {'ses-dup': {'agent': 'chief', 'task_id': 'T1', 'goal_id': 'G1'}}, 'tasks': {}}), encoding='utf-8')
        tg2.write_text(json.dumps({'sessions': {'ses-dup': {'agent': 'builder', 'parent_session_id': 'ses-dup', 'task_id': 'T2', 'goal_id': 'G1'}}, 'tasks': {}}), encoding='utf-8')
        s1 = register_source(self.coord, 'proj-a', str(tg1), 'task_guard', worktree_id=self.pa['worktree_id'])['source']['source_id']
        s2 = register_source(self.coord, 'proj-a', str(tg2), 'task_guard', worktree_id=self.pa['worktree_id'])['source']['source_id']
        import_task_guard(self.coord, 'proj-a', str(tg1), source_id=s1)
        import_task_guard(self.coord, 'proj-a', str(tg2), source_id=s2)

        al = agent_list(self.coord, 'proj-a', limit=20)
        self.assertEqual(al['coverage']['registered_chiefs'], 4)
        self.assertEqual(al['coverage']['monitor_observers'], 1)
        self.assertEqual(al['coverage']['scope'], 'single_host_sqlite_wal')
        comp_ids = {s['composite_id'] for s in al['sessions']}
        self.assertEqual(len(comp_ids), 2)
        # Cross-project isolation
        self.assertEqual(agent_list(self.coord, 'proj-b')['agents'], [])

    def test_mc_b02_sanitization_and_event_cursor_reset_required(self):
        # Sanitization strips ANSI/OSC escapes, control chars, and redacts secrets
        dirty = 'hello \x1b[31mRED\x1b[0m \x1b]0;pwn\x07 key=sk-secretvalue1234567890 token=ghp_abcdef1234567890123456'
        clean = sanitize_untrusted_text(dirty)
        self.assertNotIn('\x1b', clean)
        self.assertNotIn('sk-secretvalue', clean)
        self.assertNotIn('ghp_abcdef', clean)
        self.assertIn('[REDACTED]', clean)

        ev_file = self.repo_a / 'events.jsonl'
        ev_file.write_text(
            '\n'.join([
                json.dumps({'id': 'ev-1', 'kind': 'loaded', 'session': 'ses-1', 'msg': '\x1b[31mbad\x1b[0m sk-1234567890abcdef'}),
                json.dumps({'id': 'ev-2', 'kind': 'dispatch_state', 'session': 'ses-1', 'task_id': 'T1'}),
                json.dumps({'id': 'ev-3', 'kind': 'host_event', 'session': 'ses-1'}),
            ]) + '\n',
            encoding='utf-8',
        )
        sid = register_source(self.coord, 'proj-a', str(ev_file), 'events', worktree_id=self.pa['worktree_id'])['source']['source_id']
        import_events_jsonl(self.coord, 'proj-a', str(ev_file), source_id=sid)

        q1 = events_query(self.coord, 'proj-a', after_seq=0, limit=10)
        self.assertEqual(q1['status'], 'OK')
        self.assertEqual(len(q1['events']), 3)
        self.assertNotIn('\x1b', q1['events'][0]['summary_json'])
        self.assertNotIn('sk-1234567890abcdef', q1['events'][0]['summary_json'])

        # Simulate history retention pruning removing earliest rows -> stale cursor gets RESET_REQUIRED!
        con = connect(self.coord, readonly=False)
        try:
            con.execute('DELETE FROM event_projection WHERE seq <= ?', (q1['events'][1]['seq'],))
        finally:
            con.close()
        q_reset = events_query(self.coord, 'proj-a', after_seq=q1['events'][0]['seq'], limit=10)
        self.assertEqual(q_reset['status'], 'RESET_REQUIRED')
        self.assertTrue(q_reset['reset_required'])

    def test_mc_b03_status_normalization_and_stale_heartbeat_no_takeover(self):
        # Running with fresh heartbeat -> RUNNING
        n_ok = normalize_agent_status(
            'RUNNING', heartbeat_at='2027-01-01T09:00:00Z',
            now_iso='2027-01-01T09:00:30Z', stale_after_seconds=90,
        )
        self.assertEqual(n_ok['display_status'], 'RUNNING')
        self.assertFalse(n_ok['stale'])

        # Running with stale heartbeat (>90s) -> STALE, takeover_allowed=False!
        n_stale = normalize_agent_status(
            'RUNNING', heartbeat_at='2027-01-01T09:00:00Z',
            now_iso='2027-01-01T09:05:00Z', stale_after_seconds=90,
        )
        self.assertEqual(n_stale['display_status'], 'STALE')
        self.assertTrue(n_stale['stale'])
        self.assertFalse(n_stale['takeover_allowed'])

        # IDLE is NOT COMPLETED
        n_idle = normalize_agent_status('IDLE', heartbeat_at='2027-01-01T09:00:00Z', now_iso='2027-01-01T09:05:00Z')
        self.assertEqual(n_idle['display_status'], 'IDLE')
        self.assertNotEqual(n_idle['display_status'], 'COMPLETED')

        # Real DB heartbeat transitions status cleanly
        register_agent(self.coord, 'proj-a', 'chief-hb', 'chief', status='RUNNING')
        hb = agent_heartbeat(self.coord, 'proj-a', 'chief-hb', status='WAITING_USER', now_iso='2027-01-01T09:00:00Z')
        self.assertEqual(hb['status'], 'HEARTBEAT_RECORDED')
        listed = agent_list(self.coord, 'proj-a', now_iso='2027-01-01T09:00:10Z')
        ag = next(a for a in listed['agents'] if a['agent_instance_id'] == 'chief-hb')
        self.assertEqual(ag['display_status'], 'WAITING_USER')
        self.assertEqual(ag['heartbeat_age_seconds'], 10)


if __name__ == '__main__':
    unittest.main()

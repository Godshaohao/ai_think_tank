"""Multi-process offline tests for R2 (P0.2) SQLite read-only projection & stable identity.

Covers COORD-01..05 and MAIL-08..09 using real local SQLite WAL, real Git worktrees,
and 4 independent Python CLI processes. No LLM or OpenCode host required.
"""
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

TOOLS = Path(__file__).resolve().parents[1] / 'tools'
TT = TOOLS / 'tt'


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class TestCoordProjection(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.coord = self.base / 'coord'
        self.env = dict(
            os.environ,
            TT_COORD_HOME=str(self.coord),
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM='1',
        )
        self.repo_a = self.make_repo('repo-a')
        self.repo_b = self.make_repo('repo-b')

    def make_repo(self, name):
        root = self.base / name
        root.mkdir()
        (root / 'README.md').write_text(f'# {name}\n', encoding='utf-8')
        self.git(root, 'init', '-q')
        self.git(root, 'add', '.')
        self.git(root, 'commit', '-qm', 'init')
        return root

    def git(self, cwd, *args):
        return subprocess.check_output(
            ['git', '-c', 'user.name=Test', '-c', 'user.email=test@test', *args],
            cwd=cwd, env=self.env,
        ).decode('utf-8').strip()

    def cli(self, *args, expect_code=0, env=None):
        p = subprocess.run(
            [sys.executable, '-B', str(TT), 'coord', *args],
            cwd=self.base, env=env or self.env, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(p.returncode, expect_code, f'cmd={args}\nstdout={p.stdout}\nstderr={p.stderr}')
        return json.loads(p.stdout)

    def test_identity_worktrees_cross_project_isolation_and_4_process_reads(self):
        # COORD-01 / MAIL-08
        init = self.cli('init')
        self.assertEqual(init['journal_mode'], 'wal')
        self.assertEqual(init['authority'], 'projection_only')

        pa = self.cli('register-project', '--root', str(self.repo_a), '--project-id', 'proj-alpha', '--alias', 'alpha')
        pb = self.cli('register-project', '--root', str(self.repo_b), '--project-id', 'proj-beta', '--alias', 'beta')
        self.assertEqual(pa['project']['project_id'], 'proj-alpha')
        self.assertEqual(pb['project']['project_id'], 'proj-beta')

        # Linked worktree shares project_id with distinct worktree_id
        wt_a2 = self.base / 'repo-a-wt2'
        self.git(self.repo_a, 'worktree', 'add', '-q', '-b', 'feat', str(wt_a2))
        rw = self.cli('register-worktree', '--project', 'proj-alpha', '--root', str(wt_a2))
        self.assertEqual(rw['project_id'], 'proj-alpha')
        self.assertNotEqual(rw['worktree_id'], pa['worktree_id'])

        # Reject registering repo_b worktree under proj-alpha or rebinding proj-alpha to repo_b
        self.cli('register-worktree', '--project', 'proj-alpha', '--root', str(self.repo_b), expect_code=2)
        self.cli('register-project', '--root', str(self.repo_b), '--project-id', 'proj-alpha', expect_code=2)

        # Import same task name 'shared_task' in BOTH projects -> strictly isolated
        tg_a = self.base / 'tg_a.json'
        tg_b = self.base / 'tg_b.json'
        tg_a.write_text(json.dumps({
            'version': 2,
            'tasks': {'shared_task': {'goal_id': 'G_ALPHA', 'owner_role': 'builder',
                                      'owner_session': 's_a', 'delegated_by': 'c_a', 'plan_version': 1}},
            'sessions': {'s_a': {'agent': 'builder', 'task_id': 'shared_task', 'goal_id': 'G_ALPHA'}},
        }))
        tg_b.write_text(json.dumps({
            'version': 2,
            'tasks': {'shared_task': {'goal_id': 'G_BETA', 'owner_role': 'builder',
                                      'owner_session': 's_b', 'delegated_by': 'c_b', 'plan_version': 2}},
            'sessions': {'s_b': {'agent': 'builder', 'task_id': 'shared_task', 'goal_id': 'G_BETA'}},
        }))
        hash_a_before = sha256(tg_a)
        self.cli('import', '--project', 'proj-alpha', '--kind', 'task-guard', '--source', str(tg_a))
        self.cli('import', '--project', 'proj-beta', '--kind', 'task-guard', '--source', str(tg_b))
        # COORD-03: legacy source untouched byte-for-byte
        self.assertEqual(sha256(tg_a), hash_a_before)

        # 4 independent CLI processes query simultaneously
        def query_worker(idx):
            proj = 'proj-alpha' if idx % 2 == 0 else 'proj-beta'
            return self.cli('task', 'show', '--project', proj, '--task', 'shared_task')

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            outs = list(pool.map(query_worker, range(4)))
        self.assertEqual(outs[0]['projections'][0]['goal_id'], 'G_ALPHA')
        self.assertEqual(outs[1]['projections'][0]['goal_id'], 'G_BETA')
        self.assertFalse(outs[0]['claim_enabled'])

        # Backup via SQLite backup API preserves project_id & semantic isolation
        backup_dir = self.base / 'coord-backup'
        backup_dir.mkdir(mode=0o700)
        src_con = sqlite3.connect(str(self.coord / 'coord.sqlite'))
        dst_con = sqlite3.connect(str(backup_dir / 'coord.sqlite'))
        src_con.backup(dst_con)
        src_con.close()
        dst_con.close()
        os.chmod(backup_dir / 'coord.sqlite', 0o600)
        b_env = dict(self.env, TT_COORD_HOME=str(backup_dir))
        b_show = self.cli('task', 'show', '--project', 'proj-alpha', '--task', 'shared_task', env=b_env)
        self.assertEqual(b_show['projections'][0]['goal_id'], 'G_ALPHA')
        self.assertEqual(self.cli('doctor', env=b_env)['integrity_check'], 'ok')

    def test_events_dedup_conflict_partial_tail_rotation_and_bad_utf8(self):
        # COORD-02 / MAIL-09
        self.cli('init')
        self.cli('register-project', '--root', str(self.repo_a), '--project-id', 'proj-ev')
        ev = self.base / 'events.jsonl'
        line1 = json.dumps({'id': 'e1', 'kind': 'dispatch_state', 'task_id': 'T1', 'state': 'RUNNING'}) + '\n'
        partial = '{"id":"e2","kind":"dispatch_state"'
        ev.write_bytes(line1.encode('utf-8') + b'\xff\xfe\n' + b'not-json\n' + partial.encode('utf-8'))

        r1 = self.cli('import', '--project', 'proj-ev', '--kind', 'events', '--source', str(ev))
        self.assertEqual(r1['new_imported'], 1)
        self.assertEqual(r1['new_errors'], 2)
        self.assertGreater(r1['partial_tail_bytes'], 0)
        self.assertEqual(r1['status'], 'PARTIAL_TAIL')

        # Completing the partial line resumes cleanly without duplicating e1
        with ev.open('ab') as f:
            f.write(b',"task_id":"T1","state":"COMPLETED"}\n')
        r2 = self.cli('import', '--project', 'proj-ev', '--kind', 'events', '--source', str(ev))
        self.assertEqual(r2['new_imported'], 1)
        self.assertEqual(r2['partial_tail_bytes'], 0)

        # Idempotent re-import adds 0
        r3 = self.cli('import', '--project', 'proj-ev', '--kind', 'events', '--source', str(ev))
        self.assertEqual(r3['new_imported'], 0)
        self.assertEqual(r3['status'], 'OK')

        # Rotation/truncation with conflicting payload for existing event_id MUST report conflict, never overwrite
        ev.write_text(json.dumps({'id': 'e1', 'kind': 'dispatch_state', 'task_id': 'T1', 'state': 'FAKE_DONE'}) + '\n')
        r4 = self.cli('import', '--project', 'proj-ev', '--kind', 'events', '--source', str(ev), expect_code=2)
        self.assertEqual(r4['status'], 'EVENT_ID_CONFLICT')
        self.assertEqual(len(r4['conflicts']), 1)

        # Verify original e1 payload was NOT overwritten
        q = self.cli('events', 'query', '--project', 'proj-ev', '--task', 'T1')
        e1_rows = [x for x in q['events'] if x['event_id'] == 'e1']
        self.assertEqual(len(e1_rows), 1)
        self.assertIn('RUNNING', e1_rows[0]['summary_json'])
        self.assertNotIn('FAKE_DONE', e1_rows[0]['summary_json'])

    def test_security_symlinks_and_uninitialized_isolation(self):
        # COORD-03 / COORD-04
        # Uninitialized TT_COORD_HOME fails cleanly on coord commands without touching anything
        empty = self.base / 'uninit'
        self.cli('doctor', expect_code=2, env=dict(self.env, TT_COORD_HOME=str(empty)))

        self.cli('init')
        self.cli('register-project', '--root', str(self.repo_a), '--project-id', 'proj-sec')
        # Symlinked source rejected
        real_ev = self.base / 'real.jsonl'
        real_ev.write_text('{}\n')
        sym_ev = self.base / 'sym.jsonl'
        sym_ev.symlink_to(real_ev)
        self.cli('import', '--project', 'proj-sec', '--kind', 'events', '--source', str(sym_ev), expect_code=2)
        # Invalid project ID traversal rejected
        self.cli('project', 'status', '--project', '../escape', expect_code=2)

        # Symlinked DB rejected
        db = self.coord / 'coord.sqlite'
        moved = self.base / 'moved.sqlite'
        db.rename(moved)
        db.symlink_to(moved)
        self.cli('doctor', expect_code=2)

    def test_bounded_pagination_and_index_plan_on_10k_events(self):
        # COORD-05: 10,000 events paginated cleanly using index (not full scan)
        self.cli('init')
        self.cli('register-project', '--root', str(self.repo_a), '--project-id', 'proj-scale')
        ev = self.base / 'scale.jsonl'
        with ev.open('w', encoding='utf-8') as f:
            for i in range(10000):
                f.write(json.dumps({'id': f'e{i}', 'kind': 'heartbeat', 'task_id': f'T{i % 10}'}) + '\n')
        imp = self.cli('import', '--project', 'proj-scale', '--kind', 'events', '--source', str(ev))
        self.assertEqual(imp['new_imported'], 10000)

        p1 = self.cli('events', 'query', '--project', 'proj-scale', '--task', 'T3', '--limit', '10')
        self.assertEqual(len(p1['events']), 10)
        p2 = self.cli('events', 'query', '--project', 'proj-scale', '--task', 'T3',
                      '--after-seq', str(p1['next_cursor']), '--limit', '10')
        self.assertEqual(len(p2['events']), 10)
        self.assertGreater(p2['events'][0]['seq'], p1['events'][-1]['seq'])

        # Over-large limit rejected (bounded query enforcement)
        self.cli('events', 'query', '--project', 'proj-scale', '--limit', '500', expect_code=2)

        # Verify SQLite uses idx_events_proj_task index
        con = sqlite3.connect(str(self.coord / 'coord.sqlite'))
        plan = ' '.join(str(r) for r in con.execute(
            'EXPLAIN QUERY PLAN SELECT * FROM event_projection '
            'WHERE project_id=? AND task_id=? AND seq>? ORDER BY seq LIMIT 10',
            ('proj-scale', 'T3', 0),
        ).fetchall())
        con.close()
        self.assertIn('idx_events_proj_task', plan)


if __name__ == '__main__':
    unittest.main(verbosity=2)

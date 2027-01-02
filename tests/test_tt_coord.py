"""Multi-process offline tests for R2.1 (schema v2) SQLite coordination store & importers.

Covers original COORD-01..05, MAIL-08..09 and v1.3 P0R-02..P0R-10 using real local SQLite WAL,
real Git worktrees, real Node dispatch.mjs producer logs, and independent CLI processes.
No LLM or OpenCode host required.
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
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOLS = REPO_ROOT / 'tools'
TT = TOOLS / 'tt'
DISPATCH_MJS = REPO_ROOT / '.opencode' / 'plugins' / 'thinktank-runtime' / 'dispatch.mjs'

sys.path.insert(0, str(TOOLS))
from tt_coord.migrate import migrate_v1_to_v2  # noqa: E402


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


SCHEMA_V1_DDL = """
PRAGMA foreign_keys = ON;
CREATE TABLE projects (
    project_id TEXT PRIMARY KEY,
    alias TEXT,
    common_dir_key TEXT NOT NULL,
    canonical_root TEXT NOT NULL,
    source_kind TEXT NOT NULL DEFAULT 'operator_registered',
    created_at TEXT NOT NULL
);
CREATE TABLE worktrees (
    project_id TEXT NOT NULL,
    worktree_id TEXT NOT NULL,
    canonical_root TEXT NOT NULL,
    branch TEXT,
    head_commit TEXT,
    git_dir_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    observed_at TEXT NOT NULL,
    PRIMARY KEY (project_id, worktree_id),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);
CREATE TABLE agents (
    project_id TEXT NOT NULL,
    agent_instance_id TEXT NOT NULL,
    alias TEXT,
    role TEXT NOT NULL,
    host_instance_id TEXT,
    status TEXT NOT NULL DEFAULT 'UNKNOWN',
    last_seen TEXT,
    source TEXT NOT NULL DEFAULT 'projection',
    PRIMARY KEY (project_id, agent_instance_id),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);
CREATE TABLE sessions (
    project_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    agent_instance_id TEXT,
    role TEXT,
    parent_session_id TEXT,
    task_id TEXT,
    goal_id TEXT,
    status TEXT NOT NULL DEFAULT 'UNKNOWN',
    observed_at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'legacy_task_guard',
    PRIMARY KEY (project_id, session_id),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);
CREATE TABLE task_projection (
    project_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    goal_id TEXT,
    plan_version INTEGER,
    owner_role TEXT,
    owner_session TEXT,
    delegated_by TEXT,
    state TEXT NOT NULL DEFAULT 'UNKNOWN',
    dispatch_state TEXT,
    rejections INTEGER,
    total_rejections INTEGER,
    source_name TEXT NOT NULL,
    source_version TEXT,
    observed_at TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    PRIMARY KEY (project_id, task_id, source_name),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);
CREATE TABLE event_projection (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    source_name TEXT NOT NULL,
    source_offset INTEGER,
    kind TEXT NOT NULL,
    session_id TEXT,
    task_id TEXT,
    event_at TEXT,
    payload_sha256 TEXT NOT NULL,
    summary_json TEXT NOT NULL,
    imported_at TEXT NOT NULL,
    UNIQUE (project_id, source_name, event_id),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);
CREATE TABLE import_cursors (
    project_id TEXT NOT NULL,
    source_name TEXT NOT NULL,
    source_path TEXT NOT NULL,
    source_inode INTEGER,
    byte_offset INTEGER NOT NULL DEFAULT 0,
    last_sha256 TEXT,
    imported_count INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    partial_tail_bytes INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'OK',
    last_error TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, source_name),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);
CREATE TABLE build_receipt_refs (
    project_id TEXT NOT NULL,
    receipt_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    commit_sha TEXT,
    execution_status TEXT,
    candidate_status TEXT,
    evidence_status TEXT,
    acceptance_eligible INTEGER NOT NULL DEFAULT 0,
    log_sha256 TEXT,
    receipt_sha256 TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    PRIMARY KEY (project_id, receipt_id),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);
PRAGMA user_version = 1;
"""


class TestCoordProjectionV2(unittest.TestCase):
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

    def make_linked_worktree(self, repo, name, branch):
        wt = self.base / name
        self.git(repo, 'worktree', 'add', '-q', '-b', branch, str(wt))
        return wt

    def git(self, cwd, *args):
        return subprocess.check_output(
            ['git', '-c', 'user.name=Test', '-c', 'user.email=test@test', *args],
            cwd=cwd, env=self.env,
        ).decode('utf-8').strip()

    def cli(self, *args, expect_code=0, env=None, timeout=30):
        p = subprocess.run(
            [sys.executable, '-B', str(TT), 'coord', *args],
            cwd=self.base, env=env or self.env, capture_output=True, text=True, timeout=timeout,
        )
        self.assertEqual(p.returncode, expect_code, f'cmd={args}\nstdout={p.stdout}\nstderr={p.stderr}')
        return json.loads(p.stdout)

    def make_runtime_dir(self, wt_root):
        d = wt_root / '.thinktank' / 'runtime-v2'
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        return d

    def reg_src(self, project_id, kind, path, worktree_id=None, alias=None):
        args = ['register-source', '--project', project_id, '--kind', kind, '--path', str(path)]
        if worktree_id:
            args += ['--worktree-id', worktree_id]
        if alias:
            args += ['--alias', alias]
        return self.cli(*args)['source']

    def test_identity_worktrees_cross_project_isolation_and_4_process_reads(self):
        init = self.cli('init')
        self.assertEqual(init['journal_mode'], 'wal')
        self.assertEqual(init['schema_version'], 6)
        self.assertEqual(init['authority'], 'projection_only')

        pa = self.cli('register-project', '--root', str(self.repo_a), '--project-id', 'proj-alpha', '--alias', 'alpha')
        pb = self.cli('register-project', '--root', str(self.repo_b), '--project-id', 'proj-beta', '--alias', 'beta')
        wt_a2 = self.make_linked_worktree(self.repo_a, 'repo-a-wt2', 'feat')
        rw = self.cli('register-worktree', '--project', 'proj-alpha', '--root', str(wt_a2))
        self.assertEqual(rw['project_id'], 'proj-alpha')
        self.assertNotEqual(rw['worktree_id'], pa['worktree_id'])

        # Reject cross-repo worktree or rebinding project_id
        self.cli('register-worktree', '--project', 'proj-alpha', '--root', str(self.repo_b), expect_code=2)
        self.cli('register-project', '--root', str(self.repo_b), '--project-id', 'proj-alpha', expect_code=2)

        tg_a = self.make_runtime_dir(self.repo_a) / 'task-guard.json'
        tg_b = self.make_runtime_dir(self.repo_b) / 'task-guard.json'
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
        self.reg_src('proj-alpha', 'task_guard', tg_a, worktree_id=pa['worktree_id'])
        self.reg_src('proj-beta', 'task_guard', tg_b, worktree_id=pb['worktree_id'])

        hash_a_before = sha256(tg_a)
        self.cli('import', '--project', 'proj-alpha', '--kind', 'task-guard', '--source', str(tg_a))
        self.cli('import', '--project', 'proj-beta', '--kind', 'task-guard', '--source', str(tg_b))
        self.assertEqual(sha256(tg_a), hash_a_before)

        def query_worker(idx):
            proj = 'proj-alpha' if idx % 2 == 0 else 'proj-beta'
            return self.cli('task', 'show', '--project', proj, '--task', 'shared_task')

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            outs = list(pool.map(query_worker, range(4)))
        self.assertEqual(outs[0]['projections'][0]['goal_id'], 'G_ALPHA')
        self.assertEqual(outs[1]['projections'][0]['goal_id'], 'G_BETA')
        self.assertFalse(outs[0]['claim_enabled'])

        # Backup via SQLite backup API preserves project_id, sources & isolation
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

    def test_p0r02_four_process_multi_worktree_same_names_no_overwrite(self):
        self.cli('init')
        pa = self.cli('register-project', '--root', str(self.repo_a), '--project-id', 'proj-mw')
        wt2 = self.make_linked_worktree(self.repo_a, 'repo-a-wt-mw', 'wt-mw')
        rw2 = self.cli('register-worktree', '--project', 'proj-mw', '--root', str(wt2))

        d1 = self.make_runtime_dir(self.repo_a)
        d2 = self.make_runtime_dir(wt2)
        tg1, tg2 = d1 / 'task-guard.json', d2 / 'task-guard.json'
        ev1, ev2 = d1 / 'events.jsonl', d2 / 'events.jsonl'
        tg1.write_text(json.dumps({
            'version': 2,
            'tasks': {'T1': {'goal_id': 'G-WT1', 'owner_role': 'builder', 'owner_session': 's1', 'delegated_by': 'c1'}},
            'sessions': {'s1': {'agent': 'builder', 'task_id': 'T1', 'goal_id': 'G-WT1'}},
        }))
        tg2.write_text(json.dumps({
            'version': 2,
            'tasks': {'T1': {'goal_id': 'G-WT2', 'owner_role': 'builder', 'owner_session': 's1', 'delegated_by': 'c2'}},
            'sessions': {'s1': {'agent': 'builder', 'task_id': 'T1', 'goal_id': 'G-WT2'}},
        }))
        ev1.write_text(json.dumps({'event_id': 'e1', 'kind': 'dispatch_state', 'task_id': 'T1', 'goal_id': 'G-WT1'}) + '\n')
        ev2.write_text(json.dumps({'event_id': 'e1', 'kind': 'dispatch_state', 'task_id': 'T1', 'goal_id': 'G-WT2'}) + '\n')

        s_tg1 = self.reg_src('proj-mw', 'task_guard', tg1, worktree_id=pa['worktree_id'], alias='task_guard')
        s_tg2 = self.reg_src('proj-mw', 'task_guard', tg2, worktree_id=rw2['worktree_id'], alias='task_guard')
        s_ev1 = self.reg_src('proj-mw', 'events', ev1, worktree_id=pa['worktree_id'], alias='runtime_events')
        s_ev2 = self.reg_src('proj-mw', 'events', ev2, worktree_id=rw2['worktree_id'], alias='runtime_events')
        self.assertNotEqual(s_tg1['source_id'], s_tg2['source_id'])
        self.assertNotEqual(s_ev1['source_id'], s_ev2['source_id'])

        # 4 independent processes synchronized behind a barrier file import simultaneously
        go = self.base / 'mw.go'
        jobs = [
            ('task-guard', str(tg1), s_tg1['source_id']),
            ('task-guard', str(tg2), s_tg2['source_id']),
            ('events', str(ev1), s_ev1['source_id']),
            ('events', str(ev2), s_ev2['source_id']),
        ]
        procs = []
        code = (
            "import pathlib, subprocess, sys, time\n"
            "go = pathlib.Path(sys.argv[1])\n"
            "while not go.exists(): time.sleep(0.005)\n"
            "r = subprocess.run([sys.executable, '-B', sys.argv[2], 'coord', *sys.argv[3:]], capture_output=True, text=True)\n"
            "sys.stdout.write(r.stdout); sys.stderr.write(r.stderr); sys.exit(r.returncode)\n"
        )
        for kind, src_path, sid in jobs:
            procs.append(subprocess.Popen(
                [sys.executable, '-B', '-c', code, str(go), str(TT),
                 'import', '--project', 'proj-mw', '--kind', kind, '--source', src_path, '--source-id', sid],
                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            ))
        time.sleep(0.15)
        go.write_text('go\n')
        for p in procs:
            out, err = p.communicate(timeout=20)
            self.assertEqual(p.returncode, 0, f'out={out} err={err}')
            self.assertEqual(json.loads(out)['status'], 'OK')

        # Both T1 projections survive AND ambiguous_sources is True
        shown = self.cli('task', 'show', '--project', 'proj-mw', '--task', 'T1')
        self.assertTrue(shown['ambiguous_sources'])
        goals = sorted(r['goal_id'] for r in shown['projections'])
        self.assertEqual(goals, ['G-WT1', 'G-WT2'])

        # Both e1 events survive with distinct source_ids
        evq = self.cli('events', 'query', '--project', 'proj-mw', '--task', 'T1')
        self.assertEqual(len(evq['events']), 2)
        self.assertEqual(sorted(e['goal_id'] for e in evq['events']), ['G-WT1', 'G-WT2'])

        # Both sessions survive
        ag = self.cli('agent', 'list', '--project', 'proj-mw')
        self.assertEqual(sorted(s['goal_id'] for s in ag['sessions']), ['G-WT1', 'G-WT2'])

    def test_p0r03_cross_project_source_binding_and_symlink_parent_guard(self):
        self.cli('init')
        pa = self.cli('register-project', '--root', str(self.repo_a), '--project-id', 'proj-a')
        pb = self.cli('register-project', '--root', str(self.repo_b), '--project-id', 'proj-b')

        da = self.make_runtime_dir(self.repo_a)
        tg_a = da / 'task-guard.json'
        tg_a.write_text(json.dumps({'version': 2, 'tasks': {'TA': {'goal_id': 'G-A'}}}))
        sa = self.reg_src('proj-a', 'task_guard', tg_a, worktree_id=pa['worktree_id'])

        # Importing A's file into B MUST fail with SOURCE_PROJECT_MISMATCH
        r_cross = self.cli('import', '--project', 'proj-b', '--kind', 'task-guard', '--source', str(tg_a), expect_code=2)
        self.assertIn('SOURCE_PROJECT_MISMATCH', r_cross['error'])
        r_cross_id = self.cli('import', '--project', 'proj-b', '--kind', 'task-guard',
                              '--source-id', sa['source_id'], expect_code=2)
        self.assertIn('SOURCE_PROJECT_MISMATCH', r_cross_id['error'])

        # Unregistered file inside B MUST fail
        db = self.make_runtime_dir(self.repo_b)
        unreg = db / 'task-guard.json'
        unreg.write_text(json.dumps({'version': 2, 'tasks': {}}))
        r_unreg = self.cli('import', '--project', 'proj-b', '--kind', 'task-guard', '--source', str(unreg), expect_code=2)
        self.assertIn('SOURCE_NOT_REGISTERED', r_unreg['error'])

        # Symlinked parent directory inside worktree MUST be refused
        outside = self.base / 'outside-dir'
        outside.mkdir()
        outside_file = outside / 'events.jsonl'
        outside_file.write_text('{}\n')
        sym_parent = self.repo_b / 'sym_dir'
        sym_parent.symlink_to(outside)
        r_sym = self.cli('register-source', '--project', 'proj-b', '--kind', 'events',
                         '--worktree-id', pb['worktree_id'], '--path', str(sym_parent / 'events.jsonl'), expect_code=2)
        self.assertIn('symlink', r_sym['error'].lower())

        # B has zero tasks leaked from A
        self.assertEqual(self.cli('task', 'list', '--project', 'proj-b')['tasks'], [])

        # External build receipt root is allowed when explicitly registered
        rc_root = self.base / 'external-receipts'
        rc_root.mkdir()
        self.reg_src('proj-b', 'build_receipt_root', rc_root)
        rc = rc_root / 'run-1.json'
        rc.write_text(json.dumps({
            'schema_version': 2, 'run_id': 'run-1', 'task': 'TB',
            'execution_status': 'QUEUED', 'candidate_status': 'UNKNOWN',
            'evidence_status': 'UNKNOWN', 'acceptance_eligible': False,
        }))
        self.assertEqual(self.cli('import', '--project', 'proj-b', '--kind', 'build-receipt', '--source', str(rc))['status'], 'OK')

    def test_p0r04_real_runtime_dispatch_producer_and_alias_conflicts(self):
        self.cli('init')
        pa = self.cli('register-project', '--root', str(self.repo_a), '--project-id', 'proj-real')
        rt_dir = self.make_runtime_dir(self.repo_a)
        # Generate REAL events.jsonl & dispatch-state.json using dispatch.mjs
        script = (
            f"import {{dispatchLedger}} from {json.dumps(str(DISPATCH_MJS))};\n"
            f"const dl = dispatchLedger({json.dumps(str(rt_dir))});\n"
            "dl.plan({dispatchId: 'D_REAL', goalId: 'G_REAL', taskId: 'T1', parentSessionId: 'chief_1', agent: 'builder'});\n"
            "dl.transition('D_REAL', 'DISPATCHING');\n"
            "dl.transition('D_REAL', 'DISPATCHED', {childSessionId: 'builder_1'});\n"
        )
        subprocess.run(['node', '--input-type=module', '-e', script], check=True)
        ev_file = rt_dir / 'events.jsonl'
        dl_file = rt_dir / 'dispatch-state.json'
        # Append one event with conflicting task_id/taskId aliases
        with ev_file.open('a', encoding='utf-8') as f:
            f.write(json.dumps({'kind': 'dispatch_state', 'task_id': 'T_ONE', 'taskId': 'T_TWO', 'id': 'raw-id'}) + '\n')

        self.reg_src('proj-real', 'events', ev_file, worktree_id=pa['worktree_id'])
        self.reg_src('proj-real', 'dispatch_state', dl_file, worktree_id=pa['worktree_id'])

        r_ev = self.cli('import', '--project', 'proj-real', '--kind', 'events', '--source', str(ev_file))
        self.assertEqual(r_ev['new_imported'], 4)
        self.assertEqual(r_ev['alias_conflicts'], 1)

        q_t1 = self.cli('events', 'query', '--project', 'proj-real', '--task', 'T1')
        self.assertEqual(len(q_t1['events']), 3)
        self.assertTrue(all(e['event_id_origin'] == 'derived' for e in q_t1['events']))
        self.assertTrue(all(e['goal_id'] == 'G_REAL' for e in q_t1['events']))
        self.assertTrue(all(e['dispatch_id'] == 'D_REAL' for e in q_t1['events']))
        self.assertTrue(all(e['parent_session_id'] == 'chief_1' for e in q_t1['events']))

        q_disp = self.cli('events', 'query', '--project', 'proj-real', '--dispatch', 'D_REAL')
        self.assertEqual(len(q_disp['events']), 3)

        # Dispatch ledger records attempts history
        r_dl = self.cli('import', '--project', 'proj-real', '--kind', 'dispatch', '--source', str(dl_file))
        self.assertEqual(r_dl['attempts_recorded'], 1)
        shown = self.cli('task', 'show', '--project', 'proj-real', '--task', 'T1')
        self.assertEqual(len(shown['dispatch_attempts']), 1)
        self.assertEqual(shown['dispatch_attempts'][0]['child_session_id'], 'builder_1')

    def test_p0r05_build_receipt_progression_rollback_conflict_and_v2_bool(self):
        self.cli('init')
        self.cli('register-project', '--root', str(self.repo_a), '--project-id', 'proj-rc')
        rc_root = self.base / 'rc-runs'
        rc_root.mkdir()
        self.reg_src('proj-rc', 'build_receipt_root', rc_root)
        rc = rc_root / 'run-p0r05.json'

        def write_rc(**fields):
            rc.write_text(json.dumps(fields), encoding='utf-8')

        # QUEUED -> RUNNING -> PASS
        write_rc(schema_version=2, run_id='run-p0r05', task='T1', commit='c1',
                 execution_status='QUEUED', candidate_status='UNKNOWN', evidence_status='UNKNOWN',
                 acceptance_eligible=False)
        self.assertEqual(self.cli('import', '--project', 'proj-rc', '--kind', 'build-receipt', '--source', str(rc))['status'], 'OK')

        write_rc(schema_version=2, run_id='run-p0r05', task='T1', commit='c1',
                 execution_status='RUNNING', candidate_status='UNKNOWN', evidence_status='UNKNOWN',
                 acceptance_eligible=False)
        r_run = self.cli('import', '--project', 'proj-rc', '--kind', 'build-receipt', '--source', str(rc))
        self.assertEqual(r_run['status'], 'UPDATED')
        self.assertEqual(r_run['revision'], 2)

        write_rc(schema_version=2, run_id='run-p0r05', task='T1', commit='c1',
                 execution_status='PASS', candidate_status='MATCH', evidence_status='VERIFIED',
                 acceptance_eligible=True, log_sha256='abc')
        r_pass = self.cli('import', '--project', 'proj-rc', '--kind', 'build-receipt', '--source', str(rc))
        self.assertEqual(r_pass['status'], 'UPDATED')
        self.assertTrue(r_pass['acceptance_eligible'])

        obs1 = self.cli('task', 'show', '--project', 'proj-rc', '--task', 'T1')['build_receipts'][0]['observed_at']
        # Identical re-import is UNCHANGED and does not mutate observed_at
        r_idem = self.cli('import', '--project', 'proj-rc', '--kind', 'build-receipt', '--source', str(rc))
        self.assertEqual(r_idem['status'], 'UNCHANGED')
        obs2 = self.cli('task', 'show', '--project', 'proj-rc', '--task', 'T1')['build_receipts'][0]['observed_at']
        self.assertEqual(obs1, obs2)

        # Late RUNNING snapshot MUST be ignored (no rollback)
        write_rc(schema_version=2, run_id='run-p0r05', task='T1', commit='c1',
                 execution_status='RUNNING', candidate_status='UNKNOWN', evidence_status='UNKNOWN',
                 acceptance_eligible=False)
        r_stale = self.cli('import', '--project', 'proj-rc', '--kind', 'build-receipt', '--source', str(rc))
        self.assertEqual(r_stale['status'], 'STALE_RECEIPT_IGNORED')
        self.assertEqual(self.cli('task', 'show', '--project', 'proj-rc', '--task', 'T1')['build_receipts'][0]['execution_status'], 'PASS')

        # Terminal same run_id with different content -> RECEIPT_CONFLICT, original PASS preserved
        write_rc(schema_version=2, run_id='run-p0r05', task='T1', commit='c1',
                 execution_status='FAIL', candidate_status='MATCH', evidence_status='VERIFIED',
                 acceptance_eligible=False, log_sha256='def')
        r_conf = self.cli('import', '--project', 'proj-rc', '--kind', 'build-receipt', '--source', str(rc), expect_code=2)
        self.assertEqual(r_conf['status'], 'RECEIPT_CONFLICT')
        row = self.cli('task', 'show', '--project', 'proj-rc', '--task', 'T1')['build_receipts'][0]
        self.assertEqual(row['execution_status'], 'PASS')
        self.assertEqual(row['conflict_status'], 'CONTENT_CONFLICT')

        # Non-boolean acceptance_eligible rejected; forged true without VERIFIED rejected
        bad1 = rc_root / 'bad1.json'
        bad1.write_text(json.dumps({
            'schema_version': 2, 'run_id': 'bad1', 'task': 'T1',
            'execution_status': 'PASS', 'candidate_status': 'MATCH', 'evidence_status': 'VERIFIED',
            'acceptance_eligible': 'true',
        }))
        self.cli('import', '--project', 'proj-rc', '--kind', 'build-receipt', '--source', str(bad1), expect_code=2)

        bad2 = rc_root / 'bad2.json'
        bad2.write_text(json.dumps({
            'schema_version': 2, 'run_id': 'bad2', 'task': 'T1',
            'execution_status': 'PASS', 'candidate_status': 'STALE', 'evidence_status': 'VERIFIED',
            'acceptance_eligible': True,
        }))
        self.cli('import', '--project', 'proj-rc', '--kind', 'build-receipt', '--source', str(bad2), expect_code=2)

        # v1 receipt is NEVER acceptance_eligible
        v1 = rc_root / 'v1.json'
        v1.write_text(json.dumps({'run_id': 'v1', 'task': 'T1', 'status': 'PASS', 'acceptance_eligible': True}))
        r_v1 = self.cli('import', '--project', 'proj-rc', '--kind', 'build-receipt', '--source', str(v1))
        self.assertFalse(r_v1['acceptance_eligible'])

    def test_p0r06_project_dedup_and_worktree_anti_rebind(self):
        self.cli('init')
        p1 = self.cli('register-project', '--root', str(self.repo_a))
        p2 = self.cli('register-project', '--root', str(self.repo_a))
        self.assertEqual(p1['project']['project_id'], p2['project']['project_id'])
        self.assertEqual(p2['status'], 'ALREADY_REGISTERED')

        # Refusing duplicate explicit project_id for same repo
        self.cli('register-project', '--root', str(self.repo_a), '--project-id', 'dup-proj', expect_code=2)

        # Refusing explicit worktree_id rebind to a different linked worktree
        wt2 = self.make_linked_worktree(self.repo_a, 'repo-a-wt-rebind', 'rebind')
        self.cli('register-worktree', '--project', p1['project']['project_id'], '--root', str(wt2),
                 '--worktree-id', p1['worktree_id'], expect_code=2)

    def test_p0r07_snapshot_generation_not_observed_and_corrupt_preserves_prior(self):
        self.cli('init')
        pa = self.cli('register-project', '--root', str(self.repo_a), '--project-id', 'proj-snap')
        tg = self.make_runtime_dir(self.repo_a) / 'task-guard.json'
        tg.write_text(json.dumps({
            'version': 2,
            'tasks': {'T1': {'goal_id': 'G1', 'owner_role': 'builder', 'owner_session': 's1', 'delegated_by': 'c1'}},
        }))
        self.reg_src('proj-snap', 'task_guard', tg, worktree_id=pa['worktree_id'])
        self.cli('import', '--project', 'proj-snap', '--kind', 'task-guard', '--source', str(tg))

        # Corrupt snapshot preserves prior ACTIVE row and marks cursor DEGRADED
        tg.write_text('{corrupt-json')
        r_bad = self.cli('import', '--project', 'proj-snap', '--kind', 'task-guard', '--source', str(tg))
        self.assertEqual(r_bad['status'], 'DEGRADED')
        self.assertTrue(r_bad['prior_generation_preserved'])
        self.assertEqual(self.cli('task', 'show', '--project', 'proj-snap', '--task', 'T1')['projections'][0]['row_state'], 'ACTIVE')

        # Valid empty snapshot marks T1 NOT_OBSERVED (never DONE/FAILED)
        tg.write_text(json.dumps({'version': 2, 'tasks': {}}))
        r_empty = self.cli('import', '--project', 'proj-snap', '--kind', 'task-guard', '--source', str(tg))
        self.assertEqual(r_empty['tasks_marked_not_observed'], 1)
        row = self.cli('task', 'show', '--project', 'proj-snap', '--task', 'T1')['projections'][0]
        self.assertEqual(row['row_state'], 'NOT_OBSERVED')
        self.assertEqual(row['state'], 'DELEGATED')

    def test_p0r08_events_partial_tail_rotation_same_inode_rewrite_and_bad_utf8(self):
        self.cli('init')
        pa = self.cli('register-project', '--root', str(self.repo_a), '--project-id', 'proj-ev')
        ev = self.make_runtime_dir(self.repo_a) / 'events.jsonl'
        line1 = json.dumps({'event_id': 'e1', 'kind': 'dispatch_state', 'task_id': 'T1', 'state': 'RUNNING'}) + '\n'
        partial = '{"event_id":"e2","kind":"dispatch_state"'
        ev.write_bytes(line1.encode('utf-8') + b'\xff\xfe\n' + b'not-json\n' + partial.encode('utf-8'))
        self.reg_src('proj-ev', 'events', ev, worktree_id=pa['worktree_id'])

        r1 = self.cli('import', '--project', 'proj-ev', '--kind', 'events', '--source', str(ev))
        self.assertEqual(r1['new_imported'], 1)
        self.assertEqual(r1['new_errors'], 2)
        self.assertGreater(r1['partial_tail_bytes'], 0)
        self.assertEqual(r1['status'], 'PARTIAL_TAIL')

        with ev.open('ab') as f:
            f.write(b',"task_id":"T1","state":"COMPLETED"}\n')
        r2 = self.cli('import', '--project', 'proj-ev', '--kind', 'events', '--source', str(ev))
        self.assertEqual(r2['new_imported'], 1)
        self.assertEqual(r2['partial_tail_bytes'], 0)

        r3 = self.cli('import', '--project', 'proj-ev', '--kind', 'events', '--source', str(ev))
        self.assertEqual(r3['new_imported'], 0)
        self.assertEqual(r3['status'], 'OK')

        # P0R-08: Same-inode, same-length inplace rewrite (RUNNING -> CHANGED) MUST be detected!
        raw_before = ev.read_bytes()
        assert len(b'RUNNING') == len(b'CHANGED')
        with ev.open('r+b') as f:
            f.write(raw_before.replace(b'RUNNING', b'CHANGED', 1))
        r_rw = self.cli('import', '--project', 'proj-ev', '--kind', 'events', '--source', str(ev), expect_code=2)
        self.assertEqual(r_rw['status'], 'CONFLICT_REWRITE')
        self.assertEqual(r_rw['conflict_flag'], 1)

        # Doctor stays DEGRADED with sticky conflict_flag
        self.assertEqual(self.cli('doctor')['source_health'], 'DEGRADED')

        # Separate source for rotation (new inode) with event_id conflict check
        ev_rot = self.make_runtime_dir(self.repo_a) / 'events_rot.jsonl'
        ev_rot.write_text(json.dumps({'event_id': 'e1', 'kind': 'dispatch_state', 'task_id': 'T1', 'state': 'RUNNING'}) + '\n')
        self.reg_src('proj-ev', 'events', ev_rot, worktree_id=pa['worktree_id'], alias='rot_ev')
        self.cli('import', '--project', 'proj-ev', '--kind', 'events', '--source', str(ev_rot))
        tmp_rot = ev_rot.with_suffix('.tmp')
        tmp_rot.write_text(json.dumps({'event_id': 'e1', 'kind': 'dispatch_state', 'task_id': 'T1', 'state': 'FAKE_DONE'}) + '\n')
        os.replace(tmp_rot, ev_rot)
        r4 = self.cli('import', '--project', 'proj-ev', '--kind', 'events', '--source', str(ev_rot), expect_code=2)
        self.assertEqual(r4['status'], 'EVENT_ID_CONFLICT')
        self.assertEqual(len(r4['conflicts']), 1)

    def test_security_symlinks_and_uninitialized_isolation(self):
        empty = self.base / 'uninit'
        self.cli('doctor', expect_code=2, env=dict(self.env, TT_COORD_HOME=str(empty)))
        self.cli('init')
        pa = self.cli('register-project', '--root', str(self.repo_a), '--project-id', 'proj-sec')
        real_ev = self.make_runtime_dir(self.repo_a) / 'real.jsonl'
        real_ev.write_text('{}\n')
        sym_ev = self.make_runtime_dir(self.repo_a) / 'sym.jsonl'
        sym_ev.symlink_to(real_ev)
        self.cli('register-source', '--project', 'proj-sec', '--kind', 'events',
                 '--worktree-id', pa['worktree_id'], '--path', str(sym_ev), expect_code=2)
        self.cli('project', 'status', '--project', '../escape', expect_code=2)

        db = self.coord / 'coord.sqlite'
        moved = self.base / 'moved.sqlite'
        db.rename(moved)
        db.symlink_to(moved)
        self.cli('doctor', expect_code=2)

    def test_p0r09_30010_events_concurrent_import_and_index_plan(self):
        self.cli('init')
        pa = self.cli('register-project', '--root', str(self.repo_a), '--project-id', 'proj-scale')
        ev = self.make_runtime_dir(self.repo_a) / 'scale.jsonl'
        total = 30010
        with ev.open('w', encoding='utf-8') as f:
            for i in range(total):
                f.write(json.dumps({'event_id': f'e{i}', 'kind': 'heartbeat', 'task_id': f'T{i % 10}'}) + '\n')
        src = self.reg_src('proj-scale', 'events', ev, worktree_id=pa['worktree_id'])

        # 2 concurrent processes importing the exact same 30,010-event file MUST converge cleanly
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(self.cli, 'import', '--project', 'proj-scale', '--kind', 'events',
                             '--source-id', src['source_id'], timeout=60)
            f2 = pool.submit(self.cli, 'import', '--project', 'proj-scale', '--kind', 'events',
                             '--source-id', src['source_id'], timeout=60)
            r1, r2 = f1.result(), f2.result()
        self.assertEqual(r1['status'], 'OK')
        self.assertEqual(r2['status'], 'OK')
        self.assertEqual(r1['new_imported'] + r2['new_imported'], total)

        con = sqlite3.connect(str(self.coord / 'coord.sqlite'))
        cnt = con.execute('SELECT COUNT(*) FROM event_projection WHERE project_id=?', ('proj-scale',)).fetchone()[0]
        plan = ' '.join(str(r) for r in con.execute(
            'EXPLAIN QUERY PLAN SELECT * FROM event_projection '
            'WHERE project_id=? AND task_id=? AND seq>? ORDER BY seq LIMIT 10',
            ('proj-scale', 'T3', 0),
        ).fetchall())
        con.close()
        self.assertEqual(cnt, total)
        self.assertIn('idx_events_proj_task', plan)

        p1 = self.cli('events', 'query', '--project', 'proj-scale', '--task', 'T3', '--limit', '10')
        p2 = self.cli('events', 'query', '--project', 'proj-scale', '--task', 'T3',
                      '--after-seq', str(p1['next_cursor']), '--limit', '10')
        self.assertGreater(p2['events'][0]['seq'], p1['events'][-1]['seq'])
        self.cli('events', 'query', '--project', 'proj-scale', '--limit', '500', expect_code=2)

    def test_p0r10_v1_to_v2_migration_ambiguity_crash_rollback_and_idempotency(self):
        self.coord.mkdir(parents=True, exist_ok=True, mode=0o700)
        db = self.coord / 'coord.sqlite'
        con = sqlite3.connect(str(db))
        con.execute('PRAGMA journal_mode=WAL')
        con.executescript(SCHEMA_V1_DDL)
        now = '2026-12-28T00:00:00+00:00'
        con.execute("INSERT INTO projects VALUES ('proj-leg', 'legacy', 'cdk1', ?, 'operator_registered', ?)",
                    (str(self.repo_a), now))
        con.execute("INSERT INTO worktrees VALUES ('proj-leg', 'wt1', ?, 'main', 'abc', 'gdk1', 'ACTIVE', ?)",
                    (str(self.repo_a), now))
        con.execute("INSERT INTO worktrees VALUES ('proj-leg', 'wt2', ?, 'feat', 'def', 'gdk2', 'ACTIVE', ?)",
                    (str(self.base / 'wt2-fake'), now))
        con.execute("INSERT INTO task_projection VALUES ('proj-leg', 'T1', 'G1', 1, 'builder', 's1', 'c1', 'DELEGATED', NULL, 0, 0, 'task_guard', '2', ?, 'sha1')",
                    (now,))
        con.execute("INSERT INTO import_cursors VALUES ('proj-leg', 'task_guard', '/old/task-guard.json', 123, 10, 'h1', 1, 0, 0, 'OK', NULL, ?)",
                    (now,))
        con.execute("INSERT INTO event_projection VALUES (1, 'proj-leg', 'e1', 'runtime_events', 0, 'dispatch_state', 's1', 'T1', ?, 'sha2', '{}', ?)",
                    (now, now))
        con.execute("INSERT INTO build_receipt_refs VALUES ('proj-leg', 'r1', 'T1', 'abc', 'PASS', 'MATCH', 'VERIFIED', 1, 'l1', 'rs1', ?)",
                    (now,))
        con.commit()
        con.close()

        # init refuses silent migration
        r_init = self.cli('init', expect_code=2)
        self.assertEqual(r_init['status'], 'MIGRATION_REQUIRED')

        # Interrupted migration rolls back cleanly leaving v1 intact
        with self.assertRaisesRegex(RuntimeError, 'INJECTED_MIGRATION_CRASH'):
            migrate_v1_to_v2(self.coord, _fault_after_copy=True)
        chk = sqlite3.connect(str(db))
        self.assertEqual(chk.execute('PRAGMA user_version').fetchone()[0], 1)
        self.assertEqual(chk.execute('SELECT COUNT(*) FROM task_projection').fetchone()[0], 1)
        chk.close()

        # Real migration succeeds, backs up v1, flags ambiguous multi-worktree default source_names (task_guard + runtime_events)
        r_mig = self.cli('migrate')
        self.assertEqual(r_mig['status'], 'MIGRATED_WITH_AMBIGUITY')
        self.assertTrue(Path(r_mig['backup_path']).is_file())
        self.assertEqual(len(r_mig['ambiguous_sources']), 2)
        self.assertEqual(sorted(s['source_name'] for s in r_mig['ambiguous_sources']), ['runtime_events', 'task_guard'])

        # Re-running migrate is idempotent
        r_again = self.cli('migrate')
        self.assertEqual(r_again['status'], 'ALREADY_MIGRATED')

        # Unknown user_version rejected
        bad_dir = self.base / 'coord-badver'
        bad_dir.mkdir(mode=0o700)
        bcon = sqlite3.connect(str(bad_dir / 'coord.sqlite'))
        bcon.execute('PRAGMA user_version = 99')
        bcon.close()
        self.cli('migrate', expect_code=2, env=dict(self.env, TT_COORD_HOME=str(bad_dir)))

        # Events & build receipts preserved across migration
        self.assertEqual(len(self.cli('events', 'query', '--project', 'proj-leg')['events']), 1)
        self.assertEqual(len(self.cli('task', 'show', '--project', 'proj-leg', '--task', 'T1')['build_receipts']), 1)
        self.assertEqual(self.cli('doctor')['db_health'], 'OK')


if __name__ == '__main__':
    unittest.main(verbosity=2)

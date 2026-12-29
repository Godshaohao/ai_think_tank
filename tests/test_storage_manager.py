"""Offline acceptance tests for P1 (STORE-01..STORE-06): local state, migration, segment archive, quota, backup/restore."""
import gzip
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOLS = REPO_ROOT / 'tools'
TT = TOOLS / 'tt'
RUNTIME_MJS = REPO_ROOT / '.opencode' / 'plugins' / 'thinktank-runtime' / 'runtime.mjs'


class TestStorageManagerP1(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.coord = self.base / 'coord'
        self.archive = self.base / 'archive'
        self.backups = self.base / 'backups'
        self.env = dict(
            os.environ,
            TT_COORD_HOME=str(self.coord),
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM='1',
        )
        self.repo = self.base / 'repo'
        self.repo.mkdir()
        (self.repo / 'README.md').write_text('# repo\n', encoding='utf-8')
        subprocess.check_output(['git', '-c', 'user.name=T', '-c', 'user.email=t@t', 'init', '-q'], cwd=self.repo, env=self.env)
        subprocess.check_output(['git', '-c', 'user.name=T', '-c', 'user.email=t@t', 'add', '.'], cwd=self.repo, env=self.env)
        subprocess.check_output(['git', '-c', 'user.name=T', '-c', 'user.email=t@t', 'commit', '-qm', 'init'], cwd=self.repo, env=self.env)
        self.coord_cli('init')
        self.reg = self.coord_cli('register-project', '--root', str(self.repo), '--project-id', 'proj-s')

    def coord_cli(self, *args, expect_code=0):
        p = subprocess.run([sys.executable, '-B', str(TT), 'coord', *args],
                           cwd=self.base, env=self.env, capture_output=True, text=True, timeout=20)
        self.assertEqual(p.returncode, expect_code, p.stdout + p.stderr)
        return json.loads(p.stdout)

    def stor_cli(self, *args, expect_code=0):
        p = subprocess.run([sys.executable, '-B', str(TT), 'storage', *args],
                           cwd=self.base, env=self.env, capture_output=True, text=True, timeout=20)
        self.assertEqual(p.returncode, expect_code, p.stdout + p.stderr)
        return json.loads(p.stdout)

    def test_store02_runtime_resolve_local_state_home(self):
        state_home = self.base / 'local-state'
        state_home.mkdir(mode=0o700)
        script = (
            f"import {{resolveRuntimeStatePath}} from {json.dumps(str(RUNTIME_MJS))};\n"
            f"const p = resolveRuntimeStatePath({json.dumps(str(self.repo))}, "
            f"{{stateHome: {json.dumps(str(state_home))}, projectId: 'proj-s', worktreeId: 'wt-1'}});\n"
            "console.log(p);\n"
        )
        out = subprocess.check_output(['node', '--input-type=module', '-e', script], text=True).strip()
        self.assertTrue(out.startswith(str(state_home)))
        self.assertTrue(out.endswith('/projects/proj-s/worktrees/wt-1'))
        self.assertTrue(Path(out).is_dir())

    def test_store03_runtime_ledger_migration_blocks_active_lock_and_verifies_hashes(self):
        old_rt = self.repo / '.thinktank' / 'runtime-v2'
        old_rt.mkdir(parents=True, mode=0o700)
        (old_rt / 'task-guard.json').write_text('{"version":2,"tasks":{}}\n', encoding='utf-8')
        lock_dir = old_rt / 'task-guard.lock'
        lock_dir.mkdir(mode=0o700)
        new_rt = self.base / 'migrated-rt'

        # Active writer lock MUST block migration!
        blk = self.stor_cli('migrate-runtime', '--old-dir', str(old_rt), '--new-dir', str(new_rt), '--apply', expect_code=2)
        self.assertEqual(blk['status'], 'BLOCKED_ACTIVE_WRITER_LOCK')
        self.assertFalse(new_rt.exists())

        # Remove lock -> dry-run writes nothing, apply copies + verifies SHA-256 + writes manifest
        lock_dir.rmdir()
        dry = self.stor_cli('migrate-runtime', '--old-dir', str(old_rt), '--new-dir', str(new_rt), '--plan')
        self.assertEqual(dry['status'], 'DRY_RUN')
        self.assertFalse(new_rt.exists())

        mig = self.stor_cli('migrate-runtime', '--old-dir', str(old_rt), '--new-dir', str(new_rt), '--apply')
        self.assertEqual(mig['status'], 'MIGRATED')
        self.assertTrue((new_rt / 'migration-manifest.json').is_file())
        self.assertEqual((new_rt / 'task-guard.json').read_bytes(), (old_rt / 'task-guard.json').read_bytes())

    def test_store04_segment_archive_requires_confirmed_import_and_preserves_events(self):
        rt = self.repo / '.thinktank' / 'runtime-v2'
        rt.mkdir(parents=True, mode=0o700)
        ev = rt / 'events.jsonl'
        payload = '\n'.join(json.dumps({'event_id': f'e{i}', 'kind': 'heartbeat', 'task_id': 'T1'}) for i in range(5)) + '\n'
        ev.write_text(payload, encoding='utf-8')
        orig_sha = hashlib.sha256(payload.encode('utf-8')).hexdigest()

        src = self.coord_cli('register-source', '--project', 'proj-s', '--kind', 'events',
                             '--worktree-id', self.reg['worktree_id'], '--path', str(ev))['source']

        # Archiving BEFORE import MUST fail!
        self.stor_cli('archive', '--project', 'proj-s', '--source-id', src['source_id'],
                      '--archive-root', str(self.archive), '--apply', expect_code=2)

        # Import, then dry-run archive writes nothing, then apply seals + compresses + verifies!
        self.coord_cli('import', '--project', 'proj-s', '--kind', 'events', '--source-id', src['source_id'])
        dry = self.stor_cli('archive', '--project', 'proj-s', '--source-id', src['source_id'],
                            '--archive-root', str(self.archive), '--dry-run')
        self.assertEqual(dry['status'], 'DRY_RUN')
        self.assertFalse(self.archive.exists())

        ar = self.stor_cli('archive', '--project', 'proj-s', '--source-id', src['source_id'],
                           '--archive-root', str(self.archive), '--apply')
        self.assertEqual(ar['status'], 'ARCHIVED')
        # Decompressed archive matches original bytes 100%
        with gzip.open(ar['archive_path'], 'rb') as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), orig_sha)
        # Fresh active events.jsonl exists and new append imports cleanly with ZERO duplicate events!
        self.assertEqual(ev.stat().st_size, 0)
        ev.write_text(json.dumps({'event_id': 'e5', 'kind': 'heartbeat', 'task_id': 'T1'}) + '\n', encoding='utf-8')
        imp2 = self.coord_cli('import', '--project', 'proj-s', '--kind', 'events', '--source-id', src['source_id'])
        self.assertEqual(imp2['new_imported'], 1)
        q = self.coord_cli('events', 'query', '--project', 'proj-s', '--task', 'T1')
        self.assertEqual(len(q['events']), 6)

    def test_store05_store06_quota_pressure_compact_backup_and_restore(self):
        # Seed hot state that MUST be reported as protected
        self.coord_cli('objection', 'raise', '--project', 'proj-s', '--objection-id', 'o-hot',
                       '--role', 'challenger', '--session', 'c1', '--severity', 'BLOCKING',
                       '--claim', 'Must survive GC', '--evidence-ref', 'ev:1', '--minimal-check', 'chk')
        st = self.stor_cli('status', '--project', 'proj-s', '--budget-mib', '1')
        self.assertEqual(st['hot_state_protected']['open_objections'], 1)
        self.assertIn(st['status'], ('OK', 'WARN', 'SOFT_LIMIT', 'CRITICAL'))

        # Compact plan + apply
        cp_plan = self.stor_cli('compact', '--plan')
        self.assertEqual(cp_plan['status'], 'DRY_RUN')
        cp_app = self.stor_cli('compact', '--apply')
        self.assertEqual(cp_app['status'], 'COMPACTED')

        # Backup + verify + restore to NEW dir (refuses overwriting live dir)
        bk = self.stor_cli('backup', '--backup-root', str(self.backups), '--apply')
        self.assertEqual(bk['status'], 'BACKED_UP')
        self.assertEqual(bk['counts']['objections'], 1)

        vf = self.stor_cli('verify', '--backup-file', bk['backup_path'])
        self.assertEqual(vf['status'], 'VERIFIED')

        # Refusing live overwrite
        self.stor_cli('restore', '--backup-file', bk['backup_path'], '--target-dir', str(self.coord),
                      '--apply', expect_code=2)

        # Restore into brand-new directory succeeds & preserves objection
        rest_dir = self.base / 'restored-coord'
        rs = self.stor_cli('restore', '--backup-file', bk['backup_path'], '--target-dir', str(rest_dir), '--apply')
        self.assertEqual(rs['status'], 'RESTORED')
        p = subprocess.run([sys.executable, '-B', str(TT), 'coord', 'review', 'issues', '--project', 'proj-s', '--open'],
                           env=dict(self.env, TT_COORD_HOME=str(rest_dir)), capture_output=True, text=True, check=True)
        self.assertEqual(len(json.loads(p.stdout)['objections']), 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)

"""Local process and Git tests. The instrumented child is NOT Rust/Cargo."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

TOOLS = Path(__file__).resolve().parents[1] / 'tools'
sys.path.insert(0, str(TOOLS))
from tt_build.runner import diagnose

CHILD = r'''#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
if sys.argv[1] == '-Vv':
    print(Path(sys.argv[0]).name, Path(__file__).with_name("version").read_text())
    print("host: x86_64-unknown-linux-gnu")
    sys.exit()
root = Path.cwd()
target = Path(os.environ['CARGO_TARGET_DIR'])
build = Path(os.environ['CARGO_BUILD_BUILD_DIR'])
if sys.argv[1] == 'metadata':
    if (root/'locked').exists():
        print("the lock file Cargo.lock needs to be updated", file=sys.stderr)
        sys.exit(101)
    print(json.dumps(dict(workspace_root=str(root), target_directory=str(target),
                          build_directory='/outside' if (root/'bad').exists() else str(build))))
    sys.exit()
assert '--locked' in sys.argv and '--offline' in sys.argv
assert os.environ['RUST_TEST_THREADS'] == '1'
assert os.environ['CARGO_NET_OFFLINE'] == 'true' and 'SECRET_TOKEN' not in os.environ
assert build != target and os.environ['TMPDIR'] == str(target.parent / 'tmp')
f = target / 'result'
start = time.time_ns()
print(json.dumps(dict(reason='compiler-artifact', fresh=f.exists())))
print("test diagnostic", flush=True)
print("Authorization: Bearer canary-key", flush=True)
time.sleep(float((root/'delay').read_text()))
f.write_text((root/'value').read_text())
(build/'interval').write_text(str(start)+' '+str(time.time_ns()))
if (root/'fail').exists():
    print("Blocking waiting for file lock on package cache")
    sys.exit(19)
'''


class Manager(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = base = Path(temp.name).resolve()
        self.root = base / 'project'
        self.root.mkdir()
        self.home = base / 'state'
        self.env = dict(os.environ, TT_BUILD_HOME=str(self.home), SECRET_TOKEN='hidden',
                        PATH=str(base) + ':' + os.environ['PATH'], GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_CONFIG_NOSYSTEM='1', CARGO_HOME=str(base / 'cargo-home'))
        for name in ('cargo', 'rustc'):
            (base / name).write_text(CHILD)
            (base / name).chmod(0o700)
        (base / 'version').write_text('1.0')
        for name in ('Cargo.lock', 'Cargo.toml', 'value', 'delay'):
            (self.root / name).write_text('.15' if name == 'delay' else 'original')
        self.git('init', '-q')
        self.git('add', '.')
        self.git('commit', '-qm', 'fixture')
        self.cpu = min(4, len(os.sched_getaffinity(0)))
        self.call('init', '--cpu', str(self.cpu), '--reserve', '0', '--disk-mib', '1')
        self.register('a')
        self.args = ['--', 'cargo', 'test', '-p', 'parser', '--locked']

    def git(self, *args):
        return subprocess.check_output(['git', '-c', 'user.name=Test', '-c', 'user.email=test@test',
                                        *args], cwd=self.root, env=self.env).decode().strip()

    def register(self, task, root=None, options=(), code=0):
        return self.call('register', '--project', 'demo', '--task', task, '--root',
                         str(root or self.root), *options, code=code)

    def spawn(self, *args):
        return subprocess.Popen([sys.executable, '-B', str(TOOLS / 'tt'), 'build', *args],
                                cwd=self.base, env=self.env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)

    def finish(self, proc, code=0):
        out, err = proc.communicate(timeout=12)
        self.assertEqual(proc.returncode, code, (out, err))
        self.assertNotIn('hidden', out)
        self.assertNotIn('test diagnostic', out)
        return json.loads(out)

    def call(self, *args, code=0):
        return self.finish(self.spawn(*args), code)

    def launch(self, task='a', *opts):
        return self.spawn('run', '--task', task, *opts, *self.args)

    def wait_running(self):
        for _ in range(60):
            row = self.call('status', '--task', 'a')
            if row['status'] == 'RUNNING':
                return row
            time.sleep(.02)
        self.fail('no running child')

    def test_reuse_and_change(self):
        first = self.finish(self.launch())
        self.assertEqual(first['rebuilt'], 1)
        again = self.finish(self.launch())
        self.assertEqual(again['slot'], first['slot'])
        self.assertEqual(again['fresh'], 1)
        self.assertNotEqual(first['run_id'], again['run_id'])
        self.assertEqual(first['toolchain'], again['toolchain'])
        (self.root / 'new').write_text('x')
        (self.root / 'Cargo.lock').write_text('changed')
        self.assertEqual(self.call('status', '--task', 'a')['status'], 'STALE')
        new = self.finish(self.launch())
        self.assertNotEqual(first['dirty'], new['dirty'])
        self.assertNotEqual(first['lock_sha256'], new['lock_sha256'])
        self.args.extend(['--features', 'extra'])
        feat = self.finish(self.launch())
        (self.base / 'version').write_text('2.0')
        ver = self.finish(self.launch())
        self.assertEqual(len({new['slot'], feat['slot'], ver['slot']}), 3)

    def test_worktrees(self):
        work = self.base / 'branch'
        self.git('worktree', 'add', '-q', '-b', 'second', str(work))
        self.register('b', work)
        (work / 'value').write_text('second')
        a, b = self.launch(), self.launch('b')
        x, y = self.finish(a), self.finish(b)
        self.assertNotEqual(x['worktree'], y['worktree'])
        self.assertNotEqual(x['dirty'], y['dirty'])
        self.assertEqual((Path(x['target_dir']) / 'result').read_text(), 'original')
        self.assertEqual((Path(y['target_dir']) / 'result').read_text(), 'second')
        self.assertEqual(len(self.call('inspect', '--project', 'demo')['tasks']), 2)
        self.register('a', work, code=2)

    def test_parallel(self):
        (self.root / 'delay').write_text('1.1')
        for t in 'bcd':
            self.register(t)
        rows = [self.finish(p) for p in [self.launch(t) for t in 'abcd']]
        self.assertEqual(len({r['target_dir'] for r in rows}), 4)
        intervals = [list(map(int, (Path(r['build_dir'])/'interval').read_text().split())) for r in rows]
        if self.cpu >= 4:
            self.assertLess(max(i[0] for i in intervals), min(i[1] for i in intervals))
        for row in rows:
            self.assertGreater(row['disk_bytes'], 0)
            self.assertGreater(row['max_rss_kib'], 0)

    def test_contention(self):
        self.register('b')
        (self.root / 'delay').write_text('1.5')
        p = self.launch('a', '--jobs', str(self.cpu))
        row = self.wait_running()
        dry = self.call('reclaim', '--dry-run')
        self.assertEqual(dry['slots'][row['slot']], 'ACTIVE')
        self.assertEqual(dry['deleted'], 0)
        blocked = self.finish(self.launch('b', '--timeout', '.1'), 2)
        self.assertIn('cpu_budget', blocked['wait_reasons'])
        second = self.launch()
        self.finish(p)
        waited = self.finish(second)
        self.assertIn('slot_busy', waited['wait_reasons'])
        self.assertGreater(waited['queue_s'], 0)
        self.assertEqual(self.call('reclaim', '--dry-run')['slots'][row['slot']], 'REVIEW')
        self.assertTrue((self.root / 'Cargo.lock').exists())

    def test_no_memory_admission_and_disk_cpu_limits(self):
        # Deprecated --memory-mib (even absurdly huge) must be accepted and ignored
        alt_home = self.base / 'alt-state'
        alt_env = dict(self.env, TT_BUILD_HOME=str(alt_home))
        proc = subprocess.run(
            [sys.executable, '-B', str(TOOLS / 'tt'), 'build', 'init',
             '--cpu', str(self.cpu), '--reserve', '0', '--memory-mib', '999999999', '--disk-mib', '1'],
            cwd=self.base, env=alt_env, capture_output=True, text=True, check=True,
        )
        init_res = json.loads(proc.stdout)
        self.assertEqual(init_res['status'], 'READY')
        self.assertIn('--memory-mib', init_res.get('deprecated_ignored', []))
        self.assertIn('affinity', init_res.get('cpu_source', ''))
        self.assertNotIn('memory_mib', json.loads((alt_home / 'registry.json').read_text()))

        # Legacy registry.json with memory_mib still loads and ignores memory quota
        reg = self.home / 'registry.json'
        reg_data = json.loads(reg.read_text())
        reg_data['memory_mib'] = 1  # tiny legacy quota must NOT block run
        reg.write_text(json.dumps(reg_data))
        self.register('b')
        (self.root / 'delay').write_text('0.8')
        p = self.spawn('run', '--task', 'a', '--memory-mib', '99999999', *self.args)
        self.wait_running()
        if self.cpu > 1:
            second = self.finish(self.launch('b', '--timeout', '5'))
            self.assertEqual(second['execution_status'], 'PASS')
            self.assertNotIn('memory_budget', second['wait_reasons'])
        else:
            blocked = self.finish(self.launch('b', '--timeout', '.05'), 2)
            self.assertIn('cpu_budget', blocked['wait_reasons'])
        first = self.finish(p)
        self.assertEqual(first['execution_status'], 'PASS')
        self.assertIn('--memory-mib', first.get('deprecated_ignored', []))

        # Disk lower bound must still block admission
        reg_data = json.loads(reg.read_text())
        reg_data['disk_mib'] = 10**12
        reg.write_text(json.dumps(reg_data))
        self.assertIn('low_disk', self.finish(self.launch('b', '--timeout', '.05'), 2)['wait_reasons'])

    def test_evidence_missing_tampered_misbound_and_legacy_v1(self):
        first = self.finish(self.launch())
        self.assertEqual(first['schema_version'], 2)
        self.assertEqual(first['execution_status'], 'PASS')
        self.assertEqual(first['candidate_status'], 'MATCH')
        self.assertEqual(first['evidence_status'], 'VERIFIED')
        self.assertTrue(first['acceptance_eligible'])

        log_path = Path(first['log'])
        orig_log = log_path.read_text()

        # D1: deleted log -> execution_status stays PASS, evidence MISSING, not eligible
        log_path.unlink()
        st_missing = self.call('status', '--task', 'a')
        self.assertEqual(st_missing['execution_status'], 'PASS')
        self.assertEqual(st_missing['evidence_status'], 'MISSING')
        self.assertFalse(st_missing['acceptance_eligible'])
        self.assertEqual(st_missing['status'], 'UNKNOWN')

        # Tampered log -> evidence MISMATCH
        log_path.write_text(orig_log + 'tampered\n')
        st_tampered = self.call('status', '--task', 'a')
        self.assertEqual(st_tampered['execution_status'], 'PASS')
        self.assertEqual(st_tampered['evidence_status'], 'MISMATCH')
        self.assertFalse(st_tampered['acceptance_eligible'])
        self.assertEqual(st_tampered['status'], 'UNKNOWN')

        # Restore valid log -> verified again
        log_path.write_text(orig_log)
        st_restored = self.call('status', '--task', 'a')
        self.assertEqual(st_restored['evidence_status'], 'VERIFIED')
        self.assertTrue(st_restored['acceptance_eligible'])

        # Run a second time on same task; verify exact receipt lookup preserves first run
        second = self.finish(self.launch())
        self.assertNotEqual(first['run_id'], second['run_id'])
        exact_first = self.call('status', '--task', 'a', '--receipt', first['run_id'])
        self.assertEqual(exact_first['receipt_id'], first['run_id'])
        self.assertEqual(exact_first['evidence_status'], 'VERIFIED')
        # Wrong task / traversal rejected
        self.register('b')
        self.call('status', '--task', 'b', '--receipt', first['run_id'], code=2)
        self.call('status', '--task', 'a', '--receipt', '../registry', code=2)

        # Misbound log in receipt JSON -> MISMATCH
        receipt_path = self.home / 'runs' / (first['run_id'] + '.json')
        orig_rdata = json.loads(receipt_path.read_text())
        rdata = dict(orig_rdata, log=second['log'])
        receipt_path.write_text(json.dumps(rdata))
        st_misbound = self.call('status', '--task', 'a', '--receipt', first['run_id'])
        self.assertEqual(st_misbound['evidence_status'], 'MISMATCH')
        self.assertFalse(st_misbound['acceptance_eligible'])

        # Cleared evidence_refs on a v2 receipt -> MISMATCH (must not stay VERIFIED)
        rdata_empty_refs = dict(orig_rdata, evidence_refs=[])
        receipt_path.write_text(json.dumps(rdata_empty_refs))
        st_empty_refs = self.call('status', '--task', 'a', '--receipt', first['run_id'])
        self.assertEqual(st_empty_refs['evidence_status'], 'MISMATCH')
        self.assertFalse(st_empty_refs['acceptance_eligible'])
        self.assertEqual(st_empty_refs['status'], 'UNKNOWN')
        receipt_path.write_text(json.dumps(orig_rdata))

        # Legacy v1 receipt (no schema_version=2) -> recorded_status PASS, not acceptance_eligible
        receipt2_path = self.home / 'runs' / (second['run_id'] + '.json')
        r2 = json.loads(receipt2_path.read_text())
        r2.pop('schema_version', None)
        r2.pop('execution_status', None)
        r2.pop('evidence_refs', None)
        receipt2_path.write_text(json.dumps(r2))
        st_legacy = self.call('status', '--task', 'a')
        self.assertEqual(st_legacy['recorded_status'], 'PASS')
        self.assertEqual(st_legacy['execution_status'], 'PASS')
        self.assertFalse(st_legacy['acceptance_eligible'])
        self.assertEqual(st_legacy['status'], 'UNKNOWN')

    def test_declarative_build_inputs_manifest(self):
        # D2: git-ignored generated input tracked explicitly via operator manifest
        exclude = self.root / '.git' / 'info' / 'exclude'
        exclude.write_text('generated.cfg\ngenerated/\n')
        gen_cfg = self.root / 'generated.cfg'
        gen_cfg.write_text('v1\n')
        gen_dir = self.root / 'generated'
        gen_dir.mkdir()
        (gen_dir / 'a.rs').write_text('const A: u32 = 1;\n')

        manifest = self.base / 'inputs.json'
        ext_root = self.base / 'ext'
        ext_root.mkdir()
        (ext_root / 'ext.dat').write_text('ext-v1\n')
        manifest_obj = {
            'schema_version': 1,
            'project_id': 'demo',
            'allowed_external_roots': [str(ext_root)],
            'inputs': [
                {'kind': 'file', 'path': 'generated.cfg', 'required': True},
                {'kind': 'glob', 'path': 'generated/*.rs', 'required': True, 'max_matches': 2},
                {'kind': 'file', 'path': 'ext.dat', 'external_root': str(ext_root), 'required': True},
                {'kind': 'artifact_ref', 'id': 'gen-v1', 'sha256': 'a' * 64},
            ],
        }
        manifest.write_text(json.dumps(manifest_obj))
        self.register('dec', options=['--inputs-manifest', str(manifest)])

        first = self.finish(self.launch('dec'))
        self.assertEqual(first['declared_inputs_status'], 'DECLARED')
        self.assertTrue(first['acceptance_eligible'])

        # Modifying git-ignored generated.cfg MUST turn status STALE
        gen_cfg.write_text('v2\n')
        st_stale = self.call('status', '--task', 'dec')
        self.assertEqual(st_stale['candidate_status'], 'STALE')
        self.assertEqual(st_stale['status'], 'STALE')
        self.assertFalse(st_stale['acceptance_eligible'])

        # Restore -> MATCH again
        gen_cfg.write_text('v1\n')
        self.assertEqual(self.call('status', '--task', 'dec')['candidate_status'], 'MATCH')

        # Adding a glob member MUST turn status STALE
        (gen_dir / 'b.rs').write_text('const B: u32 = 2;\n')
        self.assertEqual(self.call('status', '--task', 'dec')['candidate_status'], 'STALE')
        # Exceeding max_matches=2 MUST turn status UNKNOWN / block run
        (gen_dir / 'c.rs').write_text('const C: u32 = 3;\n')
        self.assertEqual(self.call('status', '--task', 'dec')['candidate_status'], 'UNKNOWN')
        self.finish(self.launch('dec'), 2)
        (gen_dir / 'b.rs').unlink()
        (gen_dir / 'c.rs').unlink()

        # Deleting required ignored file -> UNKNOWN & run blocked
        gen_cfg.unlink()
        self.assertEqual(self.call('status', '--task', 'dec')['candidate_status'], 'UNKNOWN')
        self.finish(self.launch('dec'), 2)
        gen_cfg.write_text('v1\n')

        # Changing external artifact_ref hash in manifest -> STALE when checking first receipt
        manifest_obj['inputs'][3]['sha256'] = 'b' * 64
        manifest.write_text(json.dumps(manifest_obj))
        self.assertEqual(self.call('status', '--task', 'dec', '--receipt', first['run_id'])['candidate_status'], 'STALE')

        # Security negatives: traversal, wrong project_id, symlink escape, non-list allowed_external_roots
        bad_ext_manifest = self.base / 'bad_ext_inputs.json'
        bad_ext_manifest.write_text(json.dumps({
            'schema_version': 1, 'project_id': 'demo',
            'allowed_external_roots': str(ext_root),
            'inputs': [],
        }))
        self.register('badext', options=['--inputs-manifest', str(bad_ext_manifest)], code=2)

        bad_manifest = self.base / 'bad_inputs.json'
        bad_manifest.write_text(json.dumps({
            'schema_version': 1, 'project_id': 'other',
            'inputs': [{'kind': 'file', 'path': '../escape', 'required': True}],
        }))
        self.register('badm', options=['--inputs-manifest', str(bad_manifest)], code=2)

        sym_manifest = self.base / 'sym_inputs.json'
        outside = self.base / 'secret.txt'
        outside.write_text('nope')
        esc_link = self.root / 'escape_link.cfg'
        esc_link.symlink_to(outside)
        sym_manifest.write_text(json.dumps({
            'schema_version': 1, 'project_id': 'demo',
            'inputs': [{'kind': 'file', 'path': 'escape_link.cfg', 'required': True}],
        }))
        self.register('symm', options=['--inputs-manifest', str(sym_manifest)], code=2)

    def test_kill_orphan_and_reconcile(self):
        (self.root / 'delay').write_text('1.4')
        p = self.launch()
        row = self.wait_running()
        p.kill()
        p.communicate(timeout=3)
        other = self.finish(self.launch('a', '--timeout', '.05'), 2)
        self.assertIn('slot_busy', other['wait_reasons'])
        time.sleep(1.5)
        self.assertEqual(self.call('reclaim', '--dry-run')['slots'][row['slot']], 'UNKNOWN')
        self.assertEqual(self.finish(self.launch())['status'], 'PASS')

    def test_failure_timeout_drift(self):
        (self.root / 'fail').touch()
        failed = self.finish(self.launch(), 1)
        self.assertEqual(failed['exit_code'], 19)
        self.assertEqual(failed['reasons'], ['cache_lock'])
        (self.root / 'fail').unlink()
        (self.root / 'delay').write_text('.7')
        self.assertEqual(self.finish(self.launch('a', '--timeout', '.1'), 3)['status'], 'UNKNOWN')
        p = self.launch()
        self.wait_running()
        (self.root / 'value').write_text('drift')
        self.assertTrue(self.finish(p, 3)['inputs_changed'])

    def test_integrate(self):
        commit = self.git('rev-parse', 'HEAD')
        self.register('release', options=['--candidate', commit])
        probe = self.call('claim', '--task', 'release')
        self.assertFalse(probe['reserved'])
        self.assertIn('/integration/', probe['slot'])
        (self.root / 'untracked').touch()
        self.finish(self.launch('release'), 2)

    def test_deny(self):
        self.register('../bad', code=2)
        self.finish(self.launch('absent'), 2)
        for arg in ('--target-dir', '--config', '-j', '--', '--manifest-path', '--features'):
            self.call('run', '--task', 'a', *self.args, arg, '../../bad', code=2)
        self.call('run', '--task', 'a', '--', 'cargo', 'build', code=2)
        self.call('run', '--task', 'a', '--', 'sh', '-c', 'echo', code=2)
        (self.root / 'bad').touch()
        self.assertIn('isolation', self.finish(self.launch(), 2)['error'])
        (self.root / 'bad').unlink()
        self.env['TT_BUILD_ACTIVE'] = '1'
        self.finish(self.launch(), 2)

    def test_receipt_and_privacy(self):
        original = self.finish(self.launch())
        self.assertNotIn('canary-key', Path(original['log']).read_text())
        self.call('claim', '--task', 'a')
        status = self.call('status', '--task', 'a')
        self.assertEqual(status['receipt_id'], original['run_id'])
        self.assertEqual(status['status'], 'PASS')
        (self.root / 'locked').touch()
        self.assertEqual(self.finish(self.launch(), 2)['reasons'], ['lockfile'])

    def test_admin_boundary(self):
        self.env['RUSTFLAGS'] = '-C target-cpu=native'
        self.assertIn('environment', self.finish(self.launch(), 2)['error'])
        dest = self.base / 'redirect'
        (self.home / 'runs').rename(dest)
        (self.home / 'runs').symlink_to(dest)
        self.assertIn('symlink', self.finish(self.launch(), 2)['error'])
        self.assertEqual(list(dest.iterdir()), [])

    def test_lock_labels(self):
        log = self.base/'log'
        log.write_text('Blocking waiting for file lock on build directory\n'
                       'build.rs calling cargo build\nThinkTank POLICY_REJECTION\n'
                       'error: the lock file /path/Cargo.lock needs to be updated\n')
        self.assertEqual(diagnose(log)['reasons'], ['build_lock', 'guard', 'lockfile', 'nested_build_suspected'])


if __name__ == '__main__':
    unittest.main(verbosity=2)

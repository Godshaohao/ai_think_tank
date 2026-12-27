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
        self.call('init', '--cpu', str(self.cpu), '--reserve', '0', '--memory-mib', '1024',
                  '--disk-mib', '1')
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
        return self.spawn('run', '--task', task, '--memory-mib', '256', *opts, *self.args)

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

    def test_memory_and_disk(self):
        self.register('b')
        (self.root / 'delay').write_text('1')
        p = self.spawn('run', '--task', 'a', *self.args)
        self.wait_running()
        blocked = self.finish(self.launch('b', '--timeout', '.05'), 2)
        self.assertIn('memory_budget' if self.cpu > 1 else 'cpu_budget', blocked['wait_reasons'])
        self.finish(p)
        reg = self.home/'registry.json'
        reg.write_text(json.dumps(dict(json.loads(reg.read_text()), disk_mib=10**12)))
        self.assertIn('low_disk', self.finish(self.launch('b', '--timeout', '.05'), 2)['wait_reasons'])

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

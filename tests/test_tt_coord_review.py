"""Offline multi-process tests for Batch C: G1 deterministic review scheduler (REV-01..REV-06)."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
TT = REPO_ROOT / 'tools' / 'tt'


class TestReviewSchedulerG1(unittest.TestCase):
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
        self.repo = self.base / 'repo'
        self.repo.mkdir()
        (self.repo / 'README.md').write_text('# repo\n', encoding='utf-8')
        subprocess.check_output(['git', '-c', 'user.name=T', '-c', 'user.email=t@t', 'init', '-q'], cwd=self.repo, env=self.env)
        subprocess.check_output(['git', '-c', 'user.name=T', '-c', 'user.email=t@t', 'add', '.'], cwd=self.repo, env=self.env)
        subprocess.check_output(['git', '-c', 'user.name=T', '-c', 'user.email=t@t', 'commit', '-qm', 'init'], cwd=self.repo, env=self.env)
        self.cli('init')
        self.cli('register-project', '--root', str(self.repo), '--project-id', 'proj-rev')

    def cli(self, *args, expect_code=0):
        p = subprocess.run(
            [sys.executable, '-B', str(TT), 'coord', *args],
            cwd=self.base, env=self.env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(p.returncode, expect_code, f'cmd={args}\nstdout={p.stdout}\nstderr={p.stderr}')
        return json.loads(p.stdout)

    def test_rev01_periodic_fake_clock_skip_unchanged_and_clock_jump(self):
        # 20 min active -> NOT_DUE
        r1 = self.cli('review', 'tick', '--project', 'proj-rev', '--scope', 'goal:G1',
                      '--evidence-digest', 'ev1', '--active-delta-seconds', '1200',
                      '--now', '2026-12-28T10:00:00+00:00')
        self.assertEqual(r1['status'], 'NOT_DUE')

        # +26 min (total 46 min >= 45 min) -> CREATED (observe => NOT_DISPATCHED)
        r2 = self.cli('review', 'tick', '--project', 'proj-rev', '--scope', 'goal:G1',
                      '--evidence-digest', 'ev1', '--active-delta-seconds', '1560',
                      '--now', '2026-12-28T10:26:00+00:00')
        self.assertEqual(r2['status'], 'CREATED')
        self.assertEqual(r2['request_status'], 'NOT_DISPATCHED')
        self.assertEqual(r2['mode'], 'observe')

        # Backward clock jump -> CLOCK_JUMP_IGNORED
        r_back = self.cli('review', 'tick', '--project', 'proj-rev', '--scope', 'goal:G1',
                          '--evidence-digest', 'ev2', '--active-delta-seconds', '3600',
                          '--now', '2026-12-28T09:00:00+00:00')
        self.assertEqual(r_back['status'], 'CLOCK_JUMP_IGNORED')

        # Even after long idle (10 hours) with SAME evidence digest -> SKIPPED_UNCHANGED (no burst!)
        r_same = self.cli('review', 'tick', '--project', 'proj-rev', '--scope', 'goal:G1',
                          '--evidence-digest', 'ev1', '--active-delta-seconds', '36000',
                          '--now', '2026-12-28T20:30:00+00:00')
        self.assertEqual(r_same['status'], 'SKIPPED_UNCHANGED')

    def test_rev02_critical_triggers_bypass_cooldown_and_manual_not_skipped(self):
        r1 = self.cli('review', 'tick', '--project', 'proj-rev', '--scope', 'goal:G2',
                      '--trigger', 'PERIODIC', '--evidence-digest', 'evA',
                      '--active-delta-seconds', '2700', '--now', '2026-12-28T10:00:00+00:00')
        self.assertEqual(r1['status'], 'CREATED')

        # Immediate PERIODIC within 20 min -> COOLDOWN
        rc = self.cli('review', 'tick', '--project', 'proj-rev', '--scope', 'goal:G2',
                      '--trigger', 'PERIODIC', '--evidence-digest', 'evB',
                      '--active-delta-seconds', '2700', '--now', '2026-12-28T10:05:00+00:00')
        self.assertEqual(rc['status'], 'COOLDOWN')

        # OBJECTION bypasses cooldown immediately!
        ro = self.cli('review', 'tick', '--project', 'proj-rev', '--scope', 'goal:G2',
                      '--trigger', 'OBJECTION', '--evidence-digest', 'evA', '--issue-id', 'obj-1',
                      '--now', '2026-12-28T10:06:00+00:00')
        self.assertEqual(ro['status'], 'CREATED')

        # MANUAL with new issue_id is NEVER skipped even when code evidence is unchanged
        rm = self.cli('review', 'tick', '--project', 'proj-rev', '--scope', 'goal:G2',
                      '--trigger', 'MANUAL', '--evidence-digest', 'evA', '--issue-id', 'manual-1',
                      '--now', '2026-12-28T10:07:00+00:00')
        self.assertEqual(rm['status'], 'CREATED')

    def test_rev03_four_process_dedup_and_separate_scope_parallel(self):
        go = self.base / 'rev.go'
        code = (
            "import pathlib, subprocess, sys, time\n"
            "go = pathlib.Path(sys.argv[1])\n"
            "while not go.exists(): time.sleep(0.005)\n"
            "r = subprocess.run([sys.executable, '-B', sys.argv[2], 'coord', *sys.argv[3:]], capture_output=True, text=True)\n"
            "sys.stdout.write(r.stdout); sys.stderr.write(r.stderr); sys.exit(r.returncode)\n"
        )
        procs = [
            subprocess.Popen(
                [sys.executable, '-B', '-c', code, str(go), str(TT),
                 'review', 'tick', '--project', 'proj-rev', '--scope', 'goal:G3',
                 '--trigger', 'MILESTONE', '--evidence-digest', 'ms-1', '--issue-id', 'm1',
                 '--claimed-by', f'chief_{i}', '--now', '2026-12-28T11:00:00+00:00'],
                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for i in range(4)
        ]
        time.sleep(0.15)
        go.write_text('go\n')
        outs = []
        for p in procs:
            out, err = p.communicate(timeout=20)
            self.assertEqual(p.returncode, 0, f'out={out} err={err}')
            outs.append(json.loads(out))

        created = [o for o in outs if o['status'] == 'CREATED']
        deduped = [o for o in outs if o['status'] == 'DEDUPED']
        self.assertEqual(len(created), 1)
        self.assertEqual(len(deduped), 3)
        self.assertTrue(all(d['review_id'] == created[0]['review_id'] for d in deduped))

        # Distinct scope runs independently in parallel
        other = self.cli('review', 'tick', '--project', 'proj-rev', '--scope', 'goal:G4',
                         '--trigger', 'MILESTONE', '--evidence-digest', 'ms-1', '--issue-id', 'm1',
                         '--now', '2026-12-28T11:00:00+00:00')
        self.assertEqual(other['status'], 'CREATED')
        self.assertNotEqual(other['review_id'], created[0]['review_id'])

    def test_rev04_rev05_enforce_requires_verified_bridge_and_reconcile(self):
        # enforce without --bridge-verified stays NOT_DISPATCHED (safe fail-closed)
        r_unv = self.cli('review', 'tick', '--project', 'proj-rev', '--scope', 'goal:G5',
                         '--trigger', 'MILESTONE', '--evidence-digest', 'e5', '--mode', 'enforce',
                         '--now', '2026-12-28T12:00:00+00:00')
        self.assertEqual(r_unv['request_status'], 'NOT_DISPATCHED')

        # enforce WITH --bridge-verified records INTENT and enforces inflight limit=1 per scope
        r_int = self.cli('review', 'tick', '--project', 'proj-rev', '--scope', 'goal:G6',
                         '--trigger', 'MILESTONE', '--evidence-digest', 'e6', '--mode', 'enforce',
                         '--bridge-verified', '--now', '2026-12-28T12:00:00+00:00')
        self.assertEqual(r_int['request_status'], 'INTENT')

        r_lim = self.cli('review', 'tick', '--project', 'proj-rev', '--scope', 'goal:G6',
                         '--trigger', 'MILESTONE', '--evidence-digest', 'e6-new', '--mode', 'enforce',
                         '--bridge-verified', '--now', '2026-12-28T12:01:00+00:00')
        self.assertEqual(r_lim['status'], 'INFLIGHT_LIMIT')

        # Reconcile lost receipt -> RESULT_UNKNOWN (can_redispatch=False) -> COMPLETED
        u = self.cli('review', 'reconcile', '--review-id', r_int['review_id'], '--host-state', 'RESULT_UNKNOWN')
        self.assertFalse(u['can_redispatch'])
        self.assertEqual(u['request_status'], 'RESULT_UNKNOWN')

        done = self.cli('review', 'reconcile', '--review-id', r_int['review_id'], '--host-state', 'COMPLETED')
        self.assertEqual(done['request_status'], 'COMPLETED')


if __name__ == '__main__':
    unittest.main(verbosity=2)

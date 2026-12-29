"""Offline tests for P2 Context Pack v2 (MEM-01..04): 12+ objections pagination, fail-closed budget, content cache."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
TT = REPO_ROOT / 'tools' / 'tt'


class TestContextPackV2(unittest.TestCase):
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
        self.cli('register-project', '--root', str(self.repo), '--project-id', 'proj-mem')

    def cli(self, *args, expect_code=0):
        p = subprocess.run([sys.executable, '-B', str(TT), 'coord', *args],
                           cwd=self.base, env=self.env, capture_output=True, text=True, timeout=20)
        self.assertEqual(p.returncode, expect_code, p.stdout + p.stderr)
        return json.loads(p.stdout)

    def test_mem03_twelve_blocking_objections_pagination_and_budget_guard(self):
        for i in range(12):
            self.cli(
                'objection', 'raise', '--project', 'proj-mem', '--objection-id', f'obj-{i:02d}',
                '--role', 'challenger', '--session', 'ch1',
                '--severity', 'BLOCKING' if i < 6 else 'MATERIAL',
                '--claim', f'Blocking issue #{i}', '--evidence-ref', f'ev:{i}',
                '--minimal-check', f'check #{i}',
            )

        # Page 1 (limit 5): blocking_count MUST still report all 12, has_more=True, next_cursor=5
        p1 = self.cli('context-pack', 'build', '--project', 'proj-mem', '--limit', '5', '--offset', '0')
        self.assertEqual(p1['status'], 'BUILT')
        self.assertFalse(p1['cache_hit'])
        self.assertEqual(p1['tokens'], 'NOT_AVAILABLE')
        self.assertEqual(p1['pack']['blocking_count'], 12)
        self.assertEqual(p1['pack']['pagination']['open_objections']['total'], 12)
        self.assertEqual(p1['pack']['pagination']['open_objections']['returned'], 5)
        self.assertTrue(p1['pack']['pagination']['open_objections']['has_more'])
        self.assertEqual(p1['pack']['pagination']['open_objections']['next_cursor'], 5)
        self.assertIn('open_objections', p1['pack']['omitted_categories'])

        # Identical query hits content-addressed cache!
        p1_cached = self.cli('context-pack', 'build', '--project', 'proj-mem', '--limit', '5', '--offset', '0')
        self.assertTrue(p1_cached['cache_hit'])
        self.assertEqual(p1_cached['pack_id'], p1['pack_id'])

        # Page 2 fetches next 5; page 3 fetches final 2 (has_more=False)
        p2 = self.cli('context-pack', 'build', '--project', 'proj-mem', '--limit', '5', '--offset', '5')
        p3 = self.cli('context-pack', 'build', '--project', 'proj-mem', '--limit', '5', '--offset', '10')
        self.assertEqual(len(p2['pack']['open_objections']), 5)
        self.assertEqual(len(p3['pack']['open_objections']), 2)
        self.assertFalse(p3['pack']['pagination']['open_objections']['has_more'])

        # Tiny budget without --allow-degraded-budget FAILS CLOSED!
        r_fail = self.cli('context-pack', 'build', '--project', 'proj-mem', '--max-bytes', '400', expect_code=2)
        self.assertIn('BUDGET_INSUFFICIENT_FOR_REQUIRED', r_fail['error'])

        # With --allow-degraded-budget, returns BUDGET_INSUFFICIENT while STILL preserving blocking_count=12!
        r_deg = self.cli('context-pack', 'build', '--project', 'proj-mem', '--max-bytes', '400', '--allow-degraded-budget')
        self.assertEqual(r_deg['status'], 'BUDGET_INSUFFICIENT')
        self.assertTrue(r_deg['pack']['budget_insufficient_for_required'])
        self.assertEqual(r_deg['pack']['blocking_count'], 12)

        # Adding a 13th objection immediately invalidates content-addressed cache!
        self.cli(
            'objection', 'raise', '--project', 'proj-mem', '--objection-id', 'obj-12',
            '--role', 'challenger', '--session', 'ch1', '--severity', 'BLOCKING',
            '--claim', 'New blocking issue', '--evidence-ref', 'ev:12', '--minimal-check', 'check 12',
        )
        p1_after = self.cli('context-pack', 'build', '--project', 'proj-mem', '--limit', '5', '--offset', '0')
        self.assertFalse(p1_after['cache_hit'])
        self.assertEqual(p1_after['pack']['blocking_count'], 13)


if __name__ == '__main__':
    unittest.main(verbosity=2)

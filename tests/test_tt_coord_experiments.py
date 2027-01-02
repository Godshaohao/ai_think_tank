"""Offline acceptance tests for P5 (FORK-01..FORK-04): isolated Fork/Experiments, shared budget, approval gate, v3->v4 migration."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOLS = REPO_ROOT / 'tools'
TT = TOOLS / 'tt'


class TestForkExperimentsP5(unittest.TestCase):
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
        self.base_sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=self.repo, env=self.env, text=True).strip()
        self.cli('init')
        self.cli('register-project', '--root', str(self.repo), '--project-id', 'proj-fork')

    def cli(self, *args, expect_code=0, env=None):
        p = subprocess.run([sys.executable, '-B', str(TT), 'coord', *args],
                           cwd=self.base, env=env or self.env, capture_output=True, text=True, timeout=20)
        self.assertEqual(p.returncode, expect_code, p.stdout + p.stderr)
        return json.loads(p.stdout)

    def test_fork01_to_fork04_three_candidates_budget_isolation_and_approval_gate(self):
        # FORK-04: Explicit reconstructed_fork honesty when native host fork is unverified
        exp = self.cli(
            'experiment', 'create', '--project', 'proj-fork', '--experiment-id', 'exp-1',
            '--base-commit', self.base_sha, '--budget-total', '3000',
            '--created-by', 'chief_a', '--fork-kind', 'reconstructed_fork',
        )
        self.assertEqual(exp['fork_kind'], 'reconstructed_fork')

        # FORK-01: Create 3 real isolated Git worktrees from the exact same base commit
        wts = []
        for idx in (1, 2, 3):
            wt_path = self.base / f'wt-cand-{idx}'
            branch = f'exp-1-cand-{idx}'
            subprocess.check_output(
                ['git', 'worktree', 'add', '-q', '-b', branch, str(wt_path), self.base_sha],
                cwd=self.repo, env=self.env,
            )
            rw = self.cli('register-worktree', '--project', 'proj-fork', '--root', str(wt_path))
            wts.append((wt_path, rw['worktree_id'], branch))
            c = self.cli(
                'experiment', 'add-candidate', '--project', 'proj-fork', '--experiment-id', 'exp-1',
                '--candidate-id', f'cand-{idx}', '--hypothesis', f'Approach {idx}',
                '--role-model', 'builder:deepseek', '--worktree-id', rw['worktree_id'],
                '--branch-ref', branch, '--allocated-budget', '1000',
            )
            self.assertTrue(c['isolated_from_formal_decisions'])

        # Duplicate worktree_id or budget overflow MUST be rejected!
        self.cli(
            'experiment', 'add-candidate', '--project', 'proj-fork', '--experiment-id', 'exp-1',
            '--candidate-id', 'cand-dup', '--hypothesis', 'Overlap', '--role-model', 'builder',
            '--worktree-id', wts[0][1], '--branch-ref', 'other-branch', '--allocated-budget', '100',
            expect_code=2,
        )

        # FORK-02: Record verified, failed, and over-budget results
        self.cli(
            'experiment', 'record-result', '--project', 'proj-fork', '--experiment-id', 'exp-1',
            '--candidate-id', 'cand-1', '--status', 'VERIFIED', '--measured-usage', '900',
            '--verification-ref', 'verify:bench-1:pass', '--metrics-json', '{"ms": 12.4}',
        )
        self.cli(
            'experiment', 'record-result', '--project', 'proj-fork', '--experiment-id', 'exp-1',
            '--candidate-id', 'cand-2', '--status', 'FAILED', '--measured-usage', '800',
        )
        # Candidate 3 spends 1500 -> total 3200 > 3000 -> BUDGET_EXCEEDED & ABORTED!
        r3 = self.cli(
            'experiment', 'record-result', '--project', 'proj-fork', '--experiment-id', 'exp-1',
            '--candidate-id', 'cand-3', '--status', 'VERIFIED', '--measured-usage', '1500',
            '--verification-ref', 'verify:bench-3:pass',
        )
        self.assertEqual(r3['status'], 'BUDGET_EXCEEDED')
        self.assertEqual(r3['candidate_status'], 'ABORTED')

        # FORK-03: Unapproved candidates NEVER pollute project decision_refs
        self.assertEqual(self.cli('decision-ref', 'list', '--project', 'proj-fork')['decisions'], [])

        # Approving FAILED candidate rejected
        self.cli(
            'experiment', 'approve', '--project', 'proj-fork', '--experiment-id', 'exp-1',
            '--candidate-id', 'cand-2', '--approval-ref', 'op:1', '--review-ref', 'rev:1',
            '--integration-check-ref', 'int:1', expect_code=2,
        )

        # Approving VERIFIED candidate with full Verifier + Decision Expert + human refs succeeds (auto_merged=False)
        ok = self.cli(
            'experiment', 'approve', '--project', 'proj-fork', '--experiment-id', 'exp-1',
            '--candidate-id', 'cand-1', '--approval-ref', 'op:apr-exp1', '--review-ref', 'rev:de-exp1',
            '--integration-check-ref', 'int:rebase-clean',
        )
        self.assertEqual(ok['status'], 'APPROVED')
        self.assertFalse(ok['auto_merged'])

        comp = self.cli('experiment', 'compare', '--project', 'proj-fork', '--experiment-id', 'exp-1')
        statuses = {c['candidate_id']: c['status'] for c in comp['candidates']}
        self.assertEqual(statuses, {'cand-1': 'APPROVED', 'cand-2': 'FAILED', 'cand-3': 'ABORTED'})

    def test_v3_to_v4_additive_migration(self):
        v3_dir = self.base / 'coord-v3'
        v3_dir.mkdir(mode=0o700)
        con = sqlite3.connect(str(v3_dir / 'coord.sqlite'))
        con.execute('PRAGMA journal_mode=WAL')
        ddl = (TOOLS / 'tt_coord' / 'schema.sql').read_text(encoding='utf-8')
        cleaned = '\n'.join(ln for ln in ddl.splitlines() if not ln.strip().startswith('--'))
        for stmt in cleaned.split(';'):
            s = stmt.strip()
            if s and not s.upper().startswith('PRAGMA '):
                con.execute(s)
        con.execute('DROP TABLE experiment_candidates')
        con.execute('DROP TABLE experiments')
        con.execute('PRAGMA user_version = 3')
        con.commit()
        con.close()
        out = self.cli('migrate', env=dict(self.env, TT_COORD_HOME=str(v3_dir)))
        self.assertEqual(out['status'], 'MIGRATED')
        self.assertEqual(out['from_version'], 3)
        self.assertEqual(out['schema_version'], 6)


if __name__ == '__main__':
    unittest.main(verbosity=2)

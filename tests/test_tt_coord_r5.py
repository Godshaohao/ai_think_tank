"""Offline tests for Batch E: R5 (G5) bounded Context Pack, Wiki linkage, and drift detection."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
TT = REPO_ROOT / 'tools' / 'tt'


class TestCoordR5ContextPack(unittest.TestCase):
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
        self.cli('register-project', '--root', str(self.repo), '--project-id', 'proj-r5')
        self.cli('agent', 'register', '--project', 'proj-r5', '--instance-id', 'chief_a', '--role', 'chief')

    def cli(self, *args, expect_code=0):
        p = subprocess.run(
            [sys.executable, '-B', str(TT), 'coord', *args],
            cwd=self.base, env=self.env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(p.returncode, expect_code, f'cmd={args}\nstdout={p.stdout}\nstderr={p.stderr}')
        return json.loads(p.stdout)

    def test_mem01_mem02_context_pack_preserves_authority_wiki_and_detects_drift(self):
        # Register and claim task
        self.cli('coord-task', 'register', '--project', 'proj-r5', '--task', 'T1', '--goal', 'G1')
        self.cli('coord-task', 'claim', '--project', 'proj-r5', '--task', 'T1',
                 '--owner-agent', 'builder', '--owner-session', 'b1')
        # Add an open MATERIAL objection
        self.cli('objection', 'raise', '--project', 'proj-r5', '--objection-id', 'obj-r5',
                 '--role', 'challenger', '--session', 'ch1', '--severity', 'MATERIAL',
                 '--claim', 'Edge case on truncation', '--evidence-ref', 'ev:1',
                 '--minimal-check', 'Test trailing partial line')
        # Add a verified Wiki ADR reference
        wiki_doc = self.base / 'wiki_adr.md'
        wiki_doc.write_text('# Approved ADR\nDo not add memory quotas.\n', encoding='utf-8')
        # Add an approved human decision via sync
        apr = self.base / 'apr.json'
        apr.write_text(json.dumps({
            'approved': True, 'minutes_revision': 1,
            'scope': {'project': 'proj-r5', 'principal': 'owner', 'goal_id': 'G1', 'version': 1},
            'decision': {'decision_id': 'D1', 'decision': 'Keep CPU/disk only', 'approver': 'owner',
                         'approval_ref': 'op:1', 'effective_version': 1},
        }), encoding='utf-8')
        self.cli('decision-ref', 'sync', '--project', 'proj-r5', '--scope-level', 'project', '--approval-file', str(apr))

        built = self.cli(
            'context-pack', 'build', '--project', 'proj-r5', '--task', 'T1', '--goal', 'G1',
            '--scope-ref', 'proj-r5', '--recipient', 'chief_a', '--wiki-ref', str(wiki_doc),
        )
        self.assertEqual(built['status'], 'BUILT')
        pack = built['pack']
        self.assertEqual(pack['coord_task']['owner_epoch'], 1)
        self.assertEqual(pack['approved_decisions'][0]['decision_id'], 'D1')
        self.assertEqual(pack['open_objections'][0]['objection_id'], 'obj-r5')
        self.assertEqual(len(pack['unread_critical_messages']), 1)
        self.assertEqual(pack['wiki_refs'][0]['authority'], 'wiki_reference')

        # Immediately FRESH
        v1 = self.cli('context-pack', 'verify', '--project', 'proj-r5', '--pack-id', built['pack_id'], '--recipient', 'chief_a')
        self.assertEqual(v1['status'], 'FRESH')
        self.assertFalse(v1['drifted'])

        # Missing/symlinked Wiki ref rejected
        sym_wiki = self.base / 'sym_wiki.md'
        sym_wiki.symlink_to(wiki_doc)
        self.cli('context-pack', 'build', '--project', 'proj-r5', '--wiki-ref', str(sym_wiki), expect_code=2)

        # Tiny max-bytes cap enforces bounded pack size
        self.cli('context-pack', 'build', '--project', 'proj-r5', '--task', 'T1', '--max-bytes', '128', expect_code=2)

        # Mutate Wiki file -> verify detects STALE drift!
        wiki_doc.write_text('# Approved ADR\nUpdated rule.\n', encoding='utf-8')
        v2 = self.cli('context-pack', 'verify', '--project', 'proj-r5', '--pack-id', built['pack_id'], '--recipient', 'chief_a')
        self.assertEqual(v2['status'], 'STALE')
        self.assertIn('wiki_refs', v2['drift_reasons'])


if __name__ == '__main__':
    unittest.main(verbosity=2)

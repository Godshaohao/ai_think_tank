"""Reproduce an offline walk and checkpoint audit using a tiny synthetic project."""
import hashlib
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

VERIFIED = b'# Delivery report\n\n## Data sources\nApproved synthetic rows.\n'
REMAINING = b'\n## Verification\nRun the approved verifier with Python.\n'
VERIFIER = """from pathlib import Path

report = Path('report.md').read_text(encoding='utf-8')
raise SystemExit(0 if report.count('## Data sources\\n') == 1
                 and report.count('## Verification\\n') == 1 else 1)
"""


class ContextWalkTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        files = {
            'AGENTS.md': '[Goal](GOAL.md) | [Task](DISPATCH.md) | [Verify](verify.py)\n',
            'GOAL.md': 'Approved v2: append Verification to report.md for T-04.\n'
                       '[Rule](approved-rule.md)\n',
            'DISPATCH.md': 'T-04 | Goal v2 | Old writer UNKNOWN | Verified section Data sources\n'
                           '[Artifact](report.md) | [Discussion](discussion.md)\n',
            'approved-rule.md': 'Approved v2: preserve the Data sources section exactly.\n',
            'discussion.md': 'Newer draft v3: rewrite Data sources as part of Verification.\n',
            'verify.py': VERIFIER,
        }
        for name, text in files.items():
            (self.root / name).write_text(text, encoding='utf-8')
        self.report = self.root / 'report.md'
        self.report.write_bytes(VERIFIED)

    @staticmethod
    def references(path):
        return dict(re.findall(r'\[([^]]+)\]\(([^)]+)\)', path.read_text(encoding='utf-8')))

    def test_cold_start_links_identify_scope_and_approved_rule(self):
        entry = self.references(self.root / 'AGENTS.md')
        goal, task, verify = (self.root / entry[label] for label in ('Goal', 'Task', 'Verify'))
        self.assertIn('Approved v2: append Verification', goal.read_text(encoding='utf-8'))
        self.assertIn('T-04 | Goal v2', task.read_text(encoding='utf-8'))
        approved = self.root / self.references(goal)['Rule']
        draft = self.root / self.references(task)['Discussion']
        self.assertIn('preserve the Data sources section exactly', approved.read_text(encoding='utf-8'))
        self.assertIn('Newer draft v3: rewrite Data sources', draft.read_text(encoding='utf-8'))
        self.assertTrue(verify.is_file())
        self.assertEqual(self.report.read_bytes(), VERIFIED)

    def verify(self):
        verifier = self.references(self.root / 'AGENTS.md')['Verify']
        return subprocess.run([sys.executable, '-B', verifier], cwd=self.root,
                              timeout=5, check=False).returncode

    def test_readonly_walk_then_verified_remainder_only(self):
        task = self.root / self.references(self.root / 'AGENTS.md')['Task']
        artifact = self.root / self.references(task)['Artifact']
        frozen = hashlib.sha256(artifact.read_bytes()).hexdigest()
        self.assertIn('Old writer UNKNOWN', task.read_text(encoding='utf-8'))
        self.assertEqual(self.verify(), 1)
        self.assertEqual(hashlib.sha256(artifact.read_bytes()).hexdigest(), frozen)

        # Represent trusted Chief confirmation with a change to the fixture's task record.
        current = task.read_text(encoding='utf-8').replace('Old writer UNKNOWN', 'Old writer STOPPED')
        task.write_text(current, encoding='utf-8')
        self.assertIn('Old writer STOPPED', task.read_text(encoding='utf-8'))
        self.assertEqual(hashlib.sha256(artifact.read_bytes()).hexdigest(), frozen)
        with artifact.open('ab') as out:
            out.write(REMAINING)

        self.assertEqual(self.verify(), 0)
        self.assertEqual(hashlib.sha256(artifact.read_bytes()[:len(VERIFIED)]).hexdigest(), frozen)
        self.assertEqual(artifact.read_bytes(), VERIFIED + REMAINING)


if __name__ == '__main__':
    unittest.main()

"""Check synthetic terminology changes against the existing Wiki publication gate."""
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
WIKI_SKILL = REPO / '.opencode' / 'skills' / 'llm-wiki-engineering'
sys.path.insert(0, str(WIKI_SKILL / 'scripts'))

from publish_wiki import publish, read_current
from query_wiki import search


class DomainGlossaryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        project = root / 'project'
        shutil.copytree(WIKI_SKILL / 'tests' / 'fixtures' / 'ai_lib', project)
        self.wiki = project / '.thinktank' / 'wiki'
        self.releases = root / 'releases'
        self.receipt = root / 'receipt.json'

    def approve_fixture(self, base):
        receipt = {
            'candidate_id': 'wiki',
            'base_snapshot_id': base,
            'reviewer': 'Independent Demo Verifier',
            'reviewed_at': '2026-11-10T10:00:00+08:00',
            'static_lint_passed': True,
            'semantic_review_passed': True,
            'acl_review_passed': True,
            'regression_passed': True,
        }
        self.receipt.write_text(json.dumps(receipt), encoding='utf-8')

    def current(self):
        return self.releases / 'snapshots' / read_current(self.releases)

    def stage_new_definition(self):
        path = self.wiki / 'claims.json'
        data = json.loads(path.read_text(encoding='utf-8'))
        old = next(claim for claim in data['claims'] if claim['id'] == 'CLM-RAW-FORMAL')
        old.update(lifecycle='superseded', valid_to='2026-11-10')
        data['claims'].append(dict(
            old, id='CLM-RAW-FORMAL-V2', lifecycle='current', valid_to=None,
            valid_from='2026-11-10', supersedes=[old['id']],
            statement='Latest RAW and actual Formal reference are distinct for each IP and corner.',
        ))
        path.write_text(json.dumps(data), encoding='utf-8')
        page = self.wiki / 'pages' / 'raw-formal.md'
        text = page.read_text(encoding='utf-8')
        page.write_text(text + '\nFixture scope label: CornerMeaningV2 (CLM-RAW-FORMAL-V2).\n',
                        encoding='utf-8')

    def test_candidate_visibility_and_approved_history(self):
        self.approve_fixture(base=None)
        first = publish(self.wiki, self.releases, self.receipt, True)['to']
        first_claims = self.current() / 'claims.json'
        old_bytes = first_claims.read_bytes()
        self.stage_new_definition()
        self.assertTrue(search(self.wiki, 'CornerMeaningV2'))

        with self.assertRaisesRegex(ValueError, 'review-file'):
            publish(self.wiki, self.releases, None, True)
        self.assertEqual(read_current(self.releases), first)
        self.assertEqual(search(self.current(), 'CornerMeaningV2'), [])

        self.approve_fixture(base=first)
        second = publish(self.wiki, self.releases, self.receipt, True)['to']
        self.assertNotEqual(second, first)
        self.assertTrue(search(self.current(), 'CornerMeaningV2'))
        self.assertEqual(first_claims.read_bytes(), old_bytes)
        latest = json.loads((self.current() / 'claims.json').read_text(encoding='utf-8'))
        by_id = {claim['id']: claim for claim in latest['claims']}
        self.assertEqual(by_id['CLM-RAW-FORMAL']['lifecycle'], 'superseded')
        self.assertEqual(by_id['CLM-RAW-FORMAL-V2']['supersedes'], ['CLM-RAW-FORMAL'])


if __name__ == '__main__':
    unittest.main()

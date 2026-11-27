import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

SKILL=Path(__file__).resolve().parents[1]
ROOT=Path(__file__).resolve().parents[4]
sys.path.insert(0,str(SKILL/'scripts'))
from scan_sources import scan
from lint_wiki import lint
from query_wiki import search
from publish_wiki import publish, read_current
from evaluate import evaluate

class KnowledgeSkillTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name)
        shutil.copytree(ROOT/'examples/ai_lib',self.root/'ai_lib')
        self.wiki=self.root/'ai_lib/.thinktank/wiki'
        self.source=self.root/'ai_lib/raw'
        self.releases=self.root/'releases'
        self.receipt=self.root/'review.json'
        self.review(base=None)

    def tearDown(self):
        self.temp.cleanup()

    def review(self,base=None):
        r={'candidate_id':'wiki','reviewer':'Independent Demo Verifier','reviewed_at':'2026-11-09T10:00:00+08:00',
           'static_lint_passed':True,'semantic_review_passed':True,'acl_review_passed':True,
           'regression_passed':True,'base_snapshot_id':base}
        self.receipt.write_text(json.dumps(r))

    def test_fixture_lint(self):
        r=lint(self.wiki)
        self.assertEqual(r['summary']['errors'],0)
        self.assertEqual(r['summary']['warnings'],0)
        self.assertEqual(r['summary']['claims'],2)

    def test_lint_unknown_source_and_locator(self):
        p=self.wiki/'claims.json'; d=json.loads(p.read_text())
        d['claims'][0]['evidence']=[{'source_id':'MISSING','relation':'supports'}]
        p.write_text(json.dumps(d))
        codes={v['code'] for v in lint(self.wiki)['issues']}
        self.assertIn('UNKNOWN_SOURCE',codes)
        self.assertIn('MISSING_LOCATOR',codes)

    def test_lint_duplicate_claim(self):
        p=self.wiki/'claims.json'; d=json.loads(p.read_text())
        d['claims'].append(d['claims'][0].copy());p.write_text(json.dumps(d))
        self.assertIn('DUP_CLAIM',{v['code'] for v in lint(self.wiki)['issues']})

    def test_lint_broken_link(self):
        p=self.wiki/'pages/library-check.md';p.write_text(p.read_text()+'\n[Broken](missing.md)\n')
        self.assertIn('BROKEN_LINK',{v['code'] for v in lint(self.wiki)['issues']})

    def test_lint_orphan(self):
        p=self.wiki/'index.md';p.write_text('# index\n')
        self.assertIn('ORPHAN_PAGE',{v['code'] for v in lint(self.wiki)['issues']})

    def test_source_scan_changes(self):
        snap,events=scan(self.source)
        self.assertEqual(len(events['added']),2)
        (_,again)=scan(self.source,snap)
        self.assertEqual(len(again['unchanged']),2)
        (self.source/'parser_notes.md').write_text('modified')
        (self.source/'approved_decision.md').unlink()
        (self.source/'new.md').write_text('new')
        _,changed=scan(self.source,snap)
        self.assertIn('parser_notes.md',changed['modified'])
        self.assertIn('approved_decision.md',changed['removed'])
        self.assertIn('new.md',changed['added'])

    def test_source_hash_mode(self):
        snap,_=scan(self.source,with_hash=True)
        self.assertIn('sha256',next(iter(snap['files'].values())))

    def test_query_lexical(self):
        found=search(self.wiki,'LEF Liberty 检查')
        self.assertTrue(found)
        self.assertEqual(found[0]['page_id'],'PAGE-LIB-CHECK')

    def test_publish_dryrun_no_pointer(self):
        result=publish(self.wiki,self.releases,None,False)
        self.assertEqual(result['mode'],'DRY_RUN')
        self.assertFalse((self.releases/'current.json').exists())

    def test_publish_requires_receipt(self):
        with self.assertRaisesRegex(ValueError,'review-file'):
            publish(self.wiki,self.releases,None,True)

    def test_receipt_must_not_be_template(self):
        r=json.loads(self.receipt.read_text());r['reviewer']='domain-owner-and-verifier-names'
        self.receipt.write_text(json.dumps(r))
        with self.assertRaisesRegex(ValueError,'real reviewer'):
            publish(self.wiki,self.releases,self.receipt,True)

    def test_snapshot_and_rollback(self):
        first=publish(self.wiki,self.releases,self.receipt,True)['to']
        self.assertEqual(read_current(self.releases),first)
        self.assertEqual(lint(self.releases/'snapshots'/first)['summary']['errors'],0)
        self.review(base=first)
        second=publish(self.wiki,self.releases,self.receipt,True)['to']
        self.assertNotEqual(first,second)
        self.review(base=second)
        old=publish(self.wiki,self.releases,self.receipt,True,rollback=first)
        self.assertEqual(old['mode'],'ROLLED_BACK')
        self.assertEqual(read_current(self.releases),first)

    def test_publish_old_base_rejected(self):
        first=publish(self.wiki,self.releases,self.receipt,True)['to']
        with self.assertRaisesRegex(ValueError,'Optimistic concurrency conflict'):
            publish(self.wiki,self.releases,self.receipt,True)
        self.assertEqual(read_current(self.releases),first)

    def test_publish_static_error_does_not_change_pointer(self):
        first=publish(self.wiki,self.releases,self.receipt,True)['to']
        self.review(base=first)
        (self.wiki/'pages/library-check.md').write_text('broken')
        with self.assertRaisesRegex(ValueError,'static lint failed'):
            publish(self.wiki,self.releases,self.receipt,True)
        self.assertEqual(read_current(self.releases),first)

    def test_publish_symlink_rejected(self):
        (self.wiki/'pages/escape.md').symlink_to(self.source/'approved_decision.md')
        with self.assertRaisesRegex(ValueError,'Unsafe symlink'):
            publish(self.wiki,self.releases,None,False)

    def test_evaluate_synthetic_and_missing(self):
        cases=SKILL/'tests/failure-cases.json'
        preds=SKILL/'tests/example-predictions.jsonl'
        r=evaluate(cases,preds)
        self.assertEqual(r['summary']['failed'],0)
        self.assertGreaterEqual(r['summary']['passed_structural'],35)
        subset=self.root/'one.jsonl'
        subset.write_text(preds.read_text().splitlines()[0]+'\n')
        r2=evaluate(cases,subset)
        self.assertGreater(r2['summary']['not_run'],0)


    def test_confirmed_requires_supporting_relation(self):
        p=self.wiki/'claims.json'; d=json.loads(p.read_text())
        d['claims'][0]['evidence'][0]['relation']='contradicts'
        p.write_text(json.dumps(d))
        self.assertIn('NO_SUPPORTING_EVIDENCE',{v['code'] for v in lint(self.wiki)['issues']})

    def test_secondary_source_cannot_confirm(self):
        p=self.wiki/'sources.json'; d=json.loads(p.read_text())
        d['sources'][0]['source_kind']='llm_summary'
        p.write_text(json.dumps(d))
        self.assertIn('SECONDARY_ONLY',{v['code'] for v in lint(self.wiki)['issues']})


    def test_rollback_works_even_if_candidate_invalid(self):
        first=publish(self.wiki,self.releases,self.receipt,True)['to']
        self.review(base=first)
        second=publish(self.wiki,self.releases,self.receipt,True)['to']
        self.review(base=second)
        (self.wiki/'pages/library-check.md').write_text('broken')
        result=publish(self.wiki,self.releases,self.receipt,True,rollback=first)
        self.assertEqual(result['mode'],'ROLLED_BACK')
        self.assertEqual(read_current(self.releases),first)

if __name__=='__main__': unittest.main()


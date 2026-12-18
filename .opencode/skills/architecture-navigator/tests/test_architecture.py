#!/usr/bin/env python3
"""Determinism, edit propagation, error detection, and cross-view integrity."""
import copy
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).parents[1]/'scripts'))
from architecture import load,validate,build,make_db,model_hash,update_element
from patch_model import apply_patch

P=Path(__file__).parents[1]

class ArchitectureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.m=load(P/'examples/ai_lib_architecture.json')
    def test_small_patch_safe_and_atomic_in_memory(self):
        patch={'patch_version':'architecture.patch.v1','operations':[{'op':'set_element','id':'versions','field':'summary','value':'patch test'}]}
        updated,changes,warnings=apply_patch(self.m,patch)
        self.assertEqual(changes,['elements.versions.summary'])
        self.assertNotEqual(updated['elements']['versions']['summary'],self.m['elements']['versions']['summary'])
        self.assertEqual(validate(updated)[0],[])
        broken={'patch_version':'architecture.patch.v1','operations':[{'op':'add_relation','relationship':{'id':'bad-new-edge','scope':'C3','from_id':'invented','to_id':'sources','description':'invalid'}}]}
        with self.assertRaises(ValueError):apply_patch(self.m,broken)
    def test_valid_baseline(self):
        errors,warnings=validate(self.m)
        self.assertFalse(errors,errors)
        self.assertFalse(warnings,warnings)
        self.assertEqual(len(self.m['elements']),105)
        self.assertEqual(len(self.m['views']),16)
    def test_deterministic_html_bytes(self):
        with tempfile.TemporaryDirectory() as p:
            a=build(self.m,Path(p)/'a.html')
            b=build(self.m,Path(p)/'b.html')
            self.assertEqual(a['html_sha256'],b['html_sha256'])
            self.assertEqual((Path(p)/'a.html').read_bytes(),(Path(p)/'b.html').read_bytes())
    def test_text_edit_changes_relevant_diagrams(self):
        before=make_db(self.m)
        edited=update_element(self.m,'versions','name','versions/ · 版本引擎 [修改演示]')
        after=make_db(edited)
        self.assertNotEqual(before['diagrams']['c3'],after['diagrams']['c3'])
        self.assertNotEqual(before['diagrams']['c4_versions'],after['diagrams']['c4_versions'])
        self.assertEqual(before['diagrams']['c1'],after['diagrams']['c1'])
        self.assertIn('版本引擎 [修改演示]',after['diagrams']['c3'])
        with tempfile.TemporaryDirectory() as p:
            f=Path(p)/'edited.html';build(edited,f)
            text=f.read_text(encoding='utf-8')
            self.assertIn('版本引擎 [修改演示]',text)
            self.assertNotIn('__ARCHITECTURE_DATA__',text)
    def test_topology_edit_propagates_only_relevant_svg(self):
        m=copy.deepcopy(self.m)
        m['relationships'].append(dict(id='cluster_runner:versions->reporting:demo',scope='cluster_runner',from_id='versions',to_id='reporting',description='演示新增直接调用',style='dashed'))
        self.assertEqual(validate(m)[0],[])
        a=make_db(self.m)['diagrams'];b=make_db(m)['diagrams']
        changed={k for k in a if a[k]!=b[k]}
        self.assertEqual(changed,{'c3'})
    def test_invalid_unknown_endpoint(self):
        m=copy.deepcopy(self.m)
        m['relationships'][0]['to_id']='invented_node'
        self.assertTrue(any('missing' in x for x in validate(m)[0]))
    def test_invalid_parent_cycle(self):
        m=copy.deepcopy(self.m)
        m['elements']['versions']['parent']='versions'
        e=validate(m)[0]
        self.assertTrue(any('cycle' in x for x in e))
    def test_invalid_c4_boundary_relation(self):
        m=copy.deepcopy(self.m)
        m['relationships'].append(dict(id='C4_versions:new_invalid',scope='C4_versions',from_id='ver_publish',to_id='reporting',description='new dependency'))
        self.assertTrue(any('missing C3 dependency' in x for x in validate(m)[0]))
    def test_invalid_flow_decision(self):
        m=copy.deepcopy(self.m)
        for r in m['relationships']:
            if r['scope']=='flow_raw' and r['from_id']=='f_candidate':r['description']='maybe'
        self.assertTrue(any('decision branches' in x for x in validate(m)[0]))
    def test_verified_requires_evidence(self):
        m=copy.deepcopy(self.m)
        m['elements']['ver_builder']['status']='VERIFIED'
        self.assertTrue(any('VERIFIED without evidence' in x for x in validate(m)[0]))
    def test_model_hash_ignores_object_key_order(self):
        m=copy.deepcopy(self.m)
        m['elements']={k:m['elements'][k] for k in sorted(m['elements'],reverse=True)}
        self.assertEqual(model_hash(m),model_hash(self.m))
    def test_user_content_escapes_html(self):
        edited=update_element(self.m,'versions','summary','<script>alert("unsafe")</script>')
        with tempfile.TemporaryDirectory() as p:
            f=Path(p)/'safe.html';build(edited,f)
            html=f.read_text(encoding='utf-8')
            self.assertNotIn('<script>alert("unsafe")</script>',html)
            self.assertIn('&lt;script&gt;',html)

if __name__=='__main__':unittest.main(verbosity=2)

import unittest,sys,tempfile
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools'))
from goal_loop_v2.opencode_adapter import Adapter
class TestAdapter(unittest.TestCase):
 def setUp(self):
  self.a=Adapter({'workspace':'/tmp','base_url':'http://127.0.0.1:12345','host_contract_verified':True,'usage_mode':'inclusive'})
 def test_gate(self):
  with self.assertRaises(RuntimeError):Adapter({'workspace':'/tmp','base_url':'http://127.0.0.1:12345'})
  with self.assertRaises(ValueError):Adapter({'workspace':'/tmp','base_url':'http://example.com'})
 def test_pages(self):
  self.a.call=lambda path: {'data':[{'id':'b'}],'cursor':{}} if 'cursor=' in path else {'data':[{'id':'a'}],'cursor':{'next':'p'}}
  self.assertEqual([x['id'] for x in self.a.pages('/api/session')],['a','b'])
 def test_tree(self):
  self.a.pages=lambda path,q:[{'id':x} for x in {'a':['b'],'b':['c'],'c':[]}[q['parentID']]]
  self.assertEqual(self.a.tree(['a']),{'a','b','c'})
 def test_usage(self):
  self.a.tree=lambda ids:{'a','b'};self.a.pages=lambda *a:[{'type':'assistant','tokens':{'input':100}}]
  self.assertEqual(self.a.recorded_input(['a']),200)
  self.a.pages=lambda *a:[{'type':'assistant'}];self.assertIsNone(self.a.recorded_input(['a']))
 def test_boundary(self):self.assertFalse(self.a.boundary({},'COMPACT_AT_BOUNDARY'))
if __name__=='__main__':unittest.main()

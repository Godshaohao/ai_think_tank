import unittest,tempfile,json,sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools'))
from goal_loop_v2.controller import Controller
class Fake:
 def __init__(self,root):self.root=root;self.active=False;self.fix=True;self.calls=0;self.usage=0;self.done=True
 def quiescent(self,s):return not self.active
 def recorded_input(self,s):return self.usage
 def context_advice(self,s):return 'CONTINUE'
 def boundary(self,s,a):return True
 def dispatch(self,p):self.calls+=1;return {'chief':'chief','children':['builder'+str(self.calls)],'builders':['builder'+str(self.calls)]}
 def wait(self,r,t):
  if self.fix:(self.root/'ok').touch()
  return 'COMPLETED'
 def completed_builders(self,r):return self.done
class Tests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup); p=Path(self.tmp.name);self.root=p/'work';self.root.mkdir();g=p/'GOAL.md';g.write_text('approved');self.path=p/'contract.json';self.c={'status':'APPROVED','goal_id':'G1','version':1,'goal_file':str(g),'verify_assets':[],'acceptance':[{'id':'AC1','required':True,'kind':'command','argv':[sys.executable,'-c','import pathlib,sys;sys.exit(0 if pathlib.Path("ok").exists() else 1)']}],'budget':{'max_rounds':3,'max_seconds':60,'max_recorded_input':100,'stall_rounds':2,'verify_timeout':5}};self.a=Fake(self.root)
 def runloop(self):self.path.write_text(json.dumps(self.c));return Controller(self.root,self.path,self.a).run()
 def test_pass(self):self.assertEqual(self.runloop(),'PASS');self.assertEqual(self.a.calls,1);self.assertEqual(self.runloop(),'PASS');self.assertEqual(self.a.calls,1)
 def test_final_budget(self):
  orig=self.a.wait
  self.a.wait=lambda r,t:(setattr(self.a,'usage',101),orig(r,t))[1]
  self.assertEqual(self.runloop(),'BUDGET_LIMIT')
  state=json.loads((self.root/'.thinktank/goal-runtime/state.json').read_text());self.assertEqual(state['functional_status'],'PASS');self.assertEqual(state['budget_status'],'EXCEEDED')
 def test_stall(self):self.a.fix=False;self.assertEqual(self.runloop(),'STALLED');self.assertEqual(self.a.calls,2)
 def test_unknown_usage(self):self.a.usage=None;self.assertEqual(self.runloop(),'BLOCKED');self.assertEqual(self.a.calls,0)
 def test_budget(self):self.a.usage=100;self.assertEqual(self.runloop(),'BUDGET_LIMIT')
 def test_active(self):self.a.active=True;self.assertEqual(self.runloop(),'BLOCKED')
 def test_no_builder(self):self.a.done=False;self.assertEqual(self.runloop(),'BLOCKED')
 def test_human(self):self.c['acceptance'].append({'id':'H','required':True,'kind':'human'});self.assertEqual(self.runloop(),'USER_REVIEW')
 def test_round_limit(self):self.a.fix=False;self.c['budget']['max_rounds']=1;self.assertEqual(self.runloop(),'BUDGET_LIMIT')
 def test_ambiguous(self):self.path.write_text(json.dumps(self.c));c=Controller(self.root,self.path,self.a);c.s={'fingerprints':c.fp,'round':0};c.save('DISPATCHING');self.assertEqual(c.run(),'RECONCILE_REQUIRED');self.assertEqual(self.a.calls,0)
 def test_tamper(self):orig=self.a.wait;self.a.wait=lambda r,t:(Path(self.c['goal_file']).write_text('changed'),orig(r,t))[1];self.assertEqual(self.runloop(),'BLOCKED')
if __name__=='__main__':unittest.main()

import sys,pathlib,tempfile,unittest,subprocess,json
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/'tools'))
from runtime_guard import actions,preview,decision
class Guard(unittest.TestCase):
 def test_thresholds(self):
  for n,w in [(None,'UNKNOWN_CHECKPOINT_AT_BOUNDARY'),(63999,'CONTINUE'),(64000,'WARN'),(100000,'CHECKPOINT'),(128000,'COMPACT_OR_HANDOFF')]:self.assertEqual(decision(n,0),w)
 def test_independent(self):
  a=actions(128000,2);self.assertEqual(a['context_action'],'COMPACT_OR_HANDOFF');self.assertEqual(a['retry_action'],'CHANGE_STRATEGY');self.assertFalse(a['allow_continue'])
 def test_negative(self):
  with self.assertRaises(ValueError):actions(-1,0)
 def test_preview(self):
  with tempfile.TemporaryDirectory() as d:
   p=pathlib.Path(d)/'log';p.write_text('中\n'*20000+'ERROR END');r=preview(p);self.assertTrue(r['truncated']);self.assertIn('ERROR END',r['preview'])
 def test_run(self):
  with tempfile.TemporaryDirectory() as d:
   p=pathlib.Path(d)/'log';cmd=[sys.executable,str(pathlib.Path(__file__).resolve().parents[1]/'tools/runtime_guard.py'),'run','--log',str(p),'--',sys.executable,'-c','print("\\n"*41046);raise SystemExit(7)'];r=subprocess.run(cmd,capture_output=True);self.assertEqual(r.returncode,7);self.assertLessEqual(len(r.stdout),4096);self.assertEqual(json.loads(r.stdout)['exit_code'],7);self.assertNotEqual(subprocess.run(cmd,capture_output=True).returncode,0)
 def test_timeout(self):
  with tempfile.TemporaryDirectory() as d:
   r=subprocess.run([sys.executable,str(pathlib.Path(__file__).resolve().parents[1]/'tools/runtime_guard.py'),'run','--log',d+'/log','--timeout','0.1','--',sys.executable,'-c','import time;time.sleep(5)'],capture_output=True);self.assertEqual(r.returncode,124);self.assertTrue(json.loads(r.stdout)['timed_out'])
if __name__=='__main__':unittest.main()

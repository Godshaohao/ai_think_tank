import sys, pathlib, tempfile, unittest, subprocess, json
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/'tools'))
from runtime_guard import decision,preview
class Guard(unittest.TestCase):
 def test_thresholds(self):
  for n,w in [(None,'UNKNOWN_CHECKPOINT_AT_BOUNDARY'),(31999,'CONTINUE'),(32000,'WARN'),(48000,'CHECKPOINT'),(64000,'COMPACT_OR_HANDOFF')]:self.assertEqual(decision(n,0),w)
 def test_failure(self):
  self.assertEqual(decision(1000,2),'CHANGE_STRATEGY');self.assertEqual(decision(100000,3),'STOP')
 def test_long_line(self):
  with tempfile.TemporaryDirectory() as d:
   p=pathlib.Path(d)/'html';p.write_bytes(b'x'*41046);r=preview(p);self.assertEqual(len(r['preview']),4096);self.assertTrue(r['truncated']);self.assertEqual(p.stat().st_size,41046)
 def test_run(self):
  with tempfile.TemporaryDirectory() as d:
   p=pathlib.Path(d)/'log';cmd=[sys.executable,str(pathlib.Path(__file__).resolve().parents[1]/'tools/runtime_guard.py'),'run','--log',str(p),'--',sys.executable,'-c','print("x"*41046);raise SystemExit(7)'];r=subprocess.run(cmd,capture_output=True,text=True);self.assertEqual(r.returncode,7);self.assertEqual(json.loads(r.stdout)['exit_code'],7);self.assertGreater(p.stat().st_size,4096);self.assertNotEqual(subprocess.run(cmd,capture_output=True).returncode,0)
if __name__=='__main__':unittest.main()

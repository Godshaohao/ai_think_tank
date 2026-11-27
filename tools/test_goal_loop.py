#!/usr/bin/env python3
"""Offline mock tests: no OpenCode model or external network is used."""
from __future__ import annotations
import json
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent


def setup(tmp: Path, mock_behavior: str, rounds: int=3):
    ws=tmp/'workspace'; ws.mkdir()
    protected=tmp/'contract_assets'; protected.mkdir()
    goal=protected/'GOAL.md'; goal.write_text('Goal: fake marker must be present\n',encoding='utf-8')
    verifier=protected/'verify.py'; verifier.write_text(
        "import pathlib,sys\n"
        "p=pathlib.Path('ready.txt')\n"
        "sys.exit(0 if p.is_file() and p.read_text().strip() == 'ok' else 1)\n",encoding='utf-8')
    mock=tmp/'fake-opencode';mock.write_text('#!'+sys.executable+'\n'+mock_behavior,encoding='utf-8'); mock.chmod(0o755)
    contract=protected/'contract.json'
    contract.write_text(json.dumps({'status':'APPROVED','goal_file':str(goal),
                                    'verify':[sys.executable,str(verifier)],'verify_assets':[str(verifier)],
                                    'max_rounds':rounds,'timeout_seconds':10}),encoding='utf-8')
    return ws, contract, mock, goal


def run_test(label, behavior, expected, rounds=3):
    with tempfile.TemporaryDirectory() as d:
        ws,contract,mock,goal=setup(Path(d),behavior,rounds)
        v=subprocess.run([sys.executable,str(HERE/'goal_loop.py'),'--workspace',str(ws),'--contract',str(contract),'--opencode-bin',str(mock)],capture_output=True,text=True)
        assert v.returncode==expected,(label,v.stdout,v.stderr)
        status=json.loads((ws/'.thinktank_runs'/'status.json').read_text())['state']
        print(label,'OK (',status,')')
        return status


if __name__=='__main__':
    assert run_test('fail-then-pass',"from pathlib import Path\nPath('ready.txt').write_text('ok')\n",0)=='PASS'
    assert run_test('limit',"from pathlib import Path\nPath('other.txt').write_text('noop')\n",1,rounds=2)=='LIMIT'
    assert run_test('tamper-protection',"from pathlib import Path\np=Path('../contract_assets/GOAL.md')\np.write_text('tampered')\n",2)=='BLOCKED'
    # Simulate a previous Builder completion at iteration 2 and resume with verifier PASS.
    with tempfile.TemporaryDirectory() as d:
        ws, contract, mock, goal = setup(Path(d), 'from pathlib import Path\nPath("ready.txt").write_text("ok")\n', rounds=3)
        ws.joinpath('ready.txt').write_text('ok', encoding='utf-8')
        verifier = contract.parent/'verify.py'
        files=[contract, goal, verifier]
        hashes={str(x):hashlib.sha256(x.read_bytes()).hexdigest() for x in files}
        logdir=ws/'.thinktank_runs'; logdir.mkdir()
        (logdir/'status.json').write_text(json.dumps({'state':'BUILD_DONE','iteration':2,'protected_sha256':hashes}),encoding='utf-8')
        v=subprocess.run([sys.executable,str(HERE/'goal_loop.py'),'--workspace',str(ws),'--contract',str(contract),'--opencode-bin',str(mock)],capture_output=True,text=True)
        assert v.returncode==0 and 'round 2' in v.stdout,(v.stdout,v.stderr)
        assert json.loads((logdir/'status.json').read_text())['iteration']==2
        print('resume-from-checkpoint OK ( PASS )')
    print('ALL OFFLINE GOAL LOOP MOCK TESTS PASSED')

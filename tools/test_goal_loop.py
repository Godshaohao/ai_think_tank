#!/usr/bin/env python3
"""Offline mock tests: no OpenCode model or external network is used."""
from __future__ import annotations
import json
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
BUILDER_EVENT = {
    'type': 'tool_use',
    'part': {'tool': 'task', 'state': {
        'status': 'completed', 'input': {'subagent_type': 'builder'},
        'metadata': {'sessionId': 'ses_mockbuilder'},
    }},
}


def mock_output(decision, builder=True):
    events = [BUILDER_EVENT] if builder else []
    events.append({'type': 'text', 'part': {'text': f'LOOP_DECISION: {decision}'}})
    return ''.join(f'print({json.dumps(event)!r})\n' for event in events)


def setup(tmp: Path, mock_behavior: str, rounds: int=3):
    ws=tmp/'workspace'; ws.mkdir()
    protected=tmp/'contract_assets'; protected.mkdir()
    goal=protected/'GOAL.md'; goal.write_text('Goal: fake marker must be present\n',encoding='utf-8')
    verifier=protected/'verify.py'; verifier.write_text(
        "import pathlib,sys\n"
        "p=pathlib.Path('ready.txt')\n"
        "sys.exit(0 if p.is_file() and p.read_text().strip() == 'ok' else 1)\n",encoding='utf-8')
    mock = tmp/'fake-opencode'
    invocation = "import sys\nassert sys.argv[1:6] == ['run', '--agent', 'chief', '--format', 'json']\n"
    mock.write_text('#!'+sys.executable+'\n'+invocation+mock_behavior, encoding='utf-8')
    mock.chmod(0o755)
    contract=protected/'contract.json'
    contract.write_text(json.dumps({'status':'APPROVED','goal_file':str(goal),
                                    'verify':[sys.executable,str(verifier)],'verify_assets':[str(verifier)],
                                    'max_rounds':rounds,'timeout_seconds':10}),encoding='utf-8')
    return ws, contract, mock, goal


def run_test(label, behavior, expected, rounds=3):
    with tempfile.TemporaryDirectory() as d:
        ws,contract,mock,goal=setup(Path(d),behavior,rounds)
        v=subprocess.run([sys.executable,str(HERE/'goal_loop.py'),'--legacy-v1-loop','--workspace',str(ws),'--contract',str(contract),'--opencode-bin',str(mock)],capture_output=True,text=True)
        assert v.returncode==expected,(label,v.stdout,v.stderr)
        status=json.loads((ws/'.thinktank_runs'/'status.json').read_text())['state']
        print(label,'OK (',status,')')
        return status


if __name__=='__main__':
    with tempfile.TemporaryDirectory() as d:
        ws, contract, _, _ = setup(Path(d), '')
        args = [sys.executable, str(HERE/'goal_loop.py'), '--workspace', str(ws),
                '--contract', str(contract), '--opencode-bin', str(Path(d)/'must-not-run')]
        failed = subprocess.run(args, capture_output=True, text=True)
        assert failed.returncode == 1 and 'return evidence to Chief' in failed.stdout, failed
        ws.joinpath('ready.txt').write_text('ok', encoding='utf-8')
        passed = subprocess.run(args, capture_output=True, text=True)
        assert passed.returncode == 0 and 'PASS (external checks)' in passed.stdout, passed
        log = (ws/'.thinktank_runs'/'verify_manual.log').read_text(encoding='utf-8')
        assert 'exit=1' in log and 'exit=0' in log
        print('verify-once-fail-then-pass OK')
    completed = mock_output('REVERIFY')
    assert run_test('fail-then-pass', "from pathlib import Path\nPath('ready.txt').write_text('ok')\n"+completed, 0) == 'PASS'
    assert run_test('limit', completed, 1, rounds=2) == 'LIMIT'
    assert run_test('no-builder-evidence', mock_output('REVERIFY', builder=False), 2) == 'BLOCKED'
    background = completed.replace(
        '"sessionId": "ses_mockbuilder"', '"sessionId": "ses_mockbuilder", "background": true')
    assert run_test('background-receipt', background, 2) == 'BLOCKED'
    assert run_test('chief-rethink', mock_output('RETHINK', builder=False), 2) == 'RETHINK'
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
        v=subprocess.run([sys.executable,str(HERE/'goal_loop.py'),'--legacy-v1-loop','--workspace',str(ws),'--contract',str(contract),'--opencode-bin',str(mock)],capture_output=True,text=True)
        assert v.returncode==0 and 'round 2' in v.stdout,(v.stdout,v.stderr)
        assert json.loads((logdir/'status.json').read_text())['iteration']==2
        print('resume-from-checkpoint OK ( PASS )')
    print('ALL OFFLINE GOAL LOOP MOCK TESTS PASSED')

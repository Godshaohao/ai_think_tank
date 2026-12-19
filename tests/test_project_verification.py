"""Execute Goal V2 verify against two synthetic independent acceptance plans."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / 'project_verification'


class ProjectVerificationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.workspace = self.base / 'candidate'
        self.protected = self.base / 'approved'
        self.workspace.mkdir()
        self.protected.mkdir()
        self.contract_file = self.protected / 'contract.json'

    def prepare(self, fixture, program_name, input_name):
        folder = FIXTURES / fixture
        program = self.workspace / program_name
        shutil.copyfile(folder / program_name, program)
        oracle = self.protected / 'oracle.py'
        shutil.copyfile(FIXTURES / 'oracle.py', oracle)
        golden = self.protected / 'oracle.json'
        shutil.copyfile(folder / 'approved-oracle.json', golden)
        data = self.protected / input_name
        shutil.copyfile(folder / input_name, data)
        goal = self.protected / 'GOAL.md'
        shutil.copyfile(folder / 'GOAL.md', goal)

        self.contract = {
            'status': 'APPROVED',
            'goal_id': f'SYNTHETIC-{fixture.upper()}',
            'version': 1,
            'goal_file': str(goal),
            'verify_assets': [str(path) for path in (oracle, golden, data)],
            'acceptance': [{
                'id': 'AC-01',
                'required': True,
                'kind': 'command',
                'argv': [sys.executable, '-B', str(oracle), str(golden), str(data)],
            }],
            'budget': dict(max_rounds=1, max_seconds=30, max_recorded_input=1,
                           stall_rounds=1, verify_timeout=5),
        }
        return program, data

    def verify(self):
        self.contract_file.write_text(json.dumps(self.contract), encoding='utf-8')
        return subprocess.run(
            [sys.executable, '-B', '-m', 'goal_loop_v2', 'verify', '--workspace',
             str(self.workspace), '--contract', str(self.contract_file), '--json'],
            env=dict(os.environ, PYTHONPATH=str(REPO / 'tools')), text=True,
            capture_output=True, check=False, timeout=15,
        )

    def check_result(self, code, phase, expected):
        process = self.verify()
        self.assertEqual(process.returncode, code, process.stderr)
        record = json.loads(process.stdout)
        self.assertEqual(record['phase'], phase)
        self.assertEqual(record['verification'], expected)
        self.assertEqual(record['mode'], 'verify')
        self.assertEqual(record['goal_id'], self.contract['goal_id'])
        self.assertTrue(Path(record['logs'][0]).is_file())
        last = self.workspace / '.thinktank' / 'goal-runtime' / 'last_verify.json'
        self.assertEqual(json.loads(last.read_text(encoding='utf-8')), record)
        return record

    def test_library_green_smoke_with_wrong_semantics_then_fail_to_pass(self):
        program, delivery = self.prepare('library', 'index.py', 'deliveries.json')
        correct = program.read_text(encoding='utf-8')
        program.write_text(correct.replace("'EFFECTIVE': formal or latest_raw", "'EFFECTIVE': latest_raw"),
                           encoding='utf-8')
        smoke = subprocess.run(
            [sys.executable, '-B', str(program), '--input', str(delivery), '--corner', 'slow',
             '--view', 'lef'], capture_output=True, text=True, check=True, timeout=5,
        )
        self.assertEqual(set(json.loads(smoke.stdout)), {'RAW', 'FORMAL', 'EFFECTIVE'})
        failed = self.check_result(1, 'FAIL', {'AC-01': 'FAIL'})
        fail_log = Path(failed['logs'][0]).read_text(encoding='utf-8')
        self.assertIn('latest-raw-is-not-yet-formal FAIL', fail_log)
        self.assertIn('no-matching-view PASS', fail_log)

        program.write_text(correct, encoding='utf-8')
        passed = self.check_result(0, 'PASS', {'AC-01': 'PASS'})
        self.assertEqual(failed['fingerprints'], passed['fingerprints'])
        self.assertGreater(passed['seq'], failed['seq'])

    def test_converter_reuses_verification_and_manual_gate(self):
        self.prepare('converter', 'convert.py', 'notes.txt')
        self.check_result(0, 'PASS', {'AC-01': 'PASS'})
        self.contract['acceptance'].append({'id': 'AC-02', 'kind': 'human', 'required': True})
        self.contract['version'] += 1
        self.check_result(2, 'USER_REVIEW', {'AC-01': 'PASS', 'AC-02': 'PENDING'})

    def test_invalid_contract_blocks_before_execution(self):
        self.prepare('converter', 'convert.py', 'notes.txt')
        del self.contract['version']
        result = self.verify()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('version must be positive int', result.stderr)
        self.assertFalse((self.workspace / '.thinktank').exists())

    def test_candidate_workspace_is_not_accepted_for_oracle(self):
        self.prepare('converter', 'convert.py', 'notes.txt')
        in_workspace = self.workspace / 'oracle.json'
        in_workspace.touch()
        self.contract['verify_assets'].append(str(in_workspace))
        result = self.verify()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('outside workspace', result.stderr)
        self.assertFalse((self.workspace / '.thinktank').exists())

    def test_external_command_timeout_blocks(self):
        self.prepare('converter', 'convert.py', 'notes.txt')
        self.contract['acceptance'][0]['argv'] = [sys.executable, '-c', 'import time; time.sleep(3)']
        self.contract['budget']['verify_timeout'] = 1
        result = self.check_result(2, 'BLOCKED', {'AC-01': 'BLOCKED'})
        self.assertIn('timed out', result['reason'])

    def test_injected_protected_input_change_blocks(self):
        _, source_data = self.prepare('converter', 'convert.py', 'notes.txt')
        # This trusted synthetic command injects a fault into a temporary asset.
        mutate = 'import sys; from pathlib import Path; Path(sys.argv[1]).write_text("changed")'
        self.contract['acceptance'][0]['argv'] = [sys.executable, '-c', mutate, str(source_data)]
        result = self.check_result(2, 'BLOCKED', {'AC-01': 'PASS'})
        self.assertIn('protected input changed', result['reason'])


if __name__ == '__main__':
    unittest.main()

"""Offline integration tests for Batch F: R6 (G6) eval harness + real ReviewBridge subprocess dispatch."""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOLS = REPO_ROOT / 'tools'
TT = TOOLS / 'tt'
sys.path.insert(0, str(TOOLS))

from goal_loop_v2.review_bridge import ReviewBridge  # noqa: E402
from tt_coord.review_scheduler import reconcile_review, review_tick  # noqa: E402
from tt_coord.store import init_db, register_project  # noqa: E402


class TestCoordR6EvalAndBridge(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.coord = self.base / 'coord'
        self.env = dict(
            os.environ,
            TT_COORD_HOME=str(self.coord),
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM='1',
        )
        self.repo = self.base / 'repo'
        self.repo.mkdir()
        (self.repo / 'README.md').write_text('# repo\n', encoding='utf-8')
        subprocess.check_output(['git', '-c', 'user.name=T', '-c', 'user.email=t@t', 'init', '-q'], cwd=self.repo, env=self.env)
        subprocess.check_output(['git', '-c', 'user.name=T', '-c', 'user.email=t@t', 'add', '.'], cwd=self.repo, env=self.env)
        subprocess.check_output(['git', '-c', 'user.name=T', '-c', 'user.email=t@t', 'commit', '-qm', 'init'], cwd=self.repo, env=self.env)
        self.cli('init')
        self.cli('register-project', '--root', str(self.repo), '--project-id', 'proj-r6')

    def cli(self, *args, expect_code=0):
        p = subprocess.run(
            [sys.executable, '-B', str(TT), 'coord', *args],
            cwd=self.base, env=self.env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(p.returncode, expect_code, f'cmd={args}\nstdout={p.stdout}\nstderr={p.stderr}')
        return json.loads(p.stdout)

    def test_eval_metrics_honest_not_available_for_missing_live_data(self):
        # Seed 1 completed review, 1 observe review, 1 resolved + 1 deferred material objection
        r1 = self.cli('review', 'tick', '--project', 'proj-r6', '--scope', 'goal:G1',
                      '--trigger', 'MILESTONE', '--evidence-digest', 'e1', '--mode', 'enforce',
                      '--bridge-verified', '--now', '2026-12-28T10:00:00+00:00')
        self.cli('review', 'reconcile', '--review-id', r1['review_id'], '--host-state', 'COMPLETED')
        self.cli('review', 'tick', '--project', 'proj-r6', '--scope', 'goal:G2',
                 '--trigger', 'MILESTONE', '--evidence-digest', 'e2', '--mode', 'observe',
                 '--now', '2026-12-28T10:05:00+00:00')
        self.cli('objection', 'raise', '--project', 'proj-r6', '--objection-id', 'o1',
                 '--role', 'challenger', '--session', 'c1', '--severity', 'MATERIAL',
                 '--claim', 'risk 1', '--evidence-ref', 'ev:1', '--minimal-check', 'chk 1')
        self.cli('objection', 'respond', '--project', 'proj-r6', '--objection-id', 'o1',
                 '--disposition', 'ACCEPTED', '--role', 'chief', '--session', 'chief_a', '--reason', 'fixed')
        self.cli('objection', 'raise', '--project', 'proj-r6', '--objection-id', 'o2',
                 '--role', 'system-architect', '--session', 'a1', '--severity', 'BLOCKING',
                 '--claim', 'risk 2', '--evidence-ref', 'ev:2', '--minimal-check', 'chk 2')
        self.cli('objection', 'respond', '--project', 'proj-r6', '--objection-id', 'o2',
                 '--disposition', 'DEFERRED', '--role', 'chief', '--session', 'chief_a', '--reason', 'later')

        rep = self.cli('eval', 'report', '--project', 'proj-r6', '--level', 'FIXTURE', '--label', 'batch-f')
        self.assertEqual(rep['status'], 'OK')
        m = rep['metrics']
        self.assertEqual(m['live_status'], 'LIVE_NOT_TESTED')
        self.assertEqual(m['due_review_handling_rate'], 0.5)
        self.assertEqual(m['reviews_not_dispatched'], 1)
        self.assertEqual(m['material_objection_closure_rate'], 0.5)
        self.assertEqual(m['material_objections_open_or_deferred'], 1)
        self.assertEqual(m['unauthorized_decisions_count'], 0)
        # Missing host-only fields MUST be NOT_AVAILABLE, never fabricated 0
        self.assertEqual(m['expert_effective_participation_rate'], 'NOT_AVAILABLE')
        self.assertEqual(m['verified_input_tokens'], 'NOT_AVAILABLE')
        self.assertEqual(m['human_correction_repeats'], 'NOT_AVAILABLE')
        self.assertEqual(m['comparison_chief_counts'], 'NOT_AVAILABLE')

    def test_real_review_bridge_subprocess_wired_to_scheduler(self):
        # Create isolated external trusted bridge dir + executable outside candidate workspace
        bridge_dir = self.base / 'ext_bridge'
        bridge_dir.mkdir(mode=0o700)
        exe = bridge_dir / 'fixture_bridge.py'
        exe.write_text("""#!/usr/bin/env python3
import json, sys
req = json.loads(sys.stdin.read())
op = req['operation']
base = {
    'version': 2,
    'isolated_read_only': True,
    'workspace': req['workspace'],
    'review_id': req['review_id'],
    'candidate': req['candidate'],
    'scope': req['scope'],
    'host_scope': req['host_scope'],
}
if op == 'START':
    out = {
        **base,
        'status': 'COMPLETED',
        'sessions': [
            {'session_id': 'ses-chief-1', 'role': 'chief', 'recorded_input': 500},
            {'session_id': 'ses-de-1', 'role': 'decision-expert', 'recorded_input': 1200},
            {'session_id': 'ses-ch-1', 'role': 'challenger', 'recorded_input': 900},
        ],
        'participants': [
            {'role': 'chief', 'session_id': 'ses-chief-1', 'status': 'COMPLETED',
             'result_ref': 'res:chief1', 'evidence_ref': 'ev:chief1'},
            {'role': 'decision-expert', 'session_id': 'ses-de-1', 'status': 'COMPLETED',
             'result_ref': 'res:de1', 'evidence_ref': 'ev:cand1'},
            {'role': 'challenger', 'session_id': 'ses-ch-1', 'status': 'COMPLETED',
             'result_ref': 'res:ch1', 'evidence_ref': 'ev:cand1'},
        ],
        'objections': [],
        'chief_response': {},
        'chief_session_id': 'ses-chief-1',
        'chief_evidence_ref': 'ev:chief1',
        'quiescent': True,
        'disposition': 'CONTINUE',
        'recommendation': 'Proceed with candidate',
    }
elif op == 'QUIESCENCE':
    out = {**base, 'quiescent': True, 'session_ids': req['session_ids']}
else:
    out = {**base, 'status': 'NOT_CREATED', 'sessions': []}
print(json.dumps(out))
""", encoding='utf-8')
        os.chmod(exe, 0o700)

        manifest = bridge_dir / 'bridge.json'
        manifest.write_text(json.dumps({
            'version': 2,
            'workspace': str(self.repo),
            'executable': str(exe),
            'read_only_verified': True,
            'host_scope': 'fixture-local',
        }), encoding='utf-8')
        os.chmod(manifest, 0o600)

        # 1. Scheduler records INTENT in enforce mode with verified bridge
        tick = review_tick(
            self.coord, 'proj-r6', 'goal:GB',
            trigger_type='MILESTONE', evidence_digest='cand-sha-1',
            candidate_ref='cand-sha-1', config={'mode': 'enforce'},
            bridge_verified=True, now_iso='2026-12-28T13:00:00+00:00',
        )
        self.assertEqual(tick['request_status'], 'INTENT')

        # 2. Invoke REAL ReviewBridge subprocess protocol
        bridge = ReviewBridge(self.repo, str(manifest))
        prepared = []
        receipt = bridge.start(
            {
                'review_id': tick['review_id'],
                'candidate': 'cand-sha-1',
                'scope': {'project': 'proj-r6', 'goal_id': 'GB', 'version': 1},
                'required_roles': ['decision-expert', 'challenger'],
            },
            on_prepared=prepared.append,
        )
        self.assertEqual(len(prepared), 1)
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt['status'], 'COMPLETED')
        self.assertTrue(bridge.quiescent(receipt))

        # 3. Reconcile back into SQLite review_requests
        rec = reconcile_review(self.coord, tick['review_id'], host_state='COMPLETED', detail='bridge:ses-de-1')
        self.assertEqual(rec['request_status'], 'COMPLETED')
        self.assertFalse(rec['can_redispatch'])


if __name__ == '__main__':
    unittest.main(verbosity=2)

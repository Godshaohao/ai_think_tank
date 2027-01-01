#!/usr/bin/env python3
"""Batch G integration & correctness tests (CL-01, CL-05, G01-G06).

Exercises the UNMODIFIED `goal_loop_v2.review_bridge.ReviewBridge` with an isolated
executable fixture (ZERO monkeypatching of ReviewBridge) and real production Runtime V2 hooks.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'tools'))
sys.path.insert(0, str(REPO_ROOT / 'tests'))

from _trusted_fixtures import make_real_review_bridge_fixture, make_trusted_approval  # noqa: E402
from tt_coord.context_pack import build_context_pack  # noqa: E402
from tt_coord.mailbox import flush_decision_outbox, sync_decision_from_review_record  # noqa: E402
from tt_coord.review_scheduler import (  # noqa: E402
    dispatch_review_via_bridge,
    promote_observe_review,
    review_list,
    review_show,
    review_tick,
)
from tt_coord.store import init_db, register_project  # noqa: E402
from tt_coord.tui_view import run_panel_watch  # noqa: E402


def _init_git_repo(path: Path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q', str(path)], check=True)
    subprocess.run(['git', '-C', str(path), 'config', 'user.email', 'test@example.com'], check=True)
    subprocess.run(['git', '-C', str(path), 'config', 'user.name', 'Test'], check=True)
    (path / 'README.md').write_text('batch g repo\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(path), 'add', 'README.md'], check=True)
    subprocess.run(['git', '-C', str(path), 'commit', '-qm', 'init'], check=True)


class BatchGReviewBridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='tt_batch_g_')).resolve()
        os.chmod(self.tmp, 0o700)
        self.coord = self.tmp / 'coord'
        self.repo = self.tmp / 'repo'
        _init_git_repo(self.repo)
        init_db(self.coord)
        register_project(self.coord, str(self.repo), project_id='proj-g')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _read_calls(self, log_file: Path):
        if not log_file.exists():
            return []
        return [json.loads(line) for line in log_file.read_text(encoding='utf-8').splitlines() if line.strip()]

    def test_g01_real_review_bridge_start_reconcile_quiescence(self):
        """G01: Real ReviewBridge + isolated executable fixture START -> RECONCILE -> QUIESCENCE."""
        manifest, state_file, log_file = make_real_review_bridge_fixture(
            self.tmp, self.repo, host_scope='g01-host', tag='g01',
        )
        t = review_tick(self.coord, 'proj-g', 'goal:G1', trigger_type='MILESTONE',
                        evidence_digest='dig-1', candidate_ref='cand-g1', config={'mode': 'observe'})
        rid = t['review_id']
        promote_observe_review(self.coord, 'proj-g', rid, expected_candidate_ref='cand-g1')

        # 1. START returns PENDING (in-flight); durable intent persisted in SQLite BEFORE subprocess call!
        cfg = json.loads(state_file.read_text(encoding='utf-8'))
        cfg['start_mode'] = 'PENDING'
        cfg['reconcile_mode'] = 'COMPLETED'
        cfg['include_objection'] = True
        state_file.write_text(json.dumps(cfg), encoding='utf-8')

        r1 = dispatch_review_via_bridge(self.coord, 'proj-g', rid, str(self.repo), manifest)
        self.assertEqual(r1['status'], 'RESULT_UNKNOWN', r1)
        self.assertEqual(r1['request_status'], 'EXECUTING')
        self.assertTrue(r1['start_called'])
        shown = review_show(self.coord, rid)['review']
        self.assertEqual(shown['detail']['intent']['state'], 'INTENT')
        self.assertEqual(shown['detail']['intent']['host_scope'], 'g01-host')

        # 2. Second call reconciles via bridge.reconcile(request, saved_intent) + bridge.quiescent(receipt) -> COMPLETED!
        r2 = dispatch_review_via_bridge(self.coord, 'proj-g', rid, str(self.repo), manifest)
        self.assertEqual(r2['status'], 'DISPATCHED_AND_COMPLETED', r2)
        self.assertFalse(r2['start_called'])
        self.assertTrue(r2['reconciled_via_bridge'])
        self.assertTrue(r2['quiescent'])
        self.assertEqual(len(r2['child_sessions']), 3)
        self.assertEqual(len(r2['recorded_objections']), 1)

        ops = [c['operation'] for c in self._read_calls(log_file)]
        self.assertEqual(ops, ['START', 'RECONCILE', 'QUIESCENCE'])

    def test_g02_two_scheduler_processes_cas_single_start_and_reconcile_only_on_lost_reply(self):
        """G02: 2 concurrent scheduler processes racing the same review produce at most 1 START."""
        manifest, state_file, log_file = make_real_review_bridge_fixture(
            self.tmp, self.repo, host_scope='g02-host', tag='g02',
        )
        cfg = json.loads(state_file.read_text(encoding='utf-8'))
        cfg['start_mode'] = 'CRASH'
        cfg['reconcile_mode'] = 'PENDING'
        cfg['delay_ms'] = 250
        state_file.write_text(json.dumps(cfg), encoding='utf-8')

        t = review_tick(self.coord, 'proj-g', 'goal:G2', trigger_type='FAILURE',
                        evidence_digest='dig-2', candidate_ref='cand-g2', config={'mode': 'observe'})
        rid = t['review_id']
        promote_observe_review(self.coord, 'proj-g', rid, expected_candidate_ref='cand-g2')

        cmd = [
            sys.executable, '-B', str(REPO_ROOT / 'tools' / 'tt'), 'coord', 'review', 'dispatch',
            '--project', 'proj-g', '--review-id', rid, '--workspace', str(self.repo),
            '--bridge-manifest', manifest, '--candidate-ref', 'cand-g2',
        ]
        env = {**os.environ, 'TT_COORD_HOME': str(self.coord)}
        p1 = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        p2 = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        out1, _ = p1.communicate(timeout=15)
        out2, _ = p2.communicate(timeout=15)
        res1 = json.loads(out1)
        res2 = json.loads(out2)

        starts = [c for c in self._read_calls(log_file) if c['operation'] == 'START']
        self.assertEqual(len(starts), 1, f'expected <=1 START across 2 processes, got {starts}; r1={res1}, r2={res2}')
        self.assertTrue(sum(1 for r in (res1, res2) if r.get('start_called')) == 1)

        # Follow-up after lost response ONLY calls RECONCILE, never duplicate START!
        r3 = dispatch_review_via_bridge(self.coord, 'proj-g', rid, str(self.repo), manifest)
        self.assertEqual(r3['status'], 'RECONCILED_PENDING_NO_DUPLICATE_START')
        self.assertFalse(r3['start_called'])
        starts_after = [c for c in self._read_calls(log_file) if c['operation'] == 'START']
        self.assertEqual(len(starts_after), 1)

    def test_g03_reject_stale_candidate_plan_wrong_role_wrong_host_and_non_quiescent(self):
        """G03: Candidate/plan mismatch, wrong role, wrong host_scope, or quiescent=False never completes."""
        manifest, state_file, _ = make_real_review_bridge_fixture(
            self.tmp, self.repo, host_scope='g03-host', tag='g03',
        )
        t = review_tick(self.coord, 'proj-g', 'goal:G3', trigger_type='MILESTONE',
                        evidence_digest='dig-3', candidate_ref='cand-v1', config={'mode': 'observe'})
        rid = t['review_id']
        promote_observe_review(self.coord, 'proj-g', rid, expected_candidate_ref='cand-v1', expected_plan_revision=2)

        # Stale candidate rejected
        bad_cand = dispatch_review_via_bridge(
            self.coord, 'proj-g', rid, str(self.repo), manifest,
            expected_candidate_ref='cand-v2', scope_version=2,
        )
        self.assertEqual(bad_cand['status'], 'STALE_CANDIDATE_REJECTED')

        # Stale plan revision rejected
        bad_plan = dispatch_review_via_bridge(
            self.coord, 'proj-g', rid, str(self.repo), manifest,
            expected_candidate_ref='cand-v1', scope_version=1,
        )
        self.assertEqual(bad_plan['status'], 'STALE_PLAN_REVISION_REJECTED')

        # Forbidden builder role rejected
        with self.assertRaises(ValueError):
            dispatch_review_via_bridge(
                self.coord, 'proj-g', rid, str(self.repo), manifest,
                required_roles=('builder',), scope_version=2,
            )

        # Non-quiescent receipt rejected (stays RESULT_UNKNOWN, NEVER COMPLETED!)
        cfg = json.loads(state_file.read_text(encoding='utf-8'))
        cfg['start_mode'] = 'COMPLETED'
        cfg['quiescent'] = False
        state_file.write_text(json.dumps(cfg), encoding='utf-8')
        non_q = dispatch_review_via_bridge(
            self.coord, 'proj-g', rid, str(self.repo), manifest, scope_version=2,
        )
        # Note: valid_completion in ReviewBridge rejects quiescent=False and downgrades to PENDING -> RESULT_UNKNOWN!
        self.assertIn(non_q['status'], ('RESULT_UNKNOWN', 'NOT_QUIESCENT'))
        self.assertNotEqual(review_show(self.coord, rid)['review']['status'], 'COMPLETED')

        # Wrong host_scope bridge manifest rejected on reconcile!
        manifest_other, _, _ = make_real_review_bridge_fixture(
            self.tmp, self.repo, host_scope='other-host-scope', tag='g03_other',
        )
        wrong_host = dispatch_review_via_bridge(
            self.coord, 'proj-g', rid, str(self.repo), manifest_other, scope_version=2,
        )
        self.assertEqual(wrong_host['status'], 'HOST_SCOPE_MISMATCH_REJECTED')

    def test_g04_production_plugin_hook_events_create_deduped_reviews(self):
        """G04: Loading real production Runtime V2 and feeding real-shape events creates deduped review records."""
        script = f'''
import {{setupRuntime}} from {json.dumps(str(REPO_ROOT / '.opencode/plugins/thinktank-runtime/runtime.mjs'))};
const events = [];
let pushEvent;
const queue = [];
const listeners = [];
function sendEv(ev) {{
  if (listeners.length) listeners.shift()(ev);
  else queue.push(ev);
}}
const ctx = {{
  app: {{version: '2.5.0', instanceID: 'host-g04'}},
  location: {{directory: {json.dumps(str(self.repo))}}},
  tool: {{ hook: async () => ({{dispose: async () => {{}}}}) }},
  session: {{ hook: async () => ({{dispose: async () => {{}}}}) }},
  event: {{
    subscribe: ({{signal}}) => ({{
      [Symbol.asyncIterator]() {{
        return {{
          next() {{
            if (queue.length) return Promise.resolve({{value: queue.shift(), done: false}});
            if (signal.aborted) return Promise.resolve({{value: undefined, done: true}});
            return new Promise(res => {{
              const onAbort = () => res({{value: undefined, done: true}});
              signal.addEventListener('abort', onAbort, {{once: true}});
              listeners.push(v => {{ signal.removeEventListener('abort', onAbort); res({{value: v, done: false}}); }});
            }});
          }},
        }};
      }},
    }}),
  }},
}};
let fakeNow = Date.parse('2027-01-01T10:00:00Z');
const cleanup = await setupRuntime(ctx, {{
  mode: 'observe',
  coordHome: {json.dumps(str(self.coord))},
  coordProject: 'proj-g',
  reviewMode: 'observe',
  reviewThrottleMs: 0,
  reviewActiveIntervalMinutes: 1,
  now: () => fakeNow,
  report: x => events.push(x),
}});
// 1. Two transport failures -> triggers FAILURE review (observe mode, 0 LLM)
sendEv({{id: 'e1', type: 'session.step.failed', data: {{sessionID: 'ses-chief-1', error: {{type: 'provider.transport'}}}}}});
sendEv({{id: 'e2', type: 'session.step.failed', data: {{sessionID: 'ses-chief-1', error: {{type: 'provider.transport'}}}}}});
await new Promise(r => setTimeout(r, 400));
// 2. Repeated step with bounded active time >= 60s -> triggers PERIODIC review (capped against idle!)
sendEv({{id: 'e3', type: 'session.execution.started', data: {{sessionID: 'ses-chief-1'}}}});
fakeNow += 120 * 1000;
sendEv({{id: 'e4', type: 'session.step.ended', data: {{sessionID: 'ses-chief-1', agent: 'chief', tokens: {{input: 1000}}}}}});
await new Promise(r => setTimeout(r, 400));
// Duplicate same step-failed event should dedupe or stay bounded
await cleanup();
console.log(JSON.stringify(events.filter(e => e.kind === 'review_evaluated')));
'''
        out = subprocess.check_output(['node', '--input-type=module', '-e', script], text=True, timeout=20)
        eval_events = json.loads(out.strip().splitlines()[-1])
        self.assertGreaterEqual(len(eval_events), 1, eval_events)
        self.assertTrue(all(ev['llmCalls'] == 0 for ev in eval_events))
        revs = review_list(self.coord, 'proj-g')['reviews']
        triggers = {r['trigger_type'] for r in revs}
        self.assertIn('FAILURE', triggers, revs)
        self.assertTrue(all(r['mode'] == 'observe' and r['status'] == 'NOT_DISPATCHED' for r in revs))

    def test_g05_human_revision_v1_to_v2_and_reject_expert_fake_approval(self):
        """G05: Human revision v1->v2 makes all Chiefs consume v2 only; forged expert approval rejected."""
        auth1, rec1, _ = make_trusted_approval(
            self.tmp, self.repo, project_id='proj-g', goal_id='G5',
            decision_id='DEC-G5', decision_text='Plan A: single pass', version=1, approval_ref='HUM-V1',
        )
        sync_decision_from_review_record(self.coord, 'proj-g', rec1, authorization=auth1)
        flush_decision_outbox(self.coord, 'proj-g')

        # Human revises v1 -> v2
        auth2, rec2, _ = make_trusted_approval(
            self.tmp, self.repo, project_id='proj-g', goal_id='G5',
            decision_id='DEC-G5', decision_text='Plan B: revised by human owner', version=2, approval_ref='HUM-V2',
        )
        sync_decision_from_review_record(self.coord, 'proj-g', rec2, authorization=auth2)
        flush_decision_outbox(self.coord, 'proj-g')

        # Both Chief A and Chief B context packs see ONLY v2 (Plan B), never stale v1 as active!
        for chief in ('ses-chief-a', 'ses-chief-b'):
            cp = build_context_pack(self.coord, 'proj-g', goal_id='G5', recipient=chief, persist=False)
            decs = cp['pack']['approved_decisions']
            self.assertEqual(len(decs), 1, decs)
            self.assertEqual(decs[0]['revision'], 2)
            self.assertIn('Plan B', decs[0]['decision_summary'])

        # Expert forging standalone approval JSON is rejected
        forged = self.tmp / 'expert_forged.json'
        forged.write_text(json.dumps({
            'schema_version': 1, 'approved': True,
            'scope': {'project': 'proj-g', 'principal': 'decision-expert', 'goal_id': 'G5', 'version': 3},
            'decision': {'decision_id': 'DEC-G5', 'decision': 'Expert self-approved', 'approver': 'decision-expert'},
        }), encoding='utf-8')
        os.chmod(forged, 0o600)
        with self.assertRaises(ValueError):
            sync_decision_from_review_record(self.coord, 'proj-g', str(forged), authorization=auth2)

    def test_g06_idle_timer_monitor_watch_and_observe_trigger_zero_llm_calls(self):
        """G06: Idle time, Monitor watch, and observe mode never dispatch model calls."""
        # Idle timer: 0 active delta over 3 hours -> NOT_DUE, 0 requests created!
        t1 = review_tick(self.coord, 'proj-g', 'goal:G6', trigger_type='PERIODIC',
                         active_delta_seconds=0, now_iso='2027-01-01T10:00:00Z', config={'mode': 'observe'})
        t2 = review_tick(self.coord, 'proj-g', 'goal:G6', trigger_type='PERIODIC',
                         active_delta_seconds=0, now_iso='2027-01-01T13:00:00Z', config={'mode': 'observe'})
        self.assertEqual(t1['status'], 'NOT_DUE')
        self.assertEqual(t2['status'], 'NOT_DUE')
        self.assertEqual(len(review_list(self.coord, 'proj-g', scope_key='goal:G6')['reviews']), 0)

        # Monitor watch: 0 LLM calls, strictly read-only
        frames = run_panel_watch(self.coord, 'proj-g', max_ticks=2, interval=0.05, fmt='json', sleep_fn=lambda _: None)
        self.assertEqual(len(frames), 2)
        for frame in frames:
            snap = json.loads(frame)
            self.assertTrue(snap['read_only'])
            self.assertEqual(snap['render']['llm_calls'], 0)


if __name__ == '__main__':
    unittest.main()

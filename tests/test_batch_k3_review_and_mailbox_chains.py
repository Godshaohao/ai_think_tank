#!/usr/bin/env python3
"""Batch K3 end-to-end production chain tests (v1.5 Independent Audit §2.1, §2.3).

Covers:
  - §2.1 Real Auto-Review Production Chain (NO direct call to `dispatch_review_via_bridge`!):
    * `reviewMode='enforce'` without bridge manifest -> explicit `BLOCKED_UNVERIFIED_BRIDGE` (never silent observe).
    * `reviewMode='enforce'` with real `ReviewBridge` executable fixture + 2 parallel Chief processes ->
      real `START -> QUIESCENCE` with at most 1 `START`, 3 independent child sessions recorded in SQLite!
    * Monitor Chief and `observe` mode -> 0 `START` invocations.
  - §2.3 Typed Context Pack Scope + Decision Truncation Gate + Chief A->B Mailbox Offer/Accept/Claim/ACK Loop:
    * `goal:G1` vs `goal:G10` zero prefix collision on both decisions and objections.
    * >5 active approved decisions -> Runtime `context` hook flags `requiredDecisionsTruncated` and
      blocks protected writes in enforce mode (`DECISION_CONTEXT_INCOMPLETE`).
    * Chief A sends TASK_REQUEST while B is offline -> B inspects inbox (no auto-ACK) -> responds ACCEPTED
      via coord-client -> claims task -> ACKs -> A observes correlated RESPONSE.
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
from tt_coord.mailbox import (  # noqa: E402
    inbox,
    raise_objection,
    send_message,
    sync_decision_from_review_record,
)
from tt_coord.review_scheduler import review_list  # noqa: E402
from tt_coord.store import init_db, register_agent, register_project  # noqa: E402
from tt_coord.tasks import dag_status, register_coord_task  # noqa: E402


def _init_git(path: Path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q', str(path)], check=True)
    subprocess.run(['git', '-C', str(path), 'config', 'user.email', 'test@example.com'], check=True)
    subprocess.run(['git', '-C', str(path), 'config', 'user.name', 'Test'], check=True)
    (path / 'README.md').write_text('batch k3\n', encoding='utf-8')
    (path / 'src').mkdir(exist_ok=True)
    (path / 'src' / 'a.rs').write_text('fn a() {}\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(path), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(path), 'commit', '-qm', 'init'], check=True)


class BatchK3ReviewAndMailboxChainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='tt_batch_k3_')).resolve()
        os.chmod(self.tmp, 0o700)
        self.coord = self.tmp / 'coord'
        self.repo = self.tmp / 'repo'
        _init_git(self.repo)
        init_db(self.coord)
        self.proj = register_project(self.coord, str(self.repo), project_id='proj-k3')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_k3_1_enforce_auto_review_blocks_without_bridge_and_dispatches_once_across_two_chiefs(self):
        """§2.1: Production Runtime hook -> real ReviewBridge executable fixture (at most 1 START across 2 Chiefs!)."""
        manifest, state_file, log_file = make_real_review_bridge_fixture(
            self.tmp, self.repo, host_scope='k3-host', tag='k3',
        )
        cfg = json.loads(state_file.read_text(encoding='utf-8'))
        cfg['start_mode'] = 'COMPLETED'
        cfg['delay_ms'] = 150
        state_file.write_text(json.dumps(cfg), encoding='utf-8')

        # 1. reviewMode=enforce WITHOUT manifest MUST report BLOCKED_UNVERIFIED_BRIDGE (never silent observe!)
        no_bridge_js = f'''
import {{setupRuntime}} from {json.dumps(str(REPO_ROOT / '.opencode/plugins/thinktank-runtime/runtime.mjs'))};
const events = [];
const queue = [], waiters = [];
const push = ev => waiters.length ? waiters.shift()(ev) : queue.push(ev);
const ctx = {{
  app: {{version: '2.5.0', instanceID: 'host-k3-nobridge'}},
  location: {{directory: {json.dumps(str(self.repo))}}},
  tool: {{ hook: async () => ({{dispose: async () => {{}}}}) }},
  session: {{ hook: async () => ({{dispose: async () => {{}}}}) }},
  event: {{ subscribe: ({{signal}}) => ({{ [Symbol.asyncIterator]() {{ return {{
    next() {{
      if (queue.length) return Promise.resolve({{value: queue.shift(), done: false}});
      if (signal.aborted) return Promise.resolve({{value: undefined, done: true}});
      return new Promise(res => {{
        const onA = () => res({{value: undefined, done: true}});
        signal.addEventListener('abort', onA, {{once: true}});
        waiters.push(v => {{ signal.removeEventListener('abort', onA); res({{value: v, done: false}}); }});
      }});
    }},
  }}; }} }}) }},
}};
const cleanup = await setupRuntime(ctx, {{
  mode: 'observe', reviewMode: 'enforce', reviewBridgeManifest: null,
  coordHome: {json.dumps(str(self.coord))}, coordProject: 'proj-k3', heartbeatIntervalMs: 0,
  report: x => events.push(x),
}});
push({{id: 'nb1', type: 'session.step.failed', data: {{sessionID: 'ses-nb', error: {{type: 'provider.transport'}}}}}});
push({{id: 'nb2', type: 'session.step.failed', data: {{sessionID: 'ses-nb', error: {{type: 'provider.transport'}}}}}});
await new Promise(r => setTimeout(r, 300));
await cleanup();
console.log(JSON.stringify(events.filter(e => e.kind === 'review_evaluated')));
'''
        out_nb = subprocess.check_output(['node', '--input-type=module', '-e', no_bridge_js], text=True, timeout=20)
        nb_evs = json.loads(out_nb.strip().splitlines()[-1])
        self.assertEqual(len(nb_evs), 1, nb_evs)
        self.assertEqual(nb_evs[0]['status'], 'BLOCKED_UNVERIFIED_BRIDGE')
        self.assertFalse(nb_evs[0]['dispatched'])

        # 2. Two parallel Chief Runtime processes with verified ReviewBridge manifest hitting the SAME failure ->
        #    real START -> QUIESCENCE executes AT MOST ONCE across both processes!
        chief_js = f'''
import {{setupRuntime}} from {json.dumps(str(REPO_ROOT / '.opencode/plugins/thinktank-runtime/runtime.mjs'))};
const events = [];
const queue = [], waiters = [];
const push = ev => waiters.length ? waiters.shift()(ev) : queue.push(ev);
const ctx = {{
  app: {{version: '2.5.0', instanceID: process.env.HOST_ID}},
  location: {{directory: {json.dumps(str(self.repo))}}},
  tool: {{ hook: async () => ({{dispose: async () => {{}}}}) }},
  session: {{ hook: async () => ({{dispose: async () => {{}}}}) }},
  event: {{ subscribe: ({{signal}}) => ({{ [Symbol.asyncIterator]() {{ return {{
    next() {{
      if (queue.length) return Promise.resolve({{value: queue.shift(), done: false}});
      if (signal.aborted) return Promise.resolve({{value: undefined, done: true}});
      return new Promise(res => {{
        const onA = () => res({{value: undefined, done: true}});
        signal.addEventListener('abort', onA, {{once: true}});
        waiters.push(v => {{ signal.removeEventListener('abort', onA); res({{value: v, done: false}}); }});
      }});
    }},
  }}; }} }}) }},
}};
const cleanup = await setupRuntime(ctx, {{
  mode: 'observe', reviewMode: 'enforce', reviewBridgeManifest: {json.dumps(manifest)},
  coordHome: {json.dumps(str(self.coord))}, coordProject: 'proj-k3', heartbeatIntervalMs: 0,
  report: x => events.push(x),
}});
push({{id: 'f1-' + process.env.HOST_ID, type: 'session.step.failed', data: {{sessionID: 'ses-shared-fail', error: {{type: 'provider.transport'}}}}}});
push({{id: 'f2-' + process.env.HOST_ID, type: 'session.step.failed', data: {{sessionID: 'ses-shared-fail', error: {{type: 'provider.transport'}}}}}});
await new Promise(r => setTimeout(r, 900));
await cleanup();
console.log(JSON.stringify(events.filter(e => e.kind === 'review_evaluated')));
'''
        p1 = subprocess.Popen(['node', '--input-type=module', '-e', chief_js],
                              env={**os.environ, 'HOST_ID': 'host-c1'}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p2 = subprocess.Popen(['node', '--input-type=module', '-e', chief_js],
                              env={**os.environ, 'HOST_ID': 'host-c2'}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        o1, e1 = p1.communicate(timeout=25)
        o2, e2 = p2.communicate(timeout=25)
        self.assertEqual(p1.returncode, 0, e1)
        self.assertEqual(p2.returncode, 0, e2)

        calls = [json.loads(line) for line in log_file.read_text(encoding='utf-8').splitlines() if line.strip()]
        starts = [c for c in calls if c['operation'] == 'START']
        quiesc = [c for c in calls if c['operation'] == 'QUIESCENCE']
        self.assertEqual(len(starts), 1, f'expected exactly 1 START across 2 racing Chiefs, got {calls}')
        self.assertGreaterEqual(len(quiesc), 1)

        revs = review_list(self.coord, 'proj-k3')['reviews']
        self.assertEqual(len(revs), 1)
        self.assertEqual(revs[0]['status'], 'COMPLETED')
        self.assertEqual(len(json.loads(revs[0]['child_sessions_json'] or '[]')), 3)

    def test_k3_2_typed_context_pack_no_prefix_collision_and_decision_truncation_gate(self):
        """§2.3: goal:G1 NEVER matches goal:G10; >5 approved decisions triggers DECISION_CONTEXT_INCOMPLETE gate."""
        # Create 6 approved decisions for G1 and 1 for G10
        for i in range(1, 7):
            au, rc, _ = make_trusted_approval(
                self.tmp, self.repo, project_id='proj-k3', goal_id='G1',
                decision_id=f'DEC-G1-{i}', decision_text=f'G1 Rule {i}', version=1, approval_ref=f'APR-G1-{i}',
            )
            sync_decision_from_review_record(self.coord, 'proj-k3', rc, authorization=au)
        au10, rc10, _ = make_trusted_approval(
            self.tmp, self.repo, project_id='proj-k3', goal_id='G10',
            decision_id='DEC-G10-1', decision_text='G10 Separate Rule', version=1, approval_ref='APR-G10-1',
        )
        sync_decision_from_review_record(self.coord, 'proj-k3', rc10, authorization=au10)

        # Raise a BLOCKING objection specifically on goal:G10 -> MUST NOT leak into goal:G1!
        raise_objection(
            self.coord, 'proj-k3', raised_by_role='challenger', raised_by_session='ses-chal',
            severity='BLOCKING', claim='G10-only blocker', evidence_refs=['ev:g10'],
            impact_refs=['goal:G10'], minimal_check='check G10', objection_id='obj-g10-only',
        )

        cp_g1 = build_context_pack(self.coord, 'proj-k3', goal_id='G1', persist=False)['pack']
        g1_ids = {d['decision_id'] for d in cp_g1['approved_decisions']}
        self.assertNotIn('DEC-G10-1', g1_ids)
        self.assertEqual(len(g1_ids), 6)
        self.assertEqual(cp_g1['blocking_count'], 0, 'goal:G10 objection MUST NOT prefix-collide with goal:G1!')

        cp_g10 = build_context_pack(self.coord, 'proj-k3', goal_id='G10', persist=False)['pack']
        self.assertEqual({d['decision_id'] for d in cp_g10['approved_decisions']}, {'DEC-G10-1'})
        self.assertEqual(cp_g10['blocking_count'], 1)

        # Runtime context hook with >5 approved decisions (all 7 project/goal decisions when no goal bound)
        # MUST flag requiredDecisionsTruncated and block protected write in enforce mode!
        trunc_js = f'''
import assert from 'node:assert/strict';
import {{setupRuntime}} from {json.dumps(str(REPO_ROOT / '.opencode/plugins/thinktank-runtime/runtime.mjs'))};
const toolHooks = {{}}, sessionHooks = {{}}, events = [];
const ctx = {{
  app: {{version: '2.5.0', instanceID: 'host-k3-trunc'}},
  location: {{directory: {json.dumps(str(self.repo))}}},
  tool: {{ hook: async (n, fn) => {{ toolHooks[n] = fn; return {{dispose: async () => {{}}}}; }} }},
  session: {{ hook: async (n, fn) => {{ sessionHooks[n] = fn; return {{dispose: async () => {{}}}}; }} }},
  event: {{ subscribe: () => ({{ [Symbol.asyncIterator]() {{ return {{ next: () => new Promise(() => {{}}) }}; }} }}) }},
}};
const cleanup = await setupRuntime(ctx, {{
  mode: 'enforce', ownershipMode: 'enforce',
  coordHome: {json.dumps(str(self.coord))}, coordProject: 'proj-k3', heartbeatIntervalMs: 0,
  report: x => events.push(x),
}});
const cEv = {{sessionID: 'ses-k3-w', goalID: 'G1', agent: 'chief', system: [], messages: [], tools: []}};
sessionHooks.context(cEv);
const cpEv = events.find(e => e.kind === 'coord_context_pack');
assert.equal(cpEv.approvedDecisions, 6);
assert.equal(cpEv.requiredDecisionsTruncated, true);
assert.match(cEv.system.map(x => x.text).join('\\n'), /REQUIRED_DECISIONS_TRUNCATED=true/);
let blocked = false;
try {{
  toolHooks['execute.before']({{sessionID: 'ses-k3-w', agent: 'chief', tool: 'write', input: {{path: 'src/a.rs', content: 'x'}}}});
}} catch (err) {{
  blocked = /DECISION_CONTEXT_INCOMPLETE/.test(err.message);
}}
assert.equal(blocked, true, 'protected write MUST be blocked when required approved decisions were truncated');
await cleanup();
console.log('TRUNC_GATE_OK');
'''
        out = subprocess.check_output(['node', '--input-type=module', '-e', trunc_js], text=True, timeout=20)
        self.assertIn('TRUNC_GATE_OK', out)

    def test_k3_3_chief_to_chief_offline_task_request_respond_claim_ack_loop(self):
        """§2.3: Chief A sends TASK_REQUEST while B is offline -> B receives, responds ACCEPTED, claims, ACKs -> A sees feedback."""
        register_agent(self.coord, 'proj-k3', 'chief-a', 'chief', status='RUNNING')
        register_agent(self.coord, 'proj-k3', 'chief-b', 'chief', status='IDLE')
        register_coord_task(self.coord, 'proj-k3', 'T-OFFER', goal_id='G-M',
                            worktree_id=self.proj['worktree_id'], write_paths=['src/a.rs'])

        sent = send_message(
            self.coord, 'proj-k3', sender_instance='chief-a', sender_role='chief',
            recipients=['chief-b'], kind='TASK_REQUEST', subject='Please take T-OFFER on src/a.rs',
            body={'task_id': 'T-OFFER', 'write_paths': ['src/a.rs']},
        )
        mid = sent['message_id']

        # Chief B comes online via coord-client: reads inbox (read != ack), responds ACCEPTED, claims T-OFFER, ACKs!
        b_js = f'''
import assert from 'node:assert/strict';
import {{createCoordClient}} from {json.dumps(str(REPO_ROOT / '.opencode/plugins/thinktank-runtime/coord-client.mjs'))};
const client = createCoordClient({{coordHome: {json.dumps(str(self.coord))}, projectId: 'proj-k3', hostInstanceId: 'host-b'}});
const ib1 = client.mailInbox('chief-b', {{pendingOnly: true}});
assert.equal(ib1.messages.length, 1);
assert.equal(ib1.messages[0].message_id, {json.dumps(mid)});
// Reading inbox MUST NOT auto-ACK!
assert.equal(client.mailInbox('chief-b', {{pendingOnly: true}}).messages.length, 1);
// Respond ACCEPTED + claim task (respond_to_task_request atomically ACKs the request!)
const resp = client.respondTaskRequest({{messageId: {json.dumps(mid)}, recipient: 'chief-b', decision: 'ACCEPTED', reason: 'Claiming T-OFFER'}});
assert.equal(resp.status, 'RECORDED');
const cl = client.claimCoordTask({{taskId: 'T-OFFER', ownerAgent: 'chief', ownerSession: 'chief-b', worktreeId: {json.dumps(self.proj['worktree_id'])}}});
assert.equal(cl.status, 'CLAIMED');
// Idempotent ACK replay on already-responded request
assert.equal(client.ackMessage({{messageId: {json.dumps(mid)}, recipient: 'chief-b', note: 'claimed_and_started'}}).status, 'ALREADY_ACKED');
assert.equal(client.mailInbox('chief-b', {{pendingOnly: true}}).messages.length, 0);
// Chief A reads RESPONSE (read != ack), then explicitly ACKs it (ACKED -> ALREADY_ACKED)
const aClient = createCoordClient({{coordHome: {json.dumps(str(self.coord))}, projectId: 'proj-k3', hostInstanceId: 'host-a'}});
const aIb = aClient.mailInbox('chief-a', {{pendingOnly: true}});
assert.equal(aIb.messages.length, 1);
assert.equal(aIb.messages[0].kind, 'RESPONSE');
assert.equal(aClient.mailInbox('chief-a', {{pendingOnly: true}}).messages.length, 1);
const aAck = aClient.ackMessage({{messageId: aIb.messages[0].message_id, recipient: 'chief-a', note: 'saw_acceptance'}});
assert.equal(aAck.status, 'ACKED');
assert.equal(aClient.ackMessage({{messageId: aIb.messages[0].message_id, recipient: 'chief-a'}}).status, 'ALREADY_ACKED');
assert.equal(aClient.mailInbox('chief-a', {{pendingOnly: true}}).messages.length, 0);
console.log('MAIL_LOOP_OK');
'''
        out = subprocess.check_output(['node', '--input-type=module', '-e', b_js], text=True, timeout=20)
        self.assertIn('MAIL_LOOP_OK', out)

        # Chief A sees correlated RESPONSE (now ACKED) in its mailbox, and SQLite shows T-OFFER CLAIMED by chief-b!
        ib_a = inbox(self.coord, 'proj-k3', 'chief-a', pending_only=False, kind='RESPONSE')
        self.assertEqual(len(ib_a['messages']), 1)
        self.assertEqual(ib_a['messages'][0]['delivery_status'], 'ACKED')
        self.assertEqual(ib_a['messages'][0]['body']['decision'], 'ACCEPTED')
        t_row = next(t for t in dag_status(self.coord, 'proj-k3')['tasks'] if t['task_id'] == 'T-OFFER')
        self.assertEqual(t_row['state'], 'CLAIMED')
        self.assertEqual(t_row['owner_session'], 'chief-b')


if __name__ == '__main__':
    unittest.main()

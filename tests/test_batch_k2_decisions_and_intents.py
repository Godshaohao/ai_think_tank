#!/usr/bin/env python3
"""Batch K2 regression & cross-process tests (v1.5 Independent Audit V15R-05, V15R-06, §2.2).

Covers:
  - V15R-05: Unified decision projection across `project_decision_ref` and `sync_decision_from_review_record`
    (interleaved project->sync / sync->project, single active APPROVED revision, stale replay rejected,
    revoked/superseded immutability, no arbitrary goal->task relabeling, unverified proposal cannot overwrite).
  - V15R-06: Atomic claim + `write_intents` consistency for empty/whole-worktree (`['*']`) tasks,
    `update_task_scope` upsert, legacy missing intent synthesis in `check_write_conflicts`.
  - §2.2 Live production Runtime V2 claim/guard chain across 2 independent Node processes:
    normal `subagent` dispatch -> SQLite register/claim/intent -> in-scope write allowed ->
    out-of-scope write blocked (`WRITE_OUTSIDE_CLAIMED_SCOPE`) -> second process sees fresh intent
    immediately (zero 200ms cache staleness!) -> unclaimed writer blocked under `requireExplicitClaim` ->
    `session.deleted` releases claim & write intent cleanly!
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

from _trusted_fixtures import make_trusted_approval  # noqa: E402
from tt_coord.context_pack import build_context_pack  # noqa: E402
from tt_coord.mailbox import flush_decision_outbox, sync_decision_from_review_record  # noqa: E402
from tt_coord.store import connect, init_db, register_project  # noqa: E402
from tt_coord.tasks import (  # noqa: E402
    check_write_conflicts,
    claim_coord_task,
    dag_status,
    list_decision_refs,
    project_decision_ref,
    register_coord_task,
    update_task_scope,
)


def _init_git(path: Path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q', str(path)], check=True)
    subprocess.run(['git', '-C', str(path), 'config', 'user.email', 'test@example.com'], check=True)
    subprocess.run(['git', '-C', str(path), 'config', 'user.name', 'Test'], check=True)
    (path / 'README.md').write_text('batch k2\n', encoding='utf-8')
    (path / 'src').mkdir(exist_ok=True)
    (path / 'src' / 'a.rs').write_text('fn a() {}\n', encoding='utf-8')
    (path / 'src' / 'b.rs').write_text('fn b() {}\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(path), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(path), 'commit', '-qm', 'init'], check=True)


class BatchK2DecisionsAndIntentsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='tt_batch_k2_')).resolve()
        os.chmod(self.tmp, 0o700)
        self.coord = self.tmp / 'coord'
        self.repo = self.tmp / 'repo'
        _init_git(self.repo)
        init_db(self.coord)
        self.proj = register_project(self.coord, str(self.repo), project_id='proj-k2')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_v15r05_unified_decision_projection_across_project_and_sync_entries(self):
        """V15R-05: project_decision_ref and sync_decision_from_review_record share ONE atomic revision/supersede path."""
        au1, rc1, _ = make_trusted_approval(
            self.tmp, self.repo, project_id='proj-k2', goal_id='G5',
            decision_id='DEC-K2', decision_text='Plan v1', version=1, approval_ref='APR-1',
        )
        au2, rc2, _ = make_trusted_approval(
            self.tmp, self.repo, project_id='proj-k2', goal_id='G5',
            decision_id='DEC-K2', decision_text='Plan v2', version=2, approval_ref='APR-2',
        )
        au3, rc3, _ = make_trusted_approval(
            self.tmp, self.repo, project_id='proj-k2', goal_id='G5',
            decision_id='DEC-K2', decision_text='Plan v3', version=3, approval_ref='APR-3',
        )

        # 1. Reject arbitrary goal -> task relabeling without real task_id!
        with self.assertRaises(ValueError) as ctx_relab:
            project_decision_ref(
                self.coord, 'proj-k2', decision_id='DEC-K2', scope_level='task', scope_ref='G5',
                revision=1, status='APPROVED', approval_ref='APR-1', supersedes=None,
                content_sha256='0' * 64, authority_path=rc1, authorization=au1, workspace=str(self.repo),
            )
        self.assertIn('SCOPE_RELABEL_REJECTED', str(ctx_relab.exception))

        # 2. Interleaved project(v1) -> project(v2) -> sync(v3)
        project_decision_ref(
            self.coord, 'proj-k2', decision_id='DEC-K2', scope_level='goal', scope_ref='G5',
            revision=1, status='APPROVED', approval_ref='APR-1', supersedes=None,
            content_sha256='0' * 64, authority_path=rc1, authorization=au1, workspace=str(self.repo),
        )
        project_decision_ref(
            self.coord, 'proj-k2', decision_id='DEC-K2', scope_level='goal', scope_ref='G5',
            revision=2, status='APPROVED', approval_ref='APR-2', supersedes=None,
            content_sha256='1' * 64, authority_path=rc2, authorization=au2, workspace=str(self.repo),
        )
        cp_v2 = build_context_pack(self.coord, 'proj-k2', goal_id='G5', persist=False)
        self.assertEqual([d['revision'] for d in cp_v2['pack']['approved_decisions']], [2])

        # Sync v3 supersedes v2 cleanly
        sync_decision_from_review_record(self.coord, 'proj-k2', rc3, authorization=au3)
        flush_decision_outbox(self.coord, 'proj-k2')
        cp_v3 = build_context_pack(self.coord, 'proj-k2', goal_id='G5', persist=False)
        self.assertEqual([d['revision'] for d in cp_v3['pack']['approved_decisions']], [3])

        # 3. Stale replay via project_decision_ref MUST fail!
        with self.assertRaises(ValueError):
            project_decision_ref(
                self.coord, 'proj-k2', decision_id='DEC-K2', scope_level='goal', scope_ref='G5',
                revision=1, status='APPROVED', approval_ref='APR-1', supersedes=None,
                content_sha256='0' * 64, authority_path=rc1, authorization=au1, workspace=str(self.repo),
            )

        # 4. Unverified DRAFT/PROPOSAL MUST NOT overwrite VERIFIED_HUMAN v3!
        with self.assertRaises(ValueError):
            project_decision_ref(
                self.coord, 'proj-k2', decision_id='DEC-K2', scope_level='goal', scope_ref='G5',
                revision=3, status='PROPOSAL', approval_ref=None, supersedes=None,
                content_sha256='f' * 64, authority_path=rc3,
            )

        # 5. Revoked decision cannot be revived back to APPROVED!
        project_decision_ref(
            self.coord, 'proj-k2', decision_id='DEC-K2', scope_level='goal', scope_ref='G5',
            revision=3, status='REVOKED', approval_ref=None, supersedes=None,
            content_sha256='0' * 64, authority_path=rc3,
        )
        with self.assertRaises(ValueError) as ctx_rev:
            sync_decision_from_review_record(self.coord, 'proj-k2', rc3, authorization=au3)
        self.assertIn('REVOKED_OR_SUPERSEDED_DECISION_IMMUTABLE', str(ctx_rev.exception))
        all_decs = list_decision_refs(self.coord, 'proj-k2')['decisions']
        self.assertEqual([d['status'] for d in all_decs], ['REVOKED', 'SUPERSEDED', 'SUPERSEDED'])

    def test_v15r06_atomic_whole_worktree_intent_and_scope_upsert_plus_legacy_synthesis(self):
        """V15R-06: Empty write_paths claim creates ACTIVE ['*'] intent; update_task_scope narrows/upserts atomically."""
        wt = self.proj['worktree_id']
        register_coord_task(self.coord, 'proj-k2', 'T-WHOLE', goal_id='G6', worktree_id=wt, write_paths=[])
        cl = claim_coord_task(self.coord, 'proj-k2', 'T-WHOLE', owner_agent='builder', owner_session='ses-w1', worktree_id=wt)
        self.assertEqual(cl['status'], 'CLAIMED')
        self.assertEqual(cl['effective_intent_paths'], ['*'])

        # Active intent MUST immediately exist with ['*']!
        intents1 = [i for i in check_write_conflicts(self.coord, 'proj-k2')['active_intents'] if i['task_id'] == 'T-WHOLE']
        self.assertEqual(len(intents1), 1)
        self.assertEqual(intents1[0]['paths'], ['*'])

        # Narrowing scope updates the ACTIVE intent atomically!
        upd = update_task_scope(self.coord, 'proj-k2', 'T-WHOLE', owner_epoch=cl['owner_epoch'],
                                owner_session='ses-w1', write_paths=['src/a.rs'])
        self.assertEqual(upd['status'], 'SCOPE_UPDATED')
        intents2 = [i for i in check_write_conflicts(self.coord, 'proj-k2')['active_intents'] if i['task_id'] == 'T-WHOLE']
        self.assertEqual(len(intents2), 1)
        self.assertEqual(intents2[0]['paths'], ['src/a.rs'])

        # Simulate a legacy DB missing the write_intents row -> check_write_conflicts MUST still synthesize it,
        # and update_task_scope MUST upsert it back into write_intents!
        con = connect(self.coord, readonly=False)
        try:
            con.execute("DELETE FROM write_intents WHERE project_id='proj-k2' AND task_id='T-WHOLE'")
            con.commit()
        finally:
            con.close()
        synth = [i for i in check_write_conflicts(self.coord, 'proj-k2')['active_intents'] if i['task_id'] == 'T-WHOLE']
        self.assertEqual(len(synth), 1)
        self.assertTrue(synth[0].get('synthesized_from_active_task'))
        self.assertEqual(synth[0]['paths'], ['src/a.rs'])

        update_task_scope(self.coord, 'proj-k2', 'T-WHOLE', owner_epoch=cl['owner_epoch'],
                          owner_session='ses-w1', write_paths=['src/b.rs'])
        repaired = [i for i in check_write_conflicts(self.coord, 'proj-k2')['active_intents'] if i['task_id'] == 'T-WHOLE']
        self.assertEqual(len(repaired), 1)
        self.assertFalse(repaired[0].get('synthesized_from_active_task', False))
        self.assertEqual(repaired[0]['paths'], ['src/b.rs'])

    def test_k2_live_dispatch_auto_claim_zero_cache_toctou_and_scope_enforcement(self):
        """§2.2 + V15R-06: Normal subagent dispatch -> SQLite claim -> scope guard -> zero-cache 2nd process -> release."""
        script = f'''
import assert from 'node:assert/strict';
import {{spawnSync}} from 'node:child_process';
import {{setupRuntime}} from {json.dumps(str(REPO_ROOT / '.opencode/plugins/thinktank-runtime/runtime.mjs'))};

const toolHooks = {{}};
const queue = [];
const waiters = [];
const pushEv = ev => waiters.length ? waiters.shift()(ev) : queue.push(ev);
const ctx = {{
  app: {{version: '2.5.0', instanceID: 'host-k2-p1'}},
  location: {{directory: {json.dumps(str(self.repo))}}},
  tool: {{ hook: async (n, fn) => {{ toolHooks[n] = fn; return {{dispose: async () => {{}}}}; }} }},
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
              waiters.push(v => {{ signal.removeEventListener('abort', onAbort); res({{value: v, done: false}}); }});
            }});
          }},
        }};
      }},
    }}),
  }},
}};
const events = [];
const cleanup = await setupRuntime(ctx, {{
  mode: 'enforce',
  ownershipMode: 'enforce',
  requireExplicitClaim: true,
  autoCoordClaim: true,
  intentCacheTtlMs: 60000, // huge cache TTL to prove enforce ALWAYS bypasses cache!
  coordHome: {json.dumps(str(self.coord))},
  coordProject: 'proj-k2',
  heartbeatIntervalMs: 0,
  report: x => events.push(x),
}});

// 1. Unclaimed session attempting write in enforce+requireExplicitClaim MUST be blocked!
let unclaimedBlocked = false;
try {{
  toolHooks['execute.before']({{sessionID: 'ses-unclaimed', agent: 'builder', tool: 'write', input: {{path: 'src/a.rs', content: 'x'}}}});
}} catch (err) {{
  unclaimedBlocked = /UNCLAIMED_SHARED_WORKTREE_WRITE/.test(err.message);
}}
assert.equal(unclaimedBlocked, true, 'unclaimed write must be blocked');

// 2. Chief dispatches Builder via normal subagent hook -> auto-registers & claims T-AUTO on src/a.rs!
toolHooks['execute.before']({{
  sessionID: 'ses-chief-1', agent: 'chief', callID: 'call-auto-1', tool: 'subagent',
  input: {{agent: 'builder', task_id: 'T-AUTO', goal_id: 'G-AUTO', write_paths: ['src/a.rs']}},
}});
toolHooks['execute.after']({{
  sessionID: 'ses-chief-1', callID: 'call-auto-1', tool: 'subagent', status: 'completed',
  input: {{agent: 'builder', task_id: 'T-AUTO', goal_id: 'G-AUTO', write_paths: ['src/a.rs']}},
  result: {{metadata: {{sessionID: 'ses-builder-auto'}}}},
}});

// 3. Builder writing INSIDE claimed src/a.rs succeeds; writing OUTSIDE claimed src/b.rs is BLOCKED!
toolHooks['execute.before']({{sessionID: 'ses-builder-auto', agent: 'builder', tool: 'write', input: {{path: 'src/a.rs', content: 'ok'}}}});
let outOfScopeBlocked = false;
try {{
  toolHooks['execute.before']({{sessionID: 'ses-builder-auto', agent: 'builder', tool: 'write', input: {{path: 'src/b.rs', content: 'escape'}}}});
}} catch (err) {{
  outOfScopeBlocked = /WRITE_OUTSIDE_CLAIMED_SCOPE/.test(err.message);
}}
assert.equal(outOfScopeBlocked, true, 'write outside claimed scope must be blocked');

// 4. Independent 2nd process in same worktree IMMEDIATELY sees the newly claimed intent (zero cache staleness)!
const p2 = spawnSync('node', ['--input-type=module', '-e', `
  import {{setupRuntime}} from {json.dumps(str(REPO_ROOT / '.opencode/plugins/thinktank-runtime/runtime.mjs'))};
  const th = {{}};
  const c = await setupRuntime({{
    app: {{version: '2.5.0', instanceID: 'host-k2-p2'}},
    location: {{directory: {json.dumps(str(self.repo))}}},
    tool: {{ hook: async (n, fn) => {{ th[n] = fn; return {{dispose: async () => {{}}}}; }} }},
    session: {{ hook: async () => ({{dispose: async () => {{}}}}) }},
    event: {{ subscribe: () => ({{ [Symbol.asyncIterator]() {{ return {{ next: () => new Promise(() => {{}}) }}; }} }}) }},
  }}, {{
    mode: 'enforce', ownershipMode: 'enforce', intentCacheTtlMs: 60000,
    coordHome: {json.dumps(str(self.coord))}, coordProject: 'proj-k2', heartbeatIntervalMs: 0, report: () => {{}},
  }});
  let errMsg = 'ALLOWED';
  try {{ th['execute.before']({{sessionID: 'ses-other-chief', agent: 'chief', tool: 'write', input: {{path: 'src/a.rs', content: 'clash'}}}}); }}
  catch (e) {{ errMsg = e.message; }}
  await c();
  console.log(errMsg);
`], {{encoding: 'utf8', timeout: 15000}});
assert.equal(p2.status, 0, p2.stderr);
assert.match(p2.stdout, /SHARED_WORKTREE_WRITE_CONFLICT/);

// 5. Builder session.deleted releases SQLite claim back to READY and releases write_intent!
pushEv({{id: 'ev-del-auto', type: 'session.deleted', data: {{sessionID: 'ses-builder-auto'}}}});
await new Promise(r => setTimeout(r, 300));
await cleanup();
console.log(JSON.stringify({{ok: true, claimEvents: events.filter(e => e.kind === 'coord_task_claim')}}));
'''
        out = subprocess.check_output(['node', '--input-type=module', '-e', script], text=True, timeout=30)
        res = json.loads(out.strip().splitlines()[-1])
        self.assertTrue(res['ok'])
        self.assertEqual(
            [e['action'] for e in res['claimEvents']],
            ['pre_claim_before_dispatch', 'claim', 'release_on_delete'],
        )

        # Verify SQLite state: T-AUTO is READY again and has 0 ACTIVE write_intents!
        t_row = next(t for t in dag_status(self.coord, 'proj-k2')['tasks'] if t['task_id'] == 'T-AUTO')
        self.assertEqual(t_row['state'], 'READY')
        self.assertEqual(check_write_conflicts(self.coord, 'proj-k2')['active_intents'], [])


if __name__ == '__main__':
    unittest.main()

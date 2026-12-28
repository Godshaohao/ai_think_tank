import assert from 'node:assert/strict';
import {mkdtempSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {setupRuntime} from '../.opencode/plugins/thinktank-runtime/runtime.mjs';
import {ledger} from '../.opencode/plugins/thinktank-runtime/task-guard.mjs';
import {dispatchLedger} from '../.opencode/plugins/thinktank-runtime/dispatch.mjs';

const root = mkdtempSync(join(tmpdir(), 'tt-owner-hook-'));
const handlers = new Map();
const hook = async (name, callback) => {
  handlers.set(name, callback);
  return {dispose: async () => handlers.delete(name)};
};
const ctx = {
  app: {version: '2.5.0'}, location: {directory: root}, tool: {hook}, session: {hook},
  event: {async *subscribe() {}},
};
let cleanup;
try {
  cleanup = await setupRuntime(ctx, {mode: 'enforce', taskMode: 'enforce', strictOrchestration: true, report: () => {}});
  const stateDir = join(root, '.thinktank', 'runtime-v2');
  const tasks = ledger(stateDir);
  const dispatches = dispatchLedger(stateDir);
  tasks.bind('chief_A', 'coord_A', {agent: 'chief', goalId: 'G'});
  tasks.declareOwner('implementation', {parentSession: 'chief_A', role: 'builder',
    planVersion: 3, dispatchId: 'plan_3', goalId: 'G'});
  const before = event => Promise.resolve().then(() => handlers.get('execute.before')(event));
  const start = {tool: 'subagent', sessionID: 'chief_A', callID: 'host_call', agent: 'chief',
    input: {agent: 'builder'}};
  await before(start);
  assert.equal(dispatches.get('plan_3').state, 'DISPATCHING');

  const chief = (tool, input) => before({sessionID: 'chief_A', agent: 'chief', tool, input});
  await assert.rejects(chief('write', {path: 'src.py', content: 'example'}), /TASK_OWNER/);
  await assert.rejects(chief('edit', {path: 'src.py', newString: 'example'}), /TASK_OWNER/);
  await assert.rejects(chief('apply_patch', {
    patchText: '*** Begin Patch\n*** Add File: src.py\n+example\n*** End Patch',
  }), /TASK_OWNER/);
  await assert.rejects(chief('bash', {command: 'cat > src.py <<EOF\nexample\nEOF'}), /TASK_OWNER/);
  await assert.rejects(chief('shell', {command: 'python3 -c "print(1)"'}), /TASK_OWNER/);
  for (const path of ['GOAL.md', 'PLAN.md', 'DECISIONS.md', 'DISPATCH.md']) {
    await chief('write', {path, content: 'coordination'});
  }
  await chief('read', {path: 'src.py'});
  await chief('bash', {command: 'pwd'});

  await handlers.get('execute.after')({
    ...start, status: 'completed', result: {metadata: {sessionID: 'builder_A'}},
  });
  assert.equal(tasks.status('implementation').owner_session, 'builder_A');
  assert.equal(tasks.status('implementation').plan_version, 3);
  await before({sessionID: 'builder_A', agent: 'builder', tool: 'write',
    input: {path: 'src.py', content: 'owned work'}});
  await assert.rejects(before({...start, callID: 'second', input: {
    agent: 'builder', task_id: 'implementation',
  }}), /DUPLICATE_DISPATCH_BLOCKED|DISPATCH_OWNERSHIP_UNAVAILABLE/);

  tasks.registerSession('builder_B', {parentID: 'chief_B', agent: 'builder'});
  await before({sessionID: 'builder_B', agent: 'builder', tool: 'write',
    input: {path: 'other.py', content: 'independent'}});
  await assert.rejects(chief('write', {path: 'src.py', content: 'still delegated'}), /TASK_OWNER/);

  // Multi-Chief isolation: Chief B (different Goal) can write unrelated files & run cargo check.
  tasks.bind('chief_B', 'coord_B', {agent: 'chief', goalId: 'G_OTHER'});
  await before({sessionID: 'chief_B', agent: 'chief', tool: 'write',
    input: {path: 'other_module.py', content: 'chief B unrelated'}});
  await before({sessionID: 'chief_B', agent: 'chief', tool: 'bash',
    input: {command: 'cargo check -p other --locked'}});

  // Task-scoped parallel dispatch: same Chief A dispatches a SECOND Builder for a distinct explicit task_id
  // (even without callID or pre-declared owner), while duplicate dispatch for 'implementation' stays blocked.
  const parallelStart = {tool: 'subagent', sessionID: 'chief_A', agent: 'chief',
    input: {agent: 'builder', task_id: 'T_PARALLEL_B'}};
  await before(parallelStart);
  await handlers.get('execute.after')({
    ...parallelStart, status: 'completed', result: {metadata: {sessionID: 'builder_A2'}},
  });
  assert.equal(tasks.status('T_PARALLEL_B').owner_session, 'builder_A2');
  await assert.rejects(before({...parallelStart, callID: 'dup_parallel'}),
    /DUPLICATE_DISPATCH_BLOCKED|DISPATCH_OWNERSHIP_UNAVAILABLE/);

  // Concurrent Chief B dispatches its own Builder without conflicting with Chief A.
  const chiefBStart = {tool: 'subagent', sessionID: 'chief_B', agent: 'chief',
    input: {agent: 'builder', task_id: 'T_CHIEF_B'}};
  await before(chiefBStart);
  await handlers.get('execute.after')({
    ...chiefBStart, status: 'completed', result: {metadata: {sessionID: 'builder_B2'}},
  });
  assert.equal(tasks.status('T_CHIEF_B').owner_session, 'builder_B2');
  assert.equal(tasks.status('implementation').owner_session, 'builder_A');

  // --- v1.2 P0-FOLLOWUP regressions (P0C-01..P0C-06) ---
  // P0C-01: Dynamic dispatch without input.goal_id MUST inherit trusted parent Goal G_INHERIT,
  // blocking a restarted Chief on the same Goal from bypassing delegation.
  tasks.bind('chief_C', 'coord_C', {agent: 'chief', goalId: 'G_INHERIT'});
  tasks.bind('chief_C_restart', 'coord_C_restart', {agent: 'chief', goalId: 'G_INHERIT'});
  // P0C-02: Conflicting explicit input.goal_id rejected with zero orphan task/dispatch.
  const beforeCount = dispatches.list().length;
  await assert.rejects(
    before({tool: 'subagent', sessionID: 'chief_C', agent: 'chief',
      input: {agent: 'builder', task_id: 'T_BAD_GOAL', goal_id: 'G_OTHER'}}),
    /GOAL_BINDING_MISMATCH/,
  );
  assert.equal(dispatches.list().length, beforeCount);
  assert.equal(tasks.status('T_BAD_GOAL'), null);

  // P0C-02b: Unbound Chief cannot forge an arbitrary Goal via input.goal_id.
  tasks.bind('chief_unbound', 'coord_unbound', {agent: 'chief'});
  await assert.rejects(
    before({tool: 'subagent', sessionID: 'chief_unbound', agent: 'chief',
      input: {agent: 'builder', task_id: 'T_FORGED', goal_id: 'G_FORGED'}}),
    /GOAL_BINDING_MISMATCH/,
  );
  assert.equal(tasks.status('T_FORGED'), null);

  // P0C-03: Dual in-flight dynamic dispatches (T1 & T2, NOT pre-declared, NO callID) both pass
  // execute.before BEFORE either execute.after returns, then bind cleanly in REVERSE order.
  const inflight1 = {tool: 'subagent', sessionID: 'chief_C', agent: 'chief',
    input: {agent: 'builder', task_id: 'T_INFLIGHT_1'}};
  const inflight2 = {tool: 'subagent', sessionID: 'chief_C', agent: 'chief',
    input: {agent: 'builder', task_id: 'T_INFLIGHT_2'}};
  await before(inflight1);
  await before(inflight2); // Must NOT throw DISPATCH_IDENTITY_AMBIGUOUS!
  assert.equal(tasks.status('T_INFLIGHT_1').goal_id, 'G_INHERIT');
  assert.equal(tasks.status('T_INFLIGHT_2').goal_id, 'G_INHERIT');
  // P0C-01 enforcement: restarted Chief on same Goal G_INHERIT is BLOCKED writing src.py!
  await assert.rejects(
    before({sessionID: 'chief_C_restart', agent: 'chief', tool: 'write',
      input: {path: 'src.py', content: 'bypass'}}),
    /TASK_OWNER_REQUIRED/,
  );
  // P0C-04: Duplicate in-flight task_id blocked; untagged dispatch with 2 pending tasks -> AMBIGUOUS;
  // reusing another Chief's task_id -> TASK_IDENTITY_MISMATCH.
  await assert.rejects(before({...inflight1}), /DUPLICATE_DISPATCH_BLOCKED/);
  await assert.rejects(
    before({tool: 'subagent', sessionID: 'chief_C', agent: 'chief', input: {agent: 'builder'}}),
    /DISPATCH_IDENTITY_AMBIGUOUS/,
  );
  await assert.rejects(
    before({tool: 'subagent', sessionID: 'chief_B', agent: 'chief',
      input: {agent: 'builder', task_id: 'T_INFLIGHT_1'}}),
    /TASK_IDENTITY_MISMATCH/,
  );
  // Reverse-order execute.after receipts bind to exact matching tasks without cross-binding.
  await handlers.get('execute.after')({
    ...inflight2, status: 'completed', result: {metadata: {sessionID: 'builder_C2'}},
  });
  await handlers.get('execute.after')({
    ...inflight1, status: 'completed', result: {metadata: {sessionID: 'builder_C1'}},
  });
  // P0C-05: Duplicate execute.after is a harmless no-op.
  await handlers.get('execute.after')({
    ...inflight1, status: 'completed', result: {metadata: {sessionID: 'builder_WRONG'}},
  });
  assert.equal(tasks.status('T_INFLIGHT_1').owner_session, 'builder_C1');
  assert.equal(tasks.status('T_INFLIGHT_2').owner_session, 'builder_C2');
  const d1 = dispatches.list().find(r => r.task_id === 'T_INFLIGHT_1');
  const d2 = dispatches.list().find(r => r.task_id === 'T_INFLIGHT_2');
  assert.equal(d1.goal_id, 'G_INHERIT');
  assert.equal(d2.goal_id, 'G_INHERIT');

  // P0C-06: Documented current boundary — an unrelated Goal Chief D (no delegated tasks of its own)
  // is currently admitted in the same physical worktree until R3 SHARED_WORKTREE_CONFLICT is implemented
  // (do NOT restore global Chief lock).
  tasks.bind('chief_D', 'coord_D', {agent: 'chief', goalId: 'G_UNRELATED'});
  await before({sessionID: 'chief_D', agent: 'chief', tool: 'edit',
    input: {path: 'src/shared.rs', newString: 'note: parallel writes require isolated worktree before R3'}});

  console.log('PASS: V2 hooks preserve task ownership, goal inheritance, dual in-flight reverse receipts, and multi-Chief isolation');
} finally {
  await cleanup?.();
  rmSync(root, {recursive: true, force: true});
}

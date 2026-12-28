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

  console.log('PASS: V2 hooks preserve task ownership, isolate multi-Chief sessions, allow task-scoped parallel dispatch');
} finally {
  await cleanup?.();
  rmSync(root, {recursive: true, force: true});
}

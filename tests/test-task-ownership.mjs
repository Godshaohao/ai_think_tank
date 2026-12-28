import assert from 'node:assert/strict';
import {createHash, generateKeyPairSync, sign} from 'node:crypto';
import {linkSync, mkdirSync, mkdtempSync, rmSync, symlinkSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {ledger} from '../.opencode/plugins/thinktank-runtime/task-guard.mjs';

const sandbox = mkdtempSync(join(tmpdir(), 'thinktank-owner-'));
const workspace = join(sandbox, 'workspace');
const runtime = join(workspace, '.runtime');
mkdirSync(runtime, {recursive: true, mode: 0o700});
const l = ledger(runtime);
const allow = (session, role, tool, args, other = {}) =>
  !l.checkOwner(session, {role, tool, args, workspace, ...other}).blocked;
const write = (session, role, filePath) => allow(session, role, 'write', {filePath});
const claim = {
  parentSession: 'chief-1', role: 'builder', dispatchId: 'dispatch-1',
  planVersion: 4, goalId: 'goal-1',
  budget: {
    started_at_ms: 1000, max_elapsed_ms: 20000, max_recorded_input: 5000, max_recoveries: 2,
    recorded_input_before_round: 400, recoveries_before_round: 0,
  },
};

try {
  l.bind('chief-1', 'coordination', {agent: 'chief', goalId: 'goal-1'});
  l.bind('chief-same-goal', 'coord-same-goal', {agent: 'chief', goalId: 'goal-1'});
  l.bind('chief-b', 'coord-b', {agent: 'chief', goalId: 'goal-2'});
  l.registerSession('independent', {agent: 'builder', parentID: 'another-parent'});
  l.declareOwner('implementation', claim);
  assert.equal(l.status('implementation').owner_session, null);
  assert.equal(l.status('implementation').plan_version, 4);
  assert.deepEqual(l.status('implementation').owned_budget, claim.budget);
  assert(!write('chief-1', 'chief', 'src.py'));
  // A restarted Chief bound to the SAME delegated Goal must remain blocked from direct impl writes.
  assert(!write('chief-same-goal', 'chief', 'src.py'));
  // An unrelated Chief (distinct Goal or unbound fresh session) MUST NOT be blocked by Chief-1's task.
  assert(write('chief-b', 'chief', 'other.py'));
  assert(allow('chief-b', 'chief', 'bash', {command: 'cargo check -p other --locked'}));
  assert(write('chief-fresh', 'chief', 'unrelated.py'));
  assert(allow('chief-fresh', 'chief', 'bash', {command: 'cargo check -p other --locked'}));
  assert(!write('unknown-fresh', null, 'src.py'));
  assert(allow('chief-1', 'chief', 'subagent', {}));
  assert(allow('chief-1', 'chief', 'read', {filePath: 'src.py'}));
  assert(allow('chief-1', 'chief', 'bash', {command: 'git ls-files'}));
  assert(allow('chief-1', 'chief', 'bash', {command: 'cat src.py'}));
  for (const command of ['python3 code.py', 'node admin.mjs', 'cat << EOF', 'cat src.py > dst.py']) {
    assert(!allow('chief-1', 'chief', 'bash', {command}));
  }
  assert(!allow('chief-1', 'chief', 'custom-write', {}));
  assert(!allow('chief-1', 'chief', 'edit', {filePath: 'src.py'}));
  assert(!allow('chief-1', 'chief', 'apply_patch', {
    patchText: '*** Begin Patch\n*** Update File: src.py\n+example\n*** End Patch',
  }));
  assert(!allow('chief-1', 'chief', 'apply_patch', {
    patchText: '*** Begin Patch\n*** Update File: PLAN.md\n*** Move to: src.py\n*** End Patch',
  }));
  assert(allow('chief-1', 'chief', 'apply_patch', {
    patchText: '*** Begin Patch\n*** Add File: PLAN.md\n+coordinate\n*** End Patch',
  }));
  for (const path of ['GOAL.md', 'PLAN.md', 'DISPATCH.md', 'DECISIONS.md']) {
    assert(write('chief-1', 'chief', path));
  }
  symlinkSync('src.py', join(workspace, 'GOAL.md'));
  writeFileSync(join(workspace, 'src.py'), '# fixture\n');
  linkSync(join(workspace, 'src.py'), join(workspace, 'PLAN.md'));
  assert(!write('chief-1', 'chief', 'GOAL.md'));
  assert(!write('chief-1', 'chief', 'PLAN.md'));
  l.registerSession('old', {agent: 'builder', parentID: 'chief-1'});
  assert(!write('old', 'builder', 'src.py'));
  assert(write('independent', 'builder', 'unrelated.py'));
  assert.throws(() => l.bindOwner('implementation', {...claim, role: 'chief', session: 'chief-1'}));
  l.bindOwner('implementation', {...claim, session: 'old'});
  assert(write('old', 'builder', 'src.py'));
  assert(!write('old', 'chief', 'src.py'));
  assert.throws(() => l.bind('chief-1', 'implementation', {agent: 'chief'}));
  l.check('old', {bytes: 20, allowed: false}, {enforce: true, tool: 'write'});
  const first = l.status('implementation');
  const fence = {oldSession: 'old', role: 'builder', planVersion: 4, recoveryId: 'recover-1'};
  assert.throws(() => l.moveOwner('implementation', {...fence, newSession: 'replacement'}));
  l.fenceForRecovery('implementation', fence);
  assert(!write('old', 'builder', 'src.py'));
  assert(write('independent', 'builder', 'unrelated.py'));
  l.moveOwner('implementation', {...fence, newSession: 'replacement'});
  l.moveOwner('implementation', {...fence, newSession: 'replacement'});
  const moved = l.status('implementation');
  assert.deepEqual(moved.owner_sessions, ['old', 'replacement']);
  for (const key of ['task_id', 'plan_version', 'started', 'rejections', 'total_rejections', 'bytes', 'owned_budget']) {
    assert.deepEqual(moved[key], first[key]);
  }
  assert(!write('old', 'builder', 'src.py'));
  assert(write('replacement', 'builder', 'src.py'));

  const {publicKey, privateKey} = generateKeyPairSync('ed25519');
  const trust = join(sandbox, 'approver.pem');
  const pem = publicKey.export({type: 'spki', format: 'pem'});
  writeFileSync(trust, pem, {mode: 0o600});
  const pinned = createHash('sha256').update(pem).digest('hex');
  const receipt = join(sandbox, 'receipt.json');
  const authorization = {
    version: 1, approval_id: 'approval-1', workspace, task_id: 'implementation',
    old_session: 'replacement', old_role: 'builder', old_plan_version: 4,
    new_session: 'chief-1', new_role: 'chief', new_plan_version: 5, old_writer_stopped: true,
    expires_at: Date.now() + 60_000, paths: ['src.py'],
  };
  function saveReceipt(value, signPayload = value) {
    const payload = JSON.stringify(value);
    const signature = sign(null, Buffer.from(JSON.stringify(signPayload)), privateKey).toString('base64');
    writeFileSync(receipt, JSON.stringify({payload, signature}));
  }
  saveReceipt({...authorization, paths: ['unrelated.py']}, authorization);
  assert.throws(() => l.transferOwner(workspace, receipt, trust, pinned), /signature/);
  saveReceipt({...authorization, old_writer_stopped: false});
  assert.throws(() => l.transferOwner(workspace, receipt, trust, pinned), /unscoped/);
  saveReceipt(authorization);
  assert.throws(() => l.transferOwner(workspace, receipt, trust, '0'.repeat(64)), /fingerprint mismatch/);
  rmSync(join(workspace, 'PLAN.md'));
  l.transferOwner(workspace, receipt, trust, pinned);
  assert.throws(() => l.transferOwner(workspace, receipt, trust, pinned), /changed/);
  assert(write('chief-1', 'chief', 'src.py'));
  assert(!write('chief-1', 'chief', 'unrelated.py'));
  assert(!write('replacement', 'builder', 'src.py'));
  assert(write('independent', 'builder', 'unrelated.py'));
  assert.equal(l.status('implementation').plan_version, 5);
  assert.equal(l.status('implementation').total_rejections, first.total_rejections);
  l.approve('implementation', 6, 'operator replan');
  assert(!write('chief-1', 'chief', 'src.py'));
  console.log('PASS: pending delegation, owner fence/recovery, Chief tool boundary, independent Builder, signed scoped transfer');
} finally {
  rmSync(sandbox, {recursive: true, force: true});
}

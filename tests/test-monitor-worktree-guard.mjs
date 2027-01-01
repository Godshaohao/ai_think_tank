// Offline tests for Batch A5 (shared-worktree conflict) + Batch C1/C2 (Monitor Chief strict read-only guard).
import assert from 'node:assert/strict';
import {mkdtempSync, mkdirSync, realpathSync, rmSync, symlinkSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {setupRuntime, resolveRuntimeStatePath} from '../.opencode/plugins/thinktank-runtime/runtime.mjs';
import {assessMonitorMode, assessSharedWorktreeConflict} from '../.opencode/plugins/thinktank-runtime/ownership.mjs';

const base = mkdtempSync(join(tmpdir(), 'tt-monitor-wt-'));
const ws = join(base, 'repo');
const stateHome = join(base, 'state');
mkdirSync(join(ws, 'src'), {recursive: true});
mkdirSync(stateHome, {mode: 0o700});
writeFileSync(join(ws, 'src', 'lib.rs'), 'pub fn a() {}\n');
writeFileSync(join(ws, 'src', 'other.rs'), 'pub fn b() {}\n');
symlinkSync('/etc/passwd', join(ws, 'src', 'escape.rs'));

try {
  // 1. A1: resolveRuntimeStatePath aligns deterministically with projectId & worktreeId
  const rtDir = resolveRuntimeStatePath(ws, {stateHome, projectId: 'proj-a', worktreeId: 'wt-1'});
  assert.equal(rtDir, join(realpathSync(stateHome), 'projects', 'proj-a', 'worktrees', 'wt-1'));

  // 2. A5: Same-worktree canonical path conflict vs disjoint vs different worktree vs symlink escape vs uncontrolled shell
  const intents = [{
    status: 'ACTIVE', worktree_id: 'wt-1', task_id: 'T1',
    owner_agent: 'chief-a', owner_session: 'ses-a', paths: ['src/lib.rs'],
  }];
  const cOverlap = assessSharedWorktreeConflict('write', {filePath: 'src/lib.rs', content: 'x'}, ws, {
    session: 'ses-b', worktreeId: 'wt-1', activeIntents: intents,
  });
  assert.equal(cOverlap.blocked, true);
  assert.equal(cOverlap.code, 'SHARED_WORKTREE_WRITE_CONFLICT');
  assert.ok(cOverlap.resolutionOptions.includes('use_separate_worktree'));

  const cDisjoint = assessSharedWorktreeConflict('write', {filePath: 'src/other.rs', content: 'x'}, ws, {
    session: 'ses-b', worktreeId: 'wt-1', activeIntents: intents,
  });
  assert.equal(cDisjoint.blocked, false);

  const cOtherWt = assessSharedWorktreeConflict('write', {filePath: 'src/lib.rs', content: 'x'}, ws, {
    session: 'ses-b', worktreeId: 'wt-2', activeIntents: intents,
  });
  assert.equal(cOtherWt, null);

  const cSymlink = assessSharedWorktreeConflict('write', {filePath: 'src/escape.rs', content: 'x'}, ws, {
    session: 'ses-b', worktreeId: 'wt-1', activeIntents: intents,
  });
  assert.equal(cSymlink.blocked, true);
  assert.equal(cSymlink.code, 'UNSAFE_WRITE_PATH');

  const cShell = assessSharedWorktreeConflict('bash', {command: 'echo hi > src/lib.rs'}, ws, {
    session: 'ses-b', worktreeId: 'wt-1', activeIntents: intents,
  });
  assert.equal(cShell.blocked, true);
  assert.equal(cShell.code, 'SHARED_WORKTREE_SHELL_UNCONTROLLED');

  const cReadShell = assessSharedWorktreeConflict('bash', {command: 'git status'}, ws, {
    session: 'ses-b', worktreeId: 'wt-1', activeIntents: intents,
  });
  assert.equal(cReadShell, null);

  // 3. C1/C2: Monitor Chief strict read-only runtime enforcement
  assert.equal(assessMonitorMode('read', {filePath: 'src/lib.rs'}, {chiefMode: 'monitor'}).allowed, true);
  assert.equal(assessMonitorMode('coord_panel_snapshot', {}, {chiefMode: 'monitor'}).allowed, true);
  assert.equal(assessMonitorMode('write', {filePath: 'src/lib.rs'}, {chiefMode: 'monitor'}).allowed, false);
  assert.equal(assessMonitorMode('subagent', {agent: 'builder'}, {chiefMode: 'monitor'}).allowed, false);
  assert.equal(assessMonitorMode('coord_send', {recipients: ['chief-a']}, {chiefMode: 'monitor'}).allowed, false);
  assert.equal(assessMonitorMode('coord_ack', {message_id: 'm1'}, {chiefMode: 'monitor'}).allowed, false);
  assert.equal(assessMonitorMode('bash', {command: 'rm -rf /tmp/x'}, {chiefMode: 'monitor'}).allowed, false);
  assert.equal(assessMonitorMode('bash', {command: 'python3 -B tools/tt panel --project proj-a --json'}, {chiefMode: 'monitor'}).allowed, true);

  // 4. End-to-end setupRuntime with chiefMode: 'monitor' blocks write/subagent/coord_ack even if prompt tries to spoof role
  const handlers = new Map();
  const events = [];
  const hook = async (name, cb) => {
    handlers.set(name, cb);
    return {dispose: async () => handlers.delete(name)};
  };
  const ctx = {
    app: {version: '2.5.0'},
    location: {directory: ws},
    tool: {hook},
    session: {hook},
    event: {async *subscribe({signal}) { await new Promise(r => signal?.addEventListener('abort', r, {once: true})); }},
  };
  const cleanup = await setupRuntime(ctx, {
    mode: 'enforce',
    chiefMode: 'monitor',
    ownershipMode: 'enforce',
    coordProject: 'proj-a',
    worktreeId: 'wt-1',
    report: ev => events.push(ev),
    persistEvents: false,
  });
  const before = handlers.get('execute.before');
  // Read allowed
  before({sessionID: 'mon-1', agent: 'chief', tool: 'read', input: {filePath: 'src/lib.rs'}});
  // Write, dispatch, and mutating MCP blocked!
  assert.throws(() => before({sessionID: 'mon-1', agent: 'chief', tool: 'write', input: {filePath: 'src/lib.rs', content: 'bad'}}), /MONITOR_READONLY_VIOLATION/);
  assert.throws(() => before({sessionID: 'mon-1', agent: 'chief', tool: 'subagent', input: {agent: 'builder'}}), /MONITOR_READONLY_VIOLATION/);
  assert.throws(() => before({sessionID: 'mon-1', agent: 'chief', tool: 'coord_ack', input: {message_id: 'm1'}}), /MONITOR_READONLY_VIOLATION/);
  const loaded = events.find(e => e.kind === 'loaded');
  assert.equal(loaded.chiefMode, 'monitor');
  assert.equal(loaded.worktreeId, 'wt-1');
  await cleanup();
  console.log('PASS: Batch A5 shared-worktree conflict + Monitor Chief strict read-only runtime guard');
} finally {
  rmSync(base, {recursive: true, force: true});
}

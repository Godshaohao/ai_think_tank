// v1.6.3 Batch D & E: Deterministic Builder admission gate, pre-claim write protection & DSML protocol safety (ADMIT-01..04, TRANS-01)
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {chmodSync, mkdtempSync, mkdirSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {dirname, join, resolve} from 'node:path';
import {fileURLToPath} from 'node:url';
import {setupRuntime} from '../.opencode/plugins/thinktank-runtime/runtime.mjs';

const REPO = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const TT = join(REPO, 'tools', 'tt');
const tmp = mkdtempSync(join(tmpdir(), 'tt-v163-admit-'));
chmodSync(tmp, 0o700);

function tt(args, env) {
  return JSON.parse(execFileSync('python3', ['-B', TT, ...args], {
    env: {...process.env, ...env},
    encoding: 'utf8',
    timeout: 15000,
  }));
}

function makeFakeHost(dir, hostId = 'host-admit') {
  const toolHooks = {};
  const sessionHooks = {};
  const ctx = {
    app: {version: '2.5.0', instanceID: hostId},
    location: {directory: dir},
    tool: {hook: async (n, fn) => { toolHooks[n] = fn; return {dispose: async () => {}}; }},
    session: {hook: async (n, fn) => { sessionHooks[n] = fn; return {dispose: async () => {}}; }},
    event: {subscribe: () => ({[Symbol.asyncIterator]() { return {next: () => new Promise(() => {})}; }})},
  };
  return {ctx, toolHooks, sessionHooks};
}

function activatePolicy(tmpDir, repo, coordHome, projectId, wtId, {policyId, rev, autonomy}) {
  const pdir = join(tmpDir, `pol-${policyId}-${rev}`);
  mkdirSync(pdir, {recursive: true, mode: 0o700});
  chmodSync(pdir, 0o700);
  const auth = join(pdir, 'auth.json');
  writeFileSync(auth, JSON.stringify({
    schema_version: 1, workspace: repo,
    scope: {project: projectId, principal: 'op', goal_id: null, version: 1},
    allow_project_drilldown: true, permissions: ['minutes', 'decision', 'policy', 'read'],
    records_dir: pdir, approval_dir: pdir, policy_dir: pdir, approvers: ['human-owner'],
  }));
  chmodSync(auth, 0o600);
  const pfile = join(pdir, 'pol.json');
  writeFileSync(pfile, JSON.stringify({
    schema_version: 1, policy_id: policyId, policy_revision: rev, project_id: projectId,
    approver: 'human-owner', autonomy, risk_appetite: 'balanced',
    architecture: {priority: 'balanced', scope_preferences: []},
    authority: {
      allowed_roles: ['chief', 'decision-expert'],
      delegated_decisions: ['in_scope_technical_design'],
      allowed_scope: {goal_ids: ['G1'], worktree_ids: [wtId]},
      reserved_actions: [], valid_until: '2029-01-01T00:00:00Z',
    },
  }));
  chmodSync(pfile, 0o600);
  tt(['coord', 'policy', 'activate', '--project', projectId, '--policy-file', pfile, '--authorization', auth, '--workspace', repo],
    {TT_COORD_HOME: coordHome});
  return {auth, pdir};
}

try {
  const coordHome = join(tmp, 'coord');
  const repo = join(tmp, 'repo');
  mkdirSync(repo, {recursive: true});
  execFileSync('git', ['init', '-q', repo]);
  execFileSync('git', ['-C', repo, 'config', 'user.email', 't@example.com']);
  execFileSync('git', ['-C', repo, 'config', 'user.name', 'Test']);
  writeFileSync(join(repo, 'src.py'), 'x = 1\n');
  execFileSync('git', ['-C', repo, 'add', '.']);
  execFileSync('git', ['-C', repo, 'commit', '-qm', 'init']);

  const env = {TT_COORD_HOME: coordHome};
  tt(['coord', 'init'], env);
  const proj = tt(['coord', 'register-project', '--root', repo, '--project-id', 'proj-adm'], env);
  const wt = proj.worktree_id;

  // ADMIT-01: Consultative policy without human approval -> DE allowed, Builder BLOCKED without orphan claims!
  activatePolicy(tmp, repo, coordHome, 'proj-adm', wt, {policyId: 'pol-cons', rev: 1, autonomy: 'consultative'});

  const host = makeFakeHost(repo);
  const events = [];
  const cleanup = await setupRuntime(host.ctx, {
    mode: 'enforce',
    ownershipMode: 'enforce',
    dispatchGuardMode: 'observe',
    autoCoordClaim: true,
    coordHome,
    coordProject: 'proj-adm',
    heartbeatIntervalMs: 0,
    heartbeatMinGapMs: 0,
    eventIngestThrottleMs: 0,
    transportEnv: {},
    transportOverrides: {enabled: false},
    report: x => events.push(x),
  });

  host.sessionHooks.context({
    sessionID: 'ses-chief-adm', agent: 'chief', turnID: 't1',
    system: [], messages: [], tools: [{name: 'read'}, {name: 'subagent'}, {name: 'shell'}],
  });

  // Read-only DE dispatch is ALLOWED under consultative
  assert.doesNotThrow(() => {
    host.toolHooks['execute.before']({
      sessionID: 'ses-chief-adm', agent: 'chief', turnID: 't1', callID: 'c-de',
      tool: 'subagent', input: {agent: 'decision-expert', task_id: 'T-DE-CONS'},
    });
  }, 'Read-only decision-expert must remain allowed under consultative');

  // Builder dispatch is BLOCKED under consultative with ZERO orphan coord_tasks created!
  assert.throws(
    () => host.toolHooks['execute.before']({
      sessionID: 'ses-chief-adm', agent: 'chief', turnID: 't1', callID: 'c-bld-cons',
      tool: 'subagent', input: {agent: 'builder', task_id: 'T-BLD-ORPHAN', write_paths: ['src.py']},
    }),
    /CONSULTATIVE_IMPLEMENTATION_UNAPPROVED/,
  );
  const dagAfterCons = tt(['coord', 'coord-task', 'dag', '--project', 'proj-adm'], env);
  assert.ok(!dagAfterCons.tasks.some(t => t.task_id === 'T-BLD-ORPHAN'), 'Rejected Builder must NOT leave orphan coord_task');

  // Switch to autonomous policy
  activatePolicy(tmp, repo, coordHome, 'proj-adm', wt, {policyId: 'pol-auto', rev: 2, autonomy: 'autonomous'});

  // ADMIT-02: L2 Builder dispatch WITHOUT verified decision -> BLOCKED (DECISION_REQUIRED_BEFORE_BUILD)
  assert.throws(
    () => host.toolHooks['execute.before']({
      sessionID: 'ses-chief-adm', agent: 'chief', turnID: 't1', callID: 'c-bld-l2',
      tool: 'subagent', input: {agent: 'builder', task_id: 'T-BLD-L2', review_level: 'L2', write_paths: ['src.py']},
    }),
    /DECISION_REQUIRED_BEFORE_BUILD/,
  );

  // ADMIT-03: Simple authorized L0/L1 Builder dispatch under autonomous -> ADMITTED immediately (fast path!)
  assert.doesNotThrow(() => {
    host.toolHooks['execute.before']({
      sessionID: 'ses-chief-adm', agent: 'chief', turnID: 't1', callID: 'c-bld-l1',
      tool: 'subagent', input: {agent: 'builder', task_id: 'T-BLD-L1', review_level: 'L1', write_paths: ['src.py']},
    });
  }, 'Authorized L1 fast-path Builder dispatch must succeed without forcing DE');

  // ADMIT-04: Pre-claim happened on execute.before! Another session trying to claim/dispatch overlapping src.py in same worktree is BLOCKED immediately!
  host.sessionHooks.context({
    sessionID: 'ses-chief-peer', agent: 'chief', turnID: 't2',
    system: [], messages: [], tools: [{name: 'read'}, {name: 'subagent'}, {name: 'shell'}],
  });
  assert.throws(
    () => host.toolHooks['execute.before']({
      sessionID: 'ses-chief-peer', agent: 'chief', turnID: 't2', callID: 'c-bld-conflict',
      tool: 'subagent', input: {agent: 'builder', task_id: 'T-BLD-PEER', review_level: 'L1', write_paths: ['src.py']},
    }),
    /SHARED_WORKTREE_CONFLICT/,
    'Pre-claim before dispatch must block overlapping write_paths in same worktree immediately',
  );

  // Verify builder_admission telemetry emitted accurately
  const admEvs = events.filter(e => e.kind === 'builder_admission');
  assert.ok(admEvs.some(e => e.code === 'CONSULTATIVE_IMPLEMENTATION_UNAPPROVED' && e.status === 'REJECTED'));
  assert.ok(admEvs.some(e => e.code === 'DECISION_REQUIRED_BEFORE_BUILD' && e.status === 'REJECTED'));
  assert.ok(admEvs.some(e => e.code === 'ADMITTED' && e.status === 'ADMITTED'));

  // TRANS-01: Protocol error retry hook (attempt=2 is retry #1 under attempt_base=2) must NOT trigger network retry multiplication
  const retryEv = {
    sessionID: 'ses-chief-adm',
    attempt: 2,
    error: {type: 'protocol', message: 'TOOL_PROTOCOL_MISMATCH: bare DSML text'},
    decision: {retry: true},
  };
  await host.sessionHooks.retry?.(retryEv);
  assert.equal(retryEv.decision?.retry, false, 'Protocol error must never trigger blind network retry');

  await cleanup();
  console.log('test-v163-batch-de-admission-transport PASS (ADMIT-01..04, TRANS-01)');
} finally {
  rmSync(tmp, {recursive: true, force: true});
}

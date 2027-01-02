// v1.6.1 Production Closure — Batch C (Identity Turn-Scoped Role, Conflict Sync & Restart Recovery) + Batch F (Runtime 3-Axis Policy Injection)
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {chmodSync, mkdtempSync, mkdirSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {dirname, join, resolve} from 'node:path';
import {fileURLToPath} from 'node:url';
import {createIdentityResolver} from '../.opencode/plugins/thinktank-runtime/identity-resolver.mjs';
import {setupRuntime} from '../.opencode/plugins/thinktank-runtime/runtime.mjs';

const REPO = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const TT = join(REPO, 'tools', 'tt');
const tmp = mkdtempSync(join(tmpdir(), 'tt-v161-id-'));
chmodSync(tmp, 0o700);

function tt(args, env) {
  return JSON.parse(execFileSync('python3', ['-B', TT, ...args], {
    env: {...process.env, ...env},
    encoding: 'utf8',
    timeout: 10000,
  }));
}

function initGit(dir) {
  mkdirSync(dir, {recursive: true});
  execFileSync('git', ['init', '-q', dir]);
  execFileSync('git', ['-C', dir, 'config', 'user.email', 'test@example.com']);
  execFileSync('git', ['-C', dir, 'config', 'user.name', 'Test']);
  writeFileSync(join(dir, 'README.md'), 'v1.6.1 identity\n');
  execFileSync('git', ['-C', dir, 'add', '.']);
  execFileSync('git', ['-C', dir, 'commit', '-qm', 'init']);
}

function makeFakeHost(dir, hostId = 'host-161-1') {
  const toolHooks = {};
  const sessionHooks = {};
  const queue = [];
  const waiters = [];
  const pushEvent = ev => {
    if (waiters.length) waiters.shift()(ev);
    else queue.push(ev);
  };
  const ctx = {
    app: {version: '2.5.0', instanceID: hostId},
    location: {directory: dir},
    tool: {hook: async (n, fn) => { toolHooks[n] = fn; return {dispose: async () => {}}; }},
    session: {hook: async (n, fn) => { sessionHooks[n] = fn; return {dispose: async () => {}}; }},
    event: {
      subscribe: ({signal}) => ({
        [Symbol.asyncIterator]() {
          return {
            next() {
              if (queue.length) return Promise.resolve({value: queue.shift(), done: false});
              if (signal.aborted) return Promise.resolve({value: undefined, done: true});
              return new Promise(res => {
                const onAbort = () => res({value: undefined, done: true});
                signal.addEventListener('abort', onAbort, {once: true});
                waiters.push(v => { signal.removeEventListener('abort', onAbort); res({value: v, done: false}); });
              });
            },
          };
        },
      }),
    },
  };
  return {ctx, toolHooks, sessionHooks, pushEvent};
}

try {
  // 1. Unit counterexamples on Identity Resolver (all 3 previously reproduced P0 bugs!)
  const r = createIdentityResolver({hostInstanceId: 'h-unit'});
  const cUnreg = r.checkToolBoundary('ses-never-seen', 'subagent', {requireVerified: true});
  assert.equal(cUnreg.allowed, false, 'C1: unregistered session MUST be blocked when requireVerified=true');
  assert.equal(cUnreg.code, 'IDENTITY_ROLE_UNVERIFIED');
  assert.equal(r.checkToolBoundary('ses-never-seen', 'read', {requireVerified: true}).allowed, true,
    'C1: read-only diagnostics remain allowed for unregistered session');

  // Turn 1 VERIFIED chief -> close turn -> Turn 2 starts with NO agent -> MUST NOT inherit chief!
  r.observe('ses-a', {rawAgent: 'chief', source: 'session.context', turnKey: 't1'});
  assert.equal(r.checkToolBoundary('ses-a', 'subagent', {requireVerified: true}).allowed, true);
  r.markTurnClosed('ses-a');
  r.observe('ses-a', {rawAgent: null, source: 'session.prompt', turnKey: 't2'});
  const cInherit = r.checkToolBoundary('ses-a', 'subagent', {requireVerified: true});
  assert.equal(cInherit.allowed, false, 'C2: unverified new turn MUST NOT inherit previous turn chief permissions');
  assert.equal(cInherit.code, 'IDENTITY_ROLE_UNVERIFIED');
  assert.equal(cInherit.lastVerifiedRole, 'chief');

  // Switch to builder on t2 -> close t2 -> late event from closed t1 ('chief') MUST BE IGNORED!
  r.observe('ses-a', {rawAgent: 'builder', source: 'session.context', turnKey: 't2'});
  assert.equal(r.get('ses-a').role, 'builder');
  r.markTurnClosed('ses-a');
  const lateRes = r.observe('ses-a', {rawAgent: 'chief', source: 'session.context', turnKey: 't1'});
  assert.equal(lateRes.ignored, true, 'C3: late event from closed turn t1 MUST be ignored');
  assert.equal(lateRes.reason, 'stale_closed_turn');
  assert.equal(r.get('ses-a').lastVerifiedRole, 'builder', 'C3: late t1 event MUST NOT revert builder back to chief');

  // 2. End-to-end Runtime + SQLite integration:
  //    - Unverified session blocked in enforced coord runtime
  //    - CONFLICT synced to SQLite (NOT left as stale VERIFIED!)
  //    - Process restart recovery from role_revision=5 in SQLite (no STALE_ROLE_REVISION deadlock!)
  //    - 3-axis active_policy injected into session.context system prompt!
  const coordHome = join(tmp, 'coord');
  const ws = join(tmp, 'ws');
  initGit(ws);
  const env = {TT_COORD_HOME: coordHome};
  tt(['coord', 'init'], env);
  const regProj = tt(['coord', 'register-project', '--root', ws, '--project-id', 'proj-id'], env);

  // Activate a 3-axis policy to verify Batch F injection into Runtime session.context!
  const pdir = join(tmp, 'pol');
  mkdirSync(pdir, {recursive: true, mode: 0o700});
  chmodSync(pdir, 0o700);
  const authPath = join(pdir, 'auth.json');
  writeFileSync(authPath, JSON.stringify({
    schema_version: 1,
    workspace: ws,
    scope: {project: 'proj-id', principal: 'op', goal_id: null, version: 1},
    allow_project_drilldown: true,
    permissions: ['minutes', 'decision', 'policy', 'read'],
    records_dir: pdir,
    approval_dir: pdir,
    policy_dir: pdir,
    approvers: ['human-owner'],
  }));
  chmodSync(authPath, 0o600);
  const polPath = join(pdir, 'pol.json');
  writeFileSync(polPath, JSON.stringify({
    schema_version: 1,
    policy_id: 'pol-rt',
    policy_revision: 1,
    project_id: 'proj-id',
    approver: 'human-owner',
    autonomy: 'autonomous',
    risk_appetite: 'conservative',
    architecture: {priority: 'performance', scope_preferences: []},
    authority: {
      allowed_roles: ['chief', 'decision-expert'],
      delegated_decisions: ['in_scope_technical_design'],
      allowed_scope: {goal_ids: ['G1'], worktree_ids: [regProj.worktree_id]},
      reserved_actions: [],
      valid_until: '2029-01-01T00:00:00Z',
    },
  }));
  chmodSync(polPath, 0o600);
  tt(['coord', 'policy', 'activate', '--project', 'proj-id', '--policy-file', polPath, '--authorization', authPath, '--workspace', ws], env);

  // Pre-seed a historical session at role_revision=5 (EXITED) to simulate OpenCode restart!
  tt(['coord', 'agent', 'register', '--project', 'proj-id', '--instance-id', 'ses-restart-5',
    '--role', 'chief', '--role-revision', '5', '--role-status', 'VERIFIED',
    '--host-instance-id', 'host-old', '--status', 'EXITED'], env);

  const host = makeFakeHost(ws, 'host-161-restarted');
  const events = [];
  const cleanup = await setupRuntime(host.ctx, {
    mode: 'enforce',
    ownershipMode: 'enforce',
    coordHome,
    coordProject: 'proj-id',
    heartbeatIntervalMs: 0,
    heartbeatMinGapMs: 0,
    eventIngestThrottleMs: 0,
    transportEnv: {},
    transportOverrides: {enabled: false},
    report: x => events.push(x),
  });

  // C4: Unregistered session in enforced coord runtime MUST be rejected on role-sensitive tool!
  assert.throws(
    () => host.toolHooks['execute.before']({sessionID: 'ses-unreg-rt', tool: 'subagent', input: {agent: 'builder'}}),
    /IDENTITY_ROLE_UNVERIFIED/,
    'C4: runtime enforce+coord MUST block unregistered session on subagent',
  );

  // C5: Same-turn conflict MUST sync role_status='CONFLICT' into SQLite!
  host.sessionHooks.context({
    sessionID: 'ses-conf-sync',
    agent: 'chief',
    turnID: 'tc-1',
    system: [],
    messages: [],
    tools: [],
  });
  assert.throws(
    () => host.toolHooks['execute.before']({
      sessionID: 'ses-conf-sync',
      agent: 'builder',
      turnID: 'tc-1',
      tool: 'subagent',
      input: {agent: 'builder'},
    }),
    /IDENTITY_ROLE_CONFLICT/,
  );
  const agListConf = tt(['coord', 'agent', 'list', '--project', 'proj-id'], env);
  const confRow = agListConf.agents.find(a => a.agent_instance_id === 'ses-conf-sync');
  assert.equal(confRow?.role_status, 'CONFLICT', `C5: SQLite must persist CONFLICT (got ${JSON.stringify(confRow)})`);

  // C6: Restart recovery of ses-restart-5 (SQLite role_revision=5 -> new process starts fresh -> hydrates & reconnects with epoch=2, rev>=5!)
  const sysArr = [];
  host.sessionHooks.context({
    sessionID: 'ses-restart-5',
    agent: 'chief',
    turnID: 'tr-1',
    system: sysArr,
    messages: [],
    tools: [],
  });
  const agListRestart = tt(['coord', 'agent', 'list', '--project', 'proj-id'], env);
  const rRow = agListRestart.agents.find(a => a.agent_instance_id === 'ses-restart-5');
  assert.equal(rRow?.role, 'chief');
  assert.equal(rRow?.role_status, 'VERIFIED');
  assert.ok(rRow?.role_revision >= 5, `C6: restarted session must keep monotonic role_revision >= 5 (got ${rRow?.role_revision})`);
  assert.ok(rRow?.activation_epoch >= 2, `C6: restarted session must bump activation_epoch >= 2 (got ${rRow?.activation_epoch})`);

  // F: Context Pack system injection MUST include active_policy 3 axes + behavioral gates!
  const coordNote = sysArr.map(x => x?.text || '').join('\n');
  assert.match(coordNote, /active_policy=pol-rt@r1\(autonomy=autonomous,risk=conservative,arch_priority=performance/,
    `Batch F: session.context must inject all 3 policy axes into system note; got: ${coordNote}`);
  assert.match(coordNote, /evidence_gate=REQUIRE_BENCHMARK_OR_BUILD_EVIDENCE/);

  await cleanup();
  console.log('test-v161-identity-closure PASS (Batch C counterexamples + conflict SQLite sync + restart recovery + Batch F system injection)');
} finally {
  rmSync(tmp, {recursive: true, force: true});
}

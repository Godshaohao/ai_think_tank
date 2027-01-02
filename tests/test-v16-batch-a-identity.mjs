// v1.6 Batch A (ID-01..04, ID-10) — Trusted Identity & Role Resolver tests:
// - ID-01: OpenCode 2.5.0 real sequence prompt(agent=null) -> context(agent='chief') upgrades PENDING/UNKNOWN -> VERIFIED chief (registered_chiefs=1)
// - ID-02: Canonical 14-agent roster parity + auxiliary title/summary/compaction requests NEVER overwrite execution role
// - ID-03: Authoritative source conflict in same turn marks CONFLICT, preserves provenance, blocks role-sensitive privileges
// - ID-04: Monotonic role_revision, late empty prompt / stale event cannot downgrade, explicit switch bumps role_revision
// - ID-10: UNKNOWN / CONFLICT allows read-only diagnostics, blocks privileged role-sensitive operations without stalling unrelated tasks
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {chmodSync, mkdtempSync, mkdirSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {dirname, join, resolve} from 'node:path';
import {fileURLToPath} from 'node:url';
import {setupRuntime} from '../.opencode/plugins/thinktank-runtime/runtime.mjs';

const REPO = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const TT = join(REPO, 'tools', 'tt');
const tmp = mkdtempSync(join(tmpdir(), 'tt-v16-batch-a-'));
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
  writeFileSync(join(dir, 'README.md'), 'batch a\n');
  execFileSync('git', ['-C', dir, 'add', '.']);
  execFileSync('git', ['-C', dir, 'commit', '-qm', 'init']);
}

function makeFakeHost(dir, hostId = 'host-v16-a') {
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
  const coordHome = join(tmp, 'coord');
  const ws = join(tmp, 'ws');
  initGit(ws);
  const env = {TT_COORD_HOME: coordHome};
  tt(['coord', 'init'], env);
  tt(['coord', 'register-project', '--root', ws, '--project-id', 'proj-a'], env);

  const host = makeFakeHost(ws);
  const events = [];
  const cleanup = await setupRuntime(host.ctx, {
    mode: 'enforce',
    ownershipMode: 'enforce',
    coordHome,
    coordProject: 'proj-a',
    heartbeatIntervalMs: 0,
    heartbeatMinGapMs: 0,
    eventIngestThrottleMs: 0,
    transportEnv: {},
    transportOverrides: {enabled: false},
    report: x => events.push(x),
  });

  // ID-01: Exact OpenCode 2.5.0 sequence:
  //   1) session.created without agent
  //   2) session.prompt with e.agent = undefined
  //   3) session.context with e.agent = 'chief' and real model
  host.pushEvent({id: 'ev-cr-1', type: 'session.created', data: {sessionID: 'ses-chief-250'}});
  await new Promise(r => setTimeout(r, 120));
  host.sessionHooks.prompt({sessionID: 'ses-chief-250'});

  // Before context arrives, role MUST stay UNKNOWN (never guessed as chief!)
  let agPre = tt(['coord', 'agent', 'list', '--project', 'proj-a'], env);
  assert.equal(agPre.agents.find(a => a.agent_instance_id === 'ses-chief-250')?.role, 'UNKNOWN');
  assert.equal(agPre.coverage.registered_chiefs, 0);

  // Now real OpenCode 2.5.0 session.context arrives with e.agent = 'chief' + model
  host.sessionHooks.context({
    sessionID: 'ses-chief-250',
    agent: 'chief',
    model: {providerID: 'deepseek', modelID: 'dsv4.1-flash-1017-nx14'},
    system: [],
    messages: [],
    tools: [],
  });
  let agPost = tt(['coord', 'agent', 'list', '--project', 'proj-a'], env);
  const chiefRow = agPost.agents.find(a => a.agent_instance_id === 'ses-chief-250');
  assert.equal(chiefRow?.role, 'chief', `ID-01 FAIL: expected role=chief after context hook, got ${JSON.stringify(chiefRow)}`);
  assert.equal(agPost.coverage.registered_chiefs, 1, 'ID-01 FAIL: registered_chiefs MUST be 1');
  assert.equal(chiefRow?.model, 'dsv4.1-flash-1017-nx14', 'ID-01: model should sync from context hook');

  // ID-02: Auxiliary requests (title/summary/compaction) with missing/other agent MUST NEVER overwrite verified execution role!
  host.sessionHooks.context({
    sessionID: 'ses-chief-250',
    kind: 'title',
    agent: 'builder',
    system: [],
    messages: [],
    tools: [],
  });
  host.sessionHooks.context({
    sessionID: 'ses-chief-250',
    kind: 'compaction',
    agent: null,
    system: [],
    messages: [],
    tools: [],
  });
  let agAux = tt(['coord', 'agent', 'list', '--project', 'proj-a'], env);
  assert.equal(agAux.agents.find(a => a.agent_instance_id === 'ses-chief-250')?.role, 'chief',
    'ID-02: auxiliary title/compaction requests MUST NOT overwrite chief role');

  // ID-04: Late empty prompt after verified role MUST NOT downgrade chief -> UNKNOWN!
  host.sessionHooks.prompt({sessionID: 'ses-chief-250'});
  let agLate = tt(['coord', 'agent', 'list', '--project', 'proj-a'], env);
  assert.equal(agLate.agents.find(a => a.agent_instance_id === 'ses-chief-250')?.role, 'chief',
    'ID-04: late empty prompt MUST NOT downgrade verified chief to UNKNOWN');

  // ID-03 + ID-10: Same-turn conflict between authoritative context ('chief') and tool hook ('builder') marks CONFLICT,
  // blocks role-sensitive operations (write/subagent), keeps read-only diagnostics allowed, and does NOT block unrelated sessions!
  host.sessionHooks.prompt({sessionID: 'ses-conflict-1'});
  host.sessionHooks.context({
    sessionID: 'ses-conflict-1',
    agent: 'chief',
    turnID: 'turn-1',
    system: [],
    messages: [],
    tools: [],
  });
  // Tool hook in the SAME turn reports a contradictory authoritative role 'builder'!
  assert.throws(
    () => host.toolHooks['execute.before']({
      sessionID: 'ses-conflict-1',
      agent: 'builder',
      turnID: 'turn-1',
      tool: 'subagent',
      input: {agent: 'builder', task_id: 'T-CONFLICT'},
    }),
    /IDENTITY_ROLE_CONFLICT/,
    'ID-03: contradictory authoritative roles in same turn MUST reject role-sensitive dispatch with IDENTITY_ROLE_CONFLICT',
  );
  // Read-only tool remains allowed even in CONFLICT state (ID-10)
  assert.doesNotThrow(() => {
    host.toolHooks['execute.before']({
      sessionID: 'ses-conflict-1',
      tool: 'read',
      input: {path: 'README.md'},
    });
  }, 'ID-10: read-only tool must remain allowed for CONFLICT session');

  // Unrelated verified session is unaffected (ID-10)
  assert.doesNotThrow(() => {
    host.toolHooks['execute.before']({
      sessionID: 'ses-chief-250',
      agent: 'chief',
      tool: 'read',
      input: {path: 'README.md'},
    });
  }, 'ID-10: unrelated verified session must not be stalled');

  // Explicit new turn role switch (different turnID after step ended) bumps role_revision cleanly (ID-04)
  host.pushEvent({id: 'ev-end-1', type: 'session.step.ended', data: {sessionID: 'ses-chief-250', agent: 'chief', tokens: {input: 100}}});
  await new Promise(r => setTimeout(r, 120));
  host.sessionHooks.context({
    sessionID: 'ses-chief-250',
    agent: 'decision-expert',
    turnID: 'turn-2',
    system: [],
    messages: [],
    tools: [],
  });
  const switchEvs = events.filter(e => e.kind === 'identity_resolved' && e.session === 'ses-chief-250');
  assert.ok(switchEvs.length >= 2, 'ID-04: explicit role switch should emit monotonic identity_resolved revisions');
  assert.ok(switchEvs.at(-1).roleRevision > switchEvs[0].roleRevision, 'ID-04: roleRevision must be strictly monotonic');
  assert.equal(switchEvs.at(-1).role, 'decision-expert');

  // Model self-claimed role string NOT in canonical 14-agent roster (e.g. 'super-chief') is rejected/ignored (ID-02/ID-03)
  host.sessionHooks.prompt({sessionID: 'ses-fake-role'});
  host.sessionHooks.context({
    sessionID: 'ses-fake-role',
    agent: 'super-chief',
    system: [],
    messages: [],
    tools: [],
  });
  let agFake = tt(['coord', 'agent', 'list', '--project', 'proj-a'], env);
  assert.equal(agFake.agents.find(a => a.agent_instance_id === 'ses-fake-role')?.role, 'UNKNOWN',
    'ID-02/ID-03: non-canonical role name must NEVER be accepted as verified');

  await cleanup();
  console.log('test-v16-batch-a-identity PASS (ID-01, ID-02, ID-03, ID-04, ID-10)');
} finally {
  rmSync(tmp, {recursive: true, force: true});
}

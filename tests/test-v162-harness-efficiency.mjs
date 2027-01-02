// v1.6.2 Harness De-bloat & Execution Efficiency tests:
// 1. Deterministic Environment Context pre-injection (project profile, global tt_bin, tools, 3-axis policy directive, anti-self-probe rule)
// 2. Lightweight Exploration Control (soft reminder after consecutive harness/redundant probes; NEVER blocks; productive work resets)
// 3. Context-hook Python CLI consolidation (pending_inbox_preview bundled in context_pack -> 1 Python CLI call per steady turn + timing telemetry)
// 4. Operator-explicit THINKTANK_EXTRA_AGENTS (allows declared custom agents like lib-ws/project-steward; still rejects undeclared roles)
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {chmodSync, mkdtempSync, mkdirSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {dirname, join, resolve} from 'node:path';
import {fileURLToPath} from 'node:url';
import {createExplorationController} from '../.opencode/plugins/thinktank-runtime/exploration-control.mjs';
import {setupRuntime} from '../.opencode/plugins/thinktank-runtime/runtime.mjs';

const REPO = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const TT = join(REPO, 'tools', 'tt');
const tmp = mkdtempSync(join(tmpdir(), 'tt-v162-eff-'));
chmodSync(tmp, 0o700);

function tt(args, env) {
  return JSON.parse(execFileSync('python3', ['-B', TT, ...args], {
    env: {...process.env, ...env},
    encoding: 'utf8',
    timeout: 10000,
  }));
}

function initExternalBizRepo(dir) {
  mkdirSync(dir, {recursive: true});
  execFileSync('git', ['init', '-q', dir]);
  execFileSync('git', ['-C', dir, 'config', 'user.email', 't@example.com']);
  execFileSync('git', ['-C', dir, 'config', 'user.name', 'Test']);
  writeFileSync(join(dir, 'pyproject.toml'), '[project]\nname = "biz-app"\n');
  mkdirSync(join(dir, 'src'), {recursive: true});
  writeFileSync(join(dir, 'src', 'store.py'), 'DATA = {}\n');
  execFileSync('git', ['-C', dir, 'add', '.']);
  execFileSync('git', ['-C', dir, 'commit', '-qm', 'init']);
}

function makeFakeHost(dir, hostId = 'host-162') {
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

try {
  // 1. Unit test Exploration Control (soft reminder only; productive/build resets; harness workspace exempt)
  const ec = createExplorationController({
    workspaceRoot: '/tmp/biz',
    harnessDir: '/opt/opencode/.opencode/plugins/thinktank-runtime',
    isHarnessWorkspace: false,
    softThreshold: 3,
  });
  // Normal business reads never increment wasted streak
  assert.equal(ec.record('s1', 'read', {path: 'src/a.py'}).classification, 'normal_explore');
  assert.equal(ec.record('s1', 'read', {path: 'src/b.py'}).classification, 'normal_explore');
  // 3 consecutive Harness self-probes trigger soft advisory without blocking!
  assert.equal(ec.record('s1', 'bash', {command: 'find / -name tt'}).classification, 'normal_explore');
  assert.equal(ec.record('s1', 'read', {path: '/opt/opencode/.opencode/plugins/thinktank-runtime/runtime.mjs'}).advisory, null);
  assert.equal(ec.record('s1', 'bash', {command: 'sqlite3 "$TT_COORD_HOME/coord.sqlite" ".tables"'}).advisory, null);
  const third = ec.record('s1', 'read', {path: '/opt/opencode/.opencode/plugins/thinktank-runtime/coord-client.mjs'});
  assert.ok(third.advisory && third.advisory.includes('Harness/runtime self-probes'));
  assert.ok(ec.consumeAdvisory('s1'));
  assert.equal(ec.consumeAdvisory('s1'), null, 'advisory should be consumed once');
  // Productive tool (subagent / edit / cargo test) resets consecutive streak & read cache
  assert.equal(ec.record('s1', 'edit', {path: 'src/a.py'}).classification, 'productive');
  assert.equal(ec.record('s1', 'read', {path: 'src/a.py'}).classification, 'normal_explore');
  assert.equal(ec.record('s1', 'bash', {command: 'cargo test --workspace'}).classification, 'build_or_test');

  // 2. End-to-end Runtime integration in an EXTERNAL business repo (no tools/tt inside repo!)
  const coordHome = join(tmp, 'coord');
  const bizRepo = join(tmp, 'biz-repo');
  initExternalBizRepo(bizRepo);
  const env = {TT_COORD_HOME: coordHome};
  tt(['coord', 'init'], env);
  const proj = tt(['coord', 'register-project', '--root', bizRepo, '--project-id', 'proj-162'], env);

  // Activate an autonomous + performance policy
  const pdir = join(tmp, 'pol');
  mkdirSync(pdir, {recursive: true, mode: 0o700});
  chmodSync(pdir, 0o700);
  const authPath = join(pdir, 'auth.json');
  writeFileSync(authPath, JSON.stringify({
    schema_version: 1,
    workspace: bizRepo,
    scope: {project: 'proj-162', principal: 'op', goal_id: null, version: 1},
    allow_project_drilldown: true,
    permissions: ['minutes', 'decision', 'policy', 'read'],
    records_dir: pdir, approval_dir: pdir, policy_dir: pdir, approvers: ['human-owner'],
  }));
  chmodSync(authPath, 0o600);
  const polPath = join(pdir, 'pol.json');
  writeFileSync(polPath, JSON.stringify({
    schema_version: 1, policy_id: 'pol-162', policy_revision: 1, project_id: 'proj-162',
    approver: 'human-owner', autonomy: 'autonomous', risk_appetite: 'conservative',
    architecture: {priority: 'performance', scope_preferences: []},
    authority: {
      allowed_roles: ['chief', 'decision-expert'],
      delegated_decisions: ['in_scope_technical_design'],
      allowed_scope: {goal_ids: ['G1'], worktree_ids: [proj.worktree_id]},
      reserved_actions: [], valid_until: '2029-01-01T00:00:00Z',
    },
  }));
  chmodSync(polPath, 0o600);
  tt(['coord', 'policy', 'activate', '--project', 'proj-162', '--policy-file', polPath, '--authorization', authPath, '--workspace', bizRepo], env);

  // Send a pending mailbox message to ses-chief-162 so we verify bundled inbox preview (0 extra mailInbox spawns!)
  tt(['coord', 'agent', 'register', '--project', 'proj-162', '--instance-id', 'ses-peer', '--role', 'chief'], env);
  tt(['coord', 'mail', 'send', '--project', 'proj-162', '--sender', 'ses-peer', '--to', 'ses-chief-162',
    '--kind', 'INFO', '--subject', 'Bundled preview check', '--body', '{"ok":true}'], env);

  const host = makeFakeHost(bizRepo);
  const events = [];
  const cleanup = await setupRuntime(host.ctx, {
    mode: 'enforce',
    ownershipMode: 'enforce',
    coordHome,
    coordProject: 'proj-162',
    extraAgents: 'lib-ws,project-steward',
    explorationSoftThreshold: 3,
    heartbeatIntervalMs: 0,
    heartbeatMinGapMs: 0,
    eventIngestThrottleMs: 0,
    transportEnv: {},
    transportOverrides: {enabled: false},
    report: x => events.push(x),
  });

  // Verify loaded event carries deterministic environmentContext & extraAgents
  const loadedEv = events.find(e => e.kind === 'loaded');
  assert.equal(loadedEv.environmentContext.project.language, 'Python');
  assert.equal(loadedEv.environmentContext.is_harness_workspace, false);
  assert.equal(loadedEv.environmentContext.tt_bin, TT);
  assert.deepEqual(loadedEv.extraAgents, ['lib-ws', 'project-steward']);

  // Turn 1: session.context registers role=chief and injects Environment Context + global tt_bin + behavioral directive!
  const sys1 = [];
  host.sessionHooks.context({
    sessionID: 'ses-chief-162', agent: 'chief', turnID: 't1',
    system: sys1, messages: [], tools: [],
  });
  const text1 = sys1.map(x => x?.text || '').join('\n');
  assert.match(text1, /\[ThinkTank Environment Context \| runtime=READY v1\.6\.[23]/);
  assert.match(text1, /project=Python/);
  assert.ok(text1.includes(`tt_bin=${TT}`), 'Must expose exact global tt_bin to external business workspace');
  assert.match(text1, /Do NOT search Harness install directories/);
  assert.doesNotMatch(text1, /re-verify authoritative state before write/);
  assert.match(text1, /policy_directive="decide & execute in-scope technical work autonomously/);
  assert.match(text1, /conservative: require Challenger\/independent review/);
  assert.match(text1, /performance: MUST produce measured benchmark/);
  assert.match(text1, /Bundled preview check/, 'Pending inbox preview must be bundled without extra CLI spawn');

  // Turn 2 (steady-state same turn): pythonCliCalls inside session.context MUST be exactly 1 (context_pack only, no extra mailInbox!)
  const sys2 = [];
  host.sessionHooks.context({
    sessionID: 'ses-chief-162', agent: 'chief', turnID: 't1',
    system: sys2, messages: [], tools: [],
  });
  const cpEvents = events.filter(e => e.kind === 'coord_context_pack' && e.session === 'ses-chief-162');
  const steadyEv = cpEvents.at(-1);
  assert.equal(steadyEv.pythonCliCalls, 1, `Expected 1 Python CLI call on steady context turn (bundled inbox), got ${steadyEv.pythonCliCalls}`);
  assert.equal(steadyEv.pendingInboxPreviewCount, 1);
  assert.equal(steadyEv.autoAcked, false);
  assert.equal(typeof steadyEv.contextHookMs, 'number');
  assert.equal(typeof steadyEv.pythonCliMs, 'number');

  // Trigger 3 consecutive Harness self-probes -> MUST NOT throw, and next session.context receives soft reminder!
  for (const p of ['runtime.mjs', 'coord-client.mjs', 'identity-resolver.mjs']) {
    assert.doesNotThrow(() => {
      host.toolHooks['execute.before']({
        sessionID: 'ses-chief-162', agent: 'chief', turnID: 't1',
        tool: 'read', input: {path: join(REPO, '.opencode/plugins/thinktank-runtime', p)},
      });
    });
  }
  const sys3 = [];
  host.sessionHooks.context({
    sessionID: 'ses-chief-162', agent: 'chief', turnID: 't1',
    system: sys3, messages: [], tools: [],
  });
  const text3 = sys3.map(x => x?.text || '').join('\n');
  assert.match(text3, /\[ThinkTank Exploration Reminder\] Detected 3 consecutive Harness\/runtime self-probes/);

  // 3. Operator-explicit THINKTANK_EXTRA_AGENTS: 'lib-ws' is accepted as VERIFIED; undeclared 'super-chief' stays rejected!
  host.sessionHooks.context({
    sessionID: 'ses-lib-ws', agent: 'lib-ws', turnID: 'tl1',
    system: [], messages: [], tools: [],
  });
  assert.doesNotThrow(() => {
    host.toolHooks['execute.before']({
      sessionID: 'ses-lib-ws', agent: 'lib-ws', turnID: 'tl1',
      tool: 'subagent', input: {agent: 'builder'},
    });
  }, 'Operator-declared extraAgent lib-ws must pass verified role boundary');

  host.sessionHooks.context({
    sessionID: 'ses-unlisted', agent: 'super-chief', turnID: 'tu1',
    system: [], messages: [], tools: [],
  });
  assert.throws(
    () => host.toolHooks['execute.before']({
      sessionID: 'ses-unlisted', turnID: 'tu1',
      tool: 'subagent', input: {agent: 'builder'},
    }),
    /IDENTITY_ROLE_UNVERIFIED/,
    'Undeclared non-canonical role super-chief must still be rejected',
  );

  await cleanup();
  console.log('test-v162-harness-efficiency PASS (Environment Context, Exploration Control, 1-CLI bundled context_pack + timing, THINKTANK_EXTRA_AGENTS)');
} finally {
  rmSync(tmp, {recursive: true, force: true});
}

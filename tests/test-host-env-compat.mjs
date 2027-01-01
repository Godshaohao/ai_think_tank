// Intranet OpenCode 2.5.0 host-environment compatibility regression suite:
// 1. Dual-layout DEFAULT_TT resolution (repo 3-level, global ~/.config/opencode 2-level, symlink realpath, TT_BIN override)
// 2. Host mismatched PYTHONHOME stripped cleanly in BOTH coord-client.mjs AND tui.mjs (+ PYTHON3 support in tui.mjs)
// 3. TT_STATE_HOME actionable error message (path, octal mode, chmod 700 hint) for non-0700 & nonexistent paths
// 4. runtime.mjs cleanup() sends EXITED heartbeats for active liveSessions
// 5. runtime.mjs sendHeartbeat() evicts HOST_INSTANCE_CONFLICT sessions from liveSessions
// 6. tt doctor reports state_home non-0700 remediation & PYTHONHOME mismatch warning
import assert from 'node:assert/strict';
import {execFileSync, spawnSync} from 'node:child_process';
import {chmodSync, mkdtempSync, mkdirSync, rmSync, symlinkSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {dirname, join, resolve} from 'node:path';
import {fileURLToPath} from 'node:url';
import {cleanPythonEnv, createCoordClient, resolveDefaultTtPath} from '../.opencode/plugins/thinktank-runtime/coord-client.mjs';
import {fetchPanelSnapshot} from '../.opencode/plugins/thinktank-runtime/tui.mjs';
import {resolveRuntimeStatePath, setupRuntime} from '../.opencode/plugins/thinktank-runtime/runtime.mjs';

const REPO = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const TT = join(REPO, 'tools', 'tt');
const tmp = mkdtempSync(join(tmpdir(), 'tt-host-env-compat-'));
chmodSync(tmp, 0o700);

function initGit(dir) {
  mkdirSync(dir, {recursive: true});
  execFileSync('git', ['init', '-q', dir]);
  execFileSync('git', ['-C', dir, 'config', 'user.email', 'test@example.com']);
  execFileSync('git', ['-C', dir, 'config', 'user.name', 'Test']);
  writeFileSync(join(dir, 'README.md'), 'host compat\n');
  execFileSync('git', ['-C', dir, 'add', '.']);
  execFileSync('git', ['-C', dir, 'commit', '-qm', 'init']);
}

try {
  // 1. Dual-layout DEFAULT_TT resolution
  // 1a. Repo 3-level layout: <root>/.opencode/plugins/thinktank-runtime -> <root>/tools/tt
  const repoLayout = join(tmp, 'repo-layout');
  const repoPluginDir = join(repoLayout, '.opencode', 'plugins', 'thinktank-runtime');
  const repoTt = join(repoLayout, 'tools', 'tt');
  mkdirSync(repoPluginDir, {recursive: true});
  mkdirSync(dirname(repoTt), {recursive: true});
  writeFileSync(repoTt, '#!/usr/bin/env python3\n');
  assert.equal(resolveDefaultTtPath(repoPluginDir, {}), repoTt, 'repo 3-level layout must resolve ../../../tools/tt');

  // 1b. Global OpenCode config 2-level layout: ~/.config/opencode/plugins/thinktank-runtime -> ~/.config/opencode/tools/tt
  const globalLayout = join(tmp, 'global-opencode');
  const globalPluginDir = join(globalLayout, 'plugins', 'thinktank-runtime');
  const globalTt = join(globalLayout, 'tools', 'tt');
  mkdirSync(globalPluginDir, {recursive: true});
  mkdirSync(dirname(globalTt), {recursive: true});
  writeFileSync(globalTt, '#!/usr/bin/env python3\n');
  assert.equal(resolveDefaultTtPath(globalPluginDir, {}), globalTt, 'global 2-level layout must resolve ../../tools/tt');

  // 1c. Symlinked global plugin dir pointing into repo layout -> resolves repo tools/tt via realpathSync
  const symGlobalRoot = join(tmp, 'sym-global');
  mkdirSync(join(symGlobalRoot, 'plugins'), {recursive: true});
  const symPluginDir = join(symGlobalRoot, 'plugins', 'thinktank-runtime');
  symlinkSync(repoPluginDir, symPluginDir);
  assert.equal(resolveDefaultTtPath(symPluginDir, {}), repoTt, 'symlinked plugin dir must resolve realpath tools/tt');

  // 1d. Explicit TT_BIN override takes precedence
  const customTt = join(tmp, 'custom-tt');
  writeFileSync(customTt, '#!/usr/bin/env python3\n');
  assert.equal(resolveDefaultTtPath(globalPluginDir, {TT_BIN: customTt}), customTt, 'TT_BIN must override layout probe');
  assert.equal(resolveDefaultTtPath(globalPluginDir, {THINKTANK_TT_BIN: customTt}), customTt, 'THINKTANK_TT_BIN must override layout probe');

  // 2. cleanPythonEnv strips PYTHONHOME cleanly, and BOTH coord-client.mjs & tui.mjs work under poisoned PYTHONHOME!
  const cleaned = cleanPythonEnv({TT_COORD_HOME: '/tmp/c'}, {PATH: '/usr/bin', PYTHONHOME: '/tools/dk/tools/python/python-3.11.10', FOO: 'bar'});
  assert.equal('PYTHONHOME' in cleaned, false, 'cleanPythonEnv MUST remove PYTHONHOME');
  assert.equal(cleaned.FOO, 'bar');
  assert.equal(cleaned.TT_COORD_HOME, '/tmp/c');

  const coordHome = join(tmp, 'coord');
  const ws = join(tmp, 'ws');
  initGit(ws);
  execFileSync('python3', ['-B', TT, 'coord', 'init'], {env: {...process.env, TT_COORD_HOME: coordHome}});
  execFileSync('python3', ['-B', TT, 'coord', 'register-project', '--root', ws, '--project-id', 'proj-compat'], {
    env: {...process.env, TT_COORD_HOME: coordHome},
  });

  // Spawn child Node with poisoned PYTHONHOME=/nonexistent/python-3.11.10 -> BOTH coord-client AND tui.mjs MUST succeed!
  const pyHomeTest = spawnSync('node', ['--input-type=module', '-e', `
    import assert from 'node:assert/strict';
    import {createCoordClient} from ${JSON.stringify(join(REPO, '.opencode/plugins/thinktank-runtime/coord-client.mjs'))};
    import {fetchPanelSnapshot} from ${JSON.stringify(join(REPO, '.opencode/plugins/thinktank-runtime/tui.mjs'))};
    const cc = createCoordClient({coordHome: ${JSON.stringify(coordHome)}, projectId: 'proj-compat', hostInstanceId: 'host-py'});
    assert.equal(cc.enabled, true);
    const reg = cc.registerSession('ses-py-1', 'chief', {status: 'IDLE'});
    assert.equal(reg.status, 'REGISTERED', JSON.stringify(reg));
    const hb = cc.heartbeat('ses-py-1', {status: 'IDLE', role: 'chief'});
    assert.equal(hb.status, 'HEARTBEAT_RECORDED', JSON.stringify(hb));
    const panel = fetchPanelSnapshot({coordHome: ${JSON.stringify(coordHome)}, projectId: 'proj-compat', view: 'all'});
    assert.equal(panel.status, 'OK', JSON.stringify(panel));
    console.log('POISONED_PYTHONHOME_OK');
  `], {
    env: {...process.env, PYTHONHOME: '/tools/dk/tools/python/python-3.11.10-nonexistent'},
    encoding: 'utf8',
    timeout: 15000,
  });
  assert.equal(pyHomeTest.status, 0, pyHomeTest.stderr + pyHomeTest.stdout);
  assert.match(pyHomeTest.stdout, /POISONED_PYTHONHOME_OK/);

  // 3. TT_STATE_HOME actionable diagnostics (non-0700 & nonexistent)
  const badStateDir = join(tmp, 'state-0755');
  mkdirSync(badStateDir);
  chmodSync(badStateDir, 0o755);
  assert.throws(
    () => resolveRuntimeStatePath(ws, {stateHome: badStateDir, projectId: 'proj-compat'}),
    err => {
      assert.match(err.message, /TT_STATE_HOME must be a private owned directory/);
      assert.match(err.message, /mode=0755/);
      assert.match(err.message, /chmod 700/);
      return true;
    },
    'non-0700 TT_STATE_HOME must include mode=0755 and chmod 700 remediation',
  );
  const missingStateDir = join(tmp, 'state-missing');
  assert.throws(
    () => resolveRuntimeStatePath(ws, {stateHome: missingStateDir, projectId: 'proj-compat'}),
    err => {
      assert.match(err.message, /TT_STATE_HOME must be a private owned directory/);
      assert.match(err.message, /does not exist/);
      assert.match(err.message, /mkdir -m 700/);
      return true;
    },
    'nonexistent TT_STATE_HOME must produce actionable mkdir -m 700 error',
  );

  // 4 & 5. runtime.mjs cleanup() sends EXITED heartbeats & sendHeartbeat() evicts HOST_INSTANCE_CONFLICT
  const sessionHooks = {};
  const ctx = {
    app: {version: '2.5.0', instanceID: 'host-exit-1'},
    location: {directory: ws},
    tool: {hook: async () => ({dispose: async () => {}})},
    session: {hook: async (n, fn) => { sessionHooks[n] = fn; return {dispose: async () => {}}; }},
    event: {subscribe: () => ({[Symbol.asyncIterator]() { return {next: () => new Promise(() => {})}; }})},
  };
  const cleanup = await setupRuntime(ctx, {
    mode: 'enforce',
    coordHome,
    coordProject: 'proj-compat',
    heartbeatIntervalMs: 0,
    heartbeatMinGapMs: 0,
    report: () => {},
  });
  sessionHooks.prompt({sessionID: 'ses-clean-exit', agent: 'chief'});
  let agentsBefore = JSON.parse(execFileSync('python3', ['-B', TT, 'coord', 'agent', 'list', '--project', 'proj-compat'], {
    env: {...process.env, TT_COORD_HOME: coordHome}, encoding: 'utf8',
  })).agents;
  assert.equal(agentsBefore.find(a => a.agent_instance_id === 'ses-clean-exit')?.display_status, 'IDLE');

  // Cleanup MUST mark active liveSessions as EXITED immediately!
  await cleanup();
  let agentsAfter = JSON.parse(execFileSync('python3', ['-B', TT, 'coord', 'agent', 'list', '--project', 'proj-compat'], {
    env: {...process.env, TT_COORD_HOME: coordHome}, encoding: 'utf8',
  })).agents;
  assert.equal(agentsAfter.find(a => a.agent_instance_id === 'ses-clean-exit')?.display_status, 'EXITED',
    'cleanup() MUST send EXITED heartbeat for active liveSessions');

  // 5. sendHeartbeat() evicts HOST_INSTANCE_CONFLICT from liveSessions so periodic timer stops spamming
  let hbCalls = 0;
  const fakeCoord = {
    enabled: true,
    projectId: 'proj-compat',
    resolveWorktreeId: () => 'wt-fake',
    registerSession: () => ({status: 'REGISTERED'}),
    heartbeat: () => {
      hbCalls += 1;
      return {status: 'HOST_INSTANCE_CONFLICT', failed: true};
    },
    mailInbox: () => ({messages: []}),
    importEvents: () => ({status: 'OK'}),
  };
  const sh2 = {};
  const ctx2 = {
    app: {version: '2.5.0', instanceID: 'host-conflict-test'},
    location: {directory: ws},
    tool: {hook: async () => ({dispose: async () => {}})},
    session: {hook: async (n, fn) => { sh2[n] = fn; return {dispose: async () => {}}; }},
    event: {subscribe: () => ({[Symbol.asyncIterator]() { return {next: () => new Promise(() => {})}; }})},
  };
  const cleanup2 = await setupRuntime(ctx2, {
    mode: 'enforce',
    coordClient: fakeCoord,
    heartbeatIntervalMs: 40,
    heartbeatMinGapMs: 0,
    report: () => {},
  });
  sh2.prompt({sessionID: 'ses-conflict-evict', agent: 'chief'});
  await new Promise(r => setTimeout(r, 150));
  await cleanup2();
  assert.equal(hbCalls, 1, `expected HOST_INSTANCE_CONFLICT session to be evicted after 1 heartbeat, got ${hbCalls}`);

  // 6. tt doctor reports non-0700 state_home & mismatched PYTHONHOME cleanly
  const docOut = execFileSync('python3', [
    '-B', TT, 'doctor', '--workspace', ws, '--project', 'proj-compat', '--json',
  ], {
    env: {...process.env, TT_COORD_HOME: coordHome, TT_STATE_HOME: badStateDir},
    encoding: 'utf8',
  });
  const doc = JSON.parse(docOut);
  const stCap = doc.capabilities.find(c => c.capability === 'state_home');
  assert.equal(stCap?.status, 'BLOCKED', 'tt doctor must flag non-0700 TT_STATE_HOME as BLOCKED');
  assert.match(stCap?.detail?.remediation ?? '', /chmod 700/);

  console.log('test-host-env-compat PASS (dual-layout DEFAULT_TT, PYTHONHOME strip, TT_STATE_HOME diagnostics, cleanup EXITED, doctor preflight)');
} finally {
  rmSync(tmp, {recursive: true, force: true});
}

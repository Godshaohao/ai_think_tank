// Offline integration test for P2: Runtime V2 <-> tt_coord bridge (HOOK-01/02, MEM-01/02/04 simulated host).
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {mkdtempSync, mkdirSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {fileURLToPath} from 'node:url';
import {setupRuntime} from '../.opencode/plugins/thinktank-runtime/runtime.mjs';
import {createCoordClient} from '../.opencode/plugins/thinktank-runtime/coord-client.mjs';

const REPO_ROOT = fileURLToPath(new URL('..', import.meta.url));
const TT = join(REPO_ROOT, 'tools', 'tt');

const base = mkdtempSync(join(tmpdir(), 'tt-coord-bridge-'));
const coordHome = join(base, 'coord');
const ws = join(base, 'repo');
mkdirSync(ws, {recursive: true});
writeFileSync(join(ws, 'README.md'), '# test\n');
const gitEnv = {...process.env, GIT_CONFIG_GLOBAL: '/dev/null', GIT_CONFIG_NOSYSTEM: '1', TT_COORD_HOME: coordHome};
execFileSync('git', ['-c', 'user.name=T', '-c', 'user.email=t@t', 'init', '-q'], {cwd: ws, env: gitEnv});
execFileSync('git', ['-c', 'user.name=T', '-c', 'user.email=t@t', 'add', '.'], {cwd: ws, env: gitEnv});
execFileSync('git', ['-c', 'user.name=T', '-c', 'user.email=t@t', 'commit', '-qm', 'init'], {cwd: ws, env: gitEnv});

const ttCoord = (...args) => JSON.parse(execFileSync('python3', ['-B', TT, 'coord', ...args], {env: gitEnv, encoding: 'utf8'}));
ttCoord('init');
ttCoord('register-project', '--root', ws, '--project-id', 'proj-bridge');

// Seed an authoritative approved decision via real review_records API -> decision-ref sync
const seedInfo = JSON.parse(execFileSync('python3', ['-B', '-c', `
import json, sys
from pathlib import Path
sys.path.insert(0, ${JSON.stringify(REPO_ROOT)})
from tests._trusted_fixtures import make_trusted_approval
auth, apr, _ = make_trusted_approval(
    Path(${JSON.stringify(base)}), Path(${JSON.stringify(ws)}),
    project_id='proj-bridge', goal_id=None, decision_id='D-bridge-1',
    decision_text='Keep SQLite WAL on local disk', version=1, approval_ref='operator:op-100',
)
print(json.dumps({'auth': auth, 'apr': apr}))
`], {env: gitEnv, encoding: 'utf8'}));
ttCoord('decision-ref', 'sync', '--project', 'proj-bridge', '--scope-level', 'project',
  '--approval-file', seedInfo.apr, '--authorization', seedInfo.auth);
ttCoord('objection', 'raise', '--project', 'proj-bridge', '--objection-id', 'obj-b1',
  '--role', 'challenger', '--session', 'ch_1', '--severity', 'BLOCKING',
  '--claim', 'Watch WAL growth', '--evidence-ref', 'ev:wal', '--minimal-check', 'check wal');

const events = [];
const handlers = new Map();
const hook = async (name, cb) => {
  handlers.set(name, cb);
  return {dispose: async () => handlers.delete(name)};
};
const ctx = {
  app: {version: '2.5.0'},
  location: {directory: ws},
  tool: {hook},
  session: {hook},
  event: {
    async *subscribe({signal}) {
      await new Promise(resolve => signal?.addEventListener('abort', resolve, {once: true}));
    },
  },
};

let cleanup;
try {
  const client = createCoordClient({coordHome, projectId: 'proj-bridge', hostInstanceId: 'host-test-1'});
  cleanup = await setupRuntime(ctx, {
    mode: 'enforce',
    coordClient: client,
    report: ev => events.push(ev),
  });

  // 1. Session A prompt registers automatically in tt_coord agents table
  await handlers.get('prompt')({sessionID: 'chief_A', agent: 'chief'});
  const agents = ttCoord('agent', 'list', '--project', 'proj-bridge');
  assert(agents.agents.some(a => a.agent_instance_id === 'chief_A'));

  // 2. Fresh Session B (no chat replay!) runs context hook -> receives approved decision D-bridge-1 & blocking_count=1!
  const sysBlocks = [];
  await handlers.get('context')({sessionID: 'chief_B', agent: 'chief', system: sysBlocks, messages: [], tools: []});
  const cpEv = events.find(e => e.kind === 'coord_context_pack' && e.session === 'chief_B');
  assert(cpEv, 'expected coord_context_pack event');
  assert.equal(cpEv.status, 'BUILT');
  assert.equal(cpEv.blockingCount, 1);
  assert.equal(cpEv.approvedDecisions, 1);
  assert.equal(cpEv.unit, 'bytes_not_tokens');
  assert(sysBlocks.some(b => b.text.includes('D-bridge-1@r1') && b.text.includes('open_blocking_objections=1')),
    `expected injected context pack note, got ${JSON.stringify(sysBlocks)}`);

  // 3. Compaction hook preserves coord metadata (blockingCount=1, approvedDecisions=1)
  await handlers.get('compaction')({sessionID: 'chief_B'});
  const compEv = events.find(e => e.kind === 'compaction_request' && e.session === 'chief_B');
  assert.equal(compEv.coord.blockingCount, 1);
  assert.equal(compEv.coord.approvedDecisions, 1);

  // 4. Latency telemetry recorded cleanly
  const st = client.stats();
  assert(st.calls >= 3 && typeof st.p50_ms === 'number' && typeof st.p95_ms === 'number');

  // 5. HOOK-02: Disconnected/broken coord DB degrades gracefully on reads without crashing session hook
  const broken = createCoordClient({coordHome: join(base, 'nonexistent'), projectId: 'proj-bridge'});
  const degRes = broken.queryContextPack({recipient: 'chief_B'});
  assert.equal(degRes.degraded, true);

  // 6. Clean dispose removes all registered hooks
  await cleanup();
  cleanup = null;
  assert.equal(handlers.size, 0);

  console.log(`PASS: Runtime V2 <-> tt_coord bridge (prompt registration, cross-session Context Pack, compaction retention, degraded fallback, p50=${st.p50_ms}ms)`);
} finally {
  await cleanup?.();
  rmSync(base, {recursive: true, force: true});
}

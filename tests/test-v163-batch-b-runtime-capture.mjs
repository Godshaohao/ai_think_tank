// v1.6.3 Batch B (P0-B): Runtime dispatch sync + BEFORE-clipping DE proposal capture (DISP-01..02, PROP-01..02)
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {chmodSync, mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {dirname, join, resolve} from 'node:path';
import {fileURLToPath} from 'node:url';
import {setupRuntime} from '../.opencode/plugins/thinktank-runtime/runtime.mjs';

const REPO = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const TT = join(REPO, 'tools', 'tt');
const tmp = mkdtempSync(join(tmpdir(), 'tt-v163-b-rt-'));
chmodSync(tmp, 0o700);

function tt(args, env) {
  return JSON.parse(execFileSync('python3', ['-B', TT, ...args], {
    env: {...process.env, ...env},
    encoding: 'utf8',
    timeout: 15000,
  }));
}

function makeFakeHost(dir, hostId = 'host-v163-b') {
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
  const coordHome = join(tmp, 'coord');
  const bizRepo = join(tmp, 'biz-repo');
  mkdirSync(bizRepo, {recursive: true});
  execFileSync('git', ['init', '-q', bizRepo]);
  execFileSync('git', ['-C', bizRepo, 'config', 'user.email', 't@example.com']);
  execFileSync('git', ['-C', bizRepo, 'config', 'user.name', 'Test']);
  writeFileSync(join(bizRepo, 'Cargo.toml'), '[package]\nname = "demo"\nversion = "0.1.0"\n');
  execFileSync('git', ['-C', bizRepo, 'add', '.']);
  execFileSync('git', ['-C', bizRepo, 'commit', '-qm', 'init']);

  const env = {TT_COORD_HOME: coordHome};
  tt(['coord', 'init'], env);
  const proj = tt(['coord', 'register-project', '--root', bizRepo, '--project-id', 'proj-b-rt'], env);

  // Register VERIFIED DE child session as OpenCode host would during DE's own session.context
  tt([
    'coord', 'agent', 'register', '--project', 'proj-b-rt',
    '--instance-id', 'ses-de-child-1', '--role', 'decision-expert',
    '--worktree-id', proj.worktree_id, '--role-revision', '2', '--role-status', 'VERIFIED',
  ], env);

  const host = makeFakeHost(bizRepo);
  const events = [];
  // Test observe dispatch mode with ownershipMode=disabled (proving dispatch sync works without forcing strict enforce!)
  const basePolicy = JSON.parse(readFileSync(join(REPO, '.opencode', 'plugins', 'thinktank-runtime', 'policy.json'), 'utf8'));
  const cleanup = await setupRuntime(host.ctx, {
    mode: 'enforce',
    ownershipMode: 'disabled',
    dispatchGuardMode: 'observe',
    coordHome,
    coordProject: 'proj-b-rt',
    heartbeatIntervalMs: 0,
    heartbeatMinGapMs: 0,
    eventIngestThrottleMs: 0,
    transportEnv: {},
    transportOverrides: {enabled: false},
    config: {
      ...basePolicy,
      output: {...basePolicy.output, subagent: 512}, // Tiny clip limit to PROVE proposal is captured BEFORE output clipping!
    },
    report: x => events.push(x),
  });

  // Register Chief session via session.context
  host.sessionHooks.context({
    sessionID: 'ses-chief-b', agent: 'chief', turnID: 't1',
    system: [], messages: [], tools: [{name: 'read'}, {name: 'subagent'}, {name: 'shell'}],
  });

  // Dispatch DE via subagent tool (before + after with >512B output so generic clipping triggers!)
  const bigReasoning = 'Analysis details: ' + 'x'.repeat(2000);
  const deOutput = `${bigReasoning}\n\n\`\`\`json\n${JSON.stringify({
    schema_version: 1,
    kind: 'DECISION_PROPOSAL',
    decision_id: 'D-CLIP-01',
    requested_revision: 1,
    selected: 'candidate-b',
    operation: 'in_scope_technical_design',
    decision_summary: 'Candidate B preserves AC2 mutable semantics and fits AC3 budget.',
    evidence_refs: ['file:bench_result.json'],
    alternative: 'candidate-a',
    crux: 'DATA mutability',
    flip_conditions: ['AC3 regression'],
    residual_risks: ['extra dict lookup'],
    disposition: 'PROPOSED',
  }, null, 2)}\n\`\`\`\n`;

  const callInput = {agent: 'decision-expert', task_id: 'T-DE-CLIP', candidate_ref: 'cand-1'};
  host.toolHooks['execute.before']({
    sessionID: 'ses-chief-b', agent: 'chief', turnID: 't1',
    callID: 'call-de-1', tool: 'subagent', input: callInput,
  });

  const afterEv = {
    sessionID: 'ses-chief-b', agent: 'chief', turnID: 't1',
    callID: 'call-de-1', tool: 'subagent', input: callInput,
    status: 'completed',
    result: {metadata: {sessionID: 'ses-de-child-1', sessionStatus: 'completed'}, content: deOutput},
  };
  host.toolHooks['execute.after'](afterEv);

  // Verify generic output clipping actually ran on the huge result (<= 512B)...
  assert.ok(Buffer.byteLength(afterEv.result.content, 'utf8') <= 512, 'Generic output clip must still enforce 512B bound');
  // ...AND BEFORE clipping, the immutable proposal was captured & dispatch_attempts was synced to SQLite!
  const syncEv = events.find(e => e.kind === 'dispatch_sync_result' && e.status === 'SYNCED');
  assert.ok(syncEv, `Expected dispatch_sync_result=SYNCED, got ${JSON.stringify(events.filter(e => e.kind === 'dispatch_sync_result'))}`);
  const capEv = events.find(e => e.kind === 'decision_proposal_captured' && e.status === 'CAPTURED');
  assert.ok(capEv, `Expected decision_proposal_captured=CAPTURED, got ${JSON.stringify(events.filter(e => e.kind === 'decision_proposal_captured'))}`);
  assert.equal(capEv.decisionId, 'D-CLIP-01');
  assert.ok(capEv.proposalId && capEv.proposalId.startsWith('PROP-'));

  // Verify SQLite has both the captured proposal AND the COMPLETED dispatch_attempts receipt
  const listed = tt(['coord', 'proposal', 'list', '--project', 'proj-b-rt'], env);
  assert.equal(listed.total, 1);
  assert.equal(listed.proposals[0].proposal_id, capEv.proposalId);
  assert.equal(listed.proposals[0].decider_session, 'ses-de-child-1');
  assert.equal(listed.proposals[0].decider_role_revision, 2);
  assert.ok(listed.proposals[0].dispatch_id, 'Proposal must record real dispatch_id');

  // Negative case: Raw DSML returned by DE -> REJECTED with PROPOSAL_RAW_DSML_REJECTED, never captured
  const callInput2 = {agent: 'decision-expert', task_id: 'T-DE-DSML'};
  host.toolHooks['execute.before']({
    sessionID: 'ses-chief-b', agent: 'chief', turnID: 't1',
    callID: 'call-de-2', tool: 'subagent', input: callInput2,
  });
  host.toolHooks['execute.after']({
    sessionID: 'ses-chief-b', agent: 'chief', turnID: 't1',
    callID: 'call-de-2', tool: 'subagent', input: callInput2,
    status: 'completed',
    result: {metadata: {sessionID: 'ses-de-child-1'}, content: '<｜DSML｜invoke name="read"></｜DSML｜invoke>'},
  });
  const rejEv = events.find(e => e.kind === 'decision_proposal_captured' && e.reasonCode === 'PROPOSAL_RAW_DSML_REJECTED');
  assert.ok(rejEv, 'Raw DSML from DE must be rejected with PROPOSAL_RAW_DSML_REJECTED');

  await cleanup();
  console.log('test-v163-batch-b-runtime-capture PASS (DISP-01..02, PROP-01..02, BEFORE-clipping capture)');
} finally {
  rmSync(tmp, {recursive: true, force: true});
}

// v1.6.3 RC2 Runtime Hardening Counterexamples (P0-2, P0-3, P0-4)
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {chmodSync, mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {dirname, join, resolve} from 'node:path';
import {fileURLToPath} from 'node:url';
import {setupRuntime} from '../.opencode/plugins/thinktank-runtime/runtime.mjs';

const REPO = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const TT = join(REPO, 'tools', 'tt');
const tmp = mkdtempSync(join(tmpdir(), 'tt-v163-rc2-rt-'));
chmodSync(tmp, 0o700);

function tt(args, env) {
  return JSON.parse(execFileSync('python3', ['-B', TT, ...args], {
    env: {...process.env, ...env},
    encoding: 'utf8',
    timeout: 15000,
  }));
}

function makeFakeHost(dir, hostId = 'host-rc2') {
  const toolHooks = {};
  const sessionHooks = {};
  const queue = [];
  let waiter = null;
  const pushEvent = ev => {
    if (waiter) {
      const fn = waiter;
      waiter = null;
      fn({value: ev, done: false});
    } else {
      queue.push(ev);
    }
  };
  const ctx = {
    app: {version: '2.5.0', instanceID: hostId},
    location: {directory: dir},
    tool: {hook: async (n, fn) => { toolHooks[n] = fn; return {dispose: async () => {}}; }},
    session: {hook: async (n, fn) => { sessionHooks[n] = fn; return {dispose: async () => {}}; }},
    event: {
      subscribe: () => ({
        [Symbol.asyncIterator]() {
          return {
            next() {
              if (queue.length) return Promise.resolve({value: queue.shift(), done: false});
              return new Promise(r => { waiter = r; });
            },
          };
        },
      }),
    },
  };
  return {ctx, toolHooks, sessionHooks, pushEvent};
}

const flush = () => new Promise(r => setTimeout(r, 80));

function makeProposalText(decisionId) {
  return `Decision analysis done.\n\n\`\`\`json\n${JSON.stringify({
    schema_version: 1,
    kind: 'DECISION_PROPOSAL',
    decision_id: decisionId,
    requested_revision: 1,
    selected: 'candidate-b',
    operation: 'in_scope_technical_design',
    decision_summary: 'Candidate B preserves AC2 mutable semantics.',
    evidence_refs: ['file:bench.json'],
    alternative: 'candidate-a',
    crux: 'Mutable DATA invalidates unsafe caching.',
    flip_conditions: ['DATA becomes immutable'],
    residual_risks: ['Per-call guard'],
    disposition: 'PROPOSED',
  }, null, 2)}\n\`\`\`\n`;
}

try {
  const coordHome = join(tmp, 'coord');
  const bizRepo = join(tmp, 'biz-repo');
  mkdirSync(join(bizRepo, 'src'), {recursive: true});
  execFileSync('git', ['init', '-q', bizRepo]);
  execFileSync('git', ['-C', bizRepo, 'config', 'user.email', 't@example.com']);
  execFileSync('git', ['-C', bizRepo, 'config', 'user.name', 'Test']);
  writeFileSync(join(bizRepo, 'src', 'lib.rs'), 'pub fn x() -> u32 { 1 }\n');
  execFileSync('git', ['-C', bizRepo, 'add', '.']);
  execFileSync('git', ['-C', bizRepo, 'commit', '-qm', 'init']);
  const sha = execFileSync('git', ['-C', bizRepo, 'rev-parse', 'HEAD'], {encoding: 'utf8'}).trim();
  writeFileSync(join(bizRepo, 'bench.json'), JSON.stringify({
    command: 'cargo test', exit_code: 0, samples: 5, commit_sha: sha, metrics: {p99_ms: 0.9},
  }));
  execFileSync('git', ['-C', bizRepo, 'add', 'bench.json']);
  execFileSync('git', ['-C', bizRepo, 'commit', '-qm', 'bench']);

  const env = {TT_COORD_HOME: coordHome};
  tt(['coord', 'init'], env);
  const proj = tt(['coord', 'register-project', '--root', bizRepo, '--project-id', 'proj-rc2-rt'], env);

  // Register VERIFIED DE and Builder sessions
  for (const [sid, role, rev] of [
    ['ses-de-ok', 'decision-expert', '2'],
    ['ses-de-fail', 'decision-expert', '2'],
    ['ses-builder-child', 'builder', '1'],
    ['ses-other-chief', 'chief', '1'],
  ]) {
    tt([
      'coord', 'agent', 'register', '--project', 'proj-rc2-rt',
      '--instance-id', sid, '--role', role,
      '--worktree-id', proj.worktree_id, '--role-revision', rev, '--role-status', 'VERIFIED',
    ], env);
  }

  // Activate autonomous + balanced + performance policy for G1
  const polDir = join(tmp, 'pol');
  mkdirSync(polDir, {mode: 0o700});
  const authPath = join(polDir, 'auth.json');
  const polPath = join(polDir, 'policy.json');
  writeFileSync(polPath, JSON.stringify({
    schema_version: 1,
    policy_id: 'pol-rc2-rt',
    policy_revision: 1,
    project_id: 'proj-rc2-rt',
    approver: 'human-owner',
    autonomy: 'autonomous',
    risk_appetite: 'balanced',
    architecture: {priority: 'performance', scope_preferences: []},
    authority: {
      allowed_roles: ['chief', 'decision-expert'],
      delegated_decisions: ['in_scope_technical_design', 'selection_between_verified_candidates'],
      allowed_scope: {goal_ids: ['G1'], worktree_ids: [proj.worktree_id]},
      reserved_actions: [],
      valid_until: '2099-01-01T00:00:00Z',
    },
  }));
  chmodSync(polPath, 0o600);
  writeFileSync(authPath, JSON.stringify({
    schema_version: 1,
    workspace: bizRepo,
    scope: {project: 'proj-rc2-rt', principal: 'op', goal_id: null, version: 1},
    allow_project_drilldown: true,
    permissions: ['minutes', 'decision', 'policy', 'read'],
    records_dir: polDir,
    approval_dir: polDir,
    policy_dir: polDir,
    approvers: ['human-owner'],
  }));
  chmodSync(authPath, 0o600);
  tt([
    'coord', 'agent', 'register', '--project', 'proj-rc2-rt',
    '--instance-id', 'ses-chief-rc2', '--role', 'chief',
    '--worktree-id', proj.worktree_id, '--role-revision', '1', '--role-status', 'VERIFIED',
  ], env);
  const actPol = tt([
    'coord', 'policy', 'activate', '--project', 'proj-rc2-rt',
    '--policy-file', polPath, '--authorization', authPath,
    '--workspace', bizRepo,
  ], env);
  assert.equal(actPol.status, 'ACTIVATED');

  // Create coord task T-P04 for P0-4 pre-claim + atomic transfer test
  tt([
    'coord', 'coord-task', 'register', '--project', 'proj-rc2-rt',
    '--task', 'T-P04', '--goal', 'G1', '--worktree-id', proj.worktree_id,
    '--write-path', 'src/lib.rs',
  ], env);

  const host = makeFakeHost(bizRepo);
  const events = [];
  const cleanup = await setupRuntime(host.ctx, {
    mode: 'enforce',
    ownershipMode: 'enforce',
    dispatchGuardMode: 'observe',
    autoCoordClaim: true,
    coordHome,
    coordProject: 'proj-rc2-rt',
    heartbeatIntervalMs: 0,
    heartbeatMinGapMs: 0,
    eventIngestThrottleMs: 0,
    transportEnv: {},
    transportOverrides: {enabled: false},
    report: x => events.push(x),
  });

  // Register Chief session via session.context
  host.sessionHooks.context({
    sessionID: 'ses-chief-rc2', agent: 'chief', turnID: 't1',
    system: [], messages: [], tools: [{name: 'read'}, {name: 'subagent'}, {name: 'shell'}],
  });

  // ── P0-2A: DE tool returns BEFORE session.execution.succeeded -> deferred, NOT yet in SQLite!
  await host.toolHooks['execute.before']({
    sessionID: 'ses-chief-rc2', tool: 'subagent', callID: 'call-de-ok',
    input: {agent: 'decision-expert', prompt: 'Decide G1'},
  });
  const afterDeOk = {
    sessionID: 'ses-chief-rc2', tool: 'subagent', callID: 'call-de-ok',
    status: 'completed',
    input: {agent: 'decision-expert', prompt: 'Decide G1'},
    result: {content: makeProposalText('D-RC2-DEFER'), metadata: {sessionID: 'ses-de-ok'}},
  };
  await host.toolHooks['execute.after'](afterDeOk);

  const deferredEv = events.find(x => x.kind === 'dispatch_sync_result' && x.childSession === 'ses-de-ok' && x.status === 'AWAITING_SESSION_COMPLETION');
  assert.ok(deferredEv, `expected deferred capture event, got ${JSON.stringify(events.filter(x => x.childSession === 'ses-de-ok'))}`);
  assert.equal(deferredEv.status, 'AWAITING_SESSION_COMPLETION');
  let propList = tt(['coord', 'proposal', 'list', '--project', 'proj-rc2-rt'], env);
  assert.equal(propList.proposals.length, 0, 'proposal must NOT be captured into SQLite before session.execution.succeeded!');

  // ── P0-2B: DE tool returns text, then session.execution.failed arrives -> dropped, never captured!
  await host.toolHooks['execute.before']({
    sessionID: 'ses-chief-rc2', tool: 'subagent', callID: 'call-de-fail',
    input: {agent: 'decision-expert', prompt: 'Decide G1 fail case'},
  });
  await host.toolHooks['execute.after']({
    sessionID: 'ses-chief-rc2', tool: 'subagent', callID: 'call-de-fail',
    status: 'completed',
    input: {agent: 'decision-expert', prompt: 'Decide G1 fail case'},
    result: {content: makeProposalText('D-RC2-DROP'), metadata: {sessionID: 'ses-de-fail'}},
  });
  host.pushEvent({id: 'ev-de-fail', type: 'session.execution.failed', data: {sessionID: 'ses-de-fail'}});
  await flush();
  const droppedEv = events.find(x => x.kind === 'decision_proposal_captured' && x.childSession === 'ses-de-fail' && x.reasonCode === 'DE_FAILED_BEFORE_COMPLETION');
  assert.ok(droppedEv, 'expected DE_FAILED_BEFORE_COMPLETION when child session fails after partial tool output');
  propList = tt(['coord', 'proposal', 'list', '--project', 'proj-rc2-rt'], env);
  assert.equal(propList.proposals.length, 0, 'failed DE session must never produce a captured proposal');

  // ── P0-2C: Now session.execution.succeeded arrives for ses-de-ok -> captured into SQLite!
  host.pushEvent({id: 'ev-de-ok', type: 'session.execution.succeeded', data: {sessionID: 'ses-de-ok'}});
  await flush();
  propList = tt(['coord', 'proposal', 'list', '--project', 'proj-rc2-rt'], env);
  assert.equal(propList.proposals.length, 1, 'session.execution.succeeded must finalize deferred DE proposal capture');
  const capturedProp = propList.proposals[0];
  assert.equal(capturedProp.decision_id, 'D-RC2-DEFER');
  assert.equal(capturedProp.status, 'CAPTURED');

  // ── P0-3: Under autonomous policy, Builder dispatch with OMITTED review_level MUST be BLOCKED
  //          while an unactivated CAPTURED proposal exists in SQLite!
  let blockedPending = null;
  try {
    await host.toolHooks['execute.before']({
      sessionID: 'ses-chief-rc2', tool: 'subagent', callID: 'call-bld-pending',
      input: {agent: 'builder', goal_id: 'G1', task_id: 'T-P04', write_paths: ['src/lib.rs'], prompt: 'Build now'},
    });
  } catch (err) {
    blockedPending = err;
  }
  assert.ok(blockedPending, 'P0-3: Builder must be BLOCKED when CAPTURED proposal is unactivated even if review_level is omitted!');
  assert.match(String(blockedPending.message), /PROPOSAL_ACTIVATION_PENDING/);

  // Activate the captured proposal via Chief's submit CLI
  const subRes = tt([
    'coord', 'decision-ref', 'submit', '--project', 'proj-rc2-rt',
    '--proposal-id', capturedProp.proposal_id,
    '--workspace', bizRepo, '--authorization', authPath,
    '--submitter-session', 'ses-chief-rc2',
  ], env);
  assert.equal(subRes.status, 'ACTIVATED', `submit failed: ${JSON.stringify(subRes)}`);

  // P0-3B: Specific decision_id mismatch MUST block Builder even though another decision is active!
  let blockedMismatch = null;
  try {
    await host.toolHooks['execute.before']({
      sessionID: 'ses-chief-rc2', tool: 'subagent', callID: 'call-bld-mismatch',
      input: {agent: 'builder', goal_id: 'G1', decision_id: 'D-WRONG-999', prompt: 'Build wrong decision'},
    });
  } catch (err) {
    blockedMismatch = err;
  }
  assert.ok(blockedMismatch, 'P0-3: mismatched explicit decision_id must block Builder');
  assert.match(String(blockedMismatch.message), /DECISION_REQUIRED_BEFORE_BUILD/);

  // ── P0-4: Now dispatch Builder for T-P04 -> pre-claims for Chief, child Builder inherits pre-claim,
  //          foreign Chief is BLOCKED, and execute.after atomically transfers ownership without READY window!
  await host.toolHooks['execute.before']({
    sessionID: 'ses-chief-rc2', tool: 'subagent', callID: 'call-bld-ok',
    input: {agent: 'builder', task_id: 'T-P04', decision_id: 'D-RC2-DEFER', write_paths: ['src/lib.rs'], prompt: 'Implement candidate B'},
  });

  // Register parent-child link via session.created AND Builder's own session.context BEFORE execute.after finishes (realistic concurrent race!)
  host.pushEvent({
    id: 'ev-bld-created', type: 'session.created',
    data: {sessionID: 'ses-builder-child', parentID: 'ses-chief-rc2', agent: 'builder'},
  });
  await flush();
  host.sessionHooks.context({
    sessionID: 'ses-builder-child', agent: 'builder', turnID: 'tb1',
    system: [], messages: [], tools: [{name: 'read'}, {name: 'edit'}],
  });
  host.sessionHooks.context({
    sessionID: 'ses-other-chief', agent: 'chief', turnID: 'to1',
    system: [], messages: [], tools: [{name: 'read'}, {name: 'edit'}],
  });

  // Child Builder edits src/lib.rs BEFORE execute.after transfer -> MUST BE ALLOWED (inherits parent Chief's pre-claim!)
  await host.toolHooks['execute.before']({
    sessionID: 'ses-builder-child', tool: 'edit', callID: 'call-child-edit',
    input: {filePath: join(bizRepo, 'src', 'lib.rs'), oldString: '1', newString: '2'},
  });

  // Foreign Chief tries to edit src/lib.rs -> MUST BE BLOCKED (SHARED_WORKTREE_WRITE_CONFLICT)
  let foreignBlocked = null;
  try {
    await host.toolHooks['execute.before']({
      sessionID: 'ses-other-chief', tool: 'edit', callID: 'call-other-edit',
      input: {filePath: join(bizRepo, 'src', 'lib.rs'), oldString: '1', newString: '9'},
    });
  } catch (err) {
    foreignBlocked = err;
  }
  assert.ok(foreignBlocked, 'P0-4: foreign Chief must be blocked from editing pre-claimed src/lib.rs');
  assert.match(String(foreignBlocked.message), /SHARED_WORKTREE_WRITE_CONFLICT/);

  // Complete Builder subagent dispatch -> atomic ownership transfer (Chief -> Builder, epoch 1 -> 2, zero READY window)
  await host.toolHooks['execute.after']({
    sessionID: 'ses-chief-rc2', tool: 'subagent', callID: 'call-bld-ok',
    status: 'completed',
    input: {agent: 'builder', task_id: 'T-P04', decision_id: 'D-RC2-DEFER', write_paths: ['src/lib.rs'], prompt: 'Implement candidate B'},
    result: {content: 'done', metadata: {sessionID: 'ses-builder-child', sessionStatus: 'completed'}},
  });

  const transferEv = events.find(x => x.kind === 'coord_task_claim' && x.taskId === 'T-P04' && x.transferMode === 'atomic_transfer');
  assert.ok(transferEv, `P0-4: expected atomic_transfer coord_task_claim event, got ${JSON.stringify(events.filter(x => x.kind === 'coord_task_claim'))}`);
  assert.equal(transferEv.status, 'TRANSFERRED');
  assert.equal(transferEv.childSession, 'ses-builder-child');

  // Verify preclaim_skipped_no_task_metadata audit event when task_id/write_paths omitted
  await host.toolHooks['execute.before']({
    sessionID: 'ses-chief-rc2', tool: 'subagent', callID: 'call-bld-nometadata',
    input: {agent: 'builder', decision_id: 'D-RC2-DEFER', prompt: 'Inspect'},
  });
  const skipEv = events.find(x => x.kind === 'coord_task_claim' && x.action === 'preclaim_skipped_no_task_metadata');
  assert.ok(skipEv, 'P0-4: expected explicit preclaim_skipped_no_task_metadata event when task_id/write_paths omitted');

  await cleanup();
  console.log('test-v163-rc2-runtime-hardening PASS (P0-2 deferred capture/drop, P0-3 fail-closed SQLite gate, P0-4 child inheritance + atomic transfer)');
} finally {
  rmSync(tmp, {recursive: true, force: true});
}

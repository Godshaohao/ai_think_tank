import assert from 'node:assert/strict';
import {mkdtempSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {setupRuntime} from '../.opencode/plugins/thinktank-runtime/runtime.mjs';
import {decide, normalizeRetryPolicy, classifyError, parseRetryAfterMs} from '../.opencode/plugins/thinktank-runtime/retry.mjs';
import {
  DISPATCH_STATES,
  dispatchLedger,
  evaluateLayeredRecovery,
  sanitizeForEventLog,
} from '../.opencode/plugins/thinktank-runtime/dispatch.mjs';
import {checkpoint, recover} from '../.opencode/plugins/thinktank-runtime/recovery.mjs';
import {ledger as taskGuardLedger} from '../.opencode/plugins/thinktank-runtime/task-guard.mjs';

function readEvents(root) {
  const raw = readFileSync(join(root, '.thinktank/runtime-v2/events.jsonl'), 'utf8').trim();
  return raw ? raw.split('\n').map(l => JSON.parse(l)) : [];
}

// 1. Recovery after initial 504 + exponential backoff with jitter + 429 Retry-After + non-retryable exclusions
{
  const ws = mkdtempSync(join(tmpdir(), 'tt-res-504-'));
  const hooks = {};
  const domain = {hook: async (n, f) => { hooks[n] = f; return {dispose: async () => {}}; }};
  const ctx = {
    app: {version: '2.5.0'},
    location: {directory: ws},
    tool: domain,
    session: domain,
    event: {async *subscribe() {}},
  };
  let stop;
  try {
    // Deterministic random=0.5 gives exact center of jitter window (5000, 10000, 20000, ...)
    stop = await setupRuntime(ctx, {mode: 'enforce', taskMode: 'enforce', random: () => 0.5, report: () => {}});

    // 1a. Initial 504 -> retry #1 (attempt=2) backs off ~5s and recovers
    await hooks['model.request']({sessionID: 's_504', kind: 'chat'});
    const r504 = {sessionID: 's_504', attempt: 2, error: {status: 504, message: 'Gateway Timeout'}, decision: {retry: true, delay: 100}};
    await hooks.retry(r504);
    assert.equal(r504.decision.retry, true);
    assert.equal(r504.decision.delay, 5000);

    // 1b. Two consecutive ECONNRESET -> retry #1 (5s), retry #2 (10s), then succeeds
    await hooks['model.request']({sessionID: 's_reset', kind: 'chat'});
    const r1 = {sessionID: 's_reset', attempt: 2, error: {type: 'provider.transport', code: 'ECONNRESET', message: 'socket closed'}, decision: {retry: true, delay: 0}};
    await hooks.retry(r1);
    assert.equal(r1.decision.retry, true);
    assert.equal(r1.decision.delay, 5000);

    await hooks['model.request']({sessionID: 's_reset', kind: 'chat'});
    const r2 = {sessionID: 's_reset', attempt: 3, error: {type: 'provider.transport', code: 'ECONNRESET', message: 'socket closed'}, decision: {retry: true, delay: 0}};
    await hooks.retry(r2);
    assert.equal(r2.decision.retry, true);
    assert.equal(r2.decision.delay, 10000);

    // 1c. Jitter bounds check (random=0 -> -20% = 4000ms; random=1 -> +20% = 6000ms)
    const low = decide({attempt: 2, error: {status: 504}, decision: {retry: true, delay: 0}}, undefined, {random: () => 0});
    const high = decide({attempt: 2, error: {status: 504}, decision: {retry: true, delay: 0}}, undefined, {random: () => 1});
    assert.equal(low.decision.delay, 4000);
    assert.equal(high.decision.delay, 6000);

    // 1d. 429 honors Retry-After (both numeric seconds and HTTP-date)
    const r429Sec = decide({
      attempt: 2,
      error: {status: 429, headers: {'Retry-After': '17'}},
      decision: {retry: true, delay: 1000},
    });
    assert.equal(r429Sec.action, 'BACKOFF');
    assert.equal(r429Sec.decision.delay, 17000);
    assert.equal(r429Sec.retryAfterMs, 17000);

    const fixedNow = Date.parse('2026-12-19T12:00:00Z');
    const r429Date = parseRetryAfterMs({headers: {'retry-after': 'Sat, 19 Dec 2026 12:00:25 GMT'}}, fixedNow);
    assert.equal(r429Date, 25000);

    // 1e. Auth errors (401/403), policy rejections, and context overflow NEVER enter network retry
    for (const err of [
      {status: 401, message: 'Unauthorized'},
      {status: 403, message: 'Forbidden'},
      {message: 'ThinkTank REPLAN_REQUIRED: task paused'},
      {message: 'ThinkTank POLICY_REJECTION: oversize'},
      {status: 413, message: 'maximum context length exceeded'},
      {message: 'prompt is too long: token limit reached'},
    ]) {
      const cls = classifyError(err);
      assert.equal(cls.retryable, false, `expected non-retryable: ${JSON.stringify(err)}`);
      const d = decide({attempt: 2, error: err, decision: {retry: true, delay: 100}});
      assert.equal(d.action, 'STOP');
      assert.equal(d.decision.retry, false);
      assert.equal(d.retryExhausted, false);
    }

    // 1f. Anti-multiplication: if SDK/host already fired 5 actual requests (max_retries=4), even a reset attempt=2 MUST stop
    for (let i = 0; i < 5; i++) {
      await hooks['model.request']({sessionID: 's_mult', kind: 'chat'});
    }
    const mult = {sessionID: 's_mult', attempt: 2, error: {status: 504}, decision: {retry: true, delay: 0}};
    await hooks.retry(mult);
    assert.equal(mult.decision.retry, false);

    // 1g. Verify events.jsonl persisted retry decisions
    const evs = readEvents(ws);
    assert(evs.some(e => e.kind === 'retry' && e.session === 's_504' && e.delay === 5000));
    assert(evs.some(e => e.kind === 'retry' && e.session === 's_reset' && e.delay === 10000));
    assert(evs.some(e => e.kind === 'retry' && e.session === 's_mult' && e.retryExhausted === true));
    console.log('PASS: 504 recovery, 2x ECONNRESET recovery, jitter, 429 Retry-After, non-retryables, anti-multiplication');
  } finally {
    await stop?.();
    rmSync(ws, {recursive: true, force: true});
  }
}

// 2. Retry exhaustion -> Layer 2 Session Recovery + Task ID & rejection inheritance + cumulative budget exhaustion
{
  const ws = mkdtempSync(join(tmpdir(), 'tt-res-exhaust-'));
  const hooks = {};
  const runtimeEvents = [];
  const domain = {hook: async (n, f) => { hooks[n] = f; return {dispose: async () => {}}; }};
  const ctx = {
    app: {version: '2.5.0'},
    location: {directory: ws},
    tool: domain,
    session: domain,
    event: {async *subscribe() {}},
  };
  let stop;
  try {
    stop = await setupRuntime(ctx, {
      mode: 'enforce',
      taskMode: 'enforce',
      strictOrchestration: true,
      random: () => 0.5,
      report: info => runtimeEvents.push(info),
      recoveryAdapter: null,
    });

    // Exhaust all 4 extra retries (attempts 2..5 retry; attempt 6 exhausts and triggers Session Recovery)
    for (let attempt = 2; attempt <= 5; attempt++) {
      await hooks['model.request']({sessionID: 's_ex', kind: 'chat'});
      const ev = {sessionID: 's_ex', attempt, error: {code: 'ECONNRESET'}, decision: {retry: true, delay: 0}};
      await hooks.retry(ev);
      assert.equal(ev.decision.retry, true, `attempt ${attempt} should retry`);
    }
    await hooks['model.request']({sessionID: 's_ex', kind: 'chat'});
    const exhausted = {sessionID: 's_ex', attempt: 6, error: {code: 'ECONNRESET'}, decision: {retry: true, delay: 0}};
    await hooks.retry(exhausted);
    assert.equal(exhausted.decision.retry, false);
    assert(runtimeEvents.some(info => info.kind === 'recovery_evidence' &&
      info.code === 'RECOVERY_UNAVAILABLE' && (info.session === 's_ex' || info.oldSession === 's_ex')));
    assert(!runtimeEvents.some(info => info.phase === 'STARTED' || info.phase === 'SUCCEEDED'));

    // Perform actual checkpoint + Session Recovery inheriting Task ID and prior Task Guard rejection count
    const dir = join(ws, '.thinktank/runtime-v2');
    const tg = taskGuardLedger(dir);
    tg.bind('s_ex', 'T_REC_1', {goalId: 'G99', agent: 'builder', parentSessionId: 'chief_99'});
    // Record 1 policy rejection on s_ex before crash
    const rej1 = tg.check('s_ex', {allowed: false, tool: 'write', bytes: 50000, limit: 32768}, {enforce: true, tool: 'write'});
    assert.equal(rej1.code, 'SPLIT_REQUIRED');
    assert.equal(rej1.rejections, 1);

    writeFileSync(join(ws, 'work.txt'), 'checkpoint-evidence\n');
    const cpPath = join(ws, '.thinktank/checkpoint-T_REC_1.json');
    await checkpoint(ws, cpPath, {
      taskID: 'T_REC_1',
      goalID: 'G99',
      oldSession: 's_ex',
      parentSession: 'chief_99',
      goal: 'Recover after transient network exhaustion',
      next: 'Finish module B',
      acceptance: 'unit tests pass',
      files: ['work.txt'],
      sessions: ['s_ex'],
      agent: 'builder',
      model: 'default',
    });

    const submitted = [];
    const recovered = await recover(cpPath, {
      quiescent: async () => true,
      create: async () => 's_ex_new',
      submit: async (id, payload) => submitted.push({id, payload}),
    }, {
      confirmed: true,
      taskLedger: tg,
      eventDir: dir,
      budget: {elapsedMs: 12000, recordedInput: 50000, maxRecordedInput: 500000, progressedSinceLastRecovery: true},
    });
    assert.equal(recovered.phase, 'SUBMITTED');
    assert.equal(recovered.newSession, 's_ex_new');
    assert.equal(submitted.length, 1);

    // New session inherited T_REC_1 AND its 1 previous rejection (next oversize becomes rejection #2 -> REVIEW_REQUIRED!)
    const rej2 = tg.check('s_ex_new', {allowed: false, tool: 'edit', bytes: 50000, limit: 32768}, {enforce: true, tool: 'edit'});
    assert.equal(rej2.task, 'T_REC_1');
    assert.equal(rej2.rejections, 2);
    assert.equal(rej2.code, 'REVIEW_REQUIRED');

    // Cumulative recovery budget exhaustion gates (count, time, tokens, unknown usage, no progress)
    assert.equal(evaluateLayeredRecovery({layer: 'SESSION_RECOVERY', recoveriesUsed: 2, policy: {max_session_recoveries: 2}}).code, 'RECOVERY_BUDGET_EXHAUSTED');
    assert.equal(evaluateLayeredRecovery({layer: 'SESSION_RECOVERY', elapsedMs: 2000000, policy: {max_recovery_elapsed_ms: 1800000}}).code, 'RECOVERY_TIME_EXHAUSTED');
    assert.equal(evaluateLayeredRecovery({layer: 'SESSION_RECOVERY', recordedInput: 600000, maxRecordedInput: 500000}).code, 'RECOVERY_TOKEN_EXHAUSTED');
    assert.equal(evaluateLayeredRecovery({layer: 'SESSION_RECOVERY', recordedInput: null, maxRecordedInput: 500000}).code, 'RECOVERY_USAGE_UNKNOWN');
    assert.equal(evaluateLayeredRecovery({layer: 'SESSION_RECOVERY', recoveriesUsed: 1, progressedSinceLastRecovery: false, policy: {max_session_recoveries: 3}}).code, 'RECOVERY_NO_PROGRESS');

    const evs = readEvents(ws);
    assert(evs.some(e => e.kind === 'session_recovery_triggered' && e.session === 's_ex'));
    assert(evs.some(e => e.kind === 'recovery_evidence' && e.outcome === 'SUBMITTED' && e.newSession === 's_ex_new'));
    console.log('PASS: retry exhaustion -> Session Recovery, Task ID/rejection inheritance, cumulative budget gates');
  } finally {
    await stop?.();
    rmSync(ws, {recursive: true, force: true});
  }
}

// 3. Deterministic 7-state dispatch ledger, disconnect before delegation, lost receipt after delegation, duplicate dispatch guard
{
  assert.deepEqual(DISPATCH_STATES, [
    'PLANNED', 'DISPATCHING', 'DISPATCHED', 'DISPATCH_UNKNOWN', 'DISPATCH_FAILED', 'RUNNING', 'COMPLETED',
  ]);
  const ws = mkdtempSync(join(tmpdir(), 'tt-res-dispatch-'));
  const hooks = {};
  const domain = {hook: async (n, f) => { hooks[n] = f; return {dispose: async () => {}}; }};
  const ctx = {
    app: {version: '2.5.0'},
    location: {directory: ws},
    tool: domain,
    session: domain,
    event: {async *subscribe() {}},
  };
  let stop;
  try {
    stop = await setupRuntime(ctx, {mode: 'enforce', taskMode: 'enforce', strictOrchestration: true, report: () => {}});
    const dir = join(ws, '.thinktank/runtime-v2');
    const dl = dispatchLedger(dir);
    const tg = taskGuardLedger(dir);

    // 3a. Disconnect BEFORE delegation: confirmed not_found -> DISPATCH_FAILED -> safe single re-dispatch
    dl.plan({dispatchId: 'd_before', goalId: 'G1', taskId: 'T_B1', parentSessionId: 'chief_1', agent: 'builder'});
    dl.transition('d_before', 'DISPATCHING');
    dl.transition('d_before', 'DISPATCH_UNKNOWN', {error: 'ECONNRESET before host accepted'});
    const rBefore = await dl.reconcile('d_before', async () => ({status: 'not_found'}));
    assert.equal(rBefore.action, 'SAFE_TO_REDISPATCH');
    assert.equal(rBefore.canRedispatch, true);
    assert.equal(dl.get('d_before').state, 'DISPATCH_FAILED');
    // Now safe to re-dispatch
    dl.transition('d_before', 'DISPATCHING');
    dl.transition('d_before', 'DISPATCHED', {childSessionId: 'b_session_1'});
    dl.transition('d_before', 'RUNNING');
    dl.transition('d_before', 'COMPLETED');
    assert.equal(dl.get('d_before').attempts, 2);

    // 3b. Lost receipt AFTER delegation: host already created child -> ADOPT_EXISTING (NO duplicate Builder!)
    dl.plan({dispatchId: 'd_lost', goalId: 'G1', taskId: 'T_B2', parentSessionId: 'chief_1', agent: 'builder'});
    dl.transition('d_lost', 'DISPATCHING');
    dl.transition('d_lost', 'DISPATCH_UNKNOWN', {error: 'ECONNRESET after host created child'});
    const rLost = await dl.reconcile('d_lost', async () => ({
      status: 'found', childSessionId: 'b_session_2', completed: false,
    }), {taskLedger: tg});
    assert.equal(rLost.action, 'ADOPT_EXISTING');
    assert.equal(rLost.canRedispatch, false);
    assert.equal(rLost.childSessionId, 'b_session_2');
    assert.equal(dl.get('d_lost').state, 'RUNNING');
    // Re-dispatching an active/running dispatch is strictly forbidden
    assert.throws(() => dl.transition('d_lost', 'DISPATCHING'), /illegal dispatch transition/);
    // Also blocked via Runtime V2 execute.before hook
    await assert.rejects(
      async () => hooks['execute.before']({
        sessionID: 'chief_1',
        tool: 'subagent',
        input: {dispatch_id: 'd_lost', agent: 'builder', task_id: 'T_B2'},
      }),
      /DUPLICATE_DISPATCH_BLOCKED/,
    );

    // 3c. Uncertain host query -> stays DISPATCH_UNKNOWN, pauses reconciliation (canRedispatch=false)
    dl.plan({dispatchId: 'd_uncertain', goalId: 'G1', taskId: 'T_B3', parentSessionId: 'chief_1', agent: 'builder'});
    dl.transition('d_uncertain', 'DISPATCHING');
    const rUncertain = await dl.reconcile('d_uncertain', async () => { throw new Error('ECONNRESET on query'); });
    assert.equal(rUncertain.action, 'PAUSE_UNCERTAIN');
    assert.equal(rUncertain.canRedispatch, false);
    assert.equal(dl.get('d_uncertain').state, 'DISPATCH_UNKNOWN');

    // 3d. Log sanitization: secrets and full business source code never reach events.jsonl
    const clean = sanitizeForEventLog({
      authorization: 'Bearer ghp_superSecretToken1234567890',
      api_key: 'sk-live-secret1234567890',
      note: 'Bearer mySecretValue',
      content: 'const proprietary = "FULL_BUSINESS_SOURCE_CODE";',
      command: 'echo TOP_SECRET_COMMAND',
      safe: 'dispatch_ok',
    });
    assert.equal(clean.authorization, '[REDACTED]');
    assert.equal(clean.api_key, '[REDACTED]');
    assert.equal(clean.note, '[REDACTED]');
    assert(clean.content.startsWith('[OMITTED:'));
    assert(clean.command.startsWith('[OMITTED:'));
    assert.equal(clean.safe, 'dispatch_ok');

    // 3e. Preserve normal interactive usage (auto_session) & read-only diagnostics (no UNBOUND deadlock)
    await hooks['execute.before']({sessionID: 'interactive_new', tool: 'bash', input: {command: 'git status'}});

    // Verify all dispatch events persisted to events.jsonl cleanly without secret/code leakage
    const rawLog = readFileSync(join(dir, 'events.jsonl'), 'utf8');
    assert(rawLog.includes('"kind":"dispatch_intent"'));
    assert(rawLog.includes('"kind":"dispatch_state"'));
    assert(rawLog.includes('"kind":"dispatch_reconcile"'));
    assert(!rawLog.includes('FULL_BUSINESS_SOURCE_CODE'));
    assert(!rawLog.includes('ghp_superSecretToken'));
    console.log('PASS: 7-state dispatch ledger, disconnect before/after delegation, duplicate guard, log sanitization, auto_session preserved');
  } finally {
    await stop?.();
    rmSync(ws, {recursive: true, force: true});
  }
}

// 4. Configurable attempt_base=1 compatibility check (if real host uses 1-based retry index)
{
  const p = normalizeRetryPolicy({max_retries: 4, initial_delay_ms: 5000, attempt_base: 1});
  const first = decide({attempt: 1, error: {status: 504}, decision: {retry: true, delay: 0}}, p, {random: () => 0.5});
  assert.equal(first.action, 'BACKOFF');
  assert.equal(first.retryIndex, 1);
  assert.equal(first.decision.delay, 5000);
  const fifth = decide({attempt: 5, error: {status: 504}, decision: {retry: true, delay: 0}}, p, {random: () => 0.5});
  assert.equal(fifth.action, 'STOP');
  assert.equal(fifth.retryExhausted, true);
  console.log('PASS: attempt_base=1 configurable host retry convention');
}

// 5. Missing callID fallback, auto DISPATCHED -> RUNNING -> COMPLETED backfill unlocking P2 Builder, and admin.mjs dispatch CLI
{
  const {execFileSync} = await import('node:child_process');
  const ws = mkdtempSync(join(tmpdir(), 'tt-res-backfill-'));
  const hooks = {};
  const eventQueue = [];
  let wake = null;
  let closed = false;
  const push = ev => { eventQueue.push(ev); if (wake) { const w = wake; wake = null; w(); } };
  const domain = {hook: async (n, f) => { hooks[n] = f; return {dispose: async () => {}}; }};
  const ctx = {
    app: {version: '2.5.0'},
    location: {directory: ws},
    tool: domain,
    session: domain,
    event: {
      async *subscribe() {
        while (!closed || eventQueue.length) {
          if (!eventQueue.length) { await new Promise(r => { wake = r; }); continue; }
          yield eventQueue.shift();
        }
      },
    },
  };
  let stop;
  try {
    stop = await setupRuntime(ctx, {mode: 'enforce', taskMode: 'enforce', strictOrchestration: true, report: () => {}});
    const dir = join(ws, '.thinktank/runtime-v2');
    const dl = dispatchLedger(dir);
    const tg = taskGuardLedger(dir);
    tg.bind('chief_p', 'coord_p', {agent: 'chief'});

    // 5a. Subagent dispatch WITHOUT callID (like real OpenCode 2.5.0) succeeds without DISPATCH_IDENTITY_UNAVAILABLE
    await hooks['execute.before']({tool: 'subagent', sessionID: 'chief_p', agent: 'chief', input: {agent: 'builder'}});
    await hooks['execute.after']({
      tool: 'subagent', sessionID: 'chief_p', agent: 'chief', input: {agent: 'builder'},
      status: 'completed', result: {metadata: {sessionID: 'child_p1'}},
    });
    assert.equal(dl.list().length, 1);
    assert.equal(dl.list()[0].state, 'DISPATCHED');

    // While child_p1 is still DISPATCHED, duplicate same-role dispatch is still blocked
    await assert.rejects(
      async () => hooks['execute.before']({tool: 'subagent', sessionID: 'chief_p', agent: 'chief', input: {agent: 'builder'}}),
      /DUPLICATE_DISPATCH_BLOCKED/,
    );

    // 5b. Host emits started -> succeeded for child_p1 -> auto backfills RUNNING -> COMPLETED and unlocks P2 Builder!
    push({id: 'ev-start-p1', type: 'session.execution.started', data: {sessionID: 'child_p1'}});
    await new Promise(r => setTimeout(r, 30));
    assert.equal(dl.list()[0].state, 'RUNNING');
    push({id: 'ev-done-p1', type: 'session.execution.succeeded', data: {sessionID: 'child_p1'}});
    await new Promise(r => setTimeout(r, 30));
    assert.equal(dl.list()[0].state, 'COMPLETED');

    // Now P2 Builder dispatch succeeds cleanly AND handles sync succeeded-before-execute.after ordering!
    await hooks['execute.before']({tool: 'subagent', sessionID: 'chief_p', agent: 'chief', input: {agent: 'builder'}});
    push({id: 'ev-done-p2-early', type: 'session.execution.succeeded', data: {sessionID: 'child_p2'}});
    await new Promise(r => setTimeout(r, 30));
    await hooks['execute.after']({
      tool: 'subagent', sessionID: 'chief_p', agent: 'chief', input: {agent: 'builder'},
      status: 'completed', result: {metadata: {sessionID: 'child_p2'}},
    });
    const p2Row = dl.list().find(r => r.child_session_id === 'child_p2');
    assert.equal(p2Row?.state, 'COMPLETED');

    // 5c. admin.mjs dispatch-status & dispatch-close-stale clean up legacy dangling DISPATCHED entries
    dl.plan({dispatchId: 'disp_legacy', taskId: 'T_LEG', parentSessionId: 'chief_p', agent: 'builder'});
    dl.transition('disp_legacy', 'DISPATCHING');
    dl.transition('disp_legacy', 'DISPATCHED', {childSessionId: 'old_dangling'});
    const {fileURLToPath} = await import('node:url');
    const adminPath = fileURLToPath(new URL('../.opencode/plugins/thinktank-runtime/admin.mjs', import.meta.url));
    const closedOut = JSON.parse(execFileSync('node', [adminPath, ws, 'dispatch-close-stale', 'COMPLETED', 'verified_finished'], {encoding: 'utf8'}));
    assert.equal(closedOut.closed, 1);
    assert.equal(dl.get('disp_legacy').state, 'COMPLETED');
    console.log('PASS: missing callID fallback, auto DISPATCHED->RUNNING->COMPLETED backfill (async & sync), admin.mjs dispatch-close-stale');
  } finally {
    closed = true;
    if (wake) wake();
    await stop?.();
    rmSync(ws, {recursive: true, force: true});
  }
}

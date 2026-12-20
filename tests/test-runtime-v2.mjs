import assert from 'node:assert/strict';
import {mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {setupRuntime} from '../.opencode/plugins/thinktank-runtime/runtime.mjs';

const root = mkdtempSync(join(tmpdir(), 'tt-v2-'));
let hooks = {}, disposed = 0, events = [];
const domain = {hook: async (n, f) => { hooks[n] = f; return {dispose: async () => { disposed++; }}; }};
const ctx = {
  app: {version: '2.5.0'},
  location: {directory: root},
  tool: domain,
  session: domain,
  event: {
    async *subscribe() {
      yield {id: '1', type: 'session.step.ended', data: {sessionID: 's', agent: 'chief', tokens: {input: 128000}}};
      yield {id: '1', type: 'session.step.ended', data: {sessionID: 's', tokens: {input: 128000}}};
      yield {id: '2', type: 'session.step.failed', data: {sessionID: 's', error: {type: 'provider.transport', message: 'ECONNRESET'}}};
    },
  },
};

try {
  assert.equal(await setupRuntime(ctx, {mode: 'disabled'}), undefined);
  let stop = await setupRuntime(ctx, {mode: 'observe', report: x => events.push(x)});
  let e = {tool: 'write', input: {content: 'x'.repeat(40000)}};
  await hooks['execute.before'](e);
  assert(events.some(x => x.action === 'BLOCK'));
  await stop();
  assert.equal(disposed, 7);

  hooks = {};
  stop = await setupRuntime(ctx, {mode: 'enforce', report: x => events.push(x)});
  await hooks['execute.before']({tool: 'write', input: {content: 'x'.repeat(5000)}});
  await assert.rejects(async () => hooks['execute.before'](e), /SPLIT_REQUIRED/);
  let raw = '中'.repeat(14000) + 'END';
  let out = {tool: 'bash', status: 'completed', result: {content: [{type: 'text', text: raw}], metadata: {exit: 7}}};
  await hooks['execute.after'](out);
  assert(Buffer.byteLength(out.result.content[0].text) <= 4096);
  assert(out.result.content[0].text.endsWith('END'));
  assert.equal(out.result.metadata.exit, 7);
  let dir = join(root, '.thinktank/runtime-v2');
  const evidenceFile = readdirSync(dir).find(f => f.endsWith('.json'));
  assert(evidenceFile, 'evidence json should exist');
  assert.equal(JSON.parse(readFileSync(join(dir, evidenceFile), 'utf8'))[0].text, raw);
  assert(readdirSync(dir).includes('events.jsonl'), 'events.jsonl should persist runtime events');
  let mixed = {tool: 'read', status: 'completed', result: {content: [{type: 'file', uri: 'file:///x'}]}};
  await hooks['execute.after'](mixed);
  assert.equal(mixed.result.content[0].type, 'file');
  // Under max_retries=2, attempt 3 (2nd retry) retries with backoff, while attempt 4 (3rd retry) stops & escalates.
  let retryOk = {sessionID: 's', attempt: 3, error: {status: 503}, decision: {retry: true, delay: 1}};
  await hooks.retry(retryOk);
  assert.equal(retryOk.decision.retry, true);
  assert(retryOk.decision.delay >= 8000);
  let retryStop = {sessionID: 's', attempt: 4, error: {status: 503}, decision: {retry: true, delay: 1}};
  await hooks.retry(retryStop);
  assert.equal(retryStop.decision.retry, false);
  await stop();
  assert(events.some(x => x.action === 'COMPACT_AT_BOUNDARY'));
  assert(events.some(x => x.kind === 'failure' && x.code === 'PROVIDER_TRANSPORT_ERROR'));
  assert.equal(events.filter(x => x.kind === 'context').length, 2);
  await assert.rejects(() => setupRuntime({...ctx, app: {version: '1.0'}}, {mode: 'observe'}), /version/);
  console.log('PASS: disabled, observe, enforce, V2 registration, dedup, UTF8 evidence, metadata, retry, cleanup, version');
} finally {
  rmSync(root, {recursive: true, force: true});
}

// Runtime V2 + Task Guard integration: auto_session, distinct errors, protected ledger write, state corruption, strict reject
{
  const ws = mkdtempSync(join(tmpdir(), 'tt-v2-tg-'));
  let localHooks = {};
  const reports = [];
  const localDomain = {hook: async (n, f) => { localHooks[n] = f; return {dispose: async () => {}}; }};
  let releaseCreate;
  const createReady = new Promise(r => { releaseCreate = r; });
  const localCtx = {
    app: {version: '2.5.0'},
    location: {directory: ws},
    tool: localDomain,
    session: localDomain,
    event: {
      async *subscribe() {
        yield {id: 'ev-c0', type: 'session.created', data: {sessionID: 'chief_1', agent: 'chief', goalID: 'G42'}};
        await createReady;
        yield {id: 'ev-b1', type: 'session.created', data: {sessionID: 'builder_1', parentID: 'chief_1', agent: 'builder'}};
        yield {id: 'ev-b2', type: 'session.created', data: {sessionID: 'builder_2', parentID: 'chief_1', agent: 'builder'}};
      },
    },
  };
  let stop;
  try {
    stop = await setupRuntime(localCtx, {
      mode: 'enforce',
      taskMode: 'enforce',
      strictOrchestration: true,
      report: x => reports.push(x),
    });
    // Interactive short ls command on brand-new session is ALLOWED (fixes UNBOUND deadlock)
    await localHooks['execute.before']({
      sessionID: 'builder_1',
      tool: 'bash',
      input: {command: 'ls -la; echo "---"; find . -maxdepth 2 -iname "*.md" | head -50'},
    });
    // Now delayed session.created arrives
    releaseCreate();
    await new Promise(r => setTimeout(r, 30));

    // Model attempting to directly overwrite runtime-v2 ledger is blocked
    await assert.rejects(
      async () => localHooks['execute.before']({
        sessionID: 'builder_1',
        tool: 'write',
        input: {path: '.thinktank/runtime-v2/task-guard.json', content: '{}'},
      }),
      /PROTECTED_STATE_WRITE/,
    );

    // 3 cross-tool oversize rejections produce distinct error codes
    const bigWrite = {sessionID: 'builder_1', tool: 'write', input: {path: 'a.txt', content: 'x'.repeat(40000)}};
    const bigEdit = {sessionID: 'builder_1', tool: 'edit', input: {path: 'a.txt', newString: 'x'.repeat(40000)}};
    const bigBash = {sessionID: 'builder_1', tool: 'bash', input: {command: 'echo ' + 'x'.repeat(20000)}};
    await assert.rejects(async () => localHooks['execute.before'](bigWrite), /ThinkTank SPLIT_REQUIRED/);
    await assert.rejects(async () => localHooks['execute.before'](bigEdit), /ThinkTank REVIEW_REQUIRED/);
    await assert.rejects(async () => localHooks['execute.before'](bigBash), /ThinkTank REPLAN_REQUIRED/);

    // Paused builder_1 still allowed to run read-only diagnostics, while independent builder_2 & chief can still work
    await localHooks['execute.before']({sessionID: 'builder_1', tool: 'bash', input: {command: 'git status'}});
    await localHooks['execute.before']({sessionID: 'builder_2', tool: 'write', input: {path: 'b.txt', content: 'ok'}});
    await localHooks['execute.before']({sessionID: 'chief_1', tool: 'bash', input: {command: 'ls -la'}});

    await stop();

    // Strict reject mode rejects unbound session with explicit UNBOUND code
    localHooks = {};
    stop = await setupRuntime(localCtx, {
      mode: 'enforce',
      taskMode: 'enforce',
      strictOrchestration: true,
      unboundPolicy: 'reject',
      report: x => reports.push(x),
    });
    await assert.rejects(
      async () => localHooks['execute.before']({sessionID: 'never_bound', tool: 'bash', input: {command: 'ls'}}),
      /ThinkTank UNBOUND/,
    );
    await stop();

    // Corrupted ledger -> STATE_UNAVAILABLE in enforce, non-blocking error in observe
    writeFileSync(join(ws, '.thinktank/runtime-v2/task-guard.json'), '{broken', {mode: 0o600});
    localHooks = {};
    stop = await setupRuntime(localCtx, {mode: 'enforce', taskMode: 'enforce', strictOrchestration: true, report: x => reports.push(x)});
    await assert.rejects(
      async () => localHooks['execute.before']({sessionID: 'builder_1', tool: 'bash', input: {command: 'ls'}}),
      /ThinkTank STATE_UNAVAILABLE/,
    );
    await stop();

    localHooks = {};
    stop = await setupRuntime(localCtx, {mode: 'observe', taskMode: 'observe', strictOrchestration: true, report: x => reports.push(x)});
    await localHooks['execute.before']({sessionID: 'builder_1', tool: 'bash', input: {command: 'ls'}});
    assert(reports.some(r => r.kind === 'task_guard_error' && r.code === 'STATE_UNAVAILABLE'));
    await stop();
    console.log('PASS: runtime-v2 + task-guard auto_session, delayed create, protected ledger, error separation, strict reject, state corruption');
  } finally {
    await stop?.();
    rmSync(ws, {recursive: true, force: true});
  }
}

// Default enforce lightweight core (strictOrchestration=false by default):
// Never locks out Chief shell/docs edits, never escalates single-shot SPLIT_REQUIRED into permanent pause,
// never blocks subagent dispatch even if legacy task-guard.json / dispatch-state.json exist on disk.
{
  const ws = mkdtempSync(join(tmpdir(), 'tt-v2-light-'));
  const localHooks = {};
  const reports = [];
  const localDomain = {hook: async (n, f) => { localHooks[n] = f; return {dispose: async () => {}}; }};
  const localCtx = {
    app: {version: '2.5.0'},
    location: {directory: ws},
    tool: localDomain,
    session: localDomain,
    event: {async *subscribe() {}},
  };
  let stop;
  try {
    // Seed legacy dirty ledgers (owned tasks + 7 dangling DISPATCHED entries) to prove default enforce ignores them
    stop = await setupRuntime(localCtx, {mode: 'enforce', taskMode: 'enforce', report: x => reports.push(x)});
    const loaded = reports.find(r => r.kind === 'loaded');
    assert.equal(loaded?.strictOrchestration, false);
    assert.equal(loaded?.recoveryExecutor, false);
    const rtDir = join(ws, '.thinktank/runtime-v2');
    writeFileSync(join(rtDir, 'task-guard.json'), JSON.stringify({
      version: 2,
      tasks: {legacy: {task_id: 'legacy', owner_role: 'builder', delegated_by: 'chief_1', rejections: 99}},
      sessions: {chief_1: {task_id: 'coord', agent: 'chief'}},
    }), {mode: 0o600});
    writeFileSync(join(rtDir, 'dispatch-state.json'), JSON.stringify({
      version: 1,
      dispatches: {d1: {dispatch_id: 'd1', parent_session_id: 'chief_1', agent: 'builder', state: 'DISPATCHED'}},
    }), {mode: 0o600});

    // 1. Chief shell commands with flags, pipes, &&, redirects all succeed without TASK_OWNER_REQUIRED
    await localHooks['execute.before']({
      sessionID: 'chief_1', agent: 'chief', tool: 'bash',
      input: {command: 'ls -la /proj/work; echo ---; ls -la /proj/work/docs 2>/dev/null | head -40'},
    });
    await localHooks['execute.before']({
      sessionID: 'chief_1', agent: 'chief', tool: 'bash',
      input: {command: 'find /proj/work -maxdepth 3 -name "*.md" -newermt "-7 days" 2>/dev/null | head -40'},
    });
    await localHooks['execute.before']({
      sessionID: 'chief_1', agent: 'chief', tool: 'bash',
      input: {command: 'cd /proj/work && wc -l .thinktank/runtime-v2/events.jsonl && tail -c 6000 .thinktank/runtime-v2/events.jsonl'},
    });

    // 2. Chief editing docs/GOAL_M1.md and docs/M1_DISPATCH.md succeeds without TASK_OWNER_REQUIRED
    await localHooks['execute.before']({
      sessionID: 'chief_1', agent: 'chief', tool: 'edit',
      input: {path: 'docs/GOAL_M1.md', oldString: 'a', newString: 'b'},
    });
    await localHooks['execute.before']({
      sessionID: 'chief_1', agent: 'chief', tool: 'write',
      input: {path: 'docs/M1_DISPATCH.md', content: '# Dispatch Plan\n'},
    });

    // 3. Three consecutive oversized calls each return stateless SPLIT_REQUIRED, and 4th normal write STILL succeeds!
    for (let i = 0; i < 3; i++) {
      await assert.rejects(
        async () => localHooks['execute.before']({
          sessionID: 'builder_x', agent: 'builder', tool: 'write',
          input: {path: 'big.py', content: 'x'.repeat(40000)},
        }),
        /ThinkTank SPLIT_REQUIRED/,
      );
    }
    await localHooks['execute.before']({
      sessionID: 'builder_x', agent: 'builder', tool: 'write',
      input: {path: 'small.py', content: 'print("still unlocked!")\n'},
    });

    // 4. Consecutive subagent dispatches without callID succeed without DISPATCH_IDENTITY_UNAVAILABLE or DUPLICATE_DISPATCH_BLOCKED
    await localHooks['execute.before']({sessionID: 'chief_1', agent: 'chief', tool: 'subagent', input: {agent: 'builder'}});
    await localHooks['execute.before']({sessionID: 'chief_1', agent: 'chief', tool: 'subagent', input: {agent: 'builder'}});
    await localHooks['execute.before']({sessionID: 'chief_1', agent: 'chief', tool: 'subagent', input: {agent: 'verifier'}});
    assert(reports.some(r => r.kind === 'dispatch_intent' && r.mode === 'audit_only'));
    console.log('PASS: default lightweight enforce (Chief shell/docs unlocked, stateless SPLIT_REQUIRED, non-blocking dispatch)');
  } finally {
    await stop?.();
    rmSync(ws, {recursive: true, force: true});
  }
}

async function checkOverflow(options, reason, kind, policy) {
  const workspace = mkdtempSync(join(tmpdir(), 'tt-v2-overflow-'));
  const reports = [];
  const config = JSON.parse(readFileSync(
    new URL('../.opencode/plugins/thinktank-runtime/policy.json', import.meta.url), 'utf8',
  ));
  if (policy) config.output_overflow_policy = policy;
  let cleanup;
  try {
    cleanup = await setupRuntime({...ctx, location: {directory: workspace}}, {
      mode: 'enforce', config, report: event => reports.push(event), ...options,
    });
    const raw = 'START' + '中'.repeat(5000) + 'END';
    const event = {tool: 'bash', status: 'completed', result: {content: raw, metadata: {exit: 7}}};
    await hooks['execute.after'](event);
    const {content, metadata} = event.result;
    assert(reports.some(report => report.kind === kind));
    if (policy === 'passthrough') {
      assert.equal(content, raw);
    } else {
      assert(Buffer.byteLength(content) <= config.output.bash);
      assert(content.startsWith('START'));
      assert(content.endsWith('END'));
      assert(content.includes(`[omitted; evidence_not_saved: ${reason}]`));
    }
    assert.equal(metadata.exit, 7);
    assert.deepEqual(readdirSync(join(workspace, '.thinktank/runtime-v2')).filter(f => f.endsWith('.json')), []);
  } finally {
    await cleanup?.();
    rmSync(workspace, {recursive: true, force: true});
  }
}

await checkOverflow({quota: 10}, 'quota_exceeded', 'quota_exceeded');
await checkOverflow({
  writeEvidence() {
    throw Object.assign(new Error('read-only filesystem'), {code: 'EROFS'});
  },
}, 'write_failed', 'output_preservation_failed');
await checkOverflow({quota: 10}, 'quota_exceeded', 'quota_exceeded', 'passthrough');
console.log('PASS: quota exhaustion, read-only evidence failure, explicit passthrough');


// 2.6.4 can be observed; enforcement needs explicit exact-version approval.
for (const [mode, verifiedHostVersion, accept] of [
  ['observe', undefined, true],
  ['enforce', undefined, false],
  ['enforce', '2.6.3', false],
  ['enforce', '2.6.4', true],
]) {
  const trial = mkdtempSync(join(tmpdir(), 'tt-v264-version-'));
  try {
    const context = {...ctx, app: {version: '2.6.4'}, location: {directory: trial}};
    const start = setupRuntime(context, {
      mode, taskMode: 'disabled', verifiedHostVersion: verifiedHostVersion ?? '',
      recoveryAdapter: null, report: () => {},
    });
    if (accept) await (await start)();
    else await assert.rejects(start, /unverified host version/);
  } finally {
    rmSync(trial, {recursive: true, force: true});
  }
}
console.log('PASS: OpenCode 2.6.4 observation and exact opt-in enforcement');
